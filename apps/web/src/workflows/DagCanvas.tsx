import "@xyflow/react/dist/style.css";

import {
  Background,
  Controls,
  Handle,
  Position,
  ReactFlow,
  useUpdateNodeInternals,
  type Connection,
  type Edge,
  type EdgeChange,
  type Node,
  type NodeChange,
  type NodeProps,
  type ReactFlowInstance,
} from "@xyflow/react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";

import { FlowNode, FlowPort } from "@protolabsai/ui/data";

import { errMsg } from "../lib/format";
import { queryKeys, workflowRunQuery } from "../lib/queries";
import type { WorkflowRunRecord } from "../lib/types";
import { type BuilderStep, type StudioEdge, deriveEdges, downstreamOf, edgeSentence } from "./builderOps";
import { type StepView, RunInspector, computeLanes, liveSeconds, stepViews } from "./RunTimeline";

// The builder's node-and-edge DAG surface (n8n/ComfyUI shape, operator's call):
// nodes are steps, edges are `depends_on` (source → target = target runs after
// source). Left-to-right flow, lane-derived auto-layout for steps without a
// saved position; dragged positions persist on the step's unmanaged `ui` key
// (the extras-preservation contract carries it through save untouched).
// Connecting is cycle-guarded here with the same downstreamOf() the editor's
// "after:" pills use — the server's validator stays the final word.

export type StepFlag = { error: boolean };

const LANE_X = 240;
const LANE_Y = 200;

const outputHandle = (name: string) => `output:${name}`;
const branchHandle = (name: string) => `branch:${name}`;

function StepNode({ id, data, selected }: NodeProps) {
  const { step, flag, onSelect, rawOutput } = data as {
    step: BuilderStep; flag: StepFlag; onSelect: () => void; rawOutput: boolean;
  };
  const kind = step.kind ?? "subagent";
  const wrapper = useRef<HTMLDivElement>(null);
  const [positions, setPositions] = useState<Record<string, number>>({});
  const updateNodeInternals = useUpdateNodeInternals();
  // Measure DS rows rather than duplicating its dimensions. Handles live beside
  // the native button so it retains valid phrasing content.
  useLayoutEffect(() => {
    const element = wrapper.current;
    if (!element) return;
    const measure = () => {
      const bounds = element.getBoundingClientRect();
      if (!bounds.height) return;
      const scale = bounds.height / element.offsetHeight || 1;
      const next: Record<string, number> = {};
      element.querySelectorAll<HTMLElement>("[data-handle], .pl-flownode__header").forEach((anchor) => {
        const rect = anchor.getBoundingClientRect();
        next[anchor.dataset.handle ?? "header"] = (rect.top + rect.height / 2 - bounds.top) / scale;
      });
      setPositions((old) => JSON.stringify(old) === JSON.stringify(next) ? old : next);
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, [step.outputs, kind, rawOutput]);
  useLayoutEffect(() => { if (Object.keys(positions).length) updateNodeInternals(id); }, [id, positions, updateNodeInternals]);

  const ports = [
    ...(step.outputs ?? []).map((output) => ({ ...output, handle: outputHandle(output.name) })),
    ...(rawOutput && !step.outputs?.some((output) => output.name === "output")
      ? [{ name: "output", type: "text" as const, handle: outputHandle("output") }] : []),
    ...(kind === "condition" ? ["true", "false"].map((name) => ({ name, type: "branch" as const, handle: branchHandle(name) })) : []),
  ];
  const meta = kind === "code" ? "python · execute_code" : kind === "condition" ? step.expr ?? "" :
    `${step.subagent}${step.when ? ` · when ${step.when.step} is ${step.when.is}` : ""}`;
  const handleStyle = { width: "var(--pl-space-3)", height: "var(--pl-space-3)", border: "none", background: "transparent" };
  return (
    <div ref={wrapper} data-step-id={step.id} style={{ position: "relative" }}>
      <FlowNode title={`${step.id.trim() || "(unnamed)"}${flag.error ? " — has errors" : ""}`} kind={kind}
        kindLabel={kind === "code" ? "PY" : kind === "condition" ? "IF" : "AI"}
        meta={meta} gated={step.gate} selected={selected} onClick={onSelect}
        footer={flag.error ? <span className="pl-flownode__footer-text">Has errors</span> : undefined}
        ports={ports.map((port) => (
          <span key={port.handle} data-handle={port.handle} style={{ display: "block" }}>
            <FlowPort name={port.name} type={port.type} side="out" />
          </span>
        ))}
      />
      <Handle type="target" position={Position.Left} id="input"
        style={{ top: positions.header, background: "var(--pl-color-bg)", borderColor: "var(--pl-color-fg-muted)" }} />
      <Handle type="source" position={Position.Right} id="header"
        style={{ top: positions.header, background: "var(--pl-color-bg)", borderColor: "var(--pl-color-fg-subtle)", borderStyle: "dashed" }} />
      {ports.map((port) => <Handle key={port.handle} type="source" position={Position.Right}
        id={port.handle} style={{ ...handleStyle, top: positions[port.handle] }} />)}
    </div>
  );
}

const NODE_TYPES = { step: StepNode };

/** Lane-derived default position for steps that were never dragged. */
export function autoPosition(steps: BuilderStep[]): Map<string, { x: number; y: number }> {
  const relationships = deriveEdges(steps);
  const lanes = computeLanes(
    steps
      .filter((s) => s.id.trim())
      .map((s) => ({ id: s.id.trim(), subagent: s.subagent, depends_on: [...new Set(relationships.filter((e) => e.target === s.id).map((e) => e.source))], gate: s.gate ? "human" : undefined })),
  );
  const out = new Map<string, { x: number; y: number }>();
  lanes.forEach((lane, x) => {
    let y = 0;
    lane.forEach((id) => {
      out.set(id, { x: x * LANE_X, y });
      const step = steps.find((step) => step.id.trim() === id)!;
      y += Math.max(LANE_Y, 140 + ((step.outputs?.length ?? 1) + (step.kind === "condition" ? 2 : 0)) * 20);
    });
  });
  return out;
}

export function DagCanvas({
  steps,
  focusIndex,
  stepFlags,
  onSelect,
  onConnect,
  onDisconnect,
  onMove,
  onCycleRefused,
  onAddStep,
}: {
  steps: BuilderStep[];
  focusIndex: number | null;
  stepFlags: StepFlag[];
  onSelect: (index: number | null) => void;
  onConnect: (sourceId: string, targetId: string, branch?: boolean) => void;
  onDisconnect: (sourceId: string, targetId: string, kind?: StudioEdge["kind"]) => void;
  onMove: (index: number, pos: { x: number; y: number }) => void;
  onCycleRefused: () => void;
  onAddStep?: (kind: NonNullable<BuilderStep["kind"]>, position: { x: number; y: number }) => void;
}) {
  const flow = useRef<Pick<ReactFlowInstance, "screenToFlowPosition"> | null>(null);
  const auto = useMemo(() => autoPosition(steps), [steps]);

  const relationships = deriveEdges(steps);
  const nodes: Node[] = steps.map((step, i) => ({
    id: step.id.trim() || `__idx${i}`,
    type: "step",
    position: step.ui ?? auto.get(step.id.trim()) ?? { x: 0, y: i * LANE_Y },
    selected: focusIndex === i,
    focusable: false,
    data: { step, flag: stepFlags[i] ?? { error: false }, onSelect: () => onSelect(i),
      rawOutput: !step.outputs?.length || relationships.some((e) => e.source === step.id && e.kind === "data" && e.port === undefined) },
  }));

  const edges: Edge<{ relationship: StudioEdge }>[] = relationships
    .filter((edge) => nodes.some((n) => n.id === edge.source) && nodes.some((n) => n.id === edge.target))
    .map((edge) => ({
      id: JSON.stringify([edge.source, edge.target, edge.kind, edge.port]),
      source: edge.source,
      target: edge.target,
      sourceHandle: edge.kind === "order" ? "header" : edge.kind === "branch"
        ? branchHandle(edge.port!) : outputHandle(edge.port ?? "output"),
      targetHandle: "input",
      data: { relationship: edge },
      deletable: edge.kind !== "data",
      style: { stroke: edge.kind === "order" ? "var(--pl-color-fg-subtle)" : "var(--pl-color-fg-muted)",
        strokeDasharray: edge.kind === "order" ? "5 4" : undefined },
      label: edge.kind === "branch" ? edge.label : undefined,
      labelStyle: { fontFamily: "var(--pl-font-mono)", fill: "var(--pl-color-fg)" },
      labelBgStyle: { fill: "var(--pl-color-bg)" },
    }));

  const byId = new Map(steps.map((s, i) => [s.id.trim(), i]));

  const handleConnect = (c: Connection) => {
    if (!c.source || !c.target || c.source === c.target) return;
    // target would depend on source; refuse when source already runs after target
    if (downstreamOf(steps, c.target).has(c.source)) {
      onCycleRefused();
      return;
    }
    const source = steps.find((step) => step.id.trim() === c.source);
    if (!source || !byId.has(c.target)) return;
    const branch = source.kind === "condition" && (c.sourceHandle === branchHandle("true") || c.sourceHandle === branchHandle("false"))
      ? c.sourceHandle === branchHandle("true") : undefined;
    onConnect(c.source, c.target, branch);
  };

  const handleNodeChanges = (changes: NodeChange[]) => {
    for (const ch of changes) {
      if (ch.type === "position" && ch.position && !ch.dragging) {
        const i = byId.get(ch.id);
        if (i != null) onMove(i, { x: Math.round(ch.position.x), y: Math.round(ch.position.y) });
      }
      if (ch.type === "select" && ch.selected) {
        const i = byId.get(ch.id);
        if (i != null) onSelect(i);
      }
    }
  };

  const handleEdgeChanges = (changes: EdgeChange[]) => {
    for (const ch of changes) {
      if (ch.type === "remove") {
        const edge = edges.find((edge) => edge.id === ch.id);
        if (edge?.deletable) onDisconnect(edge.source, edge.target, edge.data?.relationship.kind);
      }
    }
  };

  return (
    <div className="dag-canvas" data-testid="dag-canvas"
      onDragOver={(event) => { if (onAddStep) { event.preventDefault(); event.dataTransfer.dropEffect = "copy"; } }}
      onDrop={(event) => {
        const kind = event.dataTransfer.getData("application/x-workflow-step");
        if (!onAddStep || !flow.current || !["subagent", "code", "condition"].includes(kind)) return;
        event.preventDefault();
        onAddStep(kind as NonNullable<BuilderStep["kind"]>, flow.current.screenToFlowPosition({ x: event.clientX, y: event.clientY }));
      }}>
      <ReactFlow
        onInit={(instance) => { flow.current = instance; }}
        nodes={nodes}
        edges={edges}
        nodeTypes={NODE_TYPES}
        onConnect={handleConnect}
        onNodesChange={handleNodeChanges}
        onEdgesChange={handleEdgeChanges}
        onPaneClick={() => onSelect(null)}
        fitView
        fitViewOptions={{ padding: 0.2, maxZoom: 1 }}
        proOptions={{ hideAttribution: true }}
        deleteKeyCode={["Backspace", "Delete"]}
        nodesConnectable
        elementsSelectable
      >
        <Background gap={18} size={1} />
        <Controls showInteractive={false} />
      </ReactFlow>
      <ul aria-label="Connections" style={{ position: "absolute", width: 1, height: 1, overflow: "hidden", clipPath: "inset(50%)" }}>
        {relationships.map((edge, i) => <li key={i}>{edgeSentence(edge)}</li>)}
      </ul>
    </div>
  );
}

// ── Run mode ─────────────────────────────────────────────────────────────────
// The same canvas, read-only, painted from a run record (spec §5): each node takes
// its step's live status from the shared stepViews() derivation the timeline uses,
// and the inspector beside it opens the failed or gated step on its own.

const REDUCED_MOTION = "(prefers-reduced-motion: reduce)";

function usePrefersReducedMotion(): boolean {
  const supported = typeof window !== "undefined" && typeof window.matchMedia === "function";
  const [reduced, setReduced] = useState(() => supported && window.matchMedia(REDUCED_MOTION).matches);
  useEffect(() => {
    if (!supported) return;
    const query = window.matchMedia(REDUCED_MOTION);
    const onChange = () => setReduced(query.matches);
    onChange();
    query.addEventListener?.("change", onChange);
    return () => query.removeEventListener?.("change", onChange);
  }, [supported]);
  return reduced;
}

/** The node footer for a run status: `done · 41.2s`, live elapsed while running. */
export function runFooter(view: StepView, now: number): { text: string; timing?: string } {
  switch (view.status) {
    case "running": {
      const live = liveSeconds(view.startedAt, now);
      return { text: "running", timing: live != null ? `${live.toFixed(1)}s` : undefined };
    }
    case "done":
      return { text: view.seconds != null ? `done · ${view.seconds.toFixed(1)}s` : "done" };
    case "gated":
      return { text: "waiting for approval" };
    default:
      return { text: view.status };
  }
}

type RunNodeData = { view: StepView; step: BuilderStep; still: boolean; now: number; onSelect: () => void };

function RunStepNode({ data, selected }: NodeProps) {
  const { view, step, still, now, onSelect } = data as RunNodeData;
  const kind = step.kind ?? "subagent";
  const meta = kind === "code" ? "python · execute_code" : kind === "condition" ? step.expr ?? "" : step.subagent;
  const footer = runFooter(view, now);
  return (
    <div data-step-id={view.id} data-run-status={view.status} style={{ position: "relative" }}>
      <FlowNode title={view.id} kind={kind}
        kindLabel={kind === "code" ? "PY" : kind === "condition" ? "IF" : "AI"}
        meta={meta} gated={step.gate} status={view.status} selected={selected} onClick={onSelect}
        className={still ? "run-node-still" : undefined}
        footer={<><span className="pl-flownode__footer-text">{footer.text}</span>
          {footer.timing ? <span className="pl-flownode__timing">{footer.timing}</span> : null}</>}
      />
      <Handle type="target" position={Position.Left} id="input" isConnectable={false}
        style={{ top: "var(--pl-space-5)", background: "var(--pl-color-bg)", borderColor: "var(--pl-color-fg-muted)" }} />
      <Handle type="source" position={Position.Right} id="out" isConnectable={false}
        style={{ top: "var(--pl-space-5)", background: "var(--pl-color-bg)", borderColor: "var(--pl-color-fg-muted)" }} />
    </div>
  );
}

const RUN_NODE_TYPES = { run: RunStepNode };

/** Use only the durable run snapshot: today's recipe may have changed or vanished.
 *  Legacy records have no source fields; leave those absent instead of guessing. */
export function runBuilderSteps(record: WorkflowRunRecord): BuilderStep[] {
  return record.steps.map((rs) => ({
    ...rs,
    prompt: rs.prompt ?? "",
    dependsOn: rs.depends_on ?? [],
    gate: rs.gate === "human",
  }));
}

/** Edge stroke by the target's status: dotted + subtle into skipped steps, accent
 *  into the step that is running or waiting on a gate. */
function runEdgeStyle(edge: StudioEdge, target: StepView["status"] | undefined) {
  if (target === "skipped") return { stroke: "var(--pl-color-fg-subtle)", strokeDasharray: "2 4", opacity: 0.6 };
  if (target === "running" || target === "gated") return { stroke: "var(--pl-color-accent)" };
  return { stroke: edge.kind === "order" ? "var(--pl-color-fg-subtle)" : "var(--pl-color-fg-muted)",
    strokeDasharray: edge.kind === "order" ? "5 4" : undefined };
}

/** Run mode: the read-only canvas for one run plus its step inspector. Polls the
 *  durable record exactly as the timeline does (shared query key + interval). */
export function RunCanvas({ runId }: { runId: string }) {
  const queryClient = useQueryClient();
  const { data: record, error } = useQuery(workflowRunQuery(runId));
  const active = record?.status === "running" || record?.status === "paused";
  const still = usePrefersReducedMotion();

  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) return;
    const t = setInterval(() => setNow(Date.now()), 1_000);
    return () => clearInterval(t);
  }, [active]);

  const status = record?.status;
  useEffect(() => {
    if (status === "done" || status === "failed" || status === "cancelled") {
      void queryClient.invalidateQueries({ queryKey: queryKeys.workflowRunHistory });
      void queryClient.invalidateQueries({ queryKey: queryKeys.workflowRuns, exact: true });
    }
  }, [status, queryClient]);

  const views = useMemo(() => (record ? stepViews(record) : []), [record]);
  const merged = useMemo(() => (record ? runBuilderSteps(record) : []), [record]);
  const auto = useMemo(() => autoPosition(merged), [merged]);

  // The inspector opens the step that needs attention: the gate, else a failure.
  const attention = record?.status === "paused" && record.pending_step
    ? record.pending_step
    : views.find((v) => v.status === "gated")?.id ?? views.find((v) => v.status === "failed")?.id ?? null;
  const [selectedId, setSelectedId] = useState<string | null>(null);
  useEffect(() => {
    if (attention) setSelectedId(attention);
  }, [attention]);

  if (error) return <p className="workflow-failed">Couldn't load this run: {errMsg(error)}</p>;
  if (!record) return null;

  const viewById = new Map(views.map((v) => [v.id, v]));
  const nodes: Node[] = merged.flatMap((step, i) => {
    const view = viewById.get(step.id);
    if (!view) return [];
    return [{
      id: step.id,
      type: "run",
      position: step.ui ?? auto.get(step.id) ?? { x: 0, y: i * LANE_Y },
      selected: selectedId === step.id,
      draggable: false,
      connectable: false,
      focusable: false,
      data: { view, step, still, now, onSelect: () => setSelectedId(step.id) } satisfies RunNodeData,
    }];
  });
  const edges: Edge[] = deriveEdges(merged)
    .filter((edge) => viewById.has(edge.source) && viewById.has(edge.target))
    .map((edge) => ({
      id: JSON.stringify([edge.source, edge.target, edge.kind, edge.port]),
      source: edge.source,
      target: edge.target,
      sourceHandle: "out",
      targetHandle: "input",
      data: { targetStatus: viewById.get(edge.target)?.status },
      deletable: false,
      selectable: false,
      style: runEdgeStyle(edge, viewById.get(edge.target)?.status),
      label: edge.kind === "branch" ? edge.label : undefined,
      labelStyle: { fontFamily: "var(--pl-font-mono)", fill: "var(--pl-color-fg)" },
      labelBgStyle: { fill: "var(--pl-color-bg)" },
    }));

  const selectedView = selectedId ? viewById.get(selectedId) : undefined;
  return (
    <div className="builder-stage run-canvas" data-testid="run-canvas">
      <div className="dag-canvas">
        <ReactFlow
          nodes={nodes}
          edges={edges}
          nodeTypes={RUN_NODE_TYPES}
          onPaneClick={() => setSelectedId(null)}
          fitView
          fitViewOptions={{ padding: 0.2, maxZoom: 1 }}
          proOptions={{ hideAttribution: true }}
          deleteKeyCode={null}
          nodesDraggable={false}
          nodesConnectable={false}
          elementsSelectable={false}
        >
          <Background gap={18} size={1} />
          <Controls showInteractive={false} />
        </ReactFlow>
      </div>
      <div className="builder-editor">
        <RunInspector record={record} view={selectedView} step={selectedView ? merged.find((s) => s.id === selectedView.id) : undefined} now={now} />
      </div>
    </div>
  );
}
