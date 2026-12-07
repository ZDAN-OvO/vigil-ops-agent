from psycopg import sql

from vigil_kb.db import Database

INDEXES = {
    "documents_scope": sql.SQL("ON kb.documents (tenant_id, environment) WHERE deleted_at IS NULL"),
    "documents_acl": sql.SQL("ON kb.documents USING gin (acl_roles) WHERE deleted_at IS NULL"),
    "chunks_search_trgm": sql.SQL("ON kb.chunks USING gin (search_text gin_trgm_ops)"),
    "chunk_embeddings_chunk": sql.SQL("ON kb.chunk_embeddings (chunk_id)"),
}


async def build_indexes(db: Database) -> list[str]:
    # 会话锁防止两个运维进程同时修复失效索引；连接保持 autocommit。
    async with db.connect(autocommit=True) as conn:
        await conn.execute("SET statement_timeout = 0")
        await conn.execute("SELECT pg_advisory_lock(831750214)")
        for name, definition in INDEXES.items():
            row = await (
                await conn.execute(
                    """
                SELECT i.indisvalid FROM pg_index i
                JOIN pg_class c ON i.indexrelid = c.oid
                JOIN pg_namespace n ON c.relnamespace = n.oid
                WHERE n.nspname = 'kb' AND c.relname = %s
            """,
                    (name,),
                )
            ).fetchone()
            if row and not row["indisvalid"]:
                await conn.execute(
                    sql.SQL("DROP INDEX CONCURRENTLY {}").format(sql.Identifier("kb", name))
                )
            await conn.execute(
                sql.SQL("CREATE INDEX CONCURRENTLY IF NOT EXISTS {} {}").format(
                    sql.Identifier(name), definition
                )
            )
        return list(INDEXES)
