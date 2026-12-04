import { afterAll, afterEach, beforeAll, expect, spyOn, test } from "bun:test";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import type { Attention, Board, BoardColumn, BoardTicket, RunCriterion, RunDetail, Status, TicketDetail } from "../../src/lib/contract.gen";
import type { Fetch } from "../../src/lib/poll";
import { consoleQueryClient } from "../../src/app/fleet";
import { ConsoleApp } from "../../src/app/router";
import { fakeFetch } from "../actionFakes";
import { fakeDeps, peersFetch, settle } from "../harness";
import { DEMO, failed, fleet, MINUTE, NOW, run, SERVE } from "./needsFleet";

const pinned = (await Bun.file(new URL("board.json", SERVE)).json()) as Board;
const template = pinned.columns.flatMap((column) => column.tickets)[0]!;

const ticket = (key: string, facts: Partial<BoardTicket>): BoardTicket => ({ ...template, ticket: key, title: `${key} title`, ...facts });
const column = (state: BoardColumn["state"], tickets: BoardTicket[]): BoardColumn => ({ state, tickets });

const board: Board = {
  ...pinned,
  columns: [
    column("ready", [ticket("DEMO-2", { time_box_ms: null, run: null })]),
    column("in_flight", [ticket("DEMO-3", { time_box_ms: 25 * MINUTE, run: 3 })]),
  ],
};

const servedTicket = (await Bun.file(new URL("ticket.json", SERVE)).json()) as TicketDetail;
const servedRun = (await Bun.file(new URL("run-detail.json", SERVE)).json()) as RunDetail;
const judged = servedRun.criteria[0]!;
const SUMMARY = "The board query reads every ticket on each poll. Cache it for one poll interval.";
const CRITERIA = ["Two polls inside the interval read the store once.", "A ticket write clears the cache."];
const demo3: TicketDetail = {
  ...servedTicket,
  ticket: "DEMO-3",
  run: 3,
  body: `# DEMO-3 title

## Summary

${SUMMARY}

## What / Why / How

**What:** a cache.
`,
  acceptance_criteria: CRITERIA, criteria: CRITERIA.map((text, index) => ({ id: `C${index + 1}`, text })),
};
const standing = (n: number, status: RunCriterion["status"]): RunCriterion => ({ ...judged, id: `C${n}`, n, text: CRITERIA[n - 1]!, status, run: 3 });

/** DEMO serves the board above with DEMO-3's run 3 working; WRITER has no board.
 *  `/tickets/DEMO-3` answers `ticket` (404 when null) and `/runs/3` carries `criteria`. */
function boardFetch(ticket: TicketDetail | null = demo3, criteria: RunCriterion[] = []): Fetch {
  const polls = fleet({ items: [], runs: [{ ...run(3, "DEMO-3"), phase: "working", round: 0 }] }, { items: [] });
  return async (url) => {
    if (url === `${DEMO}/board`) return Response.json(board);
    if (url === `${DEMO}/tickets/DEMO-3`) return ticket == null ? new Response("not found", { status: 404 }) : Response.json(ticket);
    if (url === `${DEMO}/runs/3`) return Response.json({ ...servedRun, run: { ...servedRun.run, id: 3, ticket: "DEMO-3" }, criteria });
    if (url.endsWith("/board")) return new Response("not found", { status: 404 });
    return polls(url);
  };
}

async function mount(hash: string, fetch: Fetch = boardFetch()) {
  window.location.hash = hash;
  const fake = fakeDeps(fetch);
  fake.clock.now = NOW;
  render(
    <QueryClientProvider client={consoleQueryClient()}>
      <ConsoleApp base={DEMO} pollDeps={fake.deps} />
    </QueryClientProvider>,
  );
  for (let round = 0; round < 4; round += 1) await act(settle);
}

const cardLink = (key: string) => document.getElementById(`card-demo-${key}`)!;
const peek = () => screen.queryByRole("dialog");
const fact = (label: string) => {
  const term = within(peek()!).getByText(label, { selector: "dt" });
  return term.nextElementSibling as HTMLElement;
};

const happyDOM = (window as unknown as { happyDOM: { setURL: (url: string) => void } }).happyDOM;

beforeAll(() => happyDOM.setURL(`${DEMO}/`));
afterAll(() => happyDOM.setURL("about:blank"));
afterEach(() => {
  cleanup();
  window.location.hash = "";
  sessionStorage.clear();
  localStorage.clear();
});

test("a card's click opens its peek with key, icon-only Expand and Close, title heading, column word and facts, and another card's click swaps it in place", async () => {
  await mount("#/tickets");
  expect(cardLink("DEMO-3").getAttribute("aria-haspopup")).toBe("dialog");
  await act(async () => void fireEvent.click(cardLink("DEMO-3")));

  const dialog = screen.getByRole("dialog", { name: "DEMO-3 title" });
  expect(dialog.getAttribute("aria-modal")).not.toBe("true");
  expect(dialog.querySelector("[data-peek-key]")!.textContent).toBe("DEMO-3");
  const expand = within(dialog).getByRole("link", { name: "Expand to the full ticket page" });
  const close = within(dialog).getByRole("button", { name: "Close preview" });
  expect(expand.getAttribute("href")).toEndWith("#/tickets/demo/DEMO-3");
  for (const control of [expand, close]) {
    expect(control.textContent).toBe("");
    expect(control.querySelector("svg")).not.toBeNull();
  }
  expect(document.activeElement).toBe(close);
  expect(within(dialog).getByRole("heading", { name: "DEMO-3 title" })).toBeTruthy();
  expect(dialog.querySelector("[data-peek-column]")!.textContent).toBe("In flight");
  expect(fact("Project").textContent).toBe("demo");
  expect(fact("Time box").textContent).toBe("25m");
  expect(within(fact("Run")).getByText("run 3")).toBeTruthy();
  expect(fact("Run").querySelector("[data-peek-run-state]")!.textContent).toBe("implementing");
  expect(cardLink("DEMO-3").hasAttribute("data-open")).toBe(true);

  await act(async () => cardLink("DEMO-2").focus());
  expect(document.activeElement === cardLink("DEMO-2")).toBe(true);
  await act(async () => void fireEvent.click(cardLink("DEMO-2")));
  expect(screen.getAllByRole("dialog")).toHaveLength(1);
  expect(document.activeElement === within(screen.getByRole("dialog", { name: "DEMO-2 title" })).getByRole("button", { name: "Close preview" })).toBe(true);
  expect(fact("Run").textContent).toBe("none yet");
  expect(fact("Time box").textContent).toBe("none");
  expect(cardLink("DEMO-2").hasAttribute("data-open")).toBe(true);
  expect(cardLink("DEMO-3").hasAttribute("data-open")).toBe(false);
});

const marks = () => within(peek()!).getAllByRole("img").filter((mark) => mark.hasAttribute("data-standing"));
const metCount = () => peek()!.querySelector("[data-met-count]")!.textContent;

test("the peek shows the ticket's summary clamped to four lines and each criterion marked by its run's latest standing", async () => {
  await mount("#/tickets", boardFetch(demo3, [standing(1, "met"), standing(2, "unwitnessed")]));
  await act(async () => void fireEvent.click(cardLink("DEMO-3")));
  for (let round = 0; round < 3; round += 1) await act(settle);

  const summary = within(peek()!).getByText(SUMMARY);
  expect(summary.classList.contains("line-clamp-4")).toBe(true);
  expect(within(peek()!).getByText("Summary")).toBeTruthy();
  expect(within(peek()!).getByText("Acceptance criteria", { exact: false })).toBeTruthy();
  expect(metCount()).toBe("1 of 2 met");
  expect(marks().map((mark) => mark.getAttribute("aria-label"))).toEqual(["met", "not yet witnessed"]);
  expect(within(peek()!).getAllByRole("listitem").map((row) => row.textContent)).toEqual(CRITERIA.map((text, index) => `C${index + 1}${text}`));
});

test("a run with no recorded standings marks every criterion not yet witnessed", async () => {
  await mount("#/tickets", boardFetch(demo3, []));
  await act(async () => void fireEvent.click(cardLink("DEMO-3")));
  for (let round = 0; round < 3; round += 1) await act(settle);

  expect(metCount()).toBe("0 of 2 met");
  expect(marks().map((mark) => mark.getAttribute("aria-label"))).toEqual(["not yet witnessed", "not yet witnessed"]);
});

test("a ticket the daemon has not mirrored says so in one sans line and shows no criteria", async () => {
  await mount("#/tickets", boardFetch(null));
  await act(async () => void fireEvent.click(cardLink("DEMO-3")));
  for (let round = 0; round < 3; round += 1) await act(settle);

  const notice = within(peek()!).getByText("This host has not mirrored DEMO-3.");
  expect(notice.tagName).toBe("P");
  expect(notice.className).not.toContain("font-mono");
  expect(within(peek()!).queryByText("Acceptance criteria", { exact: false })).toBeNull();
  expect(marks()).toHaveLength(0);
});

const HOUR = 60 * MINUTE;
const DAY = 24 * HOUR;
const factLabels = () => [...peek()!.querySelectorAll("dl > dt")].map((term) => term.textContent);
const withRevisions = (...revisions: [number, number][]): TicketDetail => ({
  ...demo3,
  revisions: revisions.map(([revision, at]) => ({ revision, at, author: "maintainer" })),
});
async function openRevisions(...revisions: [number, number][]) {
  await mount("#/tickets", boardFetch(withRevisions(...revisions)));
  await press(cardLink("DEMO-3"));
}

test("a ticket with one revision shows Filed after Project with short date and age in number style, and no Updated fact", async () => {
  await openRevisions([1, NOW - 21 * DAY]);

  expect(factLabels()).toEqual(["Project", "Filed", "Time box", "Run"]);
  const filed = fact("Filed");
  expect(filed.textContent).toBe("Sep 24 · 21d ago");
  expect(filed.querySelector(".font-mono.tabular-nums")?.textContent).toBe("Sep 24 · 21d ago");
});

test("a ticket with three revisions shows Filed from the first and Updated from the third", async () => {
  await openRevisions([3, NOW - 3 * HOUR], [2, NOW - 5 * DAY], [1, NOW - 21 * DAY]);

  expect(factLabels()).toEqual(["Project", "Filed", "Updated", "Time box", "Run"]);
  expect(fact("Filed").textContent).toBe("Sep 24 · 21d ago");
  expect(fact("Updated").textContent).toBe("Oct 15 · 3h ago");
  expect(fact("Updated").querySelector(".font-mono.tabular-nums")?.textContent).toBe("Oct 15 · 3h ago");
});

test("a revision from a previous year includes the year in its short date", async () => {
  await openRevisions([2, NOW - 5 * DAY], [1, new Date(2025, 10, 12, 10, 0).getTime()]);

  expect(fact("Filed").textContent).toBe("Nov 12, 2025 · 337d ago");
  expect(fact("Updated").textContent).toBe("Oct 10 · 5d ago");
});

test("neither Filed nor Updated shows while the ticket detail is still loading, and both appear once it lands", async () => {
  const pending = Promise.withResolvers<Response>();
  const baseFetch = boardFetch(demo3);

  await mount("#/tickets", (url, init) => (url === `${DEMO}/tickets/DEMO-3` ? pending.promise : baseFetch(url, init)));
  await press(cardLink("DEMO-3"));

  expect(factLabels()).toEqual(["Project", "Time box", "Run"]);

  pending.resolve(Response.json(withRevisions([2, NOW - 2 * DAY], [1, NOW - 10 * DAY])));
  for (let round = 0; round < 3; round += 1) await act(settle);

  expect(factLabels()).toEqual(["Project", "Filed", "Updated", "Time box", "Run"]);
  expect(fact("Filed").textContent).toBe("Oct 5 · 10d ago");
  expect(fact("Updated").textContent).toBe("Oct 13 · 2d ago");
});

test("Esc or Close preview shuts the peek and puts focus back on the card that opened it", async () => {
  await mount("#/tickets");
  const card = cardLink("DEMO-2");
  const own = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "scrollIntoView");
  const scroll = spyOn(HTMLElement.prototype, "scrollIntoView").mockImplementation(() => {});
  const collapseAll = () => {
    const toggle = screen.getByRole("button", { name: "Collapse all lanes" });
    toggle.focus();
    fireEvent.click(toggle);
  };
  try {
    const check = async (cases: { before?: () => void; hidden?: boolean; close: () => void }[]) => {
      for (const { before, hidden, close } of cases) {
        await act(async () => void fireEvent.click(cardLink("DEMO-2")));
        if (before != null) await act(async () => before());
        const opener = cardLink("DEMO-2");
        expect(peek()).not.toBeNull();
        expect(opener.closest("[hidden]") != null).toBe(hidden ?? false);
        scroll.mockClear();
        await act(async () => close());
        expect(peek()).toBeNull();
        expect(opener.closest("[hidden]")).toBeNull();
        expect(document.activeElement).toBe(opener);
        expect(scroll.mock.contexts).toHaveLength(1);
        expect(scroll.mock.contexts[0]).toBe(opener);
        expect(scroll.mock.calls).toEqual([[{ block: "nearest", inline: "nearest" }]]);
      }
    };
    await check([
      { close: () => void fireEvent.keyDown(document.activeElement!, { key: "Escape" }) },
      { before: () => cardLink("DEMO-3").focus(), close: () => void fireEvent.keyDown(document.activeElement!, { key: "Escape" }) },
      { before: () => { card.focus(); fireEvent.click(card); }, close: () => void fireEvent.keyDown(document.activeElement!, { key: "Escape" }) },
      { close: () => void fireEvent.click(screen.getByRole("button", { name: "Close preview" })) },
      { before: () => card.focus(), close: () => void fireEvent.click(screen.getByRole("button", { name: "Close preview" })) },
    ]);

    await act(async () => void fireEvent.click(within(screen.getByRole("group", { name: "Group by" })).getByRole("button", { name: "Project" })));
    await check([
      { before: collapseAll, hidden: true, close: () => void fireEvent.keyDown(document.activeElement!, { key: "Escape" }) },
      { before: collapseAll, hidden: true, close: () => void fireEvent.click(screen.getByRole("button", { name: "Close preview" })) },
    ]);
  } finally {
    scroll.mockRestore();
    if (own == null) delete (HTMLElement.prototype as Partial<HTMLElement>).scrollIntoView;
  }
});

test("Esc another handler already took leaves the peek open, inside the peek or on the board", async () => {
  await mount("#/tickets");
  await act(async () => void fireEvent.click(cardLink("DEMO-2")));
  const taken = (event: Event) => event.preventDefault();
  document.activeElement!.addEventListener("keydown", taken);
  await act(async () => void fireEvent.keyDown(document.activeElement!, { key: "Escape" }));
  expect(peek() !== null).toBe(true);

  const search = screen.getByRole<HTMLInputElement>("searchbox", { name: "Search tickets" });
  await act(async () => search.focus());
  await act(async () => void fireEvent.change(search, { target: { value: "DEMO-2" } }));
  expect(document.activeElement === search && search.value === "DEMO-2").toBe(true);
  await act(async () => void fireEvent.keyDown(search, { key: "Escape" }));
  await act(settle);
  expect(search.value).toBe("");
  expect(peek() !== null).toBe(true);
  expect(document.activeElement === search).toBe(true);
});

test("a Ctrl click on a card opens no peek and leaves the click's default to the browser", async () => {
  await mount("#/tickets");
  let notPrevented = false;
  await act(async () => {
    notPrevented = fireEvent.click(cardLink("DEMO-3"), { ctrlKey: true });
  });
  expect(notPrevented).toBe(true);
  expect(peek()).toBeNull();
});

const working = (await Bun.file(new URL("status.json", SERVE)).json()) as Status;
const servedPark = ((await Bun.file(new URL("attention.json", SERVE)).json()) as Attention).items[0]!;
const mergeReady = await Bun.file(new URL("run-merge-ready.json", SERVE)).json();
const readyPark = { ...servedPark, ticket: "DEMO-9", run: 9, pr: { ...(servedPark.pr as object), number: 42 } } as Attention["items"][number];

const needsBoard: Board = {
  ...pinned,
  columns: [
    column("in_flight", [ticket("DEMO-3", { run: 3 }), ticket("DEMO-9", { run: 9 })]),
    column("blocked_on_operator", [ticket("DEMO-11", { run: 12 })]),
  ],
};

/** DEMO with actions on, DEMO-11's two failed attempts and DEMO-9's ready park
 *  as its Needs you entries, and DEMO-3 in flight; `answer` answers each action post. */
function needsFetch(answer: Fetch): Fetch {
  const polls = peersFetch(DEMO, {
    [DEMO]: {
      status: { ...working, actions: true, now: NOW, project: "/srv/dev/demo", runs: [{ ...run(3, "DEMO-3"), phase: "working", round: 0 }], queued: [] },
      attention: { level: "attention", now: NOW, project: "/srv/dev/demo", items: [...failed, readyPark] },
    },
  });
  return async (url, init) => {
    if (url.startsWith(`${DEMO}/actions/`)) return answer(url, init);
    if (url === `${DEMO}/board`) return Response.json(needsBoard);
    if (url === `${DEMO}/runs/9/merge`) return Response.json({ ...mergeReady, run: 9, ticket: "DEMO-9", ready: true });
    return polls(url);
  };
}

const toast = () => document.querySelector("[data-toast]")?.textContent ?? "";
const askBox = () => peek()!.querySelector<HTMLElement>("[data-peek-ask]");

async function press(button: HTMLElement) {
  await act(async () => void fireEvent.click(button));
  for (let round = 0; round < 3; round += 1) await act(settle);
}

async function peekAt(key: string, answer: Fetch) {
  await mount("#/tickets", needsFetch(answer));
  await press(cardLink(key));
}

test("a failed ticket's peek asks first under a Needs you heading with one Requeue button, no More and no Open run", async () => {
  await peekAt("DEMO-11", fakeFetch({ ok: true, detail: "requeued" }).fetchImpl);
  const box = askBox()!;
  expect(within(box).getByRole("heading", { name: "Needs you" })).toBeTruthy();
  expect(within(box).getByText("Verify command failed")).toBeTruthy();
  expect(within(box).getAllByRole("button").map((button) => button.textContent)).toEqual(["Requeue"]);
  expect(within(box).queryByRole("link", { name: "Open run" })).toBeNull();
});

test("a taken Requeue posts the ticket once, swaps the box for the toast's sentence and keeps it across a card swap", async () => {
  const action = fakeFetch({ ok: true, detail: "requeued" });
  await peekAt("DEMO-11", action.fetchImpl);
  await press(within(askBox()!).getByRole("button", { name: "Requeue" }));
  await press(within(within(askBox()!).getByRole("group", { name: "Requeue DEMO-11" })).getByRole("button", { name: "Requeue" }));

  expect(action.seen.map((seen) => [seen.url, seen.method, seen.body])).toEqual([[`${DEMO}/actions/requeue`, "POST", { ticket: "DEMO-11" }]]);
  expect(askBox()).toBeNull();
  expect(peek()!.querySelector("[data-peek-acted]")!.textContent).toBe("Requeued DEMO-11.");
  expect(toast()).toBe("Requeued DEMO-11.");

  await act(async () => void fireEvent.click(cardLink("DEMO-3")));
  expect(document.activeElement).toBe(within(peek()!).getByRole("button", { name: "Close preview" }));
  await act(async () => void fireEvent.click(cardLink("DEMO-11")));
  expect(askBox()).toBeNull();
  expect(peek()!.querySelector("[data-peek-acted]")!.textContent).toBe("Requeued DEMO-11.");
});

test("a refused Requeue keeps the box and its form, shows the daemon's detail and enables Requeue again", async () => {
  await peekAt("DEMO-11", fakeFetch({ ok: false, detail: "ticket DEMO-11 has a live run" }).fetchImpl);
  await press(within(askBox()!).getByRole("button", { name: "Requeue" }));
  await press(within(within(askBox()!).getByRole("group", { name: "Requeue DEMO-11" })).getByRole("button", { name: "Requeue" }));

  const box = askBox()!;
  const form = within(box).getByRole("group", { name: "Requeue DEMO-11" });
  expect(within(form).getByText("ticket DEMO-11 has a live run")).toBeTruthy();
  expect((within(form).getByRole("button", { name: "Requeue" }) as HTMLButtonElement).disabled).toBe(false);
  expect(peek()!.querySelector("[data-peek-acted]")).toBeNull();
  expect(toast()).toBe("");
});

test("a ready park's Merge opens the focus card's merge dialog, and an in-flight ticket's peek has no box", async () => {
  await peekAt("DEMO-9", fakeFetch({ ok: true, detail: "approved" }).fetchImpl);
  await press(within(askBox()!).getByRole("button", { name: "Merge" }));
  expect(screen.getByRole("alertdialog", { name: "Merge PR #42?" })).toBeTruthy();

  await act(async () => void fireEvent.click(screen.getByRole("button", { name: "Cancel" })));
  await act(async () => void fireEvent.click(cardLink("DEMO-3")));
  expect(screen.getByRole("dialog", { name: "DEMO-3 title" }).querySelector("[data-peek-ask]")).toBeNull();
});

test("Esc on the peek's merge dialog shuts the dialog alone and puts focus back on Merge", async () => {
  await peekAt("DEMO-9", fakeFetch({ ok: true, detail: "approved" }).fetchImpl);
  await press(within(askBox()!).getByRole("button", { name: "Merge" }));
  await act(async () => void fireEvent.keyDown(document.activeElement!, { key: "Escape" }));

  expect(screen.queryByRole("alertdialog", { name: "Merge PR #42?" })).toBeNull();
  expect(screen.getByRole("dialog", { name: "DEMO-9 title" })).toBeTruthy();
  expect(document.activeElement).toBe(within(askBox()!).getByRole("button", { name: "Merge" }));
});

test("on Android Chrome opening a ticket peek registers no CloseWatcher, while a confirm opened from it still sees CloseWatcher", async () => {
  const host = globalThis as { CloseWatcher?: unknown };
  const hadWatcher = "CloseWatcher" in host;
  const previousWatcher = host.CloseWatcher;
  const previousUa = Object.getOwnPropertyDescriptor(navigator, "userAgent");
  const created: unknown[] = [];
  class FakeCloseWatcher extends EventTarget {
    constructor() {
      super();
      created.push(this);
    }
    destroy() {}
  }
  host.CloseWatcher = FakeCloseWatcher;
  Object.defineProperty(navigator, "userAgent", { configurable: true, value: "Mozilla/5.0 (Linux; Android 14; Pixel 7) Chrome/126.0.0.0 Mobile Safari/537.36" });
  try {
    await peekAt("DEMO-9", fakeFetch({ ok: true, detail: "approved" }).fetchImpl);
    expect(peek()).not.toBeNull();
    expect(created).toHaveLength(0);
    expect(host.CloseWatcher).toBe(FakeCloseWatcher);

    await press(within(askBox()!).getByRole("button", { name: "Merge" }));
    expect(screen.getByRole("alertdialog", { name: "Merge PR #42?" })).toBeTruthy();
    expect(created).toHaveLength(1);
  } finally {
    if (hadWatcher) host.CloseWatcher = previousWatcher;
    else delete host.CloseWatcher;
    if (previousUa) Object.defineProperty(navigator, "userAgent", previousUa);
    else delete (navigator as { userAgent?: string }).userAgent;
  }
});
