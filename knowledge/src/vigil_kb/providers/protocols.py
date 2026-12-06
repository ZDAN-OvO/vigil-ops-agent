from collections.abc import Sequence
from typing import Protocol

from vigil_kb.models import EmbeddingSpec


class Embedder(Protocol):
    async def embed(self, spec: EmbeddingSpec, texts: Sequence[str]) -> list[list[float]]: ...


class Reranker(Protocol):
    async def rerank(self, query: str, documents: Sequence[str]) -> list[tuple[int, float]]: ...
