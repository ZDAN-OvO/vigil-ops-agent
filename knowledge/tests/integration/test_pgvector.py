import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from vigil_kb.config import Settings
from vigil_kb.indexes import build_indexes
from vigil_kb.lifecycle import Lifecycle
from vigil_kb.models import (
    AccessContext,
    DocumentMetadata,
    EmbeddingSpec,
    KnowledgeError,
    SearchInput,
)
from vigil_kb.retrieval import KnowledgeService
from vigil_kb.store import Store, fetch_all, fetch_one

CONTEXT = AccessContext(tenant_id="acme", acl_roles=["oncall"], allowed_environments=["test"])
A = EmbeddingSpec("A", 2)
B = EmbeddingSpec("B", 3, "v2")


class Model:
    def __init__(self):
        self.calls = []
        self.block = None
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.rerank_block = None
        self.rerank_entered = asyncio.Event()
        self.rerank_release = asyncio.Event()

    async def embed(self, spec, texts):
        self.calls.append((spec, tuple(texts)))
        if self.block and self.block(spec, texts):
            self.entered.set()
            await asyncio.wait_for(self.release.wait(), timeout=10)
        return [
            [0.0, 1.0, *([0.0] * (spec.dim - 2))]
            if "关键词靠后" in text
            else [1.0, *([0.0] * (spec.dim - 1))]
            for text in texts
        ]

    async def rerank(self, query, documents):
        if query == self.rerank_block:
            self.rerank_entered.set()
            await asyncio.wait_for(self.rerank_release.wait(), timeout=10)
        return [
            (index, 0.01 if query == "低分" or "低分候选" in text else 0.9)
            for index, text in enumerate(documents)
        ]


@pytest.fixture
async def engine(db):
    model = Model()
    settings = Settings(database_url=db.dsn, rerank_threshold=0.5, hybrid_search=True)
    store = Store(db)
    lifecycle = Lifecycle(store, model, settings)
    service = KnowledgeService(store, model, model, settings)
    active, snapshot = await lifecycle.start_backfill(A)
    assert snapshot == []
    assert await lifecycle.backfill(active, snapshot) == 0
    await lifecycle.switch_active_set(active)
    return model, lifecycle, service


async def draft(lifecycle, tmp_path, document_id, content, **changes):
    path = tmp_path / "source.md"
    path.write_text(f"# 支付术语\n\n{content}\n", encoding="utf-8")
    metadata = DocumentMetadata.model_validate(
        {
            "document_id": document_id,
            "tenant_id": "acme",
            "acl_roles": ["oncall"],
            "environment": "test",
            "knowledge_type": "business_knowledge",
            "source": f"{document_id}.md",
            "service": "payment",
        }
        | changes
    )
    return await lifecycle.ingest(path, metadata)


async def published(lifecycle, tmp_path, document_id, content, **changes):
    version = await draft(lifecycle, tmp_path, document_id, content, **changes)
    await lifecycle.approve(version)
    await lifecycle.publish(version)
    return version


async def search(reader, query="支付术语", **filters):
    return await reader.search(CONTEXT, SearchInput(query=query, **filters))


async def find_chunk(db, version):
    async with db.connect() as conn:
        return await fetch_one(conn, "SELECT id FROM kb.chunks WHERE version_id = %s", (version,))


async def check_embeddings(db, version, expected):
    async with db.connect() as conn:
        rows = await fetch_all(
            conn,
            """
            SELECT s.model, s.status, vector_dims(e.embedding) AS dimension FROM kb.chunk_embeddings e
            JOIN kb.embedding_sets s ON s.id = e.set_id
            JOIN kb.chunks c ON e.chunk_id = c.id WHERE c.version_id = %s
            ORDER BY s.model
        """,
            (version,),
        )
    assert [(row["model"], row["status"], row["dimension"]) for row in rows] == expected


async def test_unknown_provider_does_not_create_backfill(db, engine):
    _, lifecycle, _ = engine
    before = await lifecycle.store.set_status()
    with pytest.raises(KnowledgeError, match="未配置向量提供方 typo"):
        await lifecycle.start_backfill(EmbeddingSpec("candidate", 3, provider="typo"))
    assert await lifecycle.store.set_status() == before


async def test_service_filter_includes_global_knowledge_and_excludes_other_services(
    engine, tmp_path
):
    _, lifecycle, service = engine
    await published(lifecycle, tmp_path, "global-oncall", "支付全局通知对象", service=None)
    await published(lifecycle, tmp_path, "other-service", "其他服务通知对象", service="catalog")
    result = await search(service, "支付通知对象", service="payment")
    assert result["status"] == "ok"
    assert {row["document_id"] for row in result["hits"]} == {"global-oncall"}


async def test_abort_failed_backfill_restores_normal_publish(db, engine, tmp_path, monkeypatch):
    model, lifecycle, service = engine
    lifecycle.settings = lifecycle.settings.model_copy(
        update={"embedding_providers": {"offline": {"base_url": "http://fixture.invalid"}}}
    )
    old = await published(lifecycle, tmp_path, "existing", "已发布支付业务")
    active = await lifecycle.store.active_set()
    original_embed = model.embed

    async def unavailable_candidate(spec, texts):
        if spec.provider == "offline":
            raise KnowledgeError("测试候选提供方不可用")
        return await original_embed(spec, texts)

    monkeypatch.setattr(model, "embed", unavailable_candidate)
    target, versions = await lifecycle.start_backfill(
        EmbeddingSpec("candidate", 3, provider="offline")
    )
    with pytest.raises(KnowledgeError, match="候选提供方不可用"):
        await lifecycle.backfill(target, versions)
    assert (await lifecycle.store.active_set()).id == active.id
    assert (await search(service))["hits"][0]["version_id"] == str(old)
    new = await draft(lifecycle, tmp_path, "new", "新支付业务")
    await lifecycle.approve(new)
    with pytest.raises(KnowledgeError, match="候选提供方不可用"):
        await lifecycle.publish(new)
    await lifecycle.abort_backfill(target)
    await lifecycle.publish(new)
    await check_embeddings(db, new, [("A", "active", 2)])
    assert (await lifecycle.store.active_set()).id == active.id
    with pytest.raises(KnowledgeError, match="不能取消"):
        await lifecycle.abort_backfill(active.id)
    with pytest.raises(KnowledgeError, match="不在回填状态"):
        await lifecycle.abort_backfill(target)


async def test_migrations_indexes_health_and_intro(db, engine, tmp_path):
    _, lifecycle, service = engine
    assert await db.migrate() == []
    ready = await service.health()
    assert ready["status"] == "ok"
    assert ready["migrations"] == ["0001_kb_init.sql"]
    assert UUID(ready["active_embedding_set_id"])
    indexes = await build_indexes(db)
    assert indexes == await build_indexes(db)
    async with db.connect() as conn:
        valid = await fetch_all(
            conn,
            """
            SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace WHERE i.indisvalid AND n.nspname = 'kb'
        """,
        )
        assert set(indexes) <= {row["relname"] for row in valid}
    version = await published(
        lifecycle, tmp_path, "glossary", "术语表首段指明支付超时与支付失败之间的区别。"
    )
    async with db.connect() as conn:
        mapping = await fetch_one(
            conn,
            """
            SELECT b.content, b.line_start, c.sha256, v.raw_sha256, v.normalized_sha256
            FROM kb.chunks c JOIN kb.chunk_blocks cb ON c.id = cb.chunk_id
            JOIN kb.blocks b ON b.version_id = cb.version_id AND b.ordinal = cb.block_ordinal
            JOIN kb.document_versions v ON v.id = c.version_id WHERE v.id = %s
        """,
            (version,),
        )
    assert mapping["content"] == "术语表首段指明支付超时与支付失败之间的区别。"
    assert mapping["line_start"] == 3
    assert all(len(mapping[key]) == 64 for key in ("sha256", "raw_sha256", "normalized_sha256"))
    result = await search(service)
    assert [hit["version_id"] for hit in result["hits"]] == [str(version)]


async def test_sql_scope_time_type_service_review_and_threshold(db, engine, tmp_path):
    _, lifecycle, service = engine
    now = datetime.now(UTC)
    visible = await published(lifecycle, tmp_path, "visible", "独立可见的正向对照")
    leaked = await published(lifecycle, tmp_path, "visible", "其他租户重复 ID", tenant_id="other")
    await published(lifecycle, tmp_path, "prod", "其他环境同向量", environment="prod")
    await published(lifecycle, tmp_path, "restricted", "其他角色同向量", acl_roles=["manager"])
    expired = await published(
        lifecycle, tmp_path, "expired", "过期文档", effective_to=now - timedelta(days=1)
    )
    await published(
        lifecycle, tmp_path, "future", "未来文档", effective_from=now + timedelta(days=1)
    )
    await published(lifecycle, tmp_path, "shipping", "其他服务正文", service="shipping")
    await published(
        lifecycle,
        tmp_path,
        "constraint",
        "业务约束",
        knowledge_type="operation_constraint",
    )
    await published(lifecycle, tmp_path, "low-rank", "低分候选")
    unreviewed = await draft(
        lifecycle,
        tmp_path,
        "incident",
        "事故草稿",
        knowledge_type="incident_postmortem",
    )
    with pytest.raises(KnowledgeError, match="审核"):
        await lifecycle.publish(unreviewed)
    result = await search(
        service, service="payment", knowledge_types=["business_knowledge"], top_k=20
    )
    assert [hit["version_id"] for hit in result["hits"]] == [str(visible)]
    assert await search(service, "低分") == {"status": "no_match", "hits": []}
    for version, code in [
        (leaked, "access_denied"),
        (expired, "not_effective"),
        (unreviewed, "not_approved"),
    ]:
        chunk = await find_chunk(db, version)
        assert await service.get_chunk(CONTEXT, str(chunk["id"])) == {
            "status": "denied",
            "code": code,
            "chunk": None,
        }
    await lifecycle.approve(unreviewed)
    assert await search(service, knowledge_types=["incident_postmortem"]) == {
        "status": "no_match",
        "hits": [],
    }
    await lifecycle.publish(unreviewed)
    assert (await search(service, knowledge_types=["incident_postmortem"]))["hits"][0][
        "version_id"
    ] == str(unreviewed)
    chunk = result["hits"][0]
    assert (await service.get_chunk(CONTEXT, chunk["chunk_id"]))["chunk"]["content"] == chunk[
        "content"
    ]
    assert chunk["evidence_eligible"] is False


async def test_update_and_delete_invalidate_inflight_rank_and_saved_ids(engine, tmp_path):
    model, lifecycle, service = engine
    v1 = await published(lifecycle, tmp_path, "doc", "原始版本")
    old = (await search(service))["hits"][0]
    v2 = await draft(lifecycle, tmp_path, "doc", "替换版本")
    await lifecycle.approve(v2)
    assert (await search(service))["hits"][0]["version_id"] == str(v1)
    model.rerank_block = "重排暂停"
    task = asyncio.create_task(search(service, "重排暂停"))
    try:
        await asyncio.wait_for(model.rerank_entered.wait(), timeout=5)
        await lifecycle.publish(v2)
    finally:
        model.rerank_release.set()
        result = await asyncio.wait_for(task, timeout=5)
    assert result == {"status": "no_match", "hits": []}
    assert (await service.get_chunk(CONTEXT, old["chunk_id"]))["code"] == "stale_version"
    new = (await search(service))["hits"][0]
    assert new["version_id"] == str(v2)
    with pytest.raises(KnowledgeError, match="历史版本"):
        await lifecycle.publish(v1)
    await lifecycle.delete("acme", "doc")
    assert await search(service) == {"status": "no_match", "hits": []}
    assert await service.get_chunk(CONTEXT, new["chunk_id"]) == {
        "status": "denied",
        "code": "deleted",
        "chunk": None,
    }
    assert (await service.get_chunk(CONTEXT, "bad-id"))["code"] == "not_found"


@pytest.mark.parametrize("switch_first", [False, True])
async def test_publish_rechecks_sets_if_backfill_starts_or_switch_wins(
    db, engine, tmp_path, switch_first
):
    model, lifecycle, service = engine
    old = await published(lifecycle, tmp_path, "baseline", "现有已发布文档")
    version = await draft(lifecycle, tmp_path, "new", "并发发布正文")
    await lifecycle.approve(version)
    model.block = lambda spec, texts: spec == A and "并发发布正文" in texts[0]
    task = asyncio.create_task(lifecycle.publish(version))
    try:
        await asyncio.wait_for(model.entered.wait(), timeout=5)
        target, snapshot = await asyncio.wait_for(lifecycle.start_backfill(B), timeout=5)
        assert snapshot == [old]
        with pytest.raises(KnowledgeError, match="尚未覆盖"):
            await lifecycle.switch_active_set(target)
        assert await lifecycle.backfill(target, snapshot) == 1
        if switch_first:
            await asyncio.wait_for(lifecycle.switch_active_set(target), timeout=5)
    finally:
        model.release.set()
        await asyncio.wait_for(task, timeout=5)
    assert [spec.model for spec, texts in model.calls if "并发发布正文" in texts[0]] == ["A", "B"]
    if not switch_first:
        await lifecycle.switch_active_set(target)
    expected = [("B", "active", 3)] if switch_first else [("A", "retired", 2), ("B", "active", 3)]
    await check_embeddings(db, version, expected)
    assert {hit["version_id"] for hit in (await search(service))["hits"]} == {
        str(old),
        str(version),
    }


async def test_query_keeps_original_set_when_model_switch_commits(db, engine, tmp_path):
    model, lifecycle, service = engine
    version = await published(lifecycle, tmp_path, "baseline", "切换中的检索")
    target, snapshot = await lifecycle.start_backfill(B)
    assert await lifecycle.backfill(target, snapshot) == 1
    model.block = lambda spec, texts: spec == A and list(texts) == ["固定旧集合"]
    task = asyncio.create_task(search(service, "固定旧集合"))
    try:
        await asyncio.wait_for(model.entered.wait(), timeout=5)
        await asyncio.wait_for(lifecycle.switch_active_set(target), timeout=5)
        after = await search(service, "新请求")
        assert after["hits"][0]["version_id"] == str(version)
    finally:
        model.release.set()
        before = await asyncio.wait_for(task, timeout=5)
    assert before["hits"][0]["version_id"] == str(version)
    assert [
        spec.model for spec, texts in model.calls if texts in {("固定旧集合",), ("新请求",)}
    ] == ["A", "B"]
    await check_embeddings(db, version, [("A", "retired", 2), ("B", "active", 3)])


async def test_keyword_rrf_recovers_document_outside_vector_top20(engine, tmp_path):
    _, lifecycle, service = engine
    for index in range(20):
        await published(lifecycle, tmp_path, f"doc-{index}", f"独立的常见正文编号 {index}")
    rare = await published(
        lifecycle,
        tmp_path,
        "rare",
        "关键词靠后 uniquealertsmokestamp",
    )
    service.settings.hybrid_search = False
    vectors_only = await search(service, "uniquealertsmokestamp", top_k=20)
    assert len(vectors_only["hits"]) == 20
    assert str(rare) not in {entry["version_id"] for entry in vectors_only["hits"]}
    service.settings.hybrid_search = True
    fused = await search(service, "uniquealertsmokestamp", top_k=20)
    assert len(fused["hits"]) == 20
    assert str(rare) in {entry["version_id"] for entry in fused["hits"]}
