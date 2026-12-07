"""前置合规检测。

需求：插件使用前提是关闭 MaiBot 自带的黑话学习与使用。
由于插件 SDK 的 config 能力是只读的（只有 get / get_plugin / get_all，
没有写入接口），插件无法代用户关闭开关，只能检测并提醒。

默认 ``mode = "warn"``：只提醒，不阻塞。
``mode = "block"``：检测到冲突则暂停学习管线。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

JARGON_SECTION = "jargon"
EXPRESSION_SECTION = "expression"


@dataclass(slots=True)
class Conflict:
    """一条配置冲突。"""

    section: str
    path: str
    detail: str

    def as_dict(self) -> Dict[str, str]:
        return {"section": self.section, "path": self.path, "detail": self.detail}


@dataclass(slots=True)
class PreflightResult:
    """合规检测结果。"""

    ok: bool = True
    conflicts: List[Conflict] = field(default_factory=list)
    checked: bool = False
    error: str = ""

    @property
    def jargon_conflicts(self) -> List[Conflict]:
        return [item for item in self.conflicts if item.section == JARGON_SECTION]

    @property
    def expression_conflicts(self) -> List[Conflict]:
        return [item for item in self.conflicts if item.section == EXPRESSION_SECTION]

    def as_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "checked": self.checked,
            "error": self.error,
            "conflicts": [item.as_dict() for item in self.conflicts],
        }


def _iter_learning_entries(section: Any) -> List[Dict[str, Any]]:
    """从配置中取出 learning_list 形式的条目。"""

    if section is None:
        return []
    if isinstance(section, dict):
        entries = section.get("learning_list")
    else:
        entries = getattr(section, "learning_list", None)

    if not entries:
        return []
    return [dict(entry) for entry in entries if isinstance(entry, (dict,)) or hasattr(entry, "__dict__")]


def _entry_is_private_for_user(entry: Dict[str, Any], platform: str, user_id: str) -> bool:
    """判断条目是否命中当前私聊。"""

    entry_platform = str(entry.get("platform") or "").strip()
    entry_id = str(entry.get("item_id") or "").strip()
    entry_type = str(entry.get("type") or entry.get("rule_type") or "").strip()
    if entry_type != "private":
        return False
    # 空 platform 视作通配
    platform_ok = entry_platform in ("", "*", platform)
    return platform_ok and entry_id == user_id


def check_conflicts(
    jargon_section: Any,
    expression_section: Any,
    platform: str,
    user_id: str,
    check_jargon: bool = True,
    check_expression: bool = True,
) -> PreflightResult:
    """检测黑话与表达学习是否仍对本私聊开启。

    Args:
        jargon_section: ``config.get_all()`` 中的 jargon 节。
        expression_section: ``config.get_all()`` 中的 expression 节。
        platform: 当前平台，如 ``qq``。
        user_id: 当前用户 ID。
        check_jargon: 是否检查黑话。
        check_expression: 是否检查表达学习。

    Returns:
        PreflightResult: 检测结果；``ok=False`` 表示存在问题。
    """

    result = PreflightResult(checked=True)

    if check_jargon:
        for entry in _iter_learning_entries(jargon_section):
            if not _entry_is_private_for_user(entry, platform, user_id):
                continue
            learn = bool(entry.get("learn"))
            use = bool(entry.get("use"))
            if learn or use:
                flags = []
                if learn:
                    flags.append("learn")
                if use:
                    flags.append("use")
                result.conflicts.append(
                    Conflict(
                        section=JARGON_SECTION,
                        path=f"jargon.learning_list[{platform}:{user_id}].{'/'.join(flags)}",
                        detail="MaiBot 黑话学习仍对本私聊开启，会与本插件的记忆刻印互相污染，"
                               "建议在 config/bot_config.toml 中将其改为 false。",
                    )
                )

    if check_expression:
        for entry in _iter_learning_entries(expression_section):
            if not _entry_is_private_for_user(entry, platform, user_id):
                continue
            if bool(entry.get("learn")) or bool(entry.get("use")):
                result.conflicts.append(
                    Conflict(
                        section=EXPRESSION_SECTION,
                        path=f"expression.learning_list[{platform}:{user_id}].learn/use",
                        detail="MaiBot 表达学习仍对本私聊开启（建议级）。若不关闭，"
                               "学到的群梗可能随检索进入上下文，与“不让 bot 学说话”的初衷相悖。",
                    )
                )

    result.ok = not result.conflicts
    return result


def should_block(preflight: PreflightResult, mode: str) -> bool:
    """按模式判断是否应暂停学习管线。

    只有黑话冲突在 ``block`` 模式下才会真正阻塞；表达学习永远是建议级。

    Args:
        preflight: 检测结果。
        mode: ``warn`` 或 ``block``。

    Returns:
        bool: 是否需要阻塞。
    """

    if str(mode or "").strip().lower() != "block":
        return False
    return bool(preflight.jargon_conflicts)
