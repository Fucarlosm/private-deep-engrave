"""向量索引与文件检索降级。

向量是加速器而非依赖：任何加载/请求失败都会静默降级到文件检索，
不会让刻印功能整体不可用。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from .providers import EmbeddingClient, cosine_similarity, decode_vectors, encode_vectors
from .store import EngraveItem, EngraveStore, KINDS

try:
    import jieba
except Exception:  # pragma: no cover
    jieba = None  # type: ignore

_STOPWORDS = {
    "的", "了", "是", "在", "和", "与", "就", "都", "也", "还", "又", "就", "这", "那",
    "我", "你", "他", "她", "它", "什么", "怎么", "一个", "一下", "有点", "一些",
}


# ══════════════════════════════════════════════════════════════════
# 向量索引
# ══════════════════════════════════════════════════════════════════


@dataclass(slots=True)
class VectorState:
    """一次索引加载的结果。"""

    status: str = "empty"  # empty | ready | missing | stale | corrupt
    reason: str = ""
    count: int = 0
    model: str = ""
    dimension: int = 0

    @property
    def usable(self) -> bool:
        return self.status == "ready"


@dataclass(slots=True)
class VectorIndex:
    """某个作用域下的向量索引，按 kind 分组。"""

    vectors: Dict[str, List[List[float]]] = field(default_factory=dict)
    order: Dict[str, List[str]] = field(default_factory=dict)
    states: Dict[str, VectorState] = field(default_factory=dict)
    _row_of: Dict[str, Dict[str, int]] = field(default_factory=dict)

    def row(self, kind: str, item_id: str) -> int:
        """返回条目在向量矩阵中的行号，不存在返回 -1。"""

        return self._row_of.get(kind, {}).get(item_id, -1)

    def get_vector(self, kind: str, item_id: str) -> Optional[List[float]]:
        index = self.row(kind, item_id)
        if index < 0:
            return None
        rows = self.vectors.get(kind) or []
        return rows[index] if index < len(rows) else None

    @property
    def any_ready(self) -> bool:
        return any(state.usable for state in self.states.values())

    def summary(self) -> Dict[str, object]:
        return {
            kind: {
                "status": state.status,
                "reason": state.reason,
                "count": state.count,
                "model": state.model,
                "dimension": state.dimension,
            }
            for kind, state in self.states.items()
        }


class VectorIndexManager:
    """负责向量的加载、增量重建与持久化。"""

    def __init__(self, store: EngraveStore, client: EmbeddingClient, rebuild_per_cycle: int = 50) -> None:
        self._store = store
        self._client = client
        self._rebuild_per_cycle = max(1, int(rebuild_per_cycle or 50))
        self._index = VectorIndex()
        self._dirty: set[str] = set()
        self._lock = asyncio.Lock()

    # ── 加载 ────────────────────────────────────────────────────
    async def load(self) -> VectorIndex:
        """从磁盘加载全部 kind 的向量。"""

        async with self._lock:
            self._index = await asyncio.to_thread(self._load_sync)
            return self._index

    def _load_sync(self) -> VectorIndex:
        index = VectorIndex()
        for kind in KINDS:
            head_path, bin_path = self._store.vector_paths(kind)
            index.states[kind] = self._load_one(kind, head_path, bin_path, index)
        return index

    def _load_one(self, kind: str, head_path: Path, bin_path: Path, index: VectorIndex) -> VectorState:
        """加载单个 kind 的向量；任何异常都转成状态而非抛出。"""

        if not head_path.exists() or not bin_path.exists():
            return VectorState(status="missing", reason="向量文件不存在")

        try:
            head = json.loads(head_path.read_text(encoding="utf-8"))
        except Exception as exc:
            return VectorState(status="corrupt", reason=f"头文件解析失败: {exc}")

        model = str(head.get("model") or "")
        dimension = int(head.get("dimension") or 0)
        count = int(head.get("count") or 0)
        order = [str(item) for item in (head.get("order") or [])]

        if not self._client.ready:
            # 未配置嵌入时也允许读回已有向量（可能由上次运行生成）
            pass
        elif model != self._client.model:
            return VectorState(status="stale", reason=f"模型已变更: {model} → {self._client.model}",
                               count=count, model=model, dimension=dimension)
        elif dimension != self._client.dimension:
            return VectorState(status="stale", reason=f"维度已变更: {dimension} → {self._client.dimension}",
                               count=count, model=model, dimension=dimension)

        if count != len(order):
            return VectorState(status="corrupt", reason="条目数与顺序表长度不符",
                               count=count, model=model, dimension=dimension)

        try:
            blob = bin_path.read_bytes()
        except Exception as exc:
            return VectorState(status="corrupt", reason=f"数据文件读取失败: {exc}")

        expected_bytes = count * dimension * 4
        if len(blob) != expected_bytes:
            return VectorState(
                status="corrupt",
                reason=f"字节数不符: 期望 {expected_bytes}，实际 {len(blob)}",
                count=count, model=model, dimension=dimension,
            )

        recorded_sha = str(head.get("sha_bin") or "")
        if recorded_sha and hashlib.sha256(blob).hexdigest() != recorded_sha:
            return VectorState(status="corrupt", reason="校验和不符", count=count,
                               model=model, dimension=dimension)

        try:
            vectors = decode_vectors(blob, count, dimension)
        except Exception as exc:
            return VectorState(status="corrupt", reason=f"向量解码失败: {exc}")

        index.vectors[kind] = vectors
        index.order[kind] = order
        index._row_of[kind] = {item_id: position for position, item_id in enumerate(order)}
        return VectorState(status="ready", count=count, model=model, dimension=dimension)

    # ── 查询 ────────────────────────────────────────────────────
    def search(
        self,
        query_vector: Sequence[float],
        items: Sequence[EngraveItem],
        threshold: float,
        limit: int,
    ) -> List[Tuple[float, EngraveItem]]:
        """用查询向量对给定条目打分并排序。"""

        scored: List[Tuple[float, EngraveItem]] = []
        for item in items:
            vector = self._index.get_vector(item.kind, item.id)
            if vector is None:
                continue
            score = cosine_similarity(query_vector, vector)
            if score >= threshold:
                scored.append((score, item))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return scored[: max(1, limit)]

    # ── 增量重建 ────────────────────────────────────────────────
    async def rebuild(self, kinds: Optional[Sequence[str]] = None) -> Dict[str, object]:
        """重建向量索引。

        只对新条目或文本已变更的条目调用嵌入；其余复用旧向量。
        单次最多处理 ``rebuild_per_cycle`` 条，剩余留待下个周期。
        """

        if not self._client.ready:
            return {"ok": False, "error": "嵌入模型未配置"}

        async with self._lock:
            result: Dict[str, object] = {"ok": True, "kinds": {}}
            targets = list(kinds or KINDS)

            for kind in targets:
                items = [item for item in self._store.all_items() if item.kind == kind and item.active]
                reused: List[Tuple[int, List[float]]] = []
                missing: List[EngraveItem] = []

                for position, item in enumerate(items):
                    existing = self._index.get_vector(kind, item.id)
                    if existing is not None and len(existing) == self._client.dimension:
                        reused.append((position, existing))
                    else:
                        missing.append(item)

                budget = self._rebuild_per_cycle
                to_embed = missing[:budget]

                fresh: Dict[str, List[float]] = {}
                if to_embed:
                    response = await self._client.embed([_embed_text(item) for item in to_embed])
                    if not response.ok:
                        result["kinds"][kind] = {"ok": False, "error": response.error}
                        result["ok"] = False
                        continue
                    for item, vector in zip(to_embed, response.vectors):
                        fresh[item.id] = vector

                matrix: List[List[float]] = []
                order: List[str] = []
                for position, item in enumerate(items):
                    vector = fresh.get(item.id) or next(
                        (vec for pos, vec in reused if pos == position), None
                    )
                    if vector is None:
                        # 本周期配额用尽，跳过该条，等下轮补齐
                        continue
                    matrix.append(vector)
                    order.append(item.id)

                if matrix:
                    await asyncio.to_thread(
                        self._persist_sync, kind, matrix, order, self._client.model, self._client.dimension
                    )
                    self._index.vectors[kind] = matrix
                    self._index.order[kind] = order
                    self._index._row_of[kind] = {item_id: pos for pos, item_id in enumerate(order)}
                    self._index.states[kind] = VectorState(
                        status="ready", count=len(order),
                        model=self._client.model, dimension=self._client.dimension,
                    )
                result["kinds"][kind] = {
                    "ok": True,
                    "count": len(order),
                    "embedded": len(fresh),
                    "pending": max(0, len(missing) - len(to_embed)),
                }

            return result

    def _persist_sync(
        self, kind: str, matrix: List[List[float]], order: List[str], model: str, dimension: int
    ) -> None:
        head_path, bin_path = self._store.vector_paths(kind)
        head_path.parent.mkdir(parents=True, exist_ok=True)

        blob = encode_vectors(matrix)
        temp_bin = bin_path.with_name(f".{bin_path.name}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            with temp_bin.open("wb") as handle:
                handle.write(blob)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_bin, bin_path)
        finally:
            if temp_bin.exists():
                try:
                    temp_bin.unlink()
                except Exception:
                    pass

        head = {
            "schema": 1,
            "scope_key": self._store.scope_key,
            "kind": kind,
            "model": model,
            "dimension": dimension,
            "normalize": True,
            "count": len(order),
            "order": order,
            "revision": self._store.revision,
            "built_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "sha_bin": hashlib.sha256(blob).hexdigest(),
        }
        temp_head = head_path.with_name(f".{head_path.name}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            temp_head.write_text(json.dumps(head, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(temp_head, head_path)
        finally:
            if temp_head.exists():
                try:
                    temp_head.unlink()
                except Exception:
                    pass

    @property
    def index(self) -> VectorIndex:
        return self._index

    @property
    def ready(self) -> bool:
        return self._index.any_ready


def _embed_text(item: EngraveItem) -> str:
    """决定一条刻印用哪些文本生成向量。"""

    parts = [item.title, item.canonical]
    if item.aliases:
        parts.append(" ".join(item.aliases))
    return "。".join(part for part in parts if part)


# ══════════════════════════════════════════════════════════════════
# 文件检索降级
# ══════════════════════════════════════════════════════════════════


def _normalize_query(text: str) -> str:
    return "".join(str(text or "").lower().split())


def _tokens(text: str) -> set[str]:
    """分词并去停用词；jieba 缺失时退化为 2-gram。"""

    raw = str(text or "")
    if jieba is not None:
        words = [word.strip() for word in jieba.lcut(raw)]
    else:
        compact = "".join(raw.split())
        words = [compact[index : index + 2] for index in range(max(0, len(compact) - 1))]

    return {word for word in words if len(word) >= 2 and word not in _STOPWORDS}


def _dice(left: set[str], right: set[str]) -> float:
    if not left or not right:
        return 0.0
    return 2 * len(left & right) / (len(left) + len(right))


def file_search(query: str, items: Sequence[EngraveItem], limit: int = 5) -> List[Tuple[float, EngraveItem]]:
    """向量不可用时的关键词检索。

    三级匹配：别名精确 → 别名/标题子串 → 词元重合（Dice）。

    Args:
        query: 用户当前消息。
        items: 候选刻印（应为 active）。
        limit: 返回条数上限。

    Returns:
        List[Tuple[float, EngraveItem]]: (得分, 条目)，按得分降序。
    """

    normalized = _normalize_query(query)
    if not normalized:
        return []

    query_tokens = _tokens(query)
    scored: List[Tuple[float, EngraveItem]] = []

    for item in items:
        if not item.active:
            continue

        aliases = [_normalize_query(alias) for alias in item.aliases if alias]
        title = _normalize_query(item.title)

        if normalized == title or normalized in aliases:
            scored.append((1.0, item))
            continue

        if any(alias and (alias in normalized or normalized in alias) for alias in aliases) or (
            title and title in normalized
        ):
            scored.append((0.85, item))
            continue

        score = 0.5 * _dice(query_tokens, _tokens(item.search_text))
        if score >= 0.18:
            scored.append((score, item))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    return scored[: max(1, limit)]
