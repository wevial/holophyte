import { afterAll, afterEach, beforeAll, expect, test } from "bun:test";

const zone = process.env.TZ;
process.env.TZ = "America/Los_Angeles";

import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { ACTIONS_OFF } from "../../src/lib/actions";
import type { ScoutDetail, ScoutTask, ThreadMessage } from "../../src/lib/contract.gen";
import type { Fetch } from "../../src/lib/poll";
import { consoleQueryClient } from "../../src/app/fleet";
import { ConsoleApp } from "../../src/app/router";
import { fakeDeps, settle } from "../harness";
import { DEMO, fleet, SERVE } from "./needsFleet";

const served = (await Bun.file(new URL("scout.json", SERVE)).json()) as ScoutDetail;
const [servedMessage] = served.thread;
const [servedTask] = served.tasks;
const servedReport = served.reports[0]!;

const at = (hour: number, minute: number, second = 0) => new Date(2026, 9, 15, hour, minute, second).getTime();
const ASK = "Why do loop runs crash with database is locked?";
const STEER = "check the digest email too";

const task = (id: number, question: string, phase: ScoutTask["phase"], fields: Partial<ScoutTask> = {}): ScoutTask => ({
  ...servedTask!, id, title: question, question, phase, pass: 1, wave: 1, route: "luna", mode: "read", tokens: null,
  started_ms: phase === "queued" ? null : at(11, 47, 12), ended_ms: null, duration_ms: null, ...fields,
});
const RUNNING = task(7, "Repro: two loop workers claim at once", "running");
const QUEUED = task(8, "Does the digest open its own connection?", "queued");
const BACK = task(9, "Where does the loop open SQLite connections?", "done", { ended_ms: at(11, 49), duration_ms: 108_000 });

const swarming: ScoutDetail = {
  ...served,
  scout: {
    ...served.scout, id: 31, ask: ASK, kind: "bug", phase: "swarming", reason: null, lead: "opus", helper: "luna", swarm: 4,
    created_ms: at(11, 45), started_ms: at(11, 46), ended_ms: null, budget: { ...served.scout.budget, minutes: 30, waves: 2 },
  },
  tasks: [RUNNING, QUEUED, BACK],
  reports: [],
  actions: [],
  events: [{ id: 1, at: at(11, 47), kind: "agent_turn", summary: "scout-lead turn ended" }],
  thread: [],
};

const message = (id: number, fields: Partial<ThreadMessage>): ThreadMessage => ({
  ...servedMessage!, id, author: "maintainer", blocks: [], answers: null, consumed_by: null, consumed_ms: null, ...fields,
});
const steer = message(4, { mode: "steer", text: STEER, at: at(11, 50) });
const ask = message(5, { mode: "ask", text: "Does this hit webhooks?", at: at(11, 50) });

interface Daemon {
  scout: ScoutDetail;
  actions?: boolean;
  message?: () => Response;
  stop?: () => Response | Promise<Response>;
}

/** DEMO answering `/scouts/31` with `daemon.scout`, read at each request, and its message and stop posts; every request is kept. */
function scoutFetch(daemon: Daemon) {
  const seen: { url: string; method: string; body: unknown }[] = [];
  const polls = fleet({ items: [] }, { items: [] });
  const fetch: Fetch = async (url, init) => {
    seen.push({ url, method: init?.method ?? "GET", body: typeof init?.body === "string" ? JSON.parse(init.body) : null });
    if (url === `${DEMO}/scouts/31`) return Response.json(daemon.scout);
    if (url === `${DEMO}/actions/scout-message` && daemon.message) return daemon.message();
    if (url === `${DEMO}/actions/scout-stop` && daemon.stop) return daemon.stop();
    const answer = await polls(url);
    if (!url.endsWith("/status")) return answer;
    return Response.json({ ...(await answer.json()), actions: daemon.actions ?? true });
  };
  return { fetch, seen };
}

async function mount(fetch: Fetch) {
  window.location.hash = "#/scouts/demo/31";
  const fake = fakeDeps(fetch);
  fake.clock.now = at(11, 53);
  const queries = consoleQueryClient();
  render(
    <QueryClientProvider client={queries}>
      <ConsoleApp base={DEMO} pollDeps={fake.deps} />
    </QueryClientProvider>,
  );
  for (let round = 0; round < 6; round += 1) await act(settle);
  return queries;
}

const settled = async () => {
  for (let round = 0; round < 4; round += 1) await act(settle);
};
const click = async (element: Element) => {
  await act(async () => void fireEvent.click(element));
  await settled();
};
const reread = async (queries: Awaited<ReturnType<typeof mount>>) => {
  await act(async () => {
    await queries.refetchQueries();
  });
  await settled();
};

const region = () => screen.getByRole("region", { name: "Thread" });
const rows = () => Array.from(within(region()).getByRole("list", { name: "Thread" }).children, (li) =>
  li.hasAttribute("data-thread-line") ? li.textContent : li.firstElementChild!.textContent);
const send = () => within(region()).getByRole("button", { name: "Send" }) as HTMLButtonElement;
const toast = () => document.querySelector("[data-toast]")?.textContent ?? "";
type Seen = { url: string; method: string; body: unknown }[];
const posts = (seen: Seen, route: string) => seen.filter((each) => each.method === "POST" && each.url === `${DEMO}${route}`);

const helperRows = () => Array.from(document.querySelectorAll<HTMLElement>("[data-helper]"));
const rowOf = (title: string) => helperRows().find((li) => li.querySelector("[data-task-title]")!.textContent === title)!;
const stopButton = (li: HTMLElement) => within(li).queryByRole("button", { name: "Stop this branch" }) as HTMLButtonElement | null;
const lastFact = (li: HTMLElement) => li.querySelector("[data-tokens]")!.textContent;
const openEveryGroup = async () => {
  const folds = Array.from(document.querySelectorAll("[data-group]"), (group) => group.querySelector("[aria-expanded='false']"));
  for (const fold of folds) if (fold != null) await click(fold);
};

const happyDOM = (window as unknown as {
  happyDOM: { setURL: (url: string) => void; setViewport: (viewport: { width: number; height: number }) => void };
}).happyDOM;

beforeAll(() => {
  happyDOM.setURL(`${DEMO}/`);
  happyDOM.setViewport({ width: 1800, height: 900 });
});
afterAll(() => {
  happyDOM.setURL("about:blank");
  happyDOM.setViewport({ width: 1024, height: 768 });
  if (zone == null) delete process.env.TZ;
  else process.env.TZ = zone;
});
afterEach(() => {
  cleanup();
  window.location.hash = "";
});

test("a swarming scout with no thread holds the Thread and an enabled composer", async () => {
  await mount(scoutFetch({ scout: swarming }).fetch);
  const panel = within(region());
  expect((panel.getByRole("textbox", { name: "Question for the scout" }) as HTMLTextAreaElement).disabled).toBe(false);
});

const tabs = () => screen.getAllByRole("tab").map((tab) => [tab.textContent, tab.getAttribute("aria-selected")]);

test("a running scout with no report opens on Activity under its live sentence; a done scout with nothing left to file opens on its Write-up", async () => {
  await mount(scoutFetch({ scout: swarming }).fetch);
  expect(tabs()).toEqual([["Activity", "true"]]);
  expect(within(screen.getByRole("region", { name: "Verdict" })).getByRole("status").textContent)
    .toBe("Wave 1: 1 of 3 helpers are back, 1 is running, and 1 waits for a slot.");
  cleanup();
  const writeup = [{ heading: "What locks the database", text: "The listener and the loop write through one connection." }];
  const filed = { ...served.actions[0]!, kind: "fix" as const, ticket: "DEMO-213", filed_ms: at(11, 52) };
  const done: ScoutDetail = {
    ...swarming, scout: { ...swarming.scout, phase: "done", ended_ms: at(11, 52) },
    reports: [{ ...servedReport, report: { ...servedReport.report, writeup } }], actions: [filed],
  };
  await mount(scoutFetch({ scout: done }).fetch);
  expect(tabs().map(([label, selected]) => [label!.replace(/ \d+$/, ""), selected]))
    .toEqual([["Decide", "false"], ["Write-up", "true"], ["Findings", "false"], ["Activity", "false"]]);
  expect(within(screen.getByRole("tabpanel")).getByRole("heading", { name: writeup[0]!.heading })).toBeTruthy();
});

test("a steer sent to a swarming scout posts once, waits for the next wave, and reads as taken once a wave takes it", async () => {
  const daemon: Daemon = { scout: swarming };
  daemon.message = () => {
    daemon.scout = { ...swarming, thread: [steer] };
    return Response.json({ ok: true, queued: true, detail: "scout 31 is swarming; message 4 waits for its next wave or its end" });
  };
  const { fetch, seen } = scoutFetch(daemon);
  const queries = await mount(fetch);
  await click(within(region()).getByRole("button", { name: "Steer" }));
  await act(async () => void fireEvent.change(within(region()).getByRole("textbox", { name: "Note to the scout" }), { target: { value: STEER } }));
  await click(send());
  expect(posts(seen, "/actions/scout-message").map((each) => each.body)).toEqual([{ scout: 31, mode: "steer", text: STEER }]);
  expect(rows()).toEqual(["You · steer · 11:50", "waiting for the next wave or the end"]);
  daemon.scout = {
    ...swarming,
    thread: [{ ...steer, consumed_by: 12, consumed_ms: at(11, 52) }],
    events: [...swarming.events, { id: 12, at: at(11, 52), kind: "scout_steer_taken", summary: "steer taken for wave 2" }],
  };
  await reread(queries);
  expect(rows()).toEqual(["You · steer · 11:50", "steer taken for wave 2 · 11:52"]);
});

test("a failed scout's composer is disabled with its phase and its untaken ask waits for nothing; a done scout's waits for a slot", async () => {
  await mount(scoutFetch({ scout: { ...swarming, scout: { ...swarming.scout, phase: "failed" }, thread: [ask] } }).fetch);
  expect(send().disabled).toBe(true);
  expect(send().title).toBe("Scout 31 is failed.");
  expect(rows()).toEqual(["You · ask · 11:50"]);
  cleanup();
  const done = { ...swarming, scout: { ...swarming.scout, phase: "done" as const, ended_ms: at(11, 51) }, reports: [servedReport], thread: [ask] };
  await mount(scoutFetch({ scout: done }).fetch);
  expect(rows()).toEqual(["You · ask · 11:50", "waiting for a scout slot"]);
});

test("Stop this branch on a running helper posts its task, reads stopping through a fold, then stopped once the daemon says so", async () => {
  const daemon: Daemon = { scout: swarming, stop: () => Response.json({ ok: true, detail: "stopping task 7 of scout 31" }) };
  const { fetch, seen } = scoutFetch(daemon);
  const queries = await mount(fetch);
  expect([RUNNING, QUEUED, BACK].map((each) => stopButton(rowOf(each.title)) != null)).toEqual([true, true, false]);
  await click(stopButton(rowOf(RUNNING.title))!);
  expect(posts(seen, "/actions/scout-stop").map((each) => each.body)).toEqual([{ scout: 31, task: RUNNING.id }]);
  expect(lastFact(rowOf(RUNNING.title))).toBe("stopping");
  const wave = document.querySelector("[data-group='wave'] [aria-expanded]")!;
  await click(wave);
  await click(wave);
  expect(lastFact(rowOf(RUNNING.title))).toBe("stopping");
  expect(stopButton(rowOf(RUNNING.title))).toBeNull();
  daemon.scout = { ...swarming, tasks: [{ ...RUNNING, phase: "stopped", ended_ms: at(11, 53) }, QUEUED, BACK] };
  await reread(queries);
  const stopped = rowOf(RUNNING.title);
  expect(lastFact(stopped)).toBe("stopped");
  expect(stopped.querySelector("[data-task-title]")!.classList.contains("line-through")).toBe(true);
  expect(stopButton(stopped)).toBeNull();
});

test("a refused Stop this branch says its detail in the toast and can be pressed again", async () => {
  await mount(scoutFetch({ scout: swarming, stop: () => Response.json({ ok: false, detail: "task 7 is done" }) }).fetch);
  await click(stopButton(rowOf(RUNNING.title))!);
  expect(toast()).toBe("task 7 is done");
  expect(stopButton(rowOf(RUNNING.title))!.disabled).toBe(false);
  expect(lastFact(rowOf(RUNNING.title))).toBe("…");
});

test("a synthesizing or done scout's helpers have no Stop this branch, and with actions off it is disabled", async () => {
  for (const phase of ["synthesizing", "done"] as const) {
    await mount(scoutFetch({ scout: { ...swarming, scout: { ...swarming.scout, phase } } }).fetch);
    await openEveryGroup();
    expect(rowOf(QUEUED.title)).toBeTruthy();
    expect(helperRows().map(stopButton)).toEqual([null, null, null]);
    cleanup();
  }
  await mount(scoutFetch({ scout: swarming, actions: false }).fetch);
  const button = stopButton(rowOf(RUNNING.title))!;
  expect([button.disabled, button.title]).toEqual([true, ACTIONS_OFF]);
});

/** A daemon's answers, each held until the test gives the oldest one waiting. */
function heldAnswers() {
  const waiting: ((response: Response) => void)[] = [];
  const hold = () => new Promise<Response>((reply) => void waiting.push(reply));
  const answer = async (body: object) => {
    await act(async () => waiting.shift()!(Response.json(body)));
    await settled();
  };
  return { hold, answer };
}

const scoutStop = () => document.querySelector<HTMLButtonElement>("[data-scout-stop] > button")!;
const stopScout = async (reason: string) => {
  await click(scoutStop());
  const confirm = within(screen.getByRole("alertdialog", { name: "Stop scout 31?" }));
  await act(async () => void fireEvent.change(confirm.getByRole("textbox"), { target: { value: reason } }));
  await click(confirm.getByRole("button", { name: "Stop scout" }));
};

test("a waiting scout stop whose confirm is closed holds Stop until it is refused, and Stop then sends again", async () => {
  const held = heldAnswers();
  const { fetch, seen } = scoutFetch({ scout: swarming, stop: held.hold });
  await mount(fetch);
  await stopScout("wrong project");
  await click(screen.getByRole("button", { name: "Keep running" }));
  expect([scoutStop().textContent, scoutStop().getAttribute("aria-busy")]).toEqual(["Stopping…", "true"]);
  await click(scoutStop());
  expect(screen.queryByRole("alertdialog")).toBeNull();
  expect(posts(seen, "/actions/scout-stop")).toHaveLength(1);

  await held.answer({ ok: false, detail: "scout 31 runs on another-host" });
  expect([scoutStop().textContent, scoutStop().getAttribute("aria-busy")]).toEqual(["Stop", "false"]);
  await stopScout("still the wrong project");
  expect(posts(seen, "/actions/scout-stop").map((each) => each.body)).toEqual([
    { scout: 31, note: "wrong project" }, { scout: 31, note: "still the wrong project" },
  ]);
});

test("a helper's waiting stop leaves the scout's own Stop pressable", async () => {
  const { fetch, seen } = scoutFetch({ scout: swarming, stop: heldAnswers().hold });
  await mount(fetch);
  await click(stopButton(rowOf(RUNNING.title))!);
  await stopScout("wrong project");
  expect(posts(seen, "/actions/scout-stop").map((each) => each.body)).toEqual([{ scout: 31, task: RUNNING.id }, { scout: 31, note: "wrong project" }]);
});
