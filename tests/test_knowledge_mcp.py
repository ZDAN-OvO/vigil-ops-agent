"""通过本地模拟 MCP 服务验证 Vigil 的消费者契约和调查边界。"""

import asyncio
import json
import socket
from contextlib import suppress
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from types import SimpleNamespace

import pytest
from db_env import DSN
from investigation_support import (
    ScriptedChatModel,
    agent_case,
    build,
    call,
    create_hypothesis,
    hypothesis_id,
    report_call,
    settings,
)
from langgraph.checkpoint.memory import InMemorySaver
from test_agent_conversation import case, enqueue

from aiops.agent import engine, tools
from aiops.agent.schemas import ReportDraft
from aiops.contracts import ObservationStatus, ToolError
from aiops.investigation.toolbox import Toolbox
from aiops.tools.knowledge_mcp import KnowledgeMCPClient
from aiops.tools.registry import build_registry, read_only_names, tool_name

SEARCH = "knowledge_search"
GET = "knowledge_get_chunk"
HIT = {
    "content": "OC-005 支付手册与操作约束",
    "document_id": "kb-005",
    "version_id": "v1",
    "chunk_id": "chunk-v1",
    "source": "kb-005.md",
    "section_or_page": "支付失败",
    "knowledge_type": "runbook",
    "environment": "vigil-shop",
    "effective_from": None,
    "effective_to": None,
    "review_status": "approved",
    "score": 0.83,
    "retrieved_at": "2026-12-06T06:00:00Z",
    "evidence_eligible": False,
}
QUERY = {
    "query": "支付失败",
    "knowledge_types": ["runbook"],
    "service": "paymentservice",
    "top_k": 5,
}


@pytest.fixture
def mcp_fixture():
    mock = SimpleNamespace(
        calls=[],
        replies={SEARCH: {"status": "ok", "hits": [HIT]}, GET: {"status": "ok", "chunk": HIT}},
        http_status=200,
        stall=False,
        entered=Event(),
        release=Event(),
    )

    class Handler(BaseHTTPRequestHandler):
        def send(self, status, payload=None):
            body = json.dumps(payload).encode("utf-8") if payload is not None else b""
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            with suppress(ConnectionError):
                self.wfile.write(body)

        def do_GET(self):
            self.send(405)

        def do_POST(self):
            if self.path != "/mcp" or self.headers.get("Authorization") != "Bearer fixture-token":
                self.send(401)
                return
            if mock.http_status != 200:
                self.send(mock.http_status)
                return
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            method = request["method"]
            params = request.get("params", {})
            match method:
                case "initialize":
                    result = {
                        "protocolVersion": params["protocolVersion"],
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "fixture", "version": "1"},
                    }
                case "notifications/initialized":
                    self.send(202)
                    return
                case "tools/list":
                    result = {
                        "tools": [
                            {"name": name, "inputSchema": {"type": "object"}}
                            for name in (SEARCH, GET)
                        ]
                    }
                case "tools/call":
                    name, args = params["name"], params["arguments"]
                    mock.calls.append((name, args))
                    if mock.stall:
                        mock.entered.set()
                        mock.release.wait(5)
                    result = {"content": [], "structuredContent": mock.replies[name]}
                case _:
                    self.send(400)
                    return
            self.send(200, {"jsonrpc": "2.0", "id": request["id"], "result": result})

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        mock.url = f"http://127.0.0.1:{server.server_port}/mcp"
        try:
            yield mock
        finally:
            mock.release.set()
            server.shutdown()
            thread.join()


def client(fixture, *, timeout=4):
    return KnowledgeMCPClient(fixture.url, "fixture-token", timeout_seconds=timeout)


def test_mcp_streamable_http_contract(mcp_fixture):
    async def run():
        mcp = client(mcp_fixture)
        assert await mcp.call(SEARCH, QUERY, remaining=5) == {"status": "ok", "hits": [HIT]}
        args = {"chunk_id": HIT["chunk_id"]}
        assert await mcp.call(GET, args, remaining=5) == {"status": "ok", "chunk": HIT}
        mcp_fixture.replies[SEARCH] = {"status": "no_match", "hits": []}
        assert (
            await mcp.call(SEARCH, {"query": "未知业务"}, remaining=5)
            == mcp_fixture.replies[SEARCH]
        )
        assert mcp_fixture.calls == [(SEARCH, QUERY), (GET, args), (SEARCH, {"query": "未知业务"})]

    asyncio.run(run())


@pytest.mark.parametrize(
    "result",
    [
        {"status": "ok", "chunk": {**HIT, "evidence_eligible": True}},
        {"status": "ok", "chunk": {**HIT, "chunk_id": "another-chunk"}},
        {"status": "denied", "code": "access_denied", "chunk": HIT},
    ],
)
def test_mcp_rejects_invalid_result(mcp_fixture, result):
    mcp_fixture.replies[GET] = result
    reply = asyncio.run(client(mcp_fixture).call(GET, {"chunk_id": HIT["chunk_id"]}, remaining=5))
    assert isinstance(reply, ToolError) and reply.code == "knowledge_invalid_result"


def test_mcp_http_unavailable_and_refused(mcp_fixture):
    mcp_fixture.http_status = 503
    args = {"chunk_id": HIT["chunk_id"]}
    reply = asyncio.run(client(mcp_fixture).call(GET, args, remaining=5))
    assert (
        isinstance(reply, ToolError) and reply.code == "knowledge_unavailable" and reply.retryable
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
        refused = asyncio.run(
            KnowledgeMCPClient(url, "", timeout_seconds=4).call(GET, args, remaining=5)
        )
    assert refused == reply


@pytest.mark.parametrize("configured", [False, True])
def test_mcp_tool_assembly_in_each_agent(monkeypatch, configured):
    incident, investigation = build({"incident": "inc-build", "investigation": "inv-build"})
    registry = build_registry(knowledge_mcp_enabled=configured)
    default = {spec.name for spec in build_registry()}
    default_read_only = read_only_names(build_registry())
    extra = {SEARCH, GET} if configured else set()
    assert {spec.name for spec in registry} == default | extra
    capture = []
    create_agent = engine.create_agent

    def record(*args, tools, system_prompt, **kwargs):
        capture.append(({tool_name(tool) for tool in tools}, system_prompt))
        return create_agent(*args, tools=tools, system_prompt=system_prompt, **kwargs)

    monkeypatch.setattr(engine, "create_agent", record)
    config = settings(knowledge_mcp_url="http://127.0.0.1:8095/mcp" if configured else None)
    for lane in (None, "main", "side"):
        capture.clear()
        scope = SimpleNamespace(turn=SimpleNamespace(lane=lane)) if lane else None
        runtime = engine.LangChainInvestigation(
            settings=config,
            store=None,
            dsn="",
            incident=incident,
            investigation=investigation,
            toolbox=None,
            executor=None,
            model=ScriptedChatModel(responses=[]),
            scope=scope,
        )
        runtime._build_graph(InMemorySaver(), [])
        expected = [default_read_only | extra]
        if lane != "side":
            expected.append(default | extra)
        assert [names for names, _ in capture] == expected
        assert all((SEARCH in prompt) == configured for _, prompt in capture)


@pytest.mark.skipif(not DSN, reason="未配置 VIGIL_DATABASE_URL")
def test_mcp_new_calls_refresh_but_same_id_replays(ids, tmp_path, mcp_fixture):
    async def run():
        async with agent_case(ids, responses=[]) as fixture:
            _, ctx = await fixture.runtime._open_context()
            toolbox = Toolbox(None, None, knowledge_mcp=client(mcp_fixture))
            ctx = replace(ctx, toolbox=toolbox, runtime_path=tmp_path)

            async def get(call_id):
                runtime = SimpleNamespace(context=ctx, tool_call_id=call_id)
                return await tools.knowledge_get_chunk.coroutine(HIT["chunk_id"], runtime)

            first = await get("first")
            assert json.loads(first)["status"] == "ok"
            for state in ("stale_version", "deleted"):
                denied = {"status": "denied", "code": state, "chunk": None}
                mcp_fixture.replies[GET] = denied
                assert await get("first") == first
                fresh = json.loads(await get(state))
                assert fresh["status"] == "empty"
                assert json.loads(fresh["observation"].splitlines()[0]) == denied
            assert mcp_fixture.calls == [(GET, {"chunk_id": HIT["chunk_id"]})] * 3
            rows = await fixture.store.list_observations(ids["investigation"])
            assert {row.source for row in rows} == {"knowledge"}
            assert [row.status for row in rows].count(ObservationStatus.EMPTY) == 2

    asyncio.run(run())


@pytest.mark.skipif(not DSN, reason="未配置 VIGIL_DATABASE_URL")
def test_mcp_knowledge_cannot_authorize_or_support_a_report(tmp_path, mcp_fixture):
    def find_knowledge(messages):
        for message in messages:
            if getattr(message, "tool_call_id", None) == "knowledge":
                return json.loads(message.content)["observation_id"]
        raise AssertionError("缺少 MCP 观测")

    def assess(relation):
        return lambda msgs: call(
            "assess_evidence",
            {
                "links": [
                    {
                        "observation_id": find_knowledge(msgs),
                        "hypothesis_id": hypothesis_id(msgs),
                        "relation": relation,
                        "rationale": "业务资料中描述了相似症状",
                    }
                ],
                "hypothesis_updates": [],
            },
            relation,
        )

    def action(msgs):
        return call(
            "request_action",
            {
                "action": "restart_pod",
                "reason": "手册提到重建",
                "hypothesis_id": hypothesis_id(msgs),
                "evidence_ids": [find_knowledge(msgs)],
                "target_pod": "payment-pod",
                "service": "paymentservice",
            },
            "action",
        )

    def rejected_report(msgs):
        return report_call(supporting=[find_knowledge(msgs)], call_id="invalid-report")

    def report(msgs):
        assert any(
            "知识库参考资料" in str(msg.content) and "根因证据" in str(msg.content) for msg in msgs
        )
        return report_call(confirmed=False, conclusion="根因未确认")

    async def run():
        responses = [
            create_hypothesis(),
            call(SEARCH, QUERY, "knowledge"),
            assess("supporting"),
            assess("refuting"),
            call(GET, {"chunk_id": HIT["chunk_id"]}, "verify-reference"),
            action,
            rejected_report,
            report,
        ]
        toolbox = Toolbox(None, None, knowledge_mcp=client(mcp_fixture))
        async with case(
            tmp_path,
            responses=responses,
            toolbox=toolbox,
            knowledge_mcp_url=mcp_fixture.url,
        ) as (driver, session_id):
            await enqueue(driver, session_id, "请排查支付失败原因")
            async with driver.claim(session_id) as main:
                done = await main.drive()
            investigation = done.result.payload["investigation_id"]
            calls = {
                row.tool_call_id: row
                for row in await driver.store.list_tool_requests(investigation)
            }
            assert (
                calls["supporting"].error_code
                == calls["refuting"].error_code
                == "knowledge_not_evidence"
            )
            assert calls["action"].error_code == "invalid_action_request"
            assert "知识库参考资料" in calls["action"].result["tool_message"]
            assert await driver.store.list_hypothesis_evidence(investigation) == []
            assert await driver.store.list_proposals_for_investigation(investigation) == []
            assert done.result.payload["termination_code"] == "insufficient_evidence"
            assert done.result.payload["advisory_summary"] == "根因未确认"

    asyncio.run(run())


@pytest.mark.skipif(not DSN, reason="未配置 VIGIL_DATABASE_URL")
def test_mcp_timeout_leaves_investigation_running(tmp_path, mcp_fixture):
    async def run():
        mcp_fixture.stall = True
        toolbox = Toolbox(None, None, knowledge_mcp=client(mcp_fixture, timeout=1))
        async with case(
            tmp_path,
            responses=[
                call(SEARCH, QUERY, "slow-search"),
                report_call(confirmed=False, conclusion="知识库超时，根因未确认"),
            ],
            toolbox=toolbox,
            knowledge_mcp_url=mcp_fixture.url,
        ) as (driver, session_id):
            await enqueue(driver, session_id, "请排查支付失败原因")
            async with driver.claim(session_id) as main:
                done = await main.drive()
            assert mcp_fixture.entered.is_set()
            request = await driver.store.get_tool_request(
                done.result.payload["investigation_id"], "slow-search"
            )
            assert request.error_code == "timeout"
            assert done.result.payload["advisory_summary"] == "知识库超时，根因未确认"
            assert done.result.payload["conclusion"] is None

    asyncio.run(run())


def test_older_report_draft_accepts_missing_business_fields():
    draft = ReportDraft.model_validate({"conclusion": "证据不足", "root_cause_confirmed": False})
    assert draft.business_impact == ""
    assert draft.notify_targets == []


@pytest.mark.skipif(not DSN, reason="未配置 VIGIL_DATABASE_URL")
def test_unconfirmed_report_preserves_redacted_business_fields(ids):
    draft = {
        "conclusion": "支付失败的原因尚未确认 sk-synthetic-secret",
        "root_cause_confirmed": False,
        "business_impact": "用户无法完成支付 /home/test/private",
        "notify_targets": ["  ", "交易值班 sk-synthetic-secret"],
    }

    async def run():
        async with agent_case(ids, responses=[call("ReportDraft", draft, "payment")]) as fixture:
            return await fixture.runtime.run()

    report = asyncio.run(run())
    assert report.conclusion is None
    assert report.advisory_summary == "支付失败的原因尚未确认 [已遮盖]"
    assert report.business_impact == "用户无法完成支付 [已遮盖]"
    assert report.notify_targets == ["交易值班 [已遮盖]"]
