"""OpenAI 兼容与 Ollama Embedding 请求，以及向量数据边界。"""

from __future__ import annotations

from hashlib import sha256
from math import hypot, isfinite
from sys import float_info
from time import monotonic
from urllib.parse import urlsplit

import httpx

from service.config import get_env_or_dotenv as env
from service.utils import replay_hooks


PROVIDER_URLS = {
    "openai": "https://api.openai.com/v1",
    "siliconflow": "https://api.siliconflow.cn/v1",
    "ollama": "http://127.0.0.1:11434",
}


class EmbeddingError(ValueError):
    def __init__(self, code: str):
        super().__init__(f"Embedding 请求失败 ({code})")
        self.code = code


def valid_base_url(value: str) -> bool:
    try:
        parsed = urlsplit(value)
        return (parsed.scheme in {"http", "https"} and bool(parsed.hostname)
                and parsed.username is None and not parsed.query and not parsed.fragment)
    except ValueError:
        return False


def normalize_vector(values: list) -> list[float]:
    """拒绝空向量、非有限数、布尔值和零向量，按 L2 归一化。"""
    if not isinstance(values, list) or not values or len(values) > 65535:
        raise EmbeddingError("invalid_response")
    try:
        if any(type(value) not in (int, float) or not isfinite(value) for value in values):
            raise EmbeddingError("invalid_response")
        scale = max(map(abs, values))
        if not scale:
            raise EmbeddingError("invalid_response")
        norm = hypot(*values)
        if float_info.min <= norm < float("inf"):
            return [value / norm for value in values]
        # 先缩放会带来额外舍入，仅在范数溢出或是次正规数时使用。
        scaled = [value / scale for value in values]
    except OverflowError:
        raise EmbeddingError("invalid_response") from None
    norm = hypot(*scaled)
    return [value / norm for value in scaled]


class EmbeddingClient:
    """使用独立 MEMORY_EMBEDDING_* 配置，回放时禁止访问真实服务。"""

    def __init__(self, *, provider=None, base_url=None, api_key=None, model=None, transport=None):
        self.provider = (provider or env("MEMORY_EMBEDDING_PROVIDER", "openai")).strip().lower()
        self.base_url = (base_url or env("MEMORY_EMBEDDING_BASE_URL")
                         or PROVIDER_URLS.get(self.provider, "")).strip().rstrip("/")
        self.api_key = (api_key if api_key is not None else env("MEMORY_EMBEDDING_API_KEY")).strip()
        self.model = (model if model is not None else env("MEMORY_EMBEDDING_MODEL")).strip()
        # 同名模型在不同服务端可能使用不同权重，模型名与端点一起标识向量空间。
        fingerprint = sha256(f"{self.provider}\n{self.base_url}\n{self.model}".encode()).hexdigest()
        self.model_key = f"{self.model[:60]}@{fingerprint}"
        self.transport = transport

    def embed(self, texts: list[str], *, timeout: float | None = None) -> list[list[float]]:
        """返回与输入顺序一致、维度统一的单位向量。"""
        if not texts:
            return []
        if any(not isinstance(text, str) or not text.strip() for text in texts):
            raise EmbeddingError("invalid_input")
        interceptor = replay_hooks.memory_interceptor.get()
        if interceptor is not None:
            raw = interceptor.embedding(self, texts, timeout=timeout)
        else:
            raw = self._live_embed(texts, timeout)
        if not isinstance(raw, list) or len(raw) != len(texts):
            raise EmbeddingError("invalid_response")
        vectors = [normalize_vector(values) for values in raw]
        if any(len(vector) != len(vectors[0]) for vector in vectors):
            raise EmbeddingError("invalid_response")
        return vectors

    def _live_embed(self, texts: list[str], timeout: float | None) -> list:
        if not self.model or self.provider not in PROVIDER_URLS or not valid_base_url(self.base_url):
            raise EmbeddingError("invalid_configuration")
        if self.provider != "ollama" and not self.api_key:
            raise EmbeddingError("missing_api_key")
        try:
            seconds = float(env("MEMORY_EMBEDDING_TIMEOUT_SECONDS", "15")) if timeout is None else timeout
        except ValueError:
            raise EmbeddingError("invalid_configuration") from None
        if not isfinite(seconds) or seconds <= 0:
            raise EmbeddingError("invalid_configuration")

        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else None
        deadline = monotonic() + seconds
        try:
            with httpx.Client(headers=headers, transport=self.transport) as client:
                if self.provider == "ollama":
                    return self._ollama(client, texts, deadline)
                response = self._post(client, "/embeddings", {"input": texts}, deadline)
                entries = self._json(response)["data"]
                indices = [entry["index"] for entry in entries]
                if any(type(index) is not int for index in indices) or sorted(indices) != list(range(len(texts))):
                    raise EmbeddingError("invalid_response")
                return [entry["embedding"] for entry in sorted(entries, key=lambda item: item["index"])]
        except httpx.TimeoutException:
            raise EmbeddingError("timeout") from None
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            code = ("unauthorized" if status in (401, 403) else "rate_limited" if status == 429
                    else "unavailable" if status >= 500 else "http_error")
            raise EmbeddingError(code) from None
        except httpx.RequestError:
            raise EmbeddingError("network_error") from None
        except (KeyError, TypeError, IndexError):
            raise EmbeddingError("invalid_response") from None

    @staticmethod
    def _json(response: httpx.Response) -> dict:
        response.raise_for_status()
        try:
            value = response.json()
        except ValueError:
            raise EmbeddingError("invalid_response") from None
        if not isinstance(value, dict):
            raise EmbeddingError("invalid_response")
        return value

    def _ollama(self, client: httpx.Client, texts: list[str], deadline: float) -> list:
        response = self._post(client, "/api/embed", {"input": texts}, deadline)
        if response.status_code != 404:
            return self._json(response)["embeddings"]
        return [self._json(self._post(client, "/api/embeddings", {"prompt": text}, deadline))["embedding"]
                for text in texts]

    def _post(self, client: httpx.Client, path: str, payload: dict, deadline: float) -> httpx.Response:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise EmbeddingError("timeout")
        return client.post(f"{self.base_url}{path}", json={"model": self.model, **payload}, timeout=remaining)
