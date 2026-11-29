"""从巡检会话入口验证只读委派与共享预算。"""

import asyncio
import json
from dataclasses import replace

import httpx
import pytest
from langchain_core.messages import AIMessage, ToolMessage
from test_inspection_remediation import ReviewModel, Scenario
from test_remediation_store import _ledgers, _rows

from aiops.agent.engine import LangChainInvestigation
from aiops.agent.model_origin import GatewayChatOpenAI
from aiops.inspection.models import Sample
from aiops.inspection.runtime import InspectionRound
from aiops.sessions.models import LeaseLost


def _call(name, call_id, **args):
    return AIMessage(content="", tool_calls=[{"name": name, "id": call_id, "args": args}])


def _tasks(*indices):
    return AIMessage(
        content="",
        tool_calls=[
            {
                "id": f"inspection-task-{index}",
                "name": "task",
                "args": {"description": str(index), "subagent_type": "general-purpose"},
            }
            for index in indices
        ],
    )


class DelegatingModel(ReviewModel):
    def __init__(self):
        super().__init__()
        self.tool_receipts = []
        self.child_calls = 0
        self.main_calls = 0

    def bind_tools(self, bindings):
        if len(bindings) == 1:
            assert [tool.__name__ for tool in bindings] == ["ReadInspectionCheck"]
            return self
        return super().bind_tools(bindings)

    async def child_reply(self, messages):
        if len(messages) == 3:
            return _call("ReadInspectionCheck", "sample", ordinal=int(messages[1].content))
        return AIMessage(content="已取得本轮登记检查的结果。")

    async def ainvoke(self, messages):
        if "只读巡检子 Agent" in messages[0].content:
            self.child_calls += 1
            return await self.child_reply(messages)
        self.main_calls += 1
        if len(messages) == 2:
            return _tasks(0, 1)
        self.tool_receipts = [message for message in messages if isinstance(message, ToolMessage)]
        review = await super().ainvoke(messages)
        if messages[-1].type == "human":
            updates = {
                item["candidate_id"]: item["observation_ids"]
                for item in json.loads(messages[-1].content).get("candidate_evidence", [])
            }
            for receipt in review.tool_calls[0]["args"]["receipts"]:
                if receipt["candidate_id"] in updates:
                    receipt["observation_ids"] = updates[receipt["candidate_id"]]
        return review


def test_review_inspection_runs_two_resamples_in_parallel(isolated_serve_dsn):
    async def run():
        async with _ledgers(isolated_serve_dsn) as (ledger, other):
            state = Scenario(ledger, other)
            await state.prepare()
            scope, observations = await state.begin()
            entered = set()
            overlapped = asyncio.Event()

            async def sample(check, run_id, remaining):
                entered.add(check.ordinal)
                if len(entered) == 2:
                    overlapped.set()
                await overlapped.wait()
                return await scope._sample(check, run_id, remaining)

            driver = state.handler.driver
            driver.model = DelegatingModel()
            review, _, investigation_id, reason = await driver.review_inspection(
                replace(scope, _sample=sample), observations, [], timeout=3
            )

            assert overlapped.is_set(), "同批两个委派必须在任一重采返回前都进入采集"
            assert reason is None and review is not None
            delegations = await ledger.store.list_delegations(investigation_id)
            assert {item.parent_tool_call_id for item in delegations} == {
                "inspection-task-0",
                "inspection-task-1",
            }
            assert all(item.status == "succeeded" for item in delegations)
            records = await ledger.store.list_observations(investigation_id)
            assert len(records) == 2
            assert len({item.tool_call_id for item in records}) == 2
            for item in delegations:
                [observation_id] = item.observation_ids
                [record] = [r for r in records if r.id == observation_id]
                assert record.delegation_id == item.id
                inspection_id = record.raw_ref.removeprefix("inspection:")
                assert observation_id != inspection_id
                sample = await scope.store.get_observation(inspection_id)
                assert sample is not None and sample.id not in item.observation_ids
                assert sample.ordinal == int(item.objective)
                assert json.loads(record.summary)["id"] == sample.id
            investigation = await ledger.store.get_investigation(investigation_id)
            assert investigation.usage.model_calls == 6
            assert investigation.usage.tool_calls == 2
            events = await driver.sessions.list_events(scope.run.session_id)
            [result] = [event.payload for event in events if event.type == "result"]
            assert {item["id"] for item in result["delegations"]} == {d.id for d in delegations}
            assert {
                item["observation_id"]
                for item in (e.payload for e in events if e.type == "tool_call")
            } == {r.id for r in records}

    asyncio.run(run())


def test_same_ordinal_resamples_keep_newer_healthy_evidence(isolated_serve_dsn, monkeypatch):
    async def run():
        async with _ledgers(isolated_serve_dsn) as (ledger, other):
            state = Scenario(ledger, other)
            await state.prepare()
            scope, observations = await state.begin()
            older_sampled = asyncio.Event()
            release_older = asyncio.Event()
            newer_attempted = asyncio.Event()
            newer_registered = asyncio.Event()
            newer_committed = asyncio.Event()

            class SameCheckModel(DelegatingModel):
                async def child_reply(self, messages):
                    if len(messages) != 3:
                        return await super().child_reply(messages)
                    if messages[1].content == "1":
                        await older_sampled.wait()
                    return _call("ReadInspectionCheck", "sample", ordinal=1)

            async def sample(check, run_id, remaining):
                if older_sampled.is_set():
                    state.clock.advance(1)
                    return Sample("healthy", None, state.clock(), {"value": 1})
                old = await scope._sample(check, run_id, remaining)
                older_sampled.set()
                await release_older.wait()
                return old

            original_resample = InspectionRound.resample
            original_register = scope.store.registered_check

            async def track_resample(round_scope, check, **kwargs):
                newer = older_sampled.is_set()
                if newer:
                    newer_attempted.set()
                item = await original_resample(round_scope, check, **kwargs)
                if newer:
                    newer_committed.set()
                return item

            async def track_registration(*args, **kwargs):
                if older_sampled.is_set():
                    newer_registered.set()
                return await original_register(*args, **kwargs)

            async def skip_dispatch(_scope, _ids):
                pass

            monkeypatch.setattr(InspectionRound, "resample", track_resample)
            monkeypatch.setattr(scope.store, "registered_check", track_registration)
            monkeypatch.setattr(state.handler, "_await_dispatch", skip_dispatch)
            state.handler.driver.model = SameCheckModel()
            task = asyncio.create_task(
                state.handler.on_observations(replace(scope, _sample=sample), observations)
            )
            try:
                async with asyncio.timeout(5):
                    await newer_attempted.wait()
                    # 若第二次采集能越过在途的旧采集，先让它完整落账，再放行旧响应。
                    if newer_registered.is_set():
                        await newer_committed.wait()
                    release_older.set()
                    await task
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

            samples = await _rows(
                ledger,
                "SELECT id, status FROM inspection_observations WHERE NOT initial "
                "ORDER BY recorded_order",
            )
            assert [item["status"] for item in samples] == ["abnormal", "healthy"]
            latest = await scope.store.latest_observations(scope.run)
            assert latest[1].id == samples[1]["id"] and latest[1].status == "healthy"
            run = await scope.store.get_run(scope.run.id)
            assert run.result["rules"][-1]["status"] == "review_evidence_stale_or_mismatched"
            assert not await _rows(ledger, "SELECT proposal_id FROM remediation_jobs")

    asyncio.run(run())


def test_replayed_main_resample_keeps_receipt_and_current_evidence(isolated_serve_dsn):
    class ReplayModel(ReviewModel):
        def __init__(self):
            super().__init__()
            self.call_ids = iter(("sample-a", "sample-b", "sample-a"))
            self.tool_receipts = []
            self.candidate_updates = []

        async def ainvoke(self, messages):
            if (call_id := next(self.call_ids, None)) is not None:
                return _call("ReadInspectionCheck", call_id, ordinal=1)
            reply = await super().ainvoke(messages)
            [receipt] = reply.tool_calls[0]["args"]["receipts"]
            for message in messages[2:]:
                if isinstance(message, ToolMessage):
                    self.tool_receipts.append(message)
                if message.type in {"tool", "human"}:
                    for update in json.loads(message.content).get("candidate_evidence", []):
                        if update["candidate_id"] == receipt["candidate_id"]:
                            self.candidate_updates.append(update["observation_ids"])
                            receipt["observation_ids"] = update["observation_ids"]
            return reply

    async def run():
        async with _ledgers(isolated_serve_dsn) as (ledger, other):
            state = Scenario(ledger, other)
            await state.prepare()
            model = ReplayModel()
            state.handler.driver.model = model
            finished = await state.execute()
            first, second, replay = model.tool_receipts
            assert [item.tool_call_id for item in model.tool_receipts] == [
                "sample-a",
                "sample-b",
                "sample-a",
            ]
            assert replay.content == first.content
            first_id = json.loads(first.content)["id"]
            second_id = json.loads(second.content)["id"]
            assert first_id != second_id
            [initial_candidate] = model.calls[0]["candidates"]
            readiness_id = initial_candidate["observation_ids"][0]
            assert model.candidate_updates == [
                [readiness_id, first_id],
                [readiness_id, second_id],
            ]
            assert finished.result["rules"][-1]["status"] == "proposal_created"
            assert len(state.kube.sent) == 1
            [review] = await _rows(
                ledger, "SELECT observation_ids FROM remediation_inspection_reviews"
            )
            assert review["observation_ids"] == [readiness_id, second_id]
            samples = await _rows(
                ledger, "SELECT id FROM inspection_observations WHERE NOT initial"
            )
            assert {item["id"] for item in samples} == {first_id, second_id}
            investigation_id = finished.result["investigation"]["id"]
            requests = await ledger.store.list_tool_requests(investigation_id)
            assert {item.tool_call_id: item.result["tool_message"] for item in requests} == {
                first.tool_call_id: first.content,
                second.tool_call_id: second.content,
            }
            task = await ledger.store.get_task(investigation_id)
            assert task.used_tool_calls == 2

    asyncio.run(run())


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("request_action", {}),
        ("prometheus_query_range", {}),
        ("kubernetes_list_pods", {}),
        ("SubmitInspectionReview", {}),
        ("task", {}),
        ("ReadInspectionCheck", {"ordinal": 999}),
        ("ReadInspectionCheck", {"ordinal": 0, "target": "other"}),
    ],
)
def test_child_cannot_send_outside_registered_checks(isolated_serve_dsn, tool, args):
    class OutOfScope(DelegatingModel):
        async def child_reply(self, messages):
            valid = _call("ReadInspectionCheck", "first", ordinal=0)
            valid.tool_calls.extend(_call(tool, "escape", **args).tool_calls)
            return valid

    async def run():
        async with _ledgers(isolated_serve_dsn) as (ledger, other):
            state = Scenario(ledger, other)
            await state.prepare()
            scope, observations = await state.begin()

            async def reject_sample(*_):
                pytest.fail("子 Agent 的整批调用包含越权请求，不能开始采集")

            driver = state.handler.driver
            driver.model = OutOfScope()
            review, _, investigation_id, reason = await driver.review_inspection(
                replace(scope, _sample=reject_sample), observations, [], timeout=5
            )
            assert review is None and reason == "read_only_violation"
            rows = await ledger.store.list_delegations(investigation_id)
            assert {row.failure_code for row in rows} >= {"read_only_violation"}
            assert all(row.status == "failed" for row in rows)
            task = await ledger.store.get_task(investigation_id)
            assert task.used_tool_calls == 0
            assert not await ledger.store.list_observations(investigation_id)
            audit = await ledger.store.list_audit(investigation_id)
            assert [event.event for event in audit] == ["delegation.read_only_violation"]

    asyncio.run(run())


@pytest.mark.parametrize(("limit", "expected"), [("tool", (3, 1)), ("model", (2, 0))])
def test_children_compete_for_shared_budget(isolated_serve_dsn, limit, expected):
    async def run():
        async with _ledgers(isolated_serve_dsn) as (ledger, other):
            state = Scenario(ledger, other)
            await state.prepare()
            scope, observations = await state.begin()
            driver = state.handler.driver
            driver.model = DelegatingModel()
            setting = (
                {"investigation_budget_tool_calls": 1}
                if limit == "tool"
                else {"investigation_budget_model_calls": 2}
            )
            driver.settings = driver.settings.model_copy(update=setting)
            reads = []

            async def block_sample(check, *_):
                reads.append(check.ordinal)
                await asyncio.Future()

            review, _, investigation_id, reason = await driver.review_inspection(
                replace(scope, _sample=block_sample), observations, [], timeout=5
            )
            assert review is None and reason == "investigation_budget_exhausted"
            task = await ledger.store.get_task(investigation_id)
            investigation = await ledger.store.get_investigation(investigation_id)
            assert (task.used_model_calls, task.used_tool_calls) == expected
            assert (investigation.usage.model_calls, investigation.usage.tool_calls) == expected
            assert driver.model.child_calls <= expected[0] - 1
            assert 0 <= len(reads) <= expected[1]
            rows = await ledger.store.list_delegations(investigation_id)
            assert all(row.status == "failed" for row in rows)
            assert "budget_exhausted" in {row.failure_code for row in rows}

    asyncio.run(run())


@pytest.mark.parametrize("stop", ["cancel", "lease", "deadline"])
def test_stop_drains_active_children_and_never_starts_queued_child(isolated_serve_dsn, stop):
    class Queued(DelegatingModel):
        async def ainvoke(self, messages):
            if len(messages) == 2:
                return _tasks(0, 1, 2)
            return await super().ainvoke(messages)

    async def run():
        async with _ledgers(isolated_serve_dsn) as (ledger, other):
            state = Scenario(ledger, other)
            await state.prepare()
            scope, observations = await state.begin()
            driver = state.handler.driver
            driver.model = Queued()
            driver.settings = driver.settings.model_copy(update={"delegation_max_concurrent": 2})
            started = set()
            stopped = set()
            overlapping = asyncio.Event()

            async def sample(check, *_):
                started.add(check.ordinal)
                if len(started) == 2:
                    overlapping.set()
                try:
                    await asyncio.Future()
                finally:
                    stopped.add(check.ordinal)

            review_task = asyncio.create_task(
                driver.review_inspection(
                    replace(scope, _sample=sample), observations, [], timeout=5
                )
            )
            try:
                async with asyncio.timeout(4):
                    await overlapping.wait()
                if stop == "cancel":
                    await _rows(
                        ledger,
                        "UPDATE investigation_tasks SET cancel_requested_at = now() "
                        "RETURNING investigation_id",
                    )
                    review, _, investigation_id, reason = await review_task
                    assert review is None and reason == "cancelled"
                else:
                    if stop == "lease":
                        await _rows(
                            ledger,
                            "UPDATE sessions SET lease_generation = lease_generation + 1 "
                            "RETURNING id",
                        )
                    else:
                        state.clock.advance(100)
                    with pytest.raises(LeaseLost):
                        await review_task
                    await scope.store.finish(
                        scope.run, status="interrupted", reason="lease_expired"
                    )
                    [investigation] = await _rows(ledger, "SELECT id FROM investigations")
                    investigation_id = investigation["id"]

                assert stopped == started == {0, 1}
                assert driver.model.child_calls == 2
                rows = await ledger.store.list_delegations(investigation_id)
                assert len(rows) == 3 and all(row.status == "failed" for row in rows)
                assert (
                    next(row for row in rows if row.objective == "2").execution_started_at is None
                )
                assert not await ledger.store.list_observations(investigation_id)
                events = await driver.sessions.list_events(scope.run.session_id)
                [result] = [event.payload for event in events if event.type == "result"]
                assert {entry["status"] for entry in result["delegations"]} == {"failed"}
                task = await ledger.store.get_task(investigation_id)
                assert task.phase == "terminal" and task.used_tool_calls == 2
                requests = await ledger.store.list_tool_requests(investigation_id)
                assert len(requests) == 2 and all(request.state == "failed" for request in requests)
                assert len(await _rows(ledger, "SELECT id FROM inspection_observations")) == 2
            finally:
                review_task.cancel()
                await asyncio.gather(review_task, return_exceptions=True)

    asyncio.run(run())


def test_ordinary_failures_replay_stable_receipts_and_main_continues(isolated_serve_dsn):
    class Failing(DelegatingModel):
        async def child_reply(self, messages):
            raise ValueError("模拟子模型普通失败")

        async def ainvoke(self, messages):
            if len(messages) == 2:
                return _tasks(0, 1)
            if len(messages) == 5:
                return _tasks(0, 1, 2)
            return await super().ainvoke(messages)

    async def run():
        async with _ledgers(isolated_serve_dsn) as (ledger, other):
            state = Scenario(ledger, other)
            await state.prepare()
            scope, observations = await state.begin()
            driver = state.handler.driver
            driver.settings = driver.settings.model_copy(update={"delegation_max_total": 2})
            driver.model = Failing()
            review, _, investigation_id, reason = await driver.review_inspection(
                scope, observations, [], timeout=5
            )
            assert review and reason is None
            assert driver.model.child_calls == 2
            receipts = driver.model.tool_receipts
            assert len(receipts) == 5
            assert [message.content for message in receipts[:2]] == [
                message.content for message in receipts[2:4]
            ]
            assert "总额度已用完" in receipts[4].content
            rows = await ledger.store.list_delegations(investigation_id)
            assert len(rows) == 2 and all(row.failure_code == "failed" for row in rows)

    asyncio.run(run())


def test_delegated_resample_keeps_rule_bound_review(isolated_serve_dsn):
    async def run():
        async with _ledgers(isolated_serve_dsn) as (ledger, other):
            state = Scenario(ledger, other)
            await state.prepare()
            state.handler.driver.model = DelegatingModel()
            finished = await state.execute()
            assert finished.result["rules"][-1]["status"] == "proposal_created"
            assert len(state.kube.sent) == 1
            [review] = await _rows(
                ledger, "SELECT observation_ids FROM remediation_inspection_reviews"
            )
            samples = await _rows(
                ledger, "SELECT id FROM inspection_observations WHERE NOT initial"
            )
            assert set(review["observation_ids"]) == {sample["id"] for sample in samples}

    asyncio.run(run())


def test_explicit_submodel_records_gateway_model(isolated_serve_dsn, monkeypatch):
    async def run():
        async with _ledgers(isolated_serve_dsn) as (ledger, other):
            state = Scenario(ledger, other)
            await state.prepare()
            scope, observations = await state.begin()
            driver = state.handler.driver
            driver.model = DelegatingModel()
            driver.settings = driver.settings.model_copy(
                update={"subagent_model_name": " child-alias "}
            )

            def gateway(request):
                body = json.loads(request.content)
                assert body["model"] == "child-alias"
                assert [item["function"]["name"] for item in body["tools"]] == [
                    "ReadInspectionCheck"
                ]
                return httpx.Response(
                    200,
                    json={
                        "id": "fake-reply",
                        "model": "child-served",
                        "choices": [
                            {
                                "index": 0,
                                "finish_reason": "stop",
                                "message": {"role": "assistant", "content": "已核对初始巡检观察。"},
                            }
                        ],
                    },
                )

            async with httpx.AsyncClient(transport=httpx.MockTransport(gateway)) as client:

                def build_model(settings, *, model_name):
                    assert settings is driver.settings and model_name == "child-alias"
                    return GatewayChatOpenAI(
                        model=model_name,
                        api_key="fixture",
                        base_url="http://fixture.invalid",
                        http_async_client=client,
                        max_retries=0,
                    )

                monkeypatch.setattr(
                    LangChainInvestigation, "build_model", staticmethod(build_model)
                )
                review, _, investigation_id, reason = await driver.review_inspection(
                    scope, observations, [], timeout=5
                )
            assert review and reason is None and driver.model.child_calls == 0
            rows = await ledger.store.list_delegations(investigation_id)
            assert len(rows) == 2 and all(row.model == "child-served" for row in rows)

    asyncio.run(run())
