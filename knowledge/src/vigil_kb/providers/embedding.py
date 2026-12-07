import math
import re
from collections.abc import Sequence

import httpx

from vigil_kb.config import ProviderSettings, Settings
from vigil_kb.models import EmbeddingSpec, KnowledgeError


def validate_spec(spec: EmbeddingSpec) -> None:
    if not spec.model.strip() or not spec.provider.strip() or not 1 <= spec.dim <= 16000:
        raise KnowledgeError("向量配置无效")
    if spec.preprocess_version not in {"v1", "v2"}:
        raise KnowledgeError(f"未知向量预处理版本 {spec.preprocess_version}")


def vector_literal(values: list[float], dimension: int) -> str:
    if (
        len(values) != dimension
        or any(
            type(value) not in {int, float} or not math.isfinite(value) or abs(value) > 3.4e38
            for value in values
        )
        or not any(abs(value) >= 1e-38 for value in values)
    ):
        raise KnowledgeError("向量维度不匹配或数值无效")
    return "[" + ",".join(str(value) for value in values) + "]"


def endpoint(base_url: str, path: str) -> str:
    base = base_url.rstrip("/")
    return f"{base}/{path}" if base.endswith("/v1") else f"{base}/v1/{path}"


class HTTPEmbedder:
    def __init__(self, settings: Settings, client: httpx.AsyncClient):
        self.client = client
        self.batch_size = settings.embedding_batch_size
        self.providers = {
            **settings.embedding_providers,
            "default": ProviderSettings(
                base_url=settings.embedding_base_url,
                api_key=settings.embedding_api_key,
            ),
        }

    async def embed(self, spec: EmbeddingSpec, texts: Sequence[str]) -> list[list[float]]:
        validate_spec(spec)
        provider = self.providers.get(spec.provider)
        if provider is None:
            raise KnowledgeError(f"未配置向量提供方 {spec.provider}")
        prepared = (
            [re.sub(r"\s+", " ", text).strip() for text in texts]
            if spec.preprocess_version == "v2"
            else texts
        )
        headers = (
            {"Authorization": f"Bearer {provider.api_key.get_secret_value()}"}
            if provider.api_key
            else {}
        )
        vectors = []
        for offset in range(0, len(prepared), self.batch_size):
            batch = prepared[offset : offset + self.batch_size]
            try:
                response = await self.client.post(
                    endpoint(provider.base_url, "embeddings"),
                    headers=headers,
                    json={"model": spec.model, "input": list(batch)},
                )
                response.raise_for_status()
                ordered = sorted(response.json()["data"], key=lambda item: item["index"])
                if [item["index"] for item in ordered] != list(range(len(batch))):
                    raise ValueError("向量结果索引不完整")
                vectors.extend(item["embedding"] for item in ordered)
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                raise KnowledgeError("Embedding 服务调用失败或响应格式无效") from exc
        return vectors
