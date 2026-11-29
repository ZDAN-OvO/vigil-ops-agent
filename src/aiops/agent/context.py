"""一次 Agent 运行的固定上下文与可变进度。

工具只能从上下文中拿到固定的集群、命名空间、预算和 Store；模型不能修改这些权限。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from aiops.actions.executor import ActionExecutor
from aiops.agent.budget import BudgetLedger
from aiops.agent.session_runtime import RunScope
from aiops.contracts import Incident, TimeRange
from aiops.db import Store
from aiops.investigation.toolbox import Toolbox
from aiops.sessions.models import SessionEvent
from aiops.sessions.store import RunTransaction


@dataclass
class Progress:
    """跨工具共享的进度：新观测、假设变更、动作状态变化都算进展。"""

    activity: int = 0
    last_event: str = ""
    recovered: bool = False
    runbook_ids: list[str] = field(default_factory=list)
    action_state: dict[str, Any] = field(default_factory=dict)
    prediction: dict[str, Any] = field(default_factory=dict)
    needs_human: list[str] = field(default_factory=list)
    seen_activity: int = -1
    budget_nudged: bool = False
    ungrounded_actions: int = 0
    result_event: SessionEvent | None = None
    # 普通主工具与混合批次仍串行。
    tool_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    skill_read_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    def record(self, event: str) -> None:
        self.activity += 1
        self.last_event = event


@dataclass(frozen=True)
class AgentContext:
    store: Store
    incident: Incident
    investigation_id: str
    window: TimeRange
    budget: BudgetLedger
    toolbox: Toolbox
    executor: ActionExecutor | None
    runtime_path: Path
    max_observation_chars: int
    tool_timeout_seconds: float
    model_reserve_seconds: float
    progress: Progress
    scope: RunScope | None = None
    active_transaction: RunTransaction | None = None

    @asynccontextmanager
    async def ledger(self):
        if self.active_transaction is not None:
            yield self.active_transaction.ledger, self.active_transaction
        elif self.scope is None:
            yield self.store, None
        else:
            async with self.scope.transaction() as tx:
                yield tx.ledger, tx

    async def commit_usage[T](
        self, operation: Callable[[Store, RunTransaction | None], Awaitable[T]]
    ) -> T:
        """先锁用量再拿租约行锁，等待提交结果后才决定是否回滚内存计数。"""
        async with self.budget.lock:
            if self.scope is None:
                return await operation(self.store, None)

            async def commit() -> T:
                counts = self.budget.used_model_calls, self.budget.used_tool_calls
                try:
                    async with self.ledger() as (ledger, tx):
                        return await operation(ledger, tx)
                except BaseException:
                    self.budget.used_model_calls, self.budget.used_tool_calls = counts
                    raise

            task = asyncio.create_task(commit())
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                # 已开始提交的预扣必须知道结果。取消会阻止后续发送。
                while not task.done():
                    try:
                        await asyncio.shield(task)
                    except asyncio.CancelledError:
                        continue
                    except Exception:
                        break
                if not task.cancelled():
                    task.exception()
                raise

    async def ensure_active(self) -> None:
        if self.scope is not None:
            await self.scope.ensure_active()

    @property
    def cluster(self) -> str:
        return self.incident.cluster

    @property
    def namespace(self) -> str:
        return self.incident.namespace
