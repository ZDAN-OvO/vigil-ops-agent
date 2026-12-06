import math
from collections.abc import Sequence

import httpx

from vigil_kb.config import Settings
from vigil_kb.models import KnowledgeError
from vigil_kb.providers.embedding import endpoint


def validate_ranks(ranks: list[tuple[int, float]], count: int) -> None:
    indices = set()
    for index, score in ranks:
        if (
            type(index) is not int
            or not 0 <= index < count
            or index in indices
            or type(score) not in {int, float}
            or not math.isfinite(score)
        ):
            raise KnowledgeError("重排服务响应包含无效索引或分数")
        indices.add(index)
    if len(indices) != count:
        raise KnowledgeError("重排服务响应缺少候选项")


class HTTPReranker:
    def __init__(self, settings: Settings, client: httpx.AsyncClient):
        self.settings = settings
        self.client = client

    async def rerank(self, query: str, documents: Sequence[str]) -> list[tuple[int, float]]:
        key = self.settings.rerank_api_key
        headers = {"Authorization": f"Bearer {key.get_secret_value()}"} if key else {}
        try:
            response = await self.client.post(
                endpoint(self.settings.rerank_base_url, "rerank"),
                headers=headers,
                json={
                    "model": self.settings.rerank_model,
                    "query": query,
                    "documents": list(documents),
                    "top_n": len(documents),
                },
            )
            response.raise_for_status()
            return [(item["index"], item["relevance_score"]) for item in response.json()["results"]]
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            raise KnowledgeError("重排服务调用失败或响应格式无效") from exc
