import asyncio
import socket
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from threading import Event

import httpx
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from vigil_kb.config import Settings
from vigil_kb.lifecycle import Lifecycle
from vigil_kb.mcp_server import create_app, tool_contract
from vigil_kb.models import DocumentMetadata, KnowledgeError


class FixtureService:
    visible = True
    denial = "stale_version"
    ready = True
    calls = 0

    @staticmethod
    def hit():
        return {
            "content": "最小烟测正文",
            "document_id": "smoke",
            "version_id": "v1",
            "chunk_id": "c1",
            "source": "smoke_doc.md",
            "section_or_page": "导言",
            "knowledge_type": "business_knowledge",
            "environment": "test",
            "effective_from": None,
            "effective_to": None,
            "review_status": "approved",
            "score": 0.95,
            "retrieved_at": datetime.now(UTC).isoformat(),
            "evidence_eligible": False,
        }

    def permitted(self, ctx):
        return (
            ctx.tenant_id == "acme"
            and "oncall" in ctx.acl_roles
            and "test" in ctx.allowed_environments
        )

    async def health(self):
        return {"status": "ok" if self.ready else "not_ready"}

    async def search(self, context, request):
        self.calls += 1
        if request.query == "provider-error":
            raise KnowledgeError("private upstream response")
        if self.visible and self.permitted(context) and request.query == "命中":
            return {"status": "ok", "hits": [self.hit()]}
        return {"status": "no_match", "hits": []}

    async def get_chunk(self, context, chunk_id):
        if not self.permitted(context):
            return {"status": "denied", "code": "access_denied", "chunk": None}
        if self.visible:
            return {"status": "ok", "chunk": {**self.hit(), "score": 0.0}}
        return {"status": "denied", "code": self.denial, "chunk": None}


def fixture_settings():
    return Settings(
        database_url="postgresql:///unused",
        tokens=[
            {
                "token": "oncall-token",
                "tenant_id": "acme",
                "acl_roles": ["oncall"],
                "allowed_environments": ["test"],
            },
            {
                "token": "prod-token",
                "tenant_id": "acme",
                "acl_roles": ["oncall"],
                "allowed_environments": ["prod"],
            },
            {
                "token": "auditor-token",
                "tenant_id": "acme",
                "acl_roles": ["auditor"],
                "allowed_environments": ["test"],
            },
            {
                "token": "other-tenant",
                "tenant_id": "other",
                "acl_roles": ["oncall"],
                "allowed_environments": ["test"],
            },
        ],
    )


class ReadinessServer(uvicorn.Server):
    ready: asyncio.Event

    async def startup(self, sockets=None):
        await super().startup(sockets=sockets)
        self.ready.set()


@pytest.fixture
async def server():
    service = FixtureService()
    app = create_app(fixture_settings(), service)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        runner = ReadinessServer(uvicorn.Config(app, log_level="warning", ws="none", lifespan="on"))
        runner.ready = asyncio.Event()
        task = asyncio.create_task(runner.serve(sockets=[listener]))
        try:
            await asyncio.wait_for(runner.ready.wait(), timeout=5)
            assert runner.started
            yield f"http://127.0.0.1:{port}", service
        finally:
            runner.should_exit = True
            await asyncio.wait_for(task, timeout=5)


@asynccontextmanager
async def mcp_client(url, token):
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(headers=headers, trust_env=False, timeout=5) as http:
        async with streamable_http_client(
            f"{url}/mcp", http_client=http, terminate_on_close=False
        ) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                result = await session.initialize()
                assert result.serverInfo.name == "vigil-kb"
                yield session


async def call(session, tool, args):
    result = await session.call_tool(tool, args)
    assert not result.isError, result.content
    return result.structuredContent


async def test_http_auth_and_readiness(server):
    url, service = server
    async with httpx.AsyncClient(base_url=url, trust_env=False) as client:
        assert (await client.get("/healthz")).status_code == 200
        service.ready = False
        assert (await client.get("/healthz")).status_code == 503
        assert (await client.post("/mcp")).status_code == 401
        assert (
            await client.post("/mcp", headers={"Authorization": "Bearer bad"})
        ).status_code == 403
        assert (
            await client.post("/mcp", headers={"Authorization": "Basic oncall-token"})
        ).status_code == 403
        headers = {"Authorization": "Bearer oncall-token", "Origin": "https://unknown.example"}
        assert (await client.post("/mcp", json={}, headers=headers)).status_code == 403


async def test_sdk_handshake_contract_search_refusal_and_current_chunk(server):
    url, service = server
    async with mcp_client(url, "oncall-token") as client:
        listing = await client.list_tools()
        assert [
            tool.model_dump(include={"name", "description", "inputSchema", "outputSchema"})
            for tool in listing.tools
        ] == tool_contract()
        assert all(tool.annotations.readOnlyHint for tool in listing.tools)
        found = await call(client, "knowledge_search", {"query": "命中", "top_k": 1})
        saved = found["hits"][0]
        assert found["status"] == "ok" and saved["evidence_eligible"] is False
        assert await call(client, "knowledge_search", {"query": "低分"}) == {
            "status": "no_match",
            "hits": [],
        }
        detail = await call(client, "knowledge_get_chunk", {"chunk_id": saved["chunk_id"]})
        assert datetime.fromisoformat(detail["chunk"]["retrieved_at"]) >= datetime.fromisoformat(
            saved["retrieved_at"]
        )
        assert detail == {
            "status": "ok",
            "chunk": {**saved, "retrieved_at": detail["chunk"]["retrieved_at"], "score": 0.0},
        }
        service.visible = False
        assert await call(client, "knowledge_get_chunk", {"chunk_id": saved["chunk_id"]}) == {
            "status": "denied",
            "code": "stale_version",
            "chunk": None,
        }
        service.denial = "deleted"
        assert await call(client, "knowledge_get_chunk", {"chunk_id": saved["chunk_id"]}) == {
            "status": "denied",
            "code": "deleted",
            "chunk": None,
        }


async def test_token_scope_isolation_and_invalid_tool_input(server):
    url, service = server

    async def inspect(token):
        async with mcp_client(url, token) as client:
            search = await call(client, "knowledge_search", {"query": "命中"})
            detail = await call(client, "knowledge_get_chunk", {"chunk_id": "c1"})
            return search, detail

    results = await asyncio.gather(
        *(
            inspect(token)
            for token in (
                "oncall-token",
                "prod-token",
                "auditor-token",
                "other-tenant",
            )
        )
    )
    assert results[0][0]["status"] == "ok" and results[0][1]["status"] == "ok"
    assert all(search == {"status": "no_match", "hits": []} for search, _ in results[1:])
    assert all(
        chunk == {"status": "denied", "code": "access_denied", "chunk": None}
        for _, chunk in results[1:]
    )

    async with mcp_client(url, "oncall-token") as client:
        before = service.calls
        invalid = await client.call_tool(
            "knowledge_search", {"query": "命中", "environment": "prod"}
        )
        assert invalid.isError and service.calls == before
        invalid = await client.call_tool("knowledge_search", {"query": "命中", "top_k": 21})
        assert invalid.isError and service.calls == before
        error = await client.call_tool("knowledge_search", {"query": "provider-error"})
        assert error.isError and "private upstream response" not in error.content[0].text


async def test_real_http_search_while_import_is_parsing(server, monkeypatch, tmp_path):
    url, _ = server
    started = asyncio.Event()
    release = Event()
    loop = asyncio.get_running_loop()
    metadata = DocumentMetadata(
        document_id="stub",
        tenant_id="acme",
        acl_roles=["oncall"],
        environment="test",
        knowledge_type="business_knowledge",
        source="stub.md",
    )

    def parsing(path, settings):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(timeout=10), "等待 MCP 完成时解析被阻塞"
        raise KnowledgeError("测试夹具在解析结束时拒绝入库")

    monkeypatch.setattr("vigil_kb.lifecycle.parse_document", parsing)
    lifecycle = Lifecycle(None, None, fixture_settings())
    importing = asyncio.create_task(lifecycle.ingest(tmp_path / "stub.md", metadata))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        async with mcp_client(url, "oncall-token") as client:
            assert (await call(client, "knowledge_search", {"query": "命中"}))["status"] == "ok"
            assert not importing.done()
    finally:
        release.set()
        with pytest.raises(KnowledgeError, match="拒绝入库"):
            await asyncio.wait_for(importing, timeout=5)
