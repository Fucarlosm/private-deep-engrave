"""记忆合并、深度升级与召回注入。

合并规则（永不物理覆盖）：
    一致     → depth +1，合并别名，更新 last_seen
    矛盾     → 新条目入库，旧条目 status=superseded
    明确更正 → 旧条目 status=retracted

召回优先级：别名精确命中 > 向量语义 > 文件检索。
"""

from __future__ import annotations

import asyncio
import re
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List, Optional, Sequence, Tuple

from .providers import EmbeddingClient, cosine_similarity
from .retrieval import VectorIndexManager, file_search
from .store import EngraveItem, EngraveStore


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _normalize(text: str) -> str:
    return "".join(str(text or "").lower().split())


# ══════════════════════════════════════════════════════════════════
# 深度升级
# ══════════════════════════════════════════════════════════════════


@dataclass(slots=True)
class DepthPolicy:
    """深度升降规则。"""

    depth2_evidence: int = 2
    depth3_evidence: int = 3
    depth4_evidence: int = 5

    def target_depth(self, evidence_count: int, current: int) -> int:
        """按证据次数推算应达到的深度（不降级）。"""

        target = 1
        if evidence_count >= self.depth2_evidence:
            target = 2
        if evidence_count >= self.depth3_evidence:
            target = 3
        if evidence_count >= self.depth4_evidence:
            target = 4
        return max(current, target)


# ══════════════════════════════════════════════════════════════════
# 合并
# ══════════════════════════════════════════════════════════════════


@dataclass(slots=True)
class MergeOutcome:
    """一次批量合并的结果统计。"""

    created: int = 0
    reinforced: int = 0
    superseded: int = 0
    skipped: int = 0

    def as_dict(self) -> Dict[str, int]:
        return {
            "created": self.created,
            "reinforced": self.reinforced,
            "superseded": self.superseded,
            "skipped": self.skipped,
        }


class MemoryWriter:
    """把候选条目合并进既有刻印库。"""

    def __init__(
        self,
        store: EngraveStore,
        vector_manager: VectorIndexManager,
        embedding: EmbeddingClient,
        policy: DepthPolicy,
        merge_similarity: float = 0.88,
    ) -> None:
        self._store = store
        self._vectors = vector_manager
        self._embedding = embedding
        self._policy = policy
        self._merge_similarity = max(0.0, min(1.0, float(merge_similarity)))

    async def merge(self, items: Sequence[EngraveItem]) -> MergeOutcome:
        """批量合并候选条目。

        Args:
            items: 已通过质量闸门的候选（depth=1, evidence_count=1）。

        Returns:
            MergeOutcome: 各类结果计数。
        """

        outcome = MergeOutcome()
        existing = self._store.all_items()

        for candidate in items:
            matched = await self._find_duplicate(candidate, existing)
            if matched is None:
                await self._store.upsert(candidate)
                existing.append(candidate)
                outcome.created += 1
                continue

            if self._is_conflict(matched, candidate):
                candidate.status = "active"
                await self._store.upsert(candidate)
                matched.status = "superseded"
                matched.superseded_by = candidate.id
                await self._store.upsert(matched)
                existing.append(candidate)
                outcome.superseded += 1
                continue

            matched.evidence_count += 1
            matched.last_seen = _now()
            matched.depth = self._policy.target_depth(matched.evidence_count, matched.depth)
            matched.confidence = round(max(matched.confidence, candidate.confidence), 3)
            for alias in candidate.aliases:
                if alias and alias not in matched.aliases:
                    matched.aliases.append(alias)
            for msg_id in candidate.source_msg_ids:
                if msg_id and msg_id not in matched.source_msg_ids:
                    matched.source_msg_ids.append(msg_id)
            await self._store.upsert(matched)
            outcome.reinforced += 1

        return outcome

    async def _find_duplicate(
        self, candidate: EngraveItem, existing: Sequence[EngraveItem]
    ) -> Optional[EngraveItem]:
        """查找可作为同一事实的既有条目。"""

        candidate_title = _normalize(candidate.title)
        candidate_aliases = {_normalize(alias) for alias in candidate.aliases if alias}

        # 1. 标题或别名直接命中
        for item in existing:
            if not item.active or item.kind != candidate.kind:
                continue
            if _normalize(item.title) == candidate_title:
                return item
            item_aliases = {_normalize(alias) for alias in item.aliases if alias}
            if candidate_aliases & item_aliases or candidate_title in item_aliases:
                return item

        # 2. 向量近邻
        if not self._embedding.ready:
            return None

        vector = self._vectors.index.get_vector(candidate.kind, candidate.id)
        if vector is None:
            response = await self._embedding.embed([candidate.canonical])
            if not response.ok or not response.vectors:
                return None
            vector = response.vectors[0]

        best: Optional[EngraveItem] = None
        best_score = 0.0
        for item in existing:
            if not item.active or item.kind != candidate.kind:
                continue
            other = self._vectors.index.get_vector(item.kind, item.id)
            if other is None:
                continue
            score = cosine_similarity(vector, other)
            if score > best_score:
                best_score = score
                best = item

        if best is not None and best_score >= self._merge_similarity:
            return best
        return None

    @staticmethod
    def _is_conflict(existing: EngraveItem, candidate: EngraveItem) -> bool:
        """判断两条是否互相矛盾。

        以 canonical 差异度粗略判定：同标题但正文几乎完全不同视为改口。
        """

        if _normalize(existing.canonical) == _normalize(candidate.canonical):
            return False
        left = set(_normalize(existing.canonical))
        right = set(_normalize(candidate.canonical))
        if not left or not right:
            return False
        overlap = len(left & right) / min(len(left), len(right))
        return overlap < 0.35


# ══════════════════════════════════════════════════════════════════
# 召回
# ══════════════════════════════════════════════════════════════════


@dataclass(slots=True)
class RecallHit:
    """一条召回结果。"""

    item: EngraveItem
    score: float
    path: str  # alias | vector | file


class Recaller:
    """三档召回：别名快路径 → 向量语义 → 文件检索。

    向量检索带查询缓存与后台预热：首次查询未命中缓存时，若超时预算不足以
    完成嵌入，本轮直接走文件检索并把嵌入放入后台，下一轮同查询即可命中。
    """

    def __init__(
        self,
        store: EngraveStore,
        vector_manager: Optional[VectorIndexManager],
        embedding: Optional[EmbeddingClient],
        threshold: float,
        max_items: int,
        query_timeout_ms: int = 120,
        cache_size: int = 256,
    ) -> None:
        self._store = store
        self._vectors = vector_manager
        self._embedding = embedding
        self._threshold = max(0.0, min(1.0, float(threshold)))
        self._max_items = max(1, int(max_items))
        self._query_timeout = max(0.02, float(query_timeout_ms) / 1000.0)
        self._cache: "OrderedDict[str, List[float]]" = OrderedDict()
        self._cache_size = max(8, int(cache_size))
        self._warming: set[str] = set()

    # ── 查询向量缓存 ────────────────────────────────────────────
    def _cache_get(self, key: str) -> Optional[List[float]]:
        if key in self._cache:
            self._cache.move_to_end(key)
            return self._cache[key]
        return None

    def _cache_put(self, key: str, vector: List[float]) -> None:
        self._cache[key] = vector
        self._cache.move_to_end(key)
        while len(self._cache) > self._cache_size:
            self._cache.popitem(last=False)

    async def _embed_query(self, text: str) -> Optional[List[float]]:
        """取查询向量：先查缓存，再在预算内请求，超时转后台预热。"""

        if self._embedding is None or not self._embedding.ready:
            return None

        cached = self._cache_get(text)
        if cached is not None:
            return cached

        try:
            vector = await asyncio.wait_for(self._embedding.embed_one(text), timeout=self._query_timeout)
        except asyncio.TimeoutError:
            self._warm_in_background(text)
            return None

        if vector is not None:
            self._cache_put(text, vector)
        return vector

    def _warm_in_background(self, text: str) -> None:
        """后台补齐查询向量，避免重复预热同一文本。"""

        if self._embedding is None or text in self._warming:
            return
        self._warming.add(text)

        async def _warm() -> None:
            try:
                vector = await self._embedding.embed_one(text)
                if vector is not None:
                    self._cache_put(text, vector)
            except Exception:
                pass
            finally:
                self._warming.discard(text)

        try:
            asyncio.create_task(_warm())
        except RuntimeError:
            self._warming.discard(text)

    async def search(self, query: str) -> List[RecallHit]:
        """对当前消息检索相关刻印。

        Args:
            query: 用户当前消息文本。

        Returns:
            List[RecallHit]: 按得分降序，最多 ``max_items`` 条。
        """

        text = str(query or "").strip()
        if not text:
            return []

        actives = [item for item in self._store.all_items() if item.active]
        if not actives:
            return []

        # ① 别名精确快路径
        normalized = _normalize(text)
        alias_hits: List[RecallHit] = []
        remainder = actives
        matched_ids: set[str] = set()
        for item in actives:
            title = _normalize(item.title)
            aliases = {_normalize(alias) for alias in item.aliases if alias}
            if normalized == title or normalized in aliases or any(
                alias and len(alias) >= 2 and alias in normalized for alias in aliases
            ):
                alias_hits.append(RecallHit(item=item, score=1.0, path="alias"))
                matched_ids.add(item.id)

        if alias_hits:
            alias_hits.sort(key=lambda hit: hit.score, reverse=True)
            hits = alias_hits[: self._max_items]
            if len(hits) >= self._max_items:
                return hits
            remainder = [item for item in actives if item.id not in matched_ids]
        else:
            hits = []

        # ② 向量语义
        if (
            self._embedding is not None
            and self._embedding.ready
            and self._vectors is not None
            and self._vectors.ready
        ):
            vector = await self._embed_query(text)
            if vector:
                scored = self._vectors.search(vector, remainder, self._threshold, self._max_items)
                for score, item in scored:
                    if len(hits) >= self._max_items:
                        break
                    hits.append(RecallHit(item=item, score=score, path="vector"))
                if hits:
                    return hits

        # ③ 文件检索降级
        for score, item in file_search(text, remainder, self._max_items - len(hits)):
            if item.id in {hit.item.id for hit in hits}:
                continue
            hits.append(RecallHit(item=item, score=score, path="file"))
            if len(hits) >= self._max_items:
                break

        return hits

    def resident(self, min_depth: int, max_items: int, max_chars: int) -> List[EngraveItem]:
        """挑选常驻注入条目。

        排序权重：深度 × 新近度 × 召回次数。

        Args:
            min_depth: 最低深度。
            max_items: 条数上限。
            max_chars: 总字符上限。

        Returns:
            List[EngraveItem]: 已按权重降序并受预算约束的条目。
        """

        candidates = [
            item for item in self._store.all_items()
            if item.active and item.depth >= int(min_depth)
        ]
        if not candidates:
            return []

        now = datetime.now()

        def weight(item: EngraveItem) -> float:
            age_days = 0.0
            try:
                seen = datetime.strptime(item.last_seen or item.first_seen, "%Y-%m-%d %H:%M:%S")
                age_days = max(0.0, (now - seen).total_seconds() / 86400)
            except Exception:
                age_days = 0.0
            recency = 0.9 ** (age_days / 30)
            access = 1.0 + 0.05 * min(item.access_count, 20)
            return float(item.depth) * recency * access

        candidates.sort(key=weight, reverse=True)

        selected: List[EngraveItem] = []
        used = 0
        for item in candidates:
            cost = len(item.title) + len(item.canonical) + 8
            if len(selected) >= max(1, int(max_items)) or used + cost > int(max_chars):
                break
            selected.append(item)
            used += cost
        return selected


def render_resident(items: Sequence[EngraveItem]) -> str:
    """渲染常驻注入块。"""

    if not items:
        return ""
    lines = ["【已刻印】"]
    for item in items:
        date = (item.first_seen or "")[:10]
        suffix = f"（{date}）" if date else ""
        lines.append(f"- {item.title}：{item.canonical}{suffix}")
    return "\n".join(lines)


def render_hits(hits: Sequence[RecallHit]) -> str:
    """渲染按需召回的完整注入块，包含原话。"""

    if not hits:
        return ""
    blocks: List[str] = []
    for hit in hits:
        item = hit.item
        date = (item.first_seen or "")[:10]
        header = f"【刻印·{item.title}】" + (f"（{date}）" if date else "")
        body = [header, item.canonical]
        if item.verbatim:
            body.append(f"他的原话：「{item.verbatim}」")
        blocks.append("\n".join(body))
    return "\n\n".join(blocks)


def touch_access(store: EngraveStore, items: Sequence[EngraveItem]) -> None:
    """更新召回统计（不落盘，由调用方在合适时机统一 flush）。"""

    now = _now()
    for item in items:
        item.access_count += 1
        item.last_access = now
