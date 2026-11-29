"""只读委派的接收、排队、回执与恢复。"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections import deque
from collections.abc import Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableLambda
from langgraph.types import Command
from loguru import logger
from psycopg import Error as DatabaseError
from pydantic import ValidationError

from aiops.agent.budget import BudgetExhausted
from aiops.agent.context import AgentContext
from aiops.agent.middleware import NoProgress, RunCancelled, cancel_requested
from aiops.agent.tool_tasks import ToolTasks
from aiops.contracts import Delegation, DelegationStatus, TerminationCode
from aiops.db import Store
from aiops.sessions.models import LeaseLost, SessionClosed
from aiops.skills import SkillSpec, detect_loaded_skills, render_signal_block

CURRENT_CONTEXT: ContextVar[AgentContext | None] = ContextVar(
    "vigil_delegation_context", default=None
)
CURRENT_DELEGATION: ContextVar[str | None] = ContextVar("vigil_current_delegation", default=None)
CURRENT_RUNTIME: ContextVar[DelegationRuntime | None] = ContextVar(
    "vigil_delegation_runtime", default=None
)
CURRENT_EXECUTION: ContextVar[DelegationExecution | None] = ContextVar(
    "vigil_delegation_execution", default=None
)


class ReadOnlyViolation(RuntimeError):
    """子 Agent 请求执行非只读工具。"""


class DelegationStopped(RuntimeError):
    """同批已停止，由委派中间件收回，等首个失败原因落账。"""


_FATAL_CODES = {
    BudgetExhausted: TerminationCode.BUDGET_EXHAUSTED,
    RunCancelled: TerminationCode.CANCELLED,
    NoProgress: TerminationCode.NO_PROGRESS,
    ReadOnlyViolation: TerminationCode.READ_ONLY_VIOLATION,
}
_FATAL = tuple(_FATAL_CODES)
_INFRASTRUCTURE = (LeaseLost, SessionClosed, DatabaseError)
_ACTIVE = {DelegationStatus.PENDING, DelegationStatus.RUNNING}
_INTERRUPTED = "委派中断。已保留观测和用量，请按需要补证。"


def delegated_call_id(delegation_id: str, call_id: str) -> str:
    return f"{delegation_id}:{call_id}"


def _fatal_exception(row: Delegation) -> Exception | None:
    for exception, code in _FATAL_CODES.items():
        if row.failure_code == code.value:
            return exception(row.result_summary)
    return None


def _tool_message(call_id: str, content: str, *, failed: bool = True) -> ToolMessage:
    return ToolMessage(
        content=content, name="task", tool_call_id=call_id, status="error" if failed else "success"
    )


@dataclass
class DelegationExecution:
    row: Delegation
    batch_id: str
    skills: list[str] = field(default_factory=list)
    model: str | None = None
    failed: bool = False
    tools: ToolTasks = field(default_factory=ToolTasks)
    tool_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def record_model(self, name: object) -> None:
        if isinstance(name, str) and name.strip():
            self.model = name.strip()


async def _finish(
    ledger: Store,
    run: DelegationExecution,
    content: str,
    *,
    failure_code: str | None = None,
    summary: str | None = None,
) -> None:
    requests = await ledger.list_tool_requests(run.row.investigation_id)
    prefix = delegated_call_id(run.row.id, "")
    references = dict.fromkeys(run.row.observation_ids)
    for request in requests:
        if request.tool_call_id.startswith(prefix):
            saved = (request.result or {}).get("tool_message")
            if isinstance(saved, str) and saved.startswith("{"):
                payload = json.loads(saved)
                if isinstance(observation_id := payload.get("observation_id"), str):
                    references[observation_id] = None
    await ledger.finish_delegation(
        run.row.id,
        status=DelegationStatus.FAILED if failure_code else DelegationStatus.SUCCEEDED,
        result_summary=summary if summary is not None else content[:2000],
        skills=run.skills,
        finished_at=datetime.now(UTC),
        model=run.model,
        failure_code=failure_code,
        tool_result=content,
        observation_ids=list(references),
    )


async def _finish_fatal(
    ctx: AgentContext, ledger: Store, run: DelegationExecution, exc: Exception
) -> None:
    code = _FATAL_CODES[type(exc)]
    detail = exc.item if isinstance(exc, BudgetExhausted) else str(exc)[:500]
    if ctx.scope is not None:
        detail = ctx.scope.project_text(detail)
    await _finish(ledger, run, "委派已终止。", failure_code=code.value, summary=detail)


async def recover_delegations(
    ctx: AgentContext, executions: dict[str, DelegationExecution] | None = None
) -> Exception | None:
    """接管或终止时用有效租约收尾遗留任务，保留已提交的回执和引用。"""
    executions = executions or {}
    async with ctx.ledger() as (ledger, _):
        rows = await ledger.list_delegations(ctx.investigation_id)
        reason = next((exc for row in rows if (exc := _fatal_exception(row))), None)
        for row in rows:
            if row.status in _ACTIVE:
                run = executions.get(row.id) or DelegationExecution(
                    row, "", skills=row.skills, model=row.model
                )
                await _finish(
                    ledger, run, _INTERRUPTED, failure_code=TerminationCode.INTERRUPTED.value
                )
    return reason


@dataclass
class DelegationBatch:
    id: str
    accepted: dict[str, Delegation | str]
    slots: dict[str, asyncio.Event]
    waiting: deque[asyncio.Event]
    results: dict[str, asyncio.Future[ToolMessage]] = field(default_factory=dict)

    def release(self) -> None:
        if self.waiting:
            self.waiting.popleft().set()


class DelegationRuntime:
    def __init__(self, maximum: int, concurrent: int) -> None:
        self.maximum = maximum
        self.concurrent = min(maximum, concurrent)
        self.work = ToolTasks()
        self.executions: dict[str, DelegationExecution] = {}
        self._batches: dict[str, asyncio.Task[DelegationBatch]] = {}
        self.failing_delegation: str | None = None

    def stop_on_failure(self, run: DelegationExecution) -> bool:
        if not self.work.stopped:
            self.work.stopped = True
            self.failing_delegation = run.row.id
        return self.failing_delegation == run.row.id

    async def batch(self, ctx, message, schema) -> DelegationBatch:
        key = repr((message.id, message.tool_calls))
        task = self._batches.get(key)
        if task is None:
            task = asyncio.create_task(self._accept(ctx, message, schema))
            self._batches[key] = task
        return await asyncio.shield(task)

    async def close(self) -> None:
        await self.work.close()
        for task in self._batches.values():
            if not task.done():
                task.cancel()
        await asyncio.gather(*self._batches.values(), return_exceptions=True)

    async def _accept(self, ctx, message, schema) -> DelegationBatch:
        calls = message.tool_calls
        parallel = all(call["name"] == "task" for call in calls)
        batch_id = sha256(repr((ctx.investigation_id, message.id, calls)).encode()).hexdigest()[:16]
        accepted = {}
        slots = {}
        async with ctx.ledger() as (ledger, _):
            remaining = self.maximum - len(await ledger.list_delegations(ctx.investigation_id))
            for call in calls:
                call_id = call.get("id")
                if call["name"] != "task" or not call_id or call_id in accepted:
                    continue
                objective = _objective(schema, call)
                if objective is None:
                    continue
                prior = await ledger.get_delegation_by_parent_call(ctx.investigation_id, call_id)
                if prior is not None:
                    accepted[call_id] = prior
                elif remaining <= 0:
                    accepted[call_id] = "本次调查的委派总额度已用完。请用已有证据继续调查。"
                else:
                    row = Delegation(
                        id=f"dlg-{uuid.uuid4().hex[:12]}",
                        investigation_id=ctx.investigation_id,
                        objective=objective,
                        parent_tool_call_id=call_id,
                        started_at=datetime.now(UTC),
                    )
                    await ledger.create_delegation(row)
                    accepted[call_id] = row
                    slots[call_id] = asyncio.Event()
                    remaining -= 1
        # 事务提交后才打开队列。混合批次由主工具锁串行执行。
        gates = list(slots.values())
        available = self.concurrent if parallel else len(gates)
        for gate in gates[:available]:
            gate.set()
        return DelegationBatch(batch_id, accepted, slots, deque(gates[available:]))


def _objective(schema, call) -> str | None:
    try:
        args = schema.model_validate(call["args"])
    except ValidationError:
        return None
    if args.subagent_type == "general-purpose":
        objective = args.description.strip()
        return objective if objective and "\x00" not in objective else None
    return None


def delegation_stopped() -> bool:
    runtime = CURRENT_RUNTIME.get()
    return runtime is not None and runtime.work.stopped


def check_delegation_active() -> None:
    if CURRENT_DELEGATION.get() is not None and delegation_stopped():
        raise DelegationStopped


class DelegationMiddleware(AgentMiddleware):
    """在工具层接管任务的接收、排队与回执，子图由 Deep Agents 调用。"""

    async def awrap_model_call(self, request, handler):
        runtime = CURRENT_RUNTIME.get()
        if runtime is not None:
            ctx = request.runtime.context
            remaining = max(
                0, runtime.maximum - len(await ctx.store.list_delegations(ctx.investigation_id))
            )
            budget = ctx.budget.remaining()
            tools = [
                tool.model_copy(
                    update={
                        "description": (
                            f"{tool.description}\n本次调查还能接收 {remaining} 个委派，"
                            f"同批最多并行 {runtime.concurrent} 个。"
                            f"主子共享用量，目前还剩 {budget['tool_calls']} 次工具调用和"
                            f" {budget['model_calls']} 次模型调用。"
                            "多个独立委派请放在同一条只包含 task 的回复中。"
                        )
                    }
                )
                if getattr(tool, "name", None) == "task"
                else tool
                for tool in request.tools
            ]
            request = request.override(tools=tools)
        return await handler(request)

    async def awrap_tool_call(self, request, handler):
        runtime = CURRENT_RUNTIME.get()
        call = request.tool_call
        if runtime is None or call["name"] != "task" or request.tool is None:
            return await handler(request)
        call_id = call.get("id")
        schema = request.tool.args_schema
        objective = _objective(schema, call)
        if not call_id or objective is None:
            return _tool_message(
                call_id or "", "委派需要调用 ID、明确目标和 general-purpose 类型。"
            )
        ctx = request.runtime.context
        message = next(m for m in reversed(request.state["messages"]) if isinstance(m, AIMessage))
        batch = await runtime.batch(ctx, message, schema)
        row = batch.accepted[call_id]
        if isinstance(row, str):
            return _tool_message(call_id, row)
        if row.objective != objective:
            return _tool_message(call_id, "委派调用 ID 已绑定其他目标。")
        if row.status not in _ACTIVE:
            return _tool_message(
                call_id,
                row.tool_result or row.result_summary,
                failed=row.status is DelegationStatus.FAILED,
            )
        if runtime.work.stopped:
            return _tool_message(call_id, _INTERRUPTED)
        if prior := batch.results.get(call_id):
            return await asyncio.shield(prior)
        receipt = asyncio.get_running_loop().create_future()
        batch.results[call_id] = receipt

        async def execute():
            await batch.slots[call_id].wait()
            if runtime.work.stopped:
                return _tool_message(call_id, _INTERRUPTED)
            run = DelegationExecution(row, batch.id)
            runtime.executions[row.id] = run
            token = CURRENT_EXECUTION.set(run)
            try:
                if await cancel_requested(ctx):
                    raise RunCancelled("任务收到取消请求")
                if runtime.work.stopped:
                    return _tool_message(call_id, _INTERRUPTED)
                result = await handler(request)
                if isinstance(result, Command):
                    result = result.update["messages"][-1]
                content = result.text if isinstance(result, ToolMessage) else str(result)
                run.failed |= isinstance(result, ToolMessage) and result.status == "error"
                async with ctx.ledger() as (ledger, _):
                    await _finish(
                        ledger, run, content, failure_code="failed" if run.failed else None
                    )
                return _tool_message(call_id, content, failed=run.failed)
            except DelegationStopped:
                # 首个致命原因落账后，仍活动的委派由共享回收收尾。
                return _tool_message(call_id, _INTERRUPTED)
            except _FATAL as exc:
                if not runtime.stop_on_failure(run):
                    return _tool_message(call_id, _INTERRUPTED)
                async with ctx.ledger() as (ledger, _):
                    await _finish_fatal(ctx, ledger, run, exc)
                raise
            except _INFRASTRUCTURE:
                if runtime.stop_on_failure(run):
                    raise
                return _tool_message(call_id, _INTERRUPTED)
            finally:
                CURRENT_EXECUTION.reset(token)
                batch.release()

        try:
            result = await runtime.work.run(execute)
            receipt.set_result(result)
            return result
        finally:
            if not receipt.done():
                receipt.cancel()


class ReadOnlyGuardMiddleware(AgentMiddleware):
    """在子图运行工具前检查整批权限，并跟踪已经启动的工具。"""

    def __init__(self, allowed: set[str]) -> None:
        super().__init__()
        self._allowed = frozenset(allowed)

    async def awrap_tool_call(self, request, handler):
        message = next(
            (
                m
                for m in reversed(getattr(request, "state", {}).get("messages", []))
                if isinstance(m, AIMessage)
            ),
            None,
        )
        calls = message.tool_calls if message and message.tool_calls else [request.tool_call]
        for call in calls:
            name = str(call.get("name") or "")
            if name not in self._allowed:
                runtime, run = CURRENT_RUNTIME.get(), CURRENT_EXECUTION.get()
                if runtime is not None and run is not None:
                    runtime.stop_on_failure(run)
                detail = f"子 Agent 调用了非只读工具：{name or 'unknown'}"
                raise ReadOnlyViolation(detail)
        ctx = request.runtime.context
        if await cancel_requested(ctx):
            raise RunCancelled("任务收到取消请求")
        await ctx.ensure_active()
        run = CURRENT_EXECUTION.get()
        if run is None:
            return await handler(request)

        async def execute():
            async with run.tool_lock:
                check_delegation_active()
                if run.tools.stopped:
                    return ToolMessage(
                        content="委派已停止。",
                        name=request.tool_call["name"],
                        tool_call_id=request.tool_call["id"],
                        status="error",
                    )
                try:
                    return await handler(request)
                except (*_FATAL, *_INFRASTRUCTURE):
                    run.tools.stopped = True
                    if runtime := CURRENT_RUNTIME.get():
                        runtime.stop_on_failure(run)
                    raise

        if run.tools.stopped:
            return await execute()
        return await run.tools.run(execute)


def build_task_runnable(
    app: Any,
    *,
    catalog: Sequence[SkillSpec],
    pinned: Sequence[SkillSpec] = (),
    recursion_limit: int = 100,
):
    async def _run(state: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
        ctx = CURRENT_CONTEXT.get()
        if ctx is None:
            raise RuntimeError("委派调查缺少主任务上下文")
        messages = list(state.get("messages", []))
        run = CURRENT_EXECUTION.get()
        legacy = run is None
        if legacy:
            row = Delegation(
                id=f"dlg-{uuid.uuid4().hex[:12]}",
                investigation_id=ctx.investigation_id,
                objective=str(messages[-1].content)[:1000] if messages else "委派调查",
                started_at=datetime.now(UTC),
            )
            run = DelegationExecution(row, row.id)
            await ctx.store.create_delegation(row)
        run.skills = [item.name for item in pinned]
        if pinned:
            messages.append(HumanMessage(content=render_signal_block(pinned).strip()))
        runtime = CURRENT_RUNTIME.get()
        async with ctx.ledger() as (ledger, _):
            if runtime is not None and runtime.work.stopped:
                raise DelegationStopped
            await ledger.mark_delegation_running(run.row.id, datetime.now(UTC))
        await ctx.ensure_active()
        if runtime is not None and runtime.work.stopped:
            raise DelegationStopped
        token = CURRENT_DELEGATION.set(run.row.id)
        execution_token = CURRENT_EXECUTION.set(run)
        logger.info(
            "委派入图 batch={} delegation={} at={}",
            run.batch_id,
            run.row.id,
            datetime.now(UTC).isoformat(),
        )
        try:
            try:
                result = await app.ainvoke(
                    {"messages": messages},
                    {**config, "recursion_limit": recursion_limit},
                    context=ctx,
                )
            except (*_FATAL, *_INFRASTRUCTURE):
                if runtime is not None:
                    runtime.stop_on_failure(run)
                raise
            finally:
                await run.tools.close()
        except _FATAL as exc:
            if legacy:
                await _finish_fatal(ctx, ctx.store, run, exc)
            raise
        except (DelegationStopped, *_INFRASTRUCTURE):
            raise
        except Exception as exc:
            logger.warning("委派调查失败：{}", exc.__class__.__name__)
            run.failed = True
            result = {"messages": [AIMessage(content="委派调查失败。已记录失败，请继续调查。")]}
        finally:
            CURRENT_EXECUTION.reset(execution_token)
            CURRENT_DELEGATION.reset(token)
            logger.info(
                "委派退图 batch={} delegation={} at={}",
                run.batch_id,
                run.row.id,
                datetime.now(UTC).isoformat(),
            )
        result_messages = list(result.get("messages", []))
        detected = detect_loaded_skills(result_messages, catalog)
        run.skills = list(dict.fromkeys([*run.skills, *(item.name for item in detected)]))
        if legacy:
            content = next(
                (
                    m.text.rstrip()
                    for m in reversed(result_messages)
                    if isinstance(m, AIMessage) and m.text.strip()
                ),
                "",
            )
            await _finish(ctx.store, run, content, failure_code="failed" if run.failed else None)
        return result

    return RunnableLambda(_run)
