import { useContext } from "react";
import { useSearch } from "@tanstack/react-router";
import type { AdvisoryFinding, Findings, FindingsRun, FollowUpRow, Status, StatusRun, TicketDefect } from "../lib/contract.gen";
import { ACTIONS_OFF } from "../lib/actions";
import { projectName } from "../lib/derive";
import { findingKey, findingParts, findingPath, findingsHistory, severityOf, type HistoryFinding, type Severity } from "../lib/findings";
import { underHost, type HostRecord } from "../lib/hosts";
import type { LedgerRow } from "../lib/ledger";
import { phaseLabel } from "../lib/runs";
import { prLabel } from "../lib/shipped";
import type { Finding, Round } from "../lib/types";
import { reviewRound } from "./components/StageChip";
import type { ContractBodies } from "./fleet";
import { keptList, validDay } from "./history";
import { findingsWindow, useFindings, type FindingsRange, type FindingsWindow } from "./queries";
import type { ScoutTarget } from "./scouts";
import { PollDepsContext, scopedHosts, useConsolePeers } from "./scope";
import { stateOf, type State, type Tone } from "./state";

/** Why nobody is fixing an open finding: its ticket's run is stale on
 *  `/status`, or the run that raised it ended failed or paused, or no run
 *  of it is live. */
export type Idle = "stale" | "failed" | "paused" | "not_running";

/** What became of a row, as its icon and its one fate line. */
export interface RowFate {
  state: State;
  /** The icon's accessible name. */
  word: string;
  line: string;
  tone: Tone;
}

export const filedFate = (ticket: string): RowFate => ({ state: "ready_to_merge", word: "filed", line: `filed as ${ticket} · Backlog`, tone: "live" });

export const addressedFate = (by: string): RowFate => ({ state: "ready_to_merge", word: "addressed", line: `addressed by ${by}`, tone: "live" });

export const beingFixedFate = (ticket: string): RowFate => ({ state: "running", word: "being fixed", line: `being fixed by ${ticket}`, tone: "live" });

/** The title of "File ticket" on a project daemon, which has no `POST /tickets`. */
export const HOST_ONLY = "Only a host daemon files tickets";

/** The row's action: steer an open finding nobody is fixing into its
 *  ticket's next run, file an advisory thread as a Backlog ticket, mark
 *  a ledger or unfiled follow-up addressed or link it to an open ticket,
 *  or unlink a linked follow-up, at the row's daemon `base`.
 *  `off` is the title of a button drawn disabled. */
export type RowAction =
  | { kind: "steer"; base: string; ticket: string; note: string; off: string | null }
  | { kind: "file"; base: string; body: string; off: string | null }
  | { kind: "address"; base: string; id: number; linkable: boolean; off: string | null }
  | { kind: "unlink"; base: string; id: number; key: string; linkable: boolean; off: string | null };

/** One folding row of the page, built from a finding, a follow-up or an advisory thread. */
export interface FindingRowView {
  key: string;
  severity: Severity | null;
  category: FindingCategory;
  tag: { text: string; filled: boolean } | null;
  title: string;
  text: string;
  project: string;
  path: string | null;
  place: string;
  fate: RowFate;
  /** The run that raised it, on finding rows only. */
  run: number | null;
  action: RowAction | null;
  /** On open findings and follow-ups only. */
  scout: ScoutTarget | null;
  /** The host's successful `/findings` read count that produced this row. */
  read: number;
}

interface TaggedFinding {
  project: string;
  ticket: string;
  run: number;
  entry: HistoryFinding;
  /** The round that raised it, and when that round ended. */
  round: number;
  at: number;
  row: FindingRowView;
}

export interface OpenFinding extends TaggedFinding {
  /** Null while a live run of the ticket is on it. */
  idle: Idle | null;
}

interface FollowUp {
  pending: boolean;
  at: number;
  row: FindingRowView;
}

interface CleanReview {
  project: string;
  ticket: string;
  run: number;
  round: number;
  reviewer: string | null;
}

export interface DefectView extends TicketDefect {
  project: string;
  base: string;
  actions: boolean;
}

export interface FindingsPage {
  project: string | undefined;
  /** Whether some scoped host has answered `/findings`, or lacks it. */
  answered: boolean;
  reviews: number;
  findings: number;
  /** Pending `feature` follow-ups: each a Backlog draft once its PR merges. */
  drafts: number;
  open: OpenFinding[];
  followUps: FollowUp[];
  settled: TaggedFinding[];
  clean: CleanReview[];
  defects: DefectView[];
}

type Host = HostRecord<ContractBodies>;

function inWindow(round: Round, { since, until }: FindingsWindow): boolean {
  const at = round.ended_ms ?? round.started_ms;
  return at >= since && (until == null || at < until);
}

function ledgerRows(run: FindingsRun): LedgerRow[] {
  return run.ledger.map((row) => ({ ...row, run: run.run, ticket: run.ticket }));
}

interface Entry {
  entry: HistoryFinding;
  round: number;
  at: number;
  /** The round after the one that raised it, where a fixed finding was gone. */
  next: number | null;
}

/** Each finding of `run` once, at the newest round in the window that raised it. */
function newestEntries(run: FindingsRun, window: FindingsWindow): Entry[] {
  const windowed = new Map(run.rounds.filter((round) => inWindow(round, window)).map((round) => [round.round, round]));
  const numbers = run.rounds.map((round) => round.round).sort((a, b) => a - b);
  const seen = new Set<string>();
  const entries: Entry[] = [];
  for (const history of findingsHistory(run.rounds, ledgerRows(run))) {
    const round = windowed.get(history.round);
    if (round == null) continue;
    const next = numbers.find((number) => number > history.round) ?? null;
    for (const entry of history.findings) {
      const key = findingKey(entry.finding);
      if (seen.has(key)) continue;
      seen.add(key);
      entries.push({ entry, round: round.round, at: round.ended_ms ?? round.started_ms, next });
    }
  }
  return entries;
}

function liveRunsOf(ticket: string, status: Status | undefined): { run: StatusRun; state: State }[] {
  const staleMs = status?.thresholds.heartbeat_stale_ms ?? Infinity;
  return (status?.runs ?? []).filter((each) => each.ticket === ticket).map((each) => ({ run: each, state: stateOf({ run: each, staleMs }) }));
}

function idleOf(run: FindingsRun, live: { state: State }[]): Idle | null {
  if (live.some((each) => each.state === "running")) return null;
  if (live.some((each) => each.state === "stale")) return "stale";
  const ended = stateOf({ run, staleMs: Infinity });
  if (ended === "failed" || ended === "paused") return ended;
  return "not_running";
}

const RANK = { must: 0, should: 1, nit: 2 };
const worstFirst = (a: TaggedFinding, b: TaggedFinding) =>
  RANK[severityOf(a.entry.finding)] - RANK[severityOf(b.entry.finding)] || b.round - a.round || b.at - a.at;
const pendingFirst = (a: FollowUp, b: FollowUp) => Number(b.pending) - Number(a.pending) || b.at - a.at;

const IDLE_WORDS: Record<Idle, string> = {
  stale: "the run is stale",
  failed: "the run failed",
  paused: "the run is paused",
  not_running: "the ticket has no run",
};

// A DECLINE line's lead: its bullet, the word, a cited `path:line` and the dash before the reason.
const DECLINE_LEAD_RE = /^\s*(?:(?:[-*+]|\d+[.)])\s+)?DECLINE\b\s*:?\s*(?:[\w./-]+:\d+\s*)?(?:[-–—:]+\s*)?/i;

function openFate(idle: Idle | null, live: StatusRun | undefined): RowFate {
  if (idle != null) {
    return { state: "needs_you", word: "open, nobody fixing it", line: `open · ${IDLE_WORDS[idle]}, so nobody is fixing it`, tone: "ask" };
  }
  const round = live == null ? null : reviewRound({ phase: live.phase, round: live.round + 1, max_rounds: live.max_rounds });
  const doing = live == null ? "" : ` · ${phaseLabel(live.phase)}${round == null ? "" : `, ${round}`}`;
  return { state: "running", word: "being fixed", line: `being fixed${doing}`, tone: "live" };
}

function settledFate(found: Entry, merged: boolean): RowFate {
  const { entry } = found;
  if (entry.fate === "declined") {
    const reason = (entry.sentence ?? "").replace(DECLINE_LEAD_RE, "").trim();
    return { state: "failed", word: "declined", line: reason === "" ? "declined" : `declined · ${reason}`, tone: "ink-2" };
  }
  if (entry.fate === "open" && merged) return { state: "needs_you", word: "merged open", line: "merged with this finding open", tone: "ink-2" };
  return { state: "ready_to_merge", word: "fixed", line: `fixed in round ${found.next ?? found.round + 1}`, tone: "ink-2" };
}

function followUpFate(row: FollowUpRow, run: FindingsRun | undefined): RowFate {
  switch (row.state) {
    case "pending": {
      const waiting = { state: "queued", word: "follow-up", tone: "ink-2" } as const;
      if (row.kind === "guardrail") return { ...waiting, line: `joins the findings ledger when ${row.ticket} merges` };
      const when = run?.pr_url ? prLabel(run.pr_url) : row.ticket;
      return { ...waiting, line: `becomes a Backlog draft when ${when} merges` };
    }
    case "filed":
      return filedFate(row.filed_as ?? "a ticket");
    case "duplicate":
      return { state: "ready_to_merge", word: "already filed", line: `already in Backlog as ${row.duplicate_of ?? "a ticket"}`, tone: "ink-2" };
    case "ledger":
      return { state: "ready_to_merge", word: "in the ledger", line: `added to the findings ledger when ${row.ticket} merged`, tone: "ink-2" };
    case "superseded":
      return { state: "abandoned", word: "superseded", line: "superseded by a later fix commit", tone: "ink-2" };
    case "unfiled":
      return { state: "failed", word: "not filed", line: row.error ? `not filed: ${row.error}` : "not filed", tone: "bad" };
    case "addressed":
      return addressedFate(row.addressed_by ?? "a change");
    case "being_fixed":
      return beingFixedFate(row.being_fixed_by ?? "a ticket");
  }
}

/** The bold lead, else the text's first sentence, over the text and the requirement a criterion finding failed. */
function titled(message: string): { title: string; text: string } {
  const { title, body, criterion } = findingParts(message);
  if (title != null) return { title, text: criterion == null ? body : [body, criterion].filter(Boolean).join("\n\n") };
  const sentence = /^[\s\S]*?[.!?](?=\s|$)/.exec(body.trim());
  return { title: (sentence?.[0] ?? body).trim(), text: body };
}

const placeOf = (path: string, line: number | null | undefined) => (line == null ? path : `${path}:${line}`);

function findingRow(project: string, base: string, run: FindingsRun, found: Entry, fate: RowFate, read: number): FindingRowView {
  const { finding } = found.entry;
  const path = findingPath(finding);
  return {
    key: `${base} ${run.run} ${findingKey(finding)}`,
    severity: severityOf(finding),
    category: categoryOf(finding),
    tag: finding.criterion ? { text: finding.criterion, filled: false } : null,
    ...titled(finding.message),
    project,
    path,
    place: `${placeOf(path, finding.line)} · ${run.ticket} · round ${found.round}`,
    fate,
    run: run.run,
    action: null,
    scout: null,
    read,
  };
}

/** A scout on the run that raised the finding or follow-up of `ticket`
 *  titled `title`, asked with its path and line when it has a path. */
function findingScout(project: string, ticket: string, run: number, row: { title: string; path: string | null; line: number | null | undefined }, actions: boolean): ScoutTarget {
  const where = !row.path ? "" : ` (${placeOf(row.path, row.line)})`;
  const ask = `Check this finding from ${ticket}: ${row.title}${where}`;
  return { project, about: `run:${run}`, kind: "bug", ask, off: actions ? null : ACTIONS_OFF };
}

/** Steering an open finding hands it, as it stands, to its ticket's next run as an amendment. */
function steerAction(base: string, ticket: string, found: Entry, actions: boolean): RowAction {
  const { finding } = found.entry;
  const note = `Review finding from round ${found.round}, still open: ${placeOf(findingPath(finding), finding.line)} — ${finding.message}`;
  return { kind: "steer", base, ticket, note, off: actions ? null : ACTIONS_OFF };
}

/** The finding a follow-up came from, when its run's rounds still hold it. */
function sourceOf(row: FollowUpRow, run: FindingsRun | undefined): Finding | undefined {
  if (row.path == null) return undefined;
  const findings = (run?.rounds ?? []).flatMap((round) => round.findings);
  return findings.find((finding) => findingPath(finding) === row.path && (row.line == null || finding.line === row.line));
}

function followUpRow(project: string, base: string, row: FollowUpRow, run: FindingsRun | undefined, actions: boolean, linkable: boolean, read: number): FindingRowView {
  const source = sourceOf(row, run);
  const { title, text } = titled(row.text);
  const addressable = row.state === "ledger" || row.state === "unfiled";
  const off = actions ? null : ACTIONS_OFF;
  const action: RowAction | null = addressable
    ? { kind: "address", base, id: row.id, linkable, off }
    : row.state === "being_fixed"
      ? { kind: "unlink", base, id: row.id, key: row.being_fixed_by ?? "the ticket", linkable, off }
      : null;
  return {
    key: `${base} follow-up ${row.id}`,
    severity: source == null ? null : severityOf(source),
    category: source == null ? "uncategorized" : categoryOf(source),
    tag: { text: row.kind, filled: true },
    title,
    text,
    project,
    path: row.path,
    place: row.path == null ? row.ticket : `${placeOf(row.path, row.line)} · ${row.ticket}`,
    fate: followUpFate(row, run),
    run: null,
    action,
    scout: findingScout(project, row.ticket, row.run, { title, path: row.path, line: row.line }, actions),
    read,
  };
}

// A bot thread's summary leads with the link to its thread.
const THREAD_LINK_RE = /^\s*https?:\/\/\S+?:\s+/;

/** The Backlog ticket an advisory thread files as: its first line as the title, the whole thread, and where it was raised. */
function threadTicket(run: FindingsRun, message: string): string {
  const head = message.replace(THREAD_LINK_RE, "").trim().split("\n")[0]!.trim();
  const where = run.pr_url ? ` on ${prLabel(run.pr_url)}` : "";
  return `# ${head}\n\n## Summary\n\n${message.trim()}\n\nRaised as an advisory thread${where} for ${run.ticket}.\n`;
}

function advisoryRow(project: string, base: string, run: FindingsRun, advisory: AdvisoryFinding, index: number, actions: boolean, read: number): FindingRowView {
  const pr = run.pr_url ? `${prLabel(run.pr_url)} · ` : "";
  const off = !actions ? ACTIONS_OFF : underHost(base) ? null : HOST_ONLY;
  return {
    key: `${base} ${run.run} advisory ${index}`,
    severity: null,
    category: "uncategorized",
    tag: { text: "bot thread", filled: true },
    ...titled(advisory.message),
    project,
    path: null,
    place: `${pr}${run.ticket} · advisory`,
    fate: { state: "queued", word: "advisory", line: "noted, not acted on", tone: "wait" },
    run: null,
    action: { kind: "file", base, body: threadTicket(run, advisory.message), off },
    scout: null,
    read,
  };
}

const newestRound = (run: FindingsRun) => Math.max(0, ...run.rounds.map((round) => round.ended_ms ?? round.started_ms));

function addHost(page: FindingsPage, host: Host, answer: Findings, window: FindingsWindow, read: number): void {
  const project = host.project == null ? host.label : projectName(host.project);
  const status = host.contract_error ? undefined : (host.status ?? undefined);
  const actions = host.status?.actions === true;
  for (const run of answer.runs) {
    const windowed = run.rounds.filter((round) => inWindow(round, window));
    page.reviews += windowed.length;
    for (const round of windowed) {
      if (round.verdict === "pass" && round.findings.length === 0) {
        page.clean.push({ project, ticket: run.ticket, run: run.run, round: round.round, reviewer: round.reviewer_model });
      }
    }
    const merged = run.outcome === "merged";
    const entries = newestEntries(run, window);
    page.findings += entries.length;
    const live = liveRunsOf(run.ticket, status);
    for (const found of entries) {
      const { entry } = found;
      if (entry.fate === "follow_up") continue;
      const tagged = { project, ticket: run.ticket, run: run.run, entry, round: found.round, at: found.at };
      if (entry.fate === "open" && !merged) {
        const idle = idleOf(run, live);
        const fixing = live.find((each) => each.state === "running")?.run;
        const row = findingRow(project, host.base, run, found, openFate(idle, fixing), read);
        if (idle != null) row.action = steerAction(host.base, run.ticket, found, actions);
        row.scout = findingScout(project, run.ticket, run.run, { title: row.title, path: row.path, line: entry.finding.line }, actions);
        page.open.push({ ...tagged, idle, row });
      } else {
        page.settled.push({ ...tagged, row: findingRow(project, host.base, run, found, settledFate(found, merged), read) });
      }
    }
    run.advisories.forEach((advisory, index) => {
      page.followUps.push({ pending: false, at: newestRound(run), row: advisoryRow(project, host.base, run, advisory, index, actions, read) });
    });
  }
  const linkable = answer.linkable === true;
  for (const row of answer.follow_ups) {
    const run = answer.runs.find((each) => each.run === row.run);
    page.followUps.push({ pending: row.state === "pending", at: row.created_ms, row: followUpRow(project, host.base, row, run, actions, linkable, read) });
    if (row.kind === "feature" && row.state === "pending") page.drafts += 1;
  }
  for (const defect of answer.ticket_defects) page.defects.push({ ...defect, project, base: host.base, actions });
}

function useSortedPage(hosts: Host[], window: FindingsWindow, project: string | undefined): FindingsPage {
  const { answered, answers } = useFindings(hosts, window, useContext(PollDepsContext));
  const page: FindingsPage = { project, answered, reviews: 0, findings: 0, drafts: 0, open: [], followUps: [], settled: [], clean: [], defects: [] };
  for (const { host, findings, read } of answers) addHost(page, host, findings, window, read);
  page.open.sort(worstFirst);
  page.settled.sort(worstFirst);
  page.followUps.sort(pendingFirst);
  page.defects.sort((a, b) => b.at - a.at);
  return page;
}

export function byProject<T>(items: T[], projectOf: (item: T) => string): { project: string; items: T[] }[] {
  const split = new Map<string, T[]>();
  for (const item of items) {
    const project = projectOf(item);
    const bucket = split.get(project);
    if (bucket) bucket.push(item);
    else split.set(project, [item]);
  }
  return [...split].map(([project, items]) => ({ project, items })).sort((a, b) => b.items.length - a.items.length || a.project.localeCompare(b.project));
}

/** The scoped fleet's findings and ticket defects in `search`'s window, sorted into the page's groups. */
export function useFindingsPage(search: FindingsSearch): FindingsPage {
  const peers = useConsolePeers();
  const { project } = useSearch({ from: "__root__" });
  return useSortedPage(scopedHosts(peers.hosts, project), findingsWindow(search, peers.now), project);
}

/** The size of the page's Open group for `hosts`' week before `now`. */
export function useOpenCount(hosts: Host[], now: number): number {
  return useSortedPage(hosts, findingsWindow({}, now), undefined).open.length;
}

export const SEVERITIES = ["must", "should", "nit"] as const satisfies readonly Severity[];
export const FINDING_STATUSES = ["open", "follow_up", "fixed", "declined", "clean", "defect"] as const;
export type FindingStatus = (typeof FINDING_STATUSES)[number];
export const FINDING_CATEGORIES = ["correctness", "security", "tests", "performance", "maintainability", "docs", "uncategorized"] as const;
export type FindingCategory = (typeof FINDING_CATEGORIES)[number];

/** A category outside the reviewers' closed list reads as uncategorized. */
function categoryOf({ category }: Finding): FindingCategory {
  return FINDING_CATEGORIES.includes(category as FindingCategory) ? (category as FindingCategory) : "uncategorized";
}

export const FINDINGS_RANGES = ["7d", "30d", "90d"] as const satisfies readonly FindingsRange[];
export const DEFAULT_FINDINGS_RANGE: FindingsRange = "7d";

export interface FindingsSearch {
  range?: FindingsRange;
  from?: string;
  to?: string;
  severity?: string;
  category?: string;
  status?: string;
}

export function validateFindingsSearch(search: Record<string, unknown>): FindingsSearch {
  const { range, severity, category, status } = search;
  const from = validDay(search.from);
  const to = validDay(search.to);
  return {
    range: range !== DEFAULT_FINDINGS_RANGE && FINDINGS_RANGES.includes(range as FindingsRange) ? (range as FindingsRange) : undefined,
    from,
    to: to != null && (from == null || to >= from) ? to : undefined,
    severity: keptList(severity, SEVERITIES),
    category: keptList(category, FINDING_CATEGORIES),
    status: keptList(status, FINDING_STATUSES),
  };
}

/** A merged finding left open counts as open. */
const settledStatus = ({ entry }: TaggedFinding): FindingStatus => (entry.fate === "declined" ? "declined" : entry.fate === "open" ? "open" : "fixed");

interface Facet {
  severity: Severity | null;
  category: FindingCategory | null;
  status: FindingStatus;
}

interface Picked {
  severity: string[];
  category: string[];
  status: string[];
}

const passes = (picked: string[], value: string | null) => picked.length === 0 || (value != null && picked.includes(value));
const kept = (picked: Picked, facet: Facet, skip?: keyof Picked) =>
  (Object.keys(picked) as (keyof Picked)[]).every((key) => key === skip || passes(picked[key], facet[key]));

const openFacet = ({ row }: OpenFinding): Facet => ({ severity: row.severity, category: row.category, status: "open" });
const followUpFacet = ({ row }: FollowUp): Facet => ({ severity: row.severity, category: row.category, status: "follow_up" });
const settledFacet = (each: TaggedFinding): Facet => ({ severity: each.row.severity, category: each.row.category, status: settledStatus(each) });
const CLEAN: Facet = { severity: null, category: null, status: "clean" };
const DEFECT: Facet = { severity: null, category: null, status: "defect" };

export function filteredPage(page: FindingsPage, picked: Picked): FindingsPage {
  return {
    ...page,
    open: page.open.filter((each) => kept(picked, openFacet(each))),
    followUps: page.followUps.filter((each) => kept(picked, followUpFacet(each))),
    settled: page.settled.filter((each) => kept(picked, settledFacet(each))),
    clean: page.clean.filter(() => kept(picked, CLEAN)),
    defects: page.defects.filter(() => kept(picked, DEFECT)),
  };
}

export function facetCounts(page: FindingsPage, picked: Picked): {
  severity: Record<Severity, number>;
  category: Record<FindingCategory, number>;
  status: Record<FindingStatus, number>;
} {
  const facets = [
    ...page.open.map(openFacet),
    ...page.followUps.map(followUpFacet),
    ...page.settled.map(settledFacet),
    ...page.clean.map(() => CLEAN),
    ...page.defects.map(() => DEFECT),
  ];
  const tally = <K extends string>(keys: readonly K[], match: (facet: Facet, key: K) => boolean) =>
    Object.fromEntries(keys.map((key) => [key, facets.filter((facet) => match(facet, key)).length])) as Record<K, number>;
  return {
    severity: tally(SEVERITIES, (facet, key) => facet.severity === key && kept(picked, facet, "severity")),
    category: tally(FINDING_CATEGORIES, (facet, key) => facet.category === key && kept(picked, facet, "category")),
    status: tally(FINDING_STATUSES, (facet, key) => facet.status === key && kept(picked, facet, "status")),
  };
}
