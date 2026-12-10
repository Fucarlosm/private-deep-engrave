"""对外模型调用：嵌入与学习用 LLM。

两者均为插件独立配置，直接通过 httpx 请求，不经过主程序模型层。
所有方法在任何失败情形下都返回明确结果而不抛异常，由调用方决定降级。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

import httpx

from .config_model import EmbeddingSection, LLMSection, resolve_embedding_endpoint, resolve_llm_endpoint

try:  # numpy 仅用于向量运算；缺失时纯 Python 兜底
    import numpy as np
except Exception:  # pragma: no cover
    np = None  # type: ignore


class ProviderError(Exception):
    """provider 调用失败。"""


@dataclass(slots=True)
class EmbedResult:
    """一次嵌入请求的结果。"""

    ok: bool
    vectors: List[List[float]] = field(default_factory=list)
    error: str = ""
    latency_ms: float = 0.0
    status: int = 0


@dataclass(slots=True)
class LLMResult:
    """一次文本生成的结果。"""

    ok: bool
    text: str = ""
    error: str = ""
    latency_ms: float = 0.0
    status: int = 0
    raw: Dict[str, Any] = field(default_factory=dict)


def _truncate(text: str, limit: int) -> str:
    """按字符数截断，避免超长文本浪费配额。"""

    text = str(text or "")
    limit = max(16, int(limit))
    return text if len(text) <= limit else text[:limit]


class _HttpMixin:
    """共享的 httpx 请求与退避逻辑。

    复用单个 ``AsyncClient`` 而不是每次请求新建：新建客户端要重新建连，
    在 Windows 上单是握手就可能吃掉数百毫秒，会直接击穿召回的超时预算。
    """

    _client: Optional[httpx.AsyncClient] = None

    def _make_client(self, timeout: float, connect_timeout: float) -> httpx.AsyncClient:
        """惰性创建并复用长连接客户端。"""

        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(timeout, connect=connect_timeout),
                follow_redirects=True,
                limits=httpx.Limits(max_keepalive_connections=4, keepalive_expiry=60.0),
            )
        return self._client

    async def aclose(self) -> None:
        """关闭长连接，插件卸载时调用。"""

        client = self._client
        self._client = None
        if client is not None and not client.is_closed:
            try:
                await client.aclose()
            except Exception:
                pass

    @staticmethod
    def _backoff(attempt: int, base: float) -> float:
        return base * (2 ** attempt)

    @staticmethod
    def _explain_status(status: int, body: str) -> str:
        """把 HTTP 状态码翻译成可读原因。"""

        snippet = (body or "").strip().replace("\n", " ")[:200]
        mapping = {
            400: "请求格式错误",
            401: "密钥无效或未授权",
            403: "无权访问该模型",
            404: "接口地址或模型名不存在",
            413: "请求体过大",
            429: "触发限流",
            500: "服务端错误",
            502: "网关错误",
            503: "服务暂不可用",
            504: "网关超时",
        }
        reason = mapping.get(status, f"HTTP {status}")
        return f"{reason}（{snippet}）" if snippet else reason


class EmbeddingClient(_HttpMixin):
    """嵌入模型客户端。"""

    def __init__(self, section: EmbeddingSection) -> None:
        self._section = section
        self._endpoint = resolve_embedding_endpoint(section)
        self._semaphore = asyncio.Semaphore(max(1, int(section.max_concurrent or 1)))

    # ── 状态 ────────────────────────────────────────────────────
    @property
    def enabled(self) -> bool:
        return bool(self._section.enabled)

    @property
    def ready(self) -> bool:
        """配置齐全且允许直连时才可用。"""

        return (
            self.enabled
            and str(self._section.provider or "").strip().lower() == "openai_compatible"
            and self._endpoint.ready
        )

    @property
    def dimension(self) -> int:
        return max(1, int(self._section.dimension or 1))

    @property
    def model(self) -> str:
        return self._endpoint.model

    def describe(self) -> Dict[str, Any]:
        """返回给 WebUI 的只读状态。"""

        return {
            "enabled": self.enabled,
            "provider": self._section.provider,
            "ready": self.ready,
            "model": self.model,
            "dimension": self.dimension,
            "url": self._endpoint.url,
            "has_key": bool(self._endpoint.headers),
        }

    # ── 请求 ────────────────────────────────────────────────────
    async def embed(self, texts: Sequence[str]) -> EmbedResult:
        """批量生成嵌入向量。

        Args:
            texts: 待嵌入文本列表。

        Returns:
            EmbedResult: 成功时 ``vectors`` 与 ``texts`` 等长且同序。
        """

        cleaned = [_truncate(_normalize_input(t), self._section.max_chars_per_text) for t in texts]
        if not cleaned:
            return EmbedResult(ok=True, vectors=[])
        if not self.ready:
            return EmbedResult(ok=False, error="嵌入模型未配置或不支持直连")

        vectors: List[List[float]] = []
        total_latency = 0.0

        batch_size = max(1, int(self._section.batch_size or 1))
        for start in range(0, len(cleaned), batch_size):
            batch = cleaned[start : start + batch_size]
            result = await self._embed_batch(batch)
            if not result.ok:
                return result
            vectors.extend(result.vectors)
            total_latency += result.latency_ms

        return EmbedResult(ok=True, vectors=vectors, latency_ms=total_latency)

    async def embed_one(self, text: str) -> Optional[List[float]]:
        """单条嵌入，失败返回 None。"""

        result = await self.embed([text])
        if not result.ok or not result.vectors:
            return None
        return result.vectors[0]

    async def _embed_batch(self, batch: List[str]) -> EmbedResult:
        payload = {
            "model": self._endpoint.model,
            "input": batch,
            "encoding_format": "float",
        }
        async with self._semaphore:
            result = await self._post_with_retry(payload)
        if not result.ok:
            return EmbedResult(ok=False, error=result.error, status=result.status, latency_ms=result.latency_ms)

        raw = result.raw
        data = raw.get("data")
        if not isinstance(data, list) or len(data) != len(batch):
            return EmbedResult(ok=False, error="嵌入服务返回条数与请求不符", status=result.status)
        try:
            ordered = sorted(data, key=lambda item: int(item.get("index", 0)))
            vectors = [list(map(float, item["embedding"])) for item in ordered]
        except Exception as exc:
            return EmbedResult(ok=False, error=f"嵌入结果解析失败: {exc}", status=result.status)

        expected = self.dimension
        for index, vector in enumerate(vectors):
            if len(vector) != expected:
                return EmbedResult(
                    ok=False,
                    error=f"向量维度不符：期望 {expected}，第 {index} 条为 {len(vector)}",
                    status=result.status,
                )

        if self._section.normalize:
            vectors = [_l2_normalize(vector) for vector in vectors]

        return EmbedResult(ok=True, vectors=vectors, latency_ms=result.latency_ms, status=result.status)

    async def _post_with_retry(self, payload: Dict[str, Any]) -> LLMResult:
        attempts = max(0, int(self._section.max_retries or 0)) + 1
        last_error = ""
        started = asyncio.get_event_loop().time()
        for attempt in range(attempts):
            try:
                client = self._make_client(
                    float(self._section.timeout_seconds or 15),
                    float(self._section.connect_timeout_seconds or 5),
                )
                response = await client.post(
                    self._endpoint.url,
                    headers=self._endpoint.headers,
                    json=payload,
                )
                latency = (asyncio.get_event_loop().time() - started) * 1000
                if response.status_code == 200:
                    try:
                        return LLMResult(ok=True, raw=response.json(), latency_ms=latency, status=200)
                    except Exception as exc:
                        return LLMResult(ok=False, error=f"响应不是合法 JSON: {exc}", latency_ms=latency, status=200)
                last_error = self._explain_status(response.status_code, response.text)
                # 4xx 除限流外不重试
                if 400 <= response.status_code < 500 and response.status_code != 429:
                    return LLMResult(ok=False, error=last_error, latency_ms=latency, status=response.status_code)
            except httpx.ConnectTimeout:
                last_error = "连接超时"
            except httpx.ReadTimeout:
                last_error = "读取超时"
            except Exception as exc:
                last_error = f"请求失败: {exc}"

            if attempt < attempts - 1:
                await asyncio.sleep(self._backoff(attempt, float(self._section.retry_backoff_seconds or 1.5)))

        return LLMResult(ok=False, error=last_error, latency_ms=(asyncio.get_event_loop().time() - started) * 1000)

    async def health_check(self) -> Dict[str, Any]:
        """发一条探针文本，返回可展示的健康状态。"""

        if not self.ready:
            return {"ok": False, "error": "未配置或 provider 不支持直连", "latency_ms": 0.0}
        result = await self.embed(["健康检查"])
        if not result.ok:
            return {"ok": False, "error": result.error, "latency_ms": result.latency_ms}
        return {
            "ok": True,
            "latency_ms": round(result.latency_ms, 1),
            "dimension": len(result.vectors[0]) if result.vectors else 0,
        }


class LLMClient(_HttpMixin):
    """学习用文本生成客户端。"""

    def __init__(self, section: LLMSection) -> None:
        self._section = section
        self._endpoint = resolve_llm_endpoint(section)

    @property
    def ready(self) -> bool:
        return (
            str(self._section.provider or "").strip().lower() == "openai_compatible"
            and self._endpoint.ready
        )

    def describe(self) -> Dict[str, Any]:
        return {
            "provider": self._section.provider,
            "ready": self.ready,
            "model": self._endpoint.model,
            "url": self._endpoint.url,
            "has_key": bool(self._endpoint.headers),
        }

    async def complete(self, system: str, user: str) -> LLMResult:
        """发起一次 chat/completions 请求。

        Args:
            system: 系统提示。
            user: 用户内容。

        Returns:
            LLMResult: ``text`` 为去除首尾空白的模型输出。
        """

        if not self.ready:
            return LLMResult(ok=False, error="学习用 LLM 未配置或不支持直连")

        payload = {
            "model": self._endpoint.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": float(self._section.temperature or 0.2),
            "max_tokens": int(self._section.max_tokens or 8192),
            "stream": False,
        }
        result = await self._post_with_retry(payload)
        if not result.ok:
            return result

        try:
            choices = result.raw.get("choices") or []
            choice = choices[0]
            content = choice["message"]["content"]
            finish_reason = str(choice.get("finish_reason") or "")
        except Exception as exc:
            return LLMResult(ok=False, error=f"响应结构异常: {exc}", status=result.status)

        text = str(content or "").strip()
        if not text:
            # 推理型模型会把 max_tokens 全用在 reasoning_content 上，
            # 此时 HTTP 200、content 为空、finish_reason=length。
            # 必须显式报错，否则上层会把「截断」误判成「没有可提炼内容」。
            if finish_reason == "length":
                return LLMResult(
                    ok=False,
                    error=f"输出被 max_tokens={int(self._section.max_tokens or 0)} 截断，正文为空；请调大 learning.llm.max_tokens",
                    latency_ms=result.latency_ms,
                    status=result.status,
                    raw=result.raw,
                )
            return LLMResult(
                ok=False,
                error=f"模型返回空正文（finish_reason={finish_reason or 'unknown'}）",
                latency_ms=result.latency_ms,
                status=result.status,
                raw=result.raw,
            )

        return LLMResult(
            ok=True,
            text=text,
            latency_ms=result.latency_ms,
            status=result.status,
            raw=result.raw,
        )

    async def _post_with_retry(self, payload: Dict[str, Any]) -> LLMResult:
        attempts = max(0, int(self._section.max_retries or 0)) + 1
        last_error = ""
        started = asyncio.get_event_loop().time()
        for attempt in range(attempts):
            try:
                client = self._make_client(float(self._section.timeout_seconds or 60), 10.0)
                response = await client.post(
                    self._endpoint.url,
                    headers=self._endpoint.headers,
                    json=payload,
                )
                latency = (asyncio.get_event_loop().time() - started) * 1000
                if response.status_code == 200:
                    try:
                        return LLMResult(ok=True, raw=response.json(), latency_ms=latency, status=200)
                    except Exception as exc:
                        return LLMResult(ok=False, error=f"响应不是合法 JSON: {exc}", latency_ms=latency, status=200)
                last_error = self._explain_status(response.status_code, response.text)
                if 400 <= response.status_code < 500 and response.status_code != 429:
                    return LLMResult(ok=False, error=last_error, latency_ms=latency, status=response.status_code)
            except httpx.ConnectTimeout:
                last_error = "连接超时"
            except httpx.ReadTimeout:
                last_error = "读取超时"
            except Exception as exc:
                last_error = f"请求失败: {exc}"

            if attempt < attempts - 1:
                await asyncio.sleep(self._backoff(attempt, 1.5))

        return LLMResult(ok=False, error=last_error)


# ══════════════════════════════════════════════════════════════════
# 向量工具
# ══════════════════════════════════════════════════════════════════


def _normalize_input(text: str) -> str:
    """嵌入前压平空白，避免无意义的 token 浪费。"""

    return " ".join(str(text or "").split())


def _l2_normalize(vector: List[float]) -> List[float]:
    """L2 归一化，使余弦等价于点积。"""

    if np is not None:
        array = np.asarray(vector, dtype="float32")
        norm = float(np.linalg.norm(array))
        if norm <= 1e-12:
            return list(map(float, array))
        return list(map(float, array / norm))

    total = sum(value * value for value in vector) ** 0.5
    if total <= 1e-12:
        return list(vector)
    return [value / total for value in vector]


def cosine_similarity(left: Sequence[float], right: Sequence[float]) -> float:
    """余弦相似度；两向量均已归一化时等价于点积。"""

    size = min(len(left), len(right))
    if size == 0:
        return 0.0
    if np is not None:
        a = np.asarray(left[:size], dtype="float32")
        b = np.asarray(right[:size], dtype="float32")
        denominator = float(np.linalg.norm(a) * np.linalg.norm(b))
        if denominator <= 1e-12:
            return 0.0
        return float(np.dot(a, b) / denominator)

    dot = sum(x * y for x, y in zip(left[:size], right[:size]))
    na = sum(x * x for x in left[:size]) ** 0.5
    nb = sum(y * y for y in right[:size]) ** 0.5
    if na <= 1e-12 or nb <= 1e-12:
        return 0.0
    return dot / (na * nb)


def encode_vectors(vectors: List[List[float]]) -> bytes:
    """把向量矩阵编码为小端 float32 裸字节。"""

    if np is not None:
        array = np.asarray(vectors, dtype="<f4")
        return array.tobytes()

    import struct

    buffer = bytearray()
    for vector in vectors:
        buffer.extend(struct.pack(f"<{len(vector)}f", *vector))
    return bytes(buffer)


def decode_vectors(blob: bytes, count: int, dimension: int) -> List[List[float]]:
    """从裸字节还原向量矩阵。"""

    if count <= 0 or dimension <= 0:
        return []
    if np is not None:
        array = np.frombuffer(blob, dtype="<f4")
        if array.size != count * dimension:
            raise ValueError(f"向量字节数不符：期望 {count * dimension}，实际 {array.size}")
        return array.reshape(count, dimension).astype("float32").tolist()

    import struct

    values = struct.unpack(f"<{count * dimension}f", blob)
    return [
        list(values[index * dimension : (index + 1) * dimension])
        for index in range(count)
    ]
