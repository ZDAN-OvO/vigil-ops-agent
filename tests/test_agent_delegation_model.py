"""通过真实 OpenAI 适配器核对网关 model 字段的来源。"""

import asyncio
import json
from datetime import UTC, datetime

import httpx
import pytest

from aiops.agent.delegation import CURRENT_EXECUTION, DelegationExecution
from aiops.agent.model_origin import GatewayChatOpenAI
from aiops.config import Settings
from aiops.contracts import Delegation


@pytest.mark.parametrize("responses_api", [False, True])
def test_model_origin_uses_http_responses_and_isolates_concurrent_delegations(responses_api):
    async def run():
        first = asyncio.Barrier(2)

        async def respond(request):
            payload = json.loads(request.content)
            assert payload["model"] == "configured-alias"
            items = payload["input"] if responses_api else payload["messages"]
            prompt = items[-1]["content"]
            if prompt in ("left", "right"):
                await first.wait()
            body = {
                "id": "response",
                "object": "chat.completion",
                "created": 1,
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "结果"},
                    }
                ],
            }
            if responses_api:
                assert request.url.path == "/v1/responses"
                body = {
                    "id": "resp-fixture",
                    "object": "response",
                    "created_at": 1,
                    "output": [],
                    "status": "completed",
                }
            if prompt != "missing":
                body["model"] = f"gateway-{prompt}"
            return httpx.Response(200, json=body)

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            model = GatewayChatOpenAI(
                model="configured-alias",
                base_url="http://gateway.invalid/v1",
                api_key="fixture",
                http_async_client=client,
                disable_streaming=True,
                use_responses_api=responses_api,
            )

            async def delegate(side):
                execution = DelegationExecution(
                    Delegation(
                        id=side,
                        investigation_id="inv",
                        objective=side,
                        started_at=datetime.now(UTC),
                    ),
                    "batch",
                )
                token = CURRENT_EXECUTION.set(execution)
                try:
                    await model.ainvoke(side)
                    assert execution.model == f"gateway-{side}"
                    await model.ainvoke("missing")
                    assert execution.model == f"gateway-{side}"
                    await model.ainvoke(f"{side}-new")
                    return execution.model
                finally:
                    CURRENT_EXECUTION.reset(token)

            async with asyncio.timeout(5):
                assert await asyncio.gather(delegate("left"), delegate("right")) == [
                    "gateway-left-new",
                    "gateway-right-new",
                ]

    asyncio.run(run())


@pytest.mark.parametrize("name", ["", " ", None, "child"])
def test_subagent_config_validation(tmp_path, name):
    from test_runtime_boundaries import runtime_case

    runtime, _, _, _ = runtime_case(tmp_path, [], subagent_model_name=name)
    configured = runtime._subagent_model
    if name == "child":
        assert configured.model_name == name
        assert configured.openai_api_base == runtime._settings.model_base_url
        assert configured.max_retries == 0
    else:
        assert configured is None
    assert runtime._settings.delegation_max_total == 8
    assert runtime._settings.delegation_max_concurrent == 4
    with pytest.raises(ValueError, match="greater than 0"):
        Settings(_env_file=None, delegation_max_total=0)
    with pytest.raises(ValueError, match="greater than 0"):
        Settings(_env_file=None, delegation_max_concurrent=-1)


def test_takeover_keeps_gateway_model_recorded_before_delegation_finishes(
    tmp_path, action_session_ids, monkeypatch
):
    from db_env import DSN
    from investigation_support import ScriptedChatModel
    from langchain_core.messages import AIMessage
    from test_agent_conversation import case, enqueue, expire
    from test_agent_parallel_delegation import GatedToolbox, task_batch

    from aiops.agent.conversation import ConversationDriver
    from aiops.agent.engine import LangChainInvestigation
    from aiops.contracts import DelegationStatus
    from aiops.db import Store
    from aiops.sessions.models import LeaseLost

    if not DSN:
        pytest.skip("未配置 VIGIL_DATABASE_URL")

    async def run():
        toolbox = GatedToolbox(block=lambda _key: True)
        calls = []
        scoped_publications = []
        original_record = Store.record_delegation_model

        async def track_model_transaction(store, delegation_id, model):
            if model == "gateway-actual":
                scoped_publications.append(store._bound_conn is not None)
            await original_record(store, delegation_id, model)

        monkeypatch.setattr(Store, "record_delegation_model", track_model_transaction)

        async def respond(request):
            payload = json.loads(request.content)
            assert payload["model"] == "configured-alias"
            assert request.url.path == "/v1/chat/completions"
            key = "held" if calls else "first"
            calls.append(key)
            body = {
                "id": "private-gateway-response",
                "object": "chat.completion",
                "system_fingerprint": "private-gateway-fingerprint",
                "created": 1,
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "id": f"call-{key}",
                                    "type": "function",
                                    "function": {
                                        "name": "kubernetes_list_pods",
                                        "arguments": json.dumps({"selector": f"app={key}"}),
                                    },
                                }
                            ],
                        },
                    }
                ],
            }
            if key == "first":
                body["model"] = "gateway-actual"
            return httpx.Response(200, json=body)

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            model = GatewayChatOpenAI(
                model="configured-alias",
                base_url="http://gateway.invalid/v1",
                api_key="fixture",
                http_async_client=client,
                disable_streaming=True,
            )
            monkeypatch.setattr(
                LangChainInvestigation, "build_model", staticmethod(lambda *_args, **_kw: model)
            )
            async with case(
                tmp_path,
                responses=[task_batch(("child", "调查模型来源"))],
                toolbox=toolbox,
                subagent_model_name="configured-alias",
            ) as (driver, session_id):
                action_session_ids.append(session_id)
                await enqueue(driver, session_id, "调查")
                async with (
                    driver.claim(session_id) as old,
                    Store.open(DSN) as store,
                    asyncio.timeout(15),
                ):
                    task = asyncio.create_task(old.drive())
                    try:
                        assert await toolbox.started.get() == "first"
                        turn = (await driver.sessions.list_turns(session_id))[0]
                        inv = await store.get_investigation_id_for_turn(turn.id)
                        (first,) = await store.list_delegations(inv)
                        toolbox.gates["first"].set()
                        assert await toolbox.started.get() == "held"
                        (active,) = await store.list_delegations(inv)
                        assert active.status is DelegationStatus.RUNNING
                        await expire(store, session_id)
                        new = ConversationDriver(
                            settings=driver.settings,
                            store=store,
                            toolbox=toolbox,
                            model=ScriptedChatModel(responses=[AIMessage(content="接手完成")]),
                        )
                        async with new.claim(session_id) as takeover:
                            assert takeover.lease.generation == old.lease.generation + 1
                            with pytest.raises(LeaseLost):
                                await store.for_turn(old.lease, turn.id).record_delegation_model(
                                    active.id, "stale-model"
                                )
                            result = await takeover.drive()
                        toolbox.gates["held"].set()
                        with pytest.raises(LeaseLost):
                            await task
                        (finished,) = await store.list_delegations(inv)
                        assert calls == ["first", "held"]
                        assert scoped_publications == [True]
                        assert first.status is DelegationStatus.RUNNING
                        assert first.model == active.model == finished.model == "gateway-actual"
                        assert finished.failure_code == "interrupted"
                        payload = result.result.payload
                        assert payload["delegations"][0]["model"] == "gateway-actual"
                        events = await driver.sessions.list_events(session_id)
                        for raw in ("private-gateway-response", "private-gateway-fingerprint"):
                            assert raw not in repr(events)
                            assert raw not in repr(payload)
                    finally:
                        if not task.done():
                            task.cancel()
                            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())
