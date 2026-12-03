import { useContext } from "react";
import { fetchConfig, pathMatchesPath, TRACKED_TREE_PATH } from "../lib/config";
import { keepPreviousData, useQueries, useQuery } from "@tanstack/react-query";
import type { z } from "zod";
import type { ReadinessMap } from "../lib/attention";
import { SHIPPED_PAGE } from "../hooks/useShipped";
import {
  attentionSchema,
  boardSchema,
  findingsSchema,
  flowSchema,
  historySchema,
  holdsSchema,
  hostStatusSchema,
  ledgerSchema,
  mergeQueueSchema,
  mergeReadinessSchema,
  pathMatchesSchema,
  trackedTreeSchema,
  peersSchema,
  runAsksSchema,
  runDetailSchema,
  runFilesSchema,
  runTurnsSchema,
  searchSchema,
  shippedSchema,
  statusSchema,
  storyDetailSchema,
  ticketDetailSchema,
  ticketSearchSchema,
  transcriptSchema,
  type Board,
  type BoardStory,
  type Findings,
  type Flow,
  type History,
  type Ledger,
  type LedgerEntry,
  type MergeQueue,
  type Peers,
  type SearchFinding,
  type SearchRun,
  type SearchScout,
  type SearchTicket,
  type StoryDetail,
} from "../lib/contract.gen";
import { PROJECTS_PREFIX, rootOf, underHost, type HostRecord } from "../lib/hosts";
import { LEDGER_LIMIT, localMidnight } from "../lib/ledger";
import { projectName } from "../lib/derive";
import {
  AnswerError,
  defaultPollDeps,
  fetchJson,
  isHostBody,
  MERGE_READINESS_POLLS,
  POLL_INTERVAL_MS,
  REQUEST_TIMEOUT_MS,
  type Fetch,
  type PollBodies,
} from "../lib/poll";
import { runKey } from "../lib/runs";
import type { FlowBucket } from "./flow";
import { PollDepsContext, scopedHosts } from "./scope";
import { mergedRows, shippedUrl, tagRows, todayMerges } from "../lib/shipped";
import type { ShippedRow, ShippedWireRow } from "../lib/types";

/** One daemon route's cache key: the base it hangs off and its path. */
export function routeKey(base: string, path: string): readonly ["route", string, string] {
  return ["route", base, path];
}

/** One route's JSON, parsed with `schema` and abandoned at `REQUEST_TIMEOUT_MS`. */
export function fetchRoute<T>(fetch: Fetch, url: string, schema: z.ZodType<T>): Promise<T> {
  return fetchJson(fetch, url, schema, AbortSignal.timeout(REQUEST_TIMEOUT_MS));
}

const READINESS_INTERVAL_MS = MERGE_READINESS_POLLS * POLL_INTERVAL_MS;

/** `/runs/N/merge` at `base` as a query, shared by every reader of it. */
export function readinessQuery(base: string, run: number, fetch: Fetch) {
  const path = `/runs/${run}/merge`;
  return {
    queryKey: routeKey(base, path),
    queryFn: () => fetchRoute(fetch, `${base}${path}`, mergeReadinessSchema),
    refetchInterval: READINESS_INTERVAL_MS,
    staleTime: READINESS_INTERVAL_MS,
  };
}

interface Park {
  key: string;
  base: string;
  run: number;
}

function pullRequestParks(hosts: HostRecord<PollBodies>[]): Park[] {
  const parks: Park[] = [];
  for (const host of hosts) {
    for (const item of host.attention?.items ?? []) {
      if (item.kind !== "pr_open" || item.park_kind !== "pull_request") continue;
      if (typeof item.run !== "number" || !Number.isFinite(item.run)) continue;
      parks.push({ key: runKey(host.key, item.run), base: host.base, run: item.run });
    }
  }
  return parks;
}

/** The merge readiness of every `pull_request` park on `hosts`, one query
 *  each. A park whose latest read failed is left out, so an earlier ready
 *  answer never outlives a refusal. */
export function useReadiness(hosts: HostRecord<PollBodies>[], deps: { fetch: Fetch } = defaultPollDeps): ReadinessMap {
  const parks = pullRequestParks(hosts);
  const results = useQueries({
    queries: parks.map((park) => readinessQuery(park.base, park.run, deps.fetch)),
  });
  const readiness = new Map<string, { ready: boolean; reason?: string }>();
  parks.forEach((park, index) => {
    const result = results[index];
    if (result?.status === "success") readiness.set(park.key, { ready: result.data.ready, reason: result.data.reason ?? undefined });
  });
  return readiness;
}

/** `/runs/N` at `base`, read again every `POLL_INTERVAL_MS` while mounted;
 *  idle with no run. */
export function useRun(base: string | null, id: number | null, deps: { fetch: Fetch }) {
  const path = `/runs/${String(id)}`;
  return useQuery({
    queryKey: routeKey(base ?? "", path),
    queryFn: () => fetchRoute(deps.fetch, `${base}${path}`, runDetailSchema),
    enabled: base != null && id != null,
    refetchInterval: POLL_INTERVAL_MS,
    staleTime: POLL_INTERVAL_MS,
  });
}

export function useRunFiles(base: string, id: number, open: boolean, live: boolean, deps: { fetch: Fetch }) {
  const path = `/runs/${id}/files`;
  return useQuery({
    queryKey: [...routeKey(base, path), live],
    queryFn: () => fetchRoute(deps.fetch, `${base}${path}`, runFilesSchema),
    enabled: open,
    refetchInterval: live ? POLL_INTERVAL_MS : false,
    staleTime: POLL_INTERVAL_MS,
  });
}

export function useRunTurns(base: string, id: number, open: boolean, live: boolean, deps: { fetch: Fetch }) {
  const path = `/runs/${id}/turns`;
  return useQuery({
    queryKey: [...routeKey(base, path), live],
    queryFn: () => fetchRoute(deps.fetch, `${base}${path}`, runTurnsSchema),
    enabled: open,
    refetchInterval: live ? POLL_INTERVAL_MS : false,
    staleTime: POLL_INTERVAL_MS,
  });
}

export function useTurnTranscript(base: string, run: number, turn: number, deps: { fetch: Fetch }) {
  const path = `/runs/${run}/turns/${turn}/transcript`;
  return useQuery({
    queryKey: routeKey(base, path),
    queryFn: () => fetchRoute(deps.fetch, `${base}${path}`, transcriptSchema),
    staleTime: Number.POSITIVE_INFINITY,
    retry: false,
  });
}

/** A route's 404 is null, not a failure: a daemon without the route, or
 *  without the thing it names. */
export async function routeOrNone<T>(fetch: Fetch, url: string, schema: z.ZodType<T>): Promise<T | null> {
  try {
    return await fetchRoute(fetch, url, schema);
  } catch (failure) {
    if (failure instanceof AnswerError && failure.status === 404) return null;
    throw failure;
  }
}

/** `/runs/N/asks` at `base`, read again every `POLL_INTERVAL_MS` while
 *  mounted; null from a daemon without the route, idle with no run. */
export function useRunAsks(base: string | null, run: number | null, deps: { fetch: Fetch }) {
  const path = `/runs/${String(run)}/asks`;
  return useQuery({
    queryKey: routeKey(base ?? "", path),
    queryFn: () => routeOrNone(deps.fetch, `${base}${path}`, runAsksSchema),
    enabled: base != null && run != null,
    refetchInterval: POLL_INTERVAL_MS,
    staleTime: POLL_INTERVAL_MS,
  });
}

/** `/tickets/KEY` at `base` as a query, read again every `POLL_INTERVAL_MS`
 *  while mounted; null when the daemon has not mirrored it. */
export function ticketQuery(base: string, key: string, fetch: Fetch) {
  const path = `/tickets/${encodeURIComponent(key)}`;
  return {
    queryKey: routeKey(base, path),
    queryFn: () => routeOrNone(fetch, `${base}${path}`, ticketDetailSchema),
    refetchInterval: POLL_INTERVAL_MS,
    staleTime: POLL_INTERVAL_MS,
  };
}

export function useTicket(base: string, key: string, deps: { fetch: Fetch }, enabled = true) {
  return useQuery({ ...ticketQuery(base, key, deps.fetch), enabled });
}

/** Each status-answering host's `/tickets?q=` answer for `text`, as its
 *  base to the keys it named; asked once per host and text, idle while
 *  `text` is blank. A host whose read failed names none. */
export function useTicketSearch(hosts: HostRecord<PollBodies>[], text: string, deps: { fetch: Fetch }): Map<string, Set<string>> {
  const asked = text.trim() === "" ? [] : hosts.filter((host) => host.status != null);
  const path = `/tickets?q=${encodeURIComponent(text.trim())}`;
  const results = useQueries({
    queries: asked.map((host) => ({
      queryKey: routeKey(host.base, path),
      queryFn: () => routeOrNone(deps.fetch, `${host.base}${path}`, ticketSearchSchema),
      staleTime: POLL_INTERVAL_MS,
    })),
  });
  const hits = new Map<string, Set<string>>();
  asked.forEach((host, index) => {
    const result = results[index];
    if (result?.status === "success" && result.data) hits.set(host.base, new Set(result.data.tickets));
  });
  return hits;
}

/** One `/search` hit and the host whose daemon answered it. */
interface HostHit<R, T> {
  host: R;
  hit: T;
}

interface SearchAll<R> {
  tickets: HostHit<R, SearchTicket>[];
  runs: HostHit<R, SearchRun>[];
  scouts: HostHit<R, SearchScout>[];
  findings: HostHit<R, SearchFinding>[];
  /** Whether a host asked has yet to answer or fail. */
  pending: boolean;
}

/** Each status-answering host's `/search?q=` answer for `text`, merged per
 *  group in fleet order, each hit with its host; idle while `text` is
 *  blank. A host whose daemon lacks the route, or whose read failed, adds
 *  nothing. */
export function useSearchAll<R extends HostRecord<PollBodies>>(hosts: R[], text: string, deps: { fetch: Fetch }): SearchAll<R> {
  const asked = text.trim() === "" ? [] : hosts.filter((host) => host.status != null);
  const path = `/search?q=${encodeURIComponent(text.trim())}`;
  const results = useQueries({
    queries: asked.map((host) => ({
      queryKey: routeKey(host.base, path),
      queryFn: () => routeOrNone(deps.fetch, `${host.base}${path}`, searchSchema),
      staleTime: POLL_INTERVAL_MS,
      retry: false,
    })),
  });
  const answers = asked.flatMap((host, index) => {
    const data = results[index]?.data;
    return data ? [{ host, data }] : [];
  });
  return {
    tickets: answers.flatMap(({ host, data }) => data.tickets.map((hit) => ({ host, hit }))),
    runs: answers.flatMap(({ host, data }) => data.runs.map((hit) => ({ host, hit }))),
    scouts: answers.flatMap(({ host, data }) => data.scouts.map((hit) => ({ host, hit }))),
    findings: answers.flatMap(({ host, data }) => data.findings.map((hit) => ({ host, hit }))),
    pending: results.some((result) => result.status === "pending"),
  };
}

export interface StoryAnswer<R> {
  /** The host whose project bears the asked name, if one does. */
  host: R | null;
  /** The story; null once its daemon answered 404, undefined before any answer. */
  story: StoryDetail | null | undefined;
}

/** `/stories/KEY` at `base`, read again every `POLL_INTERVAL_MS` while
 *  mounted; null once it answered 404, idle with no key. */
export function useStoryAt(base: string | null, key: string | null, deps: { fetch: Fetch }) {
  const path = `/stories/${encodeURIComponent(key ?? "")}`;
  return useQuery({
    queryKey: routeKey(base ?? "", path),
    queryFn: () => routeOrNone(deps.fetch, `${base}${path}`, storyDetailSchema),
    enabled: base != null && key != null,
    refetchInterval: POLL_INTERVAL_MS,
    staleTime: POLL_INTERVAL_MS,
  });
}

/** `/stories/KEY` of the one host whose project is `project`; idle when no
 *  host serves it. */
export function useStory<R extends HostRecord<PollBodies>>(hosts: R[], project: string, key: string, deps: { fetch: Fetch }): StoryAnswer<R> {
  const host = scopedHosts(hosts, project)[0] ?? null;
  const { data } = useStoryAt(host?.base ?? null, key, deps);
  return { host, story: host == null ? undefined : data };
}

export interface DayLedger {
  /** Each scoped host's last good `/ledger` answer, by its record `key`. */
  answers: Map<string, Ledger>;
  /** Every host's entries since local midnight, newest first, each
   *  `project` the answering host's. */
  entries: LedgerEntry[];
}

/** Every `/ledger` entry of every answering host since local midnight
 *  before `now`, of any kind, so each answer also carries its outages. */
export function useDayLedger(hosts: HostRecord<PollBodies>[], now: number, deps: { fetch: Fetch } = defaultPollDeps): DayLedger {
  const answers = useAnswers(hosts, `/ledger?since=${localMidnight(now)}&limit=${LEDGER_LIMIT}`, ledgerSchema, deps);
  const projects = new Map(hosts.map((host) => [host.key, host.project]));
  const entries = Array.from(answers, ([key, answer]) => {
    const project = projects.get(key);
    return project == null ? answer.entries : answer.entries.map((entry) => ({ ...entry, project }));
  })
    .flat()
    .sort((a, b) => b.at - a.at);
  return { answers, entries };
}

const WINDOW_DAYS = 7;
const FINDINGS_LIMIT = 500;

/** The local midnight that starts `now`'s Monday-to-Sunday week. */
export function localMonday(now: number): number {
  const day = new Date(localMidnight(now));
  day.setDate(day.getDate() - ((day.getDay() + 6) % 7));
  return day.getTime();
}

/** Local midnight `WINDOW_DAYS - 1` days before `now`: today and the six
 *  days before it. */
export function weekSince(now: number): number {
  const day = new Date(localMidnight(now));
  day.setDate(day.getDate() - (WINDOW_DAYS - 1));
  return day.getTime();
}

export type FindingsRange = "7d" | "30d" | "90d";

export interface FindingsWindow {
  since: number;
  until: number | null;
}

const RANGE_DAYS: Record<Exclude<FindingsRange, "7d">, number> = { "30d": 30, "90d": 90 };

const dayAfter = (day: Date, days: number) => new Date(day.getFullYear(), day.getMonth(), day.getDate() + days).getTime();

function midnightOf(day: string): Date {
  const [year, month, date] = day.split("-").map(Number) as [number, number, number];
  return new Date(year, month - 1, date);
}

/** The window a Findings view asks for: `from` and `to`, local
 *  `YYYY-MM-DD` days, run from the midnight of `from` to the one after
 *  `to` and win over `range`, whose days end today. */
export function findingsWindow({ range, from, to }: { range?: FindingsRange; from?: string; to?: string }, now: number): FindingsWindow {
  if (from != null || to != null) {
    return { since: from == null ? 0 : midnightOf(from).getTime(), until: to == null ? null : dayAfter(midnightOf(to), 1) };
  }
  if (range == null || range === "7d") return { since: weekSince(now), until: null };
  return { since: dayAfter(new Date(now), 1 - RANGE_DAYS[range]), until: null };
}

/** Each scoped host's last good `/findings` answer in `window`, in fleet
 *  order; a host whose daemon lacks the route, or that never answered, is
 *  left out. `answered` is whether any host settled. */
export function useFindings<R extends HostRecord<PollBodies>>(
  hosts: R[],
  window: FindingsWindow,
  deps: { fetch: Fetch } = defaultPollDeps,
): { answered: boolean; answers: { host: R; findings: Findings }[] } {
  const asked = hosts.filter((host) => host.status != null);
  const path = `/findings?since=${window.since}&limit=${FINDINGS_LIMIT}${window.until == null ? "" : `&until=${window.until}`}`;
  const results = useQueries({
    queries: asked.map((host) => ({
      queryKey: routeKey(host.base, path),
      queryFn: () => routeOrNone(deps.fetch, `${host.base}${path}`, findingsSchema),
      refetchInterval: POLL_INTERVAL_MS,
      staleTime: POLL_INTERVAL_MS,
    })),
  });
  const answers = asked.flatMap((host, index) => {
    const findings = results[index]?.data;
    return findings ? [{ host, findings }] : [];
  });
  return { answered: results.some((result) => result.data !== undefined), answers };
}

/** Each status-answering host's last good `path` answer, by its record
 *  `key`; a host whose daemon lacks the route (404) has no entry. */
function useAnswers<T>(hosts: HostRecord<PollBodies>[], path: string, schema: z.ZodType<T>, deps: { fetch: Fetch }): Map<string, T> {
  const asked = hosts.filter((host) => host.status != null);
  const results = useQueries({
    queries: asked.map((host) => ({
      queryKey: routeKey(host.base, path),
      queryFn: () => routeOrNone(deps.fetch, `${host.base}${path}`, schema),
      refetchInterval: POLL_INTERVAL_MS,
      staleTime: POLL_INTERVAL_MS,
    })),
  });
  const answers = new Map<string, T>();
  asked.forEach((host, index) => {
    const data = results[index]?.data;
    if (data) answers.set(host.key, data);
  });
  return answers;
}

/** The most rows a daemon's `/history` answers at once. */
const HISTORY_CAP = 5000;

function historyQuery(host: HostRecord<PollBodies>, query: string, offset: number, limit: number, fetch: Fetch) {
  const path = `/history?${query}&offset=${offset}&limit=${limit}`;
  return {
    queryKey: routeKey(host.base, path),
    queryFn: () => routeOrNone(fetch, `${host.base}${path}`, historySchema),
    refetchInterval: POLL_INTERVAL_MS,
    staleTime: POLL_INTERVAL_MS,
    placeholderData: keepPreviousData,
  };
}

/** Each answering host's `/history?query` rows from `start` up to `end`, by
 *  its record `key`, asked `HISTORY_CAP` at a time: the first batch's
 *  `total` bounds the rest. A host's entry is its first answer with every
 *  batch's rows joined in order; a host without the route, or still missing
 *  a batch, has none. `settled` is whether a host was asked and every batch
 *  has its own answer or failure. */
export function useHistory(
  hosts: HostRecord<PollBodies>[], query: string, start: number, end: number, deps: { fetch: Fetch } = defaultPollDeps,
): { answers: Map<string, History>; settled: boolean } {
  const asked = hosts.filter((host) => host.status != null);
  const firsts = useQueries({ queries: asked.map((host) => historyQuery(host, query, start, Math.min(HISTORY_CAP, end - start), deps.fetch)) });
  const later = asked.flatMap((host, index) => {
    const stop = Math.min(end, firsts[index]?.data?.total ?? start);
    const offsets: number[] = [];
    for (let offset = start + HISTORY_CAP; offset < stop; offset += HISTORY_CAP) offsets.push(offset);
    return offsets.map((offset) => ({ host, offset, limit: Math.min(HISTORY_CAP, end - offset) }));
  });
  const rests = useQueries({ queries: later.map(({ host, offset, limit }) => historyQuery(host, query, offset, limit, deps.fetch)) });
  const answers = new Map<string, History>();
  asked.forEach((host, index) => {
    const first = firsts[index]?.data;
    const parts = later.flatMap((batch, at) => (batch.host === host ? [rests[at]?.data] : []));
    if (first && parts.every((part) => part)) answers.set(host.key, { ...first, rows: [first, ...parts].flatMap((part) => part!.rows) });
  });
  const results = [...firsts, ...rests];
  return { answers, settled: firsts.length > 0 && results.every((result) => result.isFetched && !result.isPlaceholderData) };
}

/** `/peers` at `origin`, read once while `enabled`: the hosts the first
 *  load names before the fleet's whole poll settles. */
export function usePeerList(origin: string, enabled: boolean, deps: { fetch: Fetch }): Peers | null {
  const { data } = useQuery({
    queryKey: routeKey(origin, "/peers"),
    queryFn: () => fetchRoute(deps.fetch, `${origin}/peers`, peersSchema),
    enabled,
    staleTime: Number.POSITIVE_INFINITY,
  });
  return data ?? null;
}

function isHostRoot(host: HostRecord<PollBodies>): boolean {
  return host.host_status != null && host.name == null;
}

export function isConfirmedProjectless(host: HostRecord<PollBodies>): boolean {
  return isHostRoot(host) && host.host_status!.projects.length === 0 && (host.root_status_ok ?? !host.root_failed);
}

function hasUnnamedProject(host: HostRecord<PollBodies>, project?: string): boolean {
  const entries = host.host_status?.projects;
  if (!entries) return false;
  return entries.some((entry) => entry.name == null && (project == null || projectName(entry.path) === project));
}

type IdentityCheck = "match" | "mismatch" | "unknown";

function routeNameOf(host: HostRecord<PollBodies>): string | null {
  if (host.name != null) return host.name;
  if (!underHost(host.base)) return null;
  const tail = host.base.slice(rootOf(host.base).length + PROJECTS_PREFIX.length);
  try {
    return decodeURIComponent(tail);
  } catch {
    return tail;
  }
}

async function probeProjectStatus(fetch: Fetch, url: string, expectedProject: string): Promise<IdentityCheck> {
  try {
    const body = await fetchJson<unknown>(fetch, url, undefined, AbortSignal.timeout(REQUEST_TIMEOUT_MS));
    if (isHostBody(body)) return "mismatch";
    const parsed = statusSchema.safeParse(body);
    if (!parsed.success) return "unknown";
    return parsed.data.project === expectedProject ? "match" : "mismatch";
  } catch {
    return "unknown";
  }
}

async function probeProjectAttention(fetch: Fetch, url: string, expectedProject: string): Promise<IdentityCheck> {
  try {
    const body = await fetchJson<unknown>(fetch, url, undefined, AbortSignal.timeout(REQUEST_TIMEOUT_MS));
    const parsed = attentionSchema.safeParse(body);
    if (!parsed.success) return "unknown";
    return parsed.data.project === expectedProject ? "match" : "mismatch";
  } catch {
    return "unknown";
  }
}

async function probeHostStatus(fetch: Fetch, root: string, name: string | null, expectedProject: string): Promise<IdentityCheck> {
  try {
    const body = await fetchJson<unknown>(fetch, `${root}/status`, undefined, AbortSignal.timeout(REQUEST_TIMEOUT_MS));
    if (!isHostBody(body)) return "mismatch";
    const parsed = hostStatusSchema.safeParse(body);
    if (!parsed.success) return "unknown";
    const entry = parsed.data.projects.find((item) => item.name === name);
    return entry != null && entry.path === expectedProject ? "match" : "mismatch";
  } catch {
    return "unknown";
  }
}

async function probeProjectIdentity(
  fetch: Fetch,
  host: HostRecord<PollBodies>,
  expectedProject: string,
): Promise<IdentityCheck> {
  if (underHost(host.base)) {
    const rootIdentity = await probeHostStatus(fetch, rootOf(host.base), routeNameOf(host), expectedProject);
    if (rootIdentity !== "unknown") return rootIdentity;
    const projectIdentity = await probeProjectStatus(fetch, `${host.base}/status`, expectedProject);
    if (projectIdentity !== "unknown") return projectIdentity;
    return probeProjectAttention(fetch, `${host.base}/attention`, expectedProject);
  }
  const statusIdentity = await probeProjectStatus(fetch, `${host.base}/status`, expectedProject);
  if (statusIdentity !== "unknown") return statusIdentity;
  return probeProjectAttention(fetch, `${host.base}/attention`, expectedProject);
}

const inFlightIdentity = new WeakMap<Fetch, Map<string, Promise<IdentityCheck>>>();

function confirmProjectIdentity(
  fetch: Fetch,
  host: HostRecord<PollBodies>,
  expectedProject: string,
): Promise<IdentityCheck> {
  const key = `${host.base}\0${expectedProject}`;
  let pending = inFlightIdentity.get(fetch);
  if (!pending) {
    pending = new Map();
    inFlightIdentity.set(fetch, pending);
  }
  const existing = pending.get(key);
  if (existing) return existing;
  const check = (async (): Promise<IdentityCheck> => {
    try {
      return await probeProjectIdentity(fetch, host, expectedProject);
    } finally {
      pending.delete(key);
    }
  })();
  pending.set(key, check);
  return check;
}

interface TodayShippedPage {
  rows: ShippedWireRow[];
  next_before: number | null;
  limit: number;
  confirmedRows: ShippedWireRow[];
}

async function todayShipped(
  fetch: Fetch,
  host: HostRecord<PollBodies>,
  path: string,
  verifyProject?: string,
): Promise<TodayShippedPage> {
  const page = await fetchRoute(fetch, `${host.base}${path}`, shippedSchema);
  if (verifyProject == null) return { ...page, confirmedRows: page.rows };
  const identity = await confirmProjectIdentity(fetch, host, verifyProject);
  if (identity === "mismatch") return { ...page, rows: [], confirmedRows: [] };
  return { ...page, confirmedRows: identity === "match" ? page.rows : [] };
}

/** Each host's `/shipped` page: `rows` from answering queries only, `known`
 *  including last good pages retained across a refresh failure,
 *  `confirmedKnown` retaining only rows whose project identity was confirmed
 *  (all known rows when unscoped), `failedBases` naming asked hosts whose
 *  latest read failed, whether any host has answered, whether every asked
 *  host completed its first read, whether host roots and unnamed registry
 *  entries in scope are complete, and whether Today's read is complete. */
export function useTodayShipped(
  hosts: HostRecord<PollBodies>[],
  fetch: Fetch,
  project?: string,
  fleet: HostRecord<PollBodies>[] = hosts,
): {
  rows: ShippedRow[];
  known: ShippedRow[];
  confirmedKnown: ShippedRow[];
  failedBases: Set<string>;
  answered: boolean;
  settled: boolean;
  rootsComplete: boolean;
  complete: boolean;
} {
  const asked = hosts.filter(
    (host) => !isHostRoot(host) && (project == null || (host.project != null && projectName(host.project) === project)),
  );
  const path = shippedUrl("", SHIPPED_PAGE, undefined, "merged");
  const results = useQueries({
    queries: asked.map((host) => {
      const expectedProject = project != null ? host.project ?? undefined : undefined;
      return {
        queryKey: expectedProject == null ? routeKey(host.base, path) : [...routeKey(host.base, path), expectedProject],
        queryFn: () => todayShipped(fetch, host, path, expectedProject),
        refetchInterval: POLL_INTERVAL_MS,
        staleTime: POLL_INTERVAL_MS,
      };
    }),
  });
  const rows = asked.flatMap((host, index) => {
    const result = results[index];
    return result?.status === "success" ? tagRows(host, result.data.rows) : [];
  });
  const known = asked.flatMap((host, index) => {
    const data = results[index]?.data;
    return data ? tagRows(host, data.rows) : [];
  });
  const confirmedKnown = asked.flatMap((host, index) => {
    const data = results[index]?.data;
    return data ? tagRows(host, data.confirmedRows) : [];
  });
  const failedBases = new Set(
    asked
      .filter((_, index) => results[index]?.status === "error")
      .map((host) => host.base),
  );
  const rootsComplete = hosts.every((host) => !isHostRoot(host) || isConfirmedProjectless(host))
    && fleet.every((host) => !hasUnnamedProject(host, project));
  return {
    rows,
    known,
    confirmedKnown,
    failedBases,
    answered: results.some((result) => result.data !== undefined),
    settled: hosts.length > 0 && results.every((result) => result.isFetched),
    rootsComplete,
    complete: hosts.length > 0 && rootsComplete && results.every((result) => result.status === "success"),
  };
}

/** Every host's merges since local midnight before `now`, newest first:
 *  one `/shipped` query per host, shared by every page that reads it. */
export function useMergedToday(hosts: HostRecord<PollBodies>[], now: number, fetch: Fetch, project?: string): ShippedRow[] {
  return todayMerges(useTodayShipped(hosts, fetch, project).rows, now);
}

const WEEK_PAGE = 200;

interface ShippedRange {
  rows: ShippedWireRow[];
  complete: boolean;
  completeRows: ShippedWireRow[] | null;
  confirmedRows: ShippedWireRow[];
}

function mergeWireRows(fresh: ShippedWireRow[], prior: ShippedWireRow[] | undefined): ShippedWireRow[] {
  if (!prior || prior.length === 0) return fresh;
  const seen = new Set(fresh.map((row) => row.id));
  const extras = prior.filter((row) => !seen.has(row.id));
  return extras.length === 0 ? fresh : [...fresh, ...extras];
}

/** `host`'s merged `/shipped` rows, newest first, paged back until a page
 *  reaches past `since` or the ledger ends. Keeps received and prior rows
 *  marked incomplete on a continuation failure or 404 while keeping only
 *  complete snapshots in `completeRows`; throws on a first-page error so
 *  cached pages stay intact. When `verifyProject` is set, rejects rows if
 *  live identity confirms another project while preserving complete shipped
 *  results when identity endpoints are unavailable, marking only confirmed
 *  reads in `confirmedRows`. */
async function shippedSince(
  fetch: Fetch,
  host: HostRecord<PollBodies>,
  since: number,
  prior?: ShippedRange,
  verifyProject?: string,
): Promise<ShippedRange> {
  const rows: ShippedWireRow[] = [];
  let before: number | undefined;
  let result: Omit<ShippedRange, "confirmedRows">;
  for (;;) {
    let page: z.infer<typeof shippedSchema> | null;
    try {
      page = await routeOrNone(fetch, shippedUrl(host.base, WEEK_PAGE, before), shippedSchema);
    } catch (failure) {
      if (before == null) throw failure;
      result = {
        rows: mergeWireRows(rows, prior?.rows),
        complete: false,
        completeRows: prior?.completeRows ?? null,
      };
      break;
    }
    if (page == null) {
      result = {
        rows: mergeWireRows(rows, prior?.rows),
        complete: false,
        completeRows: before == null ? null : rows,
      };
      break;
    }
    rows.push(...page.rows);
    const oldest = page.rows.at(-1);
    if (page.next_before == null || oldest == null || oldest.ended_ms < since) {
      result = { rows, complete: true, completeRows: rows };
      break;
    }
    before = page.next_before;
  }
  if (verifyProject != null) {
    const identity = await confirmProjectIdentity(fetch, host, verifyProject);
    if (identity === "mismatch") return { rows: [], complete: true, completeRows: [], confirmedRows: [] };
    return { ...result, confirmedRows: identity === "match" ? result.rows : [] };
  }
  return { ...result, confirmedRows: result.rows };
}

/** Every host's merges at or after `since`, newest first; idle when `since`
 *  is null. `completeRows` holds each host's last complete snapshot alone;
 *  `confirmedRows` holds only rows whose project identity was confirmed
 *  (all rows when unscoped); `incompleteBases` names asked hosts whose latest
 *  ranged read is missing, failed or incomplete; `settled` is whether every
 *  asked host completed its first attempt, and `complete` is whether every
 *  host answered completely (or is a confirmed projectless host daemon) with
 *  no unqueried unnamed project in scope across `fleet`. */
export function useMergedSince(
  hosts: HostRecord<PollBodies>[],
  since: number | null,
  fetch: Fetch,
  project?: string,
  fleet: HostRecord<PollBodies>[] = hosts,
): { rows: ShippedRow[]; completeRows: ShippedRow[]; confirmedRows: ShippedRow[]; incompleteBases: Set<string>; settled: boolean; complete: boolean } {
  const asked = since == null
    ? []
    : hosts.filter((host) => !isHostRoot(host) && (project == null || (host.project != null && projectName(host.project) === project)));
  const path = shippedUrl("", WEEK_PAGE);
  const results = useQueries({
    queries: asked.map((host) => {
      const expectedProject = project != null ? host.project ?? undefined : undefined;
      return {
        queryKey: expectedProject == null ? [...routeKey(host.base, path), since] : [...routeKey(host.base, path), since, expectedProject],
        queryFn: ({ client, queryKey }) => shippedSince(fetch, host, since!, client.getQueryData<ShippedRange>(queryKey), expectedProject),
        refetchInterval: POLL_INTERVAL_MS,
        staleTime: POLL_INTERVAL_MS,
      };
    }),
  });
  if (since == null) return { rows: [], completeRows: [], confirmedRows: [], incompleteBases: new Set(), settled: false, complete: false };
  const rows = asked.flatMap((host, index) => {
    const data = results[index]?.data;
    return data ? tagRows(host, data.rows) : [];
  });
  const completeRows = asked.flatMap((host, index) => {
    const data = results[index]?.data?.completeRows;
    return data ? tagRows(host, data) : [];
  });
  const confirmedRows = asked.flatMap((host, index) => {
    const data = results[index]?.data?.confirmedRows;
    return data ? tagRows(host, data) : [];
  });
  const incompleteBases = new Set(
    asked
      .filter((_, index) => {
        const result = results[index];
        return !(result?.status === "success" && result.data.complete);
      })
      .map((host) => host.base),
  );
  const inRange = (tagged: ShippedRow[]) =>
    mergedRows(tagged)
      .filter((row) => row.ended_ms >= since)
      .sort((a, b) => b.ended_ms - a.ended_ms || b.id - a.id);
  const rootsComplete = hosts.every((host) => !isHostRoot(host) || isConfirmedProjectless(host))
    && fleet.every((host) => !hasUnnamedProject(host, project));
  return {
    rows: inRange(rows),
    completeRows: inRange(completeRows),
    confirmedRows: inRange(confirmedRows),
    incompleteBases,
    settled: hosts.length > 0 && results.every((result) => result.isFetched),
    complete: hosts.length > 0 && rootsComplete && incompleteBases.size === 0,
  };
}

function useBoardResults<R extends HostRecord<PollBodies>>(hosts: R[], deps: { fetch: Fetch }) {
  const asked = hosts.filter((host) => host.status != null);
  const results = useQueries({
    queries: asked.map((host) => ({
      queryKey: routeKey(host.base, "/board"),
      queryFn: () => fetchRoute(deps.fetch, `${host.base}/board`, boardSchema),
      refetchInterval: POLL_INTERVAL_MS,
      staleTime: POLL_INTERVAL_MS,
    })),
  });
  return { asked, results };
}

/** Each host that has answered `/status` with its last good `/board`, in
 *  fleet order; a host whose board never answered is left out. */
export function useBoards<R extends HostRecord<PollBodies>>(hosts: R[], deps: { fetch: Fetch }): { host: R; board: Board }[] {
  const { asked, results } = useBoardResults(hosts, deps);
  return asked.flatMap((host, index) => {
    const board = results[index]?.data;
    return board ? [{ host, board }] : [];
  });
}

export interface ListedStory extends BoardStory {
  project: string;
}

/** Every story on the `/board` of each of `hosts`, with its host's project
 *  name, ordered by key. `answered` is whether every board asked has
 *  answered or failed; a host with no `/status` has no board to wait on. */
export function useBoardStories(hosts: HostRecord<PollBodies>[], deps: { fetch: Fetch }): { answered: boolean; stories: ListedStory[] } {
  const { asked, results } = useBoardResults(hosts, deps);
  const stories = asked.flatMap((host, index) => {
    const board = results[index]?.data;
    const project = host.project;
    return board && project != null ? board.stories.map((story) => ({ ...story, project: projectName(project) })) : [];
  });
  stories.sort((a, b) => a.ticket.localeCompare(b.ticket, undefined, { numeric: true }));
  const answered = asked.every((_, index) => results[index]?.status !== "pending");
  return { answered, stories };
}

export function useConfig(base: string | null) {
  const deps = useContext(PollDepsContext);
  return useQuery({
    queryKey: routeKey(base ?? "", "/config"),
    queryFn: () => fetchConfig(base!, deps.fetch),
    enabled: base != null,
  });
}

/** Each of `entries`' count of files on main under `key`'s matcher; idle with no entries. */
export function usePathMatches(base: string, key: string, entries: string[]) {
  const deps = useContext(PollDepsContext);
  const path = pathMatchesPath(key, entries);
  return useQuery({
    queryKey: routeKey(base, path),
    queryFn: () => routeOrNone(deps.fetch, `${base}${path}`, pathMatchesSchema),
    enabled: entries.length > 0,
    placeholderData: keepPreviousData,
  });
}

/** Main's tracked directories at `base`; null when the daemon lacks the
 *  route or main tracks more files than it answers (413). */
export function useTrackedTree(base: string, enabled: boolean) {
  const deps = useContext(PollDepsContext);
  return useQuery({
    queryKey: routeKey(base, TRACKED_TREE_PATH),
    queryFn: async () => {
      try {
        return await fetchRoute(deps.fetch, `${base}${TRACKED_TREE_PATH}`, trackedTreeSchema);
      } catch (failure) {
        if (failure instanceof AnswerError && (failure.status === 404 || failure.status === 413)) return null;
        throw failure;
      }
    },
    enabled,
  });
}

export function useHolds(base: string) {
  const deps = useContext(PollDepsContext);
  return useQuery({
    queryKey: routeKey(base, "/holds"),
    queryFn: () => routeOrNone(deps.fetch, `${base}/holds`, holdsSchema),
    refetchInterval: POLL_INTERVAL_MS,
    staleTime: POLL_INTERVAL_MS,
  });
}

/** Each status-answering host's last good `/merge-queue` answer, in fleet
 *  order, one query per host shared by the sidebar and the page; a daemon
 *  without the route, or that never answered, is left out. */
export function useMergeQueues<R extends HostRecord<PollBodies>>(hosts: R[], deps: { fetch: Fetch }): { host: R; queue: MergeQueue }[] {
  const asked = hosts.filter((host) => host.status != null);
  const results = useQueries({
    queries: asked.map((host) => ({
      queryKey: routeKey(host.base, "/merge-queue"),
      queryFn: () => routeOrNone(deps.fetch, `${host.base}/merge-queue`, mergeQueueSchema),
      refetchInterval: POLL_INTERVAL_MS,
      staleTime: POLL_INTERVAL_MS,
    })),
  });
  return asked.flatMap((host, index) => {
    const queue = results[index]?.data;
    return queue ? [{ host, queue }] : [];
  });
}

const FLOW_INTERVAL_MS = 60_000;

export interface FlowWindow {
  days: number;
  bucket: FlowBucket;
  tz: string;
  until?: number;
}

/** Each status-answering host's last good `/flow` answer for `window`, in
 *  fleet order; a daemon without the route or its `buckets`, or that never answered, is left out. */
export function useFlows<R extends HostRecord<PollBodies>>(hosts: R[], deps: { fetch: Fetch }, window: FlowWindow): { host: R; flow: Flow }[] {
  const asked = hosts.filter((host) => host.status != null);
  const path = `/flow?days=${window.days}&bucket=${window.bucket}&tz=${encodeURIComponent(window.tz)}${window.until == null ? "" : `&until=${window.until}`}`;
  const results = useQueries({
    queries: asked.map((host) => ({
      queryKey: routeKey(host.base, path),
      queryFn: () => routeOrNone(deps.fetch, `${host.base}${path}`, flowSchema),
      refetchInterval: FLOW_INTERVAL_MS,
      staleTime: FLOW_INTERVAL_MS,
    })),
  });
  return asked.flatMap((host, index) => {
    const flow = results[index]?.data;
    return flow?.buckets ? [{ host, flow }] : [];
  });
}
