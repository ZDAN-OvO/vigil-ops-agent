"""单 Agent 调查运行：LangChain create_agent + 官方 PostgreSQL checkpoint。

同一个逻辑 Agent 完成取证、假设维护、证据判定、动作请求和执行后复核；业务记录
（调查、观测、关系、提案、执行、账本）进业务表，Agent 进度进 checkpoint 表。
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from deepagents.middleware.filesystem import FilesystemMiddleware
from deepagents.middleware.skills import SkillsMiddleware
from deepagents.middleware.subagents import CompiledSubAgent, SubAgentMiddleware
from langchain.agents import create_agent
from langchain.agents.structured_output import ToolStrategy
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.types import Command
from loguru import logger
from psycopg import Error as DatabaseError
from pydantic import ValidationError

from aiops.actions.executor import ActionExecutor
from aiops.agent.budget import BudgetExhausted, BudgetLedger
from aiops.agent.context import AgentContext, Progress
from aiops.agent.delegation import (
    CURRENT_CONTEXT,
    CURRENT_RUNTIME,
    DelegationMiddleware,
    DelegationRuntime,
    ReadOnlyGuardMiddleware,
    ReadOnlyViolation,
    build_task_runnable,
    check_delegation_active,
    delegation_stopped,
    recover_delegations,
)
from aiops.agent.dialogue import DialogueMiddleware, events, input_message, paused_history
from aiops.agent.errors import UngroundedAction
from aiops.agent.middleware import (
    ActionBatchMiddleware,
    BudgetMiddleware,
    InvalidReport,
    ModelFailure,
    NoProgress,
    ProgressMiddleware,
    ReportErrorGuard,
    RunCancelled,
    public_model_text,
)
from aiops.agent.model_origin import GatewayChatOpenAI
from aiops.agent.prompts import (
    CONVERSATION_PROMPT,
    KNOWLEDGE_MCP_GUIDE,
    SIDE_PROMPT,
    SYSTEM_PROMPT,
    correction_message,
    initial_message,
    missing_report_message,
)
from aiops.agent.schemas import ReportDraft
from aiops.agent.session_runtime import (
    AwaitingActionReceipt,
    CardActions,
    RunScope,
    resume_token,
)
from aiops.agent.skill_reader import SkillFilesystemBackend, SkillReadMiddleware
from aiops.config import Settings
from aiops.contracts import (
    AGENT_RUNTIME_VERSION,
    AttemptStatus,
    AuditEvent,
    Incident,
    Investigation,
    InvestigationStatus,
    InvestigationTask,
    ObservationStatus,
    ProposalStatus,
    SkillTrigger,
    TaskOutcome,
    TaskPhase,
    TerminationCode,
    ToolRequestState,
)
from aiops.db import Store
from aiops.investigation.toolbox import ToolboxProtocol
from aiops.report import Report, delegation_payloads, public_delegation_payloads
from aiops.sessions.checkpoint import (
    INPUT_IDS_CHANNEL,
    PUBLIC_EVENTS_CHANNEL,
    TURN_ID_METADATA,
    SessionCheckpointer,
)
from aiops.sessions.models import LeaseLost, SessionClosed, SessionEvent
from aiops.sessions.projection import project_text
from aiops.skills import (
    SkillLoadError,
    SkillSpec,
    detect_loaded_skills,
    load_skill_catalog,
    match_signal_skills,
    render_signal_block,
)
from aiops.tools.registry import build_registry, read_only_names, select_tools, tool_name
from aiops.tracing import configure_tracing, tracing_callbacks

SUBAGENT_PROMPT = """你是主调查 Agent 委派的只读调查员。

只做取证和分析：查询指标、Kubernetes 资源、日志与 runbook，返回可引用的发现。
只核对委派的问题。先查最能区分假设的信号，取得能回答问题的证据后立即返回。
和主调查共享预算。优先复用已有观测，查询失败时换一个更直接的信号或说明缺失。
不要提出或执行任何写操作，不要修改假设或证据关系；这些属于主 Agent。
最终回复要列出关键观测、它们支持或反驳什么，以及仍未知的部分。
"""

ACTION_NEEDS_HUMAN = {
    "no_improvement": TerminationCode.ACTION_NO_IMPROVEMENT,
    "worsened": TerminationCode.ACTION_WORSENED,
    "unknown": TerminationCode.ACTION_UNKNOWN,
}


class LeaseConflict(RuntimeError):
    """同一任务已有驱动者；不得并发驱动同一 Agent。"""


class WriteIntentUnknown(RuntimeError):
    """存在未完成的写意图；不能接管后重放动作。"""


class TaskNotResumable(RuntimeError):
    pass


class _ConversationChatOpenAI(GatewayChatOpenAI):
    """允许会话直接回答，同时暴露 ToolStrategy 的报告工具。"""

    def bind_tools(self, tools, *, tool_choice=None, **kwargs):
        return super().bind_tools(
            tools, tool_choice="auto" if tool_choice == "any" else tool_choice, **kwargs
        )


class LangChainInvestigation:
    def __init__(
        self,
        *,
        settings: Settings,
        store: Store,
        dsn: str,
        incident: Incident,
        investigation: Investigation,
        toolbox: ToolboxProtocol,
        executor: ActionExecutor | None,
        runtime_path: Path | None = None,
        model: BaseChatModel | None = None,
        scope: RunScope | None = None,
    ) -> None:
        if settings.model_name is None:
            raise ValueError("未配置 VIGIL_MODEL_NAME")
        self._settings = settings
        self._knowledge_enabled = settings.knowledge_mcp_url is not None
        self._registry = build_registry(knowledge_mcp_enabled=self._knowledge_enabled)
        self._scope = scope
        self._store = store
        self._dsn = dsn
        self._incident = incident
        self._investigation = investigation
        self._investigation_id = investigation.id
        self._toolbox = toolbox
        self._executor = executor
        self._runtime_path = runtime_path or settings.runtime_path
        self._model = model or self._build_model(settings)
        subagent_name = (settings.subagent_model_name or "").strip()
        self._subagent_model = (
            self.build_model(settings, model_name=subagent_name) if subagent_name else None
        )
        self._guard = ReportErrorGuard()
        self._lease_owner = f"agent-{uuid.uuid4().hex[:10]}"
        configure_tracing(settings)
        self._callbacks = tracing_callbacks(settings)

    def _build_model(self, settings: Settings) -> ChatOpenAI:
        return self.build_model(
            settings,
            dialog=self._scope is not None and self._incident.trigger != "alert",
        )

    @staticmethod
    def build_model(
        settings: Settings, *, dialog: bool = False, model_name: str | None = None
    ) -> ChatOpenAI:
        api_key = (
            settings.model_api_key.get_secret_value().strip()
            if settings.model_api_key is not None
            else ""
        )
        model = _ConversationChatOpenAI if dialog else GatewayChatOpenAI
        return model(
            model=model_name or settings.model_name or "",
            disable_streaming=True,
            base_url=settings.model_base_url,
            # 本地网关不校验密钥；OpenAI SDK 仍要求非空字符串。
            api_key=api_key or "sk-vigil-local-no-auth",
            timeout=settings.model_timeout_seconds,
            # 关闭 provider 隐藏重试，重试统一由预算中间件管理。
            max_retries=0,
            temperature=0,
        )

    # ------------------------------------------------------------------ 装配

    async def _ensure_task(self) -> InvestigationTask:
        existing = await self._store.get_task(self._investigation_id)
        if existing is not None:
            return existing
        await self._store.create_task(
            InvestigationTask(
                investigation_id=self._investigation_id,
                phase=TaskPhase.RUNNING,
                runtime_version=AGENT_RUNTIME_VERSION,
                calendar_started_at=self._investigation.started_at,
            )
        )
        created = await self._store.get_task(self._investigation_id)
        if created is None:
            raise LookupError(f"任务记录创建失败：{self._investigation_id}")
        return created

    async def _open_context(self) -> tuple[InvestigationTask, AgentContext]:
        task = await self._ensure_task()
        ledger = BudgetLedger.restore(
            store=self._store,
            investigation_id=self._investigation_id,
            budget=self._investigation.budget,
            task=task,
        )
        context = AgentContext(
            store=self._store,
            incident=self._incident,
            investigation_id=self._investigation_id,
            window=self._incident.time_range,
            budget=ledger,
            toolbox=self._toolbox,
            executor=self._executor,
            runtime_path=self._runtime_path,
            max_observation_chars=self._settings.investigation_max_observation_chars,
            tool_timeout_seconds=self._settings.tool_timeout_seconds,
            model_reserve_seconds=float(self._settings.investigation_action_model_reserve_seconds),
            progress=Progress(recovered=task.recovered_at is not None),
            scope=self._scope,
        )
        return task, context

    def _skill_backend(self) -> SkillFilesystemBackend:
        return SkillFilesystemBackend(root_dir=str(self._settings.skills_path), virtual_mode=True)

    def _tool_prompt(self, prompt: str) -> str:
        return prompt + KNOWLEDGE_MCP_GUIDE if self._knowledge_enabled else prompt

    def _saver(self):
        """显式允许结构化报告类型；严格 msgpack 模式下也能恢复 checkpoint。"""
        return AsyncPostgresSaver.from_conn_string(
            self._dsn,
            serde=JsonPlusSerializer(allowed_msgpack_modules=[ReportDraft]),
        )

    def _build_subagent_app(self, catalog: Sequence[SkillSpec]):
        tools = select_tools(self._registry, read_only=True)
        allowed = read_only_names(self._registry) | {"read_file"}
        leaked = [name for name in (tool_name(tool) for tool in tools) if name not in allowed]
        if "request_action" in allowed or leaked:
            raise ReadOnlyViolation(f"子 Agent 工具越界：{leaked or ['request_action']}")
        backend = self._skill_backend()
        return create_agent(
            self._subagent_model or self._model,
            tools=tools,
            system_prompt=self._tool_prompt(SUBAGENT_PROMPT),
            middleware=[
                ReadOnlyGuardMiddleware(allowed),
                SkillReadMiddleware(catalog),
                BudgetMiddleware(
                    configured_timeout=self._settings.model_timeout_seconds,
                    max_retries=self._settings.model_max_retries,
                    subagent=True,
                    check_batch_active=check_delegation_active,
                ),
                FilesystemMiddleware(
                    backend=backend,
                    tools=["read_file"],
                    tool_token_limit_before_evict=None,
                    human_message_token_limit_before_evict=None,
                    offload_binary_content=False,
                ),
                SkillsMiddleware(backend=backend, sources=["/"]),
            ],
            context_schema=AgentContext,
        ).with_config({"recursion_limit": 100})

    def _build_graph(
        self,
        saver: BaseCheckpointSaver,
        catalog: Sequence[SkillSpec],
        signal_skills: Sequence[SkillSpec] = (),
    ):
        backend = self._skill_backend()
        side = self._scope is not None and self._scope.turn.lane == "side"
        subagent = (
            []
            if side
            else [
                SubAgentMiddleware(
                    backend=backend,
                    subagents=[
                        CompiledSubAgent(
                            name="general-purpose",
                            description=(
                                "只读调查员：可以查询指标、Kubernetes 资源、日志和 runbook，"
                                "返回证据与判断，但不能执行写操作。"
                            ),
                            runnable=build_task_runnable(
                                self._build_subagent_app(catalog),
                                catalog=catalog,
                                pinned=signal_skills,
                            ),
                        )
                    ],
                )
            ]
        )
        tools = select_tools(self._registry, read_only=True if side else None)
        prompt = SIDE_PROMPT if side else CONVERSATION_PROMPT if self._scope else SYSTEM_PROMPT
        # 会话 checkpoint 只序列化普通字典；收尾仍由 ReportDraft 严格验证。
        schema = ReportDraft.model_json_schema() if self._scope else ReportDraft
        return create_agent(
            self._model,
            tools=tools,
            system_prompt=self._tool_prompt(prompt),
            response_format=None
            if side
            else ToolStrategy(schema, handle_errors=self._guard.handle),
            middleware=[
                *([DialogueMiddleware()] if self._scope else []),
                *(
                    [ReadOnlyGuardMiddleware(read_only_names(self._registry) | {"read_file"})]
                    if side
                    else []
                ),
                ActionBatchMiddleware(is_stopped=delegation_stopped),
                *([DelegationMiddleware()] if self._scope is not None and not side else []),
                SkillReadMiddleware(catalog),
                BudgetMiddleware(
                    configured_timeout=self._settings.model_timeout_seconds,
                    max_retries=self._settings.model_max_retries,
                ),
                ProgressMiddleware(),
                FilesystemMiddleware(
                    backend=backend,
                    tools=["read_file"],
                    tool_token_limit_before_evict=None,
                    human_message_token_limit_before_evict=None,
                    offload_binary_content=False,
                ),
                SkillsMiddleware(backend=backend, sources=["/"]),
                *subagent,
            ],
            context_schema=AgentContext,
            checkpointer=saver,
        ).with_config({"recursion_limit": 200})

    def _config(self) -> dict[str, Any]:
        config: dict[str, Any] = {
            "configurable": {
                "thread_id": (
                    self._scope.turn.checkpoint_thread_id if self._scope else self._investigation_id
                )
            },
            "recursion_limit": 200,
        }
        if self._callbacks:
            config["callbacks"] = self._callbacks
        return config

    async def _load_skills(self, context: AgentContext) -> list[SkillSpec] | Report:
        try:
            return load_skill_catalog(self._settings.skills_path)
        except SkillLoadError as exc:
            logger.error("Skill 加载失败：{}", exc)
            return await self._abort(context, TerminationCode.SKILL_LOAD_FAILED, str(exc))

    async def _record_loaded_skills(self, catalog: Sequence[SkillSpec], result: dict) -> None:
        detected = detect_loaded_skills(result.get("messages") or [], catalog)
        if not detected:
            return
        saved = await self._store.get_investigation(self._investigation_id)
        existing = {item.name: item for item in (saved.skills if saved else [])}
        for spec in detected:
            existing.setdefault(spec.name, spec.usage(SkillTrigger.DESCRIPTION))
        await self._store.set_investigation_skills(self._investigation_id, list(existing.values()))

    async def _read_only_abort(self, context: AgentContext, exc: Exception) -> Report:
        detail = context.scope.project_text(str(exc)) if context.scope else str(exc)
        if context.scope is None:
            await self._audit_read_only_violation(self._store, detail)
        return await self._abort(context, TerminationCode.READ_ONLY_VIOLATION, detail)

    async def _audit_read_only_violation(self, ledger: Store, detail: str) -> None:
        await ledger.append_audit(
            [
                AuditEvent(
                    id=f"audit-{uuid.uuid4().hex[:12]}",
                    correlation_id=self._investigation_id,
                    actor="agent-runtime",
                    event="delegation.read_only_violation",
                    occurred_at=datetime.now(UTC),
                    payload={"detail": detail[:500]},
                )
            ]
        )

    async def _acquire_lease(self, task: InvestigationTask, *, resuming: bool) -> None:
        if not await self._store.acquire_task_lease(
            self._investigation_id, self._lease_owner, seconds=300
        ):
            raise LeaseConflict("同一调查已有运行中的驱动者")
        if resuming and task.phase is not TaskPhase.WAITING_APPROVAL:
            if await self._store.task_has_write_intent(self._investigation_id):
                await self._store.release_task_lease(self._investigation_id, self._lease_owner)
                raise WriteIntentUnknown("存在未完成的写意图，结果可能未知；不接管、不重放写请求")

    # ------------------------------------------------------------------ 运行

    async def run(self) -> Report:
        if self._scope is not None:
            raise ValueError("会话调查由 ConversationDriver 驱动")
        task, context = await self._open_context()
        if task.phase is TaskPhase.TERMINAL:
            return await self._report(context, model_summary_completed=True)
        if task.cancel_requested_at is not None:
            return await self._abort(context, TerminationCode.CANCELLED, "任务在启动前已被取消")
        await self._acquire_lease(task, resuming=False)
        try:
            catalog = await self._load_skills(context)
            if isinstance(catalog, Report):
                return catalog
            matched = match_signal_skills(catalog, self._incident)
            await self._store.set_investigation_skills(
                self._investigation_id,
                [spec.usage(SkillTrigger.SIGNAL) for spec in matched],
            )
            await context.budget.start()
            async with self._saver() as saver:
                await saver.setup()
                try:
                    graph = self._build_graph(saver, catalog, matched)
                except ReadOnlyViolation as exc:
                    return await self._read_only_abort(context, exc)
                result = await self._invoke(
                    graph,
                    {
                        "messages": [
                            HumanMessage(
                                initial_message(
                                    self._incident.model_dump(mode="json"),
                                    context.budget.remaining(),
                                )
                                + render_signal_block(matched)
                            )
                        ]
                    },
                    context,
                )
                if isinstance(result, Report):
                    return result
                await self._record_loaded_skills(catalog, result)
                return await self._finish_graph(graph, result, context)
        finally:
            await self._store.release_task_lease(self._investigation_id, self._lease_owner)

    async def resume(self, *, proposal_id: str, decision: str, actor: str = "operator") -> Report:
        if self._scope is not None:
            raise ValueError("会话调查从持久化卡片决定恢复")
        task = await self._store.get_task(self._investigation_id)
        if task is None:
            raise TaskNotResumable("该调查不是单 Agent 任务，没有可恢复的 checkpoint")
        if task.phase is TaskPhase.TERMINAL:
            raise TaskNotResumable(f"任务已结束：{task.outcome}")
        await self._acquire_lease(task, resuming=True)
        try:
            _, context = await self._open_context()
            if task.cancel_requested_at is not None:
                return await self._abort(
                    context, TerminationCode.CANCELLED, "任务已被取消，不恢复执行"
                )
            catalog = await self._load_skills(context)
            if isinstance(catalog, Report):
                return catalog
            matched = match_signal_skills(catalog, self._incident)
            if task.phase is TaskPhase.WAITING_APPROVAL:
                await self._store.resume_task(self._investigation_id)
            await context.budget.start()
            async with self._saver() as saver:
                await saver.setup()
                try:
                    graph = self._build_graph(saver, catalog, matched)
                except ReadOnlyViolation as exc:
                    return await self._read_only_abort(context, exc)
                state = await graph.aget_state(self._config())
                if not state.interrupts:
                    raise TaskNotResumable("没有待恢复的中断点；任务可能在运行中崩溃，需人工核实")
                result = await self._invoke(
                    graph,
                    Command(
                        resume={
                            "proposal_id": proposal_id,
                            "decision": decision,
                            "actor": actor,
                        }
                    ),
                    context,
                )
                if isinstance(result, Report):
                    return result
                await self._record_loaded_skills(catalog, result)
                return await self._finish_graph(graph, result, context)
        finally:
            await self._store.release_task_lease(self._investigation_id, self._lease_owner)

    async def run_conversation(
        self, saver: SessionCheckpointer
    ) -> tuple[SessionEvent, SessionEvent | None]:
        """从本轮已提交的根状态继续，返回结果事件和可能存在的审批卡片。"""
        scope = self._scope
        if scope is None:
            raise ValueError("缺少会话运行范围")
        task, context = await self._open_context()
        if scope.turn.lane == "main" and (failure := await recover_delegations(context)):
            await self._invoke(None, None, context, recovered_failure=failure)
            return context.progress.result_event, None
        if task.cancel_requested_at is not None:
            await self._abort(context, TerminationCode.CANCELLED, "任务收到取消请求")
            return context.progress.result_event, None
        catalog = await self._load_skills(context)
        if isinstance(catalog, Report):
            return context.progress.result_event, None
        matched = match_signal_skills(catalog, self._incident) if scope.turn.lane == "main" else []
        graph = self._build_graph(saver, catalog, matched)
        config = self._config()
        last = await saver.aget_tuple(config)
        if last is None or last.metadata.get(TURN_ID_METADATA) != scope.turn.id:
            first = await scope.sessions.get_input(scope.turn.first_input_id)
            if first is None:
                raise LookupError("轮次缺少首条输入")
            frame = (
                f"本轮查询范围：{context.cluster}/{context.namespace}。"
                "此前工具消息和证据属于各自轮次，回答当前状态请重新查询。"
                + render_signal_block(matched)
            )
            if scope.turn.lane == "side":
                history = await paused_history(scope, self._store)
                frame += "\n暂停点之前的会话和观测摘要：\n" + "\n".join(history)
            payload = {
                "messages": [
                    HumanMessage(id=f"vigil-turn-{scope.turn.id}", content=frame),
                    input_message(first.id, first.text),
                ],
                INPUT_IDS_CHANNEL: [first.id],
                PUBLIC_EVENTS_CHANNEL: [
                    ("skill", spec.public_event(SkillTrigger.SIGNAL)) for spec in matched
                ],
            }
        else:
            state = await graph.aget_state(config)
            if state.interrupts:
                command, waiting = await self._card_resume(context, task, state.interrupts)
                if waiting is not None:
                    return waiting
                payload = command
            elif state.next:
                payload = None
            else:
                return await self._finish_conversation(graph, state.values, context)
        await context.budget.start()
        result = await self._invoke(graph, payload, context)
        if isinstance(result, Report):
            return context.progress.result_event, None
        return await self._finish_conversation(graph, result, context)

    async def _card_resume(self, context: AgentContext, task: InvestigationTask, interrupts):
        scope = self._scope
        if len(interrupts) != 1 or scope.turn.lane != "main":
            raise RuntimeError("主线必须停在唯一的卡片中断点")
        interrupted = interrupts[0]
        proposal_id = interrupted.value["proposal_id"]
        executor = context.executor
        if not isinstance(executor, CardActions):
            raise RuntimeError("恢复卡片需要支持会话租约的动作执行器")
        await context.ensure_active()
        attempt = await executor.read_action_attempt(proposal_id)
        proposal = await self._store.get_proposal(proposal_id)
        if proposal is None or proposal.investigation_id != self._investigation_id:
            raise RuntimeError("卡片与当前调查的关联失效")
        approval = await executor.get_card_decision(proposal_id, session_id=scope.turn.session_id)
        token = resume_token(proposal, attempt, approval)
        if token is None:
            return None, await self._publish_pause(context, proposal_id)

        async with scope.transaction() as tx:
            if task.phase is TaskPhase.WAITING_APPROVAL:
                await tx.ledger.resume_task(self._investigation_id)
            if tx.turn.state == "awaiting_approval":
                await tx.set_turn_state("running")
        return Command(
            resume={
                interrupted.id: {
                    "proposal_id": proposal_id,
                    "decision_id": token,
                }
            }
        ), None

    async def _publish_pause(
        self, context: AgentContext, proposal_id: str
    ) -> tuple[SessionEvent, SessionEvent]:
        scope = self._scope
        await context.ensure_active()
        # 先确认 LangGraph 已返回并完成 checkpoint 和 pending writes，发布可幂等重试。
        card = await context.executor.publish_card(
            proposal_id, lease=scope.lease, turn_id=scope.turn.id
        )
        async with scope.transaction() as tx:
            if tx.turn.state == "running":
                event = await tx.append_event(
                    "result",
                    {
                        "status": "awaiting_approval",
                        "summary": "等待人工审批",
                        "exit_code": 3,
                        "schema_version": 1,
                        "card_id": proposal_id,
                        "investigation_id": self._investigation_id,
                        "lane": "main",
                    },
                )
                await tx.set_turn_state("awaiting_approval")
                return event, card

        async for event in events(scope.sessions, scope.turn.session_id, after_seq=card.seq):
            if (
                event.type == "result"
                and event.turn_id == scope.turn.id
                and (event.payload.get("card_id") == proposal_id)
            ):
                return event, card
        raise RuntimeError("已暂停的轮次缺少结果事件")

    async def _finish_conversation(
        self, graph, result: dict[str, Any], context: AgentContext
    ) -> tuple[SessionEvent, SessionEvent | None]:
        scope = self._scope
        while True:
            interrupts = result.get("__interrupt__", ())
            if interrupts:
                return await self._publish_pause(context, interrupts[0].value["proposal_id"])
            messages = result.get("messages") or []
            start = next(
                (i for i, m in enumerate(messages) if m.id == f"vigil-turn-{scope.turn.id}"), 0
            )
            answer = next(
                (
                    text
                    for m in reversed(messages[start:])
                    if isinstance(m, AIMessage)
                    and not m.tool_calls
                    and (text := public_model_text(m)).strip()
                ),
                "",
            )
            raw = result.get("structured_response")
            draft = None
            problems = []
            if raw is not None:
                try:
                    draft = ReportDraft.model_validate(raw)
                except ValidationError:
                    problems = ["结构化报告的字段或类型无效"]
                else:
                    problems = await self._validate_draft(draft, context)
            if draft is not None and not problems:
                await self._decide_outcome(context, draft)
                return context.progress.result_event, None

            requests = await self._store.list_tool_requests(self._investigation_id)
            investigation = self._incident.trigger == "alert" or any(
                item.tool in {"manage_hypotheses", "assess_evidence", "request_action"}
                for item in requests
                if item.state is not ToolRequestState.RUNNING
            )
            if raw is None and answer and (scope.turn.lane == "side" or not investigation):
                await self._complete(
                    context,
                    draft=None,
                    outcome=TaskOutcome.INCONCLUSIVE,
                    code=TerminationCode.INSUFFICIENT_EVIDENCE,
                    conclusion=None,
                    detail=answer,
                )
                return context.progress.result_event, None

            correction_id = f"vigil-report-correction-{scope.turn.id}"
            if scope.turn.lane == "side" or any(m.id == correction_id for m in messages):
                await self._abort(
                    context, TerminationCode.INVALID_REPORT, "本轮未生成有效回答或报告"
                )
                return context.progress.result_event, None
            if context.budget.phase == "idle":
                await context.budget.start()
            text = correction_message(problems) if problems else missing_report_message()
            result = await self._invoke(
                graph, {"messages": [HumanMessage(id=correction_id, content=text)]}, context
            )
            if isinstance(result, Report):
                return context.progress.result_event, None

    async def _invoke(
        self, graph, payload, context: AgentContext, *, recovered_failure: Exception | None = None
    ) -> dict[str, Any] | Report:
        """执行一次图调用，在转换终态前等待同批委派退出。"""
        token = CURRENT_CONTEXT.set(context)
        runtime = (
            DelegationRuntime(
                self._settings.delegation_max_total, self._settings.delegation_max_concurrent
            )
            if self._scope is not None and self._scope.turn.lane == "main"
            else None
        )
        runtime_token = CURRENT_RUNTIME.set(runtime)
        try:
            try:
                try:
                    if recovered_failure is not None:
                        raise recovered_failure
                    if self._scope is not None:
                        return await graph.ainvoke(
                            payload, self._config(), context=context, durability="sync"
                        )
                    return await graph.ainvoke(payload, self._config(), context=context)
                finally:
                    if runtime is not None:
                        await runtime.close()
            except (LeaseLost, SessionClosed, DatabaseError, AwaitingActionReceipt):
                raise
            except asyncio.CancelledError:
                if runtime is not None:
                    try:
                        await recover_delegations(context, runtime.executions)
                    except (LeaseLost, SessionClosed):
                        pass
                raise
            except Exception:
                if runtime is not None:
                    await recover_delegations(context, runtime.executions)
                raise
        except (LeaseLost, SessionClosed, DatabaseError, AwaitingActionReceipt):
            if self._scope is not None:
                raise
            return await self._abort(context, TerminationCode.STORE_FAILURE, "数据库操作失败")
        except RunCancelled:
            return await self._abort(context, TerminationCode.CANCELLED, "任务收到取消请求")
        except BudgetExhausted as exc:
            if self._scope is not None:
                observations = await self._store.list_observations(self._investigation_id)
                observed = [item for item in observations if item.status is ObservationStatus.OK]
                detail = f"预算耗尽（{exc.item}），结论不完整。已取得 {len(observed)} 条有效观测。"
                if observed:
                    detail += (
                        " 最近观测："
                        + "、".join(
                            f"{item.source} {item.time_range.end.isoformat()}"
                            for item in observed[-3:]
                        )
                        + "。"
                    )
                if context.progress.recovered:
                    detail += " 动作验证已记录业务恢复。"
                return await self._complete(
                    context,
                    draft=None,
                    outcome=(
                        TaskOutcome.RECOVERED
                        if context.progress.recovered
                        else TaskOutcome.INCONCLUSIVE
                    ),
                    code=TerminationCode.BUDGET_EXHAUSTED,
                    conclusion=None,
                    model_summary_completed=False,
                    detail=detail,
                )
            if context.progress.recovered:
                return await self._complete(
                    context,
                    draft=None,
                    outcome=TaskOutcome.RECOVERED,
                    code=TerminationCode.BUSINESS_RECOVERED,
                    conclusion=None,
                    model_summary_completed=False,
                    detail=f"业务已恢复，但预算耗尽后未完成模型总结：{exc.item}",
                )
            return await self._abort(
                context, TerminationCode.BUDGET_EXHAUSTED, f"预算耗尽：{exc.item}"
            )
        except NoProgress:
            if context.progress.recovered:
                return await self._complete(
                    context,
                    draft=None,
                    outcome=TaskOutcome.RECOVERED,
                    code=TerminationCode.BUSINESS_RECOVERED,
                    conclusion=None,
                    model_summary_completed=False,
                    detail="模型收尾未完成：连续三个轮次没有新进展",
                )
            if self._scope is not None:
                return await self._abort(
                    context,
                    TerminationCode.NO_PROGRESS,
                    "本轮未能生成回答。模型连续三轮未取得新进展。",
                )
            return await self._complete(
                context,
                draft=None,
                outcome=TaskOutcome.INCONCLUSIVE,
                code=TerminationCode.NO_PROGRESS,
                conclusion=None,
                model_summary_completed=False,
                detail="连续三个模型轮次没有新观测、有效假设变更或动作状态变化",
            )
        except ModelFailure as exc:
            if context.progress.recovered:
                return await self._complete(
                    context,
                    draft=None,
                    outcome=TaskOutcome.RECOVERED,
                    code=TerminationCode.BUSINESS_RECOVERED,
                    conclusion=None,
                    model_summary_completed=False,
                    detail=f"模型收尾失败：{exc}",
                )
            return await self._abort(context, TerminationCode.MODEL_FAILURE, str(exc))
        except ReadOnlyViolation as exc:
            return await self._read_only_abort(context, exc)
        except UngroundedAction as exc:
            return await self._abort(context, TerminationCode.UNGROUNDED_ACTION, str(exc))
        except InvalidReport as exc:
            if context.progress.recovered:
                return await self._complete(
                    context,
                    draft=None,
                    outcome=TaskOutcome.RECOVERED,
                    code=TerminationCode.BUSINESS_RECOVERED,
                    conclusion=None,
                    model_summary_completed=False,
                    detail=str(exc),
                )
            return await self._complete(
                context,
                draft=None,
                outcome=TaskOutcome.INCONCLUSIVE,
                code=TerminationCode.INVALID_REPORT,
                conclusion=None,
                model_summary_completed=False,
                detail=str(exc),
            )
        except Exception as exc:  # noqa: BLE001 - 运行故障必须落成可追踪终态
            logger.exception("Agent 运行异常：{}", exc.__class__.__name__)
            return await self._abort(
                context,
                TerminationCode.RUNTIME_ERROR,
                f"运行时异常：{exc.__class__.__name__}",
            )
        finally:
            CURRENT_RUNTIME.reset(runtime_token)
            CURRENT_CONTEXT.reset(token)

    async def _finish_graph(self, graph, result: dict[str, Any], context: AgentContext) -> Report:
        if result.get("__interrupt__"):
            await context.budget.pause()
            return await self._report(context, model_summary_completed=True)

        draft: ReportDraft | None = result.get("structured_response")
        problems = await self._validate_draft(draft, context) if draft else []
        if draft is not None and problems:
            try:
                context.budget.check_model_budget()
            except BudgetExhausted as exc:
                return await self._abort(
                    context, TerminationCode.BUDGET_EXHAUSTED, f"预算耗尽：{exc.item}"
                )
            result = await self._invoke(
                graph,
                {"messages": [HumanMessage(correction_message(problems))]},
                context,
            )
            if isinstance(result, Report):
                return result
            if result.get("__interrupt__"):
                await context.budget.pause()
                return await self._report(context, model_summary_completed=True)
            draft = result.get("structured_response")
            problems = await self._validate_draft(draft, context) if draft else ["缺少结构化报告"]

        if draft is None:
            try:
                context.budget.check_model_budget()
            except BudgetExhausted:
                pass
            else:
                result = await self._invoke(
                    graph, {"messages": [HumanMessage(missing_report_message())]}, context
                )
                if isinstance(result, Report):
                    return result
                if result.get("__interrupt__"):
                    await context.budget.pause()
                    return await self._report(context, model_summary_completed=True)
                draft = result.get("structured_response")
                problems = await self._validate_draft(draft, context) if draft else []

        if draft is None or problems:
            detail = "；".join(problems) if problems else "模型没有提交结构化报告"
            if context.progress.recovered:
                return await self._complete(
                    context,
                    draft=None,
                    outcome=TaskOutcome.RECOVERED,
                    code=TerminationCode.BUSINESS_RECOVERED,
                    conclusion=None,
                    model_summary_completed=False,
                    detail=detail,
                )
            return await self._complete(
                context,
                draft=None,
                outcome=TaskOutcome.INCONCLUSIVE,
                code=TerminationCode.INVALID_REPORT,
                conclusion=None,
                model_summary_completed=False,
                detail=detail,
            )
        return await self._decide_outcome(context, draft)

    async def _validate_draft(self, draft: ReportDraft, context: AgentContext) -> list[str]:
        problems: list[str] = []
        observations = {
            item.id: item for item in await self._store.list_observations(self._investigation_id)
        }
        hypotheses = {
            item.id: item for item in await self._store.list_hypotheses(self._investigation_id)
        }
        relations = await self._store.list_hypothesis_evidence(self._investigation_id)
        for hypothesis_id in draft.candidate_hypothesis_ids:
            hypothesis = hypotheses.get(hypothesis_id)
            if hypothesis is None:
                problems.append(f"引用了不存在的假设：{hypothesis_id}")
                continue
            links = [item for item in relations if item.hypothesis_id == hypothesis_id]
            if hypothesis.status.value == "supported" and not any(
                item.relation == "supporting" for item in links
            ):
                problems.append(f"假设 {hypothesis_id} 标记 supported 但没有支持观测")
            if hypothesis.status.value == "refuted" and not any(
                item.relation == "refuting" for item in links
            ):
                problems.append(f"假设 {hypothesis_id} 标记 refuted 但没有反驳观测")
        if draft.root_cause_confirmed:
            if not draft.conclusion.strip():
                problems.append("root_cause_confirmed=true 但 conclusion 为空")
            if not draft.supporting_observation_ids:
                problems.append("根因候选必须引用至少一条支持观测")
            if not draft.evidence_boundary.strip():
                problems.append("根因候选必须写明证据边界")
        for observation_id in [
            *draft.supporting_observation_ids,
            *draft.contradictory_observation_ids,
        ]:
            item = observations.get(observation_id)
            if item is None:
                problems.append(f"引用了不存在的观测：{observation_id}")
            elif item.source == "knowledge":
                problems.append(f"知识库参考资料（含 runbook）不能作为根因证据：{observation_id}")
            elif item.status is not ObservationStatus.OK:
                problems.append(f"观测 {observation_id} 没有取到数据，不能作为证据")
        return problems

    async def _decide_outcome(self, context: AgentContext, draft: ReportDraft) -> Report:
        context.progress.needs_human = list(draft.needs_human)
        task = await self._store.get_task(self._investigation_id)
        recovered = context.progress.recovered or (
            task is not None and task.recovered_at is not None
        )
        action_outcome = await self._last_action_outcome()
        conclusion = draft.conclusion if draft.root_cause_confirmed else None
        if recovered:
            return await self._complete(
                context,
                draft=draft,
                outcome=TaskOutcome.RECOVERED,
                code=TerminationCode.BUSINESS_RECOVERED,
                conclusion=conclusion,
            )
        if action_outcome in ACTION_NEEDS_HUMAN:
            return await self._complete(
                context,
                draft=draft,
                outcome=TaskOutcome.NEEDS_HUMAN,
                code=ACTION_NEEDS_HUMAN[action_outcome],
                conclusion=conclusion,
            )
        if draft.root_cause_confirmed:
            return await self._complete(
                context,
                draft=draft,
                outcome=TaskOutcome.DIAGNOSIS_ONLY,
                code=TerminationCode.NO_APPLICABLE_ACTION,
                conclusion=draft.conclusion,
            )
        return await self._complete(
            context,
            draft=draft,
            outcome=TaskOutcome.INCONCLUSIVE,
            code=TerminationCode.INSUFFICIENT_EVIDENCE,
            conclusion=None,
        )

    async def _last_action_outcome(self) -> str | None:
        proposals = await self._store.list_proposals_for_investigation(self._investigation_id)
        for proposal in reversed(proposals):
            attempt = await self._store.get_attempt(proposal.id)
            if attempt is None:
                continue
            outcome = (attempt.verification or {}).get("outcome")
            return str(outcome) if outcome else None
        return None

    async def _complete(
        self,
        context: AgentContext,
        *,
        draft: ReportDraft | None,
        outcome: TaskOutcome,
        code: TerminationCode,
        conclusion: str | None,
        model_summary_completed: bool = True,
        detail: str = "",
    ) -> Report:
        finished_at = datetime.now(UTC)
        if conclusion:
            status = InvestigationStatus.COMPLETED
            termination_reason = None
        elif outcome is TaskOutcome.RECOVERED:
            status = InvestigationStatus.INCONCLUSIVE
            termination_reason = "业务已恢复，但未形成可引用的根因候选"
        else:
            status = InvestigationStatus.INCONCLUSIVE
            termination_reason = detail or "证据不足，未形成根因候选"
        answer = draft.conclusion if draft is not None else detail
        return await self._finalize(
            context,
            status=status,
            outcome=outcome,
            code=code,
            detail=detail,
            finished_at=finished_at,
            conclusion=conclusion,
            termination_reason=termination_reason,
            answer=answer,
            model_summary_completed=model_summary_completed,
            draft=draft,
        )

    async def _abort(
        self, context: AgentContext | None, code: TerminationCode, detail: str
    ) -> Report:
        if context is None:
            _, context = await self._open_context()
        return await self._finalize(
            context,
            status=InvestigationStatus.ABORTED,
            outcome=TaskOutcome.ABORTED,
            code=code,
            detail=detail,
            finished_at=datetime.now(UTC),
            conclusion=None,
            termination_reason=detail,
            answer="",
            model_summary_completed=False,
        )

    async def _finalize(
        self,
        context: AgentContext,
        *,
        status: InvestigationStatus,
        outcome: TaskOutcome,
        code: TerminationCode,
        detail: str,
        finished_at: datetime,
        conclusion: str | None,
        termination_reason: str | None,
        answer: str,
        model_summary_completed: bool,
        draft: ReportDraft | None = None,
    ) -> Report:
        project = self._scope.project_text if self._scope is not None else project_text
        advisory_summary = None
        business_impact = None
        notify_targets = []
        if draft is not None:
            if not draft.root_cause_confirmed:
                advisory_summary = project(draft.conclusion.strip()) or None
            business_impact = project(draft.business_impact.strip()) or None
            notify_targets = [
                project(item.strip()) for item in draft.notify_targets if item.strip()
            ]
        side_question = ""
        if self._scope is not None and self._scope.turn.lane == "side":
            first = await self._scope.sessions.get_input(self._scope.turn.first_input_id)
            if first is not None:
                side_question = self._scope.project_text(first.text)
        async with context.budget.lock, context.ledger() as (ledger, tx):
            if tx is not None or status is not InvestigationStatus.ABORTED:
                await context.budget.pause(ledger=ledger)
            await ledger.set_investigation_status(
                self._investigation_id,
                status,
                conclusion=conclusion,
                termination_reason=termination_reason,
                finished_at=finished_at,
            )
            await ledger.finish_task(
                self._investigation_id,
                outcome=outcome,
                termination_code=code.value,
                finished_at=finished_at,
            )
            await self._audit(status, outcome, code, detail, ledger=ledger)
            if tx is not None:
                if code is TerminationCode.READ_ONLY_VIOLATION:
                    await self._audit_read_only_violation(ledger, detail)
                exit_code = (
                    4
                    if code is TerminationCode.BUDGET_EXHAUSTED
                    else (1 if status is InvestigationStatus.ABORTED else 0)
                )
                summary = advisory_summary or project(answer or detail or "本轮完成")
                if answer and exit_code in (0, 4):
                    await tx.append_event(
                        "message", {"role": "assistant", "text": summary, "lane": tx.turn.lane}
                    )
                result = {
                    "schema_version": 1,
                    "status": (
                        "budget_exhausted"
                        if exit_code == 4
                        else "failed"
                        if exit_code
                        else "completed"
                    ),
                    "summary": summary,
                    "conclusion": project(conclusion) if conclusion is not None else None,
                    "advisory_summary": advisory_summary,
                    "business_impact": business_impact,
                    "notify_targets": notify_targets,
                    "exit_code": exit_code,
                    "investigation_id": self._investigation_id,
                    "termination_code": code.value,
                    "lane": tx.turn.lane,
                }
                if tx.turn.lane == "main":
                    delegations = await ledger.list_delegations(self._investigation_id)
                    if delegations:
                        observations = await ledger.list_observations(self._investigation_id)
                        public = public_delegation_payloads(delegations, observations)
                        project = self._scope.project_text
                        for item in public:
                            item["objective"] = project(item["objective"])
                            if item["model"] is not None:
                                item["model"] = project(item["model"])
                            item["skills"] = [project(name) for name in item["skills"]]
                        result["delegations"] = public
                if tx.turn.lane == "side" and exit_code != 1:
                    result["side_question"] = side_question
                    # 旁路开始时的待审批先于预算退出；真实的预算终止仍可从代码读取。
                    result["exit_code"] = 3
                context.progress.result_event = await tx.append_event("result", result)
                await tx.set_turn_state("aborted" if exit_code == 1 else "completed")
        return await self._report(
            context,
            model_summary_completed=model_summary_completed,
            advisory_summary=advisory_summary,
            business_impact=business_impact,
            notify_targets=notify_targets,
        )

    async def _audit(self, status, outcome, code, detail: str, *, ledger: Store) -> None:
        await ledger.append_audit(
            [
                AuditEvent(
                    id=f"audit-{uuid.uuid4().hex[:12]}",
                    correlation_id=self._investigation_id,
                    actor="agent-runtime",
                    event=f"investigation.{status.value}",
                    occurred_at=datetime.now(UTC),
                    payload={
                        "outcome": outcome.value,
                        "termination_code": code.value,
                        "detail": detail[:500],
                        "runtime_version": AGENT_RUNTIME_VERSION,
                    },
                )
            ]
        )

    # ------------------------------------------------------------------ 报告

    async def _report(
        self,
        context: AgentContext,
        *,
        model_summary_completed: bool,
        advisory_summary: str | None = None,
        business_impact: str | None = None,
        notify_targets: list[str] | None = None,
    ) -> Report:
        saved = await self._store.get_investigation(self._investigation_id)
        if saved is None:
            raise LookupError(f"调查不存在：{self._investigation_id}")
        task = await self._store.get_task(self._investigation_id)
        hypotheses = await self._store.list_hypotheses(self._investigation_id)
        observations = await self._store.list_observations(self._investigation_id)
        relations = await self._store.list_hypothesis_evidence(self._investigation_id)
        tools = await self._store.list_tool_requests(self._investigation_id)
        delegations = await self._store.list_delegations(self._investigation_id)
        proposals = await self._store.list_proposals_for_investigation(self._investigation_id)
        latest = proposals[-1] if proposals else None
        prediction = None
        if latest is not None and latest.prediction:
            attempt = await self._store.get_attempt(latest.id)
            verification = (attempt.verification if attempt else None) or {}
            prediction = {
                "proposal_id": latest.id,
                "purpose": latest.purpose.value,
                "prediction": latest.prediction,
                "observation_conditions": latest.observation_conditions,
                "observation_window_seconds": latest.observation_window_seconds,
                "outcome": verification.get("outcome"),
                "outcome_reason": verification.get("outcome_reason"),
            }
        needs_human = list(context.progress.needs_human)
        for proposal in proposals:
            attempt = await self._store.get_attempt(proposal.id)
            if attempt is None:
                continue
            if attempt.status in {AttemptStatus.FAILED, AttemptStatus.UNKNOWN} and (
                proposal.status in {ProposalStatus.FAILED, ProposalStatus.UNKNOWN}
            ):
                needs_human.append(
                    f"{proposal.id}: 执行结果 {(attempt.verification or {}).get('outcome')}"
                )
        task_payload = None
        if task is not None:
            task_payload = {
                "phase": task.phase.value,
                "outcome": task.outcome.value if task.outcome else None,
                "termination_code": task.termination_code,
                "runtime_version": task.runtime_version,
                "proposal_id": task.proposal_id,
                "no_progress_rounds": task.no_progress_rounds,
                "recovered_at": task.recovered_at.isoformat() if task.recovered_at else None,
                "investigation_seconds": round(task.investigation_seconds, 1),
                "action_seconds": round(task.action_seconds, 1),
                "calendar_seconds": round(context.budget.calendar_seconds(), 1),
                "used_model_calls": task.used_model_calls,
                "used_tool_calls": task.used_tool_calls,
            }
        return Report(
            investigation_id=self._investigation_id,
            status=saved.status,
            conclusion=saved.conclusion,
            termination_reason=saved.termination_reason,
            hypotheses=[
                {
                    "id": item.id,
                    "parent_id": item.parent_id,
                    "statement": item.statement,
                    "status": item.status.value,
                    "update_reason": item.update_reason,
                }
                for item in hypotheses
            ],
            evidence_count=len(observations),
            tool_call_count=len(tools),
            proposal_id=latest.id if latest else None,
            task=task_payload,
            action_ids=[item.id for item in proposals],
            relations=[
                {
                    "hypothesis_id": item.hypothesis_id,
                    "observation_id": item.observation_id,
                    "relation": item.relation,
                    "rationale": item.rationale,
                }
                for item in relations
            ],
            observations=[
                {
                    "id": item.id,
                    "source": item.source,
                    "status": item.status.value,
                    "summary": item.summary[:300],
                    "raw_ref": item.raw_ref,
                }
                for item in observations
            ],
            skills=[item.model_dump(mode="json") for item in saved.skills],
            delegations=delegation_payloads(delegations, observations),
            remaining_budget=context.budget.remaining(),
            needs_human=needs_human,
            prediction=prediction,
            model_summary_completed=model_summary_completed,
            advisory_summary=advisory_summary,
            business_impact=business_impact,
            notify_targets=notify_targets or [],
        )


__all__ = ["LangChainInvestigation", "LeaseConflict", "Report", "TaskNotResumable"]
