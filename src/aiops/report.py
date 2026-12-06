"""调查交付结果：诊断状态、业务结果、动作、预算与人工待办分开呈现。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from aiops.contracts import (
    Delegation,
    InvestigationStatus,
    Observation,
    TaskOutcome,
    TerminationCode,
)


def public_delegation_payloads(
    delegations: list[Delegation], observations: list[Observation]
) -> list[dict[str, Any]]:
    """选择会话可公开的字段，文本脱敏由会话事件的写入方完成。"""
    owned: dict[tuple[str, str], list[str]] = {}
    observed: dict[str, set[str]] = {}
    for observation in observations:
        observed.setdefault(observation.investigation_id, set()).add(observation.id)
        if observation.delegation_id is not None:
            owned.setdefault((observation.investigation_id, observation.delegation_id), []).append(
                observation.id
            )
    return [
        {
            "id": item.id,
            "objective": item.objective,
            "status": item.status.value,
            "model": item.model,
            "skills": item.skills,
            "observation_ids": [
                observation_id
                for observation_id in dict.fromkeys(
                    [*owned.get((item.investigation_id, item.id), []), *item.observation_ids]
                )
                if observation_id in observed.get(item.investigation_id, ())
            ],
        }
        for item in delegations
    ]


def delegation_payloads(
    delegations: list[Delegation], observations: list[Observation]
) -> list[dict[str, Any]]:
    """生成包含来源、执行时间和结果摘要的委派报告。"""
    return [
        {
            **public,
            "result_summary": item.result_summary,
            "started_at": item.started_at.isoformat(),
            "finished_at": item.finished_at.isoformat() if item.finished_at else None,
            "parent_tool_call_id": item.parent_tool_call_id,
            "execution_started_at": (
                item.execution_started_at.isoformat() if item.execution_started_at else None
            ),
            "failure_code": item.failure_code,
        }
        for item, public in zip(
            delegations, public_delegation_payloads(delegations, observations), strict=True
        )
    ]


@dataclass(frozen=True)
class Report:
    """调查交付结果；诊断状态、业务结果、动作与预算分开呈现。"""

    investigation_id: str
    status: InvestigationStatus
    conclusion: str | None
    termination_reason: str | None
    hypotheses: list[dict[str, Any]]
    evidence_count: int
    tool_call_count: int
    proposal_id: str | None = None
    runbook_uses: list[dict[str, Any]] = field(default_factory=list)
    task: dict[str, Any] | None = None
    action_ids: list[str] = field(default_factory=list)
    relations: list[dict[str, Any]] = field(default_factory=list)
    observations: list[dict[str, Any]] = field(default_factory=list)
    skills: list[dict[str, Any]] = field(default_factory=list)
    delegations: list[dict[str, Any]] = field(default_factory=list)
    remaining_budget: dict[str, Any] = field(default_factory=dict)
    needs_human: list[str] = field(default_factory=list)
    prediction: dict[str, Any] | None = None
    model_summary_completed: bool = True
    advisory_summary: str | None = None
    business_impact: str | None = None
    notify_targets: list[str] = field(default_factory=list)

    @property
    def recovered(self) -> bool:
        return bool(self.task and self.task.get("recovered_at"))

    def exit_code(self) -> int:
        """0 完成有效调查/恢复，3 待审批或需人工，4 策略拒绝，5 信息不足，1 运行故障。"""
        task = self.task or {}
        if task.get("phase") == "waiting_approval":
            return 3
        if task.get("termination_code") == TerminationCode.POLICY_DENIED.value:
            return 4
        outcome = task.get("outcome")
        if outcome in {TaskOutcome.RECOVERED.value, TaskOutcome.DIAGNOSIS_ONLY.value}:
            return 0
        if outcome == TaskOutcome.NEEDS_HUMAN.value:
            return 3
        if outcome == TaskOutcome.INCONCLUSIVE.value:
            return 5
        return 1
