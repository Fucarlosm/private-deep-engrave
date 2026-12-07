"""摘要驱动的学习管线。

只学「可陈述的事实」，不学任何人设、语气、口癖、动作写法。

消费 MaiBot 既有摘要（Maisaka 上下文压缩 / a-memorix 情景段落），
不重复生成摘要，避免同一段对话付两次模型费用。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .providers import LLMClient
from .store import EngraveItem, new_item_id

# 断言「事实」的 kind 集合
_FACT_KINDS = {"person", "object", "promise", "preference", "boundary", "habit", "event"}

# 风格类词表：命中即拒绝入库，防止 LLM 越界学「怎么说」
_STYLE_MARKERS = (
    "语气", "口癖", "口头禅", "说话方式", "怎么回", "如何回答", "句式", "用词",
    "表达风格", "人设", "台词", "语域", "撒娇的方式", "措辞",
)

# 无信息量表述：canonical 命中则丢弃
_EMPTY_PHRASES = (
    "氛围很好", "他很温柔", "感觉很棒", "气氛暧昧", "很亲密", "很有感觉",
    "关系很好", "情绪不错", "非常开心",
)

EXTRACTION_SYSTEM = """你是记忆提炼器。只依据给定摘要，不得补充、推测或润色。

输出严格 JSON，不要代码块围栏：
{
  "items": [
    {
      "kind": "person|object|event|promise|preference|boundary|habit",
      "title": "规范化标题，2-12 字",
      "canonical": "一句话完整事实，必须含摘要中出现的具体名词",
      "verbatim": "摘要中对应的原话，逐字复制；没有原话留空",
      "aliases": ["他可能用来指代这件事的说法"],
      "confidence": 0.0
    }
  ]
}

硬性规则：
1. 摘要里没有的细节，任何字段都不得出现。
2. canonical 不得是无信息量表述（例如“他很温柔”“氛围很好”）。
3. 绝对不要输出任何关于“该怎么说话”“用什么语气”“如何描写动作”的内容。
4. 如果信息只是情绪或氛围，没有可陈述的事实，就不要输出。
5. confidence 取 0.0-1.0；拿不准写 0.35。
6. 没有可提炼内容时输出 {"items": []}。
"""


@dataclass(slots=True)
class Candidate:
    """一条待入库候选。"""

    kind: str
    title: str
    canonical: str
    verbatim: str
    aliases: List[str] = field(default_factory=list)
    confidence: float = 0.5

    def to_item(self, source_msg_ids: Sequence[str]) -> EngraveItem:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        return EngraveItem(
            id=new_item_id(self.kind),
            kind=self.kind,
            title=self.title,
            canonical=self.canonical,
            verbatim=self.verbatim,
            aliases=list(self.aliases),
            first_seen=now,
            last_seen=now,
            source_msg_ids=list(source_msg_ids),
            confidence=round(float(self.confidence), 3),
            depth=1,
            status="active",
            evidence_count=1,
        )


@dataclass(slots=True)
class GateResult:
    """质量闸门结果。"""

    accepted: List[Candidate] = field(default_factory=list)
    rejected: List[Tuple[Candidate, str]] = field(default_factory=list)

    def summary(self) -> Dict[str, int]:
        return {"accepted": len(self.accepted), "rejected": len(self.rejected)}


def _strip_code_fence(text: str) -> str:
    """去掉 ```json 围栏。"""

    text = str(text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"```\s*$", "", text)
    return text.strip()


def parse_candidates(raw_text: str) -> List[Candidate]:
    """解析模型返回的 JSON 为候选列表。

    容错：允许纯数组、允许 items 缺失、允许多余字段。
    """

    text = _strip_code_fence(raw_text)
    if not text:
        return []

    try:
        data = json.loads(text)
    except Exception:
        # 尝试提取第一个 JSON 对象/数组
        start_obj = text.find("{")
        end_obj = text.rfind("}")
        if start_obj < 0 or end_obj <= start_obj:
            return []
        try:
            data = json.loads(text[start_obj : end_obj + 1])
        except Exception:
            return []

    if isinstance(data, list):
        rows = data
    elif isinstance(data, dict):
        rows = data.get("items") or []
    else:
        return []

    candidates: List[Candidate] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        kind = str(row.get("kind") or "").strip().lower()
        title = str(row.get("title") or "").strip()
        canonical = str(row.get("canonical") or "").strip()
        if kind not in _FACT_KINDS or not title or not canonical:
            continue
        aliases = [str(alias).strip() for alias in (row.get("aliases") or []) if str(alias).strip()]
        try:
            confidence = float(row.get("confidence") or 0.35)
        except (TypeError, ValueError):
            confidence = 0.35
        candidates.append(
            Candidate(
                kind=kind,
                title=title[:40],
                canonical=canonical[:400],
                verbatim=str(row.get("verbatim") or "").strip()[:400],
                aliases=aliases[:8],
                confidence=max(0.0, min(1.0, confidence)),
            )
        )
    return candidates


def apply_gates(
    candidates: Sequence[Candidate],
    source_text: str,
    min_confidence: float,
    require_verbatim: bool,
) -> GateResult:
    """执行质量闸门。

    闸门顺序：风格内容 → 无信息量 → 最低置信 → 原话可校验。

    Args:
        candidates: 模型抽取结果。
        source_text: 抽取所用的摘要原文。
        min_confidence: 最低置信度。
        require_verbatim: 是否要求原话可在摘要中精确匹配。

    Returns:
        GateResult: 通过的候选与被拒明细。
    """

    result = GateResult()
    compact_source = re.sub(r"\s+", "", source_text)

    for candidate in candidates:
        blob = f"{candidate.title}{candidate.canonical}{candidate.verbatim}"

        if any(marker in blob for marker in _STYLE_MARKERS):
            result.rejected.append((candidate, "含风格/人设类内容"))
            continue

        if any(phrase in candidate.canonical for phrase in _EMPTY_PHRASES):
            result.rejected.append((candidate, "无信息量表述"))
            continue

        if candidate.confidence < min_confidence:
            result.rejected.append((candidate, f"置信度不足 {candidate.confidence:.2f}"))
            continue

        if require_verbatim and candidate.verbatim:
            compact_verbatim = re.sub(r"\s+", "", candidate.verbatim)
            if compact_verbatim and compact_verbatim not in compact_source:
                # 降权而非直接丢弃：可能只是摘要被截断
                candidate.confidence = round(candidate.confidence * 0.5, 3)
                if candidate.confidence < min_confidence:
                    result.rejected.append((candidate, "原话无法在摘要中校验"))
                    continue

        result.accepted.append(candidate)

    return result


class LearningPipeline:
    """把摘要变成候选，再交给存储层。"""

    def __init__(self, llm: Optional[LLMClient], min_confidence: float, require_verbatim: bool) -> None:
        self._llm = llm
        self._min_confidence = max(0.0, min(1.0, float(min_confidence)))
        self._require_verbatim = bool(require_verbatim)

    @property
    def ready(self) -> bool:
        return self._llm is not None and self._llm.ready

    async def extract(self, summary_text: str, max_chars: int) -> Tuple[List[Candidate], str]:
        """调用 LLM 抽取候选。

        Returns:
            Tuple[List[Candidate], str]: (候选列表, 错误信息)。失败时候选为空。
        """

        if not self.ready:
            return [], "学习用 LLM 未配置"
        payload = str(summary_text or "").strip()
        if not payload:
            return [], "摘要为空"
        payload = payload[: max(200, int(max_chars))]

        response = await self._llm.complete(EXTRACTION_SYSTEM, payload)
        if not response.ok:
            return [], response.error

        candidates = parse_candidates(response.text)
        gated = apply_gates(candidates, payload, self._min_confidence, self._require_verbatim)
        return gated.accepted, ""


def build_summary_prompt(
    compaction: Optional[Dict[str, Any]] = None,
    episodes: Optional[Sequence[str]] = None,
) -> str:
    """把不同来源的摘要拼成一段可抽取的文本。

    Args:
        compaction: Maisaka 上下文压缩摘要（含 topics/background/progress/pending/agreements）。
        episodes: a-memorix 情景段落列表。

    Returns:
        str: 供抽取使用的摘要正文。
    """

    blocks: List[str] = []

    if compaction:
        labels = {
            "topics": "话题",
            "background": "背景",
            "progress": "进展",
            "pending": "待办",
            "agreements": "约定",
        }
        for key, label in labels.items():
            values = [str(v).strip() for v in (compaction.get(key) or []) if str(v).strip()]
            if values:
                blocks.append(f"{label}：\n" + "\n".join(f"- {value}" for value in values))

    for episode in episodes or []:
        text = str(episode or "").strip()
        if text:
            blocks.append(f"情景：\n{text}")

    return "\n\n".join(blocks)
