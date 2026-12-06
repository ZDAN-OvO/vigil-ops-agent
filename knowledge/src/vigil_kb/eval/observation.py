"""仅在评测进程内记录实际向量调用和 PostgreSQL 请求。"""

import asyncio
import json
import re
from collections.abc import Sequence
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from psycopg import AsyncConnection, AsyncCursor, sql
from starlette.datastructures import Headers

from vigil_kb.db import Database
from vigil_kb.models import EmbeddingSet, EmbeddingSpec
from vigil_kb.providers.protocols import Embedder
from vigil_kb.retrieval import CANDIDATES
from vigil_kb.store import Store, fetch_one

from .common import DATABASE, Object, require

INDEX_SQL = re.compile(r'^CREATE INDEX CONCURRENTLY IF NOT EXISTS "([^"]+)" ', re.I)


@dataclass
class Gate:
    entered: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)

    async def hold(self, timeout: float) -> None:
        self.entered.set()
        try:
            await asyncio.wait_for(self.release.wait(), timeout)
        finally:
            self.release.set()

    @property
    def held(self) -> bool:
        return self.entered.is_set() and not self.release.is_set()


@dataclass
class SearchProbe:
    gate: Gate | None = None
    pinned: EmbeddingSet | None = None
    embedded: EmbeddingSpec | None = None
    query_dimensions: int | None = None
    candidates: list[dict] = field(default_factory=list)

    def trace(self, probe: str) -> Object:
        require(self.pinned is not None, "MCP 请求未实际读取活跃集合")
        require(self.embedded == self.pinned.spec, "实际查询向量调用与已固定的集合配置不符")
        return {
            "probe": probe,
            "pinned_set_id": str(self.pinned.id),
            "embedding_set_id": str(self.pinned.id),
            "query_dimensions": self.query_dimensions,
            "candidate_set_ids": sorted({str(item["set_id"]) for item in self.candidates}),
            "candidate_dimensions": sorted({item["dimensions"] for item in self.candidates}),
        }


search_probe: ContextVar[SearchProbe | None] = ContextVar("eval_search_probe", default=None)
backfill_gate: ContextVar[Gate | None] = ContextVar("eval_backfill_gate", default=None)
index_statements: ContextVar[dict[str, str] | None] = ContextVar(
    "eval_index_statements", default=None
)


class ProbedApp:
    def __init__(self, app, probes: dict[str, SearchProbe]):
        self.app = app
        self.probes = probes

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope["path"] != "/mcp":
            await self.app(scope, receive, send)
            return
        probe = Headers(scope=scope).get("X-Vigil-Eval-Probe", "")
        token = search_probe.set(self.probes.get(probe))
        try:
            await self.app(scope, receive, send)
        finally:
            search_probe.reset(token)


class ObservedStore(Store):
    def __init__(self, db: Database, timeout: float):
        super().__init__(db)
        self.timeout = timeout

    async def active_set(self) -> EmbeddingSet:
        active = await super().active_set()
        probe = search_probe.get()
        if probe is not None:
            require(probe.pinned is None, "同一探针已观测到一次检索")
            probe.pinned = active
            if probe.gate is not None:
                await probe.gate.hold(self.timeout)
        return active


class ObservedEmbedder:
    def __init__(self, delegate: Embedder, timeout: float):
        self.delegate = delegate
        self.timeout = timeout

    async def embed(self, spec: EmbeddingSpec, texts: Sequence[str]) -> list[list[float]]:
        gate = backfill_gate.get()
        if gate is not None and not gate.entered.is_set():
            await gate.hold(self.timeout)
        vectors = await self.delegate.embed(spec, texts)
        probe = search_probe.get()
        if probe is not None:
            probe.embedded = spec
        return vectors


@dataclass
class ObservedCandidates:
    connection: AsyncConnection
    cursor: AsyncCursor
    params: dict
    probe: SearchProbe

    async def fetchall(self) -> list[dict]:
        rows = await self.cursor.fetchall()
        self.probe.query_dimensions = len(json.loads(self.params["vector"]))
        # 只记录实际候选游标携带的内部来源，不按预期集合重新查证。
        self.probe.candidates = [
            {"set_id": row["_embedding_set_id"], "dimensions": row["_embedding_dim"]}
            for row in rows
        ]
        return rows


class ObservedConnection:
    def __init__(self, connection: AsyncConnection):
        self.connection = connection

    def __getattr__(self, name):
        return getattr(self.connection, name)

    async def execute(self, statement, params=None):
        cursor = await self.connection.execute(statement, params)
        probe = search_probe.get()
        if probe is not None and statement is CANDIDATES:
            return ObservedCandidates(self.connection, cursor, params, probe)
        statements = index_statements.get()
        if statements is not None and isinstance(statement, sql.Composable):
            command = statement.as_string(self.connection)
            if match := INDEX_SQL.match(command):
                statements[match[1]] = command
        return cursor


class EvalDatabase(Database):
    @asynccontextmanager
    async def connect(self, *, autocommit: bool = False):
        async with super().connect(autocommit=autocommit) as conn:
            row = await fetch_one(conn, "SELECT current_database() AS database")
            require(row["database"] == DATABASE, "PostgreSQL 实际连接的数据库不是 vigil_kb_eval")
            yield ObservedConnection(conn)
