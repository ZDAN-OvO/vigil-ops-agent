"""委派报告兼顾历史观测归属与复用引用。"""

from datetime import UTC, datetime, timedelta

from aiops.contracts import Delegation, DelegationStatus, Observation, ObservationStatus, TimeRange
from aiops.report import delegation_payloads, public_delegation_payloads


def test_delegation_payloads_keep_owned_and_reused_observations():
    started_at = datetime(2026, 11, 4, 9, 0, tzinfo=UTC)
    legacy = Delegation(
        id="legacy", investigation_id="inv", objective="读取旧观测", started_at=started_at
    )
    current = Delegation(
        id="current",
        investigation_id="inv",
        objective="复用旧观测",
        status=DelegationStatus.FAILED,
        started_at=started_at,
        execution_started_at=started_at,
        finished_at=started_at,
        parent_tool_call_id="parent-call",
        model="gateway-model",
        failure_code="interrupted",
        tool_result="内部回执",
        result_summary="内部摘要",
        skills=["bad-release"],
        observation_ids=["owned", "shared", "shared", "unavailable", "foreign"],
    )
    shared = Observation(
        id="shared",
        investigation_id="inv",
        tool_call_id="query",
        source="kubernetes",
        independence_key="pods",
        summary="观测内容",
        status=ObservationStatus.OK,
        delegation_id="legacy",
        time_range=TimeRange(start=started_at, end=started_at + timedelta(seconds=1)),
    )
    owned = shared.model_copy(update={"id": "owned", "delegation_id": current.id})
    foreign = shared.model_copy(
        update={"id": "foreign", "investigation_id": "other", "delegation_id": current.id}
    )
    observations = [shared, owned, foreign]

    public = public_delegation_payloads([legacy, current], observations)
    assert public == [
        {
            "id": "legacy",
            "objective": "读取旧观测",
            "status": "pending",
            "model": None,
            "skills": [],
            "observation_ids": ["shared"],
        },
        {
            "id": "current",
            "objective": "复用旧观测",
            "status": "failed",
            "model": "gateway-model",
            "skills": ["bad-release"],
            "observation_ids": ["owned", "shared"],
        },
    ]
    assert shared.delegation_id == legacy.id
    historical, report = delegation_payloads([legacy, current], observations)
    assert historical["started_at"] == started_at.isoformat()
    assert historical["execution_started_at"] is None
    assert historical["finished_at"] is None
    assert "tool_result" not in historical
    assert historical["observation_ids"] == ["shared"]
    assert report == {
        **public[1],
        "started_at": started_at.isoformat(),
        "execution_started_at": started_at.isoformat(),
        "finished_at": started_at.isoformat(),
        "parent_tool_call_id": "parent-call",
        "failure_code": "interrupted",
        "result_summary": "内部摘要",
    }
