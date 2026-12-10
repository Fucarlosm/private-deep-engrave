"""MaiBot 0.x（src.plugin_system）兼容层。

0.x 与 1.x 的插件模型差异：

===========  ==============================  ================================
维度         0.x（约 0.10–0.12）             1.x（1.4+）
===========  ==============================  ================================
入口         模块级 ``@register_plugin``       ``create_plugin()`` 工厂
基类         ``BasePlugin``                   ``MaiBotPlugin``
组件声明     ``get_plugin_components()``       装饰器 ``@Tool`` / ``@HookHandler``
manifest     ``manifest_version: 1``          ``manifest_version: 2``（严格）
配置文件     实例方法 ``get_config()``         注入的 pydantic 模型
WebUI        无                                ``webui.json``
===========  ==============================  ================================

本模块只在 0.x 环境被导入；它不引用 ``maibot_sdk``，全部复用 ``core/`` 里
与宿主无关的实现（存储、向量、学习、召回）。

能力降级说明：0.x 没有 Hook 与 WebUI，因此这里只提供
1) 消息采集（``ON_MESSAGE`` 事件处理器）
2) 三个查询工具（lookup / pin / forget）
3) 后台学习循环
"""

from __future__ import annotations

import asyncio
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# ── 0.x 插件系统 ────────────────────────────────────────────────
from src.plugin_system import (  # type: ignore[import-not-found]
    BaseEventHandler,
    BasePlugin,
    BaseTool,
    EventType,
    ToolParamType,
)

from .config_model import (
    EngraveConfig,
    is_user_allowed,
    parse_config,
    scope_key,
)
from .learning import LearningPipeline, build_summary_prompt
from .memory import DepthPolicy, MemoryWriter, Recaller, render_hits, render_resident, touch_access
from .providers import EmbeddingClient, LLMClient
from .retrieval import VectorIndexManager
from .store import EngraveItem, EngraveStore

LEGACY_MANIFEST = "_manifest.legacy.json"

_ENGINE_KEY = "_legacy_engrave_engine"


def _load_toml(path: Path) -> Dict[str, Any]:
    """读取 TOML，兼容 Python 3.10（tomli）与 3.11+（tomllib）。"""

    try:
        import tomllib  # type: ignore[import-not-found]
    except ImportError:  # pragma: no cover
        try:
            import tomli as tomllib  # type: ignore[no-redef]
        except ImportError:
            return {}
    try:
        with path.open("rb") as handle:
            return tomllib.load(handle)
    except Exception:
        return {}


# ══════════════════════════════════════════════════════════════════
# 运行时引擎
# ══════════════════════════════════════════════════════════════════


class LegacyEngine:
    """0.x 下的插件运行时。

    与 1.x 版本的职责一致，只是没有 Hook 与 WebUI：消息由事件处理器喂入，
    学习由后台任务按节流条件触发。
    """

    def __init__(self, plugin_dir: str) -> None:
        self._plugin_dir = Path(plugin_dir)
        self._cfg: EngraveConfig = EngraveConfig()
        self._stores: Dict[str, EngraveStore] = {}
        self._vectors: Dict[str, VectorIndexManager] = {}
        self._writers: Dict[str, MemoryWriter] = {}
        self._recallers: Dict[str, Recaller] = {}
        self._embedding: Optional[EmbeddingClient] = None
        self._llm: Optional[LLMClient] = None
        self._learning: Optional[LearningPipeline] = None
        self._pending: Dict[str, List[Dict[str, Any]]] = {}
        # 待统合批次：{scope_key: [ [entry,...], ... ]}
        self._batches: Dict[str, List[List[Dict[str, Any]]]] = {}
        self._worker: Optional[asyncio.Task] = None
        self._stopping = False
        self._ready = False
        self._log = _NullLogger()

    def attach_logger(self, logger: Any) -> None:
        """注入 0.x 的 logger。"""

        if logger is not None:
            self._log = logger

    # ── 初始化 ──────────────────────────────────────────────────
    async def start(self) -> bool:
        """加载配置与存储，启动学习循环。幂等。"""

        if self._ready:
            return True

        raw = _load_toml(self._plugin_dir / "config.toml")
        self._cfg = parse_config(raw)

        if not self._cfg.plugin.enabled:
            self._log.info("[private-deep-engrave] 插件未启用（plugin.enabled = false）")
            return False

        scopes = self._allowed_scopes()
        if not scopes:
            self._log.warning("[private-deep-engrave] 白名单为空且 fail_closed=true，不学习也不召回")
            return False

        self._embedding = EmbeddingClient(self._cfg.embedding)
        self._llm = LLMClient(self._cfg.learning.llm)
        self._learning = LearningPipeline(
            self._llm if self._cfg.learning.enabled else None,
            self._cfg.learning.min_confidence,
            self._cfg.learning.require_verbatim_match,
        )

        root = self._resolve_root(self._cfg.storage.dir)
        policy = DepthPolicy(
            self._cfg.engrave.depth2_evidence,
            self._cfg.engrave.depth3_evidence,
            self._cfg.engrave.depth4_evidence,
        )

        for platform, user_id in scopes:
            key = scope_key(platform, user_id)
            store = EngraveStore(root, key, self._cfg.storage)
            await store.load()
            vectors = VectorIndexManager(store, self._embedding, self._cfg.embedding.rebuild_per_cycle)
            await vectors.load()

            self._stores[key] = store
            self._vectors[key] = vectors
            self._writers[key] = MemoryWriter(
                store, vectors, self._embedding, policy, self._cfg.engrave.merge_similarity
            )
            self._recallers[key] = Recaller(
                store,
                vectors,
                self._embedding,
                self._cfg.recall.threshold,
                self._cfg.recall.max_items,
            )
            self._pending[key] = []

        if self._embedding.ready:
            for key, vectors in self._vectors.items():
                try:
                    await vectors.rebuild()
                except Exception:
                    pass

        self._stopping = False
        self._worker = asyncio.create_task(self._learning_loop())
        self._ready = True

        total = sum(len(store.all_items()) for store in self._stores.values())
        self._log.info(
            f"[private-deep-engrave] 已加载 0.x 兼容模式：作用域 {', '.join(self._stores)}，条目 {total}"
        )
        return True

    async def stop(self) -> None:
        """停止学习循环并落盘。"""

        self._stopping = True
        if self._worker is not None:
            self._worker.cancel()
            try:
                await self._worker
            except Exception:
                pass
            self._worker = None
        for store in self._stores.values():
            try:
                await store.flush()
            except Exception:
                pass
        self._ready = False

    # ── 消息采集 ────────────────────────────────────────────────
    def collect(self, message: Any) -> None:
        """从 0.x 的 MaiMessages 提取私聊文本并入队。"""

        if not self._ready:
            return

        try:
            if not bool(getattr(message, "is_private_message", False)):
                return

            platform, user_id = _extract_user(message)
            if not platform or not user_id:
                return
            key = scope_key(platform, user_id)
            if key not in self._stores or not is_user_allowed(self._cfg, key):
                return

            text = str(getattr(message, "plain_text", "") or "").strip()
            if not text:
                return

            bucket = self._pending.setdefault(key, [])
            bucket.append(
                {
                    "message_id": str(getattr(message, "message_id", "") or getattr(message, "stream_id", "") or ""),
                    "text": text[:1000],
                    "timestamp": str(getattr(message, "timestamp", "") or ""),
                }
            )
            if len(bucket) > 500:
                del bucket[:-500]
        except Exception as exc:
            self._log.debug(f"[private-deep-engrave] 消息采集失败: {exc}")

    # ── 学习循环 ────────────────────────────────────────────────
    async def _learning_loop(self) -> None:
        interval = max(1, int(self._cfg.learning.poll_interval_minutes)) * 60
        while not self._stopping:
            try:
                await asyncio.sleep(min(60, interval))
                if self._should_learn():
                    await self._run_cycle()
                    await asyncio.sleep(interval)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._log.warning(f"[private-deep-engrave] 学习循环异常: {exc}")

    def _should_learn(self) -> bool:
        if not self._ready or self._learning is None:
            return False
        if not self._cfg.learning.enabled or not self._learning.ready:
            return False
        threshold = max(1, int(self._cfg.learning.batch_message_threshold))
        return any(len(bucket) >= threshold for bucket in self._pending.values())

    async def _run_cycle(self) -> None:
        """消费累积批次；每满 ``consolidate_every`` 批才调用一次模型。

        0.x 没有可用的压缩摘要目录约定，因此始终只用本作用域的消息兜底，
        天然不会跨会话取材料；统合策略与 1.x 保持一致以节省 token。
        """

        threshold = max(1, int(self._cfg.learning.batch_message_threshold))
        consolidate_every = max(1, int(getattr(self._cfg.learning, "consolidate_every", 10) or 10))

        for key, bucket in list(self._pending.items()):
            if len(bucket) < threshold:
                continue
            batch = bucket[:]
            self._pending[key] = []

            # 第一批消息就攒进待统合池，攒满 N 批再一起处理
            self._batches.setdefault(key, []).append(batch)
            if len(self._batches[key]) < consolidate_every:
                self._log.debug(
                    f"[private-deep-engrave] 学习累积[{key}]："
                    f"{len(self._batches[key])}/{consolidate_every} 批"
                )
                continue

            merged: List[Dict[str, Any]] = []
            for chunk in self._batches.pop(key, []):
                merged.extend(chunk)

            store = self._stores.get(key)
            writer = self._writers.get(key)
            if store is None or writer is None or self._learning is None:
                continue

            try:
                summary = build_summary_prompt(None, [entry["text"] for entry in merged[-12:]])
                if not summary:
                    continue
                candidates, error = await self._learning.extract(
                    summary, self._cfg.learning.max_chars_per_call
                )
                if error:
                    self._log.warning(f"[private-deep-engrave] 抽取失败: {error}")
                    continue

                limited = candidates[: max(1, int(self._cfg.learning.max_write_per_cycle))]
                if not limited:
                    continue

                source_ids = [entry["message_id"] for entry in merged if entry.get("message_id")]
                outcome = await writer.merge([c.to_item(source_ids) for c in limited])
                self._log.info(
                    f"[private-deep-engrave] 统合完成[{key}]：{consolidate_every} 批并作一次，"
                    f"新增 {outcome.created}、强化 {outcome.reinforced}、更新 {outcome.superseded}"
                )

                if self._embedding is not None and self._embedding.ready:
                    manager = self._vectors.get(key)
                    if manager is not None:
                        asyncio.create_task(manager.rebuild())
            except Exception as exc:
                self._log.warning(f"[private-deep-engrave] 学习失败[{key}]: {exc}")

    # ── 查询 ────────────────────────────────────────────────────
    def _resolve_stream_scope(self, chat_stream: Any) -> Optional[str]:
        """从 0.x 的 ChatStream 解析并校验当前会话作用域。

        0.x 工具构造时会注入 ``chat_stream``，其中带 ``platform``、
        ``user_info.user_id`` 与 ``group_info``，这是该会话的可信身份来源。

        绝不回退到「首个白名单库」：多白名单下那等于开放跨用户访问，
        是本次审核指出的阻断项，因此无法确认身份时一律拒绝。

        Args:
            chat_stream: 宿主注入的聊天流对象；可能为 None。

        Returns:
            Optional[str]: 命中白名单私聊时返回 ``platform:user_id``，否则 None。
        """

        if chat_stream is None or self._cfg is None:
            return None

        # 群聊一律拒绝（group_info 存在且带 group_id）
        group_info = getattr(chat_stream, "group_info", None)
        if group_info is not None and getattr(group_info, "group_id", None):
            return None

        platform = str(getattr(chat_stream, "platform", "") or "").strip()
        user_info = getattr(chat_stream, "user_info", None)
        user_id = str(getattr(user_info, "user_id", "") or "").strip()

        if not user_id:
            # 兜底：stream_id 形如 qq_private_123456789
            stream_id = str(getattr(chat_stream, "stream_id", "") or "")
            parts = stream_id.split("_")
            if len(parts) >= 3 and parts[-2] == "private":
                platform = platform or parts[0]
                user_id = parts[-1]

        if not platform or not user_id:
            return None

        key = scope_key(platform, user_id)
        if key not in self._recallers or key not in self._stores:
            return None
        allowed = {str(c).strip() for c in (self._cfg.scope.allow_users or []) if str(c).strip()}
        return key if key in allowed else None

    def _scope_callable(
        self, chat_stream: Any
    ) -> Optional[Tuple[str, EngraveStore, Recaller]]:
        """解析作用域并返回 (key, store, recaller)；无法确认时返回 None。"""

        key = self._resolve_stream_scope(chat_stream)
        if key is None:
            return None
        store = self._stores.get(key)
        recaller = self._recallers.get(key)
        if store is None or recaller is None:
            return None
        return key, store, recaller

    async def lookup(self, query: str, chat_stream: Any = None) -> str:
        """查询当前会话作用域内的记忆；身份无法确认时拒绝。"""

        resolved = self._scope_callable(chat_stream)
        if resolved is None:
            return "当前会话不在白名单内或身份无法确认，拒绝访问记忆。"
        _, _, recaller = resolved

        hits = await recaller.search(str(query or ""))
        if not hits:
            return "没有找到相关的已刻印记忆。"
        lines: List[str] = []
        for hit in hits:
            item = hit.item
            date = (item.first_seen or "")[:10]
            lines.append(f"- {item.title}：{item.canonical}" + (f"（{date}）" if date else ""))
            if item.verbatim:
                lines.append(f"  原话：「{item.verbatim}」")
        return "\n".join(lines)

    async def pin(self, title: str, chat_stream: Any = None) -> str:
        """把当前作用域内的记忆标记为永久；身份无法确认时拒绝。"""

        if not self._cfg.engrave.pin.enabled:
            return "不可撤回刻印已在配置中关闭（engrave.pin.enabled = false），最高只能到 depth 4。"

        resolved = self._scope_callable(chat_stream)
        if resolved is None:
            return "当前会话不在白名单内或身份无法确认，拒绝访问记忆。"
        _, store, recaller = resolved

        hits = await recaller.search(str(title or ""))
        if not hits:
            return "没有找到匹配的刻印记忆，无法标记。"

        item = hits[0].item
        item.depth = 5
        item.was_pinned = True
        await store.upsert(item)

        count = sum(1 for entry in store.all_items() if entry.active and entry.depth >= 5)
        reminder = ""
        if count > int(self._cfg.engrave.pin.warn_threshold):
            reminder = f"\n提示：已有 {count} 条不可撤回刻印，建议定期清理。"
        return f"已标记「{item.title}」为不可撤回刻印。{reminder}"

    async def forget(self, title: str, chat_stream: Any = None) -> str:
        """软删除当前作用域内的记忆；永久记忆拒绝删除。"""

        resolved = self._scope_callable(chat_stream)
        if resolved is None:
            return "当前会话不在白名单内或身份无法确认，拒绝访问记忆。"
        _, store, recaller = resolved

        hits = await recaller.search(str(title or ""))
        if not hits:
            return "没有找到匹配的刻印记忆。"
        item = hits[0].item
        if item.depth >= 5 or item.was_pinned:
            return (
                f"「{item.title}」是永久记忆（不可撤回），不能用忘记工具直接删除。"
                "请在插件 WebUI 的记忆清单中确认删除。"
            )
        await store.set_status(item.id, "deleted")
        return f"已忘记「{item.title}」，原分片已备份。"

    # ── 辅助 ────────────────────────────────────────────────────
    def _allowed_scopes(self) -> List[Tuple[str, str]]:
        scopes: List[Tuple[str, str]] = []
        for entry in self._cfg.scope.allow_users or []:
            text = str(entry or "").strip()
            if ":" not in text:
                continue
            platform, _, user_id = text.partition(":")
            if platform.strip() and user_id.strip():
                scopes.append((platform.strip(), user_id.strip()))
        return scopes

    def _resolve_root(self, configured: str) -> Path:
        """把配置中的相对路径解析为实例内的绝对路径。

        与 1.x 路径同样严格：必须命中 ``config/bot_config.toml``，否则
        ``plugins/data`` 这类同名目录会让记忆写错位置。
        """

        path = Path(str(configured or "data/plugins/private-deep-engrave"))
        if path.is_absolute():
            return path

        for candidate in (self._plugin_dir.parent.parent, self._plugin_dir.parent):
            if (candidate / "config" / "bot_config.toml").exists():
                return candidate / path
        # 兼容较早的 0.x 目录布局
        candidate = self._plugin_dir.parent.parent
        if (candidate / "config" / "model_config.toml").exists():
            return candidate / path
        return Path.cwd() / path


def _split_scope(recaller: Any) -> Tuple[str, str]:
    """从 Recaller 反查它所属的作用域键。"""

    key = getattr(getattr(recaller, "_store", None), "scope_key", "") or ""
    platform, _, user_id = str(key).partition(":")
    return platform, user_id


def _extract_user(message: Any) -> Tuple[str, str]:
    """从 0.x 消息对象中尽力提取 (platform, user_id)。"""

    info = getattr(message, "message_base_info", None) or {}
    if not isinstance(info, dict):
        info = {}

    platform = str(
        info.get("platform")
        or info.get("chat_platform")
        or getattr(message, "platform", "")
        or "qq"
    ).strip()

    user_info = info.get("user_info") or {}
    if not isinstance(user_info, dict):
        user_info = {}

    user_id = str(
        user_info.get("user_id")
        or info.get("user_id")
        or info.get("chat_info_user_id")
        or ""
    ).strip()

    if not user_id:
        # stream_id 形如 qq_private_123456789 时兜底解析
        stream_id = str(getattr(message, "stream_id", "") or "")
        parts = stream_id.split("_")
        if len(parts) >= 3 and parts[-1].isdigit():
            platform = platform or parts[0]
            user_id = parts[-1]

    return platform or "qq", user_id


class _NullLogger:
    """0.x 未注入 logger 时的静默占位。"""

    def info(self, *args: Any, **kwargs: Any) -> None: ...
    def warning(self, *args: Any, **kwargs: Any) -> None: ...
    def debug(self, *args: Any, **kwargs: Any) -> None: ...
    def error(self, *args: Any, **kwargs: Any) -> None: ...


_ENGINE: Optional[LegacyEngine] = None


def get_engine(plugin_dir: str) -> LegacyEngine:
    """返回进程内单例引擎；0.x 每个插件目录只有一个实例。"""

    global _ENGINE
    if _ENGINE is None:
        _ENGINE = LegacyEngine(plugin_dir)
    return _ENGINE


def reset_engine() -> None:
    """测试用：清空单例。"""

    global _ENGINE
    _ENGINE = None


# ══════════════════════════════════════════════════════════════════
# 0.x 组件
# ══════════════════════════════════════════════════════════════════


class LegacyMessageCollector(BaseEventHandler):
    """收集私聊消息，供后台学习循环消费。"""

    event_type = EventType.ON_MESSAGE
    handler_name = "engrave_message_collector"
    handler_description = "采集白名单私聊消息用于刻印学习，不拦截、不修改消息"
    weight = 0
    intercept_message = False

    def __init__(self, plugin_dir: str = "") -> None:
        super().__init__()
        self._plugin_dir = plugin_dir
        self._engine: Optional[LegacyEngine] = None

    def _engine_instance(self) -> LegacyEngine:
        if self._engine is None:
            self._engine = get_engine(self._plugin_dir)
        return self._engine

    async def execute(self, message: Any = None, **kwargs: Any) -> Tuple[bool, bool, Optional[str], None, None]:
        """采集消息；始终放行让后续组件继续处理。"""

        try:
            engine = self._engine_instance()
            await engine.start()
            if message is not None:
                engine.collect(message)
            return True, True, None, None, None
        except Exception:
            return True, True, None, None, None


class LegacyLookupTool(BaseTool):
    """查询已刻印的事实。"""

    name = "engrave_lookup"
    description = "查询私聊记忆中已刻印的事实，包含原话与时间"
    tool_description = description
    parameters = [("query", ToolParamType.STRING, "要查询的关键词或问题", True, None)]
    available_for_llm = True

    def __init__(self, plugin_config: Optional[dict] = None, chat_stream: Any = None) -> None:
        super().__init__(plugin_config, chat_stream)
        self._engine = get_engine(str(Path(__file__).resolve().parent.parent))

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        content = await self._engine.lookup(
            str((function_args or {}).get("query") or ""),
            chat_stream=getattr(self, "chat_stream", None),
        )
        return {"name": self.name, "content": content}


class LegacyPinTool(BaseTool):
    """把记忆标记为不可撤回。"""

    name = "engrave_pin"
    description = "把一条已刻印记忆标记为不可撤回（depth 5），永久保留"
    tool_description = description
    parameters = [("title", ToolParamType.STRING, "要标记的刻印标题或关键词", True, None)]
    available_for_llm = True

    def __init__(self, plugin_config: Optional[dict] = None, chat_stream: Any = None) -> None:
        super().__init__(plugin_config, chat_stream)
        self._engine = get_engine(str(Path(__file__).resolve().parent.parent))

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        content = await self._engine.pin(
            str((function_args or {}).get("title") or ""),
            chat_stream=getattr(self, "chat_stream", None),
        )
        return {"name": self.name, "content": content}


class LegacyForgetTool(BaseTool):
    """软删除一条记忆。"""

    name = "engrave_forget"
    description = "忘记一条已刻印的记忆（软删除，可从备份恢复）"
    tool_description = description
    parameters = [("title", ToolParamType.STRING, "要忘记的刻印标题或关键词", True, None)]
    available_for_llm = True

    def __init__(self, plugin_config: Optional[dict] = None, chat_stream: Any = None) -> None:
        super().__init__(plugin_config, chat_stream)
        self._engine = get_engine(str(Path(__file__).resolve().parent.parent))

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        content = await self._engine.forget(
            str((function_args or {}).get("title") or ""),
            chat_stream=getattr(self, "chat_stream", None),
        )
        return {"name": self.name, "content": content}


class LegacyPluginBase(BasePlugin):
    """0.x 插件基类；具体插件在 plugin.py 中定义以保留正确的 __module__。"""

    plugin_name = "private_deep_engrave"
    plugin_description = "私聊深度刻印：从摘要提炼事实并刻印为持久记忆"
    plugin_version = "0.1.0"
    enable_plugin = True
    dependencies: List[str] = []
    python_dependencies: List[str] = []

    manifest_file_name = LEGACY_MANIFEST
    config_file_name = "config.toml"

    def __init__(self, plugin_dir: str = "", *args: Any, **kwargs: Any) -> None:
        self._plugin_dir = plugin_dir or str(Path(__file__).resolve().parent.parent)
        super().__init__(plugin_dir=self._plugin_dir)
        self._engine = get_engine(self._plugin_dir)
        self._engine.attach_logger(_get_logger())

    def get_plugin_components(self) -> List[Tuple[Any, Any]]:
        collector = LegacyMessageCollector(self._plugin_dir)
        return [
            (LegacyLookupTool.get_tool_info(), LegacyLookupTool),
            (LegacyPinTool.get_tool_info(), LegacyPinTool),
            (LegacyForgetTool.get_tool_info(), LegacyForgetTool),
            (collector.get_handler_info(), LegacyMessageCollector),
        ]


def _get_logger() -> Any:
    try:
        from src.common.logger import get_logger  # type: ignore[import-not-found]

        return get_logger("private_deep_engrave")
    except Exception:
        return _NullLogger()


# ══════════════════════════════════════════════════════════════════
# 注册
# ══════════════════════════════════════════════════════════════════

_LEGACY_PLUGIN_NAME = "private_deep_engrave"


def register_legacy_plugin(module_name: str, plugin_dir: Path) -> bool:
    """把 0.x 插件类注册到宿主。

    0.x 的 ``@register_plugin`` 要求类定义在插件入口模块里，且插件名写入
    ``plugin_name``。这里在运行期动态构造子类并把 ``__module__`` 设成入口
    模块名，从而满足 ``register_plugin`` 的路径推断。

    Args:
        module_name: 入口模块的 ``__name__``。
        plugin_dir: 插件目录。

    Returns:
        bool: 是否完成注册；非 0.x 环境返回 False。
    """

    try:
        from src.plugin_system import register_plugin  # type: ignore[import-not-found]
    except Exception:
        return False

    try:
        plugin_class = type(
            "PrivateDeepEngraveLegacyPlugin",
            (LegacyPluginBase,),
            {
                "__module__": module_name,
                "__doc__": "私聊深度刻印（0.x 兼容入口）",
                "plugin_name": _LEGACY_PLUGIN_NAME,
            },
        )
        register_plugin(plugin_class)
        return True
    except Exception as exc:  # pragma: no cover - 仅 0.x
        _get_logger().warning(f"[private-deep-engrave] 0.x 注册失败: {exc}")
        return False
