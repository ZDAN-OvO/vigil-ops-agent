"""PostgreSQL 业务表：迁移与调查记录读写。

checkpoint 表由 LangGraph 官方 saver 自己管理，不与这里的迁移混用。
"""

import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Self

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from aiops.contracts import (
    ActionAttempt,
    ActionFollowup,
    ActionProposal,
    ActionTarget,
    Approval,
    AttemptOutcome,
    AttemptStatus,
    AuditEvent,
    Budget,
    BudgetUsage,
    Delegation,
    DelegationStatus,
    FollowupStatus,
    Hypothesis,
    HypothesisEvidence,
    Incident,
    Investigation,
    InvestigationStatus,
    InvestigationTask,
    Observation,
    ProposalStatus,
    RiskDecision,
    SkillUsage,
    TaskPhase,
    TimeRange,
    ToolRequest,
    ToolRequestState,
)
from aiops.knowledge import Runbook
from aiops.sessions.models import Lease, LeaseLost
from aiops.sessions.store import SessionStore

MIGRATIONS_DIR = Path(__file__).with_name("migrations")
SCHEMA_MIGRATIONS = (
    "CREATE TABLE IF NOT EXISTS schema_migrations ("
    " version text PRIMARY KEY,"
    " applied_at timestamptz NOT NULL DEFAULT now())"
)


class StoreUnavailable(RuntimeError):
    """数据库不可用时抛出，调用方不得把它当成调查结论。"""


class DuplicateProposal(RuntimeError):
    """同一目标版本已有进行中的提案。"""


class DuplicateAttempt(RuntimeError):
    """同一提案已有执行记录，不得再次写入。"""


def migration_files() -> list[Path]:
    return sorted(MIGRATIONS_DIR.glob("*.sql"))


class Store:
    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool
        self._turn_scope: tuple[Lease, str] | None = None
        self._bound_conn: psycopg.AsyncConnection | None = None

    @asynccontextmanager
    async def _connection(self) -> AsyncIterator[psycopg.AsyncConnection]:
        if self._bound_conn is not None:
            yield self._bound_conn
        else:
            async with self._pool.connection() as conn:
                yield conn

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[psycopg.AsyncConnection]:
        """供会话、告警与处置组合短事务，成功退出后提交。"""
        async with self._connection() as conn, conn.transaction():
            yield conn

    def for_turn(
        self, lease: Lease, turn_id: str, *, _conn: psycopg.AsyncConnection | None = None
    ) -> "Store":
        """复用账本接口，每次写入核对会话租约及轮次。"""
        scoped = Store(self._pool)
        scoped._turn_scope = (lease, turn_id)
        scoped._bound_conn = _conn
        return scoped

    @asynccontextmanager
    async def _ledger_connection(
        self,
        investigation_id: str | None = None,
        *,
        reference: tuple[str, str] | None = None,
    ) -> AsyncIterator[psycopg.AsyncConnection]:
        async with self.transaction() as conn:
            if self._turn_scope is not None:
                await SessionStore.require_turn(conn, *self._turn_scope)
            if reference is not None:
                table, record_id = reference
                row = await (
                    await conn.execute(
                        sql.SQL("SELECT investigation_id FROM {} WHERE id = %s").format(
                            sql.Identifier(table)
                        ),
                        (record_id,),
                    )
                ).fetchone()
                if row is None:
                    raise LookupError(f"账本记录不存在：{record_id}")
                investigation_id = row["investigation_id"]
            if investigation_id is not None:
                await self._require_investigation_scope(conn, investigation_id)
            yield conn
            if self._turn_scope is not None:
                await SessionStore.require_turn(conn, *self._turn_scope)

    async def _require_investigation_scope(
        self, conn: psycopg.AsyncConnection, investigation_id: str
    ) -> None:
        row = await (
            await conn.execute(
                "SELECT session_turn_id FROM investigations WHERE id = %s",
                (investigation_id,),
            )
        ).fetchone()
        expected = self._turn_scope[1] if self._turn_scope else None
        if (row is None and expected is not None) or (
            row is not None and row["session_turn_id"] != expected
        ):
            raise LeaseLost(investigation_id)

    def _require_main_ledger(self) -> None:
        if self._turn_scope is not None and self._turn_scope[0].side_turn_id is not None:
            raise LeaseLost("旁路不能更新动作或审批记录")

    @classmethod
    @asynccontextmanager
    async def open(cls, dsn: str) -> AsyncIterator[Self]:
        pool = AsyncConnectionPool(
            dsn,
            min_size=1,
            max_size=4,
            open=False,
            kwargs={"row_factory": dict_row},
        )
        try:
            await pool.open(wait=True, timeout=10)
        except Exception as exc:  # noqa: BLE001 - 统一转换为可识别的启动失败
            await pool.close()
            raise StoreUnavailable(f"无法连接 PostgreSQL：{exc}") from exc
        try:
            yield cls(pool)
        finally:
            await pool.close()

    async def migrate(self) -> list[str]:
        """按文件名顺序应用未执行的迁移，返回本次应用的版本。"""
        applied: list[str] = []
        async with self.transaction() as conn:
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(current_schema(), 1))"
            )
            await conn.execute(SCHEMA_MIGRATIONS)
            cursor = await conn.execute("SELECT version FROM schema_migrations")
            done = {row["version"] for row in await cursor.fetchall()}
            for path in migration_files():
                if path.stem in done:
                    continue
                async with conn.transaction():
                    await conn.execute(path.read_text(encoding="utf-8"))
                    await conn.execute(
                        "INSERT INTO schema_migrations (version) VALUES (%s)", (path.stem,)
                    )
                applied.append(path.stem)
        return applied

    async def applied_migrations(self) -> list[str]:
        async with self._pool.connection() as conn:
            cursor = await conn.execute("SELECT version FROM schema_migrations ORDER BY version")
            return [row["version"] for row in await cursor.fetchall()]

    async def save_incident(self, incident: Incident) -> None:
        async with self._ledger_connection() as conn:
            await conn.execute(
                """
                INSERT INTO incidents (
                    id, environment, cluster, namespace, service, trigger, symptoms,
                    time_start, time_end, alert_ids, alert_names, context
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    incident.id,
                    incident.environment,
                    incident.cluster,
                    incident.namespace,
                    incident.service,
                    incident.trigger,
                    incident.symptoms,
                    incident.time_range.start,
                    incident.time_range.end,
                    incident.alert_ids,
                    incident.alert_names,
                    incident.context,
                ),
            )

    async def get_incident(self, incident_id: str) -> Incident | None:
        async with self._connection() as conn:
            cursor = await conn.execute("SELECT * FROM incidents WHERE id = %s", (incident_id,))
            row = await cursor.fetchone()
        if row is None:
            return None
        return Incident(
            id=row["id"],
            environment=row["environment"],
            cluster=row["cluster"],
            namespace=row["namespace"],
            service=row["service"],
            trigger=row["trigger"],
            symptoms=row["symptoms"],
            time_range=TimeRange(start=row["time_start"], end=row["time_end"]),
            alert_ids=row["alert_ids"],
            alert_names=row.get("alert_names") or [],
            context=row["context"],
        )

    async def create_investigation(self, investigation: Investigation) -> None:
        async with self._ledger_connection() as conn:
            await conn.execute(
                """
                INSERT INTO investigations (
                    id, incident_id, parent_run_id, status, model, policy_version,
                    budget_tool_calls, budget_model_calls, budget_wall_clock_seconds,
                    budget_action_seconds, used_tool_calls, used_model_calls, conclusion,
                    termination_reason, started_at, finished_at, skills, session_turn_id
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                )
                """,
                (
                    investigation.id,
                    investigation.incident_id,
                    investigation.parent_run_id,
                    investigation.status.value,
                    investigation.model,
                    investigation.policy_version,
                    investigation.budget.max_tool_calls,
                    investigation.budget.max_model_calls,
                    investigation.budget.max_wall_clock_seconds,
                    investigation.budget.max_action_seconds,
                    investigation.usage.tool_calls,
                    investigation.usage.model_calls,
                    investigation.conclusion,
                    investigation.termination_reason,
                    investigation.started_at,
                    investigation.finished_at,
                    Jsonb([item.model_dump(mode="json") for item in investigation.skills]),
                    self._turn_scope[1] if self._turn_scope else None,
                ),
            )

    async def find_recent_incident(self, fingerprints: Sequence[str], *, since) -> Incident | None:
        """按告警指纹取最近的事件，用于基本去重。"""
        if not fingerprints:
            return None
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                """
                SELECT * FROM incidents
                 WHERE alert_ids && %s AND created_at >= %s
                 ORDER BY created_at DESC
                 LIMIT 1
                """,
                (list(fingerprints), since),
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        return Incident(
            id=row["id"],
            environment=row["environment"],
            cluster=row["cluster"],
            namespace=row["namespace"],
            service=row["service"],
            trigger=row["trigger"],
            symptoms=row["symptoms"],
            time_range=TimeRange(start=row["time_start"], end=row["time_end"]),
            alert_ids=row["alert_ids"],
            context=row["context"],
        )

    async def get_incident_created_at(self, incident_id: str) -> datetime | None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT created_at FROM incidents WHERE id = %s", (incident_id,)
            )
            row = await cursor.fetchone()
        return row["created_at"] if row else None

    async def list_incident_receipts(self, fingerprint: str) -> list[datetime]:
        """同一告警指纹的全部事件接收时间，与 webhook 去重使用 created_at。"""
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                """
                SELECT created_at FROM incidents
                 WHERE %s = ANY (alert_ids)
                 ORDER BY created_at
                """,
                (fingerprint,),
            )
            rows = await cursor.fetchall()
        return [row["created_at"] for row in rows]

    async def list_incidents(self, limit: int = 20) -> list[Incident]:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT * FROM incidents ORDER BY created_at DESC, id LIMIT %s", (limit,)
            )
            rows = await cursor.fetchall()
        return [
            Incident(
                id=row["id"],
                environment=row["environment"],
                cluster=row["cluster"],
                namespace=row["namespace"],
                service=row["service"],
                trigger=row["trigger"],
                symptoms=row["symptoms"],
                time_range=TimeRange(start=row["time_start"], end=row["time_end"]),
                alert_ids=row["alert_ids"],
                context=row["context"],
            )
            for row in rows
        ]

    async def list_investigations(self, incident_id: str) -> list[Investigation]:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT * FROM investigations WHERE incident_id = %s ORDER BY started_at, id",
                (incident_id,),
            )
            rows = await cursor.fetchall()
        return [
            Investigation(
                id=row["id"],
                incident_id=row["incident_id"],
                parent_run_id=row["parent_run_id"],
                status=InvestigationStatus(row["status"]),
                model=row["model"],
                policy_version=row["policy_version"],
                budget=Budget(
                    max_tool_calls=row["budget_tool_calls"],
                    max_model_calls=row["budget_model_calls"],
                    max_wall_clock_seconds=row["budget_wall_clock_seconds"],
                    max_action_seconds=row["budget_action_seconds"],
                ),
                usage=BudgetUsage(
                    tool_calls=row["used_tool_calls"],
                    model_calls=row["used_model_calls"],
                ),
                skills=[SkillUsage.model_validate(item) for item in (row.get("skills") or [])],
                conclusion=row["conclusion"],
                termination_reason=row["termination_reason"],
                started_at=row["started_at"],
                finished_at=row["finished_at"],
            )
            for row in rows
        ]

    async def mark_investigation_running(self, investigation_id: str, started_at) -> None:
        async with self._ledger_connection(investigation_id) as conn:
            cursor = await conn.execute(
                "UPDATE investigations SET status = 'running', started_at = %s WHERE id = %s",
                (started_at, investigation_id),
            )
            if cursor.rowcount != 1:
                raise LookupError(f"调查不存在：{investigation_id}")

    async def get_investigation_id_for_turn(self, turn_id: str) -> str | None:
        async with self._connection() as conn:
            row = await (
                await conn.execute(
                    "SELECT id FROM investigations WHERE session_turn_id = %s", (turn_id,)
                )
            ).fetchone()
            return row["id"] if row else None

    async def get_investigation(self, investigation_id: str) -> Investigation | None:
        async with self._connection() as conn:
            cursor = await conn.execute(
                "SELECT * FROM investigations WHERE id = %s", (investigation_id,)
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        return Investigation(
            id=row["id"],
            incident_id=row["incident_id"],
            parent_run_id=row["parent_run_id"],
            status=InvestigationStatus(row["status"]),
            model=row["model"],
            policy_version=row["policy_version"],
            budget=Budget(
                max_tool_calls=row["budget_tool_calls"],
                max_model_calls=row["budget_model_calls"],
                max_wall_clock_seconds=row["budget_wall_clock_seconds"],
                max_action_seconds=row["budget_action_seconds"],
            ),
            usage=BudgetUsage(
                tool_calls=row["used_tool_calls"],
                model_calls=row["used_model_calls"],
            ),
            skills=[SkillUsage.model_validate(item) for item in (row.get("skills") or [])],
            conclusion=row["conclusion"],
            termination_reason=row["termination_reason"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
        )

    async def set_investigation_status(
        self,
        investigation_id: str,
        status: InvestigationStatus,
        *,
        conclusion: str | None = None,
        termination_reason: str | None = None,
        finished_at=None,
    ) -> None:
        """写入终止语义；不合法组合直接拒绝，避免把中断伪装成结论。"""
        if status is InvestigationStatus.COMPLETED and not conclusion:
            raise ValueError("completed 必须给出根因候选")
        if status.terminal and finished_at is None:
            raise ValueError("终止状态必须记录结束时间")
        async with self._ledger_connection(investigation_id) as conn:
            cursor = await conn.execute(
                """
                UPDATE investigations
                   SET status = %s, conclusion = %s, termination_reason = %s, finished_at = %s
                 WHERE id = %s
                """,
                (status.value, conclusion, termination_reason, finished_at, investigation_id),
            )
            if cursor.rowcount != 1:
                raise LookupError(f"调查不存在：{investigation_id}")

    async def add_usage(self, investigation_id: str, *, tool_calls: int = 0, model_calls: int = 0):
        async with self._ledger_connection(investigation_id) as conn:
            cursor = await conn.execute(
                """
                UPDATE investigations
                   SET used_tool_calls = used_tool_calls + %s,
                       used_model_calls = used_model_calls + %s
                 WHERE id = %s
                """,
                (tool_calls, model_calls, investigation_id),
            )
            if cursor.rowcount != 1:
                raise LookupError(f"调查不存在：{investigation_id}")

    async def save_hypothesis(self, hypothesis: Hypothesis) -> None:
        async with self._ledger_connection(hypothesis.investigation_id) as conn:
            await conn.execute(
                """
                INSERT INTO hypotheses (
                    id, investigation_id, parent_id, statement,
                    origin, status, update_reason
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    hypothesis.id,
                    hypothesis.investigation_id,
                    hypothesis.parent_id,
                    hypothesis.statement,
                    hypothesis.origin,
                    hypothesis.status.value,
                    hypothesis.update_reason,
                ),
            )

    async def get_hypothesis(self, hypothesis_id: str) -> Hypothesis | None:
        async with self._connection() as conn:
            cursor = await conn.execute("SELECT * FROM hypotheses WHERE id = %s", (hypothesis_id,))
            row = await cursor.fetchone()
        return _hypothesis_from_row(row) if row else None

    async def update_hypothesis(
        self,
        hypothesis_id: str,
        *,
        statement: str,
        status: str,
        update_reason: str,
        parent_id: str | None = None,
        update_parent: bool = False,
    ) -> Hypothesis:
        """改假设内容或状态；不保留修订历史，变更理由写在 update_reason。"""
        async with self._ledger_connection(reference=("hypotheses", hypothesis_id)) as conn:
            cursor = await conn.execute(
                """
                UPDATE hypotheses
                   SET statement = %s,
                       status = %s,
                       update_reason = %s,
                       parent_id = CASE WHEN %s THEN %s ELSE parent_id END
                 WHERE id = %s
             RETURNING *
                """,
                (
                    statement,
                    status,
                    update_reason,
                    update_parent,
                    parent_id,
                    hypothesis_id,
                ),
            )
            row = await cursor.fetchone()
            if row is None:
                raise LookupError(f"假设不存在：{hypothesis_id}")
        return _hypothesis_from_row(row)

    async def list_hypotheses(self, investigation_id: str) -> list[Hypothesis]:
        async with self._connection() as conn:
            cursor = await conn.execute(
                "SELECT * FROM hypotheses WHERE investigation_id = %s ORDER BY created_at, id",
                (investigation_id,),
            )
            rows = await cursor.fetchall()
        return [_hypothesis_from_row(row) for row in rows]

    async def set_hypothesis_status(self, hypothesis_id: str, status: str) -> None:
        async with self._ledger_connection(reference=("hypotheses", hypothesis_id)) as conn:
            cursor = await conn.execute(
                "UPDATE hypotheses SET status = %s WHERE id = %s", (status, hypothesis_id)
            )
            if cursor.rowcount != 1:
                raise LookupError(f"假设不存在：{hypothesis_id}")

    async def upsert_runbook(self, runbook: Runbook) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                """
                INSERT INTO runbooks (
                    id, version, title, summary, applies_to, symptoms, steps, source, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now())
                ON CONFLICT (id) DO UPDATE SET
                    version = EXCLUDED.version,
                    title = EXCLUDED.title,
                    summary = EXCLUDED.summary,
                    applies_to = EXCLUDED.applies_to,
                    symptoms = EXCLUDED.symptoms,
                    steps = EXCLUDED.steps,
                    source = EXCLUDED.source,
                    updated_at = now()
                """,
                (
                    runbook.id,
                    runbook.version,
                    runbook.title,
                    runbook.summary,
                    list(runbook.applies_to),
                    list(runbook.symptoms),
                    Jsonb(list(runbook.steps)),
                    runbook.source,
                ),
            )

    async def list_runbooks(
        self, *, service: str | None = None, query: str | None = None, limit: int = 3
    ) -> list[Runbook]:
        clauses = ["(applies_to = '{}' OR %s = ANY(applies_to))"] if service else []
        params: list[object] = [service] if service else []
        if query:
            clauses.append(
                "(title ILIKE %s OR summary ILIKE %s OR array_to_string(symptoms, ' ') ILIKE %s)"
            )
            like = f"%{query}%"
            params.extend([like, like, like])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                f"SELECT * FROM runbooks {where} ORDER BY id LIMIT %s", tuple(params)
            )
            rows = await cursor.fetchall()
        return [self._runbook(row) for row in rows]

    async def get_runbook(self, runbook_id: str) -> Runbook | None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute("SELECT * FROM runbooks WHERE id = %s", (runbook_id,))
            row = await cursor.fetchone()
        return self._runbook(row) if row else None

    @staticmethod
    def _runbook(row) -> Runbook:
        return Runbook(
            id=row["id"],
            version=row["version"],
            title=row["title"],
            summary=row["summary"],
            applies_to=tuple(row["applies_to"] or ()),
            symptoms=tuple(row["symptoms"] or ()),
            steps=tuple(row["steps"] or ()),
            source=row["source"],
        )

    async def append_audit(self, events: Sequence[AuditEvent]) -> None:
        async with self._ledger_connection() as conn:
            for event in events:
                await self._require_investigation_scope(conn, event.correlation_id)
                await conn.execute(
                    """
                    INSERT INTO audit_events (
                        id, correlation_id, actor, event, occurred_at, payload
                    ) VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    (
                        event.id,
                        event.correlation_id,
                        event.actor,
                        event.event,
                        event.occurred_at,
                        Jsonb(event.payload),
                    ),
                )

    async def list_audit(self, correlation_id: str) -> list[AuditEvent]:
        async with self._connection() as conn:
            cursor = await conn.execute(
                "SELECT * FROM audit_events WHERE correlation_id = %s ORDER BY occurred_at, id",
                (correlation_id,),
            )
            rows = await cursor.fetchall()
        return [AuditEvent(**row) for row in rows]

    async def count_proposals_by_disposition(self, disposition: str) -> int:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT count(*) FROM action_proposals WHERE risk_disposition = %s", (disposition,)
            )
            row = await cursor.fetchone()
        return int(next(iter(row.values())))

    async def save_proposal(self, proposal: ActionProposal, decision: RiskDecision) -> None:
        async with self._pool.connection() as conn:
            await self._insert_proposal(conn, proposal, decision)

    async def save_proposal_with_approval(
        self, proposal: ActionProposal, decision: RiskDecision, approval: Approval
    ) -> None:
        """自动允许时提案与策略授权同一事务写入，崩溃后不留下没有授权的 approved。"""
        async with self._pool.connection() as conn:
            async with conn.transaction():
                await self._insert_proposal(conn, proposal, decision)
                await self._insert_approval(conn, approval)

    async def _insert_proposal(
        self, conn: psycopg.AsyncConnection, proposal: ActionProposal, decision: RiskDecision
    ) -> None:
        try:
            await conn.execute(
                """
                INSERT INTO action_proposals (
                    id, investigation_id, origin, kind, cluster, namespace, target_kind,
                    target_name, target_uid, target_resource_version, parameters,
                    evidence_ids, idempotency_key, reason, status, risk_disposition,
                    risk_reasons, policy_version, created_at, purpose, hypothesis_id,
                    prediction, observation_conditions, observation_window_seconds
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s
                )
                """,
                (
                    proposal.id,
                    proposal.investigation_id,
                    proposal.origin.value,
                    proposal.kind.value,
                    proposal.target.cluster,
                    proposal.target.namespace,
                    proposal.target.kind,
                    proposal.target.name,
                    proposal.target.uid,
                    proposal.target.resource_version,
                    Jsonb(proposal.parameters),
                    proposal.evidence_ids,
                    proposal.idempotency_key,
                    proposal.reason,
                    proposal.status.value,
                    decision.disposition.value,
                    decision.reasons,
                    decision.policy_version,
                    proposal.created_at,
                    proposal.purpose.value,
                    proposal.hypothesis_id,
                    proposal.prediction,
                    Jsonb(proposal.observation_conditions),
                    proposal.observation_window_seconds,
                ),
            )
            if proposal.session_id is not None or proposal.session_turn_id is not None:
                await conn.execute(
                    "UPDATE action_proposals SET session_id = %s, session_turn_id = %s "
                    "WHERE id = %s",
                    (proposal.session_id, proposal.session_turn_id, proposal.id),
                )
        except psycopg.errors.UniqueViolation as exc:
            raise DuplicateProposal("同一目标版本已有进行中的提案") from exc

    async def latest_proposal_blocks_auto(
        self,
        cluster: str,
        namespace: str,
        workload: str,
        replica_set: str = "",
        *,
        exclude_proposal: str = "",
    ) -> bool:
        """同一集群、同一工作负载最近一次动作为未成功结束时，后续不再自动执行。

        只看已经执行过或仍持有授权的提案：待审批、策略拒绝、人工拒绝和过期都不
        解除停止状态。已授权未执行、执行中、失败和未知都阻断，只有成功或没有记录
        才放行。工作负载用 Deployment UID 关联；历史提案没有该字段时退回
        ReplicaSet 名称或目标 UID（旧的 rollout_undo 只记 target_uid）。
        """
        if not workload and not replica_set:
            return False
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                """
                SELECT status
                  FROM action_proposals
                 WHERE cluster = %s
                   AND namespace = %s
                   AND status NOT IN ('pending_approval', 'denied', 'rejected', 'expired', 'voided')
                   AND (
                        parameters->>'workload' = %s
                        OR (
                            NOT (parameters ? 'workload')
                            AND (
                                parameters->>'replica_set' = %s
                                OR target_uid = %s
                            )
                        )
                   )
                   AND id != %s
                 ORDER BY created_at DESC, id DESC
                 LIMIT 1
                """,
                (cluster, namespace, workload, replica_set, workload, exclude_proposal),
            )
            row = await cursor.fetchone()
        return bool(row and row["status"] in ("approved", "executing", "failed", "unknown"))

    async def get_proposal_disposition(self, proposal_id: str) -> str | None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT risk_disposition FROM action_proposals WHERE id = %s", (proposal_id,)
            )
            row = await cursor.fetchone()
        return str(row["risk_disposition"]) if row else None

    async def get_proposal(self, proposal_id: str) -> ActionProposal | None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT * FROM action_proposals WHERE id = %s", (proposal_id,)
            )
            row = await cursor.fetchone()
        return _proposal_from_row(row) if row else None

    async def list_proposals_for_investigation(self, investigation_id: str) -> list[ActionProposal]:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                """
                SELECT * FROM action_proposals
                 WHERE investigation_id = %s
                 ORDER BY created_at, id
                """,
                (investigation_id,),
            )
            rows = await cursor.fetchall()
        return [_proposal_from_row(row) for row in rows]

    async def list_proposals(
        self, *, status: ProposalStatus | None = None, limit: int = 50
    ) -> list[ActionProposal]:
        async with self._pool.connection() as conn:
            if status is None:
                cursor = await conn.execute(
                    "SELECT * FROM action_proposals ORDER BY created_at DESC, id LIMIT %s",
                    (limit,),
                )
            else:
                cursor = await conn.execute(
                    """
                    SELECT * FROM action_proposals
                     WHERE status = %s ORDER BY created_at DESC, id LIMIT %s
                    """,
                    (status.value, limit),
                )
            rows = await cursor.fetchall()
        return [_proposal_from_row(row) for row in rows]

    async def set_proposal_status(self, proposal_id: str, status: ProposalStatus) -> None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                "UPDATE action_proposals SET status = %s WHERE id = %s",
                (status.value, proposal_id),
            )
            if cursor.rowcount != 1:
                raise LookupError(f"提案不存在：{proposal_id}")

    async def transition_proposal(
        self, proposal_id: str, *, expected: ProposalStatus, target: ProposalStatus
    ) -> bool:
        """仅当当前状态为 expected 时迁移；返回是否抢到这次迁移。"""
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                "UPDATE action_proposals SET status = %s WHERE id = %s AND status = %s",
                (target.value, proposal_id, expected.value),
            )
            return cursor.rowcount == 1

    async def save_approval(self, approval: Approval) -> None:
        async with self._pool.connection() as conn:
            await self._insert_approval(conn, approval)

    async def _insert_approval(self, conn: psycopg.AsyncConnection, approval: Approval) -> None:
        await conn.execute(
            """
            INSERT INTO approvals (
                id, proposal_id, proposal_hash, actor, decision, reason,
                decided_at, expires_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                approval.id,
                approval.proposal_id,
                approval.proposal_hash,
                approval.actor,
                approval.decision.value,
                approval.reason,
                approval.decided_at,
                approval.expires_at,
            ),
        )

    async def get_approval(self, proposal_id: str) -> Approval | None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT * FROM approvals WHERE proposal_id = %s ORDER BY decided_at DESC LIMIT 1",
                (proposal_id,),
            )
            row = await cursor.fetchone()
        return _approval_from_row(row) if row else None

    @staticmethod
    async def _insert_attempt(conn: psycopg.AsyncConnection, attempt: ActionAttempt) -> None:
        await conn.execute(
            """
            INSERT INTO action_attempts (
                id, proposal_id, status, idempotency_key, snapshot, request,
                result, verification, started_at, finished_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                attempt.id,
                attempt.proposal_id,
                attempt.status.value,
                attempt.idempotency_key,
                Jsonb(attempt.snapshot),
                Jsonb(attempt.request),
                Jsonb(attempt.result) if attempt.result is not None else None,
                Jsonb(attempt.verification) if attempt.verification is not None else None,
                attempt.started_at,
                attempt.finished_at,
            ),
        )

    async def save_attempt(self, attempt: ActionAttempt) -> None:
        try:
            async with self.transaction() as conn:
                await self._insert_attempt(conn, attempt)
        except psycopg.errors.UniqueViolation as exc:
            raise DuplicateAttempt("该提案已有执行记录") from exc

    async def update_attempt(
        self,
        attempt_id: str,
        *,
        status: AttemptStatus,
        result: dict | None = None,
        verification: dict | None = None,
        finished_at=None,
    ) -> None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                """
                UPDATE action_attempts
                   SET status = %s,
                       result = COALESCE(%s, result),
                       verification = COALESCE(%s, verification),
                       finished_at = COALESCE(%s, finished_at)
                 WHERE id = %s
                """,
                (
                    status.value,
                    Jsonb(result) if result is not None else None,
                    Jsonb(verification) if verification is not None else None,
                    finished_at,
                    attempt_id,
                ),
            )
            if cursor.rowcount != 1:
                raise LookupError(f"执行记录不存在：{attempt_id}")

    async def finish_attempt(
        self,
        attempt_id: str,
        *,
        proposal_id: str,
        proposal_status: ProposalStatus,
        status: AttemptStatus,
        result: dict | None,
        verification: dict | None,
        finished_at,
        followup: ActionFollowup | None = None,
    ) -> None:
        """执行记录、提案状态和待办同一事务落库，避免只写一半。"""
        async with self._pool.connection() as conn:
            async with conn.transaction():
                cursor = await conn.execute(
                    """
                    UPDATE action_attempts
                       SET status = %s,
                           result = COALESCE(%s, result),
                           verification = COALESCE(%s, verification),
                           finished_at = COALESCE(%s, finished_at)
                     WHERE id = %s
                    """,
                    (
                        status.value,
                        Jsonb(result) if result is not None else None,
                        Jsonb(verification) if verification is not None else None,
                        finished_at,
                        attempt_id,
                    ),
                )
                if cursor.rowcount != 1:
                    raise LookupError(f"执行记录不存在：{attempt_id}")
                await conn.execute(
                    "UPDATE action_proposals SET status = %s WHERE id = %s",
                    (proposal_status.value, proposal_id),
                )
                if followup is not None:
                    await self._insert_followup(conn, followup)

    async def _insert_followup(
        self, conn: psycopg.AsyncConnection, followup: ActionFollowup
    ) -> None:
        await conn.execute(
            """
            INSERT INTO action_followups (
                id, proposal_id, attempt_id, cluster, namespace, target_kind,
                target_name, outcome, reason, evidence, status, created_at,
                resolved_at, resolved_by, resolution
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                followup.id,
                followup.proposal_id,
                followup.attempt_id,
                followup.cluster,
                followup.namespace,
                followup.target_kind,
                followup.target_name,
                followup.outcome.value,
                followup.reason,
                Jsonb(followup.evidence),
                followup.status.value,
                followup.created_at,
                followup.resolved_at,
                followup.resolved_by,
                followup.resolution,
            ),
        )

    async def list_followups(
        self,
        *,
        status: FollowupStatus | None = None,
        proposal_id: str | None = None,
        limit: int = 50,
    ) -> list[ActionFollowup]:
        clauses = []
        values: list[object] = []
        if status is not None:
            clauses.append("status = %s")
            values.append(status.value)
        if proposal_id is not None:
            clauses.append("proposal_id = %s")
            values.append(proposal_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        values.append(limit)
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                f"""
                SELECT * FROM action_followups {where}
                 ORDER BY created_at DESC, id DESC LIMIT %s
                """,
                tuple(values),
            )
            rows = await cursor.fetchall()
        return [_followup_from_row(row) for row in rows]

    async def get_followup_by_attempt(self, attempt_id: str) -> ActionFollowup | None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT * FROM action_followups WHERE attempt_id = %s", (attempt_id,)
            )
            row = await cursor.fetchone()
        return _followup_from_row(row) if row else None

    async def count_proposals_for_investigation(self, investigation_id: str) -> int:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT count(*) AS total FROM action_proposals WHERE investigation_id = %s",
                (investigation_id,),
            )
            row = await cursor.fetchone()
        return int(row["total"]) if row else 0

    async def count_approvals(self, proposal_id: str) -> int:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT count(*) AS total FROM approvals WHERE proposal_id = %s",
                (proposal_id,),
            )
            row = await cursor.fetchone()
        return int(row["total"]) if row else 0

    async def get_followup(self, followup_id: str) -> ActionFollowup | None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT * FROM action_followups WHERE id = %s", (followup_id,)
            )
            row = await cursor.fetchone()
        return _followup_from_row(row) if row else None

    async def resolve_followup(
        self, followup_id: str, *, actor: str, note: str
    ) -> ActionFollowup | None:
        if not actor.strip() or not note.strip():
            raise ValueError("解决待办必须记录操作者与说明")
        async with self._pool.connection() as conn:
            async with conn.transaction():
                cursor = await conn.execute(
                    """
                    UPDATE action_followups
                       SET status = %s, resolved_at = %s, resolved_by = %s, resolution = %s
                     WHERE id = %s AND status = %s AND NOT EXISTS (
                         SELECT 1 FROM action_attempts a
                         WHERE a.id = action_followups.attempt_id AND a.status = 'unknown'
                     )
                    """,
                    (
                        FollowupStatus.RESOLVED.value,
                        datetime.now(UTC),
                        actor,
                        note,
                        followup_id,
                        FollowupStatus.OPEN.value,
                    ),
                )
                if cursor.rowcount != 1:
                    return None
                cursor = await conn.execute(
                    "SELECT * FROM action_followups WHERE id = %s", (followup_id,)
                )
                row = await cursor.fetchone()
                if row is None:
                    return None
                await conn.execute(
                    """
                    INSERT INTO audit_events (
                        id, correlation_id, actor, event, occurred_at, payload
                    ) VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    (
                        f"audit-{uuid.uuid4().hex[:12]}",
                        row["proposal_id"],
                        actor,
                        "action.followup_resolved",
                        datetime.now(UTC),
                        Jsonb({"followup_id": followup_id, "note": note}),
                    ),
                )
        return _followup_from_row(row)

    async def get_attempt(self, proposal_id: str) -> ActionAttempt | None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT * FROM action_attempts WHERE proposal_id = %s", (proposal_id,)
            )
            row = await cursor.fetchone()
        return _attempt_from_row(row) if row else None

    async def acquire_lock(self, key: str, proposal_id: str) -> bool:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                """
                INSERT INTO action_locks (target_key, proposal_id) VALUES (%s, %s)
                ON CONFLICT (target_key) DO NOTHING
                """,
                (key, proposal_id),
            )
            return cursor.rowcount == 1

    async def release_lock(self, key: str, proposal_id: str) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                "DELETE FROM action_locks WHERE target_key = %s AND proposal_id = %s",
                (key, proposal_id),
            )

    async def target_is_locked(self, key: str) -> bool:
        async with self._pool.connection() as conn:
            cursor = await conn.execute("SELECT 1 FROM action_locks WHERE target_key = %s", (key,))
            return await cursor.fetchone() is not None

    # ---- 任务运行记录：阶段、预算用量、暂停与租约 ----

    async def create_task(self, task: InvestigationTask) -> bool:
        """新建任务记录；已存在时返回 False，不覆写历史用量。"""
        async with self._ledger_connection(task.investigation_id) as conn:
            cursor = await conn.execute(
                """
                INSERT INTO investigation_tasks (
                    investigation_id, phase, runtime_version, calendar_started_at,
                    used_model_calls, used_tool_calls, investigation_seconds, action_seconds
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (investigation_id) DO NOTHING
                """,
                (
                    task.investigation_id,
                    task.phase.value,
                    task.runtime_version,
                    task.calendar_started_at,
                    task.used_model_calls,
                    task.used_tool_calls,
                    task.investigation_seconds,
                    task.action_seconds,
                ),
            )
            return cursor.rowcount == 1

    async def get_task(self, investigation_id: str) -> InvestigationTask | None:
        async with self._connection() as conn:
            cursor = await conn.execute(
                "SELECT * FROM investigation_tasks WHERE investigation_id = %s",
                (investigation_id,),
            )
            row = await cursor.fetchone()
        return _task_from_row(row) if row else None

    async def acquire_task_lease(
        self, investigation_id: str, owner: str, *, seconds: int = 120
    ) -> bool:
        """取得任务租约：同一调查同时只允许一个驱动者。"""
        if self._turn_scope is not None:
            raise LeaseLost("会话轮次使用会话租约")
        async with self._ledger_connection(investigation_id) as conn:
            cursor = await conn.execute(
                """
                UPDATE investigation_tasks
                   SET lease_owner = %s,
                       lease_expires_at = now() + make_interval(secs => %s),
                       updated_at = now()
                 WHERE investigation_id = %s
                   AND (
                        lease_owner IS NULL
                        OR lease_expires_at IS NULL
                        OR lease_expires_at < now()
                        OR lease_owner = %s
                   )
                """,
                (owner, seconds, investigation_id, owner),
            )
            return cursor.rowcount == 1

    async def release_task_lease(self, investigation_id: str, owner: str) -> None:
        if self._turn_scope is not None:
            raise LeaseLost("会话轮次使用会话租约")
        async with self._ledger_connection(investigation_id) as conn:
            await conn.execute(
                """
                UPDATE investigation_tasks
                   SET lease_owner = NULL, lease_expires_at = NULL, updated_at = now()
                 WHERE investigation_id = %s AND lease_owner = %s
                """,
                (investigation_id, owner),
            )

    async def update_task_usage(
        self,
        investigation_id: str,
        *,
        used_model_calls: int,
        used_tool_calls: int,
        investigation_seconds: float,
        action_seconds: float,
        no_progress_rounds: int | None = None,
    ) -> None:
        """写入绝对用量；分阶段秒数由运行时累计后整体落库。"""
        async with self._ledger_connection(investigation_id) as conn:
            cursor = await conn.execute(
                """
                UPDATE investigation_tasks
                   SET used_model_calls = %s,
                       used_tool_calls = %s,
                       investigation_seconds = %s,
                       action_seconds = %s,
                       no_progress_rounds = COALESCE(%s, no_progress_rounds),
                       updated_at = now()
                 WHERE investigation_id = %s
                """,
                (
                    used_model_calls,
                    used_tool_calls,
                    investigation_seconds,
                    action_seconds,
                    no_progress_rounds,
                    investigation_id,
                ),
            )
            if cursor.rowcount != 1:
                raise LookupError(f"任务不存在：{investigation_id}")

    async def set_task_waiting(self, investigation_id: str, *, proposal_id: str) -> None:
        self._require_main_ledger()
        async with self._ledger_connection(investigation_id) as conn:
            cursor = await conn.execute(
                """
                UPDATE investigation_tasks
                   SET phase = 'waiting_approval',
                       proposal_id = %s,
                       paused_at = now(),
                       lease_owner = NULL,
                       lease_expires_at = NULL,
                       updated_at = now()
                 WHERE investigation_id = %s AND phase <> 'terminal'
                """,
                (proposal_id, investigation_id),
            )
            if cursor.rowcount != 1:
                raise LookupError(f"任务不存在或已结束：{investigation_id}")

    async def resume_task(self, investigation_id: str) -> None:
        async with self._ledger_connection(investigation_id) as conn:
            cursor = await conn.execute(
                """
                UPDATE investigation_tasks
                   SET phase = 'running', paused_at = NULL, updated_at = now()
                 WHERE investigation_id = %s AND phase = 'waiting_approval'
                """,
                (investigation_id,),
            )
            if cursor.rowcount != 1:
                raise LookupError(f"任务不在等待审批：{investigation_id}")

    async def finish_task(
        self,
        investigation_id: str,
        *,
        outcome,
        termination_code: str,
        finished_at,
        recovered_at=None,
        proposal_id: str | None = None,
    ) -> None:
        if proposal_id is not None:
            self._require_main_ledger()
        async with self._ledger_connection(investigation_id) as conn:
            cursor = await conn.execute(
                """
                UPDATE investigation_tasks
                   SET phase = 'terminal',
                       outcome = %s,
                       termination_code = %s,
                       finished_at = %s,
                       recovered_at = COALESCE(recovered_at, %s),
                       proposal_id = COALESCE(%s, proposal_id),
                       lease_owner = NULL,
                       lease_expires_at = NULL,
                       updated_at = now()
                 WHERE investigation_id = %s
                """,
                (
                    outcome.value if hasattr(outcome, "value") else outcome,
                    termination_code,
                    finished_at,
                    recovered_at,
                    proposal_id,
                    investigation_id,
                ),
            )
            if cursor.rowcount != 1:
                raise LookupError(f"任务不存在：{investigation_id}")

    async def record_recovery(self, investigation_id: str, *, at) -> None:
        async with self._ledger_connection(investigation_id) as conn:
            await conn.execute(
                """
                UPDATE investigation_tasks
                   SET recovered_at = COALESCE(recovered_at, %s), updated_at = now()
                 WHERE investigation_id = %s
                """,
                (at, investigation_id),
            )

    async def request_cancel(self, investigation_id: str, *, at) -> bool:
        async with self._ledger_connection(investigation_id) as conn:
            cursor = await conn.execute(
                """
                UPDATE investigation_tasks
                   SET cancel_requested_at = COALESCE(cancel_requested_at, %s), updated_at = now()
                 WHERE investigation_id = %s AND phase <> 'terminal'
                """,
                (at, investigation_id),
            )
            return cursor.rowcount == 1

    async def task_has_write_intent(self, investigation_id: str) -> bool:
        """是否存在已发出或结果未知的写意图；用于中断后禁止接管重放。"""
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                """
                SELECT 1
                  FROM action_attempts a
                  JOIN action_proposals p ON p.id = a.proposal_id
                 WHERE p.investigation_id = %s
                   AND a.status IN ('intent', 'executing', 'unknown')
                 LIMIT 1
                """,
                (investigation_id,),
            )
            return await cursor.fetchone() is not None

    # ---- 观测与假设—证据关系 ----

    async def save_observation(self, observation: Observation) -> None:
        async with self._ledger_connection(observation.investigation_id) as conn:
            await conn.execute(
                """
                INSERT INTO observations (
                    id, investigation_id, tool_call_id, source, independence_key,
                    summary, raw_ref, status, truncated, delegation_id, time_start, time_end
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (investigation_id, tool_call_id) DO NOTHING
                """,
                (
                    observation.id,
                    observation.investigation_id,
                    observation.tool_call_id,
                    observation.source,
                    observation.independence_key,
                    observation.summary,
                    observation.raw_ref,
                    observation.status.value,
                    observation.truncated,
                    observation.delegation_id,
                    observation.time_range.start,
                    observation.time_range.end,
                ),
            )

    async def get_observation(self, observation_id: str) -> Observation | None:
        async with self._connection() as conn:
            cursor = await conn.execute(
                "SELECT * FROM observations WHERE id = %s", (observation_id,)
            )
            row = await cursor.fetchone()
        return _observation_from_row(row) if row else None

    async def get_observation_by_tool_call(
        self, investigation_id: str, tool_call_id: str
    ) -> Observation | None:
        async with self._connection() as conn:
            cursor = await conn.execute(
                """
                SELECT * FROM observations
                 WHERE investigation_id = %s AND tool_call_id = %s
                """,
                (investigation_id, tool_call_id),
            )
            row = await cursor.fetchone()
        return _observation_from_row(row) if row else None

    async def list_observations(self, investigation_id: str) -> list[Observation]:
        async with self._connection() as conn:
            cursor = await conn.execute(
                """
                SELECT * FROM observations
                 WHERE investigation_id = %s ORDER BY created_at, id
                """,
                (investigation_id,),
            )
            rows = await cursor.fetchall()
        return [_observation_from_row(row) for row in rows]

    async def upsert_hypothesis_evidence(self, link: HypothesisEvidence) -> str | None:
        """同一（假设，观测）只保留一条关系，重复标注按最新判断更新。"""
        async with self._ledger_connection(link.investigation_id) as conn:
            if self._turn_scope is not None:
                refs = await (
                    await conn.execute(
                        """
                        SELECT 1 FROM hypotheses h JOIN observations o
                          ON h.investigation_id = o.investigation_id
                        WHERE h.id = %s AND o.id = %s AND h.investigation_id = %s
                        """,
                        (link.hypothesis_id, link.observation_id, link.investigation_id),
                    )
                ).fetchone()
                if refs is None:
                    raise LeaseLost("证据关系必须属于当前轮")
            cursor = await conn.execute(
                """
                INSERT INTO hypothesis_evidence (
                    id, investigation_id, hypothesis_id, observation_id, relation, rationale
                ) VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (hypothesis_id, observation_id) DO UPDATE SET
                    relation = EXCLUDED.relation,
                    rationale = EXCLUDED.rationale
                WHERE hypothesis_evidence.investigation_id = EXCLUDED.investigation_id
                RETURNING id
                """,
                (
                    link.id,
                    link.investigation_id,
                    link.hypothesis_id,
                    link.observation_id,
                    link.relation,
                    link.rationale,
                ),
            )
            row = await cursor.fetchone()
            return row["id"] if row else None

    async def list_hypothesis_evidence(self, investigation_id: str) -> list[HypothesisEvidence]:
        async with self._connection() as conn:
            cursor = await conn.execute(
                """
                SELECT * FROM hypothesis_evidence
                 WHERE investigation_id = %s ORDER BY created_at, id
                """,
                (investigation_id,),
            )
            rows = await cursor.fetchall()
        return [
            HypothesisEvidence(
                id=row["id"],
                investigation_id=row["investigation_id"],
                hypothesis_id=row["hypothesis_id"],
                observation_id=row["observation_id"],
                relation=row["relation"],
                rationale=row["rationale"],
                created_at=row["created_at"],
            )
            for row in rows
        ]

    # ---- 技能与委派调查 ----

    async def set_investigation_skills(
        self, investigation_id: str, skills: Sequence[SkillUsage]
    ) -> None:
        async with self._ledger_connection(investigation_id) as conn:
            cursor = await conn.execute(
                "UPDATE investigations SET skills = %s WHERE id = %s",
                (Jsonb([item.model_dump(mode="json") for item in skills]), investigation_id),
            )
            if cursor.rowcount != 1:
                raise LookupError(f"调查不存在：{investigation_id}")

    async def create_delegation(self, delegation: Delegation) -> None:
        async with self._ledger_connection(delegation.investigation_id) as conn:
            await self._require_delegation_observations(
                conn, delegation.investigation_id, delegation.observation_ids
            )
            await conn.execute(
                """
                INSERT INTO delegations (
                    id, investigation_id, objective, status, result_summary,
                    skills, started_at, finished_at, parent_tool_call_id, execution_started_at,
                    model, failure_code, tool_result, observation_ids
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    delegation.id,
                    delegation.investigation_id,
                    delegation.objective,
                    delegation.status.value,
                    delegation.result_summary,
                    delegation.skills,
                    delegation.started_at,
                    delegation.finished_at,
                    delegation.parent_tool_call_id,
                    delegation.execution_started_at,
                    delegation.model,
                    delegation.failure_code,
                    delegation.tool_result,
                    delegation.observation_ids,
                ),
            )

    async def _require_delegation_observations(
        self,
        conn: psycopg.AsyncConnection,
        investigation_id: str,
        observation_ids: Sequence[str] | None,
    ) -> None:
        if not observation_ids:
            return
        cursor = await conn.execute(
            "SELECT id FROM observations WHERE investigation_id = %s AND id = ANY(%s)",
            (investigation_id, list(observation_ids)),
        )
        if {row["id"] for row in await cursor.fetchall()} != set(observation_ids):
            raise ValueError("委派的观测引用不存在或不属于本次调查")

    async def mark_delegation_running(
        self, delegation_id: str, execution_started_at: datetime
    ) -> None:
        async with self._ledger_connection(reference=("delegations", delegation_id)) as conn:
            cursor = await conn.execute(
                """
                UPDATE delegations
                   SET status = %s, execution_started_at = COALESCE(execution_started_at, %s)
                 WHERE id = %s AND status IN ('pending', 'running')
                """,
                (DelegationStatus.RUNNING.value, execution_started_at, delegation_id),
            )
            if cursor.rowcount != 1:
                raise ValueError(f"已结束的委派不能开始执行：{delegation_id}")

    async def record_delegation_model(self, delegation_id: str, model: str) -> None:
        """单独提交网关证实的模型，供终态前的接管读取。"""
        model = model.strip()
        if not model:
            return
        async with self._ledger_connection(reference=("delegations", delegation_id)) as conn:
            await conn.execute(
                """
                UPDATE delegations SET model = %s
                 WHERE id = %s AND status IN ('pending', 'running')
                """,
                (model, delegation_id),
            )

    async def finish_delegation(
        self,
        delegation_id: str,
        *,
        status: DelegationStatus,
        result_summary: str,
        skills: Sequence[str],
        finished_at: datetime,
        model: str | None = None,
        failure_code: str | None = None,
        tool_result: str | None = None,
        observation_ids: Sequence[str] | None = None,
    ) -> None:
        async with self._ledger_connection(reference=("delegations", delegation_id)) as conn:
            # 首次收尾写入重放回执。并发或重复收尾保留同一个已提交终态。
            row = await (
                await conn.execute(
                    "SELECT investigation_id FROM delegations "
                    "WHERE id = %s AND status IN ('pending', 'running') FOR UPDATE",
                    (delegation_id,),
                )
            ).fetchone()
            if row is None:
                return
            await self._require_delegation_observations(
                conn, row["investigation_id"], observation_ids
            )
            # 优先保留运行时已提交的模型，收尾参数只补齐旧路径的空值。
            await conn.execute(
                """
                UPDATE delegations
                   SET status = %s, result_summary = %s, skills = %s, finished_at = %s,
                       model = COALESCE(model, %s), failure_code = %s, tool_result = %s,
                       observation_ids = COALESCE(%s, observation_ids)
                 WHERE id = %s
                """,
                (
                    status.value,
                    result_summary[:2000],
                    list(skills),
                    finished_at,
                    (model or "").strip() or None,
                    failure_code,
                    tool_result,
                    list(observation_ids) if observation_ids is not None else None,
                    delegation_id,
                ),
            )

    async def get_delegation_by_parent_call(
        self, investigation_id: str, parent_tool_call_id: str
    ) -> Delegation | None:
        async with self._connection() as conn:
            cursor = await conn.execute(
                "SELECT * FROM delegations WHERE investigation_id = %s "
                "AND parent_tool_call_id = %s",
                (investigation_id, parent_tool_call_id),
            )
            row = await cursor.fetchone()
        return _delegation_from_row(row) if row else None

    async def list_delegations(self, investigation_id: str) -> list[Delegation]:
        async with self._connection() as conn:
            cursor = await conn.execute(
                "SELECT * FROM delegations WHERE investigation_id = %s ORDER BY started_at, id",
                (investigation_id,),
            )
            rows = await cursor.fetchall()
        return [_delegation_from_row(row) for row in rows]

    async def count_failed_delegations(self, investigation_id: str) -> int:
        async with self._connection() as conn:
            cursor = await conn.execute(
                "SELECT count(*) AS failed_count FROM delegations "
                "WHERE investigation_id = %s AND status = %s",
                (investigation_id, DelegationStatus.FAILED.value),
            )
            row = await cursor.fetchone()
        return int(row["failed_count"]) if row else 0

    # ---- 工具请求账本 ----

    async def start_tool_request(self, request: ToolRequest) -> bool:
        """登记一次工具请求；同一 (investigation, tool_call_id) 只允许一个驱动者。"""
        if request.state in (ToolRequestState.ACTION_PENDING, ToolRequestState.ACTION_EXECUTED):
            self._require_main_ledger()
        async with self._ledger_connection(request.investigation_id) as conn:
            cursor = await conn.execute(
                """
                INSERT INTO tool_requests (
                    investigation_id, tool_call_id, tool, arguments, state, attempt, started_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (investigation_id, tool_call_id) DO NOTHING
                """,
                (
                    request.investigation_id,
                    request.tool_call_id,
                    request.tool,
                    Jsonb(request.arguments),
                    request.state.value,
                    request.attempt,
                    request.started_at,
                ),
            )
            return cursor.rowcount == 1

    async def get_tool_request(
        self, investigation_id: str, tool_call_id: str
    ) -> ToolRequest | None:
        async with self._connection() as conn:
            cursor = await conn.execute(
                """
                SELECT * FROM tool_requests
                 WHERE investigation_id = %s AND tool_call_id = %s
                """,
                (investigation_id, tool_call_id),
            )
            row = await cursor.fetchone()
        return _tool_request_from_row(row) if row else None

    async def finish_tool_request(
        self,
        investigation_id: str,
        tool_call_id: str,
        *,
        state: ToolRequestState,
        result=None,
        result_ref: str | None = None,
        error_code: str | None = None,
        proposal_id: str | None = None,
        action_attempt_id: str | None = None,
    ) -> None:
        if (
            state in (ToolRequestState.ACTION_PENDING, ToolRequestState.ACTION_EXECUTED)
            or proposal_id is not None
            or action_attempt_id is not None
        ):
            self._require_main_ledger()
        async with self._ledger_connection(investigation_id) as conn:
            cursor = await conn.execute(
                """
                UPDATE tool_requests
                   SET state = %s,
                       result = COALESCE(%s, result),
                       result_ref = COALESCE(%s, result_ref),
                       error_code = COALESCE(%s, error_code),
                       proposal_id = COALESCE(%s, proposal_id),
                       action_attempt_id = COALESCE(%s, action_attempt_id),
                       finished_at = now(),
                       updated_at = now()
                 WHERE investigation_id = %s AND tool_call_id = %s
                """,
                (
                    state.value,
                    Jsonb(result) if result is not None else None,
                    result_ref,
                    error_code,
                    proposal_id,
                    action_attempt_id,
                    investigation_id,
                    tool_call_id,
                ),
            )
            if cursor.rowcount != 1:
                raise LookupError(f"工具请求不存在：{tool_call_id}")

    async def list_tool_requests(self, investigation_id: str) -> list[ToolRequest]:
        async with self._connection() as conn:
            cursor = await conn.execute(
                """
                SELECT * FROM tool_requests
                 WHERE investigation_id = %s ORDER BY started_at, tool_call_id
                """,
                (investigation_id,),
            )
            rows = await cursor.fetchall()
        return [_tool_request_from_row(row) for row in rows]

    async def count_attempts_for_investigation(self, investigation_id: str) -> int:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                """
                SELECT count(*) AS total
                  FROM action_attempts a
                  JOIN action_proposals p ON p.id = a.proposal_id
                 WHERE p.investigation_id = %s
                """,
                (investigation_id,),
            )
            row = await cursor.fetchone()
        return int(row["total"]) if row else 0

    async def get_attempt_by_id(self, attempt_id: str) -> ActionAttempt | None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT * FROM action_attempts WHERE id = %s", (attempt_id,)
            )
            row = await cursor.fetchone()
        return _attempt_from_row(row) if row else None


def _proposal_from_row(row: dict) -> ActionProposal:
    return ActionProposal(
        id=row["id"],
        investigation_id=row["investigation_id"],
        origin=row["origin"],
        kind=row["kind"],
        target=ActionTarget(
            cluster=row["cluster"],
            namespace=row["namespace"],
            kind=row["target_kind"],
            name=row["target_name"],
            uid=row["target_uid"],
            resource_version=row["target_resource_version"],
        ),
        parameters=row["parameters"],
        evidence_ids=row["evidence_ids"],
        idempotency_key=row["idempotency_key"],
        reason=row["reason"],
        status=row["status"],
        created_at=row["created_at"],
        purpose=row.get("purpose") or "remediation",
        hypothesis_id=row.get("hypothesis_id"),
        prediction=row.get("prediction") or "",
        observation_conditions=row.get("observation_conditions") or {},
        observation_window_seconds=row.get("observation_window_seconds"),
        session_id=row.get("session_id"),
        session_turn_id=row.get("session_turn_id"),
    )


def _hypothesis_from_row(row: dict) -> Hypothesis:
    return Hypothesis(
        id=row["id"],
        investigation_id=row["investigation_id"],
        parent_id=row["parent_id"],
        statement=row["statement"],
        origin=row["origin"],
        status=row["status"],
        update_reason=row.get("update_reason") or "",
    )


def _observation_from_row(row: dict) -> Observation:
    return Observation(
        id=row["id"],
        investigation_id=row["investigation_id"],
        tool_call_id=row["tool_call_id"],
        source=row["source"],
        independence_key=row["independence_key"],
        summary=row["summary"],
        raw_ref=row["raw_ref"] or "",
        status=row["status"],
        truncated=bool(row["truncated"]),
        delegation_id=row.get("delegation_id"),
        time_range=TimeRange(start=row["time_start"], end=row["time_end"]),
        created_at=row.get("created_at"),
    )


def _delegation_from_row(row: dict) -> Delegation:
    return Delegation(
        id=row["id"],
        investigation_id=row["investigation_id"],
        objective=row["objective"],
        status=DelegationStatus(row["status"]),
        result_summary=row["result_summary"] or "",
        skills=list(row["skills"] or []),
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        created_at=row.get("created_at"),
        parent_tool_call_id=row.get("parent_tool_call_id"),
        execution_started_at=row.get("execution_started_at"),
        model=row.get("model"),
        failure_code=row.get("failure_code"),
        tool_result=row.get("tool_result"),
        observation_ids=list(row.get("observation_ids") or []),
    )


def _task_from_row(row: dict) -> InvestigationTask:
    return InvestigationTask(
        investigation_id=row["investigation_id"],
        phase=TaskPhase(row["phase"]),
        outcome=row["outcome"],
        termination_code=row["termination_code"],
        proposal_id=row["proposal_id"],
        runtime_version=row["runtime_version"],
        used_model_calls=row["used_model_calls"],
        used_tool_calls=row["used_tool_calls"],
        investigation_seconds=float(row["investigation_seconds"]),
        action_seconds=float(row["action_seconds"]),
        no_progress_rounds=row["no_progress_rounds"],
        calendar_started_at=row["calendar_started_at"],
        paused_at=row["paused_at"],
        finished_at=row["finished_at"],
        cancel_requested_at=row["cancel_requested_at"],
        recovered_at=row["recovered_at"],
        lease_owner=row["lease_owner"],
        lease_expires_at=row["lease_expires_at"],
        updated_at=row["updated_at"],
    )


def _tool_request_from_row(row: dict) -> ToolRequest:
    return ToolRequest(
        investigation_id=row["investigation_id"],
        tool_call_id=row["tool_call_id"],
        tool=row["tool"],
        arguments=row["arguments"] or {},
        state=row["state"],
        result=row["result"],
        proposal_id=row["proposal_id"],
        action_attempt_id=row["action_attempt_id"],
        error_code=row["error_code"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
    )


def _approval_from_row(row: dict) -> Approval:
    return Approval(**{key: row.get(key) for key in Approval.model_fields})


def _attempt_from_row(row: dict) -> ActionAttempt:
    return ActionAttempt(
        id=row["id"],
        proposal_id=row["proposal_id"],
        status=row["status"],
        idempotency_key=row["idempotency_key"],
        snapshot=row["snapshot"],
        send_granted_at=row.get("send_granted_at"),
        request=row["request"],
        result=row["result"],
        verification=row["verification"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
    )


def _followup_from_row(row: dict) -> ActionFollowup:
    return ActionFollowup(
        id=row["id"],
        proposal_id=row["proposal_id"],
        attempt_id=row["attempt_id"],
        cluster=row["cluster"],
        namespace=row["namespace"],
        target_kind=row["target_kind"],
        target_name=row["target_name"],
        outcome=AttemptOutcome(row["outcome"]),
        reason=row["reason"],
        evidence=row["evidence"] or {},
        status=FollowupStatus(row["status"]),
        created_at=row["created_at"],
        resolved_at=row["resolved_at"],
        resolved_by=row["resolved_by"],
        resolution=row["resolution"],
    )
