"""插件配置读取与规范化。

插件配置全部来自 config.toml（由 Host 注入），不读取主程序 model_config.toml。

本模块只做三件事：
1. 用 pydantic 校验并兜底默认值；
2. 把用户填写得各式各样的 base_url / api_key 规范化成可直接请求的形式；
3. 对外暴露只读快照，避免运行时各模块各读一遍原始字典。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

try:
    from maibot_sdk import Field, PluginConfigBase
except Exception:  # pragma: no cover - 仅用于脱离 Host 的本地自检
    from pydantic import BaseModel as PluginConfigBase  # type: ignore

    def Field(default=None, **kwargs):  # type: ignore
        return default


# ══════════════════════════════════════════════════════════════════
# URL / Key 规范化
# ══════════════════════════════════════════════════════════════════

_CHAT_SUFFIXES = ("/chat/completions", "/completions")
_EMBED_SUFFIXES = ("/embeddings",)


def normalize_base_url(raw: str, kind: str) -> str:
    """把用户填写的 base_url 规范化为完整请求地址。

    兼容四种写法（kind="chat"）::

        https://api.deepseek.com
        https://api.deepseek.com/
        https://api.deepseek.com/v1
        https://api.deepseek.com/v1/chat/completions

    以及省略协议头、带尾斜杠、带多余空白等常见误填。

    Args:
        raw: 用户填写值。
        kind: "chat" 或 "embed"。

    Returns:
        str: 完整请求地址；输入为空时返回空串。

    Raises:
        ValueError: 协议不是 http/https 时抛出。
    """

    text = str(raw or "").strip().strip('"').strip("'")
    if not text:
        return ""

    # 容忍漏写协议头
    if "://" not in text:
        text = "https://" + text.lstrip("/")

    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"base_url 协议必须是 http/https，收到: {parsed.scheme}")

    # 去掉查询串与锚点，保留权威部分
    path = parsed.path.rstrip("/")

    suffixes = _CHAT_SUFFIXES if kind == "chat" else _EMBED_SUFFIXES
    target = "/chat/completions" if kind == "chat" else "/embeddings"

    # 已带完整端点时直接返回，允许用户显式覆盖
    for suffix in suffixes:
        if path.endswith(suffix):
            return f"{parsed.scheme}://{parsed.netloc}{path}"

    # 未带 /v1 且像常见裸域名时补 /v1：仅当路径为空
    if not path:
        path = "/v1"

    return f"{parsed.scheme}://{parsed.netloc}{path}{target}"


@dataclass(slots=True)
class AuthHeader:
    """一次请求所需的鉴权头。"""

    headers: Dict[str, str] = field(default_factory=dict)

    @property
    def configured(self) -> bool:
        return bool(self.headers)


_KEY_PREFIX_PATTERNS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^\s*bearer\s+(.+)$", re.I), "Authorization"),
    (re.compile(r"^\s*x-api-key\s*[:=]\s*(.+)$", re.I), "x-api-key"),
    (re.compile(r"^\s*api-key\s*[:=]\s*(.+)$", re.I), "api-key"),
    (re.compile(r"^\s*api_key\s*[:=]\s*(.+)$", re.I), "api-key"),
)


def build_auth_header(raw_key: str) -> AuthHeader:
    """把多种写法的 API Key 转成请求头。

    兼容::

        sk-xxxxx              → Authorization: Bearer sk-xxxxx
        Bearer sk-xxxxx       → Authorization: Bearer sk-xxxxx
        x-api-key:xxxx        → x-api-key: xxxx
        api-key=xxxx          → api-key: xxxx
        Authorization: Bearer xxxxx → Authorization: Bearer xxxxx

    Args:
        raw_key: 用户填写的密钥。

    Returns:
        AuthHeader: 可直接并入请求头；未配置时 headers 为空。
    """

    text = str(raw_key or "").strip().strip('"').strip("'")
    if not text:
        return AuthHeader()

    # 显式完整 Authorization 头
    match = re.match(r"^\s*authorization\s*[:=]\s*(.+)$", text, re.I)
    if match:
        return AuthHeader({"Authorization": match.group(1).strip()})

    for pattern, header_name in _KEY_PREFIX_PATTERNS:
        match = pattern.match(text)
        if match:
            value = match.group(1).strip()
            if header_name == "Authorization":
                return AuthHeader({"Authorization": f"Bearer {value}"})
            return AuthHeader({header_name: value})

    return AuthHeader({"Authorization": f"Bearer {text}"})


def mask_key(raw_key: str) -> str:
    """返回可安全展示的密钥摘要。"""

    text = str(raw_key or "").strip()
    if not text:
        return ""
    if len(text) <= 8:
        return "*" * len(text)
    return f"{text[:4]}{'*' * max(4, len(text) - 8)}{text[-4:]}"


# ══════════════════════════════════════════════════════════════════
# 配置模型
# ══════════════════════════════════════════════════════════════════


class _Base(PluginConfigBase):  # type: ignore[misc,valid-type]
    """配置节基类。

    沿用 SDK 默认的 ``extra="ignore"``：配置文件里多出的旧字段会被静默忽略，
    升级或降级配置版本时不会因为字段增删而加载失败。
    """


def _f(
    default: Any = None,
    description: str = "",
    *,
    label: str = "",
    hint: str = "",
    **extra: Any,
) -> Any:
    """简化 Field 声明。

    ``label`` 与 ``hint`` 会被写入 ``json_schema_extra``，由 Host 的
    ``generate_plugin_config_schema`` 读取并渲染成 WebUI 上的显示名与提示。

    Args:
        default: 默认值。
        description: 字段描述。
        label: WebUI 显示名，建议写成「中文名（作用）」。
        hint: WebUI 辅助提示，补充说明取值范围或影响。
        **extra: 透传给 pydantic Field 的其余参数。

    Returns:
        Any: 字段定义。
    """

    schema_extra = dict(extra.pop("json_schema_extra", {}) or {})
    if label:
        schema_extra["label"] = label
    if hint:
        schema_extra["hint"] = hint
    if schema_extra:
        extra["json_schema_extra"] = schema_extra

    try:
        if "default_factory" in extra:
            return Field(description=description, **extra)
        return Field(default=default, description=description, **extra)
    except TypeError:
        return extra.get("default_factory", lambda: default)() if "default_factory" in extra else default


class PluginSection(_Base):
    __ui_label__ = "插件总开关"
    __ui_icon__ = "package"
    __ui_order__ = 0

    enabled: bool = _f(
        False,
        "是否启用插件",
        label="启用插件（打开后插件才会学习与召回）",
        hint="默认关闭。填好模型配置后再打开。",
    )
    config_version: str = _f(
        "0.1.5",
        "配置版本",
        label="配置版本（请勿手动修改）",
        hint="供升级时比对用，改动它可能触发配置迁移。",
    )


class PreflightSection(_Base):
    __ui_label__ = "前置检查"
    __ui_icon__ = "shield-check"
    __ui_order__ = 1

    mode: str = _f(
        "warn",
        "warn | block",
        label="检测模式（发现主程序黑话学习仍开启时怎么处理）",
        hint="warn：只提醒，插件照常运行；block：暂停学习，已有记忆仍可召回。",
    )
    check_jargon: bool = _f(
        True,
        "是否检查黑话学习",
        label="检查黑话学习（检测主程序是否仍对本私聊学习黑话）",
        hint="黑话学的是「怎么说」，本插件学的是「记什么」，同时开启会互相污染。",
    )
    check_expression: bool = _f(
        True,
        "是否检查表达学习",
        label="检查表达学习（检测主程序是否仍对本私聊学习表达）",
        hint="仅提醒，永远不会阻塞插件运行。",
    )
    remind_interval_hours: int = _f(
        6,
        "提醒间隔（小时）",
        label="提醒间隔（小时）（同一条提醒的最小间隔）",
        hint="避免每隔一轮就写一次日志，默认 6 小时。",
    )


class ScopeSection(_Base):
    __ui_label__ = "生效范围"
    __ui_icon__ = "users"
    __ui_order__ = 2

    allow_users: List[str] = _f(
        default_factory=list,
        description="允许的私聊列表",
        label="允许的私聊（平台:用户ID，只有这里列出的才会被学习与召回）",
        hint='格式如 "qq:123456789"，可点「添加项目」增加多条。',
    )
    fail_closed: bool = _f(
        True,
        "空列表时是否拒绝全部",
        label="空列表时拒绝全部（白名单为空则不工作，避免误学到陌生人）",
        hint="关闭后，空列表会变成「所有私聊都生效」，谨慎使用。",
    )


class LLMSection(_Base):
    __ui_label__ = "学习用模型"
    __ui_icon__ = "brain"
    __ui_order__ = 0

    provider: str = _f(
        "openai_compatible",
        "请求协议",
        label="请求协议（接口类型，绝大多数服务商都用 openai_compatible）",
        hint="保持默认即可；只有特殊服务商才需要改。",
    )
    base_url: str = _f(
        "",
        "接口地址",
        label="接口地址（填到域名或 /v1 即可，插件会自动补全路径）",
        hint="例如 https://api.deepseek.com 或 https://api.siliconflow.cn/v1；漏写 https:// 也能识别。",
    )
    api_key: str = _f(
        "",
        "接口密钥",
        label="接口密钥（支持 sk-xxx、Bearer xxx、x-api-key:xxx 等写法）",
        hint="留空表示未配置，学习管线不会启动。",
    )
    model: str = _f(
        "",
        "模型名称",
        label="模型名称（服务商要求的模型标识）",
        hint="必须与接口地址属于同一家服务商，否则会报模型不存在。",
    )
    extra_headers: Dict[str, str] = _f(
        default_factory=dict,
        description="额外请求头",
        label="额外请求头（一般留空）",
        hint="只有服务商要求自定义请求头时才填。",
    )
    temperature: float = _f(
        0.2,
        "采样温度",
        label="采样温度（0-2，越低越稳定，越高越发散）",
        hint="提炼事实建议 0.2-0.5，太高容易编造细节。",
    )
    max_tokens: int = _f(
        8192,
        "最大输出长度",
        label="最大输出长度（token，限制单次返回的长度）",
        hint="推理型模型会把额度先花在思考上，正文可能为空；建议不低于 4096。",
    )
    timeout_seconds: int = _f(
        60,
        "超时时间（秒）",
        label="超时时间（秒，单次请求最长等待）",
        hint="网络慢或摘要较长时可适当调大。",
    )
    max_retries: int = _f(
        2,
        "重试次数",
        label="重试次数（请求失败后的重试次数）",
        hint="限流或网络抖动时会自动重试，0 表示不重试。",
    )


class LearningSection(_Base):
    __ui_label__ = "学习管线"
    __ui_icon__ = "book-open"
    __ui_order__ = 3

    enabled: bool = _f(
        True,
        "是否启用学习",
        label="启用学习（是否自动从摘要中提炼新记忆）",
        hint="关闭后不再产生新记忆，但已有记忆照常召回。",
    )
    source: str = _f(
        "both",
        "学习素材来源",
        label="学习素材来源（从哪类摘要里提炼事实）",
        hint="compaction=上下文压缩摘要；episode=情景段落；both=两者都用。",
    )
    batch_message_threshold: int = _f(
        12,
        "触发阈值（条）",
        label="触发阈值（条）（累计多少条私聊消息后触发一轮学习）",
        hint="数值越大，学习越省费用但记忆更新越慢。",
    )
    poll_interval_minutes: int = _f(
        20,
        "轮询间隔（分钟）",
        label="轮询间隔（分钟）（每隔多久检查一次是否该学习）",
        hint="到期后仍需满足触发阈值才会真正执行。",
    )
    max_items_per_call: int = _f(
        20,
        "单次提炼上限（条）",
        label="单次提炼上限（条）（一轮最多从摘要中提炼多少条事实）",
        hint="防止一次写入过多无关内容。",
    )
    max_chars_per_call: int = _f(
        6000,
        "单次文本上限（字符）",
        label="单次文本上限（字符）（送给模型的最大摘要长度）",
        hint="超出部分会被截断，过大会增加费用。",
    )
    max_write_per_cycle: int = _f(
        40,
        "单轮写入上限（条）",
        label="单轮写入上限（条）（一轮最多写入多少条记忆）",
        hint="超出部分留到下一轮，避免一次性灌爆记忆库。",
    )
    consolidate_every: int = _f(
        10,
        "统合批次（每 N 批调用一次模型）",
        label="统合批次（每多少批才真正调用一次 LLM 并落盘）",
        hint="调大可显著降低 token 消耗与磁盘写入频率；调小则记忆更新更及时。默认 10。",
    )
    min_confidence: float = _f(
        0.35,
        "最低置信度",
        label="最低置信度（低于此值的候选会被直接丢弃）",
        hint="调高更严格但可能漏记，调低更宽松但可能记错。",
    )
    require_verbatim_match: bool = _f(
        True,
        "是否校验原话",
        label="校验原话（原话必须能在摘要中精确匹配，否则置信度减半）",
        hint="这是防编造的关键闸门，建议保持开启。",
    )
    llm: LLMSection = _f(
        default_factory=LLMSection,
        label="学习用模型配置（接口地址、密钥与模型名）",
        hint="与主程序的 model_config.toml 完全无关，独立填写。",
    )


class PinSection(_Base):
    __ui_label__ = "不可撤回记忆"
    __ui_icon__ = "pin"
    __ui_order__ = 0

    enabled: bool = _f(
        True,
        "是否启用不可撤回",
        label="启用不可撤回（允许把记忆标记为 5 级永久保留）",
        hint="关闭后工具最高只能把记忆提到 4 级。",
    )
    warn_threshold: int = _f(
        20,
        "提醒阈值（条）",
        label="提醒阈值（条）（不可撤回记忆超过多少条开始提醒清理）",
        hint="不设上限，超过阈值只在界面和日志提醒，不会自动删除。",
    )
    warn_mode: str = _f(
        "both",
        "提醒方式",
        label="提醒方式（用哪种方式提醒你清理）",
        hint="banner=界面横幅；weekly_log=每周日志；both=两者都用。",
    )


class EngraveSection(_Base):
    __ui_label__ = "刻印与深度"
    __ui_icon__ = "layers"
    __ui_order__ = 4

    enabled: bool = _f(
        True,
        "是否启用刻印",
        label="启用刻印（是否把提炼出的事实写入记忆库）",
        hint="关闭后只学习不保存，等同于停用记忆写入。",
    )
    depth2_evidence: int = _f(
        2,
        "升到 2 级所需提及次数",
        label="升到 2 级所需次数（第 2 次提到时升为「记住」）",
        hint="1 级=记录、2 级=记住、3 级=刻印（不再衰减）、4 级=深深刻印、5 级=永久。",
    )
    depth3_evidence: int = _f(
        3,
        "升到 3 级所需提及次数",
        label="升到 3 级所需次数（第 3 次提到时升为「刻印」，不再衰减）",
        hint="3 级起会常驻注入上下文，占用预算。",
    )
    depth4_evidence: int = _f(
        5,
        "升到 4 级所需提及次数",
        label="升到 4 级所需次数（第 5 次提到时升为「深深刻印」）",
        hint="4 级是最高自动等级，再往上是需要手动 pin 的 5 级。",
    )
    merge_similarity: float = _f(
        0.88,
        "合并阈值",
        label="合并阈值（向量相似度高于此值就判定为同一件事）",
        hint="调低会把不同的事合并，调高会产生重复条目。",
    )
    pin: PinSection = _f(
        default_factory=PinSection,
        label="不可撤回记忆配置（第 5 级永久记忆的开关与提醒）",
        hint="5 级记忆不设条数上限，只提醒清理，不自动删除。",
    )


class StorageSection(_Base):
    __ui_label__ = "存储"
    __ui_icon__ = "hard-drive"
    __ui_order__ = 5

    dir: str = _f(
        "data/plugins/private-deep-engrave",
        "存储目录",
        label="存储目录（记忆文件保存在哪里，相对实例根目录）",
        hint="首次运行会自动创建，换目录等于换一套记忆。",
    )
    shard_item_limit: int = _f(
        500,
        "分片容量（条）",
        label="分片容量（条）（单个文件超过多少条会自动拆分）",
        hint="拆分后文件名形如 object-001.toml，保持单文件可读。",
    )
    event_shard_by_year: bool = _f(
        True,
        "事件是否按年分片",
        label="事件按年分片（事件类记忆按年份拆成独立文件）",
        hint="事件增长最快，按年拆分可避免单文件无限膨胀。",
    )
    atomic_write: bool = _f(
        True,
        "是否原子写入",
        label="原子写入（先写临时文件再替换，避免崩溃损坏）",
        hint="强烈建议保持开启。",
    )
    journal_enabled: bool = _f(
        True,
        "是否记录操作日志",
        label="操作日志（追加式日志，用于崩溃后补齐数据）",
        hint="会额外占用少量空间，换取异常后的可恢复性。",
    )
    backup_keep: int = _f(
        10,
        "备份保留份数",
        label="备份保留份数（删除或清空前自动备份，保留最近多少份）",
        hint="0 表示不保留备份；默认 10 份。",
    )


class EmbeddingSection(_Base):
    __ui_label__ = "嵌入模型"
    __ui_icon__ = "vector"
    __ui_order__ = 6

    enabled: bool = _f(
        True,
        "是否启用嵌入",
        label="启用嵌入（用向量做语义检索，找记忆更准）",
        hint="关闭或配置失败时会自动降级为关键词检索，功能不会失效。",
    )
    provider: str = _f(
        "openai_compatible",
        "请求协议",
        label="请求协议（接口类型，一般保持 openai_compatible）",
        hint="host 表示改走主程序的嵌入模型，会失去独立性，不推荐。",
    )
    base_url: str = _f(
        "",
        "接口地址",
        label="接口地址（填到域名或 /v1 即可，插件会自动补全到 /embeddings）",
        hint="例如 https://api.siliconflow.cn 或 https://api.siliconflow.cn/v1。",
    )
    api_key: str = _f(
        "",
        "接口密钥",
        label="接口密钥（写法同学习用模型）",
        hint="留空表示未配置，语义检索会降级为关键词检索。",
    )
    model: str = _f(
        "",
        "模型名称",
        label="模型名称（嵌入模型的标识，例如 BAAI/bge-m3）",
        hint="必须与接口地址属于同一家服务商。",
    )
    dimension: int = _f(
        1024,
        "向量维度",
        label="向量维度（必须与模型实际输出一致）",
        hint="改错会导致索引判定为失效并自动重建。",
    )
    normalize: bool = _f(
        True,
        "是否归一化",
        label="归一化（把向量长度统一，让相似度比较更稳定）",
        hint="一般保持开启。",
    )
    timeout_seconds: int = _f(
        15,
        "超时时间（秒）",
        label="超时时间（秒，单次嵌入请求最长等待）",
        hint="召回本身有独立预算，这里超时不影响回复。",
    )
    connect_timeout_seconds: int = _f(
        5,
        "连接超时（秒）",
        label="连接超时（秒，建立连接的最长等待）",
        hint="网络差时可调大。",
    )
    max_retries: int = _f(
        2,
        "重试次数",
        label="重试次数（失败后的重试次数）",
        hint="0 表示不重试，直接降级。",
    )
    retry_backoff_seconds: float = _f(
        1.5,
        "重试退避（秒）",
        label="重试退避（秒，每次重试的等待基数，逐次翻倍）",
        hint="避免在服务商限流时继续高频请求。",
    )
    batch_size: int = _f(
        32,
        "批量大小",
        label="批量大小（一次请求最多嵌入多少条）",
        hint="太大可能超出服务商限制。",
    )
    max_concurrent: int = _f(
        2,
        "最大并发",
        label="最大并发（同时发起的嵌入请求数）",
        hint="调大更快但更容易触发限流。",
    )
    max_chars_per_text: int = _f(
        512,
        "单条文本上限（字符）",
        label="单条文本上限（字符，超长文本会被截断）",
        hint="记忆标题通常很短，无需吃满模型上下文。",
    )
    sync_on_write: bool = _f(
        False,
        "是否写入即计算向量",
        label="写入即计算（开启则每次写入立刻算向量，关闭则下个周期批量算）",
        hint="默认关闭以节省调用次数；开启后新记忆能立刻被语义检索到。",
    )
    rebuild_per_cycle: int = _f(
        50,
        "重建配额（条/周期）",
        label="重建配额（条/周期，全量重建时每次最多处理多少条）",
        hint="防止一次性重建长时间占用资源。",
    )


class RecallResidentSection(_Base):
    __ui_label__ = "常驻注入"
    __ui_icon__ = "anchor"
    __ui_order__ = 0

    enabled: bool = _f(
        True,
        "是否启用常驻注入",
        label="启用常驻注入（把高深度记忆一直放在上下文里，保证不会完全忘记）",
        hint="关闭后只保留按需检索，可节省上下文预算。",
    )
    min_depth: int = _f(
        3,
        "最低深度",
        label="最低深度（达到此深度的记忆才会常驻）",
        hint="默认 3 级起，即「刻印」及以上。",
    )
    max_items: int = _f(
        12,
        "最大条数",
        label="最大条数（常驻注入最多放多少条）",
        hint="超出按深度、新近度和召回次数排序截断。",
    )
    max_chars: int = _f(
        1200,
        "最大字符数",
        label="最大字符数（常驻注入的总长度上限）",
        hint="防止占用过多上下文导致回复变慢。",
    )


class RecallSection(_Base):
    __ui_label__ = "召回"
    __ui_icon__ = "search"
    __ui_order__ = 7

    enabled: bool = _f(
        True,
        "是否启用召回",
        label="启用召回（是否在回复前把相关记忆注入给模型）",
        hint="关闭后插件只存不用，等于纯离线记忆库。",
    )
    timeout_ms: int = _f(
        200,
        "召回预算（毫秒）",
        label="召回预算（毫秒，超时则本轮跳过，不影响回复）",
        hint="给整个召回过程的总时限，避免拖慢聊天。",
    )
    threshold: float = _f(
        0.55,
        "语义阈值",
        label="语义阈值（余弦相似度，高于此值才算命中）",
        hint="调低召回更宽松但可能带入无关记忆，调高更精准但可能漏掉。",
    )
    max_items: int = _f(
        5,
        "最大注入条数",
        label="最大注入条数（一次按需召回最多注入多少条）",
        hint="只影响按需检索，不影响常驻注入。",
    )
    resident: RecallResidentSection = _f(
        default_factory=RecallResidentSection,
        label="常驻注入配置（高深度记忆的常驻预算）",
        hint="按深度、新近度和召回次数排序，超出预算截断。",
    )


class WebUISection(_Base):
    __ui_label__ = "界面"
    __ui_icon__ = "layout"
    __ui_order__ = 8

    enabled: bool = _f(
        True,
        "是否启用界面",
        label="启用界面（是否注册本插件的 WebUI 管理面板）",
        hint="仅 1.x 生效；0.x 版本插件体系没有 WebUI。",
    )


class EngraveConfig(_Base):
    plugin: PluginSection = _f(default_factory=PluginSection)
    preflight: PreflightSection = _f(default_factory=PreflightSection)
    scope: ScopeSection = _f(default_factory=ScopeSection)
    learning: LearningSection = _f(default_factory=LearningSection)
    engrave: EngraveSection = _f(default_factory=EngraveSection)
    storage: StorageSection = _f(default_factory=StorageSection)
    embedding: EmbeddingSection = _f(default_factory=EmbeddingSection)
    recall: RecallSection = _f(default_factory=RecallSection)
    webui: WebUISection = _f(default_factory=WebUISection)


def _get(section: Any, name: str, default: Any) -> Any:
    """兼容 pydantic 模型与普通字典的取值。"""

    if isinstance(section, dict):
        value = section.get(name, default)
    else:
        value = getattr(section, name, default)
    return default if value is None else value


def parse_config(raw: Optional[Any]) -> EngraveConfig:
    """把 Host 注入的配置对象或字典解析为强类型配置。

    Args:
        raw: Host 提供的配置（pydantic 模型、字典或 None）。

    Returns:
        EngraveConfig: 已补齐默认值的配置。
    """

    if raw is None:
        return EngraveConfig()
    if isinstance(raw, EngraveConfig):
        return raw

    data: Dict[str, Any]
    if isinstance(raw, dict):
        data = raw
    elif hasattr(raw, "model_dump"):
        data = raw.model_dump()
    elif hasattr(raw, "__dict__"):
        data = {key: value for key, value in vars(raw).items() if not key.startswith("_")}
    else:
        return EngraveConfig()

    try:
        return EngraveConfig(**data)
    except Exception:
        # 配置结构异常时不阻塞插件加载，退回默认值由上层提示修正
        return EngraveConfig()


@dataclass(slots=True)
class ResolvedEndpoint:
    """一次对外请求的完整目标描述。"""

    url: str
    headers: Dict[str, str]
    model: str

    @property
    def ready(self) -> bool:
        """是否具备发起请求的最低条件。"""

        return bool(self.url and self.headers and self.model)


def resolve_llm_endpoint(section: LLMSection) -> ResolvedEndpoint:
    """解析学习用 LLM 的请求端点。"""

    headers = dict(section.extra_headers or {})
    headers.update(build_auth_header(section.api_key).headers)
    try:
        url = normalize_base_url(section.base_url, "chat")
    except ValueError:
        url = ""
    return ResolvedEndpoint(url=url, headers=headers, model=str(section.model or "").strip())


def resolve_embedding_endpoint(section: EmbeddingSection) -> ResolvedEndpoint:
    """解析嵌入模型的请求端点。"""

    headers = build_auth_header(section.api_key).headers
    try:
        url = normalize_base_url(section.base_url, "embed")
    except ValueError:
        url = ""
    return ResolvedEndpoint(url=url, headers=headers, model=str(section.model or "").strip())


def scope_key(platform: str, user_id: str) -> str:
    """生成私聊隔离键，形如 ``qq:123456789``。"""

    return f"{str(platform or '').strip()}:{str(user_id or '').strip()}"


def scope_dir_name(key: str) -> str:
    """把隔离键转成合法目录名，形如 ``qq_123456789``。"""

    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(key or "").replace(":", "_"))


def is_user_allowed(cfg: EngraveConfig, key: str) -> bool:
    """判断某私聊是否在白名单内。

    白名单为空且 ``fail_closed=True`` 时一律拒绝。

    Args:
        cfg: 插件配置。
        key: ``platform:user_id`` 形式的隔离键。

    Returns:
        bool: 是否允许学习与召回。
    """

    allowed = {str(item).strip() for item in (cfg.scope.allow_users or []) if str(item).strip()}
    if not allowed:
        return not bool(cfg.scope.fail_closed)
    return key in allowed
