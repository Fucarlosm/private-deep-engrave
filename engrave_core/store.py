"""多配置文件存储层。

设计要点（对应需求「不使用 SQLite，避免插件过大」）：

* 按 kind 拆成固定分片，只读需要的那个文件；
* event 按年分片，避免单文件无限膨胀；
* 单分片超限自动裂分为 ``kind-001.toml``；
* 写路径一律「临时文件 + os.replace」，崩溃不会留下半个文件；
* 每次写入追加一行 journal，启动时可重放补齐；
* 删除是软删（status 变更），硬删前自动进 backup。

所有磁盘操作都在线程池里跑，避免阻塞事件循环。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import time
import tomllib
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .config_model import StorageSection, scope_dir_name

KINDS: Tuple[str, ...] = ("person", "object", "promise", "preference", "boundary", "habit", "event")

_SAFE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class StoreError(RuntimeError):
    """存储层异常基类。"""


class BackupError(StoreError):
    """备份失败，删除类操作已中止。"""


class StoreWriteError(StoreError):
    """落盘失败，内存状态已回滚。"""


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


# ══════════════════════════════════════════════════════════════════
# 数据对象
# ══════════════════════════════════════════════════════════════════


@dataclass(slots=True)
class EngraveItem:
    """一条刻印条目。"""

    id: str
    kind: str
    title: str
    canonical: str
    verbatim: str = ""
    aliases: List[str] = field(default_factory=list)
    first_seen: str = ""
    last_seen: str = ""
    source_msg_ids: List[str] = field(default_factory=list)
    confidence: float = 0.5
    depth: int = 1
    status: str = "active"
    superseded_by: str = ""
    access_count: int = 0
    last_access: str = ""
    evidence_count: int = 1
    # 是否为手动 pin 的永久记忆；与 depth 分开记录，便于取消 pin 后保留原深度
    was_pinned: bool = False

    def to_dict(self) -> Dict[str, Any]:
        """序列化为可写入 TOML 的字典。"""

        return {
            "id": self.id,
            "kind": self.kind,
            "title": self.title,
            "canonical": self.canonical,
            "verbatim": self.verbatim,
            "aliases": list(self.aliases),
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
            "source_msg_ids": list(self.source_msg_ids),
            "confidence": round(float(self.confidence), 3),
            "depth": int(self.depth),
            "status": self.status,
            "superseded_by": self.superseded_by,
            "access_count": int(self.access_count),
            "last_access": self.last_access,
            "evidence_count": int(self.evidence_count),
            "was_pinned": bool(self.was_pinned),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "EngraveItem":
        """从 TOML 字典恢复；缺字段用默认值兜底。"""

        return cls(
            id=str(data.get("id") or ""),
            kind=str(data.get("kind") or "object"),
            title=str(data.get("title") or ""),
            canonical=str(data.get("canonical") or ""),
            verbatim=str(data.get("verbatim") or ""),
            aliases=[str(a) for a in (data.get("aliases") or []) if str(a).strip()],
            first_seen=str(data.get("first_seen") or ""),
            last_seen=str(data.get("last_seen") or ""),
            source_msg_ids=[str(m) for m in (data.get("source_msg_ids") or []) if str(m).strip()],
            confidence=float(data.get("confidence") or 0.5),
            depth=int(data.get("depth") or 1),
            status=str(data.get("status") or "active"),
            superseded_by=str(data.get("superseded_by") or ""),
            access_count=int(data.get("access_count") or 0),
            last_access=str(data.get("last_access") or ""),
            evidence_count=int(data.get("evidence_count") or 1),
            was_pinned=bool(data.get("was_pinned") or False),
        )

    @property
    def search_text(self) -> str:
        """供关键词检索拼接的合成文本。"""

        return " ".join(part for part in (self.title, self.canonical, " ".join(self.aliases)) if part)

    @property
    def active(self) -> bool:
        return self.status == "active"


# ══════════════════════════════════════════════════════════════════
# TOML 写出（不依赖第三方库）
# ══════════════════════════════════════════════════════════════════


def _toml_escape(text: str) -> str:
    """转义 TOML 基本字符串。"""

    out = []
    for char in str(text):
        if char == "\\":
            out.append("\\\\")
        elif char == '"':
            out.append('\\"')
        elif char == "\n":
            out.append("\\n")
        elif char == "\r":
            out.append("\\r")
        elif char == "\t":
            out.append("\\t")
        elif ord(char) < 0x20:
            out.append(f"\\u{ord(char):04x}")
        else:
            out.append(char)
    return "".join(out)


def _toml_value(value: Any) -> str:
    """把 Python 值转成 TOML 字面量。"""

    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int,)):
        return str(value)
    if isinstance(value, float):
        return repr(round(value, 4))
    if isinstance(value, str):
        return f'"{_toml_escape(value)}"'
    if isinstance(value, (list, tuple)):
        inner = ", ".join(_toml_value(item) for item in value)
        return f"[{inner}]"
    if isinstance(value, dict):
        inner = ", ".join(f"{key} = {_toml_value(val)}" for key, val in value.items())
        return f"{{ {inner} }}"
    return f'"{_toml_escape(str(value))}"'


# ══════════════════════════════════════════════════════════════════
# 存储主体
# ══════════════════════════════════════════════════════════════════


class EngraveStore:
    """某个私聊作用域下的刻印存储。"""

    def __init__(self, root: Path, scope_key: str, section: StorageSection) -> None:
        self._root = Path(root)
        self._scope_key = scope_key
        self._section = section
        self._dir = self._root / "scope" / scope_dir_name(scope_key)
        self._journal_dir = self._root / "journal"
        self._backup_dir = self._root / "backup"
        self._items: Dict[str, EngraveItem] = {}
        self._revision: int = 0
        self._lock = asyncio.Lock()
        self._loaded = False
        self._warnings: List[str] = []

    # ── 属性 ────────────────────────────────────────────────────
    @property
    def scope_key(self) -> str:
        return self._scope_key

    @property
    def directory(self) -> Path:
        return self._dir

    @property
    def warnings(self) -> List[str]:
        return list(self._warnings)

    @property
    def revision(self) -> int:
        return self._revision

    def active_items(self) -> List[EngraveItem]:
        return [item for item in self._items.values() if item.active]

    def all_items(self) -> List[EngraveItem]:
        return list(self._items.values())

    def get(self, item_id: str) -> Optional[EngraveItem]:
        return self._items.get(item_id)

    # ── 加载 ────────────────────────────────────────────────────
    async def load(self) -> None:
        """加载全部分片到内存。"""

        async with self._lock:
            await asyncio.to_thread(self._load_sync)

    def _load_sync(self) -> None:
        self._items.clear()
        self._warnings.clear()
        self._revision = 0

        if not self._dir.exists():
            self._loaded = True
            return

        manifest = self._read_manifest()
        expected = manifest.get("shards") or {}

        for path in sorted(self._dir.glob("*.toml")):
            if path.name == "manifest.toml":
                continue
            data = self._read_toml(path)
            if data is None:
                self._warnings.append(f"分片无法解析，已跳过: {path.name}")
                continue

            digest = _sha256_of(path)
            recorded = expected.get(path.name)
            if recorded and recorded != digest:
                self._warnings.append(f"分片校验和不符，可能被外部修改: {path.name}")

            self._revision = max(self._revision, int(data.get("revision") or 0))
            for raw in data.get("item") or []:
                item = EngraveItem.from_dict(raw)
                if not item.id:
                    continue
                self._items[item.id] = item

        if self._section.journal_enabled:
            self._replay_journal_sync()

        self._loaded = True

    def _replay_journal_sync(self) -> None:
        """重放 journal 中 revision 更新的 upsert。"""

        journal = self._journal_dir / f"{datetime.now().strftime('%Y-%m')}.jsonl"
        if not journal.exists():
            return

        try:
            lines = journal.read_text(encoding="utf-8").splitlines()
        except Exception as exc:
            self._warnings.append(f"journal 读取失败: {exc}")
            return

        replayed = 0
        for line in lines[-2000:]:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except Exception:
                continue
            if str(record.get("scope")) != self._scope_key:
                continue
            if int(record.get("revision") or 0) <= self._revision:
                continue
            op = record.get("op")
            payload = record.get("item")
            if op == "upsert" and isinstance(payload, dict):
                item = EngraveItem.from_dict(payload)
                if item.id:
                    self._items[item.id] = item
                    replayed += 1
            elif op == "status" and payload:
                item = self._items.get(str(payload.get("id") or ""))
                if item:
                    item.status = str(payload.get("status") or item.status)
                    replayed += 1

        if replayed:
            self._warnings.append(f"journal 重放补齐了 {replayed} 条记录")

    def _read_manifest(self) -> Dict[str, Any]:
        path = self._dir / "manifest.toml"
        data = self._read_toml(path)
        return data or {}

    @staticmethod
    def _read_toml(path: Path) -> Optional[Dict[str, Any]]:
        try:
            with path.open("rb") as handle:
                return tomllib.load(handle)
        except Exception:
            return None

    # ── 落盘 ────────────────────────────────────────────────────
    async def flush(self) -> None:
        """把内存状态整体写回分片。"""

        async with self._lock:
            await asyncio.to_thread(self._flush_sync)

    def _flush_sync(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        self._revision += 1

        grouped = self._group_by_shard()
        written: Dict[str, str] = {}

        for shard_name, items in grouped.items():
            path = self._dir / shard_name
            content = self._render_shard(shard_name, items)
            self._atomic_write(path, content)
            written[shard_name] = _sha256_of(path)

        # 清理已不存在的旧分片（例如裂分后遗留）
        for path in self._dir.glob("*.toml"):
            if path.name == "manifest.toml":
                continue
            if path.name not in written:
                try:
                    path.unlink()
                except Exception:
                    pass

        manifest = {
            "schema": 1,
            "scope_key": self._scope_key,
            "revision": self._revision,
            "updated_at": _now_iso(),
            "item_count": len(self._items),
            "shards": written,
        }
        self._atomic_write(self._dir / "manifest.toml", _render_manifest(manifest))
        self._prune_backups()

    def _group_by_shard(self) -> Dict[str, List[EngraveItem]]:
        """按 kind + 年份 + 容量分组到分片文件。"""

        buckets: Dict[Tuple[str, str], List[EngraveItem]] = {}
        limit = max(1, int(self._section.shard_item_limit or 500))

        for item in self._items.values():
            year = ""
            if item.kind == "event" and self._section.event_shard_by_year:
                year = (item.first_seen or "")[:4] or "unknown"
            key = (item.kind, year)
            buckets.setdefault(key, []).append(item)

        grouped: Dict[str, List[EngraveItem]] = {}
        for (kind, year), items in buckets.items():
            items.sort(key=lambda entry: (entry.first_seen or "", entry.id))
            base = f"{kind}-{year}" if year else kind
            if len(items) <= limit:
                grouped[f"{base}.toml"] = items
                continue
            for index in range(0, len(items), limit):
                chunk = items[index : index + limit]
                suffix = f"-{index // limit + 1:03d}"
                grouped[f"{base}{suffix}.toml"] = chunk
        return grouped

    def _render_shard(self, shard_name: str, items: List[EngraveItem]) -> str:
        kind = shard_name.split("-")[0].replace(".toml", "")
        lines = [
            "# 本文件由 private-deep-engrave 生成。",
            "# 可手工阅读与编辑；插件下次写入时会被整体重写。",
            f'schema = 1',
            f'scope_key = "{_toml_escape(self._scope_key)}"',
            f'kind = "{_toml_escape(kind)}"',
            f"revision = {self._revision}",
            "",
        ]
        for item in items:
            lines.append("[[item]]")
            for key, value in item.to_dict().items():
                lines.append(f"{key} = {_toml_value(value)}")
            lines.append("")
        return "\n".join(lines)

    def _atomic_write(self, path: Path, content: str) -> None:
        """临时文件 + os.replace，保证读者永远看不到半截文件。"""

        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            with temp.open("w", encoding="utf-8", newline="\n") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            if not self._section.atomic_write:
                path.unlink(missing_ok=True)
            os.replace(temp, path)
        finally:
            if temp.exists():
                try:
                    temp.unlink()
                except Exception:
                    pass

    def _prune_backups(self) -> None:
        keep = max(0, int(self._section.backup_keep or 0))
        if keep == 0 or not self._backup_dir.exists():
            return
        dirs = sorted(
            (path for path in self._backup_dir.iterdir() if path.is_dir()),
            key=lambda path: path.name,
            reverse=True,
        )
        for stale in dirs[keep:]:
            try:
                shutil.rmtree(stale)
            except Exception:
                pass

    # ── 写入接口 ────────────────────────────────────────────────
    async def upsert(self, item: EngraveItem) -> None:
        """写入或更新一条刻印。"""

        async with self._lock:
            self._items[item.id] = item
            await asyncio.to_thread(self._flush_sync)
            await asyncio.to_thread(self._append_journal_sync, "upsert", {"item": item.to_dict()})

    async def upsert_many(self, items: Iterable[EngraveItem]) -> int:
        """批量写入，返回实际写入条数。"""

        pending = [item for item in items if item and item.id]
        if not pending:
            return 0
        async with self._lock:
            for item in pending:
                self._items[item.id] = item
            await asyncio.to_thread(self._flush_sync)
        for item in pending:
            await asyncio.to_thread(self._append_journal_sync, "upsert", {"item": item.to_dict()})
        return len(pending)

    async def set_status(self, item_id: str, status: str) -> bool:
        """变更条目状态（软删、停用、撤回）。"""

        async with self._lock:
            item = self._items.get(item_id)
            if item is None:
                return False
            item.status = status
            await asyncio.to_thread(self._flush_sync)
            await asyncio.to_thread(
                self._append_journal_sync,
                "status",
                {"id": item_id, "status": status},
            )
            return True

    async def hard_delete(self, item_id: str) -> bool:
        """硬删除单条刻印，删除前强制备份。

        备份失败会直接抛出异常并**中止删除**：宁可不删，也不能在承诺了
        「删除前自动备份」的情况下把数据真的弄丢。

        Args:
            item_id: 目标条目 ID。

        Returns:
            bool: 是否真的删除了条目。

        Raises:
            BackupError: 备份失败，删除未执行。
            StoreWriteError: 删除后写盘失败，内存已回滚。
        """

        async with self._lock:
            if item_id not in self._items:
                return False
            await asyncio.to_thread(self._backup_or_raise)
            removed = self._items.pop(item_id, None)
            try:
                await asyncio.to_thread(self._flush_sync)
            except Exception as exc:
                # 落盘失败时恢复内存状态，避免内存与磁盘长期不一致
                if removed is not None:
                    self._items[item_id] = removed
                raise StoreWriteError(f"删除后写盘失败，已回滚: {exc}") from exc
            return True

    async def clear_all(self) -> int:
        """清空本作用域全部刻印，返回删除条数。

        与 ``hard_delete`` 一致：备份失败直接中止，不做「假装成功」的清空。

        Returns:
            int: 实际删除的条数。

        Raises:
            BackupError: 备份失败，清空未执行。
            StoreWriteError: 清空后写盘失败，内存已回滚。
        """

        async with self._lock:
            count = len(self._items)
            if count == 0:
                return 0
            await asyncio.to_thread(self._backup_or_raise)
            snapshot = dict(self._items)
            self._items.clear()
            try:
                await asyncio.to_thread(self._flush_sync)
            except Exception as exc:
                self._items = snapshot
                raise StoreWriteError(f"清空后写盘失败，已回滚: {exc}") from exc
            return count

    def _backup_sync(self) -> bool:
        """尝试备份整个作用域目录。

        Returns:
            bool: 备份是否成功；目录不存在时视为无需备份，返回 True。
        """

        if not self._dir.exists():
            return True
        target = self._backup_dir / _utc_stamp()
        try:
            self._backup_dir.mkdir(parents=True, exist_ok=True)
            shutil.copytree(self._dir, target, dirs_exist_ok=True)
        except Exception:
            return False
        return True

    def _backup_or_raise(self) -> None:
        """备份失败时抛出 ``BackupError``，供删除类操作调用。

        Raises:
            BackupError: 备份无法完成。
        """

        if not self._backup_sync():
            raise BackupError(
                f"备份失败，已取消删除以免数据不可恢复（备份目录: {self._backup_dir}）。"
                "请检查磁盘空间与目录写入权限后重试。"
            )

    def _append_journal_sync(self, op: str, payload: Dict[str, Any]) -> None:
        if not self._section.journal_enabled:
            return
        try:
            self._journal_dir.mkdir(parents=True, exist_ok=True)
            journal = self._journal_dir / f"{datetime.now().strftime('%Y-%m')}.jsonl"
            record = {
                "ts": _now_iso(),
                "op": op,
                "scope": self._scope_key,
                "revision": self._revision,
                **payload,
            }
            with journal.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            pass

    # ── 统计 ────────────────────────────────────────────────────
    def stats(self) -> Dict[str, Any]:
        """返回给 WebUI 的统计快照。"""

        by_kind: Dict[str, int] = {}
        by_depth: Dict[int, int] = {}
        pin_count = 0
        for item in self._items.values():
            if not item.active:
                continue
            by_kind[item.kind] = by_kind.get(item.kind, 0) + 1
            by_depth[item.depth] = by_depth.get(item.depth, 0) + 1
            if item.depth >= 5:
                pin_count += 1
        return {
            "scope_key": self._scope_key,
            "total": len(self._items),
            "active": sum(by_kind.values()),
            "by_kind": by_kind,
            "by_depth": {str(key): value for key, value in sorted(by_depth.items())},
            "pin_count": pin_count,
            "revision": self._revision,
            "warnings": list(self._warnings),
        }

    # ── 向量文件路径 ────────────────────────────────────────────
    def vector_paths(self, kind: str) -> Tuple[Path, Path]:
        """返回某 kind 的向量头文件与数据文件路径。"""

        base = self._dir / "vectors"
        return base / f"{kind}.vec.json", base / f"{kind}.vec.bin"


def _sha256_of(path: Path) -> str:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except Exception:
        return ""


def _render_manifest(manifest: Dict[str, Any]) -> str:
    lines = [
        "# 分片清单，由插件维护。",
        f"schema = {int(manifest.get('schema', 1))}",
        f'scope_key = "{_toml_escape(str(manifest.get("scope_key", "")))}"',
        f"revision = {int(manifest.get('revision', 0))}",
        f'updated_at = "{_toml_escape(str(manifest.get("updated_at", "")))}"',
        f"item_count = {int(manifest.get('item_count', 0))}",
        "",
        "[shards]",
    ]
    for name, digest in (manifest.get("shards") or {}).items():
        lines.append(f'"{_toml_escape(name)}" = "{_toml_escape(str(digest))}"')
    return "\n".join(lines) + "\n"


def new_item_id(kind: str) -> str:
    """生成稳定可读的条目 ID。"""

    prefix = {"person": "per", "object": "obj", "promise": "prm", "preference": "pref",
              "boundary": "bnd", "habit": "hab", "event": "evt"}.get(kind, "itm")
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def validate_item_id(item_id: str) -> bool:
    """校验外部传入的条目 ID 是否安全（防路径穿越）。"""

    return bool(_SAFE_ID_PATTERN.fullmatch(str(item_id or "")))
