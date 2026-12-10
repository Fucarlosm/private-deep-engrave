"""会话身份解析与作用域校验。

隔离是本插件最重要的安全边界：记忆按私聊对象分库存储，一旦作用域判断错误，
就会把 A 的记忆注入给 B，或把群聊内容当成私聊事实学习。

宿主可用信息：
* ``before_model_request`` 只给 ``session_id``（随机哈希，自身不含身份信息）；
* 工具调用会额外注入 ``stream_id`` / ``chat_id`` / ``user_id`` / ``platform`` / ``group_id``。

因此身份不能从参数推断，必须向宿主查询会话注册表。
这里使用 ``chat.get_private_streams``（manifest 已声明）获取私聊会话的
``session_id`` 与 ``platform`` / ``user_id`` 权威对应关系。

不使用 ``chat.get_all_streams``：宿主按 manifest 声明的能力发放权限令牌，
未声明的能力调用会被拒绝，误用会让身份解析永久失败、核心功能整体不可用。
该私聊专用接口本身不返回群聊，等于在数据源层面就完成了会话类型过滤。

原则：**无法确定作用域时一律拒绝**，不做「大概率是对的」的猜测。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple


@dataclass(frozen=True, slots=True)
class StreamIdentity:
    """一次会话的权威身份。"""

    session_id: str
    platform: str
    user_id: str
    group_id: str
    chat_type: str  # private | group

    @property
    def is_private(self) -> bool:
        return self.chat_type == "private" and not self.group_id

    @property
    def scope_key(self) -> str:
        """私聊隔离键，形如 ``qq:123456789``。"""

        return f"{self.platform}:{self.user_id}"


class ScopeResolver:
    """把 session_id 解析为可信身份，并按白名单判定是否允许访问。

    解析结果带缓存，避免每次回复都打一次宿主能力调用；缓存可被显式失效。
    """

    def __init__(self, chat_capability: Any = None) -> None:
        """初始化解析器。

        Args:
            chat_capability: 宿主 ``ctx.chat`` 能力代理；为 None 时永远无法解析。
        """

        self._chat = chat_capability
        self._cache: Dict[str, Optional[StreamIdentity]] = {}

    def _remember(self, session_id: str, identity: Optional[StreamIdentity]) -> None:
        self._cache[session_id] = identity

    def invalidate(self) -> None:
        """清空缓存。配置或会话表变化后调用。"""

        self._cache.clear()

    async def resolve(self, session_id: str) -> Optional[StreamIdentity]:
        """把 session_id 解析为可信身份。

        Args:
            session_id: 宿主提供的会话 ID。

        Returns:
            Optional[StreamIdentity]: 解析成功返回身份；无法确定时返回 None。
        """

        key = str(session_id or "").strip()
        if not key:
            return None
        if key in self._cache:
            return self._cache[key]

        identity = await self._fetch(key)
        self._remember(key, identity)
        return identity

    async def _fetch(self, session_id: str) -> Optional[StreamIdentity]:
        """向宿主会话注册表查询身份。

        只调用 manifest 中已声明的 ``chat.get_private_streams``：
        宿主按声明能力发放权限令牌，未声明的能力调用会被直接拒绝
        （``E_CAPABILITY_DENIED``），因此不能使用 ``get_all_streams``。

        该接口本身只返回私聊流，天然排除群聊；若目标 session 不在其中，
        说明它属于群聊或已不存在，两种情况下都应拒绝访问。
        """

        if self._chat is None:
            return None

        try:
            raw = await self._chat.get_private_streams()
        except Exception:
            return None

        streams = _extract_streams(raw)
        if not streams:
            return None

        for item in streams:
            if str(item.get("session_id") or item.get("stream_id") or "") != session_id:
                continue
            platform = str(item.get("platform") or "").strip()
            user_id = str(item.get("user_id") or "").strip()
            group_id = str(item.get("group_id") or "").strip()
            chat_type = str(item.get("chat_type") or "").strip().lower()
            is_group_flag = item.get("is_group_session")
            if not chat_type:
                chat_type = "group" if (group_id or is_group_flag) else "private"
            # 只信任私聊：即便接口谎报，群聊身份也一律拒绝
            if chat_type != "private" or group_id:
                return None
            # 私聊必须有 user_id 才能构成有效作用域
            if not user_id:
                return None
            return StreamIdentity(
                session_id=session_id,
                platform=platform,
                user_id=user_id,
                group_id="",
                chat_type="private",
            )
        return None

    async def resolve_allowed(
        self,
        session_id: str,
        allowed_scopes: Sequence[str],
    ) -> Optional[StreamIdentity]:
        """解析并要求该会话是白名单内的私聊。

        Args:
            session_id: 宿主提供的会话 ID。
            allowed_scopes: 形如 ``["qq:123456789"]`` 的白名单。

        Returns:
            Optional[StreamIdentity]: 命中白名单私聊时返回身份，否则 None。
        """

        identity = await self.resolve(session_id)
        if identity is None:
            return None
        if not identity.is_private:
            return None
        if identity.scope_key not in _normalize_allowed(allowed_scopes):
            return None
        return identity

    async def resolve_from_tool_args(
        self,
        args: Dict[str, Any],
        allowed_scopes: Sequence[str],
    ) -> Optional[StreamIdentity]:
        """从工具调用参数中解析并校验作用域。

        工具参数由模型构造，不能直接信任其中的 ``user_id``。这里只取
        ``stream_id`` 作为索引，再回查宿主注册表，用**注册表中的身份**做判定。

        Args:
            args: 工具收到的参数（含宿主注入的 stream_id / chat_id / group_id）。
            allowed_scopes: 允许的作用域列表。

        Returns:
            Optional[StreamIdentity]: 校验通过时返回身份，否则 None。
        """

        if not isinstance(args, dict):
            return None

        # 群聊上下文一律拒绝（宿主会注入真实 group_id）
        if str(args.get("group_id") or "").strip():
            return None

        stream_id = str(
            args.get("stream_id") or args.get("chat_id") or args.get("session_id") or ""
        ).strip()
        if not stream_id:
            return None

        return await self.resolve_allowed(stream_id, allowed_scopes)


def _normalize_allowed(allowed_scopes: Sequence[str]) -> Set[str]:
    """把白名单规范化为集合。"""

    return {str(item).strip() for item in (allowed_scopes or []) if str(item).strip()}


def _extract_streams(raw: Any) -> List[Dict[str, Any]]:
    """兼容多种返回形态，提取会话列表。

    宿主可能返回 ``{"success": True, "streams": [...]}`` 或直接返回列表。
    """

    if isinstance(raw, dict):
        for key in ("streams", "result", "data"):
            value = raw.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
        return []
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    return []


def compaction_dir_name(scope_key: str) -> str:
    """把作用域键转成压缩摘要目录名，形如 ``qq_private_123456789``。

    MaiBot 的 ``context_compaction`` 目录按 ``{platform}_{chat_type}_{id}``
    命名，与 session_id 无关，因此可以精确匹配到某个私聊。
    """

    platform, _, user_id = str(scope_key or "").partition(":")
    platform = platform.strip() or "qq"
    user_id = user_id.strip()
    return f"{platform}_private_{user_id}"


def compaction_dir_for_group(platform: str, group_id: str) -> str:
    """群聊会话的摘要目录名，用于显式排除。"""

    return f"{str(platform or 'qq').strip()}_group_{str(group_id or '').strip()}"
