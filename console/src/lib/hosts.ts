import { isSupervisorStale, isStale } from "./derive";
import type { PollBodies, PollFailure, ProjectAnswer } from "./poll";
import type { AttentionItem, HostProject, HostStatus, Status } from "./types";

/** One project the console polls, at the base its routes hang off: a
 *  project daemon (the origin that served the page, then each address
 *  `/peers` names), or one registered project of a host daemon, whose
 *  routes answer under `/projects/NAME` of that daemon. A host daemon's
 *  projects are a record each, so every view keyed by `base` -- run
 *  detail, the Board, the ledger of finished runs -- tells two projects on
 *  one daemon apart; the host card groups them again by `address`. */
export interface HostRecord<B extends PollBodies> {
  /** The record's identity: the address for a project daemon, the
   *  address and `/projects/NAME` for a project behind a host daemon. */
  key: string;
  /** `HOST:PORT` as `/peers` names it; the origin's from its `self`. */
  address: string;
  /** The URL the project's endpoints hang off: the daemon's own, or the
   *  daemon's with `/projects/NAME` after it. */
  base: string;
  /** What the rail calls the daemon before `/status` names its host. */
  label: string;
  /** The project path, from its last good `/status` (under a host daemon
   *  the root's list names it first); null before the first answer. */
  project: string | null;
  /** Under a host daemon: the project's route name, its `[serve] name`;
   *  absent or null for a project daemon, and null for the one record a
   *  host daemon whose registry names no project stands on. */
  name?: string | null;
  /** Under a host daemon: the daemon's last good root `/status` and
   *  `/attention`, which every project record of it shares. */
  host_status?: B["host"] | null;
  host_attention?: B["hostAttention"] | null;
  /** Under a host daemon: the last poll's failure was the daemon's root,
   *  not this project alone. */
  root_failed?: boolean;
  /** Under a host daemon: whether the last poll received a valid root `/status`. */
  root_status_ok?: boolean;
  root_seen_ms?: number;
  /** The last good `/status`, kept beside a later error. */
  status: B["status"] | null;
  /** The last good `/attention`, kept beside a later error. */
  attention: B["attention"] | null;
  /** Clock reading when this record was last written, good or bad. */
  polled_ms: number;
  /** Clock reading of the last good answer, null before the first. */
  seen_ms: number | null;
  /** The last poll's failure or timeout, null after a good answer or
   *  when the daemon asked for a token instead. */
  error: string | null;
  /** The last poll answered 401: the daemon is up but wants its serve
   *  token, which the Hosts card asks for. Never set beside `error`. */
  needs_token: boolean;
  /** Beside `needs_token`: a 401 answered a request that carried a saved
   *  token, so the token is wrong rather than missing. Kept through the
   *  bare 401s after it (the page forgets a refused token) until a good
   *  answer. */
  token_rejected?: boolean;
  contract_error?: boolean;
}

/** Where a host daemon's project routes hang off the daemon's base. The
 *  name is the registry's `[serve] name`, which holds no `/` but may hold
 *  a space: it goes on the path percent-encoded, and the daemon decodes
 *  the segment before it asks the registry. */
export const PROJECTS_PREFIX = "/projects/";

export function projectBase(root: string, name: string): string {
  return `${root}${PROJECTS_PREFIX}${encodeURIComponent(name)}`;
}

/** The daemon's own base for a record's `base`: a host daemon project's
 *  prefix dropped, a project daemon's base unchanged. Root routes such as
 *  `/actions/run-sweep` are posted here. */
export function rootOf(base: string): string {
  return base.replace(/\/projects\/[^/]+$/, "");
}

/** Whether `base` is a project's prefix on a host daemon. */
export function underHost(base: string): boolean {
  return rootOf(base) !== base;
}

/** What `/peers` answers: the daemon's own address and the configured
 *  list. A body naming the list `daemons` (the ticket's spelling) reads
 *  the same. */
export interface PeersBody {
  self?: string;
  peers?: string[];
  daemons?: string[];
}

/** The addresses to poll: the origin first, then each peer once, the
 *  origin's own address never repeated. */
export function peerAddresses(origin: string, body: PeersBody | null): { address: string; base: string }[] {
  const self = body?.self ?? addressOf(origin);
  const seen = new Set<string>([self]);
  const hosts = [{ address: self, base: origin }];
  for (const address of body?.peers ?? body?.daemons ?? []) {
    if (seen.has(address)) continue;
    seen.add(address);
    hosts.push({ address, base: baseOf(address) });
  }
  return hosts;
}

/** `HOST:PORT` of a base URL, the bare host when the URL carries no port. */
export function addressOf(base: string): string {
  try {
    return new URL(base).host;
  } catch {
    return base;
  }
}

/** The endpoint base for a `/peers` address: `http://HOST:PORT`, or the
 *  address itself when it already names a scheme. */
export function baseOf(address: string): string {
  return /^[a-z][a-z0-9+.-]*:\/\//i.test(address) ? address.replace(/\/+$/, "") : `http://${address}`;
}

/** One poll's answer for one address: a project daemon's two bodies, a
 *  host daemon's root answers with each project's own, or the failure of
 *  the daemon's root. */
export type PollResult<B extends PollBodies> =
  | { address: string; base: string; ok: true; status: B["status"]; attention: B["attention"] }
  | { address: string; base: string; ok: true; host: B["host"]; host_attention: B["hostAttention"]; projects: ProjectAnswer<B>[] }
  | ({ address: string; base: string; project?: string; attention_project?: string; host?: B["host"] } & PollFailure);

/** The project a host serves, from its last good `/status`. */
export function hostProject(status: Pick<Status, "project"> | null): string | null {
  return status ? status.project : null;
}

type Where = Pick<HostRecord<PollBodies>, "key" | "address" | "base">;

/** A record for a good answer at `where`. */
function answered<B extends PollBodies>(where: Where, answer: { status: B["status"]; attention: B["attention"] }, now: number): HostRecord<B> {
  return {
    ...where,
    label: where.address,
    project: hostProject(answer.status),
    status: answer.status,
    attention: answer.attention,
    polled_ms: now,
    seen_ms: now,
    error: null,
    needs_token: false,
    token_rejected: false,
  };
}

function sameProjectBefore<B extends PollBodies>(
  before: HostRecord<B> | undefined,
  project: string,
  onHost: boolean,
): HostRecord<B> | undefined {
  if (before == null) return undefined;
  if ((before.host_status != null) !== onHost) return undefined;
  if (before.project != null && before.project !== project) return undefined;
  return before;
}

/** A record for a failed answer at `where`, keeping `before`'s last good
 *  bodies; a 401 is `needs_token` rather than an error. */
function failed<B extends PollBodies>(
  where: Where,
  failure: PollFailure,
  before: HostRecord<B> | undefined,
  now: number,
  priorTokenRejected = false,
): HostRecord<B> {
  const needsToken = failure.status === 401;
  return {
    ...before,
    ...where,
    label: where.address,
    project: before?.project ?? null,
    status: before?.status ?? null,
    attention: before?.attention ?? null,
    polled_ms: now,
    seen_ms: before?.seen_ms ?? null,
    error: needsToken ? null : failure.error,
    needs_token: needsToken,
    token_rejected: needsToken && (failure.token_sent === true || before?.token_rejected === true || priorTokenRejected),
    contract_error: failure.contract_error,
  };
}

/** Fold one poll's results into the host list, in the results' order and
 *  a host daemon's projects in its registry's order. A failed result keeps
 *  the previous record's last good `/status` and `/attention` beside the
 *  new error, so the rail can say "unreachable · last seen 40s ago"; a
 *  host daemon whose root failed keeps every project record it had, each
 *  with the error, and one project that failed under its prefix is that
 *  record's error alone; an address seen for the first time that fails is
 *  one record with no answer yet. A host daemon whose registry names no
 *  project -- none registered, or none whose config gives a name -- is one
 *  record of its own at the daemon's base, so its card, its sweep and its
 *  broken entries stay in view. A 401 is not a failure to reach the
 *  daemon: the record is marked `needs_token` with no error, and
 *  `token_rejected` when the request carried a saved token. */
export function mergeHosts<B extends PollBodies>(previous: HostRecord<B>[], results: PollResult<B>[], now: number): HostRecord<B>[] {
  const byKey = new Map(previous.map((host) => [host.key, host]));
  return results.flatMap((result): HostRecord<B>[] => {
    const { address, base } = result;
    if (!result.ok) {
      const priorTokenRejected = previous.some((host) => host.address === address && host.token_rejected === true);
      if (result.host != null) {
        const hadHost = previous.filter((host) => host.address === address && host.host_status != null);
        const priorHostAttention = hadHost.find((host) => host.host_attention != null)?.host_attention ?? null;
        const priorRootSeen = hadHost.find((host) => host.root_seen_ms != null)?.root_seen_ms;
        const named = result.host.projects.filter((project): project is HostProject & { name: string } => project.name != null);
        if (named.length === 0) {
          const existing = byKey.get(address);
          const prior = existing != null && existing.host_status != null && existing.name == null ? existing : undefined;
          return [{
            ...failed({ key: address, address, base }, result, prior, now, priorTokenRejected),
            name: null,
            project: null,
            host_status: result.host,
            host_attention: priorHostAttention,
            root_failed: true,
            root_status_ok: true,
            ...(priorRootSeen != null ? { root_seen_ms: priorRootSeen } : {}),
          }];
        }
        return named.map((project) => {
          const where = { key: projectBase(address, project.name), address, base: projectBase(base, project.name) };
          const prior = sameProjectBefore(byKey.get(where.key), project.path, true);
          return {
            ...failed(where, result, prior, now, priorTokenRejected),
            name: project.name,
            project: project.path,
            host_status: result.host,
            host_attention: priorHostAttention,
            root_failed: true,
            root_status_ok: true,
            ...(priorRootSeen != null ? { root_seen_ms: priorRootSeen } : {}),
          };
        });
      }
      if (result.project != null) {
        const prior = sameProjectBefore(byKey.get(address), result.project, false);
        return [{
          ...failed({ key: address, address, base }, result, prior, now, priorTokenRejected),
          project: result.project,
        }];
      }
      const had = previous.filter((host) => host.address === address);
      if (result.attention_project != null && had.length > 0) {
        const switched = had.some((host) => host.host_status != null || (host.project != null && host.project !== result.attention_project));
        if (switched) {
          return [{
            ...failed({ key: address, address, base }, result, undefined, now, priorTokenRejected),
            project: result.attention_project,
          }];
        }
      }
      if (had.length === 0) {
        return [failed({ key: address, address, base }, result, undefined, now)];
      }
      return had.map((before) => ({
        ...failed({ key: before.key, address, base: before.base }, result, before, now),
        root_failed: before.host_status != null,
        ...(before.host_status != null ? { root_status_ok: false } : {}),
      }));
    }
    if (!("host" in result)) return [answered({ key: address, address, base }, result, now)];
    const root = { host_status: result.host, host_attention: result.host_attention, root_failed: false, root_status_ok: true, root_seen_ms: now };
    if (result.projects.length === 0) {
      return [{
        key: address, address, base, label: address, name: null, project: null, status: null, attention: null,
        polled_ms: now, seen_ms: now, error: null, needs_token: false, token_rejected: false, ...root,
      }];
    }
    return result.projects.map((project) => {
      const where = { key: projectBase(address, project.name), address, base: projectBase(base, project.name) };
      if (project.ok) {
        const record = answered(where, project, now);
        return { ...record, name: project.name, project: record.project ?? project.path, ...root };
      }
      const existing = byKey.get(where.key);
      const prior = sameProjectBefore(existing, project.path, true);
      return {
        ...failed(where, project, prior, now, existing?.token_rejected === true),
        name: project.name,
        project: project.path,
        ...root,
      };
    });
  });
}

/** The name the page shows for a host: what `/status` calls it (a host
 *  daemon's root, before a project has answered, by its first project's
 *  label), else the host part of its address. */
export function hostName(host: HostRecord<PollBodies>): string {
  const rootLabel = host.host_status?.projects.find((project) => project.host != null)?.host;
  return host.status?.host ?? rootLabel ?? host.address.replace(/:\d+$/, "");
}

/** The daemons under one host label: the card the rail draws. */
export interface HostGroup<R extends HostRecord<PollBodies>> {
  /** What `/status` calls the host, else the host part of the address. */
  label: string;
  /** The records on that host, in poll order. */
  hosts: R[];
}

/** Host records grouped by their label, in the order each label is first
 *  seen; a daemon that never answered groups under its address's host.
 *  Every project of one host daemon lands in the group its first project
 *  opened, whatever label a later one reports: one daemon, one card. */
export function groupByHost<R extends HostRecord<PollBodies>>(hosts: R[]): HostGroup<R>[] {
  const groups: HostGroup<R>[] = [];
  const byAddress = new Map<string, HostGroup<R>>();
  for (const host of hosts) {
    const label = hostName(host);
    let group = byAddress.get(host.address) ?? groups.find((candidate) => candidate.label === label);
    if (group) group.hosts.push(host);
    else {
      group = { label, hosts: [host] };
      groups.push(group);
    }
    byAddress.set(host.address, group);
  }
  return groups;
}

/** A host group's records split by the daemon that serves them: a
 *  project daemon's record alone, a host daemon's projects together, in
 *  the order each daemon is first seen. */
export function byDaemon<R extends HostRecord<PollBodies>>(hosts: R[]): R[][] {
  const daemons = new Map<string, R[]>();
  for (const host of hosts) daemons.set(host.address, [...(daemons.get(host.address) ?? []), host]);
  return [...daemons.values()];
}

/** Whether `status`'s supervisor is stale. Under a host daemon (`onHost`)
 *  the beat is the host sweep's, which the daemon judges against two sweep
 *  intervals, not the runs' `heartbeat_stale_ms`: its `state` is the word. */
export function supervisorStale(onHost: boolean, status: Pick<Status, "supervisor" | "thresholds">): boolean {
  if (onHost) return status.supervisor.state === "stale";
  return isSupervisorStale(status.supervisor, status.thresholds.heartbeat_stale_ms);
}

/** The `/attention` kind the console adds for a daemon it cannot reach. */
export const UNREACHABLE = "unreachable";

/** The sweep states a host daemon's root `/attention` leaves alone
 *  (holophyte/serve/serve_host.py `SWEEP_OK`). */
export const SWEEP_OK = new Set(["fresh", "running"]);

/** Whether `host` is the record a host daemon's own items ride on: its
 *  first project the registry names, else the daemon's own record. */
function carriesHostItems(host: HostRecord<PollBodies>): boolean {
  if (host.host_status == null) return false;
  const first = host.host_status.projects.find((project) => project.name != null);
  return (first?.name ?? null) === (host.name ?? null);
}

/** The host daemon's own rows: root `/attention`'s `sweep_stale` as a
 *  `supervisor` item, since on a host the sweep is the supervisor, and an
 *  `unreachable` item for each registered project whose config gives no
 *  name, which no prefix routes to and no record stands for. */
function rootItems(host: HostRecord<PollBodies>, project: string, now: number): AttentionItem[] {
  if (!carriesHostItems(host)) return [];
  const sweep = (host.host_attention?.items ?? [])
    .filter((item) => item.kind === "sweep_stale")
    .map((item) => ({
      kind: "supervisor",
      level: item.level,
      host_sweep: true,
      sweep_state: item.state,
      ended_ms: item.ended,
      project,
      daemon: host.key,
      host: hostName(host),
    }));
  const unnamed = (host.host_status?.projects ?? [])
    .filter((entry) => entry.name == null)
    .map((entry) => ({
      kind: UNREACHABLE,
      level: "critical",
      daemon: host.key,
      project: entry.path,
      host: `${entry.path} on ${hostName(host)}`,
      error: entry.error ?? "its config gives no [serve] name",
      last_seen_ms: null,
      asked_ms: host.seen_ms ?? now,
    }));
  return [...unnamed, ...sweep];
}

/** One host's attention items, each stamped with the record's key and
 *  project, plus one critical `unreachable` item when the last poll failed
 *  and, on the record a host daemon's own rows ride on, the host sweep's
 *  row when it is not fresh and a row per project with no name. A
 *  `supervisor` item under a host daemon is the sweep's: `host_sweep`
 *  marks it for "Run sweep". `now` is the console's clock, for the
 *  unreachable item's `since_ms`. */
export function hostItems(host: HostRecord<PollBodies>, now: number): AttentionItem[] {
  const project = host.project ?? host.address;
  const onHost = host.name != null;
  const items: AttentionItem[] = (host.attention?.items ?? []).map((item) => ({
    ...item,
    project: item.project ?? project,
    daemon: host.key,
    ...(onHost && item.kind === "supervisor" ? { host_sweep: true } : {}),
  }));
  items.push(...rootItems(host, project, now));
  if (host.error != null) {
    items.unshift({
      kind: UNREACHABLE,
      level: "critical",
      daemon: host.key,
      project,
      host: onHost ? `${host.name} on ${hostName(host)}` : hostName(host),
      error: host.error,
      last_seen_ms: host.seen_ms,
      asked_ms: host.seen_ms ?? now,
    });
  }
  return items;
}

/** Live and stale run counts for a host's card. */
export function runCounts(status: Pick<Status, "runs" | "thresholds">): { active: number; stale: number } {
  const threshold = status.thresholds.heartbeat_stale_ms;
  const stale = status.runs.filter((run) => isStale(run.heartbeat_age_ms, threshold)).length;
  return { active: status.runs.length - stale, stale };
}

/** The oldest `polled_ms` across hosts, null before the first poll. */
export function oldestPoll(hosts: HostRecord<PollBodies>[]): number | null {
  if (hosts.length === 0) return null;
  return hosts.reduce((least, host) => Math.min(least, host.polled_ms), Number.POSITIVE_INFINITY);
}

/** Local milliseconds since a daemon's answer last arrived (`seen_ms`);
 *  the ages it computed then plus this read as their ages right now.
 *  0 for a record that never said when it was seen. */
export function sinceSeen(seenMs: number | null | undefined, now: number): number {
  return seenMs ? Math.max(0, now - seenMs) : 0;
}

export function buildLine(build: HostStatus["build"]): { text: string; differ: boolean } {
  const parts = (["daemon", "sweep", "head"] as const).map((key) => [key, build[key]] as const);
  const known = new Set(parts.flatMap(([, revision]) => (revision == null ? [] : [revision])));
  return {
    text: parts.map(([key, revision]) => `${key} ${revision == null ? "—" : revision.slice(0, 7)}`).join(" · "),
    differ: known.size > 1,
  };
}
