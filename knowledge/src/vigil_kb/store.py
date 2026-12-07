from uuid import UUID, uuid4

from vigil_kb.chunker import CHUNKER_VERSION
from vigil_kb.db import Database
from vigil_kb.models import (
    Chunk,
    DocumentMetadata,
    EmbeddingSet,
    EmbeddingSpec,
    KnowledgeError,
    ParsedDocument,
)


def embedding_set(row: dict) -> EmbeddingSet:
    return EmbeddingSet(
        row["id"],
        EmbeddingSpec(row["model"], row["dim"], row["preprocess_version"], row["provider"]),
    )


async def fetch_one(conn, statement, args=()):
    return await (await conn.execute(statement, args)).fetchone()


async def fetch_all(conn, statement, args=()):
    return await (await conn.execute(statement, args)).fetchall()


class Store:
    def __init__(self, db: Database):
        self.db = db

    async def ingest(
        self, metadata: DocumentMetadata, parsed: ParsedDocument, chunks: list[Chunk]
    ) -> UUID:
        if not chunks:
            raise KnowledgeError("解析结果没有可入库的切片")
        version_id = uuid4()
        identity = (metadata.tenant_id, metadata.document_id)
        roles = sorted(set(metadata.acl_roles))
        async with self.db.connect() as conn:
            await conn.execute(
                """
                INSERT INTO kb.documents (tenant_id, id, acl_roles, environment, knowledge_type, service, owner)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id, id) DO NOTHING
            """,
                (
                    *identity,
                    roles,
                    metadata.environment,
                    metadata.knowledge_type.value,
                    metadata.service,
                    metadata.owner,
                ),
            )
            document = await fetch_one(
                conn,
                """
                SELECT * FROM kb.documents WHERE tenant_id = %s AND id = %s FOR UPDATE
            """,
                identity,
            )
            if document["deleted_at"] is not None:
                raise KnowledgeError("文档已删除，请使用新的文档 ID")
            requested = (
                roles,
                metadata.environment,
                metadata.knowledge_type.value,
                metadata.service,
                metadata.owner,
            )
            stored = tuple(
                document[column]
                for column in ("acl_roles", "environment", "knowledge_type", "service", "owner")
            )
            if requested != stored:
                raise KnowledgeError("新版本的文档权限、类型、服务和负责人必须与文档一致")
            await conn.execute(
                """
                INSERT INTO kb.document_versions (
                    id, tenant_id, document_id, source, effective_from, effective_to,
                    parser_version, raw_sha256, normalized_sha256
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
                (
                    version_id,
                    *identity,
                    metadata.source,
                    metadata.effective_from,
                    metadata.effective_to,
                    parsed.parser_version,
                    parsed.raw_sha256,
                    parsed.normalized_sha256,
                ),
            )
            chunk_rows = [(uuid4(), chunk) for chunk in chunks]
            async with conn.cursor() as cursor:
                await cursor.executemany(
                    """
                    INSERT INTO kb.blocks
                        (version_id, ordinal, kind, content, section, page, line_start, line_end)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                    [
                        (
                            version_id,
                            index,
                            block.kind.value,
                            block.content,
                            list(block.section),
                            block.page,
                            block.line_start,
                            block.line_end,
                        )
                        for index, block in enumerate(parsed.blocks)
                    ],
                )
                await cursor.executemany(
                    """
                    INSERT INTO kb.chunks
                        (id, version_id, ordinal, content, search_text, section_or_page, chunker_version, sha256)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                    [
                        (
                            chunk_id,
                            version_id,
                            index,
                            chunk.content,
                            chunk.search_text,
                            chunk.location,
                            CHUNKER_VERSION,
                            chunk.sha256,
                        )
                        for index, (chunk_id, chunk) in enumerate(chunk_rows)
                    ],
                )
                await cursor.executemany(
                    """
                    INSERT INTO kb.chunk_blocks (version_id, chunk_id, block_ordinal)
                    VALUES (%s, %s, %s)
                """,
                    [
                        (version_id, chunk_id, ordinal)
                        for chunk_id, chunk in chunk_rows
                        for ordinal in chunk.block_ordinals
                    ],
                )
        return version_id

    async def active_set(self) -> EmbeddingSet:
        async with self.db.connect() as conn:
            row = await fetch_one(
                conn,
                """
                SELECT e.* FROM kb.embedding_state s
                JOIN kb.embedding_sets e ON e.id = s.active_set_id
                WHERE s.singleton AND e.status = 'active'
            """,
            )
            if row is None:
                raise KnowledgeError("知识库没有活跃向量集合")
            return embedding_set(row)

    async def set_status(self) -> list[dict]:
        async with self.db.connect() as conn:
            return await fetch_all(
                conn,
                """
                SELECT id, model, dim, preprocess_version, provider, distance, status, created_at
                FROM kb.embedding_sets ORDER BY created_at, id
            """,
            )
