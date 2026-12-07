import asyncio
from collections.abc import Sequence
from uuid import UUID, uuid4

from vigil_kb.chunker import chunk_document
from vigil_kb.config import Settings
from vigil_kb.models import DocumentMetadata, EmbeddingSet, EmbeddingSpec, KnowledgeError
from vigil_kb.parsers import parse_document
from vigil_kb.providers.embedding import validate_spec, vector_literal
from vigil_kb.providers.protocols import Embedder
from vigil_kb.store import Store, embedding_set, fetch_all, fetch_one


async def lock_state(conn) -> UUID | None:
    state = await fetch_one(
        conn,
        """
        SELECT active_set_id FROM kb.embedding_state WHERE singleton FOR UPDATE
    """,
    )
    if state is None:
        raise KnowledgeError("向量集合状态未初始化")
    return state["active_set_id"]


async def lock_version(conn, version_id: UUID) -> dict:
    row = await fetch_one(
        conn,
        """
        SELECT v.*, d.current_version_id, d.deleted_at
        FROM kb.document_versions v JOIN kb.documents d
          ON d.tenant_id = v.tenant_id AND d.id = v.document_id
        WHERE v.id = %s FOR UPDATE OF d, v
    """,
        (version_id,),
    )
    if not row or row["deleted_at"] is not None:
        raise KnowledgeError("版本不存在或所属文档已删除")
    return row


class Lifecycle:
    def __init__(self, store: Store, embedder: Embedder, settings: Settings):
        self.store = store
        self.embedder = embedder
        self.settings = settings

    async def ingest(self, path, metadata: DocumentMetadata) -> UUID:
        parsed = await asyncio.to_thread(parse_document, path, self.settings)
        chunks = chunk_document(
            parsed, self.settings.chunk_chars, self.settings.table_context_chars
        )
        return await self.store.ingest(metadata, parsed, chunks)

    async def approve(self, version_id: UUID) -> None:
        async with self.store.db.connect() as conn:
            await lock_version(conn, version_id)
            await conn.execute(
                """
                UPDATE kb.document_versions SET review_status = 'approved'
                WHERE id = %s AND review_status = 'draft'
            """,
                (version_id,),
            )

    async def vectors_for(self, target: EmbeddingSet, chunks: Sequence[dict]) -> list[tuple]:
        if not chunks:
            return []
        vectors = await self.embedder.embed(target.spec, [row["search_text"] for row in chunks])
        if len(vectors) != len(chunks):
            raise KnowledgeError("向量结果数量与待索引切片数量不一致")
        return [
            (target.id, row["id"], target.spec.dim, vector_literal(vector, target.spec.dim))
            for row, vector in zip(chunks, vectors, strict=True)
        ]

    async def publish(self, version_id: UUID) -> None:
        prepared: dict[UUID, list[tuple]] = {}
        while True:
            async with self.store.db.connect() as conn:
                active = await lock_state(conn)
                version = await lock_version(conn, version_id)
                if version["current_version_id"] == version_id:
                    return
                if version["review_status"] != "approved":
                    raise KnowledgeError("发布前必须审核批准")
                if version["published_at"] is not None:
                    raise KnowledgeError("历史版本不能直接重新发布，请导入新的版本")
                if active is None:
                    raise KnowledgeError("发布前必须初始化活跃向量集合")
                sets = await fetch_all(
                    conn,
                    """
                    SELECT * FROM kb.embedding_sets WHERE id = %s OR status = 'backfilling'
                    ORDER BY id
                """,
                    (active,),
                )
                missing = [embedding_set(row) for row in sets if row["id"] not in prepared]
                if not missing:
                    await self._insert_embeddings(
                        conn, [item for row in sets for item in prepared[row["id"]]]
                    )
                    await conn.execute(
                        """
                        UPDATE kb.document_versions SET published_at = statement_timestamp() WHERE id = %s
                    """,
                        (version_id,),
                    )
                    await conn.execute(
                        """
                        UPDATE kb.documents SET current_version_id = %s WHERE tenant_id = %s AND id = %s
                    """,
                        (version_id, version["tenant_id"], version["document_id"]),
                    )
                    return
                chunks = await fetch_all(
                    conn,
                    """
                    SELECT id, search_text FROM kb.chunks WHERE version_id = %s ORDER BY ordinal
                """,
                    (version_id,),
                )
            # 回来后复查所有 backfilling 和当前 active；锁外期间两者都可能发生变化。
            for target in missing:
                prepared[target.id] = await self.vectors_for(target, chunks)

    async def delete(self, tenant_id: str, document_id: str) -> None:
        async with self.store.db.connect() as conn:
            await lock_state(conn)
            result = await conn.execute(
                """
                UPDATE kb.documents
                SET deleted_at = COALESCE(deleted_at, statement_timestamp()), current_version_id = NULL
                WHERE tenant_id = %s AND id = %s
            """,
                (tenant_id, document_id),
            )
            if result.rowcount == 0:
                raise KnowledgeError("文档不存在")

    async def start_backfill(self, spec: EmbeddingSpec) -> tuple[UUID, list[UUID]]:
        validate_spec(spec)
        if spec.provider != "default" and spec.provider not in self.settings.embedding_providers:
            raise KnowledgeError(f"未配置向量提供方 {spec.provider}")
        target = uuid4()
        async with self.store.db.connect() as conn:
            await lock_state(conn)
            await conn.execute(
                """
                INSERT INTO kb.embedding_sets (id, model, dim, preprocess_version, provider, status)
                VALUES (%s, %s, %s, %s, %s, 'backfilling')
            """,
                (target, spec.model, spec.dim, spec.preprocess_version, spec.provider),
            )
            snapshot = await fetch_all(
                conn,
                """
                SELECT current_version_id FROM kb.documents WHERE current_version_id IS NOT NULL
                ORDER BY current_version_id
            """,
            )
        return target, [row["current_version_id"] for row in snapshot]

    async def abort_backfill(self, target_id: UUID) -> None:
        """显式放弃候选集合，保留向量与历史，停止后续发布双写。"""
        async with self.store.db.connect() as conn:
            active = await lock_state(conn)
            if target_id == active:
                raise KnowledgeError("不能取消当前活跃向量集合")
            row = await fetch_one(
                conn, "SELECT status FROM kb.embedding_sets WHERE id = %s FOR UPDATE", (target_id,)
            )
            if row is None or row["status"] != "backfilling":
                raise KnowledgeError("目标集合不在回填状态")
            await conn.execute(
                "UPDATE kb.embedding_sets SET status = 'retired' WHERE id = %s", (target_id,)
            )

    async def backfill(self, target_id: UUID, versions: list[UUID] | None = None) -> int:
        async with self.store.db.connect() as conn:
            row = await fetch_one(
                conn, "SELECT * FROM kb.embedding_sets WHERE id = %s", (target_id,)
            )
            if not row or row["status"] != "backfilling":
                raise KnowledgeError("目标集合不在回填状态")
            target = embedding_set(row)
            if versions is None:
                current = await fetch_all(
                    conn,
                    """
                    SELECT current_version_id FROM kb.documents WHERE current_version_id IS NOT NULL
                    ORDER BY current_version_id
                """,
                )
                versions = [item["current_version_id"] for item in current]
        total = 0
        for version in versions:
            async with self.store.db.connect() as conn:
                chunks = await fetch_all(
                    conn,
                    """
                    SELECT c.id, c.search_text FROM kb.chunks c
                    JOIN kb.documents d ON d.current_version_id = c.version_id
                    WHERE c.version_id = %s AND NOT EXISTS (
                        SELECT 1 FROM kb.chunk_embeddings e WHERE e.set_id = %s AND e.chunk_id = c.id
                    ) ORDER BY c.ordinal
                """,
                    (version, target.id),
                )
            vectors = await self.vectors_for(target, chunks)
            if vectors:
                async with self.store.db.connect() as conn:
                    await self._insert_embeddings(conn, vectors)
                total += len(vectors)
        return total

    async def switch_active_set(self, target_id: UUID) -> None:
        async with self.store.db.connect() as conn:
            active = await lock_state(conn)
            if target_id == active:
                return
            target = await fetch_one(
                conn, "SELECT status FROM kb.embedding_sets WHERE id = %s", (target_id,)
            )
            if not target or target["status"] != "backfilling":
                raise KnowledgeError("目标集合不在回填状态")
            missing = await fetch_one(
                conn,
                """
                SELECT c.id FROM kb.documents d
                JOIN kb.chunks c ON d.current_version_id = c.version_id
                WHERE NOT EXISTS (
                    SELECT 1 FROM kb.chunk_embeddings e WHERE e.set_id = %s AND e.chunk_id = c.id
                ) LIMIT 1
            """,
                (target_id,),
            )
            if missing:
                raise KnowledgeError("目标集合尚未覆盖全部当前版本，不能切换")
            await conn.execute(
                "UPDATE kb.embedding_sets SET status = 'retired' WHERE id = %s", (active,)
            )
            await conn.execute(
                "UPDATE kb.embedding_sets SET status = 'active' WHERE id = %s", (target_id,)
            )
            await conn.execute(
                "UPDATE kb.embedding_state SET active_set_id = %s WHERE singleton", (target_id,)
            )

    @staticmethod
    async def _insert_embeddings(conn, vectors: list[tuple]) -> None:
        async with conn.cursor() as cursor:
            await cursor.executemany(
                """
                INSERT INTO kb.chunk_embeddings (set_id, chunk_id, dim, embedding)
                VALUES (%s, %s, %s, %s::vector)
                ON CONFLICT (set_id, chunk_id) DO NOTHING
            """,
                vectors,
            )
