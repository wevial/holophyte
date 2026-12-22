import type { ReadinessMap } from "../lib/attention";
import type { StoryChildRow, StoryDetail } from "../lib/contract.gen";
import { formatClock } from "../lib/format";
import { hostItems, sinceSeen, type HostRecord } from "../lib/hosts";
import { localMidnight } from "../lib/ledger";
import { runKey } from "../lib/runs";
import { stageWord } from "./components/StageChip";
import type { ContractBodies } from "./fleet";
import { stateOf, STATES, type State } from "./state";

/** Where a node counts in the story's header. */
export type NodeKind = "need" | "flight" | "ready" | "done" | "backlog";

export const KIND_ORDER: NodeKind[] = ["done", "flight", "need", "ready", "backlog"];

const KIND: Record<State, NodeKind> = {
  failed: "need",
  question: "need",
  paused: "need",
  needs_you: "need",
  stale: "need",
  ready_to_merge: "need",
  running: "flight",
  on_ci: "flight",
  parked: "flight",
  queued: "ready",
  held: "ready",
  todo: "ready",
  merged: "done",
  abandoned: "backlog",
  resumed: "backlog",
  backlog: "backlog",
};

/** One child of a story as the graph draws it; `depends_on` keeps only
 *  edges to the story's other drawn children. */
export interface StoryNode {
  ticket: string;
  title: string;
  run: number | null;
  time_box_ms: number | null;
  state: State;
  word: string;
  kind: NodeKind;
  depends_on: string[];
}

/** "08:47" today, "yesterday", else "Oct 9". */
export function dayWord(ms: number, now: number): string {
  const today = localMidnight(now);
  if (ms >= today) return formatClock(ms);
  if (ms >= localMidnight(today - 1)) return "yesterday";
  return new Date(ms).toLocaleDateString("en-US", { month: "short", day: "numeric" });
}

function mergedWord(mergedMs: number | null, now: number): string {
  return mergedMs == null ? "merged" : `merged ${dayWord(mergedMs, now)}`;
}

type OpenStatus = Exclude<StoryChildRow["status"], "merged" | "abandoned">;

/** Each drawn child's state and word: a merge, else its live run on the
 *  host's `/status`, else its `/attention` item, else its board facts. */
export function storyNodes(story: StoryDetail, host: HostRecord<ContractBodies>, now: number, readiness: ReadinessMap): StoryNode[] {
  const children = story.children.filter((child) => child.status !== "abandoned");
  const drawn = new Map(children.map((child) => [child.ticket, child]));
  const status = host.contract_error ? undefined : host.status;
  const runs = new Map((status?.runs ?? []).map((run) => [run.ticket, run]));
  const staleMs = status?.thresholds.heartbeat_stale_ms ?? Infinity;
  const unseenMs = sinceSeen(host.seen_ms, now);
  const items = hostItems(host, now);
  const readyOf = (run: unknown) => (typeof run === "number" ? readiness.get(runKey(host.key, run)) : undefined);

  const placed = (child: StoryChildRow, depends: string[]): { state: State; word: string } => {
    if (child.status === "merged") return { state: "merged", word: mergedWord(child.merged_ms, now) };
    const run = runs.get(child.ticket);
    if (run != null) {
      const state = stateOf({ run: { ...run, heartbeat_age_ms: run.heartbeat_age_ms + unseenMs }, staleMs, readiness: readyOf(run.id) });
      const word = state === "running" ? stageWord({ phase: run.phase, round: run.round + 1, max_rounds: run.max_rounds }) : STATES[state].word;
      return { state, word };
    }
    const item = items.find((each) => each.ticket === child.ticket);
    if (item != null) {
      const state = stateOf({ attention: item, readiness: readyOf(item.run) });
      return { state, word: STATES[state].word };
    }
    if (child.column === "backlog") return { state: "backlog", word: STATES.backlog.word };
    const waiting = depends.filter((key) => drawn.get(key)?.status !== "merged");
    if (waiting.length > 0) return { state: "todo", word: `waiting on ${waiting.join(", ")}` };
    if (child.status === "ready") return { state: "queued", word: STATES.queued.word };
    const state = stateOf({ board: child.status as OpenStatus });
    return { state, word: STATES[state].word };
  };

  return children.map((child) => {
    const depends = child.depends_on.filter((key) => drawn.has(key));
    const { state, word } = placed(child, depends);
    return { ticket: child.ticket, title: child.title, run: child.run, time_box_ms: child.time_box_ms, state, word, kind: KIND[state], depends_on: depends };
  });
}

/** The story's own state: needs you before in flight before ready; done
 *  only once every node merged. */
export function storyState(nodes: StoryNode[]): { state: State; word: string } {
  const has = (kind: NodeKind) => nodes.some((node) => node.kind === kind);
  if (has("need")) return { state: "needs_you", word: "Needs you" };
  if (has("flight")) return { state: "running", word: "In flight" };
  if (has("ready")) return { state: "queued", word: "Ready" };
  if (nodes.length > 0 && nodes.every((node) => node.kind === "done")) return { state: "merged", word: "Done" };
  return { state: "backlog", word: "Backlog" };
}

/** Steps by longest path from a node with no dependency; a node met
 *  again while its own depth is open counts as depth 0, so a cycle ends. */
export function layoutGraph(nodes: StoryNode[]) {
  const byKey = new Map(nodes.map((node) => [node.ticket, node]));
  const depths = new Map<string, number>();
  const open = new Set<string>();
  const depthOf = (key: string): number => {
    const known = depths.get(key);
    if (known != null) return known;
    if (open.has(key)) return 0;
    open.add(key);
    const deps = byKey.get(key)!.depends_on;
    const depth = deps.length === 0 ? 0 : 1 + Math.max(...deps.map(depthOf));
    open.delete(key);
    depths.set(key, depth);
    return depth;
  };
  const steps: StoryNode[][] = [];
  for (const node of nodes) (steps[depthOf(node.ticket)] ??= []).push(node);
  const edges = nodes.flatMap((node) =>
    node.depends_on.map((dep) => ({ from: dep, to: node.ticket, dim: byKey.get(dep)!.state === "merged" && node.state === "merged" })),
  );
  return { steps: steps.filter((step) => step != null), edges };
}

export interface Box {
  left: number;
  top: number;
  width: number;
  height: number;
}

const LANE_OFFSET = 28;

interface Segment {
  ax: number;
  ay: number;
  bx: number;
  by: number;
  straight: boolean;
}

interface ObstacleRow {
  top: number;
  bottom: number;
  boxes: Box[];
  lanes: number[];
}

function segmentXAt(seg: Segment, y: number): number {
  if (y <= seg.ay) return seg.ax;
  if (y >= seg.by) return seg.bx;
  const target = (y - seg.ay) / (seg.by - seg.ay);
  let [lo, hi] = [0, 1];
  for (let i = 0; i < 48; i += 1) {
    const mid = (lo + hi) / 2;
    if (1.5 * mid - 1.5 * mid * mid + mid * mid * mid < target) lo = mid;
    else hi = mid;
  }
  const t = (lo + hi) / 2;
  return seg.ax + (seg.bx - seg.ax) * (3 * t * t - 2 * t * t * t);
}

function boxOverlap(seg: Segment, box: Box): [number, number] | null {
  const [left, right, top, bottom] = [box.left, box.left + box.width, box.top, box.top + box.height];
  if (seg.by < top || seg.ay > bottom) return null;
  const [xa, xb] = [segmentXAt(seg, top), segmentXAt(seg, bottom)];
  const [lo, hi] = [Math.max(Math.min(xa, xb), left), Math.min(Math.max(xa, xb), right)];
  return lo <= hi ? [lo, hi] : null;
}

function mergeSpans(boxes: readonly Box[], pos: "left" | "top", size: "width" | "height") {
  const spans: { start: number; end: number; boxes: Box[] }[] = [];
  for (const box of [...boxes].sort((a, b) => a[pos] - b[pos])) {
    const [start, end] = [box[pos], box[pos] + box[size]];
    const last = spans[spans.length - 1];
    if (last != null && start <= last.end) {
      last.end = Math.max(last.end, end);
      last.boxes.push(box);
    } else {
      spans.push({ start, end, boxes: [box] });
    }
  }
  return spans;
}

function obstacleRows(others: readonly Box[], y1: number, y2: number): ObstacleRow[] {
  const inBand = others.filter((box) => box.width > 0 && box.height > 0 && box.top < y2 && box.top + box.height > y1);
  return mergeSpans(inBand, "top", "height").map((row) => {
    const spans = mergeSpans(row.boxes, "left", "width");
    const lanes = [...spans.slice(0, -1).map((span, i) => (span.end + spans[i + 1]!.start) / 2), spans[spans.length - 1]!.end + LANE_OFFSET];
    return { top: row.start, bottom: row.end, boxes: row.boxes, lanes };
  });
}

function buildSegments(x1: number, y1: number, x2: number, y2: number, rows: ObstacleRow[], routed: Map<number, number>): Segment[] {
  const segments: Segment[] = [];
  const push = (next: Segment) => {
    const prev = segments[segments.length - 1];
    if (prev != null && prev.straight && next.straight && prev.ax === next.ax) prev.by = next.by;
    else segments.push(next);
  };
  let [cx, cy] = [x1, y1];
  for (const [index, lane] of [...routed.entries()].sort(([a], [b]) => a - b)) {
    const row = rows[index]!;
    const entryY = Math.max(cy, row.top);
    const exitY = Math.min(y2, row.bottom);
    if (entryY > cy || lane !== cx) push({ ax: cx, ay: cy, bx: lane, by: entryY, straight: cx === lane });
    push({ ax: lane, ay: entryY, bx: lane, by: exitY, straight: true });
    [cx, cy] = [lane, exitY];
  }
  push({ ax: cx, ay: cy, bx: x2, by: y2, straight: false });
  return segments;
}

function nearestLane(row: ObstacleRow, seg: Segment): number {
  let [lo, hi] = [Infinity, -Infinity];
  for (const box of row.boxes) {
    const overlap = boxOverlap(seg, box);
    if (overlap == null) continue;
    lo = Math.min(lo, overlap[0]);
    hi = Math.max(hi, overlap[1]);
  }
  const hitX = (lo + hi) / 2;
  return row.lanes.reduce((best, lane) => (Math.abs(lane - hitX) < Math.abs(best - hitX) ? lane : best));
}

/** A curve from `from`'s bottom centre down to `to`'s top centre, headed,
 *  routed through clear lanes past any intermediate cards it would cross. */
export function arrowPath(from: Box, to: Box, others: readonly Box[] = []): string {
  const [x1, y1, x2, y2] = [from.left + from.width / 2, from.top + from.height, to.left + to.width / 2, to.top];
  const head = `M${x2 - 4} ${y2 - 6}L${x2} ${y2}L${x2 + 4} ${y2 - 6}`;
  const rows = y2 > y1 ? obstacleRows(others, y1, y2) : [];
  const routed = new Map<number, number>();
  let segments = buildSegments(x1, y1, x2, y2, rows, routed);
  for (let pass = 0; pass < rows.length; pass += 1) {
    let added = false;
    for (let i = 0; i < rows.length; i += 1) {
      if (routed.has(i)) continue;
      const seg = segments.find((s) => rows[i]!.boxes.some((box) => boxOverlap(s, box) != null));
      if (seg == null) continue;
      routed.set(i, nearestLane(rows[i]!, seg));
      added = true;
    }
    if (!added) break;
    segments = buildSegments(x1, y1, x2, y2, rows, routed);
  }
  const body = segments
    .map((seg) => {
      if (seg.straight) return `L${seg.bx} ${seg.by}`;
      const bend = (seg.by - seg.ay) / 2;
      return `C${seg.ax} ${seg.ay + bend} ${seg.bx} ${seg.by - bend} ${seg.bx} ${seg.by}`;
    })
    .join("");
  return `M${x1} ${y1}${body}${head}`;
}
