import { afterAll, afterEach, beforeAll, expect, test } from "bun:test";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClientProvider, type QueryClient } from "@tanstack/react-query";
import type { RunDetail, Status, TicketDetail } from "../../src/lib/contract.gen";
import type { Fetch } from "../../src/lib/poll";
import { consoleQueryClient } from "../../src/app/fleet";
import { ConsoleApp } from "../../src/app/router";
import { fakeFetch } from "../actionFakes";
import { fakeDeps, settle } from "../harness";
import { DEMO, fleet, MINUTE, NOW, run, SERVE } from "./needsFleet";

const servedTicket = (await Bun.file(new URL("ticket.json", SERVE)).json()) as TicketDetail;

const servedRun = (await Bun.file(new URL("run-detail.json", SERVE)).json()) as RunDetail;

const detail = (id: number, ticket: string, facts: Partial<RunDetail["run"]>): RunDetail => ({
  ...servedRun,
  chain: { ...servedRun.chain!, runs: [{ ...servedRun.chain!.runs[0]!, id: id - 1 }, { ...servedRun.chain!.runs[0]!, id }] },
  run: { ...servedRun.run, id, ticket, title: `${ticket} title`, branch: `task/${ticket.toLowerCase()}-x`, pr_url: null, ...facts },
});

const runs: Record<number, RunDetail> = {
  12: detail(12, "DEMO-12", { phase: "reviewing", pr_url: "https://github.com/acme/demo/pull/524" }),
  13: detail(13, "DEMO-13", { phase: "implementing" }),
  14: detail(14, "DEMO-14", { phase: "awaiting_merge_approval", park_kind: "pull_request", pr_url: "https://github.com/acme/demo/pull/530" }),
  39: detail(39, "DEMO-40", { phase: "failed", outcome: "failed", ended_ms: NOW - 20 * MINUTE }),
  40: detail(40, "DEMO-40", { phase: "failed", outcome: "failed", failure_kind: "verify", ended_ms: NOW - 10 * MINUTE }),
  9: detail(9, "DEMO-9", { phase: "done", outcome: "merged", merge_sha: "5acc1384b2e0", ended_ms: NOW - 20 * MINUTE }),
};

const liveRow = { ...run(12, "DEMO-12"), phase: "reviewing", round: 1, max_rounds: 3 };

let client: QueryClient | null = null;

/** `demo` live in run 12 with `actions` as given, read again at each status
 *  poll when it is an object; `/runs/N` answers `runs` and every
 *  `POST /actions/...` goes to `post`. `live` holds the status rows and `details` the
 *  `/runs/N` answers, both read at each poll. */
async function mount(id: number, { actions = true, post, live = [liveRow, run(13, "DEMO-13")], details = runs }: { actions?: boolean | { on: boolean }; post?: Fetch; live?: Status["runs"]; details?: typeof runs } = {}) {
  window.location.hash = `#/runs/demo/${id}`;
  const polls = fleet({ items: [], runs: live }, { items: [] });
  const fake = fakeDeps(async (url, init) => {
    if (init?.method === "POST" && post != null) return post(url, init);
    if (url === `${DEMO}/status`) return Response.json({ ...((await (await polls(url)).json()) as Status), actions: typeof actions === "boolean" ? actions : actions.on });
    if (url === `${DEMO}/tickets/DEMO-40`) return Response.json({
      ...servedTicket,
      ticket: "DEMO-40",
      runs: [40, 39].map((id, index) => ({
        run: id, attempt: 2 - index, phase: "failed", outcome: "failed", rounds: 0,
        pr_url: null, started_ms: NOW - 30 * MINUTE, ended_ms: runs[id]!.run.ended_ms,
      })),
    });
    const found = /^\/runs\/(\d+)$/.exec(url.slice(DEMO.length))?.[1];
    if (url.startsWith(DEMO) && found != null) {
      const answer = details[Number(found)];
      return answer ? Response.json(answer) : new Response("not found", { status: 404 });
    }
    return polls(url);
  });
  fake.clock.now = NOW;
  client = consoleQueryClient();
  render(
    <QueryClientProvider client={client}>
      <ConsoleApp base={DEMO} pollDeps={fake.deps} />
    </QueryClientProvider>,
  );
  for (let round = 0; round < 6; round += 1) await act(settle);
}

const actionsBox = () => document.querySelector<HTMLElement>("[data-run-actions]");
const labels = () => [...(actionsBox()?.querySelectorAll("button") ?? [])].map((button) => button.textContent);
const toast = () => document.querySelector("[data-toast]")?.textContent ?? "";
const dialog = () => screen.getByRole("alertdialog", { name: "Abort run 12?" });
const confirmOpen = () => screen.queryByRole("alertdialog") != null;
const formOpen = () => document.querySelector("[data-requeue-form]") != null;
const posted = (seen: { url: string; body: unknown }[]) => seen.map(({ url, body }) => ({ url, body }));

/** A daemon that holds each Pause and each Abort until the test answers the
 *  oldest one waiting on that route; `sent` lists the routes posted. */
function heldDaemon() {
  const sent: string[] = [];
  const waiting: { route: string; reply: (response: Response) => void }[] = [];
  const post: Fetch = (url) => {
    const route = url.slice(`${DEMO}/actions/`.length);
    sent.push(route);
    return new Promise((reply) => void waiting.push({ route, reply }));
  };
  const answer = async (route: string, ok: boolean, detail: string) => {
    const [oldest] = waiting.splice(waiting.findIndex((each) => each.route === route), 1);
    await act(async () => oldest!.reply(Response.json({ ok, detail })));
    for (let round = 0; round < 4; round += 1) await act(settle);
  };
  return { sent, post, answer };
}

/** Run 12 as the daemon reports it, changed between polls: a recorded stop
 *  on its live row, or its end, which takes it off the live list. */
function reportedRun() {
  const live = [{ ...liveRow }];
  const details = { ...runs };
  const poll = async () => {
    await act(async () => {
      await client!.refetchQueries();
      await settle();
    });
    for (let round = 0; round < 4; round += 1) await act(settle);
  };
  const stop = (action: string) => void Object.assign(live[0]!, { stop_requested: "asked", stop_action: action });
  const end = (phase: string, outcome: string) => {
    live.length = 0;
    details[12] = { ...runs[12]!, run: { ...runs[12]!.run, phase, outcome, ended_ms: NOW } };
  };
  return { live, details, poll, stop, end };
}

const button = (name: string) => within(actionsBox()!).getByRole("button", { name });
const refusals = () => within(actionsBox()!).queryAllByRole("status").map((line) => line.textContent);

async function pressMenuItem(name: string) {
  await act(async () => void fireEvent.click(screen.getByRole("button", { name: "More for run 12" })));
  await act(async () => void fireEvent.click(screen.getByRole("menuitem", { name })));
  for (let round = 0; round < 4; round += 1) await act(settle);
  if (screen.queryByRole("menu") != null) await act(async () => void fireEvent.keyDown(document.activeElement!, { key: "Escape" }));
}

async function navigate(id: number) {
  await act(async () => {
    window.location.hash = `#/runs/demo/${id}`;
    window.dispatchEvent(new PopStateEvent("popstate"));
  });
  for (let round = 0; round < 6; round += 1) await act(settle);
  expect(screen.getByRole("heading", { level: 1 }).textContent).toBe(`DEMO-${id} title`);
}

async function confirmAbort(reason: string) {
  await act(async () => void fireEvent.change(within(dialog()).getByRole("textbox"), { target: { value: reason } }));
  await press("Abort run", dialog());
}

async function press(name: string, scope: HTMLElement = actionsBox()!) {
  await act(async () => void fireEvent.click(within(scope).getByRole("button", { name })));
  for (let round = 0; round < 4; round += 1) await act(settle);
}

const happyDOM = (window as unknown as { happyDOM: { setURL: (url: string) => void } }).happyDOM;

beforeAll(() => happyDOM.setURL(`${DEMO}/`));
afterAll(() => happyDOM.setURL("about:blank"));
afterEach(() => {
  cleanup();
  window.location.hash = "";
});

test("a live run's Pause posts the run with the page's note, reads Pausing… in flight and toasts the request", async () => {
  let release = () => {};
  const post = fakeFetch({ ok: true, detail: "pause requested for run 12" }, new Promise<void>((done) => (release = done)));
  await mount(12, { post: post.fetchImpl });
  expect(labels()).toEqual(["Pause", "Abort"]);
  await press("Pause");
  expect(posted(post.seen)).toEqual([{ url: `${DEMO}/actions/pause`, body: { run: 12, note: "from the Run page" } }]);
  const busy = within(actionsBox()!).getByRole("button", { name: "Pausing…" });
  expect(busy.getAttribute("aria-busy")).toBe("true");
  await act(async () => release());
  for (let round = 0; round < 4; round += 1) await act(settle);
  expect(toast()).toBe("Pause requested for run 12.");
});

test("while a Pause is in flight its ⋯ menu item is disabled, so the menu cannot send it twice", async () => {
  let release = () => {};
  const post = fakeFetch({ ok: true, detail: "pause requested for run 12" }, new Promise<void>((done) => (release = done)));
  await mount(12, { post: post.fetchImpl });
  await press("Pause");
  await act(async () => void fireEvent.click(screen.getByRole("button", { name: "More for run 12" })));
  const item = screen.getByRole("menuitem", { name: "Pause" });
  expect(item.getAttribute("aria-disabled")).toBe("true");
  await act(async () => void fireEvent.click(item));
  expect(post.seen).toHaveLength(1);
  await act(async () => release());
  for (let round = 0; round < 4; round += 1) await act(settle);
});

test("a waiting Pause still reads Pausing… after Abort is opened and closed, and neither it nor its menu item sends a second", async () => {
  const daemon = heldDaemon();
  await mount(12, { post: daemon.post });
  await press("Pause");
  await press("Abort");
  await press("Keep running", dialog());
  expect(labels()).toEqual(["Pausing…", "Abort"]);
  await press("Pausing…");
  await pressMenuItem("Pause");
  expect(daemon.sent).toEqual(["pause"]);
});

test("a waiting Abort whose confirm is closed reads Aborting… with Pause disabled, and no button or menu item sends another request", async () => {
  const daemon = heldDaemon();
  await mount(12, { post: daemon.post });
  await press("Abort");
  await confirmAbort("wrong ticket");
  await press("Keep running", dialog());
  expect(labels()).toEqual(["Pause", "Aborting…"]);
  expect(button("Pause").hasAttribute("disabled")).toBe(true);
  await press("Pause");
  await press("Aborting…");
  await pressMenuItem("Pause");
  await pressMenuItem("Abort");
  expect(screen.queryByRole("alertdialog")).toBeNull();
  expect(daemon.sent).toEqual(["abort"]);
});

test("a waiting Abort keeps Aborting… and a disabled Pause after polls report the stop and then the run's end", async () => {
  const daemon = heldDaemon();
  const { live, details, poll, stop, end } = reportedRun();
  await mount(12, { post: daemon.post, live, details });
  await press("Abort");
  await confirmAbort("wrong ticket");
  await press("Keep running", dialog());
  for (const report of [() => stop("abort"), () => end("failed", "abandoned")]) {
    report();
    await poll();
    expect(labels()).toEqual(["Pause", "Aborting…"]);
    expect(button("Pause").hasAttribute("disabled")).toBe(true);
    await press("Pause");
    await press("Aborting…");
    await pressMenuItem("Pause");
    await pressMenuItem("Abort");
  }
  expect(daemon.sent).toEqual(["abort"]);
});

test("Abort confirmed while a Pause waits sends one abort, however often it is confirmed", async () => {
  const daemon = heldDaemon();
  await mount(12, { post: daemon.post });
  await press("Pause");
  await pressMenuItem("Abort");
  await confirmAbort("wrong ticket");
  await press("Aborting…", dialog());
  expect(daemon.sent).toEqual(["pause", "abort"]);
});

test("while a Pause waits that a poll already reports, Abort stays in the buttons and the menu and sends one abort", async () => {
  const daemon = heldDaemon();
  const { live, poll, stop } = reportedRun();
  await mount(12, { post: daemon.post, live });
  await press("Pause");
  await press("Abort");
  await press("Keep running", dialog());
  stop("pause");
  await poll();
  expect(labels()).toEqual(["Pausing…", "Abort"]);
  await press("Abort");
  await press("Keep running", dialog());
  await pressMenuItem("Abort");
  await confirmAbort("wrong ticket");
  expect(daemon.sent).toEqual(["pause", "abort"]);
});

const ENDED = "run 12 already ended with outcome failed";
const SAID = { pause: "Pause requested for run 12.", abort: "Aborted run 12." };

for (const [taken, refused] of [["pause", "abort"], ["abort", "pause"]] as const) {
  const waits = { pause: "Pausing…", abort: "Aborting…" }[refused];
  const line = `${refused === "pause" ? "Pause" : "Abort"} refused: ${ENDED}`;
  // An Abort can still replace a recorded Pause; a Pause sent after a recorded Abort does nothing.
  const retryable = refused === "abort" ? ["Abort"] : [];

  /** Both sent and the Abort confirm closed; the daemon reports the stop
   *  from the moment it takes `taken`, as `/status` does. */
  const bothSent = async () => {
    const daemon = heldDaemon();
    const { live, stop } = reportedRun();
    await mount(12, { post: daemon.post, live });
    await press("Pause");
    await press("Abort");
    await confirmAbort("wrong ticket");
    await press("Keep running", dialog());
    expect(labels()).toEqual(["Pausing…", "Aborting…"]);
    expect(button("Pausing…").hasAttribute("disabled")).toBe(false);
    const take = async () => {
      stop(taken);
      await daemon.answer(taken, true, "requested");
    };
    return { daemon, take };
  };

  test(`with both sent, a taken ${taken} toasts itself and leaves the other ${waits}, whose later refusal is its own`, async () => {
    const { daemon, take } = await bothSent();
    await take();
    expect(toast()).toBe(SAID[taken]);
    expect(labels()).toEqual(refused === "pause" ? ["Pausing…"] : ["Pause", "Aborting…"]);
    expect(button(waits).hasAttribute("disabled")).toBe(false);
    expect(refusals()).toEqual([]);
    await daemon.answer(refused, false, ENDED);
    expect(refusals()).toEqual([line]);
    expect(labels()).toEqual(retryable);
    expect(toast()).toBe(SAID[taken]);
  });

  test(`with both sent, a refused ${refused} reads as its own and leaves the other waiting, whose later toast is its own`, async () => {
    const { daemon, take } = await bothSent();
    await daemon.answer(refused, false, ENDED);
    expect(refusals()).toEqual([line]);
    expect(toast()).toBe("");
    expect(labels()).toEqual(refused === "pause" ? ["Pause", "Aborting…"] : ["Pausing…", "Abort"]);
    expect(button(taken === "pause" ? "Pausing…" : "Aborting…").hasAttribute("disabled")).toBe(false);
    await take();
    expect(toast()).toBe(SAID[taken]);
    expect(refusals()).toEqual([line]);
    expect(labels()).toEqual(retryable);
  });
}

for (const refused of ["Abort", "Pause"]) {
  test(`${refused} refused after the run merged still reads as its own, with no button left`, async () => {
    const daemon = heldDaemon();
    const { live, details, poll, end } = reportedRun();
    await mount(12, { post: daemon.post, live, details });
    await press("Pause");
    await press("Abort");
    await confirmAbort("wrong ticket");
    await press("Keep running", dialog());
    await daemon.answer(refused === "Abort" ? "pause" : "abort", true, "requested");
    end("done", "merged");
    await poll();
    await daemon.answer(refused.toLowerCase(), false, "run 12 already ended with outcome merged");
    expect(refusals()).toEqual([`${refused} refused: run 12 already ended with outcome merged`]);
    expect(labels()).toEqual([]);
    expect(toast()).toBe(SAID[refused === "Abort" ? "pause" : "abort"]);
  });
}

test("an Abort refused in its open confirm after the run paused is named in the confirm's alert", async () => {
  const daemon = heldDaemon();
  const { live, details, poll, end } = reportedRun();
  await mount(12, { post: daemon.post, live, details });
  await press("Pause");
  await press("Abort");
  await confirmAbort("wrong ticket");
  await daemon.answer("pause", true, "requested");
  end("paused", "paused");
  await poll();
  await daemon.answer("abort", false, "run 12 already ended with outcome paused");
  expect(within(dialog()).getByRole("alert").textContent).toBe("Abort refused: run 12 already ended with outcome paused");
  expect(toast()).toBe(SAID.pause);
});

test("a Pause refused while the sent Abort's confirm is open reads as its own in the confirm, which keeps waiting", async () => {
  const daemon = heldDaemon();
  await mount(12, { post: daemon.post });
  await press("Pause");
  await press("Abort");
  await confirmAbort("wrong ticket");
  await daemon.answer("pause", false, ENDED);
  expect(within(dialog()).getByRole("alert").textContent).toBe(`Pause refused: ${ENDED}`);
  expect(within(dialog()).getByRole("button", { name: "Aborting…" }).getAttribute("aria-busy")).toBe("true");
  await daemon.answer("abort", true, "requested");
  expect(confirmOpen()).toBe(false);
  expect(toast()).toBe(SAID.abort);
  expect(refusals()).toEqual([`Pause refused: ${ENDED}`]);
});

test("an Abort refused in its open confirm after the run merged stays readable there and cannot be sent again", async () => {
  const daemon = heldDaemon();
  const { live, details, poll, end } = reportedRun();
  await mount(12, { post: daemon.post, live, details });
  await press("Abort");
  await confirmAbort("wrong ticket");
  end("done", "merged");
  await poll();
  await daemon.answer("abort", false, "run 12 already ended with outcome merged");
  expect(within(dialog()).getByRole("alert").textContent).toBe("Abort refused: run 12 already ended with outcome merged");
  expect(within(dialog()).getByRole("button", { name: "Abort run" }).hasAttribute("disabled")).toBe(true);
  await press("Abort run", dialog());
  expect(daemon.sent).toEqual(["abort"]);
});

test("a refused Abort sent again from its open confirm drops the old refusal and waits for the new answer", async () => {
  const daemon = heldDaemon();
  await mount(12, { post: daemon.post });
  await press("Abort");
  await confirmAbort("wrong ticket");
  await daemon.answer("abort", false, "the store is busy");
  await press("Abort run", dialog());
  expect(within(dialog()).queryAllByRole("alert").length).toBe(0);
  expect(within(dialog()).getByRole("button", { name: "Aborting…" }).getAttribute("aria-busy")).toBe("true");
  expect(daemon.sent).toEqual(["abort", "abort"]);
});

test("an Abort recorded while the operator is on another run still reads Aborting… beside a disabled Pause on return", async () => {
  const daemon = heldDaemon();
  const { live, details, poll, stop } = reportedRun();
  await mount(12, { post: daemon.post, live, details });
  await press("Abort");
  await confirmAbort("wrong ticket");
  await navigate(13);
  stop("abort");
  await poll();
  await navigate(12);
  expect(labels()).toEqual(["Pause", "Aborting…"]);
  expect(button("Pause").hasAttribute("disabled")).toBe(true);
});

test("a Pause and an Abort still waiting when the operator leaves the run and returns are not sent again, and a later refusal reads as its own", async () => {
  const daemon = heldDaemon();
  await mount(12, { post: daemon.post });
  await press("Pause");
  await navigate(13);
  expect(labels()).toEqual(["Pause", "Abort"]);
  await navigate(12);
  expect(labels()).toEqual(["Pausing…", "Abort"]);
  await press("Pausing…");
  await pressMenuItem("Pause");
  await press("Abort");
  await confirmAbort("wrong ticket");
  await navigate(13);
  await navigate(12);
  expect(labels()).toEqual(["Pausing…", "Aborting…"]);
  await press("Aborting…");
  await pressMenuItem("Abort");
  expect(daemon.sent).toEqual(["pause", "abort"]);
  await daemon.answer("pause", false, "the store is busy");
  expect(labels()).toEqual(["Pause", "Aborting…"]);
  expect(button("Pause").hasAttribute("disabled")).toBe(true);
  expect(refusals()).toEqual(["Pause refused: the store is busy"]);
  await daemon.answer("abort", false, "the store is busy");
  await press("Pause");
  expect(refusals()).toEqual([]);
  expect(daemon.sent).toEqual(["pause", "abort", "pause"]);
});

test("an unsent Abort confirm stays while Pause waits, goes once Pause is taken, and does not return when the run is paused", async () => {
  const daemon = heldDaemon();
  const { live, details, poll, stop, end } = reportedRun();
  await mount(12, { post: daemon.post, live, details });
  await press("Pause");
  await press("Abort");
  await act(async () => void fireEvent.click(within(dialog()).getByRole("checkbox", { name: "Close PR #524" })));
  stop("pause");
  await poll();
  expect(confirmOpen()).toBe(true);
  await daemon.answer("pause", true, "requested");
  expect(confirmOpen()).toBe(false);
  expect(labels()).toEqual([]);
  end("paused", "paused");
  await poll();
  expect(labels()).toEqual(["Resume"]);
  expect(confirmOpen()).toBe(false);
  expect(daemon.sent).toEqual(["pause"]);
});

test("a refused Pause pressed again drops the old refusal and sends a new pause", async () => {
  const daemon = heldDaemon();
  await mount(12, { post: daemon.post });
  await press("Pause");
  await daemon.answer("pause", false, "the store is busy");
  expect(refusals()).toEqual(["Pause refused: the store is busy"]);
  await press("Pause");
  expect(refusals()).toEqual([]);
  expect(labels()).toEqual(["Pausing…", "Abort"]);
  expect(daemon.sent).toEqual(["pause", "pause"]);
});

test("a refused Abort reads in its confirm and, once closed, under the buttons; pressed again it drops the refusal and sends a new abort", async () => {
  const daemon = heldDaemon();
  await mount(12, { post: daemon.post });
  await press("Abort");
  await confirmAbort("wrong ticket");
  await daemon.answer("abort", false, "the store is busy");
  expect(within(dialog()).getByRole("alert").textContent).toBe("Abort refused: the store is busy");
  await press("Keep running", dialog());
  expect(refusals()).toEqual(["Abort refused: the store is busy"]);
  await press("Abort");
  expect(within(dialog()).queryByRole("alert")).toBeNull();
  await press("Keep running", dialog());
  expect(refusals()).toEqual([]);
  await press("Abort");
  await confirmAbort("still wrong");
  expect(daemon.sent).toEqual(["abort", "abort"]);
});

test("an Abort refused after a Pause was taken opens its confirm again and sends a new abort", async () => {
  const daemon = heldDaemon();
  const { live, stop } = reportedRun();
  await mount(12, { post: daemon.post, live });
  await press("Pause");
  await press("Abort");
  await confirmAbort("wrong ticket");
  await press("Keep running", dialog());
  stop("pause");
  await daemon.answer("pause", true, "requested");
  await daemon.answer("abort", false, "the store is busy");
  await press("Abort");
  expect(refusals()).toEqual([]);
  await confirmAbort("still wrong");
  expect(daemon.sent).toEqual(["pause", "abort", "abort"]);
  await daemon.answer("abort", true, "requested");
  expect(screen.queryByRole("alertdialog")).toBeNull();
  expect(actionsBox()).toBeNull();
});

test("an Abort retry opened while a Pause waits outlives the Pause being taken, closed or open, and sends a new abort", async () => {
  const daemon = heldDaemon();
  const { live, stop } = reportedRun();
  await mount(12, { post: daemon.post, live });
  await press("Pause");
  await press("Abort");
  await confirmAbort("wrong ticket");
  await daemon.answer("abort", false, "the store is busy");
  await press("Keep running", dialog());
  await press("Abort");
  await act(async () => void fireEvent.change(within(dialog()).getByRole("textbox"), { target: { value: "still wrong" } }));
  stop("pause");
  await daemon.answer("pause", true, "requested");
  expect(confirmOpen()).toBe(true);
  expect((within(dialog()).getByRole("textbox") as HTMLTextAreaElement).value).toBe("still wrong");
  await press("Keep running", dialog());
  expect(labels()).toEqual(["Abort"]);
  await press("Abort");
  await confirmAbort("still wrong");
  expect(daemon.sent).toEqual(["pause", "abort", "abort"]);
});

test("a live run's ⋯ menu offers Pause and Abort before Open ticket, and its Abort opens the same confirm", async () => {
  await mount(12);
  await act(async () => void fireEvent.click(screen.getByRole("button", { name: "More for run 12" })));
  const menu = screen.getByRole("menu", { name: "More for run 12" });
  expect(within(menu).getAllByRole("menuitem").map((item) => item.textContent)).toEqual(["Pause", "Abort", "Open ticket", "Copy link"]);
  await act(async () => void fireEvent.click(within(menu).getByRole("menuitem", { name: "Abort" })));
  expect(dialog()).toBeTruthy();
});

test("Abort asks for a reason in a confirm that Esc closes unposted, then posts the reason without closing the PR", async () => {
  const post = fakeFetch({ ok: true, detail: "aborted run 12" });
  await mount(12, { post: post.fetchImpl });
  await press("Abort");
  expect(dialog().textContent).toContain(
    "Review round 2 stops now. The branch task/demo-12-x and PR #524 are kept, and DEMO-12 waits for you to requeue it.",
  );
  expect(document.activeElement?.textContent).toBe("Keep running");
  await act(async () => void fireEvent.keyDown(document, { key: "Escape" }));
  expect(screen.queryByRole("alertdialog")).toBeNull();
  expect(post.seen).toEqual([]);
  await press("Abort");
  const confirm = within(dialog()).getByRole("button", { name: "Abort run" });
  expect(confirm.hasAttribute("disabled")).toBe(true);
  await act(async () => void fireEvent.change(within(dialog()).getByRole("textbox", { name: "Reason · saved with the run" }), { target: { value: "wrong ticket" } }));
  expect(confirm.hasAttribute("disabled")).toBe(false);
  await press("Abort run", dialog());
  expect(posted(post.seen)).toEqual([{ url: `${DEMO}/actions/abort`, body: { run: 12, close: false, note: "wrong ticket" } }]);
  expect(screen.queryByRole("alertdialog")).toBeNull();
  expect(toast()).toBe("Aborted run 12.");
});

test("ticking Close PR in Abort rewrites the sentence and confirm, posts close: true and toasts the closed PR", async () => {
  const post = fakeFetch({ ok: true, detail: "aborted run 12" });
  await mount(12, { post: post.fetchImpl });
  await press("Abort");
  const box = within(dialog()).getByRole("checkbox", { name: "Close PR #524" }) as HTMLInputElement;
  expect(box.checked).toBe(false);
  await act(async () => void fireEvent.click(box));
  expect(box.checked).toBe(true);
  expect(dialog().textContent).toContain(
    "Review round 2 stops now. The branch task/demo-12-x is kept, PR #524 is closed, and DEMO-12 waits for you to requeue it.",
  );
  await act(async () => void fireEvent.change(within(dialog()).getByRole("textbox", { name: "Reason · saved with the run" }), { target: { value: "superseded" } }));
  await press("Abort run and close PR #524", dialog());
  expect(posted(post.seen)).toEqual([{ url: `${DEMO}/actions/abort`, body: { run: 12, close: true, note: "superseded" } }]);
  expect(screen.queryByRole("alertdialog")).toBeNull();
  expect(toast()).toBe("Aborted run 12 and closed PR #524.");
});

test("Close PR is unticked again when Abort reopens after Esc, with the sentence and confirm keeping the PR", async () => {
  await mount(12);
  await press("Abort");
  await act(async () => void fireEvent.click(within(dialog()).getByRole("checkbox", { name: "Close PR #524" })));
  await act(async () => void fireEvent.keyDown(document, { key: "Escape" }));
  expect(screen.queryByRole("alertdialog")).toBeNull();
  await press("Abort");
  expect((within(dialog()).getByRole("checkbox", { name: "Close PR #524" }) as HTMLInputElement).checked).toBe(false);
  expect(dialog().textContent).toContain(
    "Review round 2 stops now. The branch task/demo-12-x and PR #524 are kept, and DEMO-12 waits for you to requeue it.",
  );
  expect(within(dialog()).getByRole("button", { name: "Abort run" })).toBeTruthy();
});

test("a run without a pull request gets no Close PR checkbox in Abort and posts close: false", async () => {
  const post = fakeFetch({ ok: true, detail: "aborted run 13" });
  await mount(13, { post: post.fetchImpl });
  await press("Abort");
  const abortDialog = screen.getByRole("alertdialog", { name: "Abort run 13?" });
  expect(within(abortDialog).queryByRole("checkbox")).toBeNull();
  await act(async () => void fireEvent.change(within(abortDialog).getByRole("textbox"), { target: { value: "superseded" } }));
  await press("Abort run", abortDialog);
  expect(posted(post.seen)).toEqual([{ url: `${DEMO}/actions/abort`, body: { run: 13, close: false, note: "superseded" } }]);
});

test("a run parked on its pull request offers Abort alone, whose ticked Close PR posts close: true", async () => {
  const post = fakeFetch({ ok: true, detail: "run 14 had no live worker; ended abandoned and parked" });
  await mount(14, { post: post.fetchImpl });
  expect(labels()).toEqual(["Abort"]);
  await press("Abort");
  const abortDialog = screen.getByRole("alertdialog", { name: "Abort run 14?" });
  const box = within(abortDialog).getByRole("checkbox", { name: "Close PR #530" }) as HTMLInputElement;
  expect(box.checked).toBe(false);
  await act(async () => void fireEvent.click(box));
  await act(async () => void fireEvent.change(within(abortDialog).getByRole("textbox"), { target: { value: "superseded" } }));
  await press("Abort run and close PR #530", abortDialog);
  expect(posted(post.seen)).toEqual([{ url: `${DEMO}/actions/abort`, body: { run: 14, close: true, note: "superseded" } }]);
  expect(toast()).toBe("Aborted run 14 and closed PR #530.");
});

test("navigating to a cached run closes Abort and requires a fresh reason for that run", async () => {
  const post = fakeFetch({ ok: true, detail: "aborted run 13" });
  await mount(13, { post: post.fetchImpl });
  await navigate(12);
  await press("Abort");
  await act(async () => void fireEvent.change(within(dialog()).getByRole("textbox"), { target: { value: "reason for twelve" } }));
  expect(within(dialog()).getByRole("button", { name: "Abort run" }).hasAttribute("disabled")).toBe(false);
  await navigate(13);
  expect(screen.queryByRole("alertdialog")).toBeNull();
  expect(post.seen).toEqual([]);
  await press("Abort");
  const nextDialog = screen.getByRole("alertdialog", { name: "Abort run 13?" });
  const reason = within(nextDialog).getByRole("textbox", { name: "Reason · saved with the run" });
  expect((reason as HTMLTextAreaElement).value).toBe("");
  expect(within(nextDialog).getByRole("button", { name: "Abort run" }).hasAttribute("disabled")).toBe(true);
  await act(async () => void fireEvent.change(reason, { target: { value: "reason for thirteen" } }));
  await press("Abort run", nextDialog);
  expect(posted(post.seen)).toEqual([{ url: `${DEMO}/actions/abort`, body: { run: 13, close: false, note: "reason for thirteen" } }]);
});

test("a failed run that is its chain's newest offers Requeue, whose form posts the same bodies and shows a refusal in it; a merged run offers nothing", async () => {
  const bodiesFor = async (note: string, amend: boolean) => {
    const post = fakeFetch({ ok: true, detail: "requeued" });
    await mount(40, { post: post.fetchImpl });
    expect(labels()).toEqual(["Requeue"]);
    await press("Requeue");
    const form = screen.getByRole("group", { name: "Requeue DEMO-40" });
    expect(post.seen).toEqual([]);
    await act(async () => void fireEvent.change(within(form).getByRole("textbox", { name: "Note" }), { target: { value: note } }));
    if (amend) await act(async () => void fireEvent.click(within(form).getByRole("switch", { name: "Reviewers see this" })));
    await press("Requeue", form);
    cleanup();
    return posted(post.seen);
  };
  const requeue = (body: object) => [{ url: `${DEMO}/actions/requeue`, body: { ticket: "DEMO-40", ...body } }];
  expect(await bodiesFor("", false)).toEqual(requeue({}));
  expect(await bodiesFor("retry after the fix", false)).toEqual(requeue({ note: "retry after the fix" }));
  expect(await bodiesFor("retry after the fix", true)).toEqual(requeue({ amend: "retry after the fix" }));

  const refused = fakeFetch({ ok: false, detail: "DEMO-40 has a live run" });
  await mount(40, { post: refused.fetchImpl });
  await press("Requeue");
  const form = screen.getByRole("group", { name: "Requeue DEMO-40" });
  await press("Requeue", form);
  expect(within(form).getByRole("status").textContent).toBe("DEMO-40 has a live run");
  expect(toast()).toBe("");
  cleanup();
  await mount(9);
  expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("DEMO-9 title");
  expect(actionsBox()).toBeNull();
});

test("an open requeue form goes away when a status poll turns the host's actions off, and stays away when they come back", async () => {
  const actions = { on: true };
  const post = fakeFetch({ ok: true, detail: "requeued" });
  await mount(40, { actions, post: post.fetchImpl });
  await press("Requeue");
  expect(formOpen()).toBe(true);
  actions.on = false;
  await act(async () => {
    await client!.refetchQueries();
    await settle();
  });
  for (let round = 0; round < 2; round += 1) await act(settle);
  expect(formOpen()).toBe(false);
  actions.on = true;
  await act(async () => {
    await client!.refetchQueries();
    await settle();
  });
  for (let round = 0; round < 2; round += 1) await act(settle);
  expect(within(actionsBox()!).getByRole("button", { name: "Requeue" }).hasAttribute("disabled")).toBe(false);
  expect(formOpen()).toBe(false);
  expect(post.seen).toEqual([]);
});

test("on a host with actions off, Pause and Abort are drawn disabled and say how to turn actions on", async () => {
  await mount(12, { actions: false });
  for (const name of ["Pause", "Abort"]) {
    const button = within(actionsBox()!).getByRole("button", { name });
    expect(button.hasAttribute("disabled")).toBe(true);
    expect(button.getAttribute("title")).toBe("Actions are off on this host. [serve] actions = true turns them on.");
  }
});

test("a superseded failed attempt hides Requeue even when its truncated chain ends there and no attempt is live", async () => {
  await mount(39);
  expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("DEMO-40 title");
  expect(actionsBox()).toBeNull();
  cleanup();
  await mount(40);
  expect(labels()).toEqual(["Requeue"]);
});

test("pressing Esc inside an open ⋯ menu closes the menu and leaves an open Requeue form with its note", async () => {
  await mount(40);
  await press("Requeue");
  const note = () => within(screen.getByRole("group", { name: "Requeue DEMO-40" })).getByRole("textbox", { name: "Note" }) as HTMLTextAreaElement;
  await act(async () => void fireEvent.change(note(), { target: { value: "keep this note" } }));
  await act(async () => void fireEvent.keyDown(screen.getByRole("button", { name: "More for run 40" }), { key: "ArrowDown" }));
  expect(screen.getByRole("menu", { name: "More for run 40" }).contains(document.activeElement)).toBe(true);
  await act(async () => void fireEvent.keyDown(document.activeElement!, { key: "Escape" }));
  expect(screen.queryByRole("menu")).toBeNull();
  expect(note().value).toBe("keep this note");
});
