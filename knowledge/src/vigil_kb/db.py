from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from importlib.resources import files

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from vigil_kb.models import KnowledgeError
from vigil_kb.parsers.base import sha256


def migrations() -> dict[str, tuple[str, str]]:
    directory = files("vigil_kb").joinpath("migrations")
    scripts = {}
    for item in sorted(directory.iterdir(), key=lambda entry: entry.name):
        if item.name.endswith(".sql"):
            contents = item.read_text(encoding="utf-8").replace("\r\n", "\n")
            scripts[item.name] = (contents, sha256(contents.encode()))
    return scripts


@dataclass(frozen=True)
class Database:
    dsn: str = field(repr=False)

    @asynccontextmanager
    async def connect(self, *, autocommit: bool = False) -> AsyncIterator[AsyncConnection]:
        async with await AsyncConnection.connect(
            self.dsn,
            autocommit=autocommit,
            row_factory=dict_row,
            connect_timeout=5,
            options="-c search_path=pg_catalog,public -c statement_timeout=30000",
        ) as conn:
            yield conn

    async def migrate(self) -> list[str]:
        scripts = migrations()
        async with self.connect() as conn:
            await conn.execute("SELECT pg_advisory_xact_lock(831750213)")
            extensions = await conn.execute(
                """SELECT e.extname FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace
                WHERE e.extname IN ('vector', 'pg_trgm') AND n.nspname = 'public'"""
            )
            missing = {"vector", "pg_trgm"} - {
                row["extname"] for row in await extensions.fetchall()
            }
            if missing:
                raise KnowledgeError(
                    f"目标数据库的 public schema 缺少扩展：{', '.join(sorted(missing))}"
                )
            await conn.execute("CREATE SCHEMA IF NOT EXISTS kb")
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS kb.schema_migrations (
                    name text PRIMARY KEY, checksum text NOT NULL,
                    applied_at timestamptz NOT NULL DEFAULT statement_timestamp()
                )
            """)
            rows = await conn.execute("SELECT name, checksum FROM kb.schema_migrations")
            applied = {row["name"]: row["checksum"] for row in await rows.fetchall()}
            if set(applied) - scripts.keys():
                raise KnowledgeError("数据库包含当前程序未知的知识库迁移")
            completed = []
            for name, (contents, checksum) in scripts.items():
                if name in applied:
                    if applied[name] != checksum:
                        raise KnowledgeError(f"迁移校验值不一致：{name}")
                    continue
                await conn.execute(contents)
                await conn.execute(
                    "INSERT INTO kb.schema_migrations (name, checksum) VALUES (%s, %s)",
                    (name, checksum),
                )
                completed.append(name)
            return completed

    async def health(self) -> dict:
        async with self.connect() as conn:
            rows = await conn.execute(
                "SELECT name, checksum FROM kb.schema_migrations ORDER BY name"
            )
            installed = {row["name"]: row["checksum"] for row in await rows.fetchall()}
            expected = {name: checksum for name, (_, checksum) in migrations().items()}
            row = await (
                await conn.execute("""
                SELECT e.id FROM kb.embedding_state s
                JOIN kb.embedding_sets e ON e.id = s.active_set_id
                WHERE s.singleton AND e.status = 'active'
            """)
            ).fetchone()
            return {
                "status": "ok" if installed == expected and row else "not_ready",
                "migrations": list(installed),
                "active_embedding_set_id": str(row["id"]) if row else None,
            }
