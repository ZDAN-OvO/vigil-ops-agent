import { Collapsible } from "@base-ui/react/collapsible";
import { type ReactNode, useCallback, useLayoutEffect, useRef, useState } from "react";
import type { KnowledgeType, ObservationEvent, PublicDelegation } from "./api";
import type {
  EvidenceEvent, Hypothesis, InvestigationProcess, ObservationLookup, SkillEvent,
} from "./conversation-projection";
import { Stamp, time } from "./ui";

const tools: Record<string, string> = {
  "prometheus.query_range": "查询时序指标",
  "kubernetes.list_deployments": "查询 Deployment",
  "kubernetes.list_pods": "查询 Pod",
  "kubernetes.list_events": "查询 Kubernetes 事件",
  "kubernetes.list_services": "查询 Service",
  "kubernetes.list_logs": "查询 Pod 日志",
  "knowledge.list_runbooks": "查找 Runbook",
  "knowledge.get_runbook": "读取 Runbook",
};

const knowledgeTools = {
  "knowledge.search": "知识库检索",
  "knowledge.get_chunk": "回查知识原文",
};
type KnowledgeTool = keyof typeof knowledgeTools;

const knowledgeTypes: Record<string, string> = {
  business_knowledge: "业务知识",
  operation_constraint: "操作约束",
  runbook: "运维手册",
  incident_postmortem: "故障复盘",
} satisfies Record<KnowledgeType, string>;

function knowledgeTypeLabel(type: string) {
  return Object.hasOwn(knowledgeTypes, type) ? knowledgeTypes[type] : type;
}

const toolStates = {
  running: ["正在查询", "gold"], ok: ["已完成", "ok"], empty: ["无数据", "dim"],
  error: ["查询失败", "danger"], rejected: ["未执行", "warn"], incomplete: ["查询未完成", "warn"],
  no_match: ["无匹配知识", "dim"], denied: ["拒绝读取", "warn"],
};

const laneLabel = (lane?: string) => lane === "main" ? "主线" : lane === "side" ? "旁路" : "来源未记录";

function Detail({ label, children }: { label: string; children: ReactNode }) {
  return <><dt className="stamp">{label}</dt><dd>{children}</dd></>;
}

type KnowledgeChunk = Record<string, unknown> & { chunk_id: string };
type KnowledgeResult =
  | { status: "ok"; chunks: KnowledgeChunk[] }
  | { status: "no_match" }
  | { status: "denied"; code?: string };

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function isKnowledgeChunk(value: unknown): value is KnowledgeChunk {
  return isRecord(value) && typeof value.chunk_id === "string" && value.chunk_id.length > 0;
}

function readKnowledgeResult(tool: KnowledgeTool, value: unknown): KnowledgeResult | undefined {
  if (typeof value === "string") {
    try {
      value = JSON.parse(value);
    } catch {
      // 历史结果可能是纯文本，超过公开长度的 JSON 也可能被截断。
      return undefined;
    }
  }
  if (!isRecord(value)) return undefined;

  if (tool === "knowledge.search" && Array.isArray(value.hits)) {
    if (value.status === "no_match" && value.hits.length === 0) return { status: "no_match" };
    if (value.status === "ok" && value.hits.length > 0 && value.hits.every(isKnowledgeChunk)) {
      return { status: "ok", chunks: value.hits };
    }
  }
  if (tool === "knowledge.get_chunk") {
    if (value.status === "ok" && isKnowledgeChunk(value.chunk)) return { status: "ok", chunks: [value.chunk] };
    if (value.status === "denied" && value.chunk === null) {
      return { status: "denied", code: typeof value.code === "string" ? value.code : undefined };
    }
  }
  return undefined;
}

function KnowledgeChunks({ chunks, open }: { chunks: KnowledgeChunk[]; open: boolean }) {
  return <div className="knowledge-result">
    <p className="muted">知识库内容仅供参考。</p>
    <ul className="knowledge-chunks" role="list">
      {chunks.map((chunk, index) => <li key={`${chunk.chunk_id}:${index}`}>
        <dl className="investigation-fields">
          {typeof chunk.source === "string" && <Detail label="来源文档">{chunk.source}</Detail>}
          {typeof chunk.section_or_page === "string" && <Detail label="章节或页码">{chunk.section_or_page}</Detail>}
          {typeof chunk.knowledge_type === "string" &&
            <Detail label="知识类型">{knowledgeTypeLabel(chunk.knowledge_type)}</Detail>}
          {typeof chunk.document_id === "string" && <Detail label="文档标识">{chunk.document_id}</Detail>}
          {typeof chunk.version_id === "string" && <Detail label="版本标识">{chunk.version_id}</Detail>}
          <Detail label="块标识">{chunk.chunk_id}</Detail>
          {typeof chunk.score === "number" && Number.isFinite(chunk.score) && <Detail label="得分">{chunk.score}</Detail>}
        </dl>
        {typeof chunk.content === "string" && chunk.content.length > 0
          ? <pre tabIndex={open ? 0 : undefined}>{chunk.content}</pre>
          : <p className="muted">原文未记录</p>}
      </li>)}
    </ul>
  </div>;
}

function describeObservation(event: ObservationEvent, finished?: boolean) {
  const status = event.status === "running" && finished ? "incomplete" : event.status;
  const knowledgeTool: KnowledgeTool | undefined = event.tool === "knowledge.search" || event.tool === "knowledge.get_chunk"
    ? event.tool : undefined;
  const knowledge = knowledgeTool && (status === "ok" || status === "empty" || status === undefined)
    ? readKnowledgeResult(knowledgeTool, event.observation) : undefined;
  const knowledgeState = knowledge?.status === "no_match" || knowledge?.status === "denied"
    ? knowledge.status : undefined;
  const displayStatus = knowledgeState ?? status;
  const [state, color] = displayStatus ? toolStates[displayStatus] ?? ["状态未记录", "dim"] : ["状态未记录", "dim"];
  return {
    status, displayStatus, state, color, knowledgeTool, knowledge,
    tool: knowledgeTool ? knowledgeTools[knowledgeTool] : tools[event.tool ?? ""] ?? "只读查询",
    summary: !knowledgeState && status !== "incomplete" && event.summary !== state ? event.summary : undefined,
  };
}

export interface ObservationJump {
  key: string;
  origin: HTMLButtonElement;
  returnLabel?: string;
  evidence?: { statement?: string; relation?: EvidenceEvent["relation"]; rationale: string };
}

type RevealObservation = (jump: ObservationJump) => void;

interface JumpProps {
  jump?: ObservationJump;
  dismissJump: () => void;
}

function Observation({ event, jump, dismissJump, description, openProcess }: JumpProps & {
  event: ObservationEvent; description: ReturnType<typeof describeObservation>; openProcess: () => void;
}) {
  const [open, setOpen] = useState(false);
  const node = useRef<HTMLElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);

  useLayoutEffect(() => {
    if (!jump) return;
    openProcess();
    setOpen(true);
  }, [jump, openProcess]);

  useLayoutEffect(() => {
    if (!jump || !open) return;
    node.current?.scrollIntoView?.({ block: "start" });
    trigger.current?.focus({ preventScroll: true });
  }, [jump, open]);

  function returnToReference() {
    dismissJump();
    jump?.origin.scrollIntoView?.({ block: "nearest" });
    jump?.origin.focus({ preventScroll: true });
  }

  const { tool, status, state, color, summary, knowledgeTool, knowledge } = description;
  const details = event.observation;
  const scope = event.query_scope;
  const range = event.time_range;
  const scopeParts = [scope?.cluster, scope?.namespace,
    knowledgeTool !== "knowledge.get_chunk" && scope?.resource_name,
    !knowledgeTool && scope?.service, scope?.runbook_id].filter(Boolean);
  const showRawKnowledge = knowledgeTool && !knowledge && details != null && (status === "ok" || status === "empty");
  return <Collapsible.Root render={<section ref={node} />} open={open} onOpenChange={(next) => {
    setOpen(next);
    if (!next && jump) dismissJump();
  }} className="observation" data-status={status} data-observation-id={event.observation_id ?? undefined}>
    <header className="observation-head">
      <div>
        <span>{tool}</span>{" · "}<Stamp className={color}>{state}</Stamp>
        <p className="stamp">{laneLabel(event.lane)}{event.delegated && " · 只读委派"}
          {event.collected_at && <>{" · "}<time dateTime={event.collected_at}
            title={event.collected_at}>{time(event.collected_at, true)}</time></>}</p>
      </div>
      <Collapsible.Trigger ref={trigger} className="disclosure" aria-label="展开或收起观测">
        {open ? "[−]" : "[+]"}
      </Collapsible.Trigger>
    </header>
    {summary && <p className="observation-summary">{summary}</p>}
    <Collapsible.Panel keepMounted className={open ? "fold-body open" : "fold-body"} inert={!open}>
      <div>
        {jump && <div className="observation-reference">
          {jump.evidence && <div>
            {jump.evidence.statement && <p className="observation-reference-title">{jump.evidence.statement}</p>}
            <p><RelationStamp relation={jump.evidence.relation} /> {jump.evidence.rationale}</p>
          </div>}
          <button type="button" className="source-link" onClick={returnToReference}>
            {jump.returnLabel ?? (jump.evidence ? "返回依据" : "返回卡片引用")}
          </button>
        </div>}
        <dl className={knowledgeTool ? "investigation-fields knowledge-fields" : "investigation-fields"}>
          <Detail label="工具">{event.tool || "未记录"}</Detail>
          {(!knowledgeTool || scopeParts.length > 0) &&
            <Detail label="查询对象">{scopeParts.length ? scopeParts.join(" / ") : "未记录"}</Detail>}
          {knowledgeTool === "knowledge.search" && <>
            <Detail label="检索问题">{scope?.query || "此历史调用未记录检索问题"}</Detail>
            {Array.isArray(scope?.knowledge_types) && scope.knowledge_types.length > 0 &&
              <Detail label="知识类型">{scope.knowledge_types.map(knowledgeTypeLabel).join("、")}</Detail>}
            {scope?.top_k != null && <Detail label="最多返回">{scope.top_k}</Detail>}
          </>}
          {knowledgeTool && scope?.service && <Detail label="服务">{scope.service}</Detail>}
          {knowledgeTool === "knowledge.get_chunk" &&
            <Detail label="回查块标识">{scope?.chunk_id || scope?.resource_name || "未记录"}</Detail>}
          {scope?.criteria_withheld && <Detail label="查询条件">未公开</Detail>}
          {(scope?.lookback_seconds != null || scope?.step_seconds != null) &&
            <Detail label="查询参数">{[
              scope.lookback_seconds != null && `回看 ${scope.lookback_seconds} 秒`,
              scope.step_seconds != null && `步长 ${scope.step_seconds} 秒`,
            ].filter(Boolean).join(" · ")}</Detail>}
          <Detail label="采集时间">{event.collected_at
            ? <time dateTime={event.collected_at} title={event.collected_at}>{time(event.collected_at, true)}</time>
            : "未记录"}</Detail>
          <Detail label="时间范围">{range
            ? <><time dateTime={range.start} title={range.start}>{time(range.start, true)}</time>{" — "}
              <time dateTime={range.end} title={range.end}>{time(range.end, true)}</time></> : "未记录"}</Detail>
          {event.truncated && <Detail label="结果">已截断</Detail>}
          {knowledge?.status === "denied" && knowledge.code && <Detail label="拒读原因代码">{knowledge.code}</Detail>}
        </dl>
        {knowledge?.status === "ok" && <KnowledgeChunks chunks={knowledge.chunks} open={open} />}
        {showRawKnowledge && <p className="knowledge-result muted">知识库内容仅供参考。</p>}
        {!knowledge && <pre tabIndex={open ? 0 : undefined}>{details == null
          ? (status === "running" ? "等待结果" : "观测详情未记录")
          : typeof details === "string" ? details : JSON.stringify(details, null, 2)}</pre>}
      </div>
    </Collapsible.Panel>
  </Collapsible.Root>;
}

function SkillDetails({ event }: { event: SkillEvent }) {
  const { snapshot } = event;
  return <details className="skill-details">
    <summary><span>Skill · {event.name}</span>{" · "}
      <Stamp className={event.status === "loaded" ? "ok" : "danger"}>
        {event.status === "loaded" ? "已加载" : "读取失败"}
      </Stamp>
    </summary>
    <dl className="investigation-fields">
      <Detail label="来源">{event.trigger === "signal" ? "信号触发" : "主动读取"}
        {" · "}{laneLabel(event.lane)}{event.delegated && " · 只读委派"}</Detail>
      <Detail label="版本">{event.content_hash ? <span className="mono">{event.content_hash}</span> : "未记录"}</Detail>
      {snapshot && <Detail label="读取位置">第 {snapshot.start_line}–{snapshot.end_line} 行
        {snapshot.truncated && " · 正文已截断"}</Detail>}
    </dl>
    {event.description && <p>{event.description}</p>}
    {snapshot ? <pre tabIndex={0}>{snapshot.text}</pre> : <p className="muted">正文未记录</p>}
  </details>;
}

export function ProcessDetails({ process, jump, dismissJump }: JumpProps & {
  process: InvestigationProcess;
}) {
  const details = useRef<HTMLDetailsElement>(null);
  const openProcess = useCallback(() => {
    if (details.current) details.current.open = true;
  }, []);
  const counts = { tool_call: 0, skill: 0, "knowledge.search": 0, "knowledge.get_chunk": 0 };
  const notices: ReactNode[] = [];
  let running = 0;
  const items = process.items.map(({ key, event, finished }) => {
    if (event.type === "skill") {
      counts.skill += 1;
      if (event.status === "failed") {
        notices.push(<li key={key}><Stamp className="danger">Skill 读取失败</Stamp> {event.name}</li>);
      }
      return <SkillDetails key={key} event={event} />;
    }
    const description = describeObservation(event, finished);
    const { status, displayStatus, state, color, tool, summary, knowledgeTool } = description;
    counts[knowledgeTool ?? "tool_call"] += 1;
    if (status === "running") running += 1;
    if (displayStatus && ["error", "empty", "rejected", "incomplete", "no_match", "denied"].includes(displayStatus)) {
      notices.push(<li key={key}><Stamp className={color}>{state}</Stamp> {tool}
        {summary && ` · ${summary}`}</li>);
    }
    return <Observation key={key} event={event} description={description} openProcess={openProcess}
      jump={jump?.key === key ? jump : undefined} dismissJump={dismissJump} />;
  });
  const summary = [
    process.lane && laneLabel(process.lane),
    counts.tool_call > 0 && `${counts.tool_call} 次查询`,
    counts["knowledge.search"] > 0 && `${counts["knowledge.search"]} 次${knowledgeTools["knowledge.search"]}`,
    counts["knowledge.get_chunk"] > 0 && `${counts["knowledge.get_chunk"]} 次${knowledgeTools["knowledge.get_chunk"]}`,
    counts.skill > 0 && `${counts.skill} 项 Skill`,
    running > 0 && `${running} 次正在查询`,
  ].filter(Boolean).join(" · ");

  return <section className="investigation-process">
    <details className="process-fold" ref={details} onToggle={(event) => {
      if (jump && event.target === event.currentTarget && !event.currentTarget.open) dismissJump();
    }}>
      <summary>调查过程 <Stamp>{summary}</Stamp></summary>
      <div className="process-items">{items}</div>
    </details>
    {notices.length > 0 && <ul className="process-notices">{notices}</ul>}
  </section>;
}

const delegationStates = {
  pending: ["待执行", "dim"], running: ["执行中", "gold"],
  succeeded: ["已完成", "ok"], failed: ["失败", "danger"],
};

export function DelegationDetails({ delegations, observationFor, reveal }: {
  delegations: PublicDelegation[];
  observationFor: (id: string) => string | undefined;
  reveal: RevealObservation;
}) {
  return <section className="investigation-process">
    <details className="process-fold">
      <summary>委派调查 <Stamp>{delegations.length} 项</Stamp></summary>
      <div className="process-items">
        {delegations.map((delegation) => {
          const [state, color] = delegationStates[delegation.status];
          return <section key={delegation.id} className="delegation-details">
            <header><h2>{delegation.objective}</h2><Stamp className={color}>{state}</Stamp></header>
            <dl className="investigation-fields">
              <Detail label="模型">{delegation.model || "未记录"}</Detail>
              <Detail label="Skill">{delegation.skills.join("、") || "未记录"}</Detail>
              <Detail label="观测">{delegation.observation_ids.length
                ? <ul className="delegation-observations">{delegation.observation_ids.map((id) => {
                  const key = observationFor(id);
                  return <li key={id}>{key === undefined
                    ? <span>{id} · 观测不可回查</span>
                    : <button type="button" className="source-link" onClick={(click) => reveal({
                      key, origin: click.currentTarget, returnLabel: "返回委派观测引用",
                    })}>查看观测 {id}</button>}</li>;
                })}</ul>
                : "无关联观测"}</Detail>
            </dl>
          </section>;
        })}
      </div>
    </details>
  </section>;
}

const hypothesisStates: Record<string, [string, string]> = {
  pending: ["待核实", "dim"], supported: ["有依据支持", "ok"],
  refuted: ["已反驳", "danger"], inconclusive: ["证据不足", "warn"],
};

const relations = {
  supporting: ["支持", "ok"], refuting: ["反驳", "danger"], neutral: ["中性", "dim"],
};

function RelationStamp({ relation }: { relation?: EvidenceEvent["relation"] }) {
  const [label, color] = relation ? relations[relation] ?? ["依据", "dim"] : ["依据", "dim"];
  return <Stamp className={color}>{label}</Stamp>;
}

interface EvidenceProps {
  observationFor: ObservationLookup;
  reveal: RevealObservation;
}

export function Evidence({ event, statement, observationFor, reveal }: EvidenceProps & {
  event: EvidenceEvent; statement?: string;
}) {
  const rationale = event.rationale || "理由未记录";
  const reference = event.observation_id ? observationFor(event, event.observation_id) : undefined;
  return <div className="hypothesis-evidence">
    <RelationStamp relation={event.relation} />
    <span>{rationale}</span>
    {reference === undefined ? <Stamp>观测不可回查</Stamp>
      : <button type="button" className="source-link" onClick={(click) => reveal({
        key: reference, origin: click.currentTarget, evidence: { statement, relation: event.relation, rationale },
      })}>查看观测</button>}
  </div>;
}

export function HypothesisDetails({ hypothesis, observationFor, reveal }: EvidenceProps & { hypothesis: Hypothesis }) {
  const { latest, evidence, history } = hypothesis;
  const [state, color] = hypothesisStates[latest.status] ?? ["状态未记录", "dim"];
  const links = (items: Iterable<EvidenceEvent>, statement: string) => Array.from(items, (event) =>
    <Evidence key={event.observation_id ?? event.evidence_id ?? event.seq} event={event}
      statement={statement} observationFor={observationFor} reveal={reveal} />);
  return <section className="hypothesis" data-hypothesis={latest.id} data-status={latest.status}>
    <header className="hypothesis-head">
      <Stamp>假设</Stamp><Stamp className={`hypothesis-state ${color}`}><span>{state}</span></Stamp>
      <h2>{latest.statement}</h2>
    </header>
    <div className="hypothesis-basis">
      {latest.update_reason && <p className="ink-2">{latest.update_reason}</p>}
      {evidence.size ? links(evidence.values(), latest.statement) : <p className="muted">暂无关联依据</p>}
    </div>
    <details className="hypothesis-history">
      <summary>判断历史 <span className="mono">{history.length}</span></summary>
      <ol>
        {history.map(({ change, evidence: previous }) => {
          const [label, tone] = hypothesisStates[change.status] ?? ["状态未记录", "dim"];
          return <li key={change.seq}>
            <div className="hypothesis-version">
              <Stamp>#{change.seq}</Stamp><time dateTime={change.ts}>{time(change.ts, true)}</time>
              <Stamp className={tone}>{label}</Stamp>
            </div>
            <p>{change.statement}</p>
            <p className="muted">{change.update_reason || "变化理由未记录"}</p>
            {links(previous, change.statement)}
          </li>;
        })}
      </ol>
    </details>
  </section>;
}
