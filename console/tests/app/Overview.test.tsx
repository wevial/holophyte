import { afterAll, afterEach, beforeAll, expect, test } from "bun:test";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import type { Fetch } from "../../src/lib/poll";
import { consoleQueryClient } from "../../src/app/fleet";
import { routeKey } from "../../src/app/queries";
import { ConsoleApp } from "../../src/app/router";
import type { Board, HostStatus, ShippedRow, Status } from "../../src/lib/contract.gen";
import { fakeDeps, peersFetch, settle } from "../harness";
import { blocked, ciPark, DEMO, failed, fleet, merged, MINUTE, NOW, prPark, run, SERVE, WRITER } from "./needsFleet";

async function mount(hash: string, fetchImpl: Fetch) {
  window.location.hash = hash;
  const fake = fakeDeps(fetchImpl);
  fake.clock.now = NOW;
  render(
    <QueryClientProvider client={consoleQueryClient()}>
      <ConsoleApp base={DEMO} pollDeps={fake.deps} />
    </QueryClientProvider>,
  );
  for (let round = 0; round < 4; round += 1) await act(settle);
}

const happyDOM = (window as unknown as { happyDOM: { setURL: (url: string) => void } }).happyDOM;

beforeAll(() => happyDOM.setURL(`${DEMO}/`));
afterAll(() => happyDOM.setURL("about:blank"));
afterEach(() => {
  cleanup();
  window.location.hash = "";
});

const heading = () => screen.queryByRole("heading", { level: 1 })?.textContent ?? null;
const sections = () => screen.getAllByRole("region").map((region) => region.getAttribute("aria-label"));
const classes = (element: Element | null | undefined) => element?.getAttribute("class")?.split(/\s+/) ?? [];
const threeRuns = [run(3, "DEMO-3"), run(7, "DEMO-7"), run(8, "DEMO-8")];
const figureType = ["text-[64px]", "font-[220]", "font-stretch-125%", "tracking-[-0.03em]", "leading-[0.9]"];
const needRows = () => [...screen.getByRole("region", { name: "Needs you" }).querySelectorAll<HTMLElement>("li[data-wait-row]")];

test("with three runs going and nothing waiting on the maintainer, the heading reads 3 running in the light, wide figure over Nothing needs you and no Needs you section", async () => {
  await mount("#/", fleet({ items: [], runs: threeRuns }, { items: [] }));
  expect(heading()).toBe("3 running");
  const h1 = screen.getByRole("heading", { level: 1 });
  expect(classes(within(h1).getByText("3"))).toEqual(expect.arrayContaining(figureType));
  expect(classes(within(h1).getByText("running"))).toEqual(expect.arrayContaining(["text-[22px]", "font-normal", "font-stretch-112%"]));
  expect(screen.getByText("Nothing needs you")).toBeTruthy();
  expect(screen.queryByRole("region", { name: "Needs you" })).toBeNull();
  expect(sections()).toEqual(["Running", "Waiting", "Merged"]);
});

test("with two items waiting on the maintainer, the heading reads 2 need you in the light, wide figure in --need and Needs you comes before Running", async () => {
  await mount("#/", fleet({ items: [blocked, ...failed], runs: threeRuns }, { items: [] }));
  expect(heading()).toBe("2 need you");
  const h1 = screen.getByRole("heading", { level: 1 });
  expect(classes(within(h1).getByText("2"))).toEqual(expect.arrayContaining([...figureType, "text-need"]));
  expect(screen.queryByText("Nothing needs you")).toBeNull();
  expect(sections()).toEqual(["Needs you", "Running", "Waiting", "Merged"]);
  expect(needRows()).toHaveLength(2);
});

test("the console's Archivo request covers weight 220 and width 125", async () => {
  const html = await Bun.file(new URL("../../index.html", import.meta.url)).text();
  const href = /href="(https:\/\/fonts\.googleapis\.com\/css2\?[^"]+)"/.exec(html)?.[1].replaceAll("&amp;", "&");
  const family = new URL(href!).searchParams.getAll("family").find((spec) => spec.startsWith("Archivo:"));
  const [axes, ranges] = family!.slice("Archivo:".length).split("@");
  const range = Object.fromEntries(axes.split(",").map((axis, index) => [axis, ranges.split(",")[index].split("..").map(Number)]));
  expect(range.wght[0]).toBeLessThanOrEqual(220);
  expect(range.wdth[1]).toBeGreaterThanOrEqual(125);
});

const tooltip = () => screen.queryByRole("tooltip")?.textContent ?? null;

test("the glyph counts are images labelled with the running, pull request, queued and merged today counts", async () => {
  const merges = Array.from({ length: 25 }, (_, index) => merged(100 + index, `DEMO-${100 + index}`, NOW - (index + 1) * 10 * MINUTE));
  await mount("#/", fleet({ items: [ciPark], runs: threeRuns, shipped: merges }, { items: [prPark] }));
  for (const name of ["3 running", "2 waiting on a pull request", "0 queued", "25 merged today"]) {
    const glyph = screen.getByRole("img", { name });
    expect([glyph.getAttribute("title"), glyph.getAttribute("aria-describedby"), glyph.getAttribute("tabindex")]).toEqual([null, null, null]);
    expect(tooltip()).toBeNull();

    await act(async () => void fireEvent.pointerEnter(glyph, { pointerType: "mouse" }));
    await act(() => new Promise((resolve) => setTimeout(resolve, 200)));
    expect(screen.getByRole("tooltip").textContent).toBe(name);

    await act(async () => void fireEvent.pointerLeave(glyph, { pointerType: "mouse", clientX: 900, clientY: 900 }));
    await act(settle);
    expect(tooltip()).toBeNull();
  }
  expect(within(screen.getByRole("region", { name: "Waiting" })).getAllByRole("listitem")).toHaveLength(2);
});

test("Merged's project dot and Today's log link show their hints as tooltips without describing, while a PR link's merge sha describes it", async () => {
  const sha = "5acc138e0c2b4d7f9a1e6b3c8d0f2a4e6c8b0d1f";
  const withSha = { ...merged(11, "DEMO-11", NOW - 10 * MINUTE), pr_url: "https://github.com/example/demo/pull/11", merge_sha: sha };
  const withoutSha = { ...merged(12, "DEMO-12", NOW - 20 * MINUTE), pr_url: "https://github.com/example/demo/pull/12", merge_sha: null };
  await mount("#/", fleet({ items: [], shipped: [withSha, withoutSha] }, { items: [] }));

  const [first, second] = within(screen.getByRole("region", { name: "Merged" })).getAllByRole("listitem");

  const dot = within(first!).getByRole("img", { name: "demo" });
  expect([dot.getAttribute("title"), dot.getAttribute("aria-describedby"), dot.getAttribute("tabindex")]).toEqual([null, null, null]);
  await act(async () => void fireEvent.pointerEnter(dot, { pointerType: "mouse" }));
  await act(() => new Promise((resolve) => setTimeout(resolve, 200)));
  expect(screen.getByRole("tooltip").textContent).toBe("demo");
  await act(async () => void fireEvent.pointerLeave(dot, { pointerType: "mouse", clientX: 900, clientY: 900 }));
  await act(settle);
  expect(tooltip()).toBeNull();

  const pr = within(first!).getByRole("link", { name: "#11" });
  expect(pr.getAttribute("title")).toBeNull();
  const describedBy = pr.getAttribute("aria-describedby");
  expect(describedBy).toBeTruthy();
  expect(document.getElementById(describedBy!)?.textContent).toBe(sha);
  await act(async () => {
    fireEvent.keyDown(document.body, { key: "Tab" });
    pr.focus();
  });
  expect(screen.getByRole("tooltip").textContent).toBe(sha);
  await act(async () => pr.blur());
  expect(tooltip()).toBeNull();

  const plainPr = within(second!).getByRole("link", { name: "#12" });
  expect([plainPr.getAttribute("title"), plainPr.getAttribute("aria-describedby")]).toEqual([null, null]);
  await act(async () => {
    fireEvent.keyDown(document.body, { key: "Tab" });
    plainPr.focus();
  });
  expect(tooltip()).toBeNull();
  await act(async () => plainPr.blur());

  const filterLog = screen.getByRole("link", { name: "Filter Today's log" });
  expect([filterLog.getAttribute("title"), filterLog.getAttribute("aria-describedby")]).toEqual([null, null]);
  await act(async () => {
    fireEvent.keyDown(document.body, { key: "Tab" });
    filterLog.focus();
  });
  expect(screen.getByRole("tooltip").textContent).toBe("Filter Today's log");
  await act(async () => filterLog.blur());
  expect(tooltip()).toBeNull();
});

test("a merge from a peer whose status failed keeps its project dot without opening an empty tooltip", async () => {
  const peerMerge = merged(13, "WRITER-13", NOW - 10 * MINUTE);
  const base = fleet({ items: [] }, { items: [], shipped: [peerMerge] });
  await mount("#/", async (url, init) => (url === `${WRITER}/status` ? new Response("unavailable", { status: 503 }) : base(url, init)));

  const row = within(screen.getByRole("region", { name: "Merged" })).getByRole("listitem");
  const dot = within(row).getByRole("img", { name: "" });
  expect([dot.getAttribute("title"), dot.getAttribute("aria-describedby"), dot.getAttribute("tabindex")]).toEqual([null, null, null]);

  await act(async () => void fireEvent.pointerEnter(dot, { pointerType: "mouse" }));
  await act(() => new Promise((resolve) => setTimeout(resolve, 200)));
  expect(tooltip()).toBeNull();
});

test("with five merges today, Merged lists the three newest and a 2 more link to Runs filtered to merged runs started today", async () => {
  const merges = [
    merged(11, "DEMO-11", NOW - 50 * MINUTE),
    merged(14, "DEMO-14", NOW - 20 * MINUTE),
    merged(12, "DEMO-12", NOW - 40 * MINUTE),
    merged(15, "DEMO-15", NOW - 10 * MINUTE),
    merged(13, "DEMO-13", NOW - 30 * MINUTE),
  ];
  await mount("#/", fleet({ items: [], shipped: merges }, { items: [] }));
  const done = screen.getByRole("region", { name: "Merged" });
  expect([...done.querySelectorAll("li[data-merge]")].map((row) => row.getAttribute("data-merge"))).toEqual(["DEMO-15", "DEMO-14", "DEMO-13"]);
  const more = within(done).getByRole("link", { name: "2 more" });
  await act(async () => {
    fireEvent.click(more);
  });
  for (let round = 0; round < 4; round += 1) await act(settle);
  expect(window.location.hash).toBe("#/runs?state=merged&range=today");
  expect(screen.getByRole("heading", { level: 1, name: "Runs" })).toBeTruthy();
});

test("on a picked project, the more link counts that project's merges and keeps the scope on Runs", async () => {
  const merges = (prefix: string, count: number) => Array.from({ length: count }, (_, index) => merged(20 + index, `${prefix}-${20 + index}`, NOW - (index + 1) * 10 * MINUTE));
  await mount("#/?project=demo", fleet({ items: [], shipped: merges("DEMO", 5) }, { items: [], shipped: merges("WRITER", 4) }));
  const more = within(screen.getByRole("region", { name: "Merged" })).getByRole("link", { name: "2 more" });
  await act(async () => {
    fireEvent.click(more);
  });
  for (let round = 0; round < 4; round += 1) await act(settle);
  expect(Object.fromEntries(new URLSearchParams(window.location.hash.split("?")[1]))).toEqual({ project: "demo", state: "merged", range: "today" });
});

test("with two Needs you rows and the first opened, only the opened row carries the need tint", async () => {
  await mount("#/", fleet({ items: [blocked, ...failed] }, { items: [] }));
  const tint = ["bg-(image:--need-tint)", "shadow-[inset_0_0_0_1px_var(--need-edge)]"];
  const tinted = (row: HTMLElement) => row.hasAttribute("data-open") && tint.every((name) => classes(row).includes(`data-open:${name}`));
  expect(needRows().map(tinted)).toEqual([true, false]);
  const tintClasses = [...document.querySelectorAll("[class]")].flatMap((element) => classes(element).filter((name) => /need-(tint|edge)/.test(name)).map((name) => [element, name] as const));
  for (const [element, name] of tintClasses) {
    expect(needRows()).toContain(element as HTMLElement);
    expect(name).toStartWith("data-open:");
  }
  fireEvent.click(within(needRows()[1]!).getAllByRole("button")[0]!);
  expect(needRows().map(tinted)).toEqual([false, true]);
});

test("a ready pull request is a Waiting row, not a Needs you item, and a thread or question park is a Needs you item, not a Waiting row", async () => {
  const waitingKeys = () => [...screen.getByRole("region", { name: "Waiting" }).querySelectorAll("[data-pr-row]")].map((row) => row.textContent!.match(/[A-Z]+-\d+/)![0]);
  await mount("#/", fleet({ items: [] }, { items: [prPark] }));
  expect(heading()).toBe("0 running");
  expect(waitingKeys()).toEqual(["WRITER-9"]);
  cleanup();

  const thread = { ...blocked, ticket: "DEMO-5", run: 5, park_kind: "thread", pr_url: "https://github.com/example/demo/pull/55" };
  await mount("#/", fleet({ items: [blocked, thread] }, { items: [] }));
  expect(heading()).toBe("2 need you");
  expect(needRows().map((row) => row.getAttribute("data-wait-row")).sort()).toEqual(["DEMO-4", "DEMO-5"]);
  expect(screen.getByRole("region", { name: "Waiting" }).querySelectorAll("[data-pr-row]")).toHaveLength(0);
});

test("a picked project scopes the heading and the glyph counts", async () => {
  const busy = fleet({ items: [blocked, ciPark], runs: [run(3, "DEMO-3")] }, { items: [prPark], runs: [run(9, "WRITER-9")] });
  await mount("#/", busy);
  expect(screen.getByRole("img", { name: "2 running" })).toBeTruthy();
  expect(screen.getByRole("img", { name: "2 waiting on a pull request" })).toBeTruthy();
  cleanup();

  await mount("#/?project=demo", busy);
  expect(heading()).toBe("1 need you");
  expect(screen.getByRole("img", { name: "1 running" })).toBeTruthy();
  expect(screen.getByRole("img", { name: "1 waiting on a pull request" })).toBeTruthy();
});

test("before any scoped host answers there is no heading and the sections stand without counts or rows", async () => {
  await mount("#/", () => new Promise<Response>(() => {}));
  expect(heading()).toBeNull();
  expect(screen.queryByText("Nothing needs you")).toBeNull();
  expect(sections()).toEqual(["Running", "Waiting", "Merged"]);
  for (const region of screen.getAllByRole("region")) {
    expect(region.querySelector("[data-count]")).toBeNull();
    expect(region.querySelector("li")).toBeNull();
  }
});

const working = (await Bun.file(new URL("status.json", SERVE)).json()) as Status;
const hostFixture = (await Bun.file(new URL("host-status.json", SERVE)).json()) as HostStatus;
const boardFixture = (await Bun.file(new URL("board.json", SERVE)).json()) as Board;
const LOTUS = "http://runner-host:7710";
const WEDNESDAY = new Date(2026, 9, 14, 15, 0).getTime();
const on = (date: number, hour: number, minute = 0) => new Date(2026, 9, date, hour, minute).getTime();

/** holophyte on DEMO, croton on WRITER and lotuspod on LOTUS, each paging
 *  its `/shipped` merges from `pages`; every `/shipped` url asked is kept. */
function weekFleet(pages: Record<string, ShippedRow[][]>, asked: string[] = []): Fetch {
  const projects: Record<string, string> = { [DEMO]: "/srv/dev/holophyte", [WRITER]: "/srv/dev/croton", [LOTUS]: "/srv/dev/lotuspod" };
  const polls = peersFetch(DEMO, Object.fromEntries(Object.entries(projects).map(([base, project]) => [base, {
    status: { ...working, project, runs: [], queued: [] },
    attention: { level: "none", now: WEDNESDAY, project, items: [] },
  }])));
  return async (url) => {
    const base = Object.keys(projects).find((candidate) => url.startsWith(`${candidate}/shipped?`));
    if (base == null) return polls(url);
    asked.push(url);
    const own = pages[base] ?? [[]];
    const before = new URL(url).searchParams.get("before");
    const at = before == null ? 0 : own.findIndex((page) => String(page.at(-1)?.id) === before) + 1;
    const page = own[at] ?? [];
    return Response.json({ rows: page, next_before: at < own.length - 1 ? page.at(-1)!.id : null, limit: 200 });
  };
}

const mergesOn = (first: number, ticket: string, count: number, endedMs: number) =>
  Array.from({ length: count }, (_, index) => merged(first + index, `${ticket}-${first + index}`, endedMs - index * MINUTE));

async function mountWeek(hash: string, fetchImpl: Fetch, now = WEDNESDAY) {
  window.location.hash = hash;
  const fake = fakeDeps(fetchImpl);
  fake.clock.now = now;
  const queries = consoleQueryClient();
  render(
    <QueryClientProvider client={queries}>
      <ConsoleApp base={DEMO} pollDeps={fake.deps} />
    </QueryClientProvider>,
  );
  for (let round = 0; round < 6; round += 1) await act(settle);
  return queries;
}

const weekTotal = () => within(screen.getByRole("heading", { name: "This week" }).parentElement!).getByText(/merged$/).textContent;
const dayButton = (day: string) => screen.getByRole("button", { name: new RegExp(`^${day}, `) });
const barOf = (day: string) => dayButton(day).querySelector<HTMLElement>("[data-bar]");
const segmentsOf = (day: string) => [...barOf(day)!.querySelectorAll<HTMLElement>("[data-segment]")].map((segment) => [segment.getAttribute("data-segment"), segment.style.flexGrow, segment.style.background]);

test("This week scales each day's bar to the busiest day, stacks it by project in each project's colour and totals the week", async () => {
  const wednesday = [...mergesOn(10, "HOLO", 6, on(14, 11)), ...mergesOn(30, "HOLO", 2, on(12, 10))];
  await mountWeek("#/", weekFleet({ [DEMO]: [wednesday], [WRITER]: [mergesOn(50, "CROTON", 2, on(14, 9))] }));
  expect(barOf("Wednesday")!.style.height).toBe("64px");
  expect(segmentsOf("Wednesday")).toEqual([["holophyte", "6", "var(--p-violet)"], ["croton", "2", "var(--p-teal)"]]);
  expect(barOf("Monday")!.style.height).toBe("16px");
  expect(segmentsOf("Monday")).toEqual([["holophyte", "2", "var(--p-violet)"]]);
  expect(weekTotal()).toBe("10 merged");
});

test("a day far below the busiest keeps its share of the height, its segments sharing it from no base and clipped to it", async () => {
  const busy = { [DEMO]: [[...mergesOn(10, "HOLO", 100, on(13, 20)), merged(5, "HOLO-5", on(12, 11))]], [WRITER]: [[merged(6, "CROTON-6", on(12, 10))]], [LOTUS]: [[merged(7, "LOTUS-7", on(12, 9))]] };
  await mountWeek("#/", weekFleet(busy));
  expect(barOf("Monday")!.style.height).toBe("1.92px");
  expect(barOf("Monday")!.style.overflow).toBe("hidden");
  const segments = [...barOf("Monday")!.querySelectorAll<HTMLElement>("[data-segment]")];
  expect(segments.map((segment) => [segment.getAttribute("data-segment"), segment.style.flexBasis, segment.style.minHeight])).toEqual([["holophyte", "0px", ""], ["croton", "0px", ""], ["lotuspod", "0px", ""]]);
});

test("This week starts at local Monday's midnight: a Sunday 23:30 merge on the next page is left out and no later page is asked", async () => {
  const asked: string[] = [];
  const monday = merged(21, "HOLO-21", on(12, 0, 30));
  const sunday = merged(20, "HOLO-20", on(11, 23, 30));
  const older = merged(19, "HOLO-19", on(10, 12));
  await mountWeek("#/", weekFleet({ [DEMO]: [[monday], [sunday], [older]] }, asked));
  expect(weekTotal()).toBe("1 merged");
  expect(dayButton("Monday").getAttribute("aria-label")).toBe("Monday, 1 merged: holophyte 1");
  expect(asked.filter((url) => url.startsWith(`${DEMO}/shipped?limit=200`))).toEqual([`${DEMO}/shipped?limit=200`, `${DEMO}/shipped?limit=200&before=21`]);
});

test("on a Wednesday, Thursday to Sunday draw a stub and no bar, and only Wednesday's letter is in --ink at weight 600", async () => {
  await mountWeek("#/", weekFleet({ [DEMO]: [mergesOn(10, "HOLO", 3, on(14, 11))] }));
  for (const day of ["Thursday", "Friday", "Saturday", "Sunday"]) {
    expect(barOf(day)).toBeNull();
    expect(dayButton(day).querySelector("[data-stub]")).not.toBeNull();
  }
  const bold = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"].filter((day) => {
    const letter = classes(dayButton(day).querySelector("[data-day-letter]"));
    return letter.includes("text-ink") && letter.includes("font-semibold");
  });
  expect(bold).toEqual(["Wednesday"]);
});

test("each day's button names its merges by project, its card shows while hovered or focused, and a picked project counts its own alone", async () => {
  const tuesday = { [DEMO]: [mergesOn(10, "HOLO", 18, on(13, 18))], [WRITER]: [mergesOn(40, "CROTON", 9, on(13, 17))], [LOTUS]: [mergesOn(60, "LOTUS", 4, on(13, 16))] };
  await mountWeek("#/", weekFleet(tuesday));
  const button = screen.getByRole("button", { name: "Tuesday, 31 merged: holophyte 18, croton 9, lotuspod 4" });
  expect(button.textContent).not.toContain("croton");
  fireEvent.mouseEnter(button);
  expect(button.textContent).toContain("Tuesday 31 merged");
  expect(button.textContent).toContain("holophyte18croton9lotuspod4");

  fireEvent.focus(button);
  fireEvent.mouseLeave(button);
  expect(button.textContent).toContain("Tuesday 31 merged");
  fireEvent.blur(button);
  expect(button.textContent).not.toContain("croton");
  cleanup();

  await mountWeek("#/?project=croton", weekFleet(tuesday));
  expect(dayButton("Tuesday").getAttribute("aria-label")).toBe("Tuesday, 9 merged: croton 9");
  expect(weekTotal()).toBe("9 merged");
});

const column = (name: string) => document.querySelector<HTMLElement>(`[data-overview-column="${name}"]`)!;
const regionsIn = (container: HTMLElement) => within(container).queryAllByRole("region").map((region) => region.getAttribute("aria-label"));
const threeColumns = "min-[1680px]:grid-cols-[minmax(0,1.15fr)_minmax(0,1fr)_380px]";

test("the Overview's three column containers hold now, landed and the log in order, under three-column grid classes that all carry the min-[1680px] prefix", async () => {
  const merges = [merged(11, "DEMO-11", NOW - 20 * MINUTE), merged(12, "DEMO-12", NOW - 10 * MINUTE)];
  await mount("#/", fleet({ items: [ciPark], runs: threeRuns, shipped: merges }, { items: [prPark] }));
  const columns = [...document.querySelectorAll<HTMLElement>("[data-overview-column]")];
  expect(columns.map((container) => container.getAttribute("data-overview-column"))).toEqual(["now", "landed", "log"]);
  expect(regionsIn(column("now"))).toEqual(["Running", "Waiting"]);
  const landed = column("landed");
  expect(regionsIn(landed)).toEqual(["Merged"]);
  const week = within(landed).getByRole("heading", { name: "This week" });
  const mergedSection = within(landed).getByRole("region", { name: "Merged" });
  expect(week.compareDocumentPosition(mergedSection) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(within(column("log")).getByRole("complementary", { name: "Today" })).toBeTruthy();

  const grid = classes(columns[0]!.parentElement);
  expect(grid).toContain(threeColumns);
  expect(grid.filter((name) => name.includes("1.15fr"))).toEqual([threeColumns]);
});

test("below 1680px, landed dissolves so Merged stays in the first column under Waiting and This week stays in the second column above the Today log", async () => {
  await mount("#/", fleet({ items: [ciPark], runs: threeRuns, shipped: [merged(11, "DEMO-11", NOW - 20 * MINUTE)] }, { items: [prPark] }));
  const landed = column("landed");
  const log = column("log");
  const weekWrap = within(landed).getByRole("heading", { name: "This week" }).closest("[data-week]")!.parentElement!;
  const mergedWrap = within(landed).getByRole("region", { name: "Merged" }).parentElement!;
  expect([...landed.children]).toEqual([weekWrap, mergedWrap]);

  expect(classes(landed)).toEqual(expect.arrayContaining(["contents", "min-[1680px]:col-start-2", "min-[1680px]:flex", "min-[1680px]:flex-col", "min-[1680px]:gap-10"]));
  expect(classes(column("now"))).toEqual(expect.arrayContaining(["col-start-1", "row-start-1"]));
  expect(classes(mergedWrap)).toEqual(expect.arrayContaining(["col-start-1", "row-start-2", "mt-10", "min-[1680px]:mt-0"]));
  expect(classes(weekWrap)).toEqual(expect.arrayContaining(["col-start-2", "row-span-full", "min-[1200px]:sticky", "min-[1200px]:block", "min-[1680px]:static"]));
  expect(classes(weekWrap)).not.toContain("mt-10");
  expect(classes(log)).toEqual(expect.arrayContaining(["col-start-2", "row-span-full", "pt-[calc(var(--week-bars-height,0px)+2rem)]", "min-[1680px]:col-start-3", "min-[1680px]:pt-0"]));
});

test("when someone is needed, Needs you sits in the first column above Running", async () => {
  await mount("#/", fleet({ items: [blocked, ...failed], runs: threeRuns }, { items: [] }));
  expect(regionsIn(column("now"))).toEqual(["Needs you", "Running", "Waiting"]);
});

test("This week and Today's log each render once on the Overview", async () => {
  await mount("#/", fleet({ items: [], runs: threeRuns, shipped: [merged(11, "DEMO-11", NOW - 20 * MINUTE)] }, { items: [] }));
  expect(screen.getAllByRole("heading", { name: "This week" })).toHaveLength(1);
  expect(screen.getAllByRole("complementary", { name: "Today" })).toHaveLength(1);
});

test("the Overview's header opens the now column above its first section, beside landed and the log starting at the grid's first row", async () => {
  await mount("#/", fleet({ items: [blocked], runs: threeRuns }, { items: [] }));
  const now = column("now");
  const head = document.querySelector<HTMLElement>("[data-overview-head]")!;
  expect(now.contains(head)).toBe(true);
  const firstSection = within(now).getAllByRole("region")[0]!;
  expect(firstSection.getAttribute("aria-label")).toBe("Needs you");
  expect(head.compareDocumentPosition(firstSection) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  const grid = now.parentElement!;
  expect([column("landed").parentElement, column("log").parentElement]).toEqual([grid, grid]);
  expect(classes(now)).toContain("row-start-1");
  expect(classes(column("landed"))).toContain("min-[1680px]:row-start-1");
  expect(classes(column("log"))).toContain("row-span-full");
});

test("before any host answers, the first-load line opens the now column above Running", async () => {
  await mount("#/", () => new Promise<Response>(() => {}));
  const now = column("now");
  const asking = within(now).getAllByRole("status").find((line) => line.textContent?.startsWith("Asking"))!;
  const running = within(now).getByRole("region", { name: "Running" });
  expect(regionsIn(now)[0]).toBe("Running");
  expect(asking.compareDocumentPosition(running) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
});

const mergedRegion = () => screen.getByRole("region", { name: "Merged" });
const mergedRange = () => within(mergedRegion()).getByRole("group", { name: "Merged range" });
const mergedEntries = () => [...mergedRegion().querySelectorAll("li[data-merge]")].map((row) => [
  row.getAttribute("data-merge"),
  row.querySelector("time")!.textContent,
]);

async function pickMergedRange(label: "Today" | "2d" | "7d") {
  await act(async () => {
    fireEvent.click(within(mergedRange()).getByRole("button", { name: label }));
  });
  for (let round = 0; round < 4; round += 1) await act(settle);
}

test("Merged opens on Today with Today, 2d and 7d controls, widens across hosts newest first with weekday times on earlier days, and keeps the header's merged today count", async () => {
  const today = merged(30, "HOLO-30", on(14, 11, 15));
  const yesterday = merged(29, "CROTON-29", on(13, 14, 5));
  const fiveDaysAgo = merged(28, "HOLO-28", on(9, 9, 30));
  const sevenDaysAgo = merged(27, "HOLO-27", on(7, 23, 59));
  const failedYesterday = merged(26, "CROTON-26", on(13, 18, 0), "failed");
  const daemons = weekFleet({
    [DEMO]: [[today], [fiveDaysAgo, sevenDaysAgo]],
    [WRITER]: [[failedYesterday, yesterday]],
  });
  await mountWeek("#/", daemons);

  const buttons = within(mergedRange()).getAllByRole("button");
  expect(buttons.map((button) => button.textContent)).toEqual(["Today", "2d", "7d"]);
  const ranges: ["Today" | "2d" | "7d", string[], [string, string][]][] = [
    ["Today", ["true", "false", "false"], [["HOLO-30", "11:15"]]],
    ["2d", ["false", "true", "false"], [["HOLO-30", "11:15"], ["CROTON-29", "Tue 14:05"]]],
    ["7d", ["false", "false", "true"], [["HOLO-30", "11:15"], ["CROTON-29", "Tue 14:05"], ["HOLO-28", "Fri 09:30"]]],
  ];
  for (const [label, pressed, rows] of ranges) {
    if (label !== "Today") await pickMergedRange(label);
    expect(buttons.map((button) => button.getAttribute("aria-pressed"))).toEqual(pressed);
    expect(mergedEntries()).toEqual(rows);
    expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe(String(rows.length));
    expect(screen.getByRole("img", { name: "1 merged today" })).toBeTruthy();
  }

  cleanup();
  await mountWeek("#/", daemons);
  expect(within(mergedRange()).getByRole("button", { name: "Today" }).getAttribute("aria-pressed")).toBe("true");
});

test("with more than three merges in 2d or 7d, Merged lists the three newest and links N more to Runs with state merged and that preset", async () => {
  const daemons = weekFleet({
    [DEMO]: [[
      merged(40, "HOLO-40", on(14, 11, 0)),
      merged(38, "HOLO-38", on(13, 16, 0)),
      merged(36, "HOLO-36", on(13, 9, 0)),
      merged(34, "HOLO-34", on(9, 15, 0)),
      merged(32, "HOLO-32", on(8, 0, 0)),
      merged(31, "HOLO-31", on(7, 23, 59)),
    ]],
    [WRITER]: [[
      merged(39, "CROTON-39", on(13, 18, 0)),
      merged(35, "CROTON-35", on(10, 12, 0)),
    ]],
  });
  await mountWeek("#/", daemons);
  expect(within(mergedRegion()).queryByRole("link", { name: /more$/ })).toBeNull();

  await pickMergedRange("2d");
  expect(mergedEntries()).toEqual([["HOLO-40", "11:00"], ["CROTON-39", "Tue 18:00"], ["HOLO-38", "Tue 16:00"]]);
  const more2d = within(mergedRegion()).getByRole("link", { name: "1 more" });
  expect(more2d.getAttribute("href")).toBe("/#/runs?state=merged&range=2d");

  await pickMergedRange("7d");
  expect(mergedEntries()).toEqual([["HOLO-40", "11:00"], ["CROTON-39", "Tue 18:00"], ["HOLO-38", "Tue 16:00"]]);
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("7");
  const more7d = within(mergedRegion()).getByRole("link", { name: "4 more" });
  expect(more7d.getAttribute("href")).toBe("/#/runs?state=merged&range=7d");
  await act(async () => {
    fireEvent.click(more7d);
  });
  for (let round = 0; round < 4; round += 1) await act(settle);
  expect(screen.getByRole("heading", { level: 1, name: "Runs" })).toBeTruthy();
  expect(screen.getByRole("button", { name: /^Merged / }).getAttribute("aria-pressed")).toBe("true");
  expect(screen.getByRole("button", { name: "Range: 7 days" })).toBeTruthy();

  cleanup();
  await mountWeek("#/?project=holophyte", daemons);
  await pickMergedRange("7d");
  const scopedMore = within(mergedRegion()).getByRole("link", { name: "2 more" });
  expect(Object.fromEntries(new URLSearchParams(scopedMore.getAttribute("href")!.split("?")[1]))).toEqual({
    project: "holophyte",
    state: "merged",
    range: "7d",
  });
  await pickMergedRange("2d");
  expect(within(mergedRegion()).queryByRole("link", { name: /more$/ })).toBeNull();
});

test("with no merges in the picked range, Merged shows that range's empty line", async () => {
  await mountWeek("#/", weekFleet({ [DEMO]: [[merged(50, "HOLO-50", on(9, 14, 5))]] }));
  expect(within(mergedRegion()).getByText("Nothing merged yet today.")).toBeTruthy();

  await pickMergedRange("2d");
  expect(within(mergedRegion()).getByText("Nothing merged in the last 2 days.")).toBeTruthy();

  await pickMergedRange("7d");
  expect(mergedEntries()).toEqual([["HOLO-50", "Fri 14:05"]]);

  cleanup();
  await mountWeek("#/", weekFleet({}));
  await pickMergedRange("7d");
  expect(within(mergedRegion()).getByText("Nothing merged in the last 7 days.")).toBeTruthy();
});

test("2d and 7d include merges from a peer whose status failed while This week keeps its status-answering host policy", async () => {
  const asked: string[] = [];
  const base = weekFleet({
    [DEMO]: [[merged(60, "HOLO-60", on(14, 11, 0)), merged(58, "HOLO-58", on(13, 15, 0))]],
    [WRITER]: [[merged(59, "CROTON-59", on(14, 10, 0)), merged(57, "CROTON-57", on(13, 16, 0)), merged(56, "CROTON-56", on(9, 9, 30))]],
  }, asked);
  await mountWeek("#/", async (url, init) => (url === `${WRITER}/status` ? new Response("unavailable", { status: 503 }) : base(url, init)));

  expect(mergedEntries()).toEqual([["HOLO-60", "11:00"], ["CROTON-59", "10:00"]]);
  expect(weekTotal()).toBe("2 merged");
  expect(asked.filter((url) => url.startsWith(`${WRITER}/shipped?limit=200`))).toEqual([]);

  await pickMergedRange("2d");
  expect(mergedEntries()).toEqual([["HOLO-60", "11:00"], ["CROTON-59", "10:00"], ["CROTON-57", "Tue 16:00"]]);
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("4");
  expect(within(mergedRegion()).getByRole("link", { name: "1 more" }).getAttribute("href")).toBe("/#/runs?state=merged&range=2d");
  expect(weekTotal()).toBe("2 merged");

  await pickMergedRange("7d");
  expect(mergedEntries()).toEqual([["HOLO-60", "11:00"], ["CROTON-59", "10:00"], ["CROTON-57", "Tue 16:00"]]);
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("5");
  expect(within(mergedRegion()).getByRole("link", { name: "2 more" }).getAttribute("href")).toBe("/#/runs?state=merged&range=7d");
  expect(weekTotal()).toBe("2 merged");
  expect(screen.getByRole("img", { name: "2 merged today" })).toBeTruthy();
});

test("an uncached 2d or 7d selection stays uncounted with no empty line until every host's initial shipped read settles", async () => {
  const base = weekFleet({ [DEMO]: [[merged(70, "HOLO-70", on(13, 14, 5))]] });
  let hold = false;
  const pending = new Map<string, (() => void)[]>();
  const daemons: Fetch = async (url, init) => {
    if (hold && url.includes("/shipped?limit=200")) {
      if (url.startsWith(`${LOTUS}/`)) return new Response("unavailable", { status: 503 });
      const host = [DEMO, WRITER].find((candidate) => url.startsWith(`${candidate}/`));
      if (host != null) {
        await new Promise<void>((resolve) => {
          pending.set(host, [...(pending.get(host) ?? []), resolve]);
        });
      }
    }
    return base(url, init);
  };
  async function release(host?: string) {
    const keys = host == null ? [...pending.keys()] : [host];
    for (const key of keys) {
      for (const resolve of pending.get(key) ?? []) resolve();
      pending.delete(key);
    }
    for (let round = 0; round < 4; round += 1) await act(settle);
  }

  await mountWeek("#/", daemons);
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("0");
  expect(within(mergedRegion()).getByText("Nothing merged yet today.")).toBeTruthy();
  hold = true;

  try {
    for (const [label, empty] of [
      ["2d", "Nothing merged in the last 2 days."],
      ["7d", "Nothing merged in the last 7 days."],
    ] as const) {
      await pickMergedRange(label);
      expect(within(mergedRange()).getByRole("button", { name: label }).getAttribute("aria-pressed")).toBe("true");
      expect(pending.get(DEMO)).toHaveLength(1);
      expect(pending.get(WRITER)).toHaveLength(1);
      expect(mergedRegion().querySelector("[data-count]")?.textContent ?? null).toBeNull();
      expect(within(mergedRegion()).queryByText(empty)?.textContent ?? null).toBeNull();
      expect(mergedEntries()).toEqual([]);

      await release(DEMO);
      expect(pending.get(WRITER)).toHaveLength(1);
      expect(mergedRegion().querySelector("[data-count]")?.textContent ?? null).toBeNull();
      expect(within(mergedRegion()).queryByText(empty)?.textContent ?? null).toBeNull();
      expect(mergedEntries()).toEqual([]);

      await release(WRITER);
      expect(pending.size).toBe(0);
      expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("1");
      expect(mergedEntries()).toEqual([["HOLO-70", "Tue 14:05"]]);
    }
  } finally {
    for (const resolvers of pending.values()) for (const resolve of resolvers) resolve();
    pending.clear();
  }
});

test("with one scoped daemon whose attention fails, Merged still shows the range control, today's rows and N more link once shipped answers", async () => {
  const rows = [
    merged(84, "HOLO-84", on(14, 14, 0)),
    merged(83, "HOLO-83", on(14, 13, 0)),
    merged(82, "HOLO-82", on(14, 12, 0)),
    merged(81, "HOLO-81", on(14, 11, 0)),
    merged(80, "HOLO-80", on(13, 15, 30)),
    merged(79, "HOLO-79", on(9, 10, 0)),
  ];
  const polls = peersFetch(DEMO, {
    [DEMO]: {
      status: { ...working, project: "/srv/dev/holophyte", runs: [], queued: [] },
      attention: { level: "none", now: WEDNESDAY, project: "/srv/dev/holophyte", items: [] },
    },
    [WRITER]: {
      status: { ...working, project: "/srv/dev/croton", runs: [], queued: [] },
      attention: { level: "none", now: WEDNESDAY, project: "/srv/dev/croton", items: [] },
    },
  });
  await mountWeek("#/?project=holophyte", async (url, init) => {
    if (url === `${DEMO}/attention`) return new Response("unavailable", { status: 503 });
    if (url.startsWith(`${DEMO}/shipped?`)) return Response.json({ rows, next_before: null, limit: 200 });
    if (url.startsWith(`${WRITER}/shipped?`)) return Response.json({ rows: [merged(85, "CROTON-85", on(14, 14, 30))], next_before: null, limit: 200 });
    return polls(url, init);
  });

  const paramsOf = (label: string) => Object.fromEntries(new URLSearchParams(within(mergedRegion()).getByRole("link", { name: label }).getAttribute("href")!.split("?")[1]));

  expect(within(mergedRange()).getByRole("button", { name: "Today" }).getAttribute("aria-pressed")).toBe("true");
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("4");
  expect(mergedEntries()).toEqual([["HOLO-84", "14:00"], ["HOLO-83", "13:00"], ["HOLO-82", "12:00"]]);
  expect(paramsOf("1 more")).toEqual({ project: "holophyte", state: "merged", range: "today" });

  await pickMergedRange("2d");
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("5");
  expect(paramsOf("2 more")).toEqual({ project: "holophyte", state: "merged", range: "2d" });

  await pickMergedRange("7d");
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("6");
  expect(paramsOf("3 more")).toEqual({ project: "holophyte", state: "merged", range: "7d" });
});

test("a failing peer retrying its shipped read in 2d or 7d does not hide healthy peers' rows, count or N more link", async () => {
  const base = weekFleet({
    [DEMO]: [[
      merged(94, "HOLO-94", on(14, 11, 0)),
      merged(93, "HOLO-93", on(13, 18, 0)),
      merged(92, "HOLO-92", on(13, 15, 0)),
      merged(91, "HOLO-91", on(13, 10, 0)),
      merged(90, "HOLO-90", on(9, 9, 30)),
    ]],
  });
  let holdWriter = false;
  let writerRetries = 0;
  const pending: (() => void)[] = [];
  const queries = await mountWeek("#/", async (url, init) => {
    if (url.startsWith(`${WRITER}/shipped?limit=200`)) {
      if (!holdWriter) return new Response("unavailable", { status: 503 });
      writerRetries += 1;
      await new Promise<void>((resolve) => pending.push(resolve));
      return new Response("unavailable", { status: 503 });
    }
    return base(url, init);
  });

  try {
    for (const [label, cutoff, count, more] of [
      ["2d", on(13, 0, 0), "4", "1 more"],
      ["7d", on(8, 0, 0), "5", "2 more"],
    ] as const) {
      const writerKey = [...routeKey(WRITER, "/shipped?limit=200"), cutoff] as const;
      holdWriter = false;
      await pickMergedRange(label);
      expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe(count);
      expect(mergedEntries()).toEqual([["HOLO-94", "11:00"], ["HOLO-93", "Tue 18:00"], ["HOLO-92", "Tue 15:00"]]);
      expect(within(mergedRegion()).getByRole("link", { name: more }).getAttribute("href")).toBe(`/#/runs?state=merged&range=${label}`);

      holdWriter = true;
      const before = writerRetries;
      act(() => {
        void queries.refetchQueries({ queryKey: writerKey, exact: true });
      });
      await act(settle);
      await act(settle);
      expect(writerRetries).toBe(before + 1);
      expect(queries.getQueryState(writerKey)?.fetchStatus).toBe("fetching");
      expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe(count);
      expect(mergedEntries()).toEqual([["HOLO-94", "11:00"], ["HOLO-93", "Tue 18:00"], ["HOLO-92", "Tue 15:00"]]);
      expect(within(mergedRegion()).getByRole("link", { name: more }).getAttribute("href")).toBe(`/#/runs?state=merged&range=${label}`);

      for (const resolve of pending.splice(0)) resolve();
      for (let round = 0; round < 4; round += 1) await act(settle);
      expect(queries.getQueryState(writerKey)?.fetchStatus).toBe("idle");
    }
  } finally {
    for (const resolve of pending.splice(0)) resolve();
  }
});

test("a failed 2d or 7d history read preserves known in-range merges and never reports unavailable history as empty", async () => {
  const singleDaemon = (rows: ShippedRow[]) => {
    let failShipped = false;
    const polls = peersFetch(DEMO, {
      [DEMO]: {
        status: { ...working, project: "/srv/dev/holophyte", runs: [], queued: [] },
        attention: { level: "none", now: WEDNESDAY, project: "/srv/dev/holophyte", items: [] },
      },
    });
    const fetch: Fetch = async (url, init) => {
      if (url.startsWith(`${DEMO}/shipped?`)) {
        if (failShipped) return new Response("unavailable", { status: 503 });
        return Response.json({ rows, next_before: null, limit: 200 });
      }
      return polls(url, init);
    };
    return { fetch, setFail: (next: boolean) => { failShipped = next; } };
  };

  const withMerge = singleDaemon([merged(95, "HOLO-95", on(14, 11, 15))]);
  const withMergeQueries = await mountWeek("#/", withMerge.fetch);
  expect(screen.getByRole("img", { name: "1 merged today" })).toBeTruthy();
  expect(mergedEntries()).toEqual([["HOLO-95", "11:15"]]);

  withMerge.setFail(true);
  for (const [label, empty] of [
    ["2d", "Nothing merged in the last 2 days."],
    ["7d", "Nothing merged in the last 7 days."],
  ] as const) {
    await pickMergedRange(label);
    expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("1");
    expect(mergedEntries()).toEqual([["HOLO-95", "11:15"]]);
    expect(within(mergedRegion()).queryByText(empty)).toBeNull();
    expect(within(mergedRegion()).getByText("Could not load full merge history.")).toBeTruthy();
    expect(screen.getByRole("img", { name: "1 merged today" })).toBeTruthy();
  }
  withMerge.setFail(false);
  await act(async () => {
    await withMergeQueries.refetchQueries();
    await settle();
  });
  for (let round = 0; round < 4; round += 1) await act(settle);
  expect(within(mergedRegion()).queryByText("Could not load full merge history.")).toBeNull();
  cleanup();

  const emptyDaemon = singleDaemon([]);
  const queries = await mountWeek("#/", emptyDaemon.fetch);
  expect(within(mergedRegion()).getByText("Nothing merged yet today.")).toBeTruthy();

  emptyDaemon.setFail(true);
  for (const [label, empty] of [
    ["2d", "Nothing merged in the last 2 days."],
    ["7d", "Nothing merged in the last 7 days."],
  ] as const) {
    await pickMergedRange(label);
    expect(mergedRegion().querySelector("[data-count]")).toBeNull();
    expect(within(mergedRegion()).queryByText(empty)).toBeNull();
    expect(within(mergedRegion()).getByRole("alert").textContent).toBe("Could not load merge history.");
  }

  emptyDaemon.setFail(false);
  await act(async () => {
    await queries.refetchQueries();
    await settle();
  });
  for (let round = 0; round < 4; round += 1) await act(settle);
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("0");
  expect(within(mergedRegion()).getByText("Nothing merged in the last 7 days.")).toBeTruthy();
  expect(within(mergedRegion()).queryByRole("alert")).toBeNull();
});

test("a host daemon peer keeps its advertised project's shipped route reachable when root attention fails, and shipped 404 is unavailable unless a host is confirmed projectless", async () => {
  const crotonRows = [merged(101, "CROTON-101", on(13, 14, 5)), merged(100, "CROTON-100", on(9, 10, 0))];
  const crotonEntry = { ...hostFixture.projects[0]!, name: "croton", path: "/srv/dev/croton", host: "writer-2", runs: [] };
  const makePeerFleet = (peerStatus: () => Response, peerAttention: () => Response, asked: string[] = []): Fetch => {
    const origin = {
      status: { ...working, project: "/srv/dev/holophyte", runs: [], queued: [] },
      attention: { level: "none", now: WEDNESDAY, project: "/srv/dev/holophyte", items: [] },
    };
    return async (url) => {
      if (url === `${DEMO}/peers`) return Response.json({ self: "writer-host:7710", peers: ["writer-host:7711"] });
      if (url === `${DEMO}/status`) return Response.json(origin.status);
      if (url === `${DEMO}/attention`) return Response.json(origin.attention);
      if (url.startsWith(`${DEMO}/shipped?`)) return Response.json({ rows: [], next_before: null, limit: 200 });
      if (url === `${WRITER}/status`) return peerStatus();
      if (url === `${WRITER}/attention`) return peerAttention();
      if (url.startsWith(`${WRITER}/projects/croton/shipped?`)) {
        asked.push(url);
        return Response.json({ rows: crotonRows, next_before: null, limit: 200 });
      }
      if (url.startsWith(`${WRITER}/shipped?`)) {
        asked.push(url);
        return new Response("not found", { status: 404 });
      }
      return new Response("not found", { status: 404 });
    };
  };

  const advertisedAsked: string[] = [];
  const advertised = makePeerFleet(
    () => Response.json({ ...hostFixture, now: WEDNESDAY, projects: [crotonEntry] }),
    () => new Response("unavailable", { status: 503 }),
    advertisedAsked,
  );
  await mountWeek("#/", advertised);
  expect(within(mergedRegion()).getByText("Nothing merged yet today.")).toBeTruthy();

  await pickMergedRange("2d");
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("1");
  expect(mergedEntries()).toEqual([["CROTON-101", "Tue 14:05"]]);
  expect(within(mergedRegion()).queryByText("Nothing merged in the last 2 days.")).toBeNull();
  expect(within(mergedRegion()).queryByText("Could not load full merge history.")).toBeNull();
  expect(within(mergedRegion()).queryByRole("alert")).toBeNull();

  await pickMergedRange("7d");
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("2");
  expect(mergedEntries()).toEqual([["CROTON-101", "Tue 14:05"], ["CROTON-100", "Fri 10:00"]]);
  expect(within(mergedRegion()).queryByRole("alert")).toBeNull();
  expect(advertisedAsked.filter((url) => url.startsWith(`${WRITER}/shipped?`))).toEqual([]);
  cleanup();

  await mountWeek("#/?project=croton", advertised);
  await pickMergedRange("7d");
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("2");
  expect(mergedEntries()).toEqual([["CROTON-101", "Tue 14:05"], ["CROTON-100", "Fri 10:00"]]);
  cleanup();

  const missingShipped = makePeerFleet(
    () => new Response("unavailable", { status: 503 }),
    () => new Response("unavailable", { status: 503 }),
  );
  await mountWeek("#/", missingShipped);
  for (const [label, empty] of [["2d", "Nothing merged in the last 2 days."], ["7d", "Nothing merged in the last 7 days."]] as const) {
    await pickMergedRange(label);
    expect(mergedRegion().querySelector("[data-count]")).toBeNull();
    expect(within(mergedRegion()).queryByText(empty)).toBeNull();
    expect(within(mergedRegion()).getByRole("alert").textContent).toBe("Could not load merge history.");
  }
  cleanup();

  const spareAsked: string[] = [];
  const spare = makePeerFleet(
    () => Response.json({ ...hostFixture, now: WEDNESDAY, projects: [] }),
    () => Response.json({ level: "none", now: WEDNESDAY, items: [] }),
    spareAsked,
  );
  await mountWeek("#/", spare);
  await pickMergedRange("7d");
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("0");
  expect(within(mergedRegion()).getByText("Nothing merged in the last 7 days.")).toBeTruthy();
  expect(within(mergedRegion()).queryByRole("alert")).toBeNull();
  expect(spareAsked).toEqual([]);
  cleanup();

  const unnamed = makePeerFleet(
    () => Response.json({ ...hostFixture, now: WEDNESDAY, projects: [{ ...crotonEntry, name: null, error: "bad config" }] }),
    () => Response.json({ level: "none", now: WEDNESDAY, items: [] }),
  );
  await mountWeek("#/", unnamed);
  await pickMergedRange("7d");
  expect(mergedRegion().querySelector("[data-count]")).toBeNull();
  expect(within(mergedRegion()).queryByText("Nothing merged in the last 7 days.")).toBeNull();
  expect(within(mergedRegion()).getByRole("alert").textContent).toBe("Could not load merge history.");
});

test("a 503 on a ranged shipped continuation preserves the received first page and marks history incomplete until retry succeeds", async () => {
  const MONDAY = on(12, 10, 0);
  const sundayPage = Array.from({ length: 200 }, (_, index) => merged(300 - index, `HOLO-${300 - index}`, on(11, 23, 59) - index * MINUTE));
  const saturdayPage = Array.from({ length: 20 }, (_, index) => merged(100 - index, `HOLO-${100 - index}`, on(10, 18, 0) - index * MINUTE));
  let failContinuation = true;
  let newestExtra: ShippedRow[] = [];
  const polls = peersFetch(DEMO, {
    [DEMO]: {
      status: { ...working, project: "/srv/dev/holophyte", runs: [], queued: [] },
      attention: { level: "none", now: MONDAY, project: "/srv/dev/holophyte", items: [] },
    },
  });
  const queries = await mountWeek("#/", async (url, init) => {
    if (url.startsWith(`${DEMO}/shipped?`)) {
      const params = new URL(url).searchParams;
      const limit = Number(params.get("limit") ?? "50");
      const before = params.get("before");
      if (before == null) {
        const page = [...newestExtra, ...sundayPage].slice(0, limit);
        return Response.json({ rows: page, next_before: page.at(-1)!.id, limit });
      }
      if (failContinuation) return new Response("unavailable", { status: 503 });
      return Response.json({ rows: saturdayPage, next_before: null, limit });
    }
    return polls(url, init);
  }, MONDAY);

  expect(weekTotal()).toBe("0 merged");
  expect(within(mergedRegion()).getByText("Nothing merged yet today.")).toBeTruthy();

  await pickMergedRange("7d");
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("200");
  expect(mergedEntries().map(([ticket]) => ticket)).toEqual(["HOLO-300", "HOLO-299", "HOLO-298"]);
  expect(within(mergedRegion()).getByRole("link", { name: "197 more" }).getAttribute("href")).toBe("/#/runs?state=merged&range=7d");
  expect(within(mergedRegion()).getByText("Could not load full merge history.")).toBeTruthy();

  failContinuation = false;
  await act(async () => {
    await queries.refetchQueries();
    await settle();
  });
  for (let round = 0; round < 4; round += 1) await act(settle);
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("220");
  expect(within(mergedRegion()).getByRole("link", { name: "217 more" }).getAttribute("href")).toBe("/#/runs?state=merged&range=7d");
  expect(within(mergedRegion()).queryByText("Could not load full merge history.")).toBeNull();

  failContinuation = true;
  newestExtra = [merged(301, "HOLO-301", on(12, 9, 30))];
  await act(async () => {
    await queries.refetchQueries();
    await settle();
  });
  for (let round = 0; round < 4; round += 1) await act(settle);
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("221");
  expect(within(mergedRegion()).getByRole("link", { name: "218 more" }).getAttribute("href")).toBe("/#/runs?state=merged&range=7d");
  expect(within(mergedRegion()).getByText("Could not load full merge history.")).toBeTruthy();
});

test("a failed Today refresh preserves known merges with an incomplete-history notice while excluding them from the header and Tickets' Done today, distinguishes failed empty reads from complete empty responses", async () => {
  localStorage.clear();
  let failToday = false;
  let failWeek = false;
  let rows = [merged(95, "HOLO-95", on(14, 11, 15))];
  const polls = peersFetch(DEMO, {
    [DEMO]: {
      status: { ...working, project: "/srv/dev/holophyte", runs: [], queued: [] },
      attention: { level: "none", now: WEDNESDAY, project: "/srv/dev/holophyte", items: [] },
    },
  });
  const queries = await mountWeek("#/", async (url, init) => {
    if (url === `${DEMO}/board`) return Response.json({ ...boardFixture, now: WEDNESDAY });
    if (url.startsWith(`${DEMO}/shipped?`)) {
      const isToday = url.includes("limit=50");
      if (isToday ? failToday : failWeek) return new Response("unavailable", { status: 503 });
      return Response.json({ rows, next_before: null, limit: isToday ? 50 : 200 });
    }
    return polls(url, init);
  });

  expect(screen.getByRole("img", { name: "1 merged today" })).toBeTruthy();
  expect(mergedEntries()).toEqual([["HOLO-95", "11:15"]]);

  failToday = true;
  await act(async () => {
    await queries.refetchQueries();
    await settle();
  });
  for (let round = 0; round < 4; round += 1) await act(settle);

  expect(screen.getByRole("img", { name: "0 merged today" })).toBeTruthy();
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("1");
  expect(mergedEntries()).toEqual([["HOLO-95", "11:15"]]);
  expect(within(mergedRegion()).queryByText("Nothing merged yet today.")).toBeNull();
  expect(within(mergedRegion()).getByText("Could not load full merge history.")).toBeTruthy();

  failWeek = true;
  await act(async () => {
    await queries.refetchQueries();
    await settle();
  });
  for (let round = 0; round < 4; round += 1) await act(settle);

  expect(screen.getByRole("img", { name: "0 merged today" })).toBeTruthy();
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("1");
  expect(mergedEntries()).toEqual([["HOLO-95", "11:15"]]);
  expect(within(mergedRegion()).queryByText("Nothing merged yet today.")).toBeNull();
  expect(within(mergedRegion()).getByText("Could not load full merge history.")).toBeTruthy();

  for (const label of ["2d", "7d"] as const) {
    await pickMergedRange(label);
    expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("1");
    expect(mergedEntries()).toEqual([["HOLO-95", "11:15"]]);
    expect(within(mergedRegion()).getByText("Could not load full merge history.")).toBeTruthy();
    expect(screen.getByRole("img", { name: "0 merged today" })).toBeTruthy();
  }

  await pickMergedRange("Today");
  failToday = false;
  rows = [];
  await act(async () => {
    await queries.refetchQueries();
    await settle();
  });
  for (let round = 0; round < 4; round += 1) await act(settle);
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("0");
  expect(mergedEntries()).toEqual([]);
  expect(within(mergedRegion()).getByText("Nothing merged yet today.")).toBeTruthy();
  expect(within(mergedRegion()).queryByText("Could not load full merge history.")).toBeNull();
  expect(within(mergedRegion()).queryByRole("alert")).toBeNull();

  failWeek = false;
  await act(async () => {
    await queries.refetchQueries();
    await settle();
  });
  for (let round = 0; round < 4; round += 1) await act(settle);

  failToday = true;
  await act(async () => {
    await queries.refetchQueries();
    await settle();
  });
  for (let round = 0; round < 4; round += 1) await act(settle);
  expect(mergedRegion().querySelector("[data-count]")).toBeNull();
  expect(within(mergedRegion()).queryByText("Nothing merged yet today.")).toBeNull();
  expect(within(mergedRegion()).getByRole("alert").textContent).toBe("Could not load merge history.");

  rows = [merged(95, "HOLO-95", on(14, 11, 15))];
  failToday = false;
  await act(async () => {
    await queries.refetchQueries();
    await settle();
  });
  for (let round = 0; round < 4; round += 1) await act(settle);
  expect(screen.getByRole("img", { name: "1 merged today" })).toBeTruthy();
  expect(mergedEntries()).toEqual([["HOLO-95", "11:15"]]);

  failToday = true;
  await act(async () => {
    await queries.refetchQueries();
    await settle();
  });
  for (let round = 0; round < 4; round += 1) await act(settle);
  const todayKey = routeKey(DEMO, "/shipped?limit=50");
  expect(queries.getQueryState(todayKey)?.status).toBe("error");
  expect(queries.getQueryData<{ rows: ShippedRow[] }>(todayKey)?.rows.map((row) => row.ticket)).toEqual(["HOLO-95"]);
  expect(screen.getByRole("img", { name: "0 merged today" })).toBeTruthy();
  expect(mergedEntries()).toEqual([["HOLO-95", "11:15"]]);

  await act(async () => {
    fireEvent.click(screen.getByRole("link", { name: /^Tickets/ }));
  });
  for (let round = 0; round < 4; round += 1) await act(settle);
  expect(queries.getQueryState(todayKey)?.status).toBe("error");
  expect(queries.getQueryData<{ rows: ShippedRow[] }>(todayKey)?.rows.map((row) => row.ticket)).toEqual(["HOLO-95"]);
  expect(within(screen.getByRole("list", { name: "Done today" })).queryAllByRole("article")).toEqual([]);

  failToday = false;
  failWeek = false;
  await act(async () => {
    await queries.refetchQueries();
    await settle();
  });
  for (let round = 0; round < 4; round += 1) await act(settle);
  expect(within(screen.getByRole("list", { name: "Done today" })).getAllByRole("article").map((card) => card.firstElementChild?.firstElementChild?.textContent)).toEqual(["HOLO-95"]);
});

test("a single confirmed projectless host keeps the Merged range control usable when root attention fails, while missing, stale or unnamed root status stays loading", async () => {
  const crotonEntry = { ...hostFixture.projects[0]!, name: "croton", path: "/srv/dev/croton", host: "writer-1", runs: [] };
  const singleHost = (status: () => Response, asked: string[] = []): Fetch => async (url) => {
    if (url === `${DEMO}/peers`) return Response.json({ self: "writer-host:7710", peers: [] });
    if (url === `${DEMO}/status`) return status();
    if (url === `${DEMO}/attention`) return new Response("unavailable", { status: 503 });
    if (url.includes("/shipped?")) {
      asked.push(url);
      return new Response("not found", { status: 404 });
    }
    return new Response("not found", { status: 404 });
  };

  let failStatus = false;
  const projectlessAsked: string[] = [];
  const queries = await mountWeek(
    "#/",
    singleHost(
      () => (failStatus ? new Response("unavailable", { status: 503 }) : Response.json({ ...hostFixture, now: WEDNESDAY, projects: [] })),
      projectlessAsked,
    ),
  );
  expect(within(mergedRange()).getByRole("button", { name: "Today" }).getAttribute("aria-pressed")).toBe("true");
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("0");
  expect(within(mergedRegion()).getByText("Nothing merged yet today.")).toBeTruthy();

  await pickMergedRange("2d");
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("0");
  expect(within(mergedRegion()).getByText("Nothing merged in the last 2 days.")).toBeTruthy();
  expect(within(mergedRegion()).queryByRole("alert")).toBeNull();

  await pickMergedRange("7d");
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("0");
  expect(within(mergedRegion()).getByText("Nothing merged in the last 7 days.")).toBeTruthy();
  expect(within(mergedRegion()).queryByRole("alert")).toBeNull();
  expect(projectlessAsked).toEqual([]);

  failStatus = true;
  await act(async () => {
    await queries.refetchQueries({ queryKey: ["fleet", DEMO], exact: true });
    await settle();
  });
  for (let round = 0; round < 4; round += 1) await act(settle);
  expect(within(mergedRegion()).queryByRole("group", { name: "Merged range" })?.getAttribute("aria-label") ?? null).toBeNull();
  expect(mergedRegion().querySelector("[data-count]")?.textContent ?? null).toBeNull();
  expect(within(mergedRegion()).queryByText("Nothing merged in the last 7 days.")?.textContent ?? null).toBeNull();
  cleanup();

  await mountWeek("#/", singleHost(() => new Response("unavailable", { status: 503 })));
  expect(within(mergedRegion()).queryByRole("group", { name: "Merged range" })?.getAttribute("aria-label") ?? null).toBeNull();
  expect(mergedRegion().querySelector("[data-count]")?.textContent ?? null).toBeNull();
  expect(within(mergedRegion()).queryByText("Nothing merged yet today.")?.textContent ?? null).toBeNull();
  cleanup();

  await mountWeek(
    "#/",
    singleHost(() => Response.json({ ...hostFixture, now: WEDNESDAY, projects: [{ ...crotonEntry, name: null, error: "bad config" }] })),
  );
  expect(within(mergedRegion()).queryByRole("group", { name: "Merged range" })?.getAttribute("aria-label") ?? null).toBeNull();
  expect(mergedRegion().querySelector("[data-count]")?.textContent ?? null).toBeNull();
  expect(within(mergedRegion()).queryByText("Nothing merged yet today.")?.textContent ?? null).toBeNull();
});

test("a host daemon advertising both a named and an unnamed project marks All projects merge history incomplete, while scoped named projects and fully named registries stay complete", async () => {
  const crotonEntry = { ...hostFixture.projects[0]!, name: "croton", path: "/srv/dev/croton", host: "writer-2", runs: [] };
  const lotusEntry = { ...hostFixture.projects[0]!, name: "lotus", path: "/srv/dev/lotus", host: "writer-2", runs: [] };
  const brokenEntry = { ...hostFixture.projects[0]!, name: null, path: "/srv/dev/broken", host: "writer-2", runs: [], error: "bad config" };
  const makeMixedFleet = (projects: HostStatus["projects"], shipped: Record<string, ShippedRow[]>): Fetch => {
    const origin = {
      status: { ...working, project: "/srv/dev/holophyte", runs: [], queued: [] },
      attention: { level: "none", now: WEDNESDAY, project: "/srv/dev/holophyte", items: [] },
    };
    return async (url) => {
      if (url === `${DEMO}/peers`) return Response.json({ self: "writer-host:7710", peers: ["writer-host:7711"] });
      if (url === `${DEMO}/status`) return Response.json(origin.status);
      if (url === `${DEMO}/attention`) return Response.json(origin.attention);
      if (url.startsWith(`${DEMO}/shipped?`)) return Response.json({ rows: [], next_before: null, limit: 200 });
      if (url === `${WRITER}/status`) return Response.json({ ...hostFixture, now: WEDNESDAY, projects });
      if (url === `${WRITER}/attention`) return Response.json({ level: "none", now: WEDNESDAY, items: [] });
      for (const entry of projects) {
        if (entry.name == null) continue;
        const prefix = `${WRITER}/projects/${entry.name}`;
        if (url === `${prefix}/status`) return Response.json({ ...working, project: entry.path, host: "writer-2", runs: [], queued: [] });
        if (url === `${prefix}/attention`) return Response.json({ level: "none", now: WEDNESDAY, project: entry.path, items: [] });
        if (url.startsWith(`${prefix}/shipped?`)) return Response.json({ rows: shipped[entry.name] ?? [], next_before: null, limit: 200 });
      }
      return new Response("not found", { status: 404 });
    };
  };

  const mixedEmpty = makeMixedFleet([crotonEntry, brokenEntry], { croton: [] });
  await mountWeek("#/", mixedEmpty);
  await pickMergedRange("7d");
  expect(mergedRegion().querySelector("[data-count]")?.textContent ?? null).toBeNull();
  expect(within(mergedRegion()).queryByText("Nothing merged in the last 7 days.")?.textContent ?? null).toBeNull();
  expect(within(mergedRegion()).getByRole("alert").textContent).toBe("Could not load merge history.");
  cleanup();

  const mixedWithMerge = makeMixedFleet([crotonEntry, brokenEntry], { croton: [merged(110, "CROTON-110", on(13, 14, 5))] });
  await mountWeek("#/", mixedWithMerge);
  await pickMergedRange("7d");
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("1");
  expect(mergedEntries()).toEqual([["CROTON-110", "Tue 14:05"]]);
  expect(within(mergedRegion()).getByText("Could not load full merge history.")).toBeTruthy();
  cleanup();

  await mountWeek("#/?project=croton", mixedEmpty);
  await pickMergedRange("7d");
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("0");
  expect(within(mergedRegion()).getByText("Nothing merged in the last 7 days.")).toBeTruthy();
  expect(within(mergedRegion()).queryByRole("alert")?.textContent ?? null).toBeNull();
  cleanup();

  await mountWeek("#/", makeMixedFleet([crotonEntry, lotusEntry], { croton: [], lotus: [] }));
  await pickMergedRange("7d");
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("0");
  expect(within(mergedRegion()).getByText("Nothing merged in the last 7 days.")).toBeTruthy();
  expect(within(mergedRegion()).queryByRole("alert")?.textContent ?? null).toBeNull();
});

test("with a confirmed projectless host and a peer whose attention fails, Merged keeps the range control usable while Today waits for the peer's first shipped read", async () => {
  const makeFleet = (shipped: () => Promise<Response> | Response): Fetch => async (url) => {
    if (url === `${DEMO}/peers`) return Response.json({ self: "writer-host:7710", peers: ["writer-host:7711"] });
    if (url === `${DEMO}/status`) return Response.json({ ...hostFixture, now: WEDNESDAY, projects: [] });
    if (url === `${DEMO}/attention`) return new Response("unavailable", { status: 503 });
    if (url === `${WRITER}/status`) return Response.json({ ...working, project: "/srv/dev/croton", runs: [], queued: [] });
    if (url === `${WRITER}/attention`) return new Response("unavailable", { status: 503 });
    if (url.startsWith(`${WRITER}/shipped?`)) return shipped();
    return new Response("not found", { status: 404 });
  };

  const pending: (() => void)[] = [];
  const withMerge = makeFleet(() => new Promise<Response>((resolve) => {
    pending.push(() => resolve(Response.json({ rows: [merged(111, "CROTON-111", on(14, 11, 15))], next_before: null, limit: 50 })));
  }));

  try {
    await mountWeek("#/", withMerge);
    expect(pending).toHaveLength(1);
    expect(within(mergedRange()).getByRole("button", { name: "Today" }).getAttribute("aria-pressed")).toBe("true");
    expect(mergedRegion().querySelector("[data-count]")?.textContent ?? null).toBeNull();
    expect(within(mergedRegion()).queryByText("Nothing merged yet today.")?.textContent ?? null).toBeNull();
    expect(mergedEntries()).toEqual([]);

    for (const resolve of pending.splice(0)) resolve();
    for (let round = 0; round < 4; round += 1) await act(settle);
    expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("1");
    expect(mergedEntries()).toEqual([["CROTON-111", "11:15"]]);
    expect(within(mergedRegion()).queryByText("Nothing merged yet today.")?.textContent ?? null).toBeNull();
  } finally {
    for (const resolve of pending.splice(0)) resolve();
  }
  cleanup();

  const pendingEmpty: (() => void)[] = [];
  const withEmpty = makeFleet(() => new Promise<Response>((resolve) => {
    pendingEmpty.push(() => resolve(Response.json({ rows: [], next_before: null, limit: 50 })));
  }));
  try {
    await mountWeek("#/", withEmpty);
    expect(pendingEmpty).toHaveLength(1);
    expect(within(mergedRange()).getByRole("button", { name: "Today" }).getAttribute("aria-pressed")).toBe("true");
    expect(mergedRegion().querySelector("[data-count]")?.textContent ?? null).toBeNull();
    expect(within(mergedRegion()).queryByText("Nothing merged yet today.")?.textContent ?? null).toBeNull();

    for (const resolve of pendingEmpty.splice(0)) resolve();
    for (let round = 0; round < 4; round += 1) await act(settle);
    expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("0");
    expect(within(mergedRegion()).getByText("Nothing merged yet today.")).toBeTruthy();
  } finally {
    for (const resolve of pendingEmpty.splice(0)) resolve();
  }
  cleanup();

  await mountWeek("#/", makeFleet(() => new Response("unavailable", { status: 503 })));
  expect(within(mergedRange()).getByRole("button", { name: "Today" }).getAttribute("aria-pressed")).toBe("true");
  expect(mergedRegion().querySelector("[data-count]")?.textContent ?? null).toBeNull();
  expect(within(mergedRegion()).queryByText("Nothing merged yet today.")?.textContent ?? null).toBeNull();
  await pickMergedRange("7d");
  expect(mergedRegion().querySelector("[data-count]")?.textContent ?? null).toBeNull();
  expect(within(mergedRegion()).queryByText("Nothing merged in the last 7 days.")?.textContent ?? null).toBeNull();
  expect(within(mergedRegion()).getByRole("alert").textContent).toBe("Could not load merge history.");
});

test("in a project scope, an unnamed registry entry matching that project on an otherwise out-of-scope peer marks 2d and 7d incomplete without querying that peer's shipped routes", async () => {
  const lotusEntry = { ...hostFixture.projects[0]!, name: "lotus", path: "/srv/dev/lotus", host: "writer-2", runs: [] };
  const unnamedCroton = { ...hostFixture.projects[0]!, name: null, path: "/another/croton", host: "writer-2", runs: [], error: "bad config" };
  const unnamedOther = { ...hostFixture.projects[0]!, name: null, path: "/another/broken", host: "writer-2", runs: [], error: "bad config" };
  const makeScopedFleet = (peerProjects: HostStatus["projects"], demoRows: ShippedRow[], peerShippedAsked: string[]): Fetch => {
    const origin = {
      status: { ...working, project: "/srv/dev/croton", runs: [], queued: [] },
      attention: { level: "none", now: WEDNESDAY, project: "/srv/dev/croton", items: [] },
    };
    return async (url) => {
      if (url === `${DEMO}/peers`) return Response.json({ self: "writer-host:7710", peers: ["writer-host:7711"] });
      if (url === `${DEMO}/status`) return Response.json(origin.status);
      if (url === `${DEMO}/attention`) return Response.json(origin.attention);
      if (url.startsWith(`${DEMO}/shipped?`)) return Response.json({ rows: demoRows, next_before: null, limit: 200 });
      if (url === `${WRITER}/status`) return Response.json({ ...hostFixture, now: WEDNESDAY, projects: peerProjects });
      if (url === `${WRITER}/attention`) return Response.json({ level: "none", now: WEDNESDAY, items: [] });
      if (url.startsWith(`${WRITER}/`) && url.includes("/shipped?")) {
        peerShippedAsked.push(url);
        return Response.json({ rows: [], next_before: null, limit: 200 });
      }
      for (const entry of peerProjects) {
        if (entry.name == null) continue;
        const prefix = `${WRITER}/projects/${entry.name}`;
        if (url === `${prefix}/status`) return Response.json({ ...working, project: entry.path, host: "writer-2", runs: [], queued: [] });
        if (url === `${prefix}/attention`) return Response.json({ level: "none", now: WEDNESDAY, project: entry.path, items: [] });
      }
      return new Response("not found", { status: 404 });
    };
  };

  const askedNamedPeer: string[] = [];
  await mountWeek("#/?project=croton", makeScopedFleet([lotusEntry, unnamedCroton], [], askedNamedPeer));
  for (const [label, empty] of [
    ["2d", "Nothing merged in the last 2 days."],
    ["7d", "Nothing merged in the last 7 days."],
  ] as const) {
    await pickMergedRange(label);
    expect(mergedRegion().querySelector("[data-count]")?.textContent ?? null).toBeNull();
    expect(within(mergedRegion()).queryByText(empty)?.textContent ?? null).toBeNull();
    expect(within(mergedRegion()).getByRole("alert").textContent).toBe("Could not load merge history.");
  }
  expect(askedNamedPeer).toEqual([]);
  cleanup();

  const askedPartialPeer: string[] = [];
  await mountWeek("#/?project=croton", makeScopedFleet([lotusEntry, unnamedCroton], [merged(112, "CROTON-112", on(13, 14, 5))], askedPartialPeer));
  await pickMergedRange("7d");
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("1");
  expect(mergedEntries()).toEqual([["CROTON-112", "Tue 14:05"]]);
  expect(within(mergedRegion()).getByText("Could not load full merge history.")).toBeTruthy();
  expect(askedPartialPeer).toEqual([]);
  cleanup();

  const askedUnrelatedPeer: string[] = [];
  await mountWeek("#/?project=croton", makeScopedFleet([lotusEntry, unnamedOther], [], askedUnrelatedPeer));
  await pickMergedRange("7d");
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("0");
  expect(within(mergedRegion()).getByText("Nothing merged in the last 7 days.")).toBeTruthy();
  expect(within(mergedRegion()).queryByRole("alert")?.textContent ?? null).toBeNull();
  expect(askedUnrelatedPeer).toEqual([]);
  cleanup();

  const askedUnnamedOnlyPeer: string[] = [];
  await mountWeek("#/?project=croton", makeScopedFleet([unnamedCroton], [], askedUnnamedOnlyPeer));
  await pickMergedRange("7d");
  expect(mergedRegion().querySelector("[data-count]")?.textContent ?? null).toBeNull();
  expect(within(mergedRegion()).queryByText("Nothing merged in the last 7 days.")?.textContent ?? null).toBeNull();
  expect(within(mergedRegion()).getByRole("alert").textContent).toBe("Could not load merge history.");
  expect(askedUnnamedOnlyPeer).toEqual([]);
});

test("on open and when a newly discovered peer is slow, Today lists answering hosts' merges and N more link immediately while deferring the empty line until initial reads settle", async () => {
  const demoMerges = mergesOn(200, "HOLO", 5, on(14, 14, 0));
  const slowPeerShipped: (() => void)[] = [];
  let discoverWriter = true;
  const makeSlowFleet = (demoRows: ShippedRow[]): Fetch => {
    const projects: Record<string, string> = { [DEMO]: "/srv/dev/holophyte", [WRITER]: "/srv/dev/croton" };
    return async (url) => {
      if (url === `${DEMO}/peers`) {
        return Response.json({ self: "writer-host:7710", peers: discoverWriter ? ["writer-host:7711"] : [] });
      }
      for (const [base, project] of Object.entries(projects)) {
        if (url === `${base}/status`) return Response.json({ ...working, project, runs: [], queued: [] });
        if (url === `${base}/attention`) return Response.json({ level: "none", now: WEDNESDAY, project, items: [] });
      }
      if (url.startsWith(`${DEMO}/shipped?`)) return Response.json({ rows: demoRows, next_before: null, limit: 50 });
      if (url === `${WRITER}/shipped?limit=50`) {
        return new Promise<Response>((resolve) => {
          slowPeerShipped.push(() => resolve(Response.json({ rows: [], next_before: null, limit: 50 })));
        });
      }
      if (url.startsWith(`${WRITER}/shipped?`)) return Response.json({ rows: [], next_before: null, limit: 200 });
      return new Response("not found", { status: 404 });
    };
  };

  try {
    await mountWeek("#/", makeSlowFleet(demoMerges));
    expect(slowPeerShipped).toHaveLength(1);
    expect(screen.getByRole("img", { name: "5 merged today" })).toBeTruthy();
    expect(within(mergedRange()).getAllByRole("button").map((button) => [button.textContent, button.getAttribute("aria-pressed")])).toEqual([
      ["Today", "true"],
      ["2d", "false"],
      ["7d", "false"],
    ]);
    expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("5");
    expect(mergedEntries()).toEqual([["HOLO-200", "14:00"], ["HOLO-201", "13:59"], ["HOLO-202", "13:58"]]);
    expect(within(mergedRegion()).getByRole("link", { name: "2 more" }).getAttribute("href")).toBe("/#/runs?state=merged&range=today");

    for (const resolve of slowPeerShipped.splice(0)) resolve();
    for (let round = 0; round < 4; round += 1) await act(settle);
    expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("5");
    expect(mergedEntries()).toEqual([["HOLO-200", "14:00"], ["HOLO-201", "13:59"], ["HOLO-202", "13:58"]]);
    cleanup();

    discoverWriter = false;
    const queries = await mountWeek("#/", makeSlowFleet(demoMerges));
    expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("5");
    expect(mergedEntries()).toEqual([["HOLO-200", "14:00"], ["HOLO-201", "13:59"], ["HOLO-202", "13:58"]]);
    expect(within(mergedRegion()).getByRole("link", { name: "2 more" })).toBeTruthy();

    discoverWriter = true;
    await act(async () => {
      await queries.refetchQueries({ queryKey: ["fleet", DEMO], exact: true });
      await settle();
    });
    for (let round = 0; round < 4; round += 1) await act(settle);
    expect(slowPeerShipped).toHaveLength(1);
    expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("5");
    expect(mergedEntries()).toEqual([["HOLO-200", "14:00"], ["HOLO-201", "13:59"], ["HOLO-202", "13:58"]]);
    expect(within(mergedRegion()).getByRole("link", { name: "2 more" }).getAttribute("href")).toBe("/#/runs?state=merged&range=today");

    for (const resolve of slowPeerShipped.splice(0)) resolve();
    for (let round = 0; round < 4; round += 1) await act(settle);
    cleanup();

    await mountWeek("#/", makeSlowFleet([]));
    expect(slowPeerShipped).toHaveLength(1);
    expect(within(mergedRange()).getByRole("button", { name: "Today" }).getAttribute("aria-pressed")).toBe("true");
    expect(mergedRegion().querySelector("[data-count]")?.textContent ?? null).toBeNull();
    expect(within(mergedRegion()).queryByText("Nothing merged yet today.")?.textContent ?? null).toBeNull();

    for (const resolve of slowPeerShipped.splice(0)) resolve();
    for (let round = 0; round < 4; round += 1) await act(settle);
    expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("0");
    expect(within(mergedRegion()).getByText("Nothing merged yet today.")).toBeTruthy();
  } finally {
    for (const resolve of slowPeerShipped.splice(0)) resolve();
  }
});

test("a continuation 503 drops that host from This week on initial load and keeps its last complete total on refresh while Merged shows explicitly incomplete rows", async () => {
  const TUESDAY = on(13, 15, 0);
  const firstPage = Array.from({ length: 200 }, (_, index) => merged(400 - index, `HOLO-${400 - index}`, on(13, 14, 0) - index * MINUTE));
  const secondPage = Array.from({ length: 20 }, (_, index) => merged(200 - index, `HOLO-${200 - index}`, on(12, 10, 0) - index * MINUTE));
  const writerRow = merged(501, "CROTON-501", on(13, 12, 0));
  let failContinuation = true;
  let extraToday: ShippedRow[] = [];
  const polls = peersFetch(DEMO, {
    [DEMO]: {
      status: { ...working, project: "/srv/dev/holophyte", runs: [], queued: [] },
      attention: { level: "none", now: TUESDAY, project: "/srv/dev/holophyte", items: [] },
    },
    [WRITER]: {
      status: { ...working, project: "/srv/dev/croton", runs: [], queued: [] },
      attention: { level: "none", now: TUESDAY, project: "/srv/dev/croton", items: [] },
    },
  });
  const queries = await mountWeek("#/", async (url, init) => {
    if (url.startsWith(`${DEMO}/shipped?`)) {
      const params = new URL(url).searchParams;
      const limit = Number(params.get("limit") ?? "50");
      const before = params.get("before");
      if (before == null) {
        const page = [...extraToday, ...firstPage].slice(0, limit);
        return Response.json({ rows: page, next_before: page.at(-1)!.id, limit });
      }
      if (failContinuation) return new Response("unavailable", { status: 503 });
      return Response.json({ rows: secondPage, next_before: null, limit });
    }
    if (url.startsWith(`${WRITER}/shipped?`)) {
      return Response.json({ rows: [writerRow], next_before: null, limit: 200 });
    }
    return polls(url, init);
  }, TUESDAY);

  expect(weekTotal()).toBe("1 merged");

  await pickMergedRange("2d");
  expect(weekTotal()).toBe("1 merged");
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("201");
  expect(mergedEntries().map(([ticket]) => ticket)).toEqual(["HOLO-400", "HOLO-399", "HOLO-398"]);
  expect(within(mergedRegion()).getByRole("link", { name: "198 more" }).getAttribute("href")).toBe("/#/runs?state=merged&range=2d");
  expect(within(mergedRegion()).getByText("Could not load full merge history.")).toBeTruthy();

  failContinuation = false;
  await act(async () => {
    await queries.refetchQueries();
    await settle();
  });
  for (let round = 0; round < 4; round += 1) await act(settle);
  expect(weekTotal()).toBe("221 merged");
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("221");
  expect(within(mergedRegion()).queryByText("Could not load full merge history.")).toBeNull();

  failContinuation = true;
  extraToday = [merged(401, "HOLO-401", on(13, 14, 30))];
  await act(async () => {
    await queries.refetchQueries();
    await settle();
  });
  for (let round = 0; round < 4; round += 1) await act(settle);
  expect(weekTotal()).toBe("221 merged");
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("222");
  expect(within(mergedRegion()).getByText("Could not load full merge history.")).toBeTruthy();
});

test("a complete empty 7d response overrides earlier Today and This week cache without stale rows or N more, while an incomplete peer still fills in with a notice", async () => {
  const crotonEntry = { ...hostFixture.projects[0]!, name: "croton", path: "/srv/dev/croton", host: "writer-2", runs: [] };
  const initialCroton = mergesOn(500, "CROTON", 4, on(14, 14, 0));
  const demoMerge = merged(600, "HOLO-600", on(14, 12, 0));
  let crotonRows: ShippedRow[] = initialCroton;
  let failCrotonToday = false;
  let failDemoRanged = false;
  let demoRows: ShippedRow[] = [];

  const fetch: Fetch = async (url) => {
    if (url === `${DEMO}/peers`) return Response.json({ self: "writer-host:7710", peers: ["writer-host:7711"] });
    if (url === `${DEMO}/status`) return Response.json({ ...working, project: "/srv/dev/holophyte", runs: [], queued: [] });
    if (url === `${DEMO}/attention`) return Response.json({ level: "none", now: WEDNESDAY, project: "/srv/dev/holophyte", items: [] });
    if (url.startsWith(`${DEMO}/shipped?`)) {
      if (failDemoRanged && url.includes("limit=200")) return new Response("unavailable", { status: 503 });
      return Response.json({ rows: demoRows, next_before: null, limit: 200 });
    }
    if (url === `${WRITER}/status`) return Response.json({ ...hostFixture, now: WEDNESDAY, projects: [crotonEntry] });
    if (url === `${WRITER}/attention`) return Response.json({ level: "none", now: WEDNESDAY, items: [] });
    if (url === `${WRITER}/projects/croton/status`) return Response.json({ ...working, project: "/srv/dev/croton", host: "writer-2", runs: [], queued: [] });
    if (url === `${WRITER}/projects/croton/attention`) return Response.json({ level: "none", now: WEDNESDAY, project: "/srv/dev/croton", items: [] });
    if (url.startsWith(`${WRITER}/projects/croton/shipped?`)) {
      if (failCrotonToday && url.includes("limit=50")) return new Response("unavailable", { status: 503 });
      return Response.json({ rows: crotonRows, next_before: null, limit: 200 });
    }
    return new Response("not found", { status: 404 });
  };

  const queries = await mountWeek("#/", fetch);
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("4");
  expect(within(mergedRegion()).getByRole("link", { name: "1 more" })).toBeTruthy();

  crotonRows = [];
  await pickMergedRange("7d");
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("0");
  expect(mergedEntries()).toEqual([]);
  expect(within(mergedRegion()).getByText("Nothing merged in the last 7 days.")).toBeTruthy();
  expect(within(mergedRegion()).queryByRole("link", { name: /more$/ })).toBeNull();
  expect(within(mergedRegion()).queryByText("Could not load full merge history.")).toBeNull();
  expect(within(mergedRegion()).queryByRole("alert")).toBeNull();

  failCrotonToday = true;
  await act(async () => {
    await queries.refetchQueries();
    await settle();
  });
  for (let round = 0; round < 4; round += 1) await act(settle);
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("0");
  expect(mergedEntries()).toEqual([]);
  expect(within(mergedRegion()).getByText("Nothing merged in the last 7 days.")).toBeTruthy();
  expect(within(mergedRegion()).queryByRole("link", { name: /more$/ })).toBeNull();
  expect(within(mergedRegion()).queryByText("Could not load full merge history.")).toBeNull();
  expect(within(mergedRegion()).queryByRole("alert")).toBeNull();

  demoRows = [demoMerge];
  failDemoRanged = true;
  await act(async () => {
    await queries.refetchQueries();
    await settle();
  });
  for (let round = 0; round < 4; round += 1) await act(settle);
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("1");
  expect(mergedEntries()).toEqual([["HOLO-600", "12:00"]]);
  expect(within(mergedRegion()).queryByRole("link", { name: /more$/ })).toBeNull();
  expect(within(mergedRegion()).getByText("Could not load full merge history.")).toBeTruthy();
});

test("in a project-scoped Overview, an immediate attention 503 followed 25 ms later by valid status still shows Merged's range control and Today row", async () => {
  const todayMerge = merged(701, "HOLO-701", on(14, 11, 15));
  const yesterdayMerge = merged(700, "HOLO-700", on(13, 14, 5));
  let statusAnswered = false;
  let releaseStatus!: () => void;
  const statusGate = new Promise<void>((resolve) => {
    releaseStatus = resolve;
  });
  const delayedProjectStatus: Fetch = async (url) => {
    if (url === `${DEMO}/peers`) return Response.json({ self: "writer-host:7710", peers: [] });
    if (url === `${DEMO}/attention`) return new Response("unavailable", { status: 503 });
    if (url === `${DEMO}/status`) {
      await statusGate;
      statusAnswered = true;
      return Response.json({ ...working, project: "/srv/dev/holophyte", runs: [], queued: [] });
    }
    if (url.startsWith(`${DEMO}/shipped?`)) {
      return Response.json({ rows: [todayMerge, yesterdayMerge], next_before: null, limit: 200 });
    }
    return new Response("not found", { status: 404 });
  };

  try {
    const queries = await mountWeek("#/?project=holophyte", delayedProjectStatus);
    expect(statusAnswered).toBe(false);
    const initialFleet = queries.getQueryData<{ hosts: { project: string | null; error: string | null }[]; polls: number }>(["fleet", DEMO]);
    expect(initialFleet?.polls).toBe(1);
    expect(initialFleet?.hosts.map((host) => [host.project, host.error])).toEqual([[null, `${DEMO}/attention answered 503`]]);

    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 25));
      releaseStatus();
    });
    for (let round = 0; round < 6; round += 1) await act(settle);
    expect(statusAnswered).toBe(true);

    const buttons = within(mergedRange()).getAllByRole("button");
    expect(buttons.map((button) => [button.textContent, button.getAttribute("aria-pressed")])).toEqual([
      ["Today", "true"],
      ["2d", "false"],
      ["7d", "false"],
    ]);
    expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("1");
    expect(mergedEntries()).toEqual([["HOLO-701", "11:15"]]);

    await pickMergedRange("2d");
    expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("2");
    expect(mergedEntries()).toEqual([["HOLO-701", "11:15"], ["HOLO-700", "Tue 14:05"]]);
  } finally {
    releaseStatus();
  }
  cleanup();

  const crotonEntry = { ...hostFixture.projects[0]!, name: "croton", path: "/srv/dev/croton", host: "writer-1", runs: [] };
  let hostStatusAnswered = false;
  let releaseHostStatus!: () => void;
  const hostStatusGate = new Promise<void>((resolve) => {
    releaseHostStatus = resolve;
  });
  const delayedHostStatus: Fetch = async (url) => {
    if (url === `${DEMO}/peers`) return Response.json({ self: "writer-host:7710", peers: [] });
    if (url === `${DEMO}/attention`) return new Response("unavailable", { status: 503 });
    if (url === `${DEMO}/status`) {
      await hostStatusGate;
      hostStatusAnswered = true;
      return Response.json({ ...hostFixture, now: WEDNESDAY, projects: [crotonEntry] });
    }
    if (url.startsWith(`${DEMO}/projects/croton/shipped?`)) {
      return Response.json({ rows: [merged(702, "CROTON-702", on(14, 12, 30))], next_before: null, limit: 200 });
    }
    return new Response("not found", { status: 404 });
  };

  try {
    await mountWeek("#/?project=croton", delayedHostStatus);
    expect(hostStatusAnswered).toBe(false);
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 25));
      releaseHostStatus();
    });
    for (let round = 0; round < 6; round += 1) await act(settle);
    expect(hostStatusAnswered).toBe(true);

    expect(within(mergedRange()).getByRole("button", { name: "Today" }).getAttribute("aria-pressed")).toBe("true");
    expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("1");
    expect(mergedEntries()).toEqual([["CROTON-702", "12:30"]]);
  } finally {
    releaseHostStatus();
  }
});

test("when a daemon or host-project route switches to another project with valid status and attention 503, a shipped refresh does not show the new project's merges in the old scope", async () => {
  let project = "/srv/dev/holophyte";
  let failAttention = false;
  let shipped = [merged(801, "HOLO-801", on(13, 14, 5))];
  const projectDaemon: Fetch = async (url) => {
    if (url === `${DEMO}/peers`) return Response.json({ self: "writer-host:7710", peers: [] });
    if (url === `${DEMO}/status`) {
      return Response.json({
        ...working,
        project,
        runs: project === "/srv/dev/holophyte" ? [run(3, "HOLO-3")] : [],
        queued: [],
      });
    }
    if (url === `${DEMO}/attention`) {
      if (failAttention) return new Response("unavailable", { status: 503 });
      return Response.json({
        level: project === "/srv/dev/holophyte" ? "attention" : "none",
        now: WEDNESDAY,
        project,
        items: project === "/srv/dev/holophyte" ? [{ ...blocked, project }] : [],
      });
    }
    if (url.startsWith(`${DEMO}/shipped?`)) return Response.json({ rows: shipped, next_before: null, limit: 200 });
    return new Response("not found", { status: 404 });
  };

  const queries = await mountWeek("#/?project=holophyte", projectDaemon);
  await pickMergedRange("7d");
  expect(mergedEntries()).toEqual([["HOLO-801", "Tue 14:05"]]);

  project = "/srv/dev/croton";
  failAttention = true;
  shipped = [merged(802, "CROTON-802", on(13, 15, 0))];
  await act(async () => {
    await queries.refetchQueries();
    await settle();
  });
  for (let round = 0; round < 4; round += 1) await act(settle);

  expect(mergedEntries()).toEqual([]);
  expect(screen.queryByText("CROTON-802")).toBeNull();
  const switchedHosts = queries.getQueryData<{ hosts: { project: string | null; status: unknown; attention: unknown; seen_ms: number | null }[] }>(["fleet", DEMO])?.hosts ?? [];
  expect(switchedHosts.map((host) => [host.project, host.status, host.attention, host.seen_ms])).toEqual([
    ["/srv/dev/croton", null, null, null],
  ]);

  cleanup();
  window.location.hash = "#/?project=croton";
  const switchedFake = fakeDeps(projectDaemon);
  switchedFake.clock.now = WEDNESDAY;
  render(
    <QueryClientProvider client={queries}>
      <ConsoleApp base={DEMO} pollDeps={switchedFake.deps} />
    </QueryClientProvider>,
  );
  for (let round = 0; round < 6; round += 1) await act(settle);
  expect(screen.queryByRole("region", { name: "Needs you" })).toBeNull();
  expect(screen.queryByText("HOLO-3")).toBeNull();
  await pickMergedRange("7d");
  expect(mergedEntries()).toEqual([["CROTON-802", "Tue 15:00"]]);
  expect(screen.queryByText("HOLO-801")).toBeNull();
  cleanup();

  let routePath = "/srv/dev/holophyte";
  let failRootAttention = false;
  let routeShipped = [merged(811, "HOLO-811", on(13, 14, 5))];
  const hostDaemon: Fetch = async (url) => {
    if (url === `${DEMO}/peers`) return Response.json({ self: "writer-host:7710", peers: [] });
    if (url === `${DEMO}/status`) {
      const entry = { ...hostFixture.projects[0]!, name: "app", path: routePath, host: "writer-1", runs: [] };
      return Response.json({ ...hostFixture, now: WEDNESDAY, projects: [entry] });
    }
    if (url === `${DEMO}/attention`) {
      if (failRootAttention) return new Response("unavailable", { status: 503 });
      return Response.json({ level: "none", now: WEDNESDAY, items: [] });
    }
    if (url === `${DEMO}/projects/app/status`) {
      return Response.json({ ...working, project: routePath, host: "writer-1", runs: [], queued: [] });
    }
    if (url === `${DEMO}/projects/app/attention`) {
      return Response.json({ level: "none", now: WEDNESDAY, project: routePath, items: [] });
    }
    if (url.startsWith(`${DEMO}/projects/app/shipped?`)) {
      return Response.json({ rows: routeShipped, next_before: null, limit: 200 });
    }
    return new Response("not found", { status: 404 });
  };

  const hostQueries = await mountWeek("#/?project=holophyte", hostDaemon);
  await pickMergedRange("7d");
  expect(mergedEntries()).toEqual([["HOLO-811", "Tue 14:05"]]);

  routePath = "/srv/dev/croton";
  failRootAttention = true;
  routeShipped = [merged(812, "CROTON-812", on(13, 15, 0))];
  await act(async () => {
    await hostQueries.refetchQueries();
    await settle();
  });
  for (let round = 0; round < 4; round += 1) await act(settle);

  expect(mergedEntries()).toEqual([]);
  expect(screen.queryByText("CROTON-812")).toBeNull();
  const switchedHostRoutes = hostQueries.getQueryData<{ hosts: { project: string | null; status: unknown; attention: unknown; seen_ms: number | null }[] }>(["fleet", DEMO])?.hosts ?? [];
  expect(switchedHostRoutes.map((host) => [host.project, host.status, host.attention, host.seen_ms])).toEqual([
    ["/srv/dev/croton", null, null, null],
  ]);
});

test("in a project-scoped Overview where status identifies the project while attention and Today's shipped read return 503, the Merged range control stays usable to open 2d and 7d", async () => {
  const todayMerge = merged(901, "HOLO-901", on(14, 11, 15));
  const yesterdayMerge = merged(900, "HOLO-900", on(13, 14, 5));
  const fiveDaysAgo = merged(899, "HOLO-899", on(9, 9, 30));
  const projectDaemon: Fetch = async (url) => {
    if (url === `${DEMO}/peers`) return Response.json({ self: "writer-host:7710", peers: [] });
    if (url === `${DEMO}/status`) return Response.json({ ...working, project: "/srv/dev/holophyte", runs: [], queued: [] });
    if (url === `${DEMO}/attention`) return new Response("unavailable", { status: 503 });
    if (url === `${DEMO}/shipped?limit=50`) return new Response("unavailable", { status: 503 });
    if (url.startsWith(`${DEMO}/shipped?limit=200`)) {
      return Response.json({ rows: [todayMerge, yesterdayMerge, fiveDaysAgo], next_before: null, limit: 200 });
    }
    return new Response("not found", { status: 404 });
  };

  await mountWeek("#/?project=holophyte", projectDaemon);
  expect(within(mergedRange()).getAllByRole("button").map((button) => [button.textContent, button.getAttribute("aria-pressed")])).toEqual([
    ["Today", "true"],
    ["2d", "false"],
    ["7d", "false"],
  ]);
  expect(mergedRegion().querySelector("[data-count]")).toBeNull();
  expect(within(mergedRegion()).queryByText("Nothing merged yet today.")).toBeNull();
  expect(within(mergedRegion()).getByRole("alert").textContent).toBe("Could not load merge history.");

  await pickMergedRange("2d");
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("2");
  expect(mergedEntries()).toEqual([["HOLO-901", "11:15"], ["HOLO-900", "Tue 14:05"]]);
  expect(within(mergedRegion()).queryByRole("alert")).toBeNull();

  await pickMergedRange("7d");
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("3");
  expect(mergedEntries()).toEqual([["HOLO-901", "11:15"], ["HOLO-900", "Tue 14:05"], ["HOLO-899", "Fri 09:30"]]);
  expect(within(mergedRegion()).queryByRole("alert")).toBeNull();
  cleanup();

  const crotonEntry = { ...hostFixture.projects[0]!, name: "croton", path: "/srv/dev/croton", host: "writer-1", runs: [] };
  const hostDaemon: Fetch = async (url) => {
    if (url === `${DEMO}/peers`) return Response.json({ self: "writer-host:7710", peers: [] });
    if (url === `${DEMO}/status`) return Response.json({ ...hostFixture, now: WEDNESDAY, projects: [crotonEntry] });
    if (url === `${DEMO}/attention`) return new Response("unavailable", { status: 503 });
    if (url === `${DEMO}/projects/croton/shipped?limit=50`) return new Response("unavailable", { status: 503 });
    if (url.startsWith(`${DEMO}/projects/croton/shipped?limit=200`)) {
      return Response.json({ rows: [merged(902, "CROTON-902", on(13, 16, 0))], next_before: null, limit: 200 });
    }
    return new Response("not found", { status: 404 });
  };

  await mountWeek("#/?project=croton", hostDaemon);
  expect(within(mergedRange()).getByRole("button", { name: "Today" }).getAttribute("aria-pressed")).toBe("true");
  expect(within(mergedRegion()).getByRole("alert").textContent).toBe("Could not load merge history.");
  await pickMergedRange("2d");
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("1");
  expect(mergedEntries()).toEqual([["CROTON-902", "Tue 16:00"]]);
  expect(within(mergedRegion()).queryByRole("alert")).toBeNull();
});

test("while a host's updated status is held after a ranged shipped refresh returns another project's row, Merged does not show the new project's row in the old scope", async () => {
  let project = "/srv/dev/holophyte";
  let shipped = [merged(911, "HOLO-911", on(13, 14, 5))];
  let holdStatus = false;
  const pendingStatus: (() => void)[] = [];
  let onSwitchedShipped: (() => void) | null = null;
  const projectDaemon: Fetch = async (url) => {
    if (url === `${DEMO}/peers`) return Response.json({ self: "writer-host:7710", peers: [] });
    if (url === `${DEMO}/status`) {
      if (holdStatus) {
        await new Promise<void>((resolve) => {
          pendingStatus.push(resolve);
        });
      }
      return Response.json({ ...working, project, runs: [], queued: [] });
    }
    if (url === `${DEMO}/attention`) {
      return Response.json({ level: "none", now: WEDNESDAY, project, items: [] });
    }
    if (url.startsWith(`${DEMO}/shipped?`)) {
      const response = Response.json({ rows: shipped, next_before: null, limit: 200 });
      if (url.includes("limit=200") && project === "/srv/dev/croton") {
        onSwitchedShipped?.();
        onSwitchedShipped = null;
      }
      return response;
    }
    return new Response("not found", { status: 404 });
  };

  try {
    const queries = await mountWeek("#/?project=holophyte", projectDaemon);
    await pickMergedRange("7d");
    expect(mergedEntries()).toEqual([["HOLO-911", "Tue 14:05"]]);

    project = "/srv/dev/croton";
    shipped = [merged(913, "CROTON-913", on(14, 14, 0)), merged(912, "CROTON-912", on(13, 15, 0))];
    holdStatus = true;
    const shippedReturned = new Promise<void>((resolve) => {
      onSwitchedShipped = resolve;
    });
    act(() => {
      void queries.refetchQueries();
    });
    await act(() => shippedReturned);
    for (let round = 0; round < 4; round += 1) await act(settle);

    expect(pendingStatus.length).toBeGreaterThan(0);
    expect(mergedEntries()).toEqual([["HOLO-911", "Tue 14:05"]]);
    expect(screen.queryByText("CROTON-912")).toBeNull();
    expect(screen.queryByText("CROTON-913")).toBeNull();

    holdStatus = false;
    for (const resolve of pendingStatus.splice(0)) resolve();
    for (let round = 0; round < 6; round += 1) await act(settle);
    expect(screen.queryByText("CROTON-912")).toBeNull();
    expect(screen.queryByText("CROTON-913")).toBeNull();
    expect(mergedEntries()).toEqual([]);
  } finally {
    holdStatus = false;
    for (const resolve of pendingStatus.splice(0)) resolve();
  }
  cleanup();

  let routePath = "/srv/dev/holophyte";
  let routeShipped = [merged(921, "HOLO-921", on(13, 14, 5))];
  let holdHostStatus = false;
  const pendingHostStatus: (() => void)[] = [];
  let onHostSwitchedShipped: (() => void) | null = null;
  const hostDaemon: Fetch = async (url) => {
    if (url === `${DEMO}/peers`) return Response.json({ self: "writer-host:7710", peers: [] });
    if (url === `${DEMO}/status`) {
      if (holdHostStatus) {
        await new Promise<void>((resolve) => {
          pendingHostStatus.push(resolve);
        });
      }
      const entry = { ...hostFixture.projects[0]!, name: "app", path: routePath, host: "writer-1", runs: [] };
      return Response.json({ ...hostFixture, now: WEDNESDAY, projects: [entry] });
    }
    if (url === `${DEMO}/attention`) return Response.json({ level: "none", now: WEDNESDAY, items: [] });
    if (url === `${DEMO}/projects/app/status`) {
      return Response.json({ ...working, project: routePath, host: "writer-1", runs: [], queued: [] });
    }
    if (url === `${DEMO}/projects/app/attention`) {
      return Response.json({ level: "none", now: WEDNESDAY, project: routePath, items: [] });
    }
    if (url.startsWith(`${DEMO}/projects/app/shipped?`)) {
      const response = Response.json({ rows: routeShipped, next_before: null, limit: 200 });
      if (url.includes("limit=200") && routePath === "/srv/dev/croton") {
        onHostSwitchedShipped?.();
        onHostSwitchedShipped = null;
      }
      return response;
    }
    return new Response("not found", { status: 404 });
  };

  try {
    const hostQueries = await mountWeek("#/?project=holophyte", hostDaemon);
    await pickMergedRange("7d");
    expect(mergedEntries()).toEqual([["HOLO-921", "Tue 14:05"]]);

    routePath = "/srv/dev/croton";
    routeShipped = [merged(922, "CROTON-922", on(13, 15, 0))];
    holdHostStatus = true;
    const hostShippedReturned = new Promise<void>((resolve) => {
      onHostSwitchedShipped = resolve;
    });
    act(() => {
      void hostQueries.refetchQueries({ queryKey: ["route", `${DEMO}/projects/app`] });
    });
    await act(() => hostShippedReturned);
    for (let round = 0; round < 4; round += 1) await act(settle);

    expect(pendingHostStatus.length).toBeGreaterThan(0);
    expect(mergedEntries()).toEqual([["HOLO-921", "Tue 14:05"]]);
    expect(screen.queryByText("CROTON-922")).toBeNull();

    holdHostStatus = false;
    for (const resolve of pendingHostStatus.splice(0)) resolve();
    for (let round = 0; round < 6; round += 1) await act(settle);
    expect(screen.queryByText("CROTON-922")).toBeNull();
    expect(mergedEntries()).toEqual([]);
  } finally {
    holdHostStatus = false;
    for (const resolve of pendingHostStatus.splice(0)) resolve();
  }
});

test("in a project-scoped Overview with the same project served while /status returns 503, complete 2d and 7d reads keep earlier-week merges, complete empty 7d clears cached rows and N more, and This week keeps updating", async () => {
  const todayMerge = merged(931, "HOLO-931", on(14, 11, 15));
  const yesterdayMerge = merged(930, "HOLO-930", on(13, 14, 5));
  const fiveDaysAgo = merged(929, "HOLO-929", on(9, 9, 30));
  const extraWeekMerge = merged(932, "HOLO-932", on(14, 13, 0));
  const fiveMerges = [
    extraWeekMerge,
    todayMerge,
    yesterdayMerge,
    merged(928, "HOLO-928", on(12, 10, 0)),
    fiveDaysAgo,
  ];
  let failStatus = false;
  let failAttention = false;
  let shipped = [todayMerge, yesterdayMerge, fiveDaysAgo];
  const projectDaemon: Fetch = async (url) => {
    if (url === `${DEMO}/peers`) return Response.json({ self: "writer-host:7710", peers: [] });
    if (url === `${DEMO}/status`) {
      if (failStatus) return new Response("unavailable", { status: 503 });
      return Response.json({ ...working, project: "/srv/dev/holophyte", runs: [], queued: [] });
    }
    if (url === `${DEMO}/attention`) {
      if (failAttention) return new Response("unavailable", { status: 503 });
      return Response.json({ level: "none", now: WEDNESDAY, project: "/srv/dev/holophyte", items: [] });
    }
    if (url.startsWith(`${DEMO}/shipped?`)) {
      return Response.json({ rows: shipped, next_before: null, limit: url.includes("limit=50") ? 50 : 200 });
    }
    return new Response("not found", { status: 404 });
  };

  for (const attentionDown of [false, true]) {
    failStatus = false;
    failAttention = false;
    shipped = [todayMerge, yesterdayMerge, fiveDaysAgo];
    const queries = await mountWeek("#/?project=holophyte", projectDaemon);
    expect(weekTotal()).toBe("2 merged");

    failStatus = true;
    failAttention = attentionDown;
    await act(async () => {
      await queries.refetchQueries({ queryKey: ["fleet", DEMO], exact: true });
      await settle();
    });
    for (let round = 0; round < 4; round += 1) await act(settle);

    await pickMergedRange("2d");
    expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("2");
    expect(mergedEntries()).toEqual([["HOLO-931", "11:15"], ["HOLO-930", "Tue 14:05"]]);
    expect(within(mergedRegion()).queryByText("Could not load full merge history.")).toBeNull();

    await pickMergedRange("7d");
    expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("3");
    expect(mergedEntries()).toEqual([["HOLO-931", "11:15"], ["HOLO-930", "Tue 14:05"], ["HOLO-929", "Fri 09:30"]]);
    expect(within(mergedRegion()).queryByText("Could not load full merge history.")).toBeNull();
    expect(within(mergedRegion()).queryByRole("alert")).toBeNull();

    shipped = fiveMerges;
    await act(async () => {
      await queries.refetchQueries();
      await settle();
    });
    for (let round = 0; round < 4; round += 1) await act(settle);
    expect(weekTotal()).toBe("4 merged");
    expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("5");
    expect(within(mergedRegion()).getByRole("link", { name: "2 more" })).toBeTruthy();

    shipped = [];
    await act(async () => {
      await queries.refetchQueries();
      await settle();
    });
    for (let round = 0; round < 4; round += 1) await act(settle);
    expect(weekTotal()).toBe("0 merged");
    expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("0");
    expect(mergedEntries()).toEqual([]);
    expect(within(mergedRegion()).getByText("Nothing merged in the last 7 days.")).toBeTruthy();
    expect(within(mergedRegion()).queryByRole("link", { name: /more$/ })).toBeNull();
    expect(within(mergedRegion()).queryByText("Could not load full merge history.")).toBeNull();
    expect(within(mergedRegion()).queryByRole("alert")).toBeNull();
    cleanup();
  }

  let failHostStatus = false;
  let hostShipped = [todayMerge, yesterdayMerge, fiveDaysAgo];
  const hostEntry = { ...hostFixture.projects[0]!, name: "app", path: "/srv/dev/holophyte", host: "writer-1", runs: [] };
  const hostDaemon: Fetch = async (url) => {
    if (url === `${DEMO}/peers`) return Response.json({ self: "writer-host:7710", peers: [] });
    if (url === `${DEMO}/status`) {
      if (failHostStatus) return new Response("unavailable", { status: 503 });
      return Response.json({ ...hostFixture, now: WEDNESDAY, projects: [hostEntry] });
    }
    if (url === `${DEMO}/attention`) return Response.json({ level: "none", now: WEDNESDAY, items: [] });
    if (url === `${DEMO}/projects/app/status`) {
      if (failHostStatus) return new Response("unavailable", { status: 503 });
      return Response.json({ ...working, project: "/srv/dev/holophyte", host: "writer-1", runs: [], queued: [] });
    }
    if (url === `${DEMO}/projects/app/attention`) {
      if (failHostStatus) return new Response("unavailable", { status: 503 });
      return Response.json({ level: "none", now: WEDNESDAY, project: "/srv/dev/holophyte", items: [] });
    }
    if (url.startsWith(`${DEMO}/projects/app/shipped?`)) {
      return Response.json({ rows: hostShipped, next_before: null, limit: url.includes("limit=50") ? 50 : 200 });
    }
    return new Response("not found", { status: 404 });
  };

  const hostQueries = await mountWeek("#/?project=holophyte", hostDaemon);
  failHostStatus = true;
  await act(async () => {
    await hostQueries.refetchQueries({ queryKey: ["fleet", DEMO], exact: true });
    await settle();
  });
  await pickMergedRange("7d");
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("3");
  expect(mergedEntries()).toEqual([["HOLO-931", "11:15"], ["HOLO-930", "Tue 14:05"], ["HOLO-929", "Fri 09:30"]]);

  hostShipped = [];
  await act(async () => {
    await hostQueries.refetchQueries();
    await settle();
  });
  for (let round = 0; round < 4; round += 1) await act(settle);
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("0");
  expect(within(mergedRegion()).getByText("Nothing merged in the last 7 days.")).toBeTruthy();
  expect(within(mergedRegion()).queryByRole("link", { name: /more$/ })).toBeNull();
});

test("when a daemon or host-project route is reused for another project while identity endpoints return 503, neither succeeding shipped reads nor cached fallback surfaces the other project's merge", async () => {
  const holoRow = merged(941, "HOLO-941", on(13, 14, 5));
  const crotonToday = merged(912, "CROTON-912", on(14, 14, 0));
  let project = "/srv/dev/holophyte";
  let failStatus = false;
  let failAttention = false;
  let failRanged = false;
  let shipped = [holoRow];
  const projectDaemon: Fetch = async (url) => {
    if (url === `${DEMO}/peers`) return Response.json({ self: "writer-host:7710", peers: [] });
    if (url === `${DEMO}/status`) {
      if (failStatus) return new Response("unavailable", { status: 503 });
      return Response.json({ ...working, project, runs: [], queued: [] });
    }
    if (url === `${DEMO}/attention`) {
      if (failAttention) return new Response("unavailable", { status: 503 });
      return Response.json({ level: "none", now: WEDNESDAY, project, items: [] });
    }
    if (url.startsWith(`${DEMO}/shipped?`)) {
      if (failRanged && url.includes("limit=200")) return new Response("unavailable", { status: 503 });
      return Response.json({ rows: shipped, next_before: null, limit: url.includes("limit=50") ? 50 : 200 });
    }
    return new Response("not found", { status: 404 });
  };

  const queries = await mountWeek("#/?project=holophyte", projectDaemon);
  await pickMergedRange("7d");
  expect(mergedEntries()).toEqual([["HOLO-941", "Tue 14:05"]]);

  project = "/srv/dev/croton";
  shipped = [crotonToday];
  failStatus = true;
  failAttention = true;
  failRanged = false;
  await act(async () => {
    await queries.refetchQueries();
    await settle();
  });
  for (let round = 0; round < 4; round += 1) await act(settle);
  expect(mergedEntries()).toEqual([["HOLO-941", "Tue 14:05"]]);
  expect(screen.queryByText("CROTON-912")).toBeNull();
  expect(within(mergedRegion()).getByText("Could not load full merge history.")).toBeTruthy();
  expect(screen.getByRole("img", { name: "0 merged today" })).toBeTruthy();

  await pickMergedRange("Today");
  expect(mergedEntries()).toEqual([]);
  expect(screen.queryByText("CROTON-912")).toBeNull();
  expect(within(mergedRegion()).queryByText("Nothing merged yet today.")).toBeNull();
  expect(within(mergedRegion()).getByRole("alert").textContent).toBe("Could not load merge history.");

  await pickMergedRange("7d");
  failRanged = true;
  await act(async () => {
    await queries.refetchQueries();
    await settle();
  });
  for (let round = 0; round < 4; round += 1) await act(settle);
  expect(mergedEntries()).toEqual([["HOLO-941", "Tue 14:05"]]);
  expect(screen.queryByText("CROTON-912")).toBeNull();
  expect(within(mergedRegion()).getByText("Could not load full merge history.")).toBeTruthy();

  failAttention = false;
  failRanged = false;
  await act(async () => {
    await queries.refetchQueries();
    await settle();
  });
  for (let round = 0; round < 4; round += 1) await act(settle);
  expect(mergedEntries()).toEqual([]);
  expect(screen.queryByText("CROTON-912")).toBeNull();
  cleanup();

  let routePath = "/srv/dev/holophyte";
  let routeShipped = [merged(942, "HOLO-942", on(13, 14, 5))];
  let failRootStatus = false;
  let failProjectStatus = false;
  let failProjectAttention = false;
  let failHostRanged = false;
  const hostDaemon: Fetch = async (url) => {
    if (url === `${DEMO}/peers`) return Response.json({ self: "writer-host:7710", peers: [] });
    if (url === `${DEMO}/status`) {
      if (failRootStatus) return new Response("unavailable", { status: 503 });
      const entry = { ...hostFixture.projects[0]!, name: "app", path: routePath, host: "writer-1", runs: [] };
      return Response.json({ ...hostFixture, now: WEDNESDAY, projects: [entry] });
    }
    if (url === `${DEMO}/attention`) return Response.json({ level: "none", now: WEDNESDAY, items: [] });
    if (url === `${DEMO}/projects/app/status`) {
      if (failProjectStatus) return new Response("unavailable", { status: 503 });
      return Response.json({ ...working, project: routePath, host: "writer-1", runs: [], queued: [] });
    }
    if (url === `${DEMO}/projects/app/attention`) {
      if (failProjectAttention) return new Response("unavailable", { status: 503 });
      return Response.json({ level: "none", now: WEDNESDAY, project: routePath, items: [] });
    }
    if (url.startsWith(`${DEMO}/projects/app/shipped?`)) {
      if (failHostRanged && url.includes("limit=200")) return new Response("unavailable", { status: 503 });
      return Response.json({ rows: routeShipped, next_before: null, limit: url.includes("limit=50") ? 50 : 200 });
    }
    return new Response("not found", { status: 404 });
  };

  const hostQueries = await mountWeek("#/?project=holophyte", hostDaemon);
  await pickMergedRange("7d");
  expect(mergedEntries()).toEqual([["HOLO-942", "Tue 14:05"]]);

  routePath = "/srv/dev/croton";
  routeShipped = [merged(943, "CROTON-943", on(14, 14, 0))];
  failRootStatus = true;
  failProjectStatus = true;
  failProjectAttention = true;
  failHostRanged = false;
  await act(async () => {
    await hostQueries.refetchQueries();
    await settle();
  });
  for (let round = 0; round < 4; round += 1) await act(settle);
  expect(mergedEntries()).toEqual([["HOLO-942", "Tue 14:05"]]);
  expect(screen.queryByText("CROTON-943")).toBeNull();
  expect(within(mergedRegion()).getByText("Could not load full merge history.")).toBeTruthy();

  await pickMergedRange("Today");
  expect(mergedEntries()).toEqual([]);
  expect(screen.queryByText("CROTON-943")).toBeNull();
  expect(within(mergedRegion()).getByRole("alert").textContent).toBe("Could not load merge history.");

  await pickMergedRange("7d");
  failHostRanged = true;
  await act(async () => {
    await hostQueries.refetchQueries();
    await settle();
  });
  for (let round = 0; round < 4; round += 1) await act(settle);
  expect(mergedEntries()).toEqual([["HOLO-942", "Tue 14:05"]]);
  expect(screen.queryByText("CROTON-943")).toBeNull();
  expect(within(mergedRegion()).getByText("Could not load full merge history.")).toBeTruthy();

  failProjectStatus = false;
  failHostRanged = false;
  await act(async () => {
    await hostQueries.refetchQueries();
    await settle();
  });
  for (let round = 0; round < 4; round += 1) await act(settle);
  expect(mergedEntries()).toEqual([]);
  expect(screen.queryByText("CROTON-943")).toBeNull();
});

test("on a fresh All projects load where status, attention and Today's shipped read return 503, the Merged range control stays available to open 2d and 7d", async () => {
  const todayMerge = merged(951, "HOLO-951", on(14, 11, 15));
  const yesterdayMerge = merged(950, "HOLO-950", on(13, 14, 5));
  const fiveDaysAgo = merged(949, "HOLO-949", on(9, 9, 30));
  const freshDown = (wider: () => Response): Fetch => async (url) => {
    if (url === `${DEMO}/peers`) return Response.json({ self: "writer-host:7710", peers: [] });
    if (url === `${DEMO}/status`) return new Response("unavailable", { status: 503 });
    if (url === `${DEMO}/attention`) return new Response("unavailable", { status: 503 });
    if (url === `${DEMO}/shipped?limit=50`) return new Response("unavailable", { status: 503 });
    if (url.startsWith(`${DEMO}/shipped?limit=200`)) return wider();
    return new Response("not found", { status: 404 });
  };

  await mountWeek(
    "#/",
    freshDown(() => Response.json({ rows: [todayMerge, yesterdayMerge, fiveDaysAgo], next_before: null, limit: 200 })),
  );
  expect(within(mergedRange()).getAllByRole("button").map((button) => [button.textContent, button.getAttribute("aria-pressed")])).toEqual([
    ["Today", "true"],
    ["2d", "false"],
    ["7d", "false"],
  ]);
  expect(mergedRegion().querySelector("[data-count]")).toBeNull();
  expect(mergedRegion().querySelector("p")).toBeNull();

  await pickMergedRange("2d");
  expect(within(mergedRange()).getByRole("button", { name: "2d" }).getAttribute("aria-pressed")).toBe("true");
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("2");
  expect(mergedEntries()).toEqual([["HOLO-951", "11:15"], ["HOLO-950", "Tue 14:05"]]);
  expect(within(mergedRegion()).queryByRole("alert")).toBeNull();

  await pickMergedRange("7d");
  expect(within(mergedRange()).getByRole("button", { name: "7d" }).getAttribute("aria-pressed")).toBe("true");
  expect(mergedRegion().querySelector("[data-count]")!.textContent).toBe("3");
  expect(mergedEntries()).toEqual([["HOLO-951", "11:15"], ["HOLO-950", "Tue 14:05"], ["HOLO-949", "Fri 09:30"]]);
  expect(within(mergedRegion()).queryByRole("alert")).toBeNull();
  cleanup();

  await mountWeek("#/", freshDown(() => new Response("unavailable", { status: 503 })));
  expect(within(mergedRange()).getByRole("button", { name: "Today" }).getAttribute("aria-pressed")).toBe("true");
  await pickMergedRange("7d");
  expect(mergedRegion().querySelector("[data-count]")).toBeNull();
  expect(within(mergedRegion()).queryByText("Nothing merged in the last 7 days.")).toBeNull();
  expect(within(mergedRegion()).getByRole("alert").textContent).toBe("Could not load merge history.");
});
