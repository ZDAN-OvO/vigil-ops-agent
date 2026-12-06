from uuid import UUID

from vigil_kb.config import Settings
from vigil_kb.models import AccessContext, KnowledgeError, SearchInput
from vigil_kb.providers.embedding import vector_literal
from vigil_kb.providers.protocols import Embedder, Reranker
from vigil_kb.providers.rerank import validate_ranks
from vigil_kb.store import Store, fetch_all, fetch_one

CHUNK_FIELDS = """
    c.id AS chunk_id, c.content, c.search_text, c.section_or_page, v.id AS version_id,
           d.id AS document_id, v.source, d.knowledge_type, d.environment,
           v.effective_from, v.effective_to, v.review_status,
           statement_timestamp() AS retrieved_at
"""

CHUNK_JOIN = """
    FROM kb.documents d
    JOIN kb.document_versions v ON v.tenant_id = d.tenant_id AND v.document_id = d.id
    JOIN kb.chunks c ON c.version_id = v.id
"""

SELECT_CHUNKS = f"SELECT {CHUNK_FIELDS} {CHUNK_JOIN}"

ACCESSIBLE = """
    d.tenant_id = %(tenant)s AND d.acl_roles && %(roles)s::text[]
    AND d.environment = ANY(%(environments)s::text[])
"""

EFFECTIVE = """
    (v.effective_from IS NULL OR v.effective_from <= statement_timestamp())
    AND (v.effective_to IS NULL OR v.effective_to > statement_timestamp())
"""

VISIBLE = f"""
    ({ACCESSIBLE}) AND ({EFFECTIVE}) AND d.deleted_at IS NULL
    AND d.current_version_id = v.id AND v.review_status = 'approved' AND v.published_at IS NOT NULL
"""

CANDIDATES = f"""
    WITH eligible AS NOT MATERIALIZED (
        SELECT c.id AS chunk_id, c.search_text, e.embedding, e.set_id
        {CHUNK_JOIN}
        JOIN kb.chunk_embeddings e ON e.chunk_id = c.id AND e.set_id = %(set_id)s
        WHERE {VISIBLE}
          AND (%(types)s::text[] IS NULL OR d.knowledge_type = ANY(%(types)s::text[]))
          AND (%(service)s::text IS NULL OR d.service IS NULL OR d.service = %(service)s::text)
    ),
    vector_input AS MATERIALIZED (
        SELECT chunk_id, embedding, set_id, vector_dims(embedding) AS embedding_dim FROM eligible
    ),
    nearest AS (
        SELECT chunk_id,
               row_number() OVER (ORDER BY embedding <=> %(vector)s::vector, chunk_id) AS rank
        FROM vector_input
        ORDER BY embedding <=> %(vector)s::vector, chunk_id
        LIMIT 20
    ),
    keywords AS (
        SELECT chunk_id, row_number() OVER (
            ORDER BY word_similarity(%(query)s, search_text) DESC, chunk_id
        ) AS rank
        FROM eligible WHERE %(hybrid)s AND %(query)s <%% search_text
        ORDER BY word_similarity(%(query)s, search_text) DESC, chunk_id
        LIMIT 20
    ),
    combined AS (
        SELECT COALESCE(nearest.chunk_id, keywords.chunk_id) AS chunk_id,
               COALESCE(1.0 / (60 + nearest.rank), 0) + COALESCE(1.0 / (60 + keywords.rank), 0) AS rank
        FROM nearest FULL JOIN keywords USING (chunk_id)
    )
    SELECT {CHUNK_FIELDS}, observed.set_id AS _embedding_set_id,
           observed.embedding_dim AS _embedding_dim
    {CHUNK_JOIN} JOIN combined ON combined.chunk_id = c.id
    JOIN vector_input observed ON observed.chunk_id = c.id
    ORDER BY combined.rank DESC, combined.chunk_id LIMIT 20
"""

GET_CHUNK = f"""
    SELECT {CHUNK_FIELDS},
        CASE
            WHEN NOT ({ACCESSIBLE}) THEN 'access_denied'
            WHEN d.deleted_at IS NOT NULL THEN 'deleted'
            WHEN v.review_status <> 'approved' THEN 'not_approved'
            WHEN d.current_version_id IS DISTINCT FROM v.id OR v.published_at IS NULL THEN 'stale_version'
            WHEN NOT ({EFFECTIVE}) THEN 'not_effective'
        END AS denial
    {CHUNK_JOIN} WHERE c.id = %(chunk_id)s
"""

HIT_FIELDS = (
    "content",
    "document_id",
    "version_id",
    "chunk_id",
    "source",
    "section_or_page",
    "knowledge_type",
    "environment",
    "effective_from",
    "effective_to",
    "review_status",
    "retrieved_at",
)


def hit(row: dict, score: float) -> dict:
    result = {key: row[key] for key in HIT_FIELDS}
    for key in ("version_id", "chunk_id"):
        result[key] = str(result[key])
    for key in ("retrieved_at", "effective_from", "effective_to"):
        result[key] = result[key].isoformat() if result[key] is not None else None
    return {**result, "score": score, "evidence_eligible": False}


def scope(context: AccessContext) -> dict:
    return {
        "tenant": context.tenant_id,
        "roles": list(context.acl_roles),
        "environments": list(context.allowed_environments),
    }


class KnowledgeService:
    def __init__(self, store: Store, embedder: Embedder, reranker: Reranker, settings: Settings):
        self.store = store
        self.embedder = embedder
        self.reranker = reranker
        self.settings = settings

    async def health(self) -> dict:
        return await self.store.db.health()

    async def get_chunk(self, context: AccessContext, chunk_id: str) -> dict:
        try:
            identifier = UUID(chunk_id)
        except ValueError:
            return {"status": "denied", "code": "not_found", "chunk": None}
        async with self.store.db.connect() as conn:
            row = await fetch_one(conn, GET_CHUNK, {"chunk_id": identifier, **scope(context)})
        if row is None or row["denial"] is not None:
            return {
                "status": "denied",
                "code": row["denial"] if row else "not_found",
                "chunk": None,
            }
        return {"status": "ok", "chunk": hit(row, 0.0)}

    async def search(self, context: AccessContext, request: SearchInput) -> dict:
        # 集合和向量行保留不可变快照；即使切换指针也继续完成这一批查询。
        active_set = await self.store.active_set()
        vectors = await self.embedder.embed(active_set.spec, [request.query])
        if len(vectors) != 1:
            raise KnowledgeError("查询向量数量无效")
        filters = {
            **scope(context),
            "service": request.service,
            "types": [value.value for value in request.knowledge_types] or None,
        }
        async with self.store.db.connect() as conn:
            rows = await fetch_all(
                conn,
                CANDIDATES,
                {
                    **filters,
                    "set_id": active_set.id,
                    "vector": vector_literal(vectors[0], active_set.spec.dim),
                    "hybrid": self.settings.hybrid_search,
                    "query": request.query,
                },
            )
        if not rows:
            return {"status": "no_match", "hits": []}
        ranks = await self.reranker.rerank(request.query, [row["search_text"] for row in rows])
        validate_ranks(ranks, len(rows))
        scores = {
            rows[index]["chunk_id"]: score
            for index, score in ranks
            if score >= self.settings.rerank_threshold
        }
        if not scores:
            return {"status": "no_match", "hits": []}
        # 重排期间可能更新了版本或权限。返回前以同一条 SQL 刷新整个命中批次的可见性。
        async with self.store.db.connect() as conn:
            visible = await fetch_all(
                conn,
                f"""
                {SELECT_CHUNKS} WHERE c.id = ANY(%(ids)s::uuid[]) AND ({VISIBLE})
                  AND (%(types)s::text[] IS NULL OR d.knowledge_type = ANY(%(types)s::text[]))
                  AND (%(service)s::text IS NULL OR d.service IS NULL OR d.service = %(service)s::text)
            """,
                {**filters, "ids": list(scores)},
            )
        visible.sort(key=lambda row: (-scores[row["chunk_id"]], row["chunk_id"]))
        hits = [hit(row, scores[row["chunk_id"]]) for row in visible[: request.top_k]]
        return {"status": "ok" if hits else "no_match", "hits": hits}
