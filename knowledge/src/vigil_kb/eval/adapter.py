"""调用项目正式管理管线，并回读独立评测库中的实际状态。"""

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

import httpx
from psycopg import Error as DatabaseError
from pypdf.errors import PyPdfError

from vigil_kb.indexes import build_indexes
from vigil_kb.lifecycle import Lifecycle
from vigil_kb.models import DocumentMetadata, EmbeddingSpec, KnowledgeError
from vigil_kb.parsers.base import sha256
from vigil_kb.store import Store, fetch_all, fetch_one

from .common import DATABASE, MD_DOCUMENTS, MD_ENV, EvaluationError, Object, require
from .management import Manager
from .observation import Gate, SearchProbe, backfill_gate, index_statements

TENANT = "kb-eval"
ROLE = "oncall"
MD_TYPES = {
    "kb-001": "business_knowledge",
    "kb-002": "operation_constraint",
    "kb-003": "runbook",
    "kb-004": "incident_postmortem",
    "kb-005": "business_knowledge",
    "kb-006": "business_knowledge",
}
LIFECYCLE_OPERATIONS = (
    "begin_rebuild",
    "rebuild_state",
    "finish_backfill",
    "arm_search_gate",
    "await_search_gate",
    "release_search_gate",
    "switch",
    "search_trace",
    "build_indexes",
)


@dataclass
class Rebuild:
    target: UUID
    gate: Gate
    task: asyncio.Task[int]


@dataclass
class LocalManager(Manager):
    lifecycle: Lifecycle
    store: Store
    endpoint: str
    http: httpx.AsyncClient
    timeout: float
    target_spec: EmbeddingSpec | None = None
    score_floor: float | None = None
    probes: dict[str, SearchProbe] = field(default_factory=dict)
    rebuild: Rebuild | None = None

    @property
    def db(self):
        return self.store.db

    async def close(self) -> None:
        for probe in self.probes.values():
            if probe.gate is not None:
                probe.gate.release.set()
        if self.rebuild is None:
            return
        task = self.rebuild.task
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        abort = getattr(self.lifecycle, "abort_backfill", None)
        if abort is not None:
            async with self.db.connect() as conn:
                row = await fetch_one(
                    conn,
                    "SELECT status FROM kb.embedding_sets WHERE id = %s",
                    (self.rebuild.target,),
                )
            if row is not None and row["status"] == "backfilling":
                await abort(self.rebuild.target)

    async def call(self, action: str, **arguments) -> Object:
        actions = {
            "inspect": self.inspect,
            "inventory": self.read_inventory,
            "ingest": self.write_ingest,
            "approve": self.approve,
            "publish": self.publish,
            "delete": self.delete,
            "reject_ingest": self.reject_ingest,
            "ingest_footprint": self.footprint,
            "lifecycle_capabilities": self.capabilities,
            "begin_rebuild": self.begin_rebuild,
            "rebuild_state": self.rebuild_state,
            "finish_backfill": self.finish_backfill,
            "arm_search_gate": self.arm_search_gate,
            "await_search_gate": self.await_search_gate,
            "release_search_gate": self.release_search_gate,
            "switch": self.switch,
            "search_trace": self.search_trace,
            "build_indexes": self.indexes,
        }
        async with asyncio.timeout(self.timeout):
            try:
                return {
                    **await actions[action](**arguments),
                    "status": "ok",
                    "database": DATABASE,
                    "endpoint": self.endpoint,
                }
            except (DatabaseError, KnowledgeError, httpx.HTTPError) as exc:
                raise EvaluationError(f"管理操作 {action} 失败（{type(exc).__name__}）") from None

    async def inspect(self) -> Object:
        # MCP 在本命令独占的套接字上运行，读写两侧共用受数据库名称校验的 Store。
        active = await self.store.active_set()
        response = await self.http.get(self.endpoint.removesuffix("/mcp") + "/healthz")
        response.raise_for_status()
        require(
            response.json().get("active_embedding_set_id") == str(active.id),
            "MCP 健康检查的实际活跃集合与管理侧不一致",
        )
        async with self.db.connect() as conn:
            identity = await fetch_one(conn, "SELECT current_database() AS database")
        return {
            "mcp_database": identity["database"],
            "active_set": {"id": str(active.id), "dimensions": active.spec.dim},
            "search_threshold": self.lifecycle.settings.rerank_threshold,
            "reranker_score_floor": self.score_floor,
            "threshold_policy": "per_hit_gte",
        }

    async def read_inventory(self, environment: str) -> Object:
        async with self.db.connect() as conn:
            documents = await fetch_all(
                conn,
                """
                SELECT d.id AS document_id, v.id::text AS version_id, v.source, v.raw_sha256,
                    CASE WHEN d.current_version_id = v.id THEN 'published'
                         WHEN v.published_at IS NOT NULL THEN 'superseded'
                         ELSE v.review_status END AS state
                FROM kb.documents d
                JOIN kb.document_versions v ON (v.tenant_id, v.document_id) = (d.tenant_id, d.id)
                WHERE d.tenant_id = %s AND d.environment = %s AND d.deleted_at IS NULL
                ORDER BY d.id, v.id
                """,
                (TENANT, environment),
            )
        return {"documents": documents}

    async def prepare(self, directory: Path) -> Object:
        paths = {key: directory / name for key, name in MD_DOCUMENTS.items()}
        require(all(file.is_file() for file in paths.values()), "缺少六份固定 Markdown 语料")
        digests = {key: sha256(file.read_bytes()) for key, file in paths.items()}
        await self.db.migrate()
        sets = await self.store.set_status()
        if not any(item["status"] == "active" for item in sets):
            require(not sets, "评测库存在未完成的初始集合，请先通过正式命令恢复")
            settings = self.lifecycle.settings
            target, versions = await self.lifecycle.start_backfill(
                EmbeddingSpec(settings.embedding_model, settings.embedding_dim)
            )
            await self.lifecycle.backfill(target, versions)
            await self.lifecycle.switch_active_set(target)
        await self.preflight()
        documents = await self.inventory(MD_ENV)
        existing = {doc["document_id"]: doc for doc in documents}
        require(
            len(documents) == len(existing)
            and all(
                key in paths
                and doc["source"] == paths[key].name
                and doc["raw_sha256"] == digests[key]
                and doc["state"] in {"published", "approved", "draft"}
                for key, doc in existing.items()
            ),
            "评测库包含额外文档、重复版本或内容变更，请在干净的评测库准备基线",
        )
        for key, file in paths.items():
            document = existing.get(key)
            if document is None:
                await self.ingest(
                    path=str(file),
                    document_id=key,
                    environment=MD_ENV,
                    knowledge_type=MD_TYPES[key],
                    publish=True,
                )
            elif document["state"] != "published":
                reference = {
                    "document_id": key,
                    "environment": MD_ENV,
                    "version_id": document["version_id"],
                }
                await self.call("approve", **reference)
                await self.call("publish", **reference)
        return {
            "passed": True,
            "published_markdown_documents": len(await self.markdown_inventory()),
        }

    async def write_ingest(
        self,
        path: str,
        document_id: str,
        environment: str,
        knowledge_type: str,
        publish: bool,
        service: str | None,
    ) -> Object:
        source = Path(path)
        metadata = DocumentMetadata(
            document_id=document_id,
            tenant_id=TENANT,
            acl_roles=(ROLE,),
            environment=environment,
            knowledge_type=knowledge_type,
            source=source.name,
            service=service,
        )
        version = await self.lifecycle.ingest(source, metadata)
        if publish:
            await self.lifecycle.approve(version)
            await self.lifecycle.publish(version)
        async with self.db.connect() as conn:
            chunk = await fetch_one(
                conn,
                "SELECT id FROM kb.chunks WHERE version_id = %s ORDER BY ordinal LIMIT 1",
                (version,),
            )
        require(chunk is not None, "正式入库未产生可回查的块")
        return {
            "document_id": document_id,
            "environment": environment,
            "version_id": str(version),
            "chunk_id": str(chunk["id"]),
        }

    async def reject_ingest(self, path: str, document_id: str, environment: str) -> Object:
        try:
            await self.write_ingest(path, document_id, environment, "runbook", False, None)
        except KnowledgeError as exc:
            if str(exc).startswith("不支持的文档格式 "):
                return {"rejection_code": "unsupported_format"}
            if isinstance(exc.__cause__, PyPdfError):
                return {"rejection_code": "parse_error"}
            raise
        raise EvaluationError("正式入库接受了预期拒绝的样本")

    async def footprint(self, document_id: str, environment: str) -> Object:
        async with self.db.connect() as conn:
            counts = await fetch_one(
                conn,
                """
                SELECT count(DISTINCT d.id) AS documents, count(DISTINCT v.id) AS versions,
                       count(DISTINCT c.id) AS chunks, count(e.set_id) AS embeddings
                FROM kb.documents d
                LEFT JOIN kb.document_versions v
                  ON (v.tenant_id, v.document_id) = (d.tenant_id, d.id)
                LEFT JOIN kb.chunks c ON c.version_id = v.id
                LEFT JOIN kb.chunk_embeddings e ON e.chunk_id = c.id
                WHERE d.tenant_id = %s AND d.id = %s AND d.environment = %s
                """,
                (TENANT, document_id, environment),
            )
        return {"counts": counts}

    async def scoped_document(self, document_id: str, environment: str, version: UUID | None):
        async with self.db.connect() as conn:
            row = await fetch_one(
                conn,
                """
                SELECT d.id FROM kb.documents d
                WHERE d.tenant_id = %s AND d.id = %s AND d.environment = %s
                AND (%s::uuid IS NULL OR EXISTS (
                    SELECT 1 FROM kb.document_versions v
                    WHERE (v.tenant_id, v.document_id) = (d.tenant_id, d.id) AND v.id = %s
                ))
                """,
                (TENANT, document_id, environment, version, version),
            )
        require(row is not None, "目标文档或版本不属于本次评测作用域")

    async def approve(self, document_id: str, environment: str, version_id: str) -> Object:
        version = UUID(version_id)
        await self.scoped_document(document_id, environment, version)
        await self.lifecycle.approve(version)
        return {}

    async def publish(self, document_id: str, environment: str, version_id: str) -> Object:
        version = UUID(version_id)
        await self.scoped_document(document_id, environment, version)
        await self.lifecycle.publish(version)
        return {}

    async def delete(self, document_id: str, environment: str) -> Object:
        await self.scoped_document(document_id, environment, None)
        await self.lifecycle.delete(TENANT, document_id)
        return {}

    async def capabilities(self) -> Object:
        active = await self.store.active_set()
        require(
            self.target_spec is not None and self.target_spec.dim != active.spec.dim,
            "目标模型的维度必须与当前活跃集合不同",
        )
        return {"operations": list(LIFECYCLE_OPERATIONS)}

    async def begin_rebuild(self, model: str) -> Object:
        spec = self.target_spec
        require(spec is not None and spec.model == model and self.rebuild is None, "回填配置无效")
        target, versions = await self.lifecycle.start_backfill(spec)
        gate = Gate()

        async def backfill() -> int:
            token = backfill_gate.set(gate)
            try:
                return await self.lifecycle.backfill(target, versions)
            finally:
                backfill_gate.reset(token)

        task = asyncio.create_task(backfill())
        self.rebuild = Rebuild(target, gate, task)
        require(versions, "需要已发布版本才能在实际回填向量调用中暂停")
        async with asyncio.TaskGroup() as tasks:
            entered = tasks.create_task(gate.entered.wait())
            await asyncio.wait({entered, task}, return_when=asyncio.FIRST_COMPLETED)
            entered.cancel()
        require(gate.held and not task.done(), "正式回填未停在实际向量调用上")
        return {
            "rebuild_id": str(target),
            "target_set": {"id": str(target), "model": spec.model, "dimensions": spec.dim},
        }

    def job(self, rebuild_id: str) -> Rebuild:
        require(
            self.rebuild is not None and str(self.rebuild.target) == rebuild_id, "回填任务不匹配"
        )
        return self.rebuild

    async def rebuild_state(self, rebuild_id: str) -> Object:
        job = self.job(rebuild_id)
        active = await self.store.active_set()
        async with self.db.connect() as conn:
            row = await fetch_one(
                conn, "SELECT id, status FROM kb.embedding_sets WHERE id = %s", (job.target,)
            )
        return {
            "state": row["status"],
            "active_set_id": str(active.id),
            "target_set_id": str(row["id"]),
            "barrier": "held" if job.gate.held and not job.task.done() else "open",
        }

    async def finish_backfill(self, rebuild_id: str) -> Object:
        job = self.job(rebuild_id)
        job.gate.release.set()
        await job.task
        async with self.db.connect() as conn:
            coverage = await fetch_all(
                conn,
                """
                SELECT d.current_version_id::text AS version_id,
                       count(c.id) > 0 AND count(c.id) = count(e.chunk_id) AS covered
                FROM kb.documents d
                LEFT JOIN kb.chunks c ON c.version_id = d.current_version_id
                LEFT JOIN kb.chunk_embeddings e ON e.chunk_id = c.id AND e.set_id = %s
                WHERE d.current_version_id IS NOT NULL
                GROUP BY d.current_version_id ORDER BY d.current_version_id
                """,
                (job.target,),
            )
        return {
            "covered_published_versions": [row["version_id"] for row in coverage if row["covered"]],
            "missing_published_versions": [
                row["version_id"] for row in coverage if not row["covered"]
            ],
        }

    async def switch(self, rebuild_id: str, target_set_id: str) -> Object:
        job = self.job(rebuild_id)
        require(str(job.target) == target_set_id and job.task.done(), "回填未完成或切换目标不符")
        job.task.result()
        await self.lifecycle.switch_active_set(job.target)
        return {}

    async def arm_search_gate(self, probe: str, followup_probe: str) -> Object:
        require(not self.probes and probe != followup_probe, "评测请求探针重复")
        self.probes[probe] = SearchProbe(gate=Gate())
        self.probes[followup_probe] = SearchProbe()
        return {}

    async def await_search_gate(self, probe: str) -> Object:
        search = self.probes[probe]
        await search.gate.entered.wait()
        require(search.gate.held and search.pinned is not None, "检索未停在活跃集合固定点")
        return {"probe": probe, "pinned_set_id": str(search.pinned.id), "state": "held"}

    async def release_search_gate(self, probe: str) -> Object:
        self.probes[probe].gate.release.set()
        return {}

    async def search_trace(self, probe: str) -> Object:
        return self.probes[probe].trace(probe)

    async def indexes(self) -> Object:
        statements: dict[str, str] = {}
        token = index_statements.set(statements)
        try:
            names = await build_indexes(self.db)
        finally:
            index_statements.reset(token)
        require(set(names) == statements.keys(), "缺少实际执行的并发索引语句")
        async with self.db.connect() as conn:
            rows = await fetch_all(
                conn,
                """
                SELECT c.relname AS name, i.indisready AS ready, i.indisvalid AS valid
                FROM pg_index i JOIN pg_class c ON i.indexrelid = c.oid
                JOIN pg_namespace n ON c.relnamespace = n.oid
                WHERE n.nspname = 'kb' AND c.relname = ANY(%s::text[]) ORDER BY c.relname
                """,
                (names,),
            )
        require(len(rows) == len(names), "数据库缺少预期的并发索引")
        return {"indexes": [{**row, "sql": statements[row["name"]]} for row in rows]}
