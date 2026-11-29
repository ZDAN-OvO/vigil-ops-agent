"""业务表在真实 PostgreSQL 上的读写；未配置实验库时跳过，不伪造通过。"""

import asyncio
import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from aiops.config import Settings
from aiops.contracts import (
    ActionAttempt,
    ActionKind,
    ActionOrigin,
    ActionProposal,
    ActionTarget,
    AttemptStatus,
    AuditEvent,
    Budget,
    Delegation,
    DelegationStatus,
    Hypothesis,
    HypothesisEvidence,
    Incident,
    Investigation,
    InvestigationStatus,
    InvestigationTask,
    Observation,
    ObservationStatus,
    ProposalStatus,
    RiskDecision,
    RiskDisposition,
    SkillTrigger,
    SkillUsage,
    TaskPhase,
    TimeRange,
    ToolRequest,
    ToolRequestState,
)
from aiops.db import Store
from aiops.knowledge import Runbook
from aiops.report import delegation_payloads
from aiops.sessions.store import SessionStore

DSN = Settings().database_url
pytestmark = pytest.mark.skipif(not DSN, reason="未配置 VIGIL_DATABASE_URL，跳过真实库测试")

START = datetime(2026, 11, 4, 9, 0, tzinfo=UTC)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def ids():
    """为每个用例生成独立标识，结束后按外键顺序清理。"""
    tag = uuid4().hex[:12]
    values = {
        "incident": f"inc-{tag}",
        "investigation": f"inv-{tag}",
        "hypothesis": f"hyp-{tag}",
        "tool_call": f"call-{tag}",
        "evidence": f"ev-{tag}",
        "delegation": f"dlg-{tag}",
        "correlation": f"corr-{tag}",
        "audit": f"audit-{tag}",
    }
    yield values
    with psycopg.connect(DSN) as conn:
        conn.execute(
            "DELETE FROM tool_requests WHERE investigation_id = %s", (values["investigation"],)
        )
        conn.execute(
            "DELETE FROM hypothesis_evidence WHERE investigation_id = %s",
            (values["investigation"],),
        )
        conn.execute(
            "DELETE FROM observations WHERE investigation_id = %s", (values["investigation"],)
        )
        for proposal_id in [
            row[0]
            for row in conn.execute(
                "SELECT id FROM action_proposals WHERE investigation_id = %s",
                (values["investigation"],),
            ).fetchall()
        ]:
            conn.execute("DELETE FROM action_followups WHERE proposal_id = %s", (proposal_id,))
            conn.execute("DELETE FROM investigation_tasks WHERE proposal_id = %s", (proposal_id,))
            conn.execute("DELETE FROM action_attempts WHERE proposal_id = %s", (proposal_id,))
            conn.execute("DELETE FROM approvals WHERE proposal_id = %s", (proposal_id,))
            conn.execute("DELETE FROM action_locks WHERE proposal_id = %s", (proposal_id,))
            conn.execute("DELETE FROM action_proposals WHERE id = %s", (proposal_id,))
        conn.execute(
            "DELETE FROM investigation_tasks WHERE investigation_id = %s",
            (values["investigation"],),
        )
        conn.execute("DELETE FROM audit_events WHERE correlation_id = %s", (values["correlation"],))
        conn.execute(
            "DELETE FROM delegations WHERE investigation_id = %s", (values["investigation"],)
        )
        conn.execute(
            "DELETE FROM hypotheses WHERE investigation_id = %s", (values["investigation"],)
        )
        conn.execute("DELETE FROM investigations WHERE id = %s", (values["investigation"],))
        conn.execute("DELETE FROM incidents WHERE id = %s", (values["incident"],))


def incident(ids):
    return Incident(
        id=ids["incident"],
        environment="local",
        cluster="vigil-lab",
        namespace="vigil-shop",
        service="frontend",
        trigger="manual",
        symptoms="首页 500",
        time_range=TimeRange(start=START, end=START + timedelta(minutes=10)),
    )


def investigation(ids):
    return Investigation(
        id=ids["investigation"],
        incident_id=ids["incident"],
        status=InvestigationStatus.RUNNING,
        model="test-model",
        policy_version="test-policy",
        budget=Budget(max_tool_calls=5, max_model_calls=5, max_wall_clock_seconds=60),
        started_at=START,
    )


def test_migrations_can_run_repeatedly():
    async def scenario():
        async with Store.open(DSN) as store:
            await store.migrate()
            return await store.migrate()

    assert run(scenario()) == []


def test_migrations_apply_to_empty_schema():
    """用独立 schema 验证空库迁移，结束后删除。"""
    schema = f"mig_{uuid4().hex[:8]}"
    admin = psycopg.connect(DSN, autocommit=True)
    admin.execute(f"CREATE SCHEMA {schema}")
    admin.close()
    dsn = make_conninfo(DSN, options=f"-csearch_path={schema}")

    async def scenario():
        async with Store.open(dsn) as store:
            applied = await store.migrate()
            async with store._pool.connection() as conn:
                cursor = await conn.execute(
                    """
                    SELECT table_name FROM information_schema.tables
                     WHERE table_schema = %s
                    """,
                    (schema,),
                )
                tables = {row["table_name"] for row in await cursor.fetchall()}
        return applied, tables

    try:
        applied, tables = run(scenario())
    finally:
        admin = psycopg.connect(DSN, autocommit=True)
        admin.execute(f"DROP SCHEMA {schema} CASCADE")
        admin.close()
    assert "0011_skills_and_delegations" in applied
    assert "0012_sessions" in applied
    assert {"investigations", "delegations", "observations", "tool_requests"} <= tables
    assert {"sessions", "session_turns", "session_inputs", "session_events"} <= tables
    assert "hypothesis_revisions" not in tables
    assert "evidence" not in tables
    assert "tool_calls" not in tables


def test_investigation_records_round_trip(ids):
    async def scenario():
        async with Store.open(DSN) as store:
            await store.migrate()
            await store.save_incident(incident(ids))
            await store.create_investigation(investigation(ids))
            await store.save_hypothesis(
                Hypothesis(
                    id=ids["hypothesis"],
                    investigation_id=ids["investigation"],
                    statement="坏发布导致首页失败",
                )
            )
            await store.save_observation(
                Observation(
                    id=ids["evidence"],
                    investigation_id=ids["investigation"],
                    tool_call_id=ids["tool_call"],
                    source="prometheus",
                    independence_key="frontend-probe",
                    summary="probe_success 在故障窗口内为 0",
                    raw_ref="runtime/test/probe.json",
                    status=ObservationStatus.OK,
                    time_range=TimeRange(start=START, end=START + timedelta(minutes=5)),
                )
            )
            await store.append_audit(
                [
                    AuditEvent(
                        id=ids["audit"],
                        correlation_id=ids["correlation"],
                        actor="test-runner",
                        event="investigation.started",
                        occurred_at=START,
                        payload={"model": "test-model"},
                    )
                ]
            )
            await store.add_usage(ids["investigation"], tool_calls=1)

            saved_incident = await store.get_incident(ids["incident"])
            saved = await store.get_investigation(ids["investigation"])
            hypotheses = await store.list_hypotheses(ids["investigation"])
            observations = await store.list_observations(ids["investigation"])
            audit = await store.list_audit(ids["correlation"])
        return saved_incident, saved, hypotheses, observations, audit

    saved_incident, saved, hypotheses, observations, audit = run(scenario())
    assert saved_incident is not None
    assert saved_incident.time_range == incident(ids).time_range
    assert saved is not None
    assert saved.status is InvestigationStatus.RUNNING
    assert saved.usage.tool_calls == 1
    assert [h.statement for h in hypotheses] == ["坏发布导致首页失败"]
    assert observations[0].summary == "probe_success 在故障窗口内为 0"
    assert audit[0].payload == {"model": "test-model"}


def test_terminal_status_without_outcome_is_rejected(ids):
    async def scenario():
        async with Store.open(DSN) as store:
            await store.migrate()
            await store.save_incident(incident(ids))
            await store.create_investigation(investigation(ids))
            with pytest.raises(ValueError):
                await store.set_investigation_status(
                    ids["investigation"], InvestigationStatus.COMPLETED
                )

    run(scenario())


def test_completed_requires_conclusion(ids):
    async def scenario():
        async with Store.open(DSN) as store:
            await store.migrate()
            await store.save_incident(incident(ids))
            await store.create_investigation(investigation(ids))
            with pytest.raises(ValueError):
                await store.set_investigation_status(
                    ids["investigation"],
                    InvestigationStatus.COMPLETED,
                    finished_at=START + timedelta(minutes=2),
                )
            await store.set_investigation_status(
                ids["investigation"],
                InvestigationStatus.INCONCLUSIVE,
                termination_reason="证据不足",
                finished_at=START + timedelta(minutes=2),
            )
            saved = await store.get_investigation(ids["investigation"])
        return saved

    saved = run(scenario())
    assert saved is not None
    assert saved.status is InvestigationStatus.INCONCLUSIVE
    assert saved.termination_reason == "证据不足"


def test_runbook_roundtrip_and_query(tmp_path):
    runbook = Runbook(
        id="rb-test-oom",
        version=1,
        title="测试 runbook",
        summary="内存限额排查",
        applies_to=("currencyservice",),
        symptoms=("OOMKilled",),
        steps=("比较历史模板",),
        source="tests",
    )

    async def scenario():
        async with Store.open(DSN) as store:
            await store.migrate()
            await store.upsert_runbook(runbook)
            by_service = await store.list_runbooks(service="currencyservice", limit=5)
            by_other = await store.list_runbooks(service="frontend", limit=5)
            by_query = await store.list_runbooks(query="OOMKilled", limit=5)
            detail = await store.get_runbook("rb-test-oom")
            async with store._pool.connection() as conn:
                await conn.execute("DELETE FROM runbooks WHERE id = %s", ("rb-test-oom",))
            return by_service, by_other, by_query, detail

    by_service, by_other, by_query, detail = run(scenario())

    assert "rb-test-oom" in [item.id for item in by_service]
    assert all(item.id != "rb-test-oom" for item in by_other)
    assert "rb-test-oom" in [item.id for item in by_query]
    assert detail is not None and detail.steps == ("比较历史模板",)


def _task(investigation_id: str) -> InvestigationTask:
    return InvestigationTask(
        investigation_id=investigation_id,
        phase=TaskPhase.RUNNING,
        runtime_version="langchain-agent-1",
        calendar_started_at=START,
    )


def test_auto_stop_gate_spans_action_kinds_but_not_workloads(ids):
    """停止门按工作负载而不是动作类型生效；另一个工作负载不受影响。"""

    async def run():
        async with Store.open(DSN) as store:
            await store.migrate()
            await store.save_incident(incident(ids))
            await store.create_investigation(investigation(ids))
            workload = f"uid-workload-{ids['investigation'][-6:]}"
            restart = ActionProposal(
                id=f"act-{uuid4().hex[:12]}",
                kind=ActionKind.RESTART_POD,
                target=ActionTarget(
                    cluster="vigil-lab",
                    namespace="vigil-shop",
                    kind="Pod",
                    name="pod-a",
                    uid="pod-uid-a",
                    resource_version="1",
                ),
                parameters={"workload": workload, "replica_set": "rs-a"},
                idempotency_key=f"restart:{uuid4().hex}",
                reason="测试",
                created_at=START,
                origin=ActionOrigin.OPERATOR,
                investigation_id=ids["investigation"],
                status=ProposalStatus.APPROVED,
            )
            await store.save_proposal(
                restart,
                RiskDecision(
                    proposal_id=restart.id,
                    disposition=RiskDisposition.AUTO,
                    policy_version="test",
                    reasons=["测试"],
                    requires_compensation=False,
                ),
            )
            await store.save_attempt(
                ActionAttempt(
                    id=f"att-{uuid4().hex[:12]}",
                    proposal_id=restart.id,
                    status=AttemptStatus.FAILED,
                    idempotency_key=restart.idempotency_key,
                    snapshot={},
                    request={},
                    started_at=START,
                    finished_at=START,
                )
            )
            rollout = ActionProposal(
                id=f"act-{uuid4().hex[:12]}",
                kind=ActionKind.ROLLOUT_UNDO,
                target=ActionTarget(
                    cluster="vigil-lab",
                    namespace="vigil-shop",
                    kind="Deployment",
                    name="frontend",
                    uid=f"uid-deploy-{ids['investigation'][-6:]}",
                    resource_version="2",
                ),
                parameters={"workload": workload},
                idempotency_key=f"rollout:{uuid4().hex}",
                reason="测试",
                created_at=START + timedelta(seconds=1),
                origin=ActionOrigin.OPERATOR,
                investigation_id=ids["investigation"],
                status=ProposalStatus.APPROVED,
            )
            await store.save_proposal(
                rollout,
                RiskDecision(
                    proposal_id=rollout.id,
                    disposition=RiskDisposition.AUTO,
                    policy_version="test",
                    reasons=["测试"],
                    requires_compensation=False,
                ),
            )
            same = await store.latest_proposal_blocks_auto(
                "vigil-lab", "vigil-shop", workload, "rs-a"
            )
            other = await store.latest_proposal_blocks_auto(
                "vigil-lab", "vigil-shop", "uid-other-workload", "rs-b"
            )
            return same, other

    same, other = asyncio.run(run())
    assert same is True
    assert other is False


def test_task_lease_and_usage_round_trip(ids):
    async def scenario():
        async with Store.open(DSN) as store:
            await store.migrate()
            await store.save_incident(incident(ids))
            await store.create_investigation(investigation(ids))
            created = await store.create_task(_task(ids["investigation"]))
            duplicate = await store.create_task(_task(ids["investigation"]))
            first_lease = await store.acquire_task_lease(
                ids["investigation"], "owner-a", seconds=60
            )
            second_lease = await store.acquire_task_lease(
                ids["investigation"], "owner-b", seconds=60
            )
            same_owner = await store.acquire_task_lease(ids["investigation"], "owner-a", seconds=60)
            await store.release_task_lease(ids["investigation"], "owner-a")
            second_after_release = await store.acquire_task_lease(
                ids["investigation"], "owner-b", seconds=60
            )
            await store.update_task_usage(
                ids["investigation"],
                used_model_calls=3,
                used_tool_calls=5,
                investigation_seconds=12.5,
                action_seconds=4.25,
                no_progress_rounds=1,
            )
            saved = await store.get_task(ids["investigation"])
        return (
            created,
            duplicate,
            first_lease,
            second_lease,
            same_owner,
            second_after_release,
            saved,
        )

    (created, duplicate, first_lease, second_lease, same_owner, second_after_release, saved) = run(
        scenario()
    )
    assert created is True
    assert duplicate is False
    assert first_lease is True
    assert second_lease is False
    assert same_owner is True
    assert second_after_release is True
    assert saved.used_model_calls == 3
    assert saved.used_tool_calls == 5
    assert saved.investigation_seconds == 12.5
    assert saved.action_seconds == 4.25
    assert saved.no_progress_rounds == 1


def test_task_phase_constraints_hold_in_database(ids):
    async def scenario():
        async with Store.open(DSN) as store:
            await store.migrate()
            await store.save_incident(incident(ids))
            await store.create_investigation(investigation(ids))
            await store.create_task(_task(ids["investigation"]))
            errors = []
            for statement in (
                "UPDATE investigation_tasks SET phase = 'terminal' WHERE investigation_id = %s",
                "UPDATE investigation_tasks SET phase = 'waiting_approval' "
                "WHERE investigation_id = %s",
                "UPDATE investigation_tasks SET outcome = 'recovered' WHERE investigation_id = %s",
            ):
                # 每条语句用独立连接：失败的语句会中止当前事务。
                async with store._pool.connection() as conn:
                    try:
                        await conn.execute(statement, (ids["investigation"],))
                        errors.append(None)
                    except psycopg.errors.CheckViolation:
                        errors.append("check")
        return errors

    assert run(scenario()) == ["check", "check", "check"]


def test_observation_relation_and_hypothesis_update(ids):
    async def scenario():
        async with Store.open(DSN) as store:
            await store.migrate()
            await store.save_incident(incident(ids))
            await store.create_investigation(investigation(ids))
            await store.save_hypothesis(
                Hypothesis(
                    id=ids["hypothesis"],
                    investigation_id=ids["investigation"],
                    statement="初始假设",
                )
            )
            await store.save_observation(
                Observation(
                    id=ids["evidence"],
                    investigation_id=ids["investigation"],
                    tool_call_id=ids["tool_call"],
                    source="kubernetes",
                    independence_key="kubernetes:pods",
                    summary="Pod 就绪但 /work 500",
                    raw_ref="runtime/test/pods.json",
                    status=ObservationStatus.OK,
                    time_range=TimeRange(start=START, end=START + timedelta(minutes=5)),
                )
            )
            await store.upsert_hypothesis_evidence(
                HypothesisEvidence(
                    id=f"he-{ids['evidence']}",
                    investigation_id=ids["investigation"],
                    hypothesis_id=ids["hypothesis"],
                    observation_id=ids["evidence"],
                    relation="neutral",
                    rationale="先标记中性",
                )
            )
            await store.upsert_hypothesis_evidence(
                HypothesisEvidence(
                    id=f"he2-{ids['evidence']}",
                    investigation_id=ids["investigation"],
                    hypothesis_id=ids["hypothesis"],
                    observation_id=ids["evidence"],
                    relation="supporting",
                    rationale="改成支持",
                )
            )
            updated = await store.update_hypothesis(
                ids["hypothesis"],
                statement="细化后的假设",
                status="supported",
                update_reason="新证据支持",
            )
            relations = await store.list_hypothesis_evidence(ids["investigation"])
            observations = await store.list_observations(ids["investigation"])
        return updated, relations, observations

    updated, relations, observations = run(scenario())
    assert updated.statement == "细化后的假设"
    assert updated.status.value == "supported"
    assert updated.update_reason == "新证据支持"
    assert len(relations) == 1 and relations[0].relation == "supporting"
    assert [item.summary for item in observations] == ["Pod 就绪但 /work 500"]


def test_one_observation_can_support_multiple_hypotheses(ids):
    async def scenario():
        async with Store.open(DSN) as store:
            await store.migrate()
            await store.save_incident(incident(ids))
            await store.create_investigation(investigation(ids))
            first = f"{ids['hypothesis']}-a"
            second = f"{ids['hypothesis']}-b"
            for hid, statement in ((first, "假设 A"), (second, "假设 B")):
                await store.save_hypothesis(
                    Hypothesis(
                        id=hid,
                        investigation_id=ids["investigation"],
                        statement=statement,
                    )
                )
            await store.save_observation(
                Observation(
                    id=ids["evidence"],
                    investigation_id=ids["investigation"],
                    tool_call_id=ids["tool_call"],
                    source="kubernetes",
                    independence_key="kubernetes:pods",
                    summary="同一观测可以支持多个竞争假设",
                    raw_ref="runtime/test/pods.json",
                    status=ObservationStatus.OK,
                    time_range=TimeRange(start=START, end=START + timedelta(minutes=5)),
                )
            )
            for index, hid in enumerate((first, second)):
                await store.upsert_hypothesis_evidence(
                    HypothesisEvidence(
                        id=f"he-{index}-{ids['evidence']}",
                        investigation_id=ids["investigation"],
                        hypothesis_id=hid,
                        observation_id=ids["evidence"],
                        relation="supporting",
                        rationale=f"支持 {hid}",
                    )
                )
            return await store.list_hypothesis_evidence(ids["investigation"])

    relations = run(scenario())
    assert len(relations) == 2
    assert {item.observation_id for item in relations} == {ids["evidence"]}
    assert {item.hypothesis_id for item in relations} == {
        f"{ids['hypothesis']}-a",
        f"{ids['hypothesis']}-b",
    }


def test_tool_request_ledger_is_unique_per_call(ids):
    async def scenario():
        async with Store.open(DSN) as store:
            await store.migrate()
            await store.save_incident(incident(ids))
            await store.create_investigation(investigation(ids))
            request = ToolRequest(
                investigation_id=ids["investigation"],
                tool_call_id=ids["tool_call"],
                tool="kubernetes.list_pods",
                arguments={"selector": "app=x"},
                state=ToolRequestState.RUNNING,
                started_at=START,
            )
            first = await store.start_tool_request(request)
            second = await store.start_tool_request(request)
            await store.finish_tool_request(
                ids["investigation"],
                ids["tool_call"],
                state=ToolRequestState.OBSERVED,
                result={"tool_message": "ok"},
            )
            saved = await store.get_tool_request(ids["investigation"], ids["tool_call"])
            listed = await store.list_tool_requests(ids["investigation"])
        return first, second, saved, listed

    first, second, saved, listed = run(scenario())
    assert first is True
    assert second is False
    assert saved.state is ToolRequestState.OBSERVED
    assert saved.result == {"tool_message": "ok"}
    assert len(listed) == 1


def test_investigation_without_task_is_readable(ids):
    async def scenario():
        async with Store.open(DSN) as store:
            await store.migrate()
            await store.save_incident(incident(ids))
            await store.create_investigation(investigation(ids))
            task = await store.get_task(ids["investigation"])
            saved = await store.get_investigation(ids["investigation"])
            listed = await store.list_investigations(ids["incident"])
        return task, saved, listed

    task, saved, listed = run(scenario())
    assert task is None
    assert saved.budget.max_action_seconds == 450
    assert [item.id for item in listed] == [saved.id]


def test_skills_and_delegations_round_trip(ids):
    async def scenario():
        async with Store.open(DSN) as store:
            await store.migrate()
            await store.save_incident(incident(ids))
            await store.create_investigation(investigation(ids))
            await store.set_investigation_skills(
                ids["investigation"],
                [
                    SkillUsage(
                        name="oom",
                        content_hash="a" * 64,
                        trigger=SkillTrigger.SIGNAL,
                    )
                ],
            )
            await store.create_delegation(
                Delegation(
                    id=ids["delegation"],
                    investigation_id=ids["investigation"],
                    objective="核对最近的发布",
                    status=DelegationStatus.RUNNING,
                    started_at=START,
                )
            )
            await store.save_observation(
                Observation(
                    id=f"obs-{ids['delegation']}",
                    investigation_id=ids["investigation"],
                    tool_call_id=ids["tool_call"],
                    source="kubernetes",
                    independence_key="kubernetes:pods",
                    summary="委派返回的观测",
                    status=ObservationStatus.OK,
                    delegation_id=ids["delegation"],
                    time_range=TimeRange(start=START, end=START + timedelta(minutes=5)),
                )
            )
            await store.finish_delegation(
                ids["delegation"],
                status=DelegationStatus.SUCCEEDED,
                result_summary="发布未变化",
                skills=["bad-release"],
                finished_at=START + timedelta(minutes=1),
            )
            saved = await store.get_investigation(ids["investigation"])
            delegations = await store.list_delegations(ids["investigation"])
            observations = await store.list_observations(ids["investigation"])
        return saved, delegations, observations

    saved, delegations, observations = run(scenario())
    assert [item.name for item in saved.skills] == ["oom"]
    assert saved.skills[0].trigger is SkillTrigger.SIGNAL
    assert delegations[0].status is DelegationStatus.SUCCEEDED
    assert delegations[0].skills == ["bad-release"]
    assert observations[0].delegation_id == ids["delegation"]


def test_delegation_terminal_replay_and_observation_scope(isolated_serve_dsn):
    ids = {
        "incident": "inc-delegation-replay",
        "investigation": "inv-delegation-replay",
        "delegation": "dlg-delegation-replay",
        "tool_call": "call-delegation-replay",
    }

    async def scenario():
        async with Store.open(isolated_serve_dsn) as store:
            await store.migrate()
            await store.save_incident(incident(ids))
            current = investigation(ids)
            foreign = current.model_copy(update={"id": f"{current.id}-foreign"})
            await store.create_investigation(current)
            await store.create_investigation(foreign)
            source = Delegation(
                id=ids["delegation"],
                investigation_id=current.id,
                objective="首轮取证",
                started_at=START,
            )
            await store.create_delegation(source)
            observation = Observation(
                id=f"obs-{source.id}",
                investigation_id=current.id,
                tool_call_id=ids["tool_call"],
                source="kubernetes",
                independence_key="kubernetes:pods",
                summary="首轮观测",
                status=ObservationStatus.OK,
                delegation_id=source.id,
                time_range=TimeRange(start=START, end=START + timedelta(seconds=1)),
            )
            await store.save_observation(observation)
            other_observation = observation.model_copy(
                update={
                    "id": f"{observation.id}-foreign",
                    "investigation_id": foreign.id,
                    "delegation_id": None,
                }
            )
            await store.save_observation(other_observation)

            item = source.model_copy(
                update={"id": f"{source.id}-reuse", "parent_tool_call_id": ids["tool_call"]}
            )
            invalid_ids = (other_observation.id, "missing-observation")
            for invalid in invalid_ids:
                with pytest.raises(ValueError, match="观测引用"):
                    await store.create_delegation(
                        item.model_copy(update={"observation_ids": [invalid]})
                    )
            await store.create_delegation(item)
            with pytest.raises(psycopg.errors.UniqueViolation):
                await store.create_delegation(
                    item.model_copy(update={"id": f"{item.id}-duplicate"})
                )
            started = START + timedelta(seconds=1)
            await store.mark_delegation_running(item.id, started)
            finished = {
                "result_summary": "完成",
                "skills": ["bad-release"],
                "finished_at": started + timedelta(seconds=1),
            }
            for invalid in invalid_ids:
                with pytest.raises(ValueError, match="观测引用"):
                    await store.finish_delegation(
                        item.id,
                        status=DelegationStatus.SUCCEEDED,
                        observation_ids=[invalid],
                        **finished,
                    )
            await store.finish_delegation(
                item.id,
                status=DelegationStatus.SUCCEEDED,
                model="gateway-model",
                tool_result="成功回执",
                observation_ids=[observation.id],
                **finished,
            )
            completed = await store.get_delegation_by_parent_call(current.id, ids["tool_call"])
            assert completed.execution_started_at == started
            assert completed.observation_ids == [observation.id]
            assert completed.model == "gateway-model"
            assert completed.tool_result == "成功回执"
            assert (await store.list_observations(current.id))[0].delegation_id == source.id
            for repeated_status in (DelegationStatus.SUCCEEDED, DelegationStatus.FAILED):
                await store.finish_delegation(item.id, status=repeated_status, **finished)
            assert (
                await store.get_delegation_by_parent_call(current.id, ids["tool_call"]) == completed
            )

            await store.record_delegation_model(source.id, "gateway-proved")
            await store.record_delegation_model(source.id, " ")
            [pending] = [
                row for row in await store.list_delegations(current.id) if row.id == source.id
            ]
            assert pending.status is DelegationStatus.PENDING
            assert pending.model == "gateway-proved"
            await store.finish_delegation(
                source.id,
                status=DelegationStatus.FAILED,
                model="configured-alias",
                failure_code="interrupted",
                tool_result="中断回执",
                **finished,
            )
            await store.finish_delegation(source.id, status=DelegationStatus.SUCCEEDED, **finished)
            await store.record_delegation_model(source.id, "late-model")
            [failed] = [
                row for row in await store.list_delegations(current.id) if row.id == source.id
            ]
            assert failed.status is DelegationStatus.FAILED
            assert failed.failure_code == "interrupted"
            assert failed.tool_result == "中断回执"
            assert failed.model == "gateway-proved"

    run(scenario())


async def _legacy_delegation_phase(phase, session_id=None):
    """由基线解释器执行，使用基线的账本及报告编码。"""
    inv_id = "inv-delegation-upgrade"
    records = {"incident": "inc-delegation-upgrade", "investigation": inv_id}
    async with Store.open(DSN) as store:
        sessions = SessionStore(store)
        if phase == "seed":
            session = await sessions.create_session(title="历史委派")
            session_id = session.id
            await sessions.enqueue_input(session_id, "核对发布", display_text="核对发布")
        lease = await sessions.acquire_main_lease(session_id, f"baseline-{phase}")
        assert lease is not None
        turn = await sessions.start_main_turn(lease)
        assert turn is not None
        async with sessions.run(lease, turn.id) as tx:
            ledger = tx.ledger
            if phase == "seed":
                await ledger.save_incident(incident(records))
                await ledger.create_investigation(investigation(records))
                await ledger.create_delegation(
                    Delegation(
                        id="legacy", investigation_id=inv_id, objective="核对发布", started_at=START
                    )
                )
                await ledger.finish_delegation(
                    "legacy",
                    status=DelegationStatus.SUCCEEDED,
                    result_summary="旧版已核对",
                    skills=["bad-release"],
                    finished_at=START + timedelta(seconds=1),
                )
                await ledger.save_observation(
                    Observation(
                        id="legacy-observation",
                        investigation_id=inv_id,
                        tool_call_id="legacy-call",
                        source="kubernetes",
                        independence_key="deployments",
                        summary="保留的历史观测",
                        status=ObservationStatus.OK,
                        delegation_id="legacy",
                        time_range=TimeRange(start=START, end=START + timedelta(seconds=1)),
                    )
                )
            else:
                observations = await ledger.list_observations(inv_id)
                report = {
                    row["id"]: row
                    for row in delegation_payloads(
                        await ledger.list_delegations(inv_id), observations
                    )
                }
                assert report["legacy"]["observation_ids"] == ["legacy-observation"]
                assert report["never-entered"]["status"] == "failed"
                assert report["never-entered"]["result_summary"] == "等待期间中断"
                assert report["never-entered"]["finished_at"] is not None
                assert report["ran"]["status"] == "succeeded"
                await ledger.create_delegation(
                    Delegation(
                        id="baseline-after-upgrade",
                        investigation_id=inv_id,
                        objective="回退后继续取证",
                        started_at=START,
                    )
                )
                await ledger.finish_delegation(
                    "baseline-after-upgrade",
                    status=DelegationStatus.SUCCEEDED,
                    result_summary="旧版写入成功",
                    skills=[],
                    finished_at=START,
                )
        assert await sessions.release_lease(lease)
        return session_id


def test_delegation_upgrade_and_rollback(isolated_serve_dsn):
    baseline_path = os.environ.get("VIGIL_VALIDATION_BASELINE_WORKTREE")
    if not baseline_path:
        pytest.skip("未配置 VIGIL_VALIDATION_BASELINE_WORKTREE，跳过跨版本回归")
    baseline = Path(baseline_path).resolve()
    candidate = Path(__file__).resolve().parents[1]
    env = {**os.environ, "VIGIL_DATABASE_URL": isolated_serve_dsn, "VIGIL_ENVIRONMENT": "test"}
    for key in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "PYTHONPATH"):
        env.pop(key, None)

    def command(checkout, *args):
        result = subprocess.run(
            args,
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=180,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout.strip()

    assert command(baseline, "git", "rev-parse", "HEAD").startswith("296e249")

    def legacy(phase, *args):
        return json.loads(
            command(
                baseline,
                "uv",
                "run",
                "--frozen",
                "python",
                "-c",
                "import json, runpy, sys; from pathlib import Path; import aiops.db; "
                "assert Path(aiops.db.__file__).resolve().is_relative_to(Path.cwd()); "
                "ns = runpy.run_path(sys.argv[1]); "
                "print(json.dumps(ns['run'](ns['_legacy_delegation_phase'](*sys.argv[2:]))))",
                str(Path(__file__).resolve()),
                phase,
                *args,
            )
        )

    applied = command(baseline, "uv", "run", "--frozen", "vigil", "admin", "migrate")
    assert "0018_inspection_remediation" in applied
    assert "0019_delegation_runtime" not in applied
    session_id = legacy("seed")
    print("基线 0018：在会话事务内写入委派和观测")

    applied = command(candidate, "uv", "run", "--frozen", "vigil", "admin", "migrate")
    assert "0019_delegation_runtime" in applied
    inv_id = "inv-delegation-upgrade"

    async def upgrade():
        async with Store.open(isolated_serve_dsn) as store:
            sessions = SessionStore(store)
            lease = await sessions.acquire_main_lease(session_id, "candidate")
            assert lease is not None
            turn = await sessions.start_main_turn(lease)
            assert turn is not None
            async with sessions.run(lease, turn.id) as tx:
                ledger = tx.ledger
                [historical] = await ledger.list_delegations(inv_id)
                assert historical.id == "legacy"
                assert historical.status is DelegationStatus.SUCCEEDED
                assert historical.result_summary == "旧版已核对"
                assert historical.model is historical.parent_tool_call_id is None
                assert historical.execution_started_at is None
                assert historical.observation_ids == []
                [obs] = await ledger.list_observations(inv_id)
                assert obs.delegation_id == "legacy"
                assert obs.id == "legacy-observation"

                for key in ("never-entered", "ran"):
                    await ledger.create_delegation(
                        Delegation(
                            id=key,
                            investigation_id=inv_id,
                            objective=key,
                            started_at=START,
                            parent_tool_call_id=f"call-{key}",
                        )
                    )
                    row = await ledger.get_delegation_by_parent_call(inv_id, f"call-{key}")
                    assert row.id == key
                    assert row.status is DelegationStatus.PENDING
                    assert row.execution_started_at is None

                with pytest.raises(psycopg.errors.UniqueViolation):
                    await ledger.create_delegation(
                        row.model_copy(update={"id": "duplicate-parent-call"})
                    )
                assert await ledger.get_delegation_by_parent_call("another-inv", "call-ran") is None

                entered = START + timedelta(seconds=1)
                await ledger.mark_delegation_running("ran", entered)
                await ledger.mark_delegation_running("ran", entered + timedelta(seconds=1))
                row = await ledger.get_delegation_by_parent_call(inv_id, "call-ran")
                assert row.status is DelegationStatus.RUNNING
                assert row.started_at == START
                assert row.execution_started_at == entered
                await ledger.finish_delegation(
                    "ran",
                    status=DelegationStatus.SUCCEEDED,
                    result_summary="复用历史观测",
                    skills=["bad-release"],
                    finished_at=entered,
                    model="gateway-model",
                    tool_result="成功回执",
                    observation_ids=[obs.id],
                )
                await ledger.finish_delegation(
                    "never-entered",
                    status=DelegationStatus.FAILED,
                    result_summary="等待期间中断",
                    skills=[],
                    finished_at=START,
                    failure_code="interrupted",
                    tool_result="中断回执",
                )
                with pytest.raises(ValueError, match="已结束"):
                    await ledger.mark_delegation_running("never-entered", entered)
                failed = await ledger.get_delegation_by_parent_call(inv_id, "call-never-entered")
                assert failed.status is DelegationStatus.FAILED
                assert failed.execution_started_at is failed.model is None
                assert failed.failure_code == "interrupted"
                assert failed.tool_result == "中断回执"
                report = {
                    row["id"]: row
                    for row in delegation_payloads(await ledger.list_delegations(inv_id), [obs])
                }
                assert report["legacy"]["observation_ids"] == [obs.id]
                assert report["ran"]["observation_ids"] == [obs.id]
                assert report["ran"]["model"] == "gateway-model"
                assert "tool_result" not in report["ran"]
                completed = await ledger.get_delegation_by_parent_call(inv_id, "call-ran")
                assert completed.tool_result == "成功回执"
            assert await sessions.release_lease(lease)

    run(upgrade())
    print("候选 0019：保留旧引用，按父调用查回委派，保存实际入场和未入场终态")
    assert legacy("rollback", session_id) == session_id

    async def verify():
        async with Store.open(isolated_serve_dsn) as store:
            rows = {row.id: row for row in await store.list_delegations(inv_id)}
            rolled_back = rows["baseline-after-upgrade"]
            assert rolled_back.status is DelegationStatus.SUCCEEDED
            assert rolled_back.result_summary == "旧版写入成功"
            assert rolled_back.model is rolled_back.parent_tool_call_id is None
            assert rolled_back.observation_ids == []
            assert rows["ran"].observation_ids == ["legacy-observation"]

    run(verify())
    print("基线回退：在 0019 上生成旧报告并新增、更新委派，候选版可回读")
