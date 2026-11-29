"""用真实会话图和独占 PostgreSQL 验证并行、终止及账本。"""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest
from db_env import DSN
from investigation_support import FakeToolbox, ScriptedChatModel, call
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from psycopg import OperationalError
from test_agent_conversation import case, enqueue, expire

from aiops.agent.conversation import ConversationDriver
from aiops.agent.delegation import CURRENT_EXECUTION
from aiops.contracts import DelegationStatus
from aiops.db import Store
from aiops.sessions.models import LeaseLost

pytestmark = pytest.mark.skipif(not DSN, reason="未配置 VIGIL_DATABASE_URL")


def task_batch(*pairs):
    return AIMessage(
        content="",
        tool_calls=[
            {
                "name": "task",
                "args": {"description": objective, "subagent_type": "general-purpose"},
                "id": call_id,
            }
            for call_id, objective in pairs
        ],
    )


class RoutedModel(ScriptedChatModel):
    """主模型按剧本走。子模型按目标路由，避免依赖并发调度顺序。"""

    worker: object

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        execution = CURRENT_EXECUTION.get()
        if execution is None:
            return self._generate(messages, stop, run_manager, **kwargs)
        reply = await self.worker(execution.row.objective, messages)
        return ChatResult(generations=[ChatGeneration(message=reply)])


def worker_query(objective, call_id="same-child-id"):
    return call("kubernetes_list_pods", {"selector": f"app={objective}"}, call_id)


async def read_and_finish(objective, messages):
    if any(isinstance(message, ToolMessage) for message in messages):
        return AIMessage(content=f"调查结果 {objective}")
    return worker_query(objective)


class GatedToolbox(FakeToolbox):
    def __init__(self, *, block):
        super().__init__()
        self.block = block
        self.started = asyncio.Queue()
        self.gates = {}
        self.cancelled = set()

    async def run(self, context, time_range, request):
        key = request.selector.removeprefix("app=")
        self.started.put_nowait(key)
        if self.block(key):
            try:
                await self.gates.setdefault(key, asyncio.Event()).wait()
            except asyncio.CancelledError:
                self.cancelled.add(key)
                raise
        return await super().run(context, time_range, request)


def test_parallel_four_waiting_fifth_and_total_limit(tmp_path, action_session_ids):
    async def run():
        toolbox = GatedToolbox(block=lambda key: key in {"0", "1", "2", "3"})
        first = task_batch(*[(f"t{i}", str(i)) for i in range(5)])
        later = task_batch(("t0", "0"), ("t1", "改目标"), *[(f"t{i}", str(i)) for i in range(5, 9)])

        def answer(messages):
            receipts = {
                message.tool_call_id: message
                for message in messages
                if isinstance(message, ToolMessage)
            }
            assert "改目标" not in receipts["t1"].text
            assert "绑定" in receipts["t1"].text
            assert receipts["t0"].text == "调查结果 0"
            assert receipts["t8"].status == "error" and "额度" in receipts["t8"].text
            return AIMessage(content="八项检查完成")

        async with case(tmp_path, toolbox=toolbox, investigation_budget_model_calls=30) as (
            driver,
            session_id,
        ):
            action_session_ids.append(session_id)
            model = RoutedModel(responses=[first, later, answer], worker=read_and_finish)
            driver.model = model
            await enqueue(driver, session_id, "取证")
            async with driver.claim(session_id) as main, asyncio.timeout(20):
                task = asyncio.create_task(main.drive())
                try:
                    started = {await toolbox.started.get() for _ in range(4)}
                    assert started == {"0", "1", "2", "3"}
                    turn = (await driver.sessions.list_turns(session_id))[0]
                    inv = await driver.store.get_investigation_id_for_turn(turn.id)
                    rows = await driver.store.list_delegations(inv)
                    assert len(rows) == 5
                    assert rows[-1].status is DelegationStatus.PENDING
                    assert rows[-1].execution_started_at is None
                    assert toolbox.started.empty()
                    toolbox.gates["0"].set()
                    assert await toolbox.started.get() == "4"
                    for gate in toolbox.gates.values():
                        gate.set()
                    done = await task
                finally:
                    if not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
            assert done.exit_code == 0
            assert done.result.payload["summary"] == "八项检查完成"
            assert len(done.result.payload["delegations"]) == 8
            rows = await driver.store.list_delegations(inv)
            requests = await driver.store.list_tool_requests(inv)
            assert {item.tool_call_id for item in requests} == {
                f"{row.id}:same-child-id" for row in rows
            }
            assert len(toolbox.requests) == 8
            usage = await driver.store.get_task(inv)
            assert (usage.used_model_calls, usage.used_tool_calls) == (19, 8)

    asyncio.run(run())


@pytest.mark.parametrize("cause", ["read_only_violation", "budget_exhausted", "cancelled"])
def test_fatal_batch_drains_active_and_never_starts_waiter(tmp_path, action_session_ids, cause):
    async def run():
        toolbox = GatedToolbox(block=lambda _key: True)
        first = task_batch(("active", "active"), ("fatal", "fatal"), ("queued", "queued"))
        active_entered = asyncio.Event()
        actual_run = toolbox.run

        async def signal_run(context, time_range, request):
            active_entered.set()
            return await actual_run(context, time_range, request)

        toolbox.run = signal_run

        async def worker(objective, messages):
            if objective == "fatal":
                await active_entered.wait()
                if cause == "read_only_violation":
                    return call("request_action", {}, "forbidden")
                if cause == "cancelled":
                    from aiops.agent.middleware import RunCancelled

                    raise RunCancelled("任务收到取消请求")
            return await read_and_finish(objective, messages)

        async with case(
            tmp_path,
            toolbox=toolbox,
            delegation_max_concurrent=2,
            investigation_budget_tool_calls=1 if cause == "budget_exhausted" else 10,
        ) as (driver, session_id):
            action_session_ids.append(session_id)
            driver.model = RoutedModel(responses=[first], worker=worker)
            await enqueue(driver, session_id, "调查")
            async with driver.claim(session_id) as main, asyncio.timeout(20):
                done = await main.drive()
            assert done.result.payload["termination_code"] == cause
            assert toolbox.cancelled == {"active"}
            assert toolbox.started.get_nowait() == "active"
            assert toolbox.started.empty()
            inv = done.result.payload["investigation_id"]
            rows = {
                row.parent_tool_call_id: row for row in await driver.store.list_delegations(inv)
            }
            assert rows["fatal"].failure_code == cause
            assert rows["active"].failure_code == "interrupted"
            assert rows["queued"].failure_code == "interrupted"
            assert rows["queued"].execution_started_at is None
            assert (await driver.store.get_task(inv)).used_tool_calls == 1
            assert await driver.store.list_observations(inv) == []
            audit = await driver.store.list_audit(inv)
            assert sum(event.event == "delegation.read_only_violation" for event in audit) == (
                cause == "read_only_violation"
            )

    asyncio.run(run())


@pytest.mark.parametrize("boundary", ["cancel", "lease", "rollback"])
def test_model_reservation_survives_committed_boundary(
    tmp_path, action_session_ids, monkeypatch, boundary
):
    from aiops.agent.context import AgentContext

    async def run():
        before_send = asyncio.Event()
        resume = asyncio.Event()
        original = AgentContext.commit_usage
        contexts = []

        @asynccontextmanager
        async def broken_transaction(scope):
            async with original_transaction(scope) as tx:
                yield tx
                if contexts and tx.turn.id == contexts[0].scope.turn.id:
                    raise OperationalError("模拟提交前回滚")

        async def pause_after_reserve(ctx, operation):
            contexts.append(ctx)
            result = await original(ctx, operation)
            before_send.set()
            await resume.wait()
            return result

        from aiops.agent.session_runtime import RunScope

        original_transaction = RunScope.transaction
        monkeypatch.setattr(AgentContext, "commit_usage", pause_after_reserve)
        if boundary == "rollback":
            monkeypatch.setattr(RunScope, "transaction", broken_transaction)
        async with case(tmp_path, responses=[AIMessage(content="不应发送")]) as (
            driver,
            session_id,
        ):
            action_session_ids.append(session_id)
            await enqueue(driver, session_id, "调查")
            async with driver.claim(session_id) as main, asyncio.timeout(15):
                if boundary == "rollback":
                    with pytest.raises(OperationalError, match="提交前回滚"):
                        await main.drive()
                    ctx = contexts[0]
                    assert ctx.budget.used_model_calls == 0
                    assert (await driver.store.get_task(ctx.investigation_id)).used_model_calls == 0
                else:
                    task = asyncio.create_task(main.drive())
                    try:
                        await before_send.wait()
                        ctx = contexts[0]
                        assert (
                            await driver.store.get_task(ctx.investigation_id)
                        ).used_model_calls == 1
                        if boundary == "cancel":
                            await ctx.store.request_cancel(
                                ctx.investigation_id, at=datetime.now(UTC)
                            )
                            resume.set()
                            result = await task
                            assert result.result.payload["termination_code"] == "cancelled"
                        else:
                            await expire(driver.store, session_id)
                            resume.set()
                            with pytest.raises(LeaseLost):
                                await task
                        assert ctx.budget.used_model_calls == 1
                        assert (
                            await driver.store.get_task(ctx.investigation_id)
                        ).used_model_calls == 1
                    finally:
                        if not task.done():
                            task.cancel()
                            await asyncio.gather(task, return_exceptions=True)
            assert driver.model.seen == []

    asyncio.run(run())


def test_takeover_keeps_completed_delegation_and_interrupts_active(tmp_path, action_session_ids):
    async def run():
        toolbox = GatedToolbox(block=lambda key: key == "held")
        first = task_batch(("done", "finished"), ("held", "held"))
        completed = asyncio.Event()

        async with case(tmp_path, toolbox=toolbox) as (driver, session_id):
            action_session_ids.append(session_id)
            driver.model = RoutedModel(responses=[first], worker=read_and_finish)
            await enqueue(driver, session_id, "调查")
            async with (
                driver.claim(session_id) as old,
                Store.open(DSN) as store,
                asyncio.timeout(20),
            ):
                task = asyncio.create_task(old.drive())
                try:
                    assert {await toolbox.started.get(), await toolbox.started.get()} == {
                        "finished",
                        "held",
                    }
                    turn = (await driver.sessions.list_turns(session_id))[0]
                    inv = await driver.store.get_investigation_id_for_turn(turn.id)
                    while not completed.is_set():
                        rows = await store.list_delegations(inv)
                        if rows[0].status is DelegationStatus.SUCCEEDED:
                            completed.set()
                    await expire(store, session_id)

                    def answer(messages):
                        replies = {
                            m.tool_call_id: m.text for m in messages if isinstance(m, ToolMessage)
                        }
                        assert replies["done"] == "调查结果 finished"
                        assert "中断" in replies["held"]
                        return AIMessage(content="接手完成")

                    new_box = FakeToolbox()
                    new = ConversationDriver(
                        settings=driver.settings,
                        store=store,
                        toolbox=new_box,
                        model=ScriptedChatModel(responses=[answer]),
                    )
                    async with new.claim(session_id) as takeover:
                        assert takeover.lease.generation == old.lease.generation + 1
                        result = await takeover.drive()
                    toolbox.gates["held"].set()
                    with pytest.raises(LeaseLost):
                        await task
                    assert result.exit_code == 0
                    assert new_box.requests == []
                    rows = await store.list_delegations(inv)
                    assert [item.status for item in rows] == [
                        DelegationStatus.SUCCEEDED,
                        DelegationStatus.FAILED,
                    ]
                    assert rows[1].failure_code == "interrupted"
                    assert len(await store.list_observations(inv)) == 1
                    assert (await store.get_task(inv)).used_tool_calls == 2
                finally:
                    if not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_takeover_finishes_persisted_read_only_violation_once(
    tmp_path, action_session_ids, monkeypatch
):
    from aiops.agent.engine import LangChainInvestigation

    finalize = LangChainInvestigation._finalize
    broke = False

    async def fail_before_terminal(self, ctx, **kwargs):
        nonlocal broke
        if not broke:
            broke = True
            raise LeaseLost("模拟违规原因已提交，调查终态未提交")
        return await finalize(self, ctx, **kwargs)

    monkeypatch.setattr(LangChainInvestigation, "_finalize", fail_before_terminal)

    async def run():
        async def forbidden(_objective, _messages):
            return call("request_action", {}, "forbidden")

        async with case(tmp_path) as (driver, session_id):
            action_session_ids.append(session_id)
            driver.model = RoutedModel(
                responses=[task_batch(("forbidden", "只读"))], worker=forbidden
            )
            await enqueue(driver, session_id, "调查")
            async with driver.claim(session_id) as first:
                with pytest.raises(LeaseLost, match="终态未提交"):
                    await first.drive()
            turn = (await driver.sessions.list_turns(session_id))[0]
            inv = await driver.store.get_investigation_id_for_turn(turn.id)
            assert (await driver.store.list_delegations(inv))[
                0
            ].failure_code == "read_only_violation"
            assert not await driver.store.list_audit(inv)
            async with driver.claim(session_id) as new:
                result = await new.drive()
                assert await new.drive() is None
            assert result.result.payload["termination_code"] == "read_only_violation"
            audit = await driver.store.list_audit(inv)
            assert sum(event.event == "delegation.read_only_violation" for event in audit) == 1
            assert (await driver.store.get_task(inv)).used_model_calls == 2

    asyncio.run(run())


@pytest.mark.parametrize("reservation", ["model", "tool"])
def test_cancel_while_reservation_commits(tmp_path, action_session_ids, monkeypatch, reservation):
    from aiops.agent.budget import BudgetLedger

    async def run():
        release = asyncio.Event()
        reservation_written = asyncio.Event()
        spend = f"spend_{reservation}_call"
        used = f"used_{reservation}_calls"
        original = getattr(BudgetLedger, spend)

        async def hold(counter, **kwargs):
            await original(counter, **kwargs)
            reservation_written.set()
            await release.wait()

        monkeypatch.setattr(BudgetLedger, spend, hold)
        toolbox = FakeToolbox()
        responses = (
            [AIMessage(content="不应发送")] if reservation == "model" else [worker_query("x")]
        )
        async with case(tmp_path, responses=responses, toolbox=toolbox) as (driver, session_id):
            action_session_ids.append(session_id)
            await enqueue(driver, session_id, "调查")
            async with driver.claim(session_id) as main, asyncio.timeout(15):
                drive = asyncio.create_task(main.drive())
                try:
                    await reservation_written.wait()
                    turn = (await driver.sessions.list_turns(session_id))[0]
                    inv = await driver.store.get_investigation_id_for_turn(turn.id)
                    assert getattr(await driver.store.get_task(inv), used) == 0
                    drive.cancel()
                    release.set()
                    with pytest.raises(asyncio.CancelledError):
                        await drive
                    assert getattr(await driver.store.get_task(inv), used) == 1
                    assert len(driver.model.seen) == (reservation == "tool")
                    assert toolbox.requests == []
                finally:
                    release.set()
                    if not drive.done():
                        drive.cancel()
                        await asyncio.gather(drive, return_exceptions=True)

    asyncio.run(run())


def test_delegations_share_last_model_reservations(tmp_path, action_session_ids):
    async def run():
        sent = set()
        blocked = asyncio.Event()

        async def worker(objective, _messages):
            sent.add(objective)
            await blocked.wait()
            return AIMessage(content="调查结果")

        async with case(tmp_path, investigation_budget_model_calls=3) as (driver, session_id):
            action_session_ids.append(session_id)
            driver.model = RoutedModel(
                responses=[task_batch(("a", "a"), ("b", "b"), ("c", "c"))], worker=worker
            )
            await enqueue(driver, session_id, "调查")
            async with driver.claim(session_id) as main, asyncio.timeout(15):
                done = await main.drive()
            inv = done.result.payload["investigation_id"]
            assert done.exit_code == 4
            assert (await driver.store.get_task(inv)).used_model_calls == 3
            assert len(sent) <= 2
            rows = await driver.store.list_delegations(inv)
            assert sum(row.failure_code == "budget_exhausted" for row in rows) == 1
            assert all(row.status is DelegationStatus.FAILED for row in rows)

    asyncio.run(run())


def test_delegated_cache_keeps_original_observation(tmp_path, action_session_ids):
    async def run():
        async def worker(_objective, messages):
            return await read_and_finish("same", messages)

        toolbox = FakeToolbox()
        async with case(tmp_path, toolbox=toolbox) as (driver, session_id):
            action_session_ids.append(session_id)
            driver.model = RoutedModel(
                responses=[
                    task_batch(("first", "先调查")),
                    task_batch(("second", "再调查")),
                    AIMessage(content="已核对两次委派"),
                ],
                worker=worker,
            )
            await enqueue(driver, session_id, "调查")
            async with driver.claim(session_id) as main, asyncio.timeout(15):
                result = await main.drive()
            payload = result.result.payload
            inv = payload["investigation_id"]
            first, second = payload["delegations"]
            (evidence,) = await driver.store.list_observations(inv)
            assert evidence.delegation_id == first["id"]
            assert first["observation_ids"] == second["observation_ids"] == [evidence.id]
            assert len(toolbox.requests) == 1
            assert (await driver.store.get_task(inv)).used_tool_calls == 1

    asyncio.run(run())


@pytest.mark.parametrize(
    ("boundary", "expected_usage"),
    [
        ("read_after_stop", (3, 0)),
        ("read_in_fence", (3, 1)),
        ("skill_in_fence", (3, 1)),
        ("retry_in_fence", (4, 0)),
    ],
)
def test_fatal_commit_blocks_active_delegation_sends(
    tmp_path, action_session_ids, monkeypatch, boundary, expected_usage
):
    from aiops.agent.context import AgentContext
    from aiops.agent.delegation import CURRENT_RUNTIME
    from aiops.agent.skill_reader import SkillFilesystemBackend
    from aiops.agent.tool_tasks import ToolTasks

    async def run():
        ready_to_stop = asyncio.Event()
        fatal_waiting = asyncio.Event()
        release_fatal = asyncio.Event()
        active_left = asyncio.Event()
        reservations = 0
        active_attempts = 0
        toolbox = FakeToolbox()
        opened_files = []
        original_ledger = AgentContext.ledger
        original_reserve = AgentContext.commit_usage
        original_fence = AgentContext.ensure_active
        original_close = ToolTasks.close
        original_read = SkillFilesystemBackend.aread

        def is_active_child():
            execution = CURRENT_EXECUTION.get()
            return execution is not None and execution.row.objective == "active"

        @asynccontextmanager
        async def pause_fatal_ledger(ctx):
            execution = CURRENT_EXECUTION.get()
            runtime = CURRENT_RUNTIME.get()
            if (
                execution is not None
                and execution.row.objective == "fatal"
                and runtime.failing_delegation == execution.row.id
            ):
                # 暂停在获取事务之前，其他子图仍能通过正常租约检查。
                fatal_waiting.set()
                await release_fatal.wait()
            async with original_ledger(ctx) as tx:
                yield tx

        async def count_reservations(ctx, operation):
            nonlocal reservations
            result = await original_reserve(ctx, operation)
            if is_active_child():
                reservations += 1
            return result

        async def pause_last_fence(ctx):
            await original_fence(ctx)
            if is_active_child() and reservations == 2 and boundary != "read_after_stop":
                ready_to_stop.set()
                await fatal_waiting.wait()

        async def track_child_exit(tasks):
            await original_close(tasks)
            if is_active_child():
                active_left.set()

        async def track_file_open(backend, path, *args, **kwargs):
            opened_files.append(path)
            return await original_read(backend, path, *args, **kwargs)

        async def worker(objective, _messages):
            nonlocal active_attempts
            if objective == "fatal":
                await ready_to_stop.wait()
                return call("request_action", {}, "forbidden")
            active_attempts += 1
            if active_attempts > 1:
                return AIMessage(content="调查结果")
            if boundary == "retry_in_fence":
                raise TimeoutError("模拟瞬态异常")
            if boundary == "skill_in_fence":
                return call(
                    "read_file",
                    {"file_path": "/hypothesis-driven-investigation/SKILL.md"},
                    "skill-after-stop",
                )
            if boundary == "read_after_stop":
                ready_to_stop.set()
                await fatal_waiting.wait()
            return worker_query("new_query_after_stop")

        monkeypatch.setattr(AgentContext, "ledger", pause_fatal_ledger)
        monkeypatch.setattr(AgentContext, "commit_usage", count_reservations)
        monkeypatch.setattr(AgentContext, "ensure_active", pause_last_fence)
        monkeypatch.setattr(ToolTasks, "close", track_child_exit)
        monkeypatch.setattr(SkillFilesystemBackend, "aread", track_file_open)
        async with case(tmp_path, toolbox=toolbox, model_max_retries=1) as (driver, session_id):
            action_session_ids.append(session_id)
            driver.model = RoutedModel(
                responses=[task_batch(("active", "active"), ("fatal", "fatal"))], worker=worker
            )
            await enqueue(driver, session_id, "调查")
            async with driver.claim(session_id) as main, asyncio.timeout(15):
                task = asyncio.create_task(main.drive())
                try:
                    await fatal_waiting.wait()
                    await active_left.wait()
                    assert not task.done()
                    sent = [request.selector for request in toolbox.requests]
                    opened = list(opened_files)
                    attempts = active_attempts
                    release_fatal.set()
                    done = await task
                finally:
                    release_fatal.set()
                    if not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
            assert sent == []
            assert opened == []
            assert attempts == 1
            assert done.result.payload["termination_code"] == "read_only_violation"
            inv = done.result.payload["investigation_id"]
            rows = {
                row.parent_tool_call_id: row for row in await driver.store.list_delegations(inv)
            }
            assert rows["fatal"].failure_code == "read_only_violation"
            assert "request_action" in rows["fatal"].result_summary
            assert rows["active"].failure_code == "interrupted"
            assert await driver.store.list_observations(inv) == []
            usage = await driver.store.get_task(inv)
            assert (usage.used_model_calls, usage.used_tool_calls) == expected_usage

    asyncio.run(run())
