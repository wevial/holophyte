import { afterAll, afterEach, beforeAll, beforeEach, expect, test } from "bun:test";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { ACTIONS_OFF } from "../../src/lib/actions";
import type { Findings, FindingsRun, FollowUpRow, HostStatus, Round, Status } from "../../src/lib/contract.gen";
import type { Fetch } from "../../src/lib/poll";
import { HOST_ONLY } from "../../src/app/findings";
import { consoleQueryClient } from "../../src/app/fleet";
import { ConsoleApp } from "../../src/app/router";
import { fakeDeps, settle } from "../harness";
import { DEMO, MINUTE, NOW, run, SERVE } from "./needsFleet";

const working = (await Bun.file(new URL("status.json", SERVE)).json()) as Status;
const hostStatus = (await Bun.file(new URL("host-status.json", SERVE)).json()) as HostStatus;
const pinned = (await Bun.file(new URL("findings.json", SERVE)).json()) as Findings;
const pinnedRun = pinned.runs[0]!;
const pinnedRound = pinnedRun.rounds[0]!;
const pinnedFinding = pinnedRound.findings[0]!;
const pinnedFollowUp = pinned.follow_ups[0]!;

const PROJECT = `${DEMO}/projects/demo`;
const AT = NOW - 60 * MINUTE;
const THREAD = "https://github.com/example/repo/pull/519#discussion_r3: Consider a retry cap";

const round = (findings: Round["findings"]): Round => ({
  ...pinnedRound,
  round: 1,
  started_ms: AT,
  ended_ms: AT,
  verdict: "changes_requested",
  reviewer_model: "reviewer",
  findings,
});

const runOf = (id: number, ticket: string, rounds: Round[], facts: Partial<FindingsRun> = {}): FindingsRun => ({
  ...pinnedRun,
  run: id,
  ticket,
  phase: "working",
  outcome: null,
  pr_url: null,
  rounds,
  ledger: [],
  advisories: [],
  ...facts,
});

const flag = { ...pinnedFinding, path: "holophyte/serve/server.py", line: 12, severity: "p2", criterion: null, message: "**Flag is ignored** The detail of it." };
const demo11 = runOf(11, "DEMO-11", [round([flag])], { phase: "failed", outcome: "failed" });
const lease = { ...flag, path: "holophyte/sweep/lease.py", line: 142, message: "**Lease never expires** The detail." };
const demo7 = runOf(7, "DEMO-7", [round([lease])]);
const reviewing7 = [{ ...run(7, "DEMO-7"), phase: "reviewing", round: 1, max_rounds: 3, heartbeat_age_ms: 30_000 }];
const holo229 = runOf(229, "HOLO-229", [], {
  outcome: "merged",
  pr_url: "https://github.com/example/repo/pull/519",
  advisories: [{ tone: "advisory", message: THREAD }],
});

interface Post {
  url: string;
  body: Record<string, unknown>;
}

/** DEMO as a host daemon serving `demo` with `runs` on `/findings`, its
 *  `/status` without `actions` when `actions` is null, or with
 *  `projectDaemon` the project's own daemon at DEMO; each POST recorded in
 *  `posts` and answered by `answer`. */
function daemon(opts: { runs: FindingsRun[]; followUps?: FollowUpRow[]; actions: boolean | null; linkable?: boolean; live?: Status["runs"]; projectDaemon?: boolean; answer?: (post: Post) => Promise<Response> }) {
  const posts: Post[] = [];
  const base = opts.projectDaemon ? DEMO : PROJECT;
  const { actions: _served, ...rest } = working;
  const status = () => ({ ...rest, project: "/srv/dev/demo", ...(opts.actions == null ? {} : { actions: opts.actions }), runs: opts.live ?? [], queued: [], now: NOW });
  const listed = [{ ...hostStatus.projects[0]!, name: "demo", path: "/srv/dev/demo", host: "writer-host" }];
  const fetch: Fetch = async (url, init) => {
    if (init?.method === "POST") {
      const post = { url, body: JSON.parse(String(init.body)) as Record<string, unknown> };
      posts.push(post);
      return opts.answer!(post);
    }
    if (url === `${DEMO}/peers`) return Response.json({ self: "writer-host:7710", peers: [] });
    if (!opts.projectDaemon && url === `${DEMO}/status`) return Response.json({ ...hostStatus, now: NOW, projects: listed });
    if (!opts.projectDaemon && url === `${DEMO}/attention`) return Response.json({ level: "none", now: NOW, items: [] });
    if (url === `${base}/status`) return Response.json(status());
    if (url === `${base}/attention`) return Response.json({ level: "none", now: NOW, project: "/srv/dev/demo", items: [] });
    if (url.startsWith(`${base}/findings?`)) return Response.json({ ...pinned, since: 0, runs: opts.runs, follow_ups: opts.followUps ?? [], linkable: opts.linkable ?? true });
    return new Response("not found", { status: 404 });
  };
  return { fetch, posts };
}

async function mount(fetchImpl: Fetch) {
  window.location.hash = "#/findings";
  const fake = fakeDeps(fetchImpl);
  fake.clock.now = NOW;
  const client = consoleQueryClient();
  render(
    <QueryClientProvider client={client}>
      <ConsoleApp base={DEMO} pollDeps={fake.deps} />
    </QueryClientProvider>,
  );
  for (let step = 0; step < 6; step += 1) await act(settle);
  return { client, fake };
}

const rowOf = (group: string, text: string) =>
  [...screen.getByRole("region", { name: group }).querySelectorAll<HTMLElement>("[data-finding-row]")].find((row) => row.textContent!.includes(text))!;

function unfold(group: string, text: string): HTMLElement {
  const row = rowOf(group, text);
  fireEvent.click(row.querySelector<HTMLButtonElement>("button[aria-expanded]")!);
  return row;
}

const buttonOf = (row: HTMLElement, label: RegExp) => [...row.querySelectorAll<HTMLButtonElement>("button.btn")].find((each) => label.test(each.textContent!));
const fateOf = (row: HTMLElement) => row.querySelector("[data-fate]")!.textContent;
const toast = () => document.querySelector("[data-toast]")?.textContent ?? "";

const happyDOM = (window as unknown as { happyDOM: { setURL: (url: string) => void } }).happyDOM;

beforeAll(() => happyDOM.setURL(`${DEMO}/`));
afterAll(() => happyDOM.setURL("about:blank"));
beforeEach(() => sessionStorage.clear());
afterEach(() => {
  cleanup();
  window.location.hash = "";
});

test("Steer into next run posts the open finding as DEMO-11's amendment, reads Steering… while held, then stamps the steered fate and toasts", async () => {
  let release: (response: Response) => void = () => {};
  const held = new Promise<Response>((resolve) => (release = resolve));
  const { fetch, posts } = daemon({ runs: [demo11], actions: true, answer: () => held });
  await mount(fetch);
  const row = unfold("Open", "Flag is ignored");
  expect(fateOf(row)).toBe("open · the run failed, so nobody is fixing it");

  await act(async () => {
    fireEvent.click(buttonOf(row, /^Steer into next run$/)!);
    await settle();
  });
  expect(posts).toHaveLength(1);
  expect(posts[0]!.url).toBe(`${PROJECT}/actions/steer`);
  expect(posts[0]!.body.ticket).toBe("DEMO-11");
  expect(posts[0]!.body.hint).toBe(false);
  expect(String(posts[0]!.body.note).startsWith("Review finding from round 1, still open: holophyte/serve/server.py:12")).toBe(true);
  expect(buttonOf(row, /^Steering…$/)).toBeDefined();

  await act(async () => {
    release(Response.json({ action: "steer", ok: true, ticket: "DEMO-11", detail: "DEMO-11 steered" }));
    await settle();
  });
  for (let step = 0; step < 3; step += 1) await act(settle);
  expect(fateOf(row)).toBe("steered · DEMO-11 reads it on its next run");
  expect(row.querySelector("[data-fate] .stamp")).not.toBeNull();
  expect(buttonOf(row, /Steer/)).toBeUndefined();
  expect(toast()).toBe("Steered DEMO-11 with the finding.");
});

test("once a poll reads another fate for the steered finding, the row reads it instead of the steered line", async () => {
  const opts: Parameters<typeof daemon>[0] = { runs: [demo11], actions: true };
  opts.answer = async () => {
    opts.runs = [{ ...demo11, phase: "working", outcome: null }];
    opts.live = [{ ...run(11, "DEMO-11"), phase: "working", heartbeat_age_ms: 30_000 }];
    return Response.json({ ok: true, detail: "DEMO-11 steered" });
  };
  await mount(daemon(opts).fetch);
  const row = unfold("Open", "Flag is ignored");
  await act(async () => {
    fireEvent.click(buttonOf(row, /^Steer into next run$/)!);
    await settle();
  });
  for (let step = 0; step < 6; step += 1) await act(settle);
  expect(fateOf(row)!.startsWith("being fixed")).toBe(true);
});

test("a refused steer keeps the button enabled and the fate line, and says the daemon's reason", async () => {
  const { fetch } = daemon({ runs: [demo11], actions: true, answer: async () => Response.json({ ok: false, detail: "DEMO-11 is held" }) });
  await mount(fetch);
  const row = unfold("Open", "Flag is ignored");
  await act(async () => {
    fireEvent.click(buttonOf(row, /^Steer into next run$/)!);
    await settle();
  });
  for (let step = 0; step < 3; step += 1) await act(settle);
  const button = buttonOf(row, /^Steer into next run$/)!;
  expect(button.disabled).toBe(false);
  expect(fateOf(row)).toBe("open · the run failed, so nobody is fixing it");
  expect(toast()).toBe("DEMO-11 is held");
});

test("File ticket files the advisory thread to Backlog on a host daemon, and a 422 says its first problem and enables the button again", async () => {
  const answers = [
    Response.json({ problems: ["Missing section: Acceptance criteria", "Missing estimate"] }, { status: 422 }),
    Response.json({ ticket: "HOLO-248", revision: 1 }, { status: 201 }),
  ];
  const { fetch, posts } = daemon({ runs: [holo229], actions: true, answer: async () => answers.shift()! });
  await mount(fetch);
  const row = unfold("Follow-ups", "Consider a retry cap");
  expect(fateOf(row)).toBe("noted, not acted on");

  const press = async () => {
    await act(async () => {
      fireEvent.click(buttonOf(row, /^File ticket$/)!);
      await settle();
    });
    for (let step = 0; step < 3; step += 1) await act(settle);
  };
  await press();
  expect(toast()).toBe("Missing section: Acceptance criteria");
  expect(buttonOf(row, /^File ticket$/)!.disabled).toBe(false);
  expect(fateOf(row)).toBe("noted, not acted on");

  await press();
  expect(posts).toHaveLength(2);
  expect(posts[1]!.url).toBe(`${PROJECT}/tickets`);
  expect(posts[1]!.body.column).toBe("backlog");
  const body = String(posts[1]!.body.body).split("\n");
  expect(body[0]).toBe("# Consider a retry cap");
  expect(body).toContain("Raised as an advisory thread on PR #519 for HOLO-229.");
  expect(fateOf(row)).toBe("filed as HOLO-248 · Backlog");
  expect(buttonOf(row, /File ticket/)).toBeUndefined();
  expect(toast()).toBe("Filed HOLO-248 in Backlog.");
});

test("folding a row while its filing is out keeps it Filing…, so reopening it cannot post a second ticket", async () => {
  let release: (response: Response) => void = () => {};
  const held = new Promise<Response>((resolve) => (release = resolve));
  const { fetch, posts } = daemon({ runs: [holo229], actions: true, answer: () => held });
  await mount(fetch);
  const row = unfold("Follow-ups", "Consider a retry cap");
  await act(async () => {
    fireEvent.click(buttonOf(row, /^File ticket$/)!);
    await settle();
  });
  const toggle = row.querySelector<HTMLButtonElement>("button[aria-expanded]")!;
  fireEvent.click(toggle);
  fireEvent.click(toggle);
  await act(async () => {
    fireEvent.click(buttonOf(row, /^Filing…$/)!);
    await settle();
  });
  expect(posts).toHaveLength(1);
  await act(async () => {
    release(Response.json({ ticket: "HOLO-248", revision: 1 }, { status: 201 }));
    await settle();
  });
  for (let step = 0; step < 3; step += 1) await act(settle);
  expect(fateOf(row)).toBe("filed as HOLO-248 · Backlog");
});

test("a /status with no actions draws both buttons disabled under ACTIONS_OFF and posts nothing, and a finding being fixed has no row action", async () => {
  const { fetch, posts } = daemon({ runs: [demo11, demo7, holo229], actions: null, live: reviewing7 });
  await mount(fetch);
  const steer = buttonOf(unfold("Open", "Flag is ignored"), /^Steer into next run$/)!;
  const file = buttonOf(unfold("Follow-ups", "Consider a retry cap"), /^File ticket$/)!;
  for (const button of [steer, file]) {
    expect(button.disabled).toBe(true);
    expect(button.title).toBe(ACTIONS_OFF);
    fireEvent.click(button);
  }
  await act(settle);
  expect(posts).toHaveLength(0);
  expect(buttonOf(unfold("Open", "Lease never expires"), /^(?!Scout$)/)).toBeUndefined();
});

test("on a project daemon with actions on File ticket draws disabled while Steer into next run stays enabled", async () => {
  const { fetch } = daemon({ runs: [demo11, holo229], actions: true, projectDaemon: true });
  await mount(fetch);
  expect(buttonOf(unfold("Open", "Flag is ignored"), /^Steer into next run$/)!.disabled).toBe(false);
  const file = buttonOf(unfold("Follow-ups", "Consider a retry cap"), /^File ticket$/)!;
  expect(file.disabled).toBe(true);
  expect(file.title).toBe(HOST_ONLY);
});

const followUp = (id: number, text: string, facts: Partial<FollowUpRow>): FollowUpRow => ({
  ...pinnedFollowUp,
  id,
  ticket: "DEMO-5",
  text,
  path: "holophyte/serve/server.py",
  line: 12,
  created_ms: AT,
  settled_ms: AT,
  ...facts,
});

const ledgerFollowUp = followUp(11, "Fail the export test when a column is renamed", { kind: "guardrail", state: "ledger" });

test("a ledger follow-up offers Mark addressed, saves a reference through /actions/finding-address and stamps the addressed fate; filed and other rows show no action", async () => {
  const unfiled = followUp(12, "Retry the board sync on timeout", { kind: "feature", state: "unfiled", error: "board refused" });
  const filed = followUp(13, "Cache the board read", { kind: "feature", state: "filed", filed_as: "DEMO-20" });
  const pending = followUp(14, "Trim the log tail", { kind: "guardrail", state: "pending", settled_ms: null });
  const already = followUp(15, "Pin the schema version", { kind: "guardrail", state: "addressed", addressed_by: "DEMO-9" });

  let release: (response: Response) => void = () => {};
  const held = new Promise<Response>((resolve) => (release = resolve));
  const { fetch, posts } = daemon({
    runs: [],
    followUps: [ledgerFollowUp, unfiled, filed, pending, already],
    actions: true,
    answer: () => held,
  });
  await mount(fetch);

  const ledgerRow = unfold("Follow-ups", "Fail the export test");
  expect(buttonOf(ledgerRow, /^Mark addressed$/)).toBeDefined();
  expect(buttonOf(unfold("Follow-ups", "Retry the board sync"), /^Mark addressed$/)).toBeDefined();
  for (const text of ["Cache the board read", "Trim the log tail", "Pin the schema version"]) {
    expect(buttonOf(unfold("Follow-ups", text), /^Mark addressed$/)).toBeUndefined();
  }
  expect(fateOf(rowOf("Follow-ups", "Pin the schema version"))).toBe("addressed by DEMO-9");

  fireEvent.click(buttonOf(ledgerRow, /^Mark addressed$/)!);
  const input = ledgerRow.querySelector<HTMLInputElement>('input[aria-label="Addressed by"]')!;
  expect(input).not.toBeNull();
  expect(buttonOf(ledgerRow, /^Save$/)!.disabled).toBe(true);

  fireEvent.change(input, { target: { value: "DEMO-10" } });
  expect(buttonOf(ledgerRow, /^Save$/)!.disabled).toBe(false);

  await act(async () => {
    fireEvent.click(buttonOf(ledgerRow, /^Save$/)!);
    await settle();
  });
  expect(posts).toHaveLength(1);
  expect(posts[0]!.url).toBe(`${PROJECT}/actions/finding-address`);
  expect(posts[0]!.body).toEqual({ id: 11, by: "DEMO-10" });
  expect(buttonOf(ledgerRow, /^Saving…$/)).toBeDefined();

  await act(async () => {
    release(Response.json({ action: "finding-address", ok: true, detail: "follow-up 11 addressed by DEMO-10", ...ledgerFollowUp, state: "addressed", addressed_by: "DEMO-10" }));
    await settle();
  });
  for (let step = 0; step < 3; step += 1) await act(settle);

  expect(fateOf(ledgerRow)).toBe("addressed by DEMO-10");
  expect(ledgerRow.querySelector("[data-fate] .stamp")).not.toBeNull();
  expect(buttonOf(ledgerRow, /Mark addressed|Save/)).toBeUndefined();
  expect(toast()).toBe("Marked finding addressed by DEMO-10.");
});

test("a refused Mark addressed keeps the inline input and fate line and toasts the daemon's error, and actions off disables Mark addressed", async () => {
  const { fetch } = daemon({
    runs: [],
    followUps: [ledgerFollowUp],
    actions: true,
    answer: async () => Response.json({ error: "follow-up 11 is filed", state: "filed" }, { status: 409 }),
  });
  await mount(fetch);
  const row = unfold("Follow-ups", "Fail the export test");
  fireEvent.click(buttonOf(row, /^Mark addressed$/)!);
  const input = row.querySelector<HTMLInputElement>('input[aria-label="Addressed by"]')!;
  fireEvent.change(input, { target: { value: "DEMO-10" } });
  await act(async () => {
    fireEvent.click(buttonOf(row, /^Save$/)!);
    await settle();
  });
  for (let step = 0; step < 3; step += 1) await act(settle);
  expect(row.querySelector<HTMLInputElement>('input[aria-label="Addressed by"]')!.value).toBe("DEMO-10");
  expect(buttonOf(row, /^Save$/)!.disabled).toBe(false);
  expect(fateOf(row)).toBe("added to the findings ledger when DEMO-5 merged");
  expect(toast()).toContain("409");
  expect(toast()).toContain("follow-up 11 is filed");

  cleanup();
  const off = daemon({ runs: [], followUps: [ledgerFollowUp], actions: null });
  await mount(off.fetch);
  const disabled = buttonOf(unfold("Follow-ups", "Fail the export test"), /^Mark addressed$/)!;
  expect(disabled.disabled).toBe(true);
  expect(disabled.title).toBe(ACTIONS_OFF);
  fireEvent.click(disabled);
  expect(off.posts).toHaveLength(0);
});

test("a ledger follow-up offers Link ticket, saves a key through /actions/finding-link and shows being fixed with an Unlink action", async () => {
  const unfiled = followUp(12, "Retry the board sync on timeout", { kind: "feature", state: "unfiled", error: "board refused" });
  const filed = followUp(13, "Cache the board read", { kind: "feature", state: "filed", filed_as: "DEMO-20" });
  const linked = followUp(16, "Guard the empty diff check", { kind: "guardrail", state: "being_fixed", being_fixed_by: "DEMO-2" });

  let release: (response: Response) => void = () => {};
  let held = new Promise<Response>((resolve) => (release = resolve));
  const opts: Parameters<typeof daemon>[0] = {
    runs: [],
    followUps: [ledgerFollowUp, unfiled, filed, linked],
    actions: true,
    answer: () => held,
  };
  const { fetch, posts } = daemon(opts);
  await mount(fetch);

  const ledgerRow = unfold("Follow-ups", "Fail the export test");
  expect(buttonOf(ledgerRow, /^Mark addressed$/)).toBeDefined();
  expect(buttonOf(ledgerRow, /^Link ticket$/)).toBeDefined();
  expect(buttonOf(unfold("Follow-ups", "Retry the board sync"), /^Link ticket$/)).toBeDefined();
  expect(buttonOf(unfold("Follow-ups", "Cache the board read"), /^Link ticket$/)).toBeUndefined();

  const alreadyLinked = unfold("Follow-ups", "Guard the empty diff check");
  expect(alreadyLinked.querySelector("[data-fate-word]")!.textContent).toBe("being fixed");
  expect(alreadyLinked.querySelector("[data-state]")!.getAttribute("data-state")).toBe("running");
  expect(fateOf(alreadyLinked)).toBe("being fixed by DEMO-2");
  expect(buttonOf(alreadyLinked, /^Unlink$/)).toBeDefined();
  expect(buttonOf(alreadyLinked, /Mark addressed|Link ticket/)).toBeUndefined();

  fireEvent.click(buttonOf(ledgerRow, /^Link ticket$/)!);
  const input = ledgerRow.querySelector<HTMLInputElement>('input[aria-label="Ticket key"]')!;
  expect(input).not.toBeNull();
  expect(buttonOf(ledgerRow, /^Save$/)!.disabled).toBe(true);

  fireEvent.change(input, { target: { value: "DEMO-2" } });
  expect(buttonOf(ledgerRow, /^Save$/)!.disabled).toBe(false);

  await act(async () => {
    fireEvent.click(buttonOf(ledgerRow, /^Save$/)!);
    await settle();
  });
  expect(posts).toHaveLength(1);
  expect(posts[0]!.url).toBe(`${PROJECT}/actions/finding-link`);
  expect(posts[0]!.body).toEqual({ id: 11, key: "DEMO-2" });
  expect(buttonOf(ledgerRow, /^Saving…$/)).toBeDefined();

  await act(async () => {
    opts.followUps = [{ ...ledgerFollowUp, state: "being_fixed", being_fixed_by: "DEMO-2" }, unfiled, filed, linked];
    release(Response.json({ action: "finding-link", ok: true, detail: "follow-up 11 linked to DEMO-2", ...ledgerFollowUp, state: "being_fixed", being_fixed_by: "DEMO-2" }));
    await settle();
  });
  for (let step = 0; step < 3; step += 1) await act(settle);

  expect(ledgerRow.querySelector("[data-fate-word]")!.textContent).toBe("being fixed");
  expect(ledgerRow.querySelector("[data-state]")!.getAttribute("data-state")).toBe("running");
  expect(fateOf(ledgerRow)).toBe("being fixed by DEMO-2");
  expect(buttonOf(ledgerRow, /^Unlink$/)).toBeDefined();
  expect(buttonOf(ledgerRow, /Link ticket|Mark addressed|Save/)).toBeUndefined();
  expect(toast()).toBe("Linked finding to DEMO-2.");

  held = new Promise<Response>((resolve) => (release = resolve));
  await act(async () => {
    fireEvent.click(buttonOf(ledgerRow, /^Unlink$/)!);
    await settle();
  });
  expect(posts).toHaveLength(2);
  expect(posts[1]!.url).toBe(`${PROJECT}/actions/finding-unlink`);
  expect(posts[1]!.body).toEqual({ id: 11 });
  expect(buttonOf(ledgerRow, /^Unlinking…$/)).toBeDefined();

  await act(async () => {
    opts.followUps = [ledgerFollowUp, unfiled, filed, linked];
    release(Response.json({ action: "finding-unlink", ok: true, detail: "follow-up 11 unlinked", ...ledgerFollowUp, state: "ledger", being_fixed_by: null }));
    await settle();
  });
  for (let step = 0; step < 3; step += 1) await act(settle);

  expect(fateOf(ledgerRow)).toBe("added to the findings ledger when DEMO-5 merged");
  expect(buttonOf(ledgerRow, /^Link ticket$/)).toBeDefined();
  expect(buttonOf(ledgerRow, /^Mark addressed$/)).toBeDefined();
  expect(toast()).toBe("Unlinked DEMO-2 from finding.");
});

test("a refused Link ticket keeps the inline input and toasts the error, and actions off disables Link ticket and Unlink", async () => {
  const { fetch } = daemon({
    runs: [],
    followUps: [ledgerFollowUp],
    actions: true,
    answer: async () => Response.json({ error: "DEMO-5 is merged; link an open ticket instead", state: "merged" }, { status: 409 }),
  });
  await mount(fetch);
  const row = unfold("Follow-ups", "Fail the export test");
  fireEvent.click(buttonOf(row, /^Link ticket$/)!);
  fireEvent.change(row.querySelector<HTMLInputElement>('input[aria-label="Ticket key"]')!, { target: { value: "DEMO-5" } });
  await act(async () => {
    fireEvent.click(buttonOf(row, /^Save$/)!);
    await settle();
  });
  for (let step = 0; step < 3; step += 1) await act(settle);
  expect(row.querySelector<HTMLInputElement>('input[aria-label="Ticket key"]')!.value).toBe("DEMO-5");
  expect(buttonOf(row, /^Save$/)!.disabled).toBe(false);
  expect(fateOf(row)).toBe("added to the findings ledger when DEMO-5 merged");
  expect(toast()).toContain("409");
  expect(toast()).toContain("DEMO-5 is merged");

  cleanup();
  const linked = followUp(16, "Guard the empty diff check", { kind: "guardrail", state: "being_fixed", being_fixed_by: "DEMO-2" });
  const off = daemon({ runs: [], followUps: [ledgerFollowUp, linked], actions: null });
  await mount(off.fetch);
  const linkBtn = buttonOf(unfold("Follow-ups", "Fail the export test"), /^Link ticket$/)!;
  const unlinkBtn = buttonOf(unfold("Follow-ups", "Guard the empty diff check"), /^Unlink$/)!;
  for (const button of [linkBtn, unlinkBtn]) {
    expect(button.disabled).toBe(true);
    expect(button.title).toBe(ACTIONS_OFF);
    fireEvent.click(button);
  }
  expect(off.posts).toHaveLength(0);
});

test("after a findings outage during which an external unlink restores the ledger, recovery clears the optimistic link", async () => {
  let findingsDown = false;
  const opts: Parameters<typeof daemon>[0] = { runs: [], followUps: [ledgerFollowUp], actions: true };
  opts.answer = async () => {
    findingsDown = true;
    return Response.json({ action: "finding-link", ok: true, detail: "follow-up 11 linked to DEMO-2", ...ledgerFollowUp, state: "being_fixed", being_fixed_by: "DEMO-2" });
  };
  const base = daemon(opts);
  const fetch: Fetch = async (url, init) => {
    if (findingsDown && url.includes("/findings?")) return new Response("unavailable", { status: 503 });
    return base.fetch(url, init);
  };
  const { client } = await mount(fetch);

  const row = unfold("Follow-ups", "Fail the export test");
  fireEvent.click(buttonOf(row, /^Link ticket$/)!);
  fireEvent.change(row.querySelector<HTMLInputElement>('input[aria-label="Ticket key"]')!, { target: { value: "DEMO-2" } });
  await act(async () => {
    fireEvent.click(buttonOf(row, /^Save$/)!);
    await settle();
  });
  for (let step = 0; step < 6; step += 1) await act(settle);
  expect(fateOf(row)).toBe("being fixed by DEMO-2");
  expect(row.querySelector("[data-fate] .stamp")).not.toBeNull();
  expect(buttonOf(row, /^Unlink$/)).toBeDefined();

  // Findings reads recover with the original ledger state (external unlink during outage).
  findingsDown = false;
  await act(async () => {
    await client.invalidateQueries();
    await settle();
  });
  for (let step = 0; step < 6; step += 1) await act(settle);

  expect(fateOf(row)).toBe("added to the findings ledger when DEMO-5 merged");
  expect(buttonOf(row, /^Link ticket$/)).toBeDefined();
  expect(buttonOf(row, /^Mark addressed$/)).toBeDefined();
  expect(buttonOf(row, /^Unlink$/)).toBeUndefined();
});

test("a non-linkable project omits Link ticket while keeping Mark addressed and Unlink", async () => {
  const unfiled = followUp(12, "Retry the board sync on timeout", { kind: "feature", state: "unfiled", error: "board refused" });
  const linked = followUp(16, "Guard the empty diff check", { kind: "guardrail", state: "being_fixed", being_fixed_by: "DEMO-2" });
  const opts: Parameters<typeof daemon>[0] = {
    runs: [],
    followUps: [ledgerFollowUp, unfiled, linked],
    actions: true,
    linkable: false,
    answer: async () => {
      opts.followUps = [ledgerFollowUp, unfiled, { ...linked, state: "ledger", being_fixed_by: null }];
      return Response.json({ action: "finding-unlink", ok: true, detail: "follow-up 16 unlinked", ...linked, state: "ledger", being_fixed_by: null });
    },
  };
  await mount(daemon(opts).fetch);

  const ledgerRow = unfold("Follow-ups", "Fail the export test");
  expect(buttonOf(ledgerRow, /^Mark addressed$/)).toBeDefined();
  expect(buttonOf(ledgerRow, /^Link ticket$/)).toBeUndefined();

  const unfiledRow = unfold("Follow-ups", "Retry the board sync");
  expect(buttonOf(unfiledRow, /^Mark addressed$/)).toBeDefined();
  expect(buttonOf(unfiledRow, /^Link ticket$/)).toBeUndefined();

  const linkedRow = unfold("Follow-ups", "Guard the empty diff check");
  expect(buttonOf(linkedRow, /^Unlink$/)).toBeDefined();
  await act(async () => {
    fireEvent.click(buttonOf(linkedRow, /^Unlink$/)!);
    await settle();
  });
  for (let step = 0; step < 3; step += 1) await act(settle);
  expect(buttonOf(linkedRow, /^Mark addressed$/)).toBeDefined();
  expect(buttonOf(linkedRow, /^Link ticket$/)).toBeUndefined();
});
