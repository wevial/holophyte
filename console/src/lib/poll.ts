import type { z } from "zod";
import { addressOf, projectBase } from "./hosts";
import { withToken } from "./token";
import type { Attention, HostProject, HostStatus, Status } from "./types";

/** The handoff's cadence: one `/status` + `/attention` round trip every 10 s. */
export const POLL_INTERVAL_MS = 10_000;
/** A pull request's merge readiness is read once every this many polls:
 *  each read costs the daemon several GitHub API calls. */
export const MERGE_READINESS_POLLS = 6;
/** One tick's requests are abandoned at eight seconds so a slow peer never
 *  overlaps the next tick. */
export const REQUEST_TIMEOUT_MS = 8_000;
/** How often `polledAgo` is refreshed between polls. */
export const TICK_MS = 1_000;

/** Schedule `fn` once after `ms`; returns the cancel. `setTimeout` shaped
 *  so tests can drive time by hand. */
export type Timer = (fn: () => void, ms: number) => () => void;

/** The slice of `fetch` the hook uses; tests hand in a stub. */
export type Fetch = (url: string, init?: RequestInit) => Promise<Response>;

export interface PollDeps {
  fetch: Fetch;
  now: () => number;
  timer: Timer;
}

/** The answers to requests `tokenedFetch` sent with a bearer header. */
const bearerAnswers = new WeakSet<Response>();

/** Whether the request `response` answers carried a bearer token, as it
 *  went out: storage may have changed while it was in flight. */
export function carriedToken(response: Response): boolean {
  return bearerAnswers.has(response);
}

/** `inner` with the stored bearer token for each request's address added
 *  through `withToken`, so every JSON request of the page carries the
 *  token the daemon at that address was given. */
export function tokenedFetch(inner: Fetch): Fetch {
  return async (url, init) => {
    const sent = withToken(addressOf(url), init);
    const response = await inner(url, sent);
    if (new Headers(sent?.headers).has("authorization")) bearerAnswers.add(response);
    return response;
  };
}

export const defaultPollDeps: PollDeps = {
  fetch: tokenedFetch((url, init) => globalThis.fetch(url, init)),
  now: () => Date.now(),
  timer: (fn, ms) => {
    const id = setTimeout(fn, ms);
    return () => clearTimeout(id);
  },
};

/** The bodies one poll parses: a project's `/status` and `/attention`,
 *  and a host daemon's root `/status` and `/attention`. The shared host
 *  helpers read no more of a project's status than its project and host. */
export interface PollBodies {
  status: Pick<Status, "project" | "host">;
  attention: Attention;
  host: HostStatus;
  hostAttention: Attention;
}

export type PollSchemas<B extends PollBodies> = { [K in keyof PollBodies]: z.ZodType<B[K]> };

export interface PollAnswer<B extends PollBodies> {
  status: B["status"];
  attention: B["attention"];
}

/** A non-2xx answer, carrying its status so a 401 can be told apart from
 *  a daemon that is down, and whether the request carried a bearer so a
 *  refused token can be told apart from a missing one. */
export class AnswerError extends Error {
  constructor(
    url: string,
    readonly status: number,
    readonly tokenSent = false,
  ) {
    super(`${url} answered ${status}`);
    this.name = "AnswerError";
  }
}

export class ContractError extends Error {
  constructor(readonly endpoint: string, readonly path: string) {
    super(`Response contract mismatch: ${endpoint} at ${path}`);
    this.name = "ContractError";
  }
}

/** One JSON GET; a non-2xx answer throws an `AnswerError` naming the url
 *  and status, and an aborted one throws "timed out" naming the url.
 *  `signal` bounds the wait. */
export async function fetchJson<T>(fetchImpl: Fetch, url: string, schema?: z.ZodType<T>, signal?: AbortSignal): Promise<T> {
  let response: Response;
  try {
    response = await fetchImpl(url, { headers: { accept: "application/json" }, signal });
  } catch (failure) {
    if (failure instanceof Error && (failure.name === "TimeoutError" || failure.name === "AbortError")) {
      throw new Error(`${url} timed out`);
    }
    throw failure;
  }
  if (!response.ok) throw new AnswerError(url, response.status, carriedToken(response));
  const body: unknown = await response.json();
  // Endpoints outside the status/run-detail contract retain their existing types.
  return schema ? parseAt(schema, body, url) : (body as T);
}

/** `body` checked against `schema`, a `ContractError` naming `url` and the
 *  first mismatched path when it does not fit. */
function parseAt<T>(schema: z.ZodType<T>, body: unknown, url: string): T {
  const parsed = schema.safeParse(body);
  if (!parsed.success) throw new ContractError(url, parsed.error.issues[0]!.path.join(".") || "$");
  return parsed.data;
}

/** One round trip: both endpoints of the daemon at `base`, both bounded by
 *  `signal` when given and parsed with `schemas`. */
async function pollOnce<B extends PollBodies>(base: string, fetchImpl: Fetch, signal: AbortSignal | undefined, schemas: PollSchemas<B>): Promise<PollAnswer<B>> {
  const [status, attention] = await Promise.all([
    fetchJson(fetchImpl, `${base}/status`, schemas.status, signal),
    fetchJson(fetchImpl, `${base}/attention`, schemas.attention, signal),
  ]);
  return { status, attention };
}

/** A failed request as a poll result's fields: the message, and for an
 *  answer other than 2xx its status and whether it carried a bearer; a
 *  body that broke the contract is marked so. */
export interface PollFailure {
  ok: false;
  error: string;
  status?: number;
  contract_error?: boolean;
  /** The request that failed carried a saved bearer token. */
  token_sent?: boolean;
}

export function pollFailure(failure: unknown): PollFailure {
  const error = failure instanceof Error ? failure.message : String(failure);
  if (failure instanceof AnswerError) return { ok: false, error, status: failure.status, token_sent: failure.tokenSent };
  return { ok: false, error, contract_error: failure instanceof ContractError };
}

/** One project behind a host daemon: its name and path from the root's
 *  list, and its own `/status` and `/attention` from under its prefix, or
 *  why they could not be had. */
export type ProjectAnswer<B extends PollBodies> = { name: string; path: string } & (({ ok: true } & PollAnswer<B>) | PollFailure);

/** A failed root poll answer that preserves any validated `/status` identity
 *  or a project path confirmed by `/attention` when `/status` failed. */
export type FailedDaemonAnswer<B extends PollBodies> =
  { kind: "failed"; project?: string; attention_project?: string; host?: B["host"] } & PollFailure;

/** What one daemon answered: a project daemon's two bodies at its root,
 *  a host daemon's root `/status` and `/attention` with each project's
 *  own answers, or a failure that preserves valid `/status` identity. */
export type DaemonAnswer<B extends PollBodies> =
  | ({ kind: "project" } & PollAnswer<B>)
  | { kind: "host"; host: B["host"]; attention: B["hostAttention"]; projects: ProjectAnswer<B>[] }
  | FailedDaemonAnswer<B>;

/** Whether a root `/status` body is a host daemon's: a `projects` list
 *  where a project daemon names its one `project`. */
export function isHostBody(body: unknown): boolean {
  return typeof body === "object" && body != null && Array.isArray((body as { projects?: unknown }).projects)
    && typeof (body as { project?: unknown }).project !== "string";
}

/** Why the root says a project cannot be asked under its prefix, or null
 *  when it can: its own error, no store yet, or no row for its path (the
 *  prefix's `/status` is 503 for each). */
export function unaskable(project: HostProject): string | null {
  if (project.error != null) return project.error;
  if (project.store == null) return `${project.path} has no store; \`factory.py project add ${project.path}\` creates it`;
  if (project.project_row == null) return `the store has no project row for ${project.path}; \`factory.py project add ${project.path}\` writes it`;
  return null;
}

/** One project of a host daemon: `/status` and `/attention` under
 *  `/projects/NAME`, unless the root already said why not. */
async function pollProject<B extends PollBodies>(
  root: string,
  project: HostProject & { name: string },
  fetchImpl: Fetch,
  signal: AbortSignal | undefined,
  schemas: PollSchemas<B>,
): Promise<ProjectAnswer<B>> {
  const { name, path } = project;
  const why = unaskable(project);
  if (why != null) return { name, path, ok: false, error: why };
  try {
    return { name, path, ok: true, ...(await pollOnce(projectBase(root, name), fetchImpl, signal, schemas)) };
  } catch (failure) {
    return { name, path, ...pollFailure(failure) };
  }
}

type Settled = { ok: true; value: unknown } | { ok: false; reason: unknown };

type ParsedStatus<B extends PollBodies> =
  | { kind: "project"; status: B["status"] }
  | { kind: "host"; host: B["host"] };

type RootOutcome =
  | { kind: "failed"; reason: unknown; statusPending: boolean; attention?: Settled }
  | { kind: "both"; status: unknown; attention: Settled };

function parseStatusBody<B extends PollBodies>(body: unknown, url: string, schemas: PollSchemas<B>): ParsedStatus<B> {
  if (!isHostBody(body)) return { kind: "project", status: parseAt(schemas.status, body, url) };
  return { kind: "host", host: parseAt(schemas.host, body, url) };
}

function parseAttentionProject<B extends PollBodies>(body: unknown, url: string, schemas: PollSchemas<B>): string | null {
  const parsed = parseAt(schemas.attention, body, url) as { project?: unknown };
  return typeof parsed.project === "string" && parsed.project.length > 0 ? parsed.project : null;
}

function failedWithIdentity<B extends PollBodies>(parsed: ParsedStatus<B>, failure: unknown): FailedDaemonAnswer<B> {
  return parsed.kind === "project"
    ? { kind: "failed", project: parsed.status.project, ...pollFailure(failure) }
    : { kind: "failed", host: parsed.host, ...pollFailure(failure) };
}

function settleRoot(statusPromise: Promise<Settled>, attentionPromise: Promise<Settled>): Promise<RootOutcome> {
  return new Promise<RootOutcome>((resolve) => {
    let status: Settled | undefined;
    let attention: Settled | undefined;
    let done = false;
    const finish = (outcome: RootOutcome) => {
      if (done) return;
      done = true;
      resolve(outcome);
    };
    void statusPromise.then((result) => {
      status = result;
      if (!result.ok) finish({ kind: "failed", reason: result.reason, statusPending: false, attention });
      else if (attention != null) finish({ kind: "both", status: result.value, attention });
    });
    void attentionPromise.then((result) => {
      attention = result;
      if (status != null && status.ok) finish({ kind: "both", status: status.value, attention: result });
      else if (!result.ok) finish({ kind: "failed", reason: result.reason, statusPending: true });
    });
  });
}

/** One round trip to the daemon at `base`: its root `/status` and
 *  `/attention`; when the status is a host's, each registered project's
 *  own two under its prefix, side by side. A project the registry cannot
 *  name (its config does not load) is listed by the root and not asked.
 *  Every request is bounded by `signal` when given, and every body parsed
 *  with `schemas`. When `/attention` fails before `/status` arrives,
 *  `onIdentity` receives the validated failure identity if `/status` settles
 *  within `signal`; when `/status` fails before `/attention` arrives,
 *  `onIdentity` receives any validated `/attention` project path. */
export async function pollDaemon<B extends PollBodies>(
  base: string,
  fetchImpl: Fetch,
  signal: AbortSignal | undefined,
  schemas: PollSchemas<B>,
  onIdentity?: (answer: FailedDaemonAnswer<B>) => void,
): Promise<DaemonAnswer<B>> {
  const url = `${base}/status`;
  const attentionUrl = `${base}/attention`;
  const statusPromise: Promise<Settled> = fetchJson<unknown>(fetchImpl, url, undefined, signal).then(
    (value) => ({ ok: true as const, value }),
    (reason: unknown) => ({ ok: false as const, reason }),
  );
  const attentionPromise: Promise<Settled> = fetchJson<unknown>(fetchImpl, attentionUrl, undefined, signal).then(
    (value) => ({ ok: true as const, value }),
    (reason: unknown) => ({ ok: false as const, reason }),
  );
  const root = await settleRoot(statusPromise, attentionPromise);
  if (root.kind === "failed") {
    if (root.statusPending && onIdentity) {
      void statusPromise.then((result) => {
        if (!result.ok) return;
        try {
          onIdentity(failedWithIdentity(parseStatusBody(result.value, url, schemas), root.reason));
        } catch {
          // Ignore schema-invalid late /status; the attention failure was already reported.
        }
      });
    } else if (!root.statusPending) {
      if (root.attention?.ok) {
        try {
          const attentionProject = parseAttentionProject(root.attention.value, attentionUrl, schemas);
          if (attentionProject != null) {
            return { kind: "failed", attention_project: attentionProject, ...pollFailure(root.reason) };
          }
        } catch {
          // Ignore schema-invalid or host /attention; report the status failure.
        }
      } else if (root.attention == null && onIdentity) {
        void attentionPromise.then((result) => {
          if (!result.ok) return;
          try {
            const attentionProject = parseAttentionProject(result.value, attentionUrl, schemas);
            if (attentionProject != null) {
              onIdentity({ kind: "failed", attention_project: attentionProject, ...pollFailure(root.reason) });
            }
          } catch {
            // Ignore schema-invalid or host /attention; the status failure was already reported.
          }
        });
      }
    }
    throw root.reason;
  }
  let parsed: ParsedStatus<B>;
  try {
    parsed = parseStatusBody(root.status, url, schemas);
  } catch (statusParseError) {
    if (!root.attention.ok) throw root.attention.reason;
    throw statusParseError;
  }
  if (!root.attention.ok) return failedWithIdentity(parsed, root.attention.reason);
  if (parsed.kind === "project") {
    try {
      return { kind: "project", status: parsed.status, attention: parseAt(schemas.attention, root.attention.value, attentionUrl) };
    } catch (failure) {
      return failedWithIdentity(parsed, failure);
    }
  }
  let attention: B["hostAttention"];
  try {
    attention = parseAt(schemas.hostAttention, root.attention.value, attentionUrl);
  } catch (failure) {
    return failedWithIdentity(parsed, failure);
  }
  const named = parsed.host.projects.filter((project): project is HostProject & { name: string } => project.name != null);
  const projects = await Promise.all(named.map((project) => pollProject(base, project, fetchImpl, signal, schemas)));
  return { kind: "host", host: parsed.host, attention, projects };
}
