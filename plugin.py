"""私聊深度刻印 — 主插件入口。

职责边界：
* 只对白名单私聊生效；
* 只消费 MaiBot 既有摘要，不重复生成摘要；
* 只刻印可陈述的事实，不学习任何人设、语气、口癖、动作写法；
* 不发消息、不改主程序配置、不写源码。

嵌入与学习用 LLM 均为插件独立配置，失败时一律降级而不阻塞回复。

兼容两条插件体系：
* **1.x**（1.4+）：``create_plugin()`` 工厂 + ``maibot_sdk`` 装饰器组件；
* **0.x**（约 0.10–0.12）：``@register_plugin`` + ``get_plugin_components()``，
  实现见 ``core/legacy_shim.py``，数据格式与新版本完全一致。

模块顶部通过 ``importorskip`` 风格探测当前宿主：装不到 ``maibot_sdk`` 就说明
是 0.x 环境，此时不导入任何新 SDK 符号，交由 legacy 分支接管。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

# ── 宿主探测：1.x（maibot_sdk）/ 0.x（src.plugin_system）──────────────
# 1.x 内部也分两代，导入必须分步探测，缺哪个就退化为占位符，
# 不能因为「旧 SDK 没有 HookHandler」让整个插件 import 失败：
#   * SDK 2.5.x（MaiBot 1.0）      —— 也许没有 HookHandler/HookOrder
#   * SDK 2.7.x 起（MaiBot 1.2）    —— Hook 载荷从 messages 改为 items
#   * SDK 2.23.x（MaiBot 1.4.8）    —— 当前版本
try:  # 1.x 路径
    from maibot_sdk import API, MaiBotPlugin, Tool

    _SDK_AVAILABLE = True
except Exception:  # pragma: no cover - 0.x 环境
    _SDK_AVAILABLE = False

# Hook 三件套单独探测：旧 SDK 缺失时函数仍注册，但不会挂到命名 Hook 上，
# 此时插件退化为「工具可查、不会自动注入」，而不是整体崩溃。
try:
    from maibot_sdk import HookHandler as _HookHandler
except Exception:  # pragma: no cover - 旧版 SDK
    _HookHandler = None

try:
    from maibot_sdk.types import HookMode as _HookMode
except Exception:  # pragma: no cover - 旧版 SDK
    _HookMode = None

try:
    from maibot_sdk.types import ToolParameterInfo, ToolParamType
except Exception:  # pragma: no cover - 旧版 SDK
    class ToolParameterInfo:  # type: ignore[no-redef]
        def __init__(self, **kwargs: Any) -> None:
            self.__dict__.update(kwargs)

    class ToolParamType:  # type: ignore[no-redef]
        STRING = "string"
        INTEGER = "integer"
        NUMBER = "number"
        BOOLEAN = "boolean"


def HookHandler(hook: str, **kwargs: Any):  # type: ignore[no-redef]
    """注册命名 Hook；旧版 SDK 无此能力时退化为空装饰器。

    退化后插件不会自动注入记忆，但工具与 WebUI 仍然可用，
    并在加载日志中明确提示，避免「装了但没反应」的困惑。

    Args:
        hook: 目标 Hook 名称。
        **kwargs: 透传给 SDK 的参数。

    Returns:
        Callable: 装饰器。
    """

    if _HookHandler is None:
        def _passthrough(func: Any) -> Any:
            return func
        return _passthrough
    return _HookHandler(hook, **kwargs)


class _HookModeCompat:  # type: ignore[no-redef]
    """``HookMode`` 的兼容占位。"""

    BLOCKING = "blocking"
    OBSERVE = "observe"


HookMode = _HookMode if _HookMode is not None else _HookModeCompat


if not _SDK_AVAILABLE:  # pragma: no cover - 0.x 环境
    class MaiBotPlugin:  # type: ignore[no-redef]
        """0.x 环境下的占位基类，仅在类型检查时使用。"""

    def API(*args: Any, **kwargs: Any):  # type: ignore[no-redef]
        def decorator(func: Any) -> Any:
            return func

        return decorator

    def Tool(*args: Any, **kwargs: Any):  # type: ignore[no-redef]
        def decorator(func: Any) -> Any:
            return func

        return decorator

# ── 内部实现导入 ────────────────────────────────────────────────
# 1.x 以包形式加载（submodule_search_locations 指向插件目录），相对导入可用；
# 0.x 用 spec_from_file_location 直接执行本文件，模块名可能含非法字符，
# 相对导入不可靠，因此统一走「把插件目录加入 sys.path 后按绝对名导入」。
_PLUGIN_DIR = Path(__file__).resolve().parent
if str(_PLUGIN_DIR) not in __import__("sys").path:
    __import__("sys").path.insert(0, str(_PLUGIN_DIR))

from engrave_core.config_model import (  # noqa: E402
    EngraveConfig,
    is_user_allowed,
    mask_key,
    parse_config,
    scope_dir_name,
    scope_key,
)
from engrave_core.learning import LearningPipeline, build_summary_prompt  # noqa: E402
from engrave_core.memory import (  # noqa: E402
    DepthPolicy,
    MemoryWriter,
    Recaller,
    RecallHit,
    render_hits,
    render_resident,
    touch_access,
)
from engrave_core.preflight import check_conflicts, should_block  # noqa: E402
from engrave_core.providers import EmbeddingClient, LLMClient  # noqa: E402
from engrave_core.retrieval import VectorIndexManager  # noqa: E402
from engrave_core.store import EngraveStore, validate_item_id  # noqa: E402
from engrave_core.identity import (  # noqa: E402
    ScopeResolver,
    StreamIdentity,
    compaction_dir_name,
)


@dataclass(slots=True)
class RuntimeState:
    """单次运行期内的统计与状态。"""

    started_at: float = 0.0
    learned_cycles: int = 0
    learned_items: int = 0
    recall_calls: int = 0
    recall_hits: int = 0
    last_learn_at: str = ""
    last_learn_error: str = ""
    last_preflight_at: str = ""
    last_remind_at: float = 0.0
    blocked_reason: str = ""
    # 每个作用域已累积但尚未统合的批次数
    pending_consolidation: Dict[str, int] = field(default_factory=dict)


class PrivateDeepEngravePlugin(MaiBotPlugin):
    """私聊深度刻印插件。"""

    config_model = EngraveConfig

    def __init__(self) -> None:
        super().__init__()
        self._cfg: Optional[EngraveConfig] = None
        # 每个白名单私聊一个独立库，避免不同用户之间串味
        self._stores: Dict[str, EngraveStore] = {}
        self._vectors: Dict[str, VectorIndexManager] = {}
        self._writers: Dict[str, MemoryWriter] = {}
        self._recallers: Dict[str, Recaller] = {}
        self._store: Optional[EngraveStore] = None
        self._embedding: Optional[EmbeddingClient] = None
        self._llm: Optional[LLMClient] = None
        self._learning: Optional[LearningPipeline] = None
        self._state = RuntimeState()
        # (scope_key, 消息载荷) 队列
        self._pending_messages: List[tuple[str, Dict[str, Any]]] = []
        # 待统合的学习批次：{scope_key: [ {entries, source_ids}, ... ]}
        self._pending_batches: Dict[str, List[Dict[str, Any]]] = {}
        self._worker: Optional[asyncio.Task] = None
        self._stopping = False
        self._preflight_result: Any = None
        # 会话身份解析器：把 session_id 映射为可信的 platform/user_id
        self._scope_resolver: Optional[ScopeResolver] = None

    # ══════════════════════════════════════════════════════════
    # 生命周期
    # ══════════════════════════════════════════════════════════

    async def on_load(self) -> None:
        """加载配置、建立存储、启动后台学习任务。"""

        self._state.started_at = time.time()
        cfg = parse_config(self._safe_config_data())
        self._cfg = cfg

        if not cfg.plugin.enabled:
            self._log_info("插件未启用（plugin.enabled = false），仅加载不运行")
            return

        self._embedding = EmbeddingClient(cfg.embedding)
        self._llm = LLMClient(cfg.learning.llm)
        self._scope_resolver = ScopeResolver(getattr(self.ctx, "chat", None))
        self._learning = LearningPipeline(
            self._llm if cfg.learning.enabled else None,
            cfg.learning.min_confidence,
            cfg.learning.require_verbatim_match,
        )

        scopes = self._allowed_scopes()
        if not scopes:
            self._log_warning("scope.allow_users 为空且 fail_closed=true，插件不会学习或召回任何私聊")
            return

        root = self._resolve_root(cfg.storage.dir)
        depth_policy = DepthPolicy(
            cfg.engrave.depth2_evidence,
            cfg.engrave.depth3_evidence,
            cfg.engrave.depth4_evidence,
        )

        for platform, user_id in scopes:
            key = scope_key(platform, user_id)
            store = EngraveStore(root, key, cfg.storage)
            await store.load()
            vectors = VectorIndexManager(store, self._embedding, cfg.embedding.rebuild_per_cycle)
            await vectors.load()

            self._stores[key] = store
            self._vectors[key] = vectors
            self._writers[key] = MemoryWriter(
                store, vectors, self._embedding, depth_policy, cfg.engrave.merge_similarity
            )
            self._recallers[key] = Recaller(
                store,
                vectors,
                self._embedding,
                cfg.recall.threshold,
                cfg.recall.max_items,
                query_timeout_ms=self._query_embed_budget(cfg),
            )

        # 单用户时可直接定位默认作用域；多用户时不存在「默认库」，
        # 一切读写都必须按当前会话解析出的 scope_key 精确取库。
        self._store = next(iter(self._stores.values())) if len(self._stores) == 1 else None
        if len(self._stores) > 1:
            self._log_info(
                f"检测到 {len(self._stores)} 个白名单私聊：学习与召回均按各自的 "
                "platform:user_id 分库处理，互不影响"
            )

        await self._run_preflight()
        await self._bootstrap_vectors()

        self._stopping = False
        self._worker = asyncio.create_task(self._learning_loop())

        total_items = sum(len(store.all_items()) for store in self._stores.values())
        self._log_info(
            f"已加载：作用域 {', '.join(self._stores)}，"
            f"条目 {total_items}，"
            f"嵌入 {'就绪' if self._embedding.ready else '未配置'}，"
            f"学习LLM {'就绪' if self._learning.ready else '未配置'}"
        )

    async def on_unload(self) -> None:
        """停止后台任务并落盘。"""

        self._stopping = True
        if self._worker is not None:
            self._worker.cancel()
            try:
                await self._worker
            except (asyncio.CancelledError, Exception):
                pass
            self._worker = None
        for store in self._stores.values():
            try:
                await store.flush()
            except Exception as exc:
                self._log_warning(f"卸载落盘失败: {exc}")
        for client in (self._embedding, self._llm):
            if client is not None:
                try:
                    await client.aclose()
                except Exception:
                    pass

    def on_config_update(self, scope: str, config_data: Dict[str, Any], version: str) -> None:
        """处理配置热更新。

        插件自身配置变化时重建运行时对象；主程序 bot 配置变化时只重跑合规检测。

        注意：``VectorIndexManager`` 与 ``MemoryWriter`` 内部持有嵌入客户端，
        因此换客户端时必须一并重建，否则仍会用旧配置（例如仍认为模型未配置）。
        """

        if scope == "self":
            cfg = parse_config(config_data)
            self._cfg = cfg

            old_embedding = self._embedding
            self._embedding = EmbeddingClient(cfg.embedding)
            self._llm = LLMClient(cfg.learning.llm)
            if old_embedding is not None:
                self._spawn(old_embedding.aclose())

            if self._learning is not None:
                self._learning = LearningPipeline(
                    self._llm if cfg.learning.enabled else None,
                    cfg.learning.min_confidence,
                    cfg.learning.require_verbatim_match,
                )

            depth_policy = DepthPolicy(
                cfg.engrave.depth2_evidence,
                cfg.engrave.depth3_evidence,
                cfg.engrave.depth4_evidence,
            )

            # 存储与记忆条目保留，只把依赖模型的组件换成新客户端
            for key, store in self._stores.items():
                vectors = VectorIndexManager(store, self._embedding, cfg.embedding.rebuild_per_cycle)
                self._vectors[key] = vectors
                self._writers[key] = MemoryWriter(
                    store, vectors, self._embedding, depth_policy, cfg.engrave.merge_similarity
                )
                self._recallers[key] = Recaller(
                    store,
                    vectors,
                    self._embedding,
                    cfg.recall.threshold,
                    cfg.recall.max_items,
                    query_timeout_ms=self._query_embed_budget(cfg),
                )

            # 配置变了，作用域可能也变了；重新加载一次以便生效
            self._spawn(self._reload_runtime(cfg))
            self._log_info("插件配置已热更新")
            return

        if scope == "bot" and self._cfg is not None and self._cfg.preflight.check_jargon:
            self._spawn(self._run_preflight())

    async def _reload_runtime(self, cfg: EngraveConfig) -> None:
        """按新配置重新加载存储与向量索引（后台执行，不阻塞配置保存）。"""

        try:
            for key, manager in self._vectors.items():
                await manager.load()
            if self._embedding is not None and self._embedding.ready:
                for key, manager in self._vectors.items():
                    try:
                        await manager.rebuild()
                    except Exception as exc:
                        self._log_debug(f"热更新后重建向量失败[{key}]: {exc}")
            self._log_info(
                f"运行时已按新配置重载：嵌入 {'就绪' if self._embedding and self._embedding.ready else '未配置'}，"
                f"学习LLM {'就绪' if self._llm and self._llm.ready else '未配置'}"
            )
        except Exception as exc:
            self._log_warning(f"热更新重载失败: {exc}")

    # ══════════════════════════════════════════════════════════
    # Hook：消息入库
    # ══════════════════════════════════════════════════════════

    @HookHandler("chat.receive.after_process", mode=HookMode.OBSERVE)
    async def on_message_received(self, message: Optional[Dict[str, Any]] = None, **kwargs: Any) -> None:
        """登记私聊消息，供后台按节流批量学习。

        OBSERVE 模式：绝不改写消息、绝不阻塞主链。
        """

        if not self._enabled() or not isinstance(message, dict):
            return

        try:
            platform = str(message.get("platform") or "").strip()
            info = message.get("message_info") or {}
            user_info = info.get("user_info") or {}
            user_id = str(user_info.get("user_id") or "").strip()
            group_info = info.get("group_info")
            if not platform or not user_id:
                return
            if group_info:  # 群聊不处理
                return
            if not is_user_allowed(self._cfg, scope_key(platform, user_id)):
                return

            text = str(message.get("processed_plain_text") or "").strip()
            if not text:
                return

            key = scope_key(platform, user_id)
            self._pending_messages.append(
                (
                    key,
                    {
                        "message_id": str(message.get("message_id") or ""),
                        "text": text[:1000],
                        "timestamp": str(message.get("timestamp") or ""),
                    },
                )
            )
            # 防止长期无人消费导致内存膨胀
            if len(self._pending_messages) > 500:
                self._pending_messages = self._pending_messages[-500:]
        except Exception as exc:
            self._log_debug(f"消息登记失败: {exc}")

    # ══════════════════════════════════════════════════════════
    # Hook：回复生成前注入
    # ══════════════════════════════════════════════════════════

    @HookHandler("maisaka.replyer.before_model_request", mode=HookMode.BLOCKING)
    async def on_before_model_request(
        self,
        items: Any = None,
        messages: Any = None,
        match_text: str = "",
        reply_message_id: str = "",
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """在模型请求前追加刻印上下文。

        整个召回受 ``recall.timeout_ms`` 约束，超时静默跳过。

        **载荷兼容**：宿主的 Hook 载荷在两代之间重构过——
        MaiBot 1.0–1.1 传 ``messages``（``{"role", "content"}`` 字典列表），
        1.2 起改传 ``items``（Context Item 快照）。这里两路都接：
        有 ``items`` 就按快照格式追加，否则退回 ``messages`` 追加纯文本消息。

        安全前提：只向**白名单私聊**注入。session_id 本身不含身份，
        必须回查宿主会话注册表确认 platform/user_id，无法确认时直接放弃注入，
        宁可少注入也不能把 A 的记忆泄漏给 B。
        """

        if not self._enabled() or not self._cfg.recall.enabled:
            return {"action": "continue"}

        payload_key = ""
        payload: Any = None
        if isinstance(items, list) and items:
            payload_key, payload = "items", items
        elif isinstance(messages, list) and messages:
            payload_key, payload = "messages", messages
        if payload is None:
            return {"action": "continue"}

        try:
            identity = await self._resolve_scope(str(kwargs.get("session_id") or ""))
            if identity is None:
                return {"action": "continue"}

            block = await asyncio.wait_for(
                self._build_recall_block(str(match_text or ""), identity),
                timeout=max(20, int(self._cfg.recall.timeout_ms)) / 1000.0,
            )
            if not block:
                return {"action": "continue"}

            if payload_key == "items":
                item = self._build_system_item(block)
                if item is None:
                    return {"action": "continue"}
                payload.append(item)
            else:
                # 1.0–1.1：直接追加 system 角色的纯文本消息
                payload.append({"role": "system", "content": block})

            return {"action": "continue", "modified_kwargs": {payload_key: payload}}
        except asyncio.TimeoutError:
            self._log_debug("召回超时，本轮跳过注入")
            return {"action": "continue"}
        except Exception as exc:
            self._log_debug(f"注入失败: {exc}")
            return {"action": "continue"}

    @staticmethod
    def _build_system_item(text: str) -> Optional[Dict[str, Any]]:
        """构造 Host 可反序列化的系统消息 Item。

        Host 的 Context Item 快照格式为::

            {"item_type": "SystemMessageItem",
             "meta": {"item_id": ..., "logical_turn_id": ..., "timestamp": ...},
             "parts": [{"type": "text", "text": ...}]}

        直接塞 ``{"type": "text"}`` 会被 Host 判为结构不合法并静默丢弃，
        因此这里按官方快照结构显式构造。
        """

        body = str(text or "").strip()
        if not body:
            return None
        return {
            "item_type": "SystemMessageItem",
            "meta": {
                "item_id": f"engrave_{uuid.uuid4().hex[:16]}",
                "logical_turn_id": None,
                "timestamp": datetime.now().isoformat(),
            },
            "parts": [{"type": "text", "text": body}],
        }

    async def _build_recall_block(self, query: str, identity: StreamIdentity) -> str:
        """组装召回文本：按需命中优先，其次常驻条目。

        Args:
            query: 当前用户消息，用于按需检索。
            identity: 已校验的会话身份，决定读取哪个记忆库。

        Returns:
            str: 待注入的文本；无内容时为空串。
        """

        if self._cfg is None or identity is None:
            return ""

        scope = identity.scope_key
        store = self._stores.get(scope)
        recaller = self._recallers.get(scope)
        if store is None or recaller is None:
            return ""

        self._state.recall_calls += 1
        blocks: List[str] = []

        hits: List[RecallHit] = []
        if query:
            hits = await recaller.search(query)
        if hits:
            self._state.recall_hits += len(hits)
            blocks.append(render_hits(hits))
            touch_access(store, [hit.item for hit in hits])

        resident_cfg = self._cfg.recall.resident
        if resident_cfg.enabled:
            injected_ids = {hit.item.id for hit in hits}
            residents = [
                item
                for item in recaller.resident(
                    resident_cfg.min_depth, resident_cfg.max_items, resident_cfg.max_chars
                )
                if item.id not in injected_ids
            ]
            if residents:
                blocks.append(render_resident(residents))

        return "\n\n".join(block for block in blocks if block)

    # ══════════════════════════════════════════════════════════
    # 后台学习
    # ══════════════════════════════════════════════════════════

    async def _learning_loop(self) -> None:
        """周期性检查节流条件并执行学习。"""

        cfg = self._cfg
        if cfg is None:
            return
        interval = max(1, int(cfg.learning.poll_interval_minutes)) * 60
        while not self._stopping:
            try:
                await asyncio.sleep(min(60, interval))
                if self._should_learn():
                    await self._run_learning_cycle()
                    await asyncio.sleep(interval)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._state.last_learn_error = str(exc)
                self._log_warning(f"学习循环异常: {exc}")

    def _should_learn(self) -> bool:
        """判断本轮是否满足节流条件。"""

        cfg = self._cfg
        if cfg is None or self._learning is None:
            return False
        if not cfg.learning.enabled or not self._learning.ready:
            return False
        if self._state.blocked_reason:
            return False
        return len(self._pending_messages) >= max(1, int(cfg.learning.batch_message_threshold))

    async def _run_learning_cycle(self) -> None:
        """执行一轮学习：按作用域分组后各自抽取 → 闸门 → 合并。

        不依赖单用户 ``_store``：白名单可以配置多个私聊，每个作用域用自己的
        ``_stores[key]`` / ``_writers[key]`` 独立学习，互不影响。
        """

        cfg = self._cfg
        if cfg is None or self._learning is None or not self._stores:
            return

        batch = self._pending_messages[:]
        self._pending_messages.clear()

        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for key, entry in batch:
            grouped.setdefault(key, []).append(entry)

        for key, entries in grouped.items():
            store = self._stores.get(key)
            writer = self._writers.get(key)
            if store is None or writer is None:
                continue
            await self._learn_one_scope(cfg, key, entries, store, writer)

    async def _learn_one_scope(
        self,
        cfg: EngraveConfig,
        key: str,
        entries: List[Dict[str, Any]],
        store: EngraveStore,
        writer: MemoryWriter,
    ) -> None:
        """对单个作用域执行一轮学习。

        「降低写入频率」的实现：每次达到消息阈值只把材料**累积**到待处理池，
        累计满 ``cfg.learning.consolidate_every`` 批后才真正调用 LLM 统合一次并落盘。
        这样同样数量的对话只花 1/N 的 token，写入磁盘的次数也同步下降。
        """

        source_ids = [entry["message_id"] for entry in entries if entry.get("message_id")]

        # 先入池，不立刻调用模型
        self._pending_batches.setdefault(key, []).append(
            {
                "entries": entries,
                "source_ids": source_ids,
            }
        )

        consolidate_every = max(1, int(getattr(cfg.learning, "consolidate_every", 10) or 10))
        pending = self._pending_batches.get(key) or []
        queued = len(pending)
        self._state.pending_consolidation[key] = queued

        if queued < consolidate_every:
            self._log_debug(
                f"学习累积[{key}]：{queued}/{consolidate_every} 批，攒满后统合写入以节省 token"
            )
            return

        # 达到统合阈值：取走全部待处理批
        batches = self._pending_batches.pop(key, [])
        self._state.pending_consolidation[key] = 0
        merged_entries: List[Dict[str, Any]] = []
        merged_ids: List[str] = []
        for item in batches:
            merged_entries.extend(item.get("entries") or [])
            merged_ids.extend(item.get("source_ids") or [])

        try:
            summary = await self._collect_summary(merged_entries, key)
            if not summary:
                self._state.last_learn_error = "未取得可用摘要"
                self._log_warning(
                    f"学习跳过[{key}]：未取得可用摘要（统合 {len(batches)} 批 / {len(merged_entries)} 条）"
                )
                return

            candidates, error = await self._learning.extract(  # type: ignore[union-attr]
                summary, cfg.learning.max_chars_per_call
            )
            if error:
                self._state.last_learn_error = error
                self._log_warning(f"学习跳过[{key}]：{error}")
                return

            limited = candidates[: max(1, int(cfg.learning.max_write_per_cycle))]
            self._state.last_learn_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            if not limited:
                self._state.last_learn_error = ""
                self._log_info(
                    f"统合完成[{key}]：{len(batches)} 批无可提炼事实（摘要 {len(summary)} 字）"
                )
                return

            items = [candidate.to_item(merged_ids) for candidate in limited]
            outcome = await writer.merge(items)

            self._state.learned_cycles += 1
            self._state.learned_items += outcome.created + outcome.reinforced
            self._state.last_learn_error = ""

            if cfg.embedding.enabled and self._embedding is not None and self._embedding.ready:
                self._spawn(self._safe_rebuild_vectors(key))

            self._log_info(
                f"统合完成[{key}]：{len(batches)} 批并作一次，新增 {outcome.created}、"
                f"强化 {outcome.reinforced}、更新 {outcome.superseded}、跳过 {outcome.skipped}"
            )
        except Exception as exc:
            self._state.last_learn_error = str(exc)
            self._log_warning(f"学习周期失败[{key}]: {exc}")

    async def _collect_summary(self, batch: List[Dict[str, Any]], scope: str) -> str:
        """从 MaiBot 既有摘要中收集可抽取文本。

        优先读取 Maisaka 上下文压缩摘要；其次取本轮消息作为兜底材料。
        不调用摘要模型，不重复生成摘要。

        Args:
            batch: 该作用域待学习消息。
            scope: 当前学习作用域（``platform:user_id``），用于**精确**定位摘要目录。

        Returns:
            str: 供抽取使用的摘要文本。
        """

        cfg = self._cfg
        if cfg is None:
            return ""

        compaction = await self._read_compaction_summary(scope)
        episodes = [entry["text"] for entry in batch[-12:] if entry.get("text")]

        if cfg.learning.source == "compaction":
            return build_summary_prompt(compaction, None)
        if cfg.learning.source == "episode":
            return build_summary_prompt(None, episodes)
        return build_summary_prompt(compaction, episodes)

    async def _read_compaction_summary(self, scope: str) -> Optional[Dict[str, Any]]:
        """读取**属于该作用域**的最新上下文压缩摘要。

        MaiBot 把摘要按会话分目录存放，目录名为
        ``{platform}_{chat_type}_{id}``（如 ``qq_private_123456789``）。
        必须按目录精确匹配：早期实现全局取 mtime 最新的文件，会把别人的私聊
        甚至群聊摘要当成当前用户的事实来源，属于跨作用域泄漏，因此这里收紧为
        只在该作用域自己的目录内选最新。

        Args:
            scope: 学习作用域（``platform:user_id``）。

        Returns:
            Optional[Dict[str, Any]]: 摘要状态字典；没有可用文件时返回 None。
        """

        try:
            root = self._instance_root()
        except Exception:
            return None

        dir_name = compaction_dir_name(scope)
        if not dir_name:
            return None

        latest: Optional[Path] = None
        latest_mtime = 0.0
        patterns = [
            f"bots/*/logs/maisaka_prompt/context_compaction/{dir_name}/*.json",
            f"bots/*/logs/maisaka_prompt/context_compaction/{dir_name}/**/*.json",
            f"data/*/logs/maisaka_prompt/context_compaction/{dir_name}/*.json",
            f"data/*/logs/maisaka_prompt/context_compaction/{dir_name}/**/*.json",
        ]
        for pattern in patterns:
            for path in root.glob(pattern):
                # 双保险：确认路径中确实带有该作用域目录
                if dir_name not in path.parts:
                    continue
                try:
                    mtime = path.stat().st_mtime
                except Exception:
                    continue
                if mtime > latest_mtime:
                    latest_mtime = mtime
                    latest = path

        if latest is None:
            return None

        import json

        try:
            data = json.loads(latest.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None

        # 兼容几种可能的键名
        for key in ("conversation_state", "state", "summary", "result"):
            value = data.get(key)
            if isinstance(value, dict):
                return value
        return data if any(key in data for key in ("topics", "background", "progress", "pending", "agreements")) else None

    async def _safe_rebuild_vectors(self, key: str = "") -> None:
        """后台重建向量，失败只记日志。"""

        targets = [key] if key else list(self._vectors)
        for scope in targets:
            manager = self._vectors.get(scope)
            if manager is None:
                continue
            try:
                result = await manager.rebuild()
                if not result.get("ok"):
                    self._log_debug(f"向量重建未完成[{scope}]: {result}")
            except Exception as exc:
                self._log_debug(f"向量重建异常[{scope}]: {exc}")

    async def _bootstrap_vectors(self) -> None:
        """启动时按需补齐向量。"""

        if self._embedding is None or not self._embedding.ready:
            return
        await self._safe_rebuild_vectors()

    # ══════════════════════════════════════════════════════════
    # 合规检测
    # ══════════════════════════════════════════════════════════

    async def _run_preflight(self) -> None:
        """检测主程序黑话/表达学习是否仍对白名单私聊开启。"""

        cfg = self._cfg
        if cfg is None:
            return

        scopes = self._allowed_scopes()
        if not scopes:
            return

        try:
            jargon_section = await self.ctx.config.get("jargon", {})
        except Exception:
            jargon_section = {}
        try:
            expression_section = await self.ctx.config.get("expression", {})
        except Exception:
            expression_section = {}

        merged_conflicts: List[Any] = []
        blocked_any = False
        for platform, user_id in scopes:
            result = check_conflicts(
                jargon_section,
                expression_section,
                platform,
                user_id,
                cfg.preflight.check_jargon,
                cfg.preflight.check_expression,
            )
            merged_conflicts.extend(result.conflicts)
            if should_block(result, cfg.preflight.mode):
                blocked_any = True

        from engrave_core.preflight import PreflightResult

        aggregate = PreflightResult(
            ok=not merged_conflicts,
            conflicts=merged_conflicts,
            checked=True,
        )
        self._state.last_preflight_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self._preflight_result = aggregate

        self._state.blocked_reason = (
            "检测到黑话学习仍开启（preflight.mode = block）" if blocked_any else ""
        )

        if merged_conflicts:
            now = time.time()
            interval = max(1, int(cfg.preflight.remind_interval_hours)) * 3600
            if now - self._state.last_remind_at >= interval:
                self._state.last_remind_at = now
                paths = "；".join(conflict.path for conflict in merged_conflicts)
                self._log_warning(
                    "建议关闭主程序自带的黑话/表达学习，否则会与本插件互相污染：" + paths
                )
            if blocked_any:
                self._log_warning("学习管线已按 block 模式暂停；已有刻印的召回不受影响")

    # ══════════════════════════════════════════════════════════
    # Tool
    # ══════════════════════════════════════════════════════════

    @Tool(
        "engrave_lookup",
        description="查询私聊记忆中已刻印的事实（含原话与时间）",
        parameters=[
            ToolParameterInfo(
                name="query",
                param_type=ToolParamType.STRING,
                description="要查询的关键词或问题",
                required=True,
            )
        ],
        chat_scope="private",
    )
    async def tool_engrave_lookup(self, query: str = "", **kwargs: Any) -> Dict[str, Any]:
        """按关键词检索刻印条目。

        只允许白名单私聊调用；作用域由宿主注册表回查确认，
        不信任模型参数中的身份字段。
        """

        if not self._enabled():
            return {"success": False, "content": "插件未启用"}

        identity = await self._resolve_scope_from_tool(kwargs)
        recaller = self._recallers.get(identity.scope_key) if identity else None
        if recaller is None:
            return {"success": False, "content": "当前会话不在白名单内，拒绝访问记忆。"}

        hits = await recaller.search(str(query or ""))
        if not hits:
            return {"success": True, "content": "没有找到相关的已刻印记忆。"}

        lines = []
        for hit in hits:
            item = hit.item
            date = (item.first_seen or "")[:10]
            lines.append(f"- {item.title}：{item.canonical}" + (f"（{date}）" if date else ""))
            if item.verbatim:
                lines.append(f"  原话：「{item.verbatim}」")
        return {"success": True, "content": "\n".join(lines)}

    @Tool(
        "engrave_pin",
        description="把一条已刻印记忆标记为不可撤回（depth 5），永久保留",
        parameters=[
            ToolParameterInfo(
                name="title",
                param_type=ToolParamType.STRING,
                description="要标记的刻印标题或关键词",
                required=True,
            )
        ],
        chat_scope="private",
    )
    async def tool_engrave_pin(self, title: str = "", **kwargs: Any) -> Dict[str, Any]:
        """把匹配到的条目提到 depth 5。

        只允许白名单私聊调用，作用域经宿主注册表回查确认。
        """

        if not self._enabled():
            return {"success": False, "content": "插件未启用"}
        if self._cfg is not None and not self._cfg.engrave.pin.enabled:
            return {
                "success": False,
                "content": "不可撤回刻印已在插件配置中关闭（engrave.pin.enabled = false），最高只能到 depth 4。",
            }

        identity = await self._resolve_scope_from_tool(kwargs)
        store = self._stores.get(identity.scope_key) if identity else None
        recaller = self._recallers.get(identity.scope_key) if identity else None
        if store is None or recaller is None:
            return {"success": False, "content": "当前会话不在白名单内，拒绝访问记忆。"}

        hits = await recaller.search(str(title or ""))
        if not hits:
            return {"success": False, "content": "没有找到匹配的刻印记忆，无法标记。"}

        item = hits[0].item
        item.depth = 5
        item.was_pinned = True
        await store.upsert(item)

        pin_count = sum(1 for entry in store.all_items() if entry.active and entry.depth >= 5)
        threshold = int(self._cfg.engrave.pin.warn_threshold) if self._cfg else 20
        reminder = ""
        if pin_count > threshold:
            reminder = f"\n提示：已有 {pin_count} 条不可撤回刻印，建议定期清理。"

        return {"success": True, "content": f"已标记「{item.title}」为不可撤回刻印。{reminder}"}

    @Tool(
        "engrave_forget",
        description="忘记一条已刻印的记忆（软删除，可从备份恢复）",
        parameters=[
            ToolParameterInfo(
                name="title",
                param_type=ToolParamType.STRING,
                description="要忘记的刻印标题或关键词",
                required=True,
            )
        ],
        chat_scope="private",
    )
    async def tool_engrave_forget(self, title: str = "", **kwargs: Any) -> Dict[str, Any]:
        """软删除匹配到的条目。

        只允许白名单私聊调用；永久记忆（depth 5）需要显式二次确认，
        避免一句话把不可撤回的记忆删掉。
        """

        if not self._enabled():
            return {"success": False, "content": "插件未启用"}

        identity = await self._resolve_scope_from_tool(kwargs)
        store = self._stores.get(identity.scope_key) if identity else None
        recaller = self._recallers.get(identity.scope_key) if identity else None
        if store is None or recaller is None:
            return {"success": False, "content": "当前会话不在白名单内，拒绝访问记忆。"}

        hits = await recaller.search(str(title or ""))
        if not hits:
            return {"success": False, "content": "没有找到匹配的刻印记忆。"}

        item = hits[0].item
        if item.depth >= 5:
            return {
                "success": False,
                "content": (
                    f"「{item.title}」是永久记忆（不可撤回），不能用忘记工具直接删除。"
                    "请在插件 WebUI 的记忆清单中确认删除，或先用 engrave_unpin 取消永久标记。"
                ),
            }

        await store.set_status(item.id, "deleted")
        return {"success": True, "content": f"已忘记「{item.title}」，原分片已备份。"}

    # ══════════════════════════════════════════════════════════
    # WebUI API
    # ══════════════════════════════════════════════════════════

    @API("webui_status", description="插件运行状态与合规检测结果", version="1")
    async def api_status(self) -> Dict[str, Any]:
        """返回顶部概览所需的全部状态。"""

        cfg = self._cfg
        ui_store = self._ui_store()
        stats = ui_store.stats() if ui_store else {}
        preflight = getattr(self, "_preflight_result", None)
        vector_summary: Dict[str, Any] = {}
        for key, manager in self._vectors.items():
            vector_summary[key] = manager.index.summary()
        return {
            "enabled": bool(cfg.plugin.enabled) if cfg else False,
            "scope": ui_store.scope_key if ui_store else ", ".join(self._scopes_label()),
            "scopes": self._ui_scopes(),
            "stats": stats,
            "embedding": self._embedding.describe() if self._embedding else {"ready": False},
            "llm": self._llm.describe() if self._llm else {"ready": False},
            "vector": vector_summary,
            "preflight": preflight.as_dict() if preflight else {"checked": False},
            "runtime": {
                "learned_cycles": self._state.learned_cycles,
                "learned_items": self._state.learned_items,
                "recall_calls": self._state.recall_calls,
                "recall_hits": self._state.recall_hits,
                "last_learn_at": self._state.last_learn_at,
                "last_learn_error": self._state.last_learn_error,
                "last_preflight_at": self._state.last_preflight_at,
                "blocked_reason": self._state.blocked_reason,
                "pending_messages": len(self._pending_messages),
                "pending_consolidation": dict(self._state.pending_consolidation),
                "consolidate_every": int(cfg.learning.consolidate_every) if cfg else 10,
            },
            "pin": {
                "enabled": bool(cfg.engrave.pin.enabled) if cfg else True,
                "count": int(stats.get("pin_count", 0)),
                "warn_threshold": int(cfg.engrave.pin.warn_threshold) if cfg else 20,
                "need_cleanup": bool(cfg) and int(stats.get("pin_count", 0)) > int(cfg.engrave.pin.warn_threshold),
            },
            "endpoints": {
                "llm_base_url": cfg.learning.llm.base_url if cfg else "",
                "llm_key": mask_key(cfg.learning.llm.api_key) if cfg else "",
                "embedding_base_url": cfg.embedding.base_url if cfg else "",
                "embedding_key": mask_key(cfg.embedding.api_key) if cfg else "",
            },
            # ── 供 WebUI 直接展示的结论型字段，避免前端自己推断 ──
            "verdict": self._build_verdict(preflight, stats),
        }

    def _build_verdict(self, preflight: Any, stats: Dict[str, Any]) -> Dict[str, Any]:
        """把零散状态归纳成「能不能用、缺什么」的结论。

        WebUI 的提示区直接读这里，省得把判断逻辑散落在前端。
        """

        cfg = self._cfg
        if cfg is None:
            return {
                "level": "warn",
                "headline": "配置尚未加载",
                "reason": "插件配置未被读取，请检查 config.toml 是否存在且格式正确。",
            }

        if not cfg.plugin.enabled:
            return {
                "level": "info",
                "headline": "插件已安装但未启用",
                "reason": "在 config.toml 中把 plugin.enabled 改为 true 后重载插件即可开始工作。",
            }

        if not self._stores:
            return {
                "level": "warn",
                "headline": "没有可用的私聊作用域",
                "reason": "scope.allow_users 为空且 fail_closed=true，插件不会学习或召回任何私聊。",
            }

        blocked = self._state.blocked_reason
        if blocked:
            return {
                "level": "danger",
                "headline": "学习管线已暂停",
                "reason": blocked + "。已有刻印的召回不受影响。",
            }

        jargon = getattr(preflight, "jargon_conflicts", []) if preflight is not None else []
        if jargon:
            return {
                "level": "danger",
                "headline": "建议先关闭主程序黑话学习",
                "reason": (
                    "主程序的 jargon.learning_list 仍对本私聊开启，会与本插件的记忆互相污染。"
                    "请在 config/bot_config.toml 中把对应条目的 learn 与 use 改为 false。"
                ),
            }

        embedding_ready = bool(self._embedding and self._embedding.ready)
        llm_ready = bool(self._llm and self._llm.ready)
        if not embedding_ready and not llm_ready:
            return {
                "level": "warn",
                "headline": "两个模型都未配置",
                "reason": (
                    "嵌入与学习用 LLM 都留空：插件不会学习新记忆，"
                    "但已有刻印仍可召回（走关键词检索）。"
                ),
            }
        if not llm_ready:
            return {
                "level": "warn",
                "headline": "学习用 LLM 未配置",
                "reason": "不会产生新刻印；已有记忆仍可召回。填好 learning.llm 后即可开始学习。",
            }
        if not embedding_ready:
            return {
                "level": "info",
                "headline": "嵌入模型未配置，语义检索已降级",
                "reason": "召回会退化为关键词匹配，功能可用但不够精准。填好 embedding 后可自动升级。",
            }

        total = int(stats.get("active", 0))
        if total == 0:
            return {
                "level": "info",
                "headline": "配置齐全，等待第一批记忆",
                "reason": (
                    "满足节流条件后会自动从摘要中提炼事实。"
                    "也可在私聊里直接让 bot「记住」某件事。"
                ),
            }

        return {
            "level": "ok",
            "headline": "运行正常",
            "reason": f"当前已刻印 {total} 条记忆，语义检索可用。",
        }

    @API("webui_list", description="列出刻印条目", version="1")
    async def api_list(self, limit: int = 100, status: str = "active") -> Dict[str, Any]:
        """按状态列出刻印条目。"""

        store = self._ui_store()
        if store is None:
            return {"items": [], "total": 0}

        items = store.all_items()
        if status and status != "all":
            items = [item for item in items if item.status == status]
        items.sort(key=lambda item: (item.depth, item.last_seen), reverse=True)
        sliced = items[: max(1, int(limit))]
        return {
            "items": [item.to_dict() for item in sliced],
            "total": len(items),
        }

    @API("webui_search", description="按关键词检索刻印", version="1")
    async def api_search(self, query: str = "", limit: int = 10) -> Dict[str, Any]:
        """检索并返回命中的条目与得分。"""

        recaller = self._active_recaller()
        if recaller is None:
            return {"hits": []}
        hits = await recaller.search(str(query or ""))
        return {
            "hits": [
                {
                    "score": round(hit.score, 4),
                    "path": hit.path,
                    "item": hit.item.to_dict(),
                }
                for hit in hits[: max(1, int(limit))]
            ]
        }

    @API("webui_health", description="测试嵌入与 LLM 连通性", version="1")
    async def api_health(self) -> Dict[str, Any]:
        """对嵌入与 LLM 各发一次探针请求。"""

        result: Dict[str, Any] = {"embedding": {}, "llm": {}}
        if self._embedding is not None:
            result["embedding"] = await self._embedding.health_check()
        if self._llm is not None:
            if not self._llm.ready:
                result["llm"] = {"ok": False, "error": "未配置"}
            else:
                reply = await self._llm.complete("你是一个连通性测试助手。", "回复 OK 两个字母。")
                result["llm"] = {
                    "ok": reply.ok,
                    "error": reply.error,
                    "latency_ms": round(reply.latency_ms, 1),
                    "sample": reply.text[:50],
                }
        return result

    @API("webui_rebuild_vectors", description="重建向量索引", version="1")
    async def api_rebuild_vectors(self) -> Dict[str, Any]:
        """触发全量向量重建。"""

        if not self._vectors:
            return {"ok": False, "error": "向量模块未就绪"}
        result: Dict[str, Any] = {"ok": True, "scopes": {}}
        for key, manager in self._vectors.items():
            result["scopes"][key] = await manager.rebuild()
        return result

    @API("webui_diagnostics", description="诊断行：向量分片状态与模型配置", version="1")
    async def api_diagnostics(self) -> Dict[str, Any]:
        """返回诊断页所需的表格数据与提示。

        WebUI 的表格只接受扁平数组，因此把嵌套状态摊平成 rows。
        """

        rows: List[Dict[str, Any]] = []
        cfg = self._cfg
        diag_store = self._ui_store()

        for key, manager in self._vectors.items():
            summary = manager.index.summary()
            if not summary:
                rows.append(
                    {
                        "name": f"{key} / 向量",
                        "state": "empty",
                        "detail": "尚未构建向量索引，检索将走关键词降级",
                        "value": "0",
                    }
                )
            for kind, state in summary.items():
                status = str(state.get("status") or "")
                detail_map = {
                    "ready": "语义检索可用",
                    "missing": "向量文件不存在，将自动构建或走关键词检索",
                    "stale": str(state.get("reason") or "模型或维度已变更，需重建"),
                    "corrupt": str(state.get("reason") or "向量文件损坏，已自动降级为关键词检索"),
                    "empty": "尚未构建",
                }
                rows.append(
                    {
                        "name": f"{key} / {kind}",
                        "state": status,
                        "detail": detail_map.get(status, str(state.get("reason") or "")),
                        "value": str(state.get("count") or 0),
                    }
                )

        if self._embedding is not None:
            emb = self._embedding.describe()
            rows.append(
                {
                    "name": "嵌入模型",
                    "state": "ready" if emb.get("ready") else "missing",
                    "detail": (
                        f"{emb.get('model') or '未填写模型名'} @ {emb.get('url') or '未填写 base_url'}"
                        if emb.get("ready")
                        else "未配置：语义检索不可用，插件自动使用关键词检索（功能不受影响）"
                    ),
                    "value": str(emb.get("dimension") or 0),
                }
            )

        if self._llm is not None:
            llm = self._llm.describe()
            rows.append(
                {
                    "name": "学习用 LLM",
                    "state": "ready" if llm.get("ready") else "missing",
                    "detail": (
                        f"{llm.get('model')} @ {llm.get('url')}"
                        if llm.get("ready")
                        else "未配置：学习管线不会启动，已有刻印仍可正常召回"
                    ),
                    "value": "0",
                }
            )

        return {
            "rows": rows,
            "scope": diag_store.scope_key if diag_store else "",
            "scopes": self._ui_scopes(),
            "storage_dir": cfg.storage.dir if cfg else "",
        }

    @API("webui_disable_item", description="停用单条刻印（保留数据，不再召回）", version="1")
    async def api_disable_item(self, item_id: str = "") -> Dict[str, Any]:
        """把条目状态改为 disabled。"""

        return await self._set_status_internal(item_id, "disabled")

    @API("webui_enable_item", description="恢复单条刻印", version="1")
    async def api_enable_item(self, item_id: str = "") -> Dict[str, Any]:
        """把条目状态改回 active。"""

        return await self._set_status_internal(item_id, "active")

    @API("webui_delete_item", description="软删除单条刻印（可从备份恢复）", version="1")
    async def api_delete_item(self, item_id: str = "") -> Dict[str, Any]:
        """把条目状态改为 deleted。"""

        return await self._set_status_internal(item_id, "deleted")

    async def _set_status_internal(self, item_id: str, status: str) -> Dict[str, Any]:
        store = self._ui_store()
        if store is None:
            return {"ok": False, "error": "存储未就绪"}
        if not validate_item_id(str(item_id or "")):
            return {"ok": False, "error": "非法的条目 ID"}
        changed = await store.set_status(item_id, status)
        return {"ok": changed, "status": status}

    @API("webui_storage_files", description="列出存储目录中的 TOML 分片文件", version="1")
    async def api_storage_files(self) -> Dict[str, Any]:
        """列出当前作用域的存储文件，供用户直接检查与删除。

        只暴露插件自己数据目录下的 ``.toml`` 与 ``.vec.json`` 文件，
        附带大小、修改时间和条目数，方便用户判断哪一片可以清理。
        """

        store = self._ui_store()
        if store is None:
            return {"files": [], "dir": "", "error": "存储未就绪"}

        directory = store.directory
        rows: List[Dict[str, Any]] = []
        if directory.exists():
            for path in sorted(directory.rglob("*")):
                if not path.is_file():
                    continue
                if path.suffix not in (".toml", ".json", ".bin"):
                    continue
                try:
                    stat = path.stat()
                except Exception:
                    continue
                relative = path.relative_to(directory).as_posix()
                item_count = 0
                if path.suffix == ".toml":
                    item_count = _count_toml_items(path)
                rows.append(
                    {
                        "path": relative,
                        "size_kb": round(stat.st_size / 1024, 1),
                        "modified": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
                        "items": item_count,
                        "kind": "记忆分片" if path.suffix == ".toml" else "向量索引",
                    }
                )

        return {
            "files": rows,
            "dir": str(directory),
            "total": len(rows),
        }

    @API("webui_read_toml", description="读取指定 TOML 分片的原始内容", version="1")
    async def api_read_toml(self, path: str = "") -> Dict[str, Any]:
        """读取某个分片文件的原文，便于用户核对内容。

        只允许读取插件数据目录内的 ``.toml``，拒绝任何越权路径。
        """

        store = self._ui_store()
        if store is None:
            return {"ok": False, "error": "存储未就绪"}

        target = _safe_resolve(store.directory, path)
        if target is None:
            return {"ok": False, "error": "非法的文件路径"}
        if target.suffix != ".toml":
            return {"ok": False, "error": "只允许查看 .toml 分片"}
        if not target.exists():
            return {"ok": False, "error": "文件不存在"}

        try:
            content = target.read_text(encoding="utf-8")
        except Exception as exc:
            return {"ok": False, "error": f"读取失败: {exc}"}
        if len(content) > 200_000:
            content = content[:200_000] + "\n…（内容过长已截断）"

        return {
            "ok": True,
            "path": target.relative_to(store.directory).as_posix(),
            "content": content,
            "lines": content.count("\n") + 1,
        }

    @API("webui_delete_shard", description="删除一个分片文件（自动备份）", version="1")
    async def api_delete_shard(self, path: str = "", confirm: str = "") -> Dict[str, Any]:
        """删除整个分片文件。

        危险操作：分片是该类型记忆的全部内容。要求 ``confirm`` 与文件名一致，
        删除前复制到 ``backup/`` 目录。
        """

        store = self._ui_store()
        if store is None:
            return {"ok": False, "error": "存储未就绪"}

        target = _safe_resolve(store.directory, path)
        if target is None or target.suffix != ".toml":
            return {"ok": False, "error": "非法的文件路径"}
        if not target.exists():
            return {"ok": False, "error": "文件不存在"}
        if target.name == "manifest.toml":
            return {"ok": False, "error": "manifest.toml 由插件维护，不能直接删除"}

        if str(confirm).strip() != target.name:
            return {
                "ok": False,
                "error": f"确认失败：请在 confirm 中填写文件名 {target.name}",
            }

        backup_dir = store.directory.parent.parent / "backup" / datetime.now().strftime("%Y%m%d-%H%M%S")
        try:
            backup_dir.mkdir(parents=True, exist_ok=True)
            import shutil as _shutil

            _shutil.copy2(target, backup_dir / target.name)
        except Exception as exc:
            return {"ok": False, "error": f"备份失败，已取消删除: {exc}"}

        try:
            target.unlink()
        except Exception as exc:
            return {"ok": False, "error": f"删除失败: {exc}"}

        # 删除后立即重载，让内存与磁盘一致
        try:
            await store.load()
        except Exception:
            pass

        return {"ok": True, "removed": target.name, "backup": str(backup_dir)}

    @API("webui_pin_items", description="列出永久记忆，供删除前警告使用", version="1")
    async def api_pin_items(self) -> Dict[str, Any]:
        """返回所有 depth 5 的永久记忆清单。"""

        store = self._ui_store()
        if store is None:
            return {"items": [], "count": 0}
        items = [
            item
            for item in store.all_items()
            if item.active and (item.depth >= 5 or item.was_pinned)
        ]
        items.sort(key=lambda item: item.first_seen)
        return {
            "items": [
                {
                    "id": item.id,
                    "title": item.title,
                    "kind": item.kind,
                    "canonical": item.canonical,
                    "first_seen": item.first_seen,
                }
                for item in items
            ],
            "count": len(items),
        }

    @API("webui_hard_delete_item", description="永久删除单条记忆（永久记忆需二次确认）", version="1")
    async def api_hard_delete_item(self, item_id: str = "", confirm: str = "") -> Dict[str, Any]:
        """永久删除单条记忆。

        若该条目是永久记忆（depth 5 或曾 pin），必须让 ``confirm`` 等于条目 ID
        才执行，避免误删共同记忆；其余条目同样会先备份。
        """

        store = self._ui_store()
        if store is None:
            return {"ok": False, "error": "存储未就绪"}
        if not validate_item_id(str(item_id or "")):
            return {"ok": False, "error": "非法的条目 ID"}

        item = store.get(item_id)
        if item is None:
            return {"ok": False, "error": "条目不存在"}

        is_permanent = item.depth >= 5 or item.was_pinned
        if is_permanent and str(confirm).strip() != item_id:
            return {
                "ok": False,
                "permanent": True,
                "error": (
                    f"「{item.title}」是永久记忆。永久删除不可撤销，"
                    f"请在 confirm 中再次输入条目 ID 以确认。"
                ),
            }

        try:
            removed = await store.hard_delete(item_id)
        except Exception as exc:
            return {"ok": False, "permanent": is_permanent, "error": str(exc)}
        return {"ok": removed, "permanent": is_permanent}

    @API("webui_clear_confirmed", description="清空当前私聊全部刻印（已确认，自动备份）", version="1")
    async def api_clear_confirmed(self) -> Dict[str, Any]:
        """清空当前作用域。

        与 ``webui_clear`` 的区别：不要求手动输入确认串，改由 WebUI 的
        danger 操作确认对话框承担确认职责；清空前仍会自动备份。
        """

        store = self._ui_store()
        if store is None:
            return {"ok": False, "error": "存储未就绪"}
        try:
            count = await store.clear_all()
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "removed": count}

    @API("webui_set_status", description="停用/启用/删除单条刻印", version="1")
    async def api_set_status(self, item_id: str = "", status: str = "disabled") -> Dict[str, Any]:
        """变更单条状态；status 支持 active/disabled/deleted。"""

        store = self._ui_store()
        if store is None:
            return {"ok": False, "error": "存储未就绪"}
        if not validate_item_id(item_id):
            return {"ok": False, "error": "非法的条目 ID"}
        if status not in ("active", "disabled", "deleted", "retracted"):
            return {"ok": False, "error": "不支持的状态"}
        changed = await store.set_status(item_id, status)
        return {"ok": changed}

    @API("webui_hard_delete", description="永久删除单条刻印（先备份）", version="1")
    async def api_hard_delete(self, item_id: str = "") -> Dict[str, Any]:
        """硬删除一条刻印。"""

        store = self._ui_store()
        if store is None:
            return {"ok": False, "error": "存储未就绪"}
        if not validate_item_id(item_id):
            return {"ok": False, "error": "非法的条目 ID"}
        try:
            return {"ok": await store.hard_delete(item_id)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    @API("webui_clear", description="清空当前私聊的全部刻印（先备份）", version="1")
    async def api_clear(self, confirm: str = "") -> Dict[str, Any]:
        """清空当前作用域；需传 confirm=对象 ID 才执行。"""

        store = self._ui_store()
        if store is None:
            return {"ok": False, "error": "存储未就绪"}
        expected = store.scope_key.split(":")[-1]
        if str(confirm).strip() != expected:
            return {"ok": False, "error": f"确认失败：请在 confirm 中填写 {expected}"}
        try:
            count = await store.clear_all()
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "removed": count}

    # ══════════════════════════════════════════════════════════
    # 内部工具
    # ══════════════════════════════════════════════════════════

    def _enabled(self) -> bool:
        """插件是否处于可运行状态。"""

        return bool(self._cfg and self._cfg.plugin.enabled and self._stores)

    @staticmethod
    def _query_embed_budget(cfg: EngraveConfig) -> int:
        """给查询嵌入分配的毫秒预算。

        总召回预算的六成留给嵌入，其余留给向量点积与渲染；
        至少 60ms，否则首次查询几乎必然超时。
        """

        total = max(50, int(cfg.recall.timeout_ms))
        return max(60, int(total * 0.6))

    def _active_recaller(self) -> Optional[Recaller]:
        """返回一个可用的召回器，仅用于单作用域场景的只读展示。

        多作用域时不返回「随便挑一个」的结果——那会把别人的记忆展示给当前用户。
        所有面向会话的读写都必须走 ``_resolve_scope()`` 后按 ``scope_key`` 精确取库。
        """

        if len(self._recallers) == 1:
            return next(iter(self._recallers.values()))
        return None

    def _ui_store(self, scope: str = "") -> Optional[EngraveStore]:
        """为 WebUI 选择目标库。

        多白名单场景下 WebUI 调用方可能没有会话上下文，因此按以下顺序选取：
        显式传入的 ``scope`` → 唯一库 → 首个库。仅用于管理面板展示与运维操作，
        不影响会话内的召回/注入隔离（那部分始终按会话身份精确取库）。

        Args:
            scope: 可选的 ``platform:user_id``。

        Returns:
            Optional[EngraveStore]: 目标库；没有任何库时返回 None。
        """

        key = str(scope or "").strip()
        if key and key in self._stores:
            return self._stores[key]
        if len(self._stores) == 1:
            return next(iter(self._stores.values()))
        if self._stores:
            return next(iter(self._stores.values()))
        return None

    def _ui_scopes(self) -> List[str]:
        """返回全部作用域键，供管理面板展示多库信息。"""

        return sorted(self._stores.keys())

    def _scopes_label(self) -> List[str]:
        """作用域键的展示用别名（与 ``_ui_scopes`` 同源，便于日志与状态输出）。"""

        return self._ui_scopes()

    def _safe_config_data(self) -> Dict[str, Any]:
        """安全读取配置字典。"""

        try:
            return dict(self.get_plugin_config_data())
        except Exception:
            return {}

    def _primary_scope(self) -> Optional[tuple[str, str]]:
        """取第一个白名单私聊作为默认作用域。"""

        scopes = self._allowed_scopes()
        return scopes[0] if scopes else None

    def _allowed_scopes(self) -> List[tuple[str, str]]:
        """解析白名单为 (platform, user_id) 列表。

        条目格式 ``platform:user_id``；非法条目直接跳过。
        列表为空且 ``fail_closed=True`` 时返回空，插件不学习也不召回。
        """

        cfg = self._cfg
        if cfg is None:
            return []
        scopes: List[tuple[str, str]] = []
        for entry in cfg.scope.allow_users or []:
            text = str(entry or "").strip()
            if ":" not in text:
                continue
            platform, _, user_id = text.partition(":")
            platform = platform.strip()
            user_id = user_id.strip()
            if platform and user_id:
                scopes.append((platform, user_id))
        return scopes

    async def _resolve_scope(self, session_id: str) -> Optional[StreamIdentity]:
        """解析并校验 session_id 是否属于白名单私聊。

        绝不根据 session_id 前缀猜测身份：必须回查宿主会话注册表。
        解析失败、是群聊、或不在白名单内时一律返回 None（fail-closed）。

        Args:
            session_id: 宿主给出的会话 ID。

        Returns:
            Optional[StreamIdentity]: 校验通过的身份，否则 None。
        """

        cfg = self._cfg
        if cfg is None or self._scope_resolver is None:
            return None
        allowed = [f"{p}:{u}" for p, u in self._allowed_scopes()]
        if not allowed:
            return None
        return await self._scope_resolver.resolve_allowed(session_id, allowed)

    async def _resolve_scope_from_tool(
        self, args: Dict[str, Any]
    ) -> Optional[StreamIdentity]:
        """从工具参数解析并校验作用域。

        工具参数由模型构造，其中 ``user_id`` 不可信；只把 ``stream_id`` 当索引，
        再用宿主注册表中的身份做判定。

        Args:
            args: 工具收到的原始参数。

        Returns:
            Optional[StreamIdentity]: 校验通过的身份，否则 None。
        """

        cfg = self._cfg
        if cfg is None or self._scope_resolver is None:
            return None
        allowed = [f"{p}:{u}" for p, u in self._allowed_scopes()]
        if not allowed:
            return None
        return await self._scope_resolver.resolve_from_tool_args(args, allowed)

    def _resolve_root(self, configured: str) -> Path:
        """把配置中的相对路径解析为实例内的绝对路径。"""

        path = Path(str(configured or "data/plugins/private-deep-engrave"))
        if path.is_absolute():
            return path
        try:
            return self._instance_root() / path
        except Exception:
            return Path.cwd() / path

    def _instance_root(self) -> Path:
        """推断 MaiBot 实例根目录。

        判定必须足够严格：``plugins/`` 目录下通常也有 ``data/`` 子目录
        （适配器缓存等），若只检查 ``config`` 或 ``data`` 是否存在，
        会把插件目录本身误判成实例根，导致记忆写进 ``plugins/data/``。

        因此按强度依次判定：

        1. 同时存在 ``config/bot_config.toml`` 与 ``data/`` —— 最可信；
        2. 存在 ``config/bot_config.toml``；
        3. 存在 ``config/model_config.toml``；
        4. 回退到当前工作目录。

        Returns:
            Path: 实例根目录。
        """

        current = Path(__file__).resolve()
        for parent in current.parents:
            if (parent / "config" / "bot_config.toml").exists() and (parent / "data").exists():
                return parent
        for parent in current.parents:
            if (parent / "config" / "bot_config.toml").exists():
                return parent
        for parent in current.parents:
            if (parent / "config" / "model_config.toml").exists():
                return parent
        return Path.cwd()

    def _spawn(self, coro: Any) -> None:
        """安全地创建后台任务。

        ``on_config_update`` 等回调是同步方法，可能在无运行中事件循环时被调用
        （例如单元测试或 Host 的非异步路径），此时 ``create_task`` 会抛
        ``RuntimeError``。这里做兜底：没有循环就把协程就地关闭，避免
        "coroutine was never awaited" 告警。

        Args:
            coro: 待执行的协程对象。
        """

        try:
            asyncio.get_running_loop().create_task(coro)
        except RuntimeError:
            close = getattr(coro, "close", None)
            if callable(close):
                close()

    def _log_info(self, message: str) -> None:
        try:
            self.ctx.logger.info(f"[private-deep-engrave] {message}")
        except Exception:
            pass

    def _log_warning(self, message: str) -> None:
        try:
            self.ctx.logger.warning(f"[private-deep-engrave] {message}")
        except Exception:
            pass

    def _log_debug(self, message: str) -> None:
        try:
            self.ctx.logger.debug(f"[private-deep-engrave] {message}")
        except Exception:
            pass


def _safe_resolve(base: Path, relative: str) -> Optional[Path]:
    """在基准目录内安全解析相对路径，拒绝越权。

    Args:
        base: 允许访问的根目录。
        relative: 用户提供的相对路径。

    Returns:
        Optional[Path]: 合法时返回绝对路径，否则 None。
    """

    text = str(relative or "").strip()
    if not text:
        return None
    try:
        candidate = (base / text).resolve()
        root = base.resolve()
    except Exception:
        return None
    if candidate == root or root not in candidate.parents:
        return None
    return candidate


def _count_toml_items(path: Path) -> int:
    """统计 TOML 分片中的条目数量。"""

    try:
        import tomllib

        with path.open("rb") as handle:
            data = tomllib.load(handle)
        items = data.get("item")
        return len(items) if isinstance(items, list) else 0
    except Exception:
        return 0


def create_plugin() -> PrivateDeepEngravePlugin:
    """1.x 入口：返回插件实例。

    0.x 宿主不会调用此函数（它靠 ``@register_plugin`` 装饰的类注册），
    因此这里额外完成 legacy 侧的注册，使两种宿主都能加载同一份目录。
    """

    if not _SDK_AVAILABLE:
        _register_legacy()
    return PrivateDeepEngravePlugin()


# ── 0.x 兼容入口 ────────────────────────────────────────────────
_LEGACY_REGISTERED = False


def _register_legacy() -> None:
    """在 0.x 宿主中注册插件类。

    仅当 ``src.plugin_system`` 可用时执行；注册失败只记日志，不影响 1.x。
    """

    global _LEGACY_REGISTERED
    if _LEGACY_REGISTERED:
        return

    try:
        from engrave_core.legacy_shim import register_legacy_plugin

        register_legacy_plugin(__name__, _PLUGIN_DIR)
        _LEGACY_REGISTERED = True
    except Exception as exc:  # pragma: no cover - 仅 0.x
        try:
            __import__("logging").getLogger("private_deep_engrave").debug(
                f"legacy 注册跳过（非 0.x 环境）: {exc}"
            )
        except Exception:
            pass


# 0.x 会用 spec_from_file_location 直接 exec 本模块，此时不会走到 create_plugin，
# 因此模块级也尝试一次注册。
if not _SDK_AVAILABLE:
    _register_legacy()
