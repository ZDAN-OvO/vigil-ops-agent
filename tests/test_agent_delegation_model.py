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


def test_model_origin_uses_http_responses_and_isolates_concurrent_delegations():
    async def run():
        first = asyncio.Barrier(2)

        async def respond(request):
            payload = json.loads(request.content)
            assert payload["model"] == "configured-alias"
            prompt = payload["messages"][-1]["content"]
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
