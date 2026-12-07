import json

import httpx
import pytest

from vigil_kb.config import Settings
from vigil_kb.models import EmbeddingSpec, KnowledgeError
from vigil_kb.providers.embedding import HTTPEmbedder, vector_literal
from vigil_kb.providers.rerank import HTTPReranker, validate_ranks


async def test_independent_http_api_configuration_and_embedding_batches():
    requests = []

    def handle(request):
        payload = json.loads(request.content)
        requests.append(
            (request.url.host, request.url.path, request.headers.get("authorization"), payload)
        )
        if request.url.path.endswith("embeddings"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"index": i, "embedding": [i + 1, 2]}
                        for i in reversed(range(len(payload["input"])))
                    ]
                },
            )
        return httpx.Response(200, json={"results": [{"index": 0, "relevance_score": 0.9}]})

    settings = Settings(
        database_url="postgresql:///unused",
        embedding_batch_size=2,
        embedding_providers={
            "local": {"base_url": "http://local:11434", "api_key": "embedding-test"}
        },
        rerank_base_url="https://rerank.example/v1",
        rerank_api_key="rerank-test",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        embedder = HTTPEmbedder(settings, client)
        reranker = HTTPReranker(settings, client)
        assert await embedder.embed(
            EmbeddingSpec("bge-m3", 2, "v2", "local"), ["  A\nB  ", "C", "D"]
        ) == [[1, 2], [2, 2], [1, 2]]
        scores = await reranker.rerank("query", ["some text"])
        assert scores == [(0, 0.9)]
        validate_ranks(scores, 1)
    assert requests == [
        (
            "local",
            "/v1/embeddings",
            "Bearer embedding-test",
            {"model": "bge-m3", "input": ["A B", "C"]},
        ),
        ("local", "/v1/embeddings", "Bearer embedding-test", {"model": "bge-m3", "input": ["D"]}),
        (
            "rerank.example",
            "/v1/rerank",
            "Bearer rerank-test",
            {
                "model": "BAAI/bge-reranker-v2-m3",
                "query": "query",
                "documents": ["some text"],
                "top_n": 1,
            },
        ),
    ]


@pytest.mark.parametrize("vector", [[1], [0, 0], [1, float("nan")], [1, True]])
def test_bad_vector_is_rejected(vector):
    with pytest.raises(KnowledgeError, match="向量维度"):
        vector_literal(vector, 2)


@pytest.mark.parametrize(
    "ranks", [[(0, 0.8), (0, 0.9)], [(1, 0.8)], [(1, 0.8), (2, 0.9)], [(0, 0.8), (1, float("inf"))]]
)
def test_bad_reranker_response_is_rejected(ranks):
    with pytest.raises(KnowledgeError, match="重排服务响应"):
        validate_ranks(ranks, 2)
