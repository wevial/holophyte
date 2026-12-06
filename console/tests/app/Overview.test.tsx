import { afterAll, afterEach, beforeAll, expect, setSystemTime, test } from "bun:test";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { onlineManager, QueryClientProvider } from "@tanstack/react-query";
import { POLL_INTERVAL_MS, type Fetch } from "../../src/lib/poll";
import { BAND_HEIGHT_PX } from "../../src/app/components/Haze";
import { consoleQueryClient } from "../../src/app/fleet";
import { ConsoleApp } from "../../src/app/router";
import type { ShippedRow, Status } from "../../src/lib/contract.gen";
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
  onlineManager.setOnline(true);
  setSystemTime();
  cleanup();
  localStorage.clear();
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

test("with twelve merges today, Merged lists the ten newest and a 2 more link to Runs filtered to merged runs started today", async () => {
  const merges = [11, 18, 14, 21, 12, 19, 16, 22, 13, 20, 15, 17].map((n) => merged(n, `DEMO-${n}`, NOW - (23 - n) * 10 * MINUTE));
  await mount("#/", fleet({ items: [], shipped: merges }, { items: [] }));
  expect(mergedTickets()).toEqual(ticketSeq("DEMO", 22, 10, -1));
  const more = within(mergedRegion()).getByRole("link", { name: "2 more" });
  await act(async () => {
    fireEvent.click(more);
  });
  for (let round = 0; round < 4; round += 1) await act(settle);
  expect(window.location.hash).toBe("#/runs?state=merged&range=today");
  expect(screen.getByRole("heading", { level: 1, name: "Runs" })).toBeTruthy();
});

test("on a picked project, the more link counts that project's merges and keeps the scope on Runs", async () => {
  await mount("#/?project=demo", fleet({ items: [], shipped: mergesOn(20, "DEMO", 12, NOW - 10 * MINUTE) }, { items: [], shipped: mergesOn(20, "WRITER", 4, NOW - 10 * MINUTE) }));
  const more = within(mergedRegion()).getByRole("link", { name: "2 more" });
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
    const params = new URL(url).searchParams;
    const before = params.get("before");
    const at = before == null ? 0 : own.findIndex((page) => String(page.at(-1)?.id) === before) + 1;
    const page = own[at] ?? [];
    return Response.json({ rows: page, next_before: at < own.length - 1 ? page.at(-1)!.id : null, limit: Number(params.get("limit")) || 200 });
  };
}

const mergesOn = (first: number, ticket: string, count: number, endedMs: number) =>
  Array.from({ length: count }, (_, index) => merged(first + index, `${ticket}-${first + index}`, endedMs - index * MINUTE));
const ticketSeq = (prefix: string, start: number, count: number, step = 1) =>
  Array.from({ length: count }, (_, index) => `${prefix}-${start + index * step}`);

async function mountWeek(hash: string, fetchImpl: Fetch, now = WEDNESDAY) {
  window.location.hash = hash;
  const fake = fakeDeps(fetchImpl);
  fake.clock.now = now;
  const client = consoleQueryClient();
  render(
    <QueryClientProvider client={client}>
      <ConsoleApp base={DEMO} pollDeps={fake.deps} />
    </QueryClientProvider>,
  );
  for (let round = 0; round < 6; round += 1) await act(settle);
  return { client };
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
const mergedRangeGroup = () => within(mergedRegion()).getByRole("group", { name: "Merged range" });
const mergedTickets = () => [...mergedRegion().querySelectorAll("li[data-merge]")].map((row) => row.getAttribute("data-merge"));
const mergedTimes = () => [...mergedRegion().querySelectorAll("li[data-merge]")].map((row) => [row.getAttribute("data-merge"), row.querySelector("time")?.textContent]);

async function pickMergedRange(label: "Today" | "2d" | "7d") {
  await act(async () => void fireEvent.click(within(mergedRangeGroup()).getByRole("button", { name: label })));
  for (let round = 0; round < 6; round += 1) await act(settle);
}

async function pickProject(name: string) {
  fireEvent.click(screen.getByRole("button", { name: /Switch project$/ }));
  await act(settle);
  fireEvent.click(screen.getByRole("option", { name }));
  for (let round = 0; round < 6; round += 1) await act(settle);
}

const clickShowMore = () => act(async () => void fireEvent.click(within(mergedRegion()).getByRole("button", { name: "Show more" })));

test("Merged opens with Today pressed in a Merged range group of Today, 2d and 7d, lists today's merges, and resets to Today on reopen", async () => {
  const fetchImpl = weekFleet({ [DEMO]: [[merged(30, "HOLO-30", on(14, 14, 5)), merged(29, "HOLO-29", on(13, 10, 15))]] });
  await mountWeek("#/", fetchImpl);

  const buttons = within(mergedRangeGroup()).getAllByRole("button");
  expect(buttons.map((button) => [button.textContent, button.getAttribute("aria-pressed")])).toEqual([
    ["Today", "true"],
    ["2d", "false"],
    ["7d", "false"],
  ]);
  expect(mergedRegion().querySelector("[data-count]")?.textContent).toBe("1");
  expect(mergedTickets()).toEqual(["HOLO-30"]);

  await pickMergedRange("7d");
  expect(within(mergedRangeGroup()).getAllByRole("button").map((button) => button.getAttribute("aria-pressed"))).toEqual(["false", "false", "true"]);
  expect(mergedTickets()).toEqual(["HOLO-30", "HOLO-29"]);
  cleanup();

  await mountWeek("#/", fetchImpl);
  expect(within(mergedRangeGroup()).getByRole("button", { name: "Today" }).getAttribute("aria-pressed")).toBe("true");
  expect(mergedTickets()).toEqual(["HOLO-30"]);
});

test("picking 2d and 7d filters merges across hosts and pages newest first, keeps the header merged today count on today, and respects project scope", async () => {
  const pages = {
    [DEMO]: [
      [merged(30, "HOLO-30", on(14, 14, 5))],
      [merged(25, "HOLO-25", on(9, 11, 20)), merged(24, "HOLO-24", on(7, 23, 59))],
    ],
    [WRITER]: [[merged(19, "CROTON-19", on(13, 16, 30))]],
  };
  await mountWeek("#/", weekFleet(pages));
  for (const [label, tickets, count] of [
    ["Today", ["HOLO-30"], "1"],
    ["2d", ["HOLO-30", "CROTON-19"], "2"],
    ["7d", ["HOLO-30", "CROTON-19", "HOLO-25"], "3"],
  ] as const) {
    if (label !== "Today") await pickMergedRange(label);
    expect(mergedTickets()).toEqual([...tickets]);
    expect(mergedRegion().querySelector("[data-count]")?.textContent).toBe(count);
    expect(screen.getByRole("img", { name: "1 merged today" })).toBeTruthy();
  }
  cleanup();

  await mountWeek("#/?project=holophyte", weekFleet(pages));
  await pickMergedRange("7d");
  expect(mergedTickets()).toEqual(["HOLO-30", "HOLO-25"]);
  expect(mergedRegion().querySelector("[data-count]")?.textContent).toBe("2");
});

test("a merge from today shows its clock time alone while merges from before today show their short weekday and clock time", async () => {
  await mountWeek("#/", weekFleet({
    [DEMO]: [[
      merged(30, "HOLO-30", on(14, 14, 5)),
      merged(29, "HOLO-29", on(13, 9, 5)),
      merged(28, "HOLO-28", on(9, 14, 5)),
    ]],
  }));

  expect(mergedTimes()).toEqual([["HOLO-30", "14:05"]]);

  await pickMergedRange("7d");
  expect(mergedTimes()).toEqual([
    ["HOLO-30", "14:05"],
    ["HOLO-29", "Tue 09:05"],
    ["HOLO-28", "Fri 14:05"],
  ]);
});

test("with more than ten merges in a range, Merged lists the ten newest and its N more link targets Runs with state merged and that range", async () => {
  const fetchImpl = weekFleet({
    [DEMO]: [[...mergesOn(41, "HOLO", 11, on(14, 14, 40)), merged(40, "HOLO-40", on(13, 16, 0)), merged(39, "HOLO-39", on(9, 11, 0))]],
  });

  for (const { label, more, hash, runsRange } of [
    { label: "Today", more: "1 more", hash: "#/runs?state=merged&range=today", runsRange: "Range: Today" },
    { label: "2d", more: "2 more", hash: "#/runs?state=merged&range=2d", runsRange: "Range: 2 days" },
    { label: "7d", more: "3 more", hash: "#/runs?state=merged&range=7d", runsRange: "Range: 7 days" },
  ] as const) {
    await mountWeek("#/", fetchImpl);
    if (label !== "Today") await pickMergedRange(label);
    expect(mergedTickets()).toEqual(ticketSeq("HOLO", 41, 10));
    const link = within(mergedRegion()).getByRole("link", { name: more });
    expect(link.getAttribute("href")).toBe(`/${hash}`);
    await act(async () => void fireEvent.click(link));
    for (let round = 0; round < 4; round += 1) await act(settle);
    expect(screen.getByRole("heading", { level: 1, name: "Runs" })).toBeTruthy();
    expect(screen.getByRole("button", { name: /^Merged\b/ }).getAttribute("aria-pressed")).toBe("true");
    expect(screen.getByRole("button", { name: runsRange })).toBeTruthy();
    expect(window.location.hash).toBe(label === "7d" ? "#/runs?state=merged" : hash);
    cleanup();
  }
});

test("when a range has no merges, Merged shows that range's empty line", async () => {
  await mountWeek("#/", weekFleet({ [DEMO]: [[merged(10, "HOLO-10", on(7, 23, 59))]] }));
  for (const [label, empty] of [
    ["Today", "Nothing merged yet today."],
    ["2d", "Nothing merged in the last 2 days."],
    ["7d", "Nothing merged in the last 7 days."],
  ] as const) {
    if (label !== "Today") await pickMergedRange(label);
    expect(within(mergedRegion()).getByText(empty)).toBeTruthy();
    expect(mergedRegion().querySelector("[data-count]")?.textContent).toBe("0");
    expect(within(mergedRegion()).queryByRole("link", { name: /more$/ })).toBeNull();
  }
});

test("on Today during a first-load status failure, Merged still shows the N more link when shipped returns more than ten merges", async () => {
  const merges = mergesOn(51, "HOLO", 11, on(14, 14, 40));
  await mountWeek("#/", async (url) => {
    if (url === `${DEMO}/peers`) return Response.json({ self: "writer-host:7710", peers: [] });
    if (url === `${DEMO}/status`) return new Response("unavailable", { status: 503 });
    if (url.startsWith(`${DEMO}/shipped?`)) return Response.json({ rows: merges, next_before: null, limit: 50 });
    return new Response("not found", { status: 404 });
  });
  expect(screen.getByText("Asking writer-host for its projects…")).toBeTruthy();
  expect(mergedRegion().querySelector("[data-count]")).toBeNull();
  const link = within(mergedRegion()).getByRole("link", { name: "1 more" });
  expect(link.getAttribute("href")).toBe("/#/runs?state=merged&range=today");
});

test("Merged's header wraps its overflow link and range control, and merge rows keep the compact 720px grid while stacking below 400px", async () => {
  const merges = [
    ...mergesOn(61, "HOLO", 9, on(14, 14, 40)),
    { ...merged(60, "HOLO-60", on(13, 9, 5)), pr_url: null, merge_sha: "3c9a2f1d0e4b5a6978877665544332211aabbccd", commit_url: null },
    merged(59, "HOLO-59", on(12, 11, 0)),
  ];
  await mountWeek("#/", weekFleet({ [DEMO]: [merges] }));
  await pickMergedRange("7d");

  const region = mergedRegion();
  const header = region.querySelector("header")!;
  const link = within(region).getByRole("link", { name: "1 more" });
  const range = mergedRangeGroup();
  expect(classes(header)).toContain("flex-wrap");
  expect([link.parentElement, range.parentElement]).toEqual([header, header]);

  const list = within(region).getByRole("list", { name: "Merged runs" });
  expect(classes(list)).toContain("@container");
  const row = region.querySelector<HTMLElement>('li[data-merge="HOLO-60"]')!;
  expect(row.querySelector("time")?.textContent).toBe("Tue 09:05");
  expect(classes(row)).toEqual(expect.arrayContaining([
    "max-[720px]:grid-cols-[16px_minmax(0,1fr)_auto]",
    "@max-[400px]:grid-cols-[16px_minmax(0,1fr)]",
  ]));
  const ticket = within(row).getByText("HOLO-60");
  expect(classes(ticket)).toEqual(expect.arrayContaining(["max-[720px]:hidden", "@max-[400px]:hidden"]));
  const meta = row.querySelector("time")!.parentElement!;
  expect(classes(meta)).toEqual(expect.arrayContaining(["@max-[400px]:col-start-2", "@max-[400px]:flex-wrap"]));
});

function gatedWeekFleet(pages: Record<string, ShippedRow[][]>) {
  const base = weekFleet(pages);
  let holding = false;
  let heldHost: string | null = null;
  const pending: (() => void)[] = [];
  return {
    fetchImpl: async (url: string, init?: RequestInit) => {
      const response = base(url, init);
      if (holding && url.includes("/shipped?limit=200") && (heldHost == null || url.startsWith(`${heldHost}/`))) {
        await new Promise<void>((resolve) => pending.push(resolve));
      }
      return response;
    },
    hold: (host?: string) => {
      holding = true;
      heldHost = host ?? null;
    },
    release: async () => {
      holding = false;
      heldHost = null;
      while (pending.length > 0) pending.shift()!();
      for (let round = 0; round < 6; round += 1) await act(settle);
    },
  };
}

test("picking 2d keeps Today's rows listed until the 2d fetch answers, hiding the count and overflow link until it settles", async () => {
  const gate = gatedWeekFleet({
    [DEMO]: [[merged(30, "HOLO-30", on(14, 14, 5))]],
    [WRITER]: [mergesOn(19, "CROTON", 11, on(13, 16, 30))],
  });
  await mountWeek("#/", gate.fetchImpl);
  expect(mergedTickets()).toEqual(["HOLO-30"]);
  expect(mergedRegion().querySelector("[data-count]")?.textContent).toBe("1");

  gate.hold(DEMO);
  await pickMergedRange("2d");
  expect(mergedTickets()).toEqual(["HOLO-30"]);
  expect(within(mergedRegion()).queryByText("Nothing merged in the last 2 days.")).toBeNull();
  expect(mergedRegion().querySelector("[data-count]")).toBeNull();
  expect(within(mergedRegion()).queryByRole("link", { name: /more$/ })?.textContent ?? null).toBeNull();
  expect(within(mergedRegion()).queryByRole("button", { name: "Show more" })).toBeNull();

  await gate.release();
  expect(mergedTickets()).toEqual(["HOLO-30", ...ticketSeq("CROTON", 19, 9)]);
  expect(mergedRegion().querySelector("[data-count]")?.textContent).toBe("12");
  expect(within(mergedRegion()).getByRole("link", { name: "2 more" })).toBeTruthy();
});

test("switching from 7d to 2d while the 2d fetch is pending keeps only the listed rows inside the 2d window", async () => {
  const gate = gatedWeekFleet({
    [DEMO]: [[
      merged(30, "HOLO-30", on(14, 14, 5)),
      merged(25, "HOLO-25", on(12, 23, 59)),
    ]],
    [WRITER]: [[merged(19, "CROTON-19", on(13, 0, 0))]],
  });
  await mountWeek("#/", gate.fetchImpl);
  await pickMergedRange("7d");
  expect(mergedTickets()).toEqual(["HOLO-30", "CROTON-19", "HOLO-25"]);
  expect(mergedRegion().querySelector("[data-count]")?.textContent).toBe("3");

  gate.hold();
  await pickMergedRange("2d");
  expect(mergedTickets()).toEqual(["HOLO-30", "CROTON-19"]);
  expect(mergedRegion().querySelector("[data-count]")).toBeNull();
  expect(within(mergedRegion()).queryByText("Nothing merged in the last 2 days.")).toBeNull();

  await gate.release();
  expect(mergedTickets()).toEqual(["HOLO-30", "CROTON-19"]);
  expect(mergedRegion().querySelector("[data-count]")?.textContent).toBe("2");
});

test("switching project scope while a range fetch is pending does not reveal rows that were below the ten-row limit", async () => {
  const gate = gatedWeekFleet({
    [DEMO]: [mergesOn(30, "HOLO", 10, on(14, 14, 5))],
    [WRITER]: [[merged(19, "CROTON-19", on(13, 14, 0))]],
  });
  await mountWeek("#/", gate.fetchImpl);
  await pickMergedRange("7d");
  const topTen = ticketSeq("HOLO", 30, 10);
  expect(mergedTickets()).toEqual(topTen);

  gate.hold();
  await pickMergedRange("2d");
  expect(mergedTickets()).toEqual(topTen);

  await pickProject("croton");
  expect(mergedTickets()).toEqual([]);
  expect(mergedRegion().querySelector("[data-count]")).toBeNull();
  expect(within(mergedRegion()).queryByText("Nothing merged in the last 2 days.")).toBeNull();

  await gate.release();
  expect(mergedTickets()).toEqual(["CROTON-19"]);
  expect(mergedRegion().querySelector("[data-count]")?.textContent).toBe("1");
});

test("revisiting a stale, empty 2d range from Today or 7d keeps the filtered visible rows while the refresh is pending", async () => {
  for (const from of ["Today", "7d"] as const) {
    const demoRows: ShippedRow[] = [merged(25, "HOLO-25", on(11, 10, 0))];
    const gate = gatedWeekFleet({ [DEMO]: [demoRows] });
    const { client } = await mountWeek("#/", gate.fetchImpl);

    await pickMergedRange("2d");
    expect(mergedRegion().querySelector("[data-count]")?.textContent).toBe("0");
    expect(within(mergedRegion()).getByText("Nothing merged in the last 2 days.")).toBeTruthy();

    await pickMergedRange(from);
    demoRows.unshift(merged(30, "HOLO-30", on(14, 14, 5)));
    setSystemTime(new Date(Date.now() + POLL_INTERVAL_MS + 1000));
    await act(() => client.refetchQueries({ queryKey: ["route", DEMO, from === "Today" ? "/shipped?limit=50" : "/shipped?limit=200"], type: "active" }));
    for (let round = 0; round < 4; round += 1) await act(settle);
    expect(mergedTickets()).toEqual(from === "Today" ? ["HOLO-30"] : ["HOLO-30", "HOLO-25"]);

    gate.hold();
    await pickMergedRange("2d");
    expect(mergedTickets()).toEqual(["HOLO-30"]);
    expect(mergedRegion().querySelector("[data-count]")).toBeNull();
    expect(within(mergedRegion()).queryByText("Nothing merged in the last 2 days.")).toBeNull();

    await gate.release();
    expect(mergedTickets()).toEqual(["HOLO-30"]);
    expect(mergedRegion().querySelector("[data-count]")?.textContent).toBe("1");

    setSystemTime();
    cleanup();
  }
});

test("revisiting a stale, empty 2d range from Today or 7d while offline keeps the filtered visible rows while paused and until the resumed request answers", async () => {
  for (const from of ["Today", "7d"] as const) {
    const demoRows: ShippedRow[] = [merged(25, "HOLO-25", on(11, 10, 0))];
    const gate = gatedWeekFleet({ [DEMO]: [demoRows] });
    const { client } = await mountWeek("#/", gate.fetchImpl);

    await pickMergedRange("2d");
    expect(mergedRegion().querySelector("[data-count]")?.textContent).toBe("0");
    expect(within(mergedRegion()).getByText("Nothing merged in the last 2 days.")).toBeTruthy();

    await pickMergedRange(from);
    demoRows.unshift(merged(30, "HOLO-30", on(14, 14, 5)));
    setSystemTime(new Date(Date.now() + POLL_INTERVAL_MS + 1000));
    await act(() => client.refetchQueries({ queryKey: ["route", DEMO, from === "Today" ? "/shipped?limit=50" : "/shipped?limit=200"], type: "active" }));
    for (let round = 0; round < 4; round += 1) await act(settle);
    expect(mergedTickets()).toEqual(from === "Today" ? ["HOLO-30"] : ["HOLO-30", "HOLO-25"]);

    await act(async () => void onlineManager.setOnline(false));
    await pickMergedRange("2d");
    expect(mergedTickets()).toEqual(["HOLO-30"]);
    expect(mergedRegion().querySelector("[data-count]")).toBeNull();
    expect(within(mergedRegion()).queryByText("Nothing merged in the last 2 days.")).toBeNull();

    demoRows.splice(1, 0, merged(29, "HOLO-29", on(13, 16, 30)));
    gate.hold();
    await act(async () => void onlineManager.setOnline(true));
    for (let round = 0; round < 6; round += 1) await act(settle);
    expect(mergedTickets()).toEqual(["HOLO-30"]);
    expect(mergedRegion().querySelector("[data-count]")).toBeNull();
    expect(within(mergedRegion()).queryByText("Nothing merged in the last 2 days.")).toBeNull();

    await gate.release();
    expect(mergedTickets()).toEqual(["HOLO-30", "HOLO-29"]);
    expect(mergedRegion().querySelector("[data-count]")?.textContent).toBe("2");

    onlineManager.setOnline(true);
    setSystemTime();
    cleanup();
  }
});

test("switching to a wider range while a narrower range is still pending keeps only the rows visible immediately before the new selection", async () => {
  const gate = gatedWeekFleet({
    [DEMO]: [[
      merged(30, "HOLO-30", on(14, 14, 5)),
      merged(25, "HOLO-25", on(11, 10, 0)),
    ]],
    [WRITER]: [[merged(19, "CROTON-19", on(13, 16, 30))]],
  });
  await mountWeek("#/?project=holophyte", gate.fetchImpl);
  await pickMergedRange("7d");
  expect(mergedTickets()).toEqual(["HOLO-30", "HOLO-25"]);

  gate.hold();
  await pickMergedRange("2d");
  expect(mergedTickets()).toEqual(["HOLO-30"]);

  await pickProject("All projects");

  await pickMergedRange("7d");
  expect(mergedTickets()).toEqual(["HOLO-30"]);
  expect(mergedRegion().querySelector("[data-count]")).toBeNull();

  await gate.release();
  expect(mergedTickets()).toEqual(["HOLO-30", "CROTON-19", "HOLO-25"]);
  expect(mergedRegion().querySelector("[data-count]")?.textContent).toBe("3");
});

test("pointing at or focusing an unpicked range prefetches its /shipped queries for each answering host, so picking it sends no second request", async () => {
  const asked: string[] = [];
  const base = weekFleet({
    [DEMO]: [
      [merged(30, "HOLO-30", on(14, 14, 5))],
      [merged(25, "HOLO-25", on(9, 11, 20)), merged(24, "HOLO-24", on(7, 23, 59))],
    ],
    [WRITER]: [[merged(19, "CROTON-19", on(13, 16, 30))]],
    [LOTUS]: [[merged(70, "LOTUS-70", on(13, 12, 0))]],
  }, asked);
  await mountWeek("#/", async (url, init) => (url === `${LOTUS}/status` ? new Response("unavailable", { status: 503 }) : base(url, init)));
  expect(mergedTickets()).toEqual(["HOLO-30"]);
  asked.length = 0;

  const expected = [
    `${DEMO}/shipped?limit=200`,
    `${WRITER}/shipped?limit=200`,
    `${DEMO}/shipped?limit=200&before=30`,
  ];
  for (const [label, preview, before, tickets, empty] of [
    ["7d", (button: HTMLElement) => fireEvent.pointerEnter(button, { pointerType: "mouse" }), "Today", ["HOLO-30", "CROTON-19", "HOLO-25"], "Nothing merged in the last 7 days."],
    ["2d", (button: HTMLElement) => fireEvent.focus(button), "7d", ["HOLO-30", "CROTON-19"], "Nothing merged in the last 2 days."],
  ] as const) {
    const prior = mergedTickets();
    await act(async () => void preview(within(mergedRangeGroup()).getByRole("button", { name: label })));
    for (let round = 0; round < 6; round += 1) await act(settle);
    expect(within(mergedRangeGroup()).getByRole("button", { name: before }).getAttribute("aria-pressed")).toBe("true");
    expect(mergedTickets()).toEqual(prior);
    expect(asked).toEqual(expected);

    asked.length = 0;
    await act(async () => void fireEvent.click(within(mergedRangeGroup()).getByRole("button", { name: label })));
    expect(mergedTickets()).toEqual([...tickets]);
    expect(mergedRegion().querySelector("[data-count]")?.textContent).toBe(String(tickets.length));
    expect(within(mergedRegion()).queryByText(empty)).toBeNull();
    for (let round = 0; round < 6; round += 1) await act(settle);
    expect(asked).toEqual([]);
  }
});

test("with fourteen merges today, Merged lists the ten newest with a 4 more link and Show more button, and pressing Show more lists all fourteen newest first and removes both", async () => {
  const merges = [4, 11, 1, 14, 7, 2, 13, 9, 5, 12, 3, 10, 6, 8].map((n) => merged(100 + n, `DEMO-${100 + n}`, NOW - (15 - n) * 10 * MINUTE));
  await mount("#/", fleet({ items: [], shipped: merges }, { items: [] }));

  const region = within(mergedRegion());
  expect(mergedTickets()).toEqual(ticketSeq("DEMO", 114, 10, -1));
  expect(region.getByRole("link", { name: "4 more" })).toBeTruthy();
  expect(region.getByRole("list", { name: "Merged runs" }).compareDocumentPosition(region.getByRole("button", { name: "Show more" })) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();

  await clickShowMore();
  expect(mergedTickets()).toEqual(ticketSeq("DEMO", 114, 14, -1));
  expect(region.queryByRole("button", { name: "Show more" })).toBeNull();
  expect(region.queryByRole("link", { name: /more$/ })).toBeNull();
});

test("with twenty-five merges in 7d, Show more reveals ten at a time, and picking Today or another project resets Merged to ten rows", async () => {
  await mountWeek("#/", weekFleet({ [DEMO]: [[...mergesOn(101, "HOLO", 12, on(14, 14, 40)), ...mergesOn(120, "HOLO", 5, on(11, 15, 0))]], [WRITER]: [mergesOn(201, "CROTON", 8, on(12, 16, 0))] }));

  const region = within(mergedRegion());
  const firstTen = ticketSeq("HOLO", 101, 10);
  await pickMergedRange("7d");
  expect(mergedTickets()).toEqual(firstTen);
  expect(region.getByRole("link", { name: "15 more" })).toBeTruthy();

  await clickShowMore();
  expect(mergedTickets()).toEqual([...ticketSeq("HOLO", 101, 12), ...ticketSeq("CROTON", 201, 8)]);
  expect(region.getByRole("link", { name: "5 more" })).toBeTruthy();

  await pickMergedRange("Today");
  expect(mergedTickets()).toEqual(firstTen);
  expect(region.getByRole("link", { name: "2 more" })).toBeTruthy();

  await pickMergedRange("7d");
  expect(mergedTickets()).toEqual(firstTen);
  await clickShowMore();
  expect(mergedTickets()).toHaveLength(20);

  await pickProject("holophyte");
  expect(mergedTickets()).toEqual(firstTen);
  expect(region.getByRole("link", { name: "7 more" })).toBeTruthy();
});

test("after expanding Merged to twenty rows, switching to a pending range keeps only ten held rows and hides Show more until the fetch settles", async () => {
  const gate = gatedWeekFleet({
    [DEMO]: [[...mergesOn(101, "HOLO", 12, on(14, 14, 40)), ...mergesOn(120, "HOLO", 5, on(11, 15, 0))]],
    [WRITER]: [mergesOn(201, "CROTON", 11, on(13, 16, 0))],
  });
  await mountWeek("#/", gate.fetchImpl);

  const region = within(mergedRegion());
  const firstTen = ticketSeq("HOLO", 101, 10);
  await pickMergedRange("7d");
  await clickShowMore();
  expect(mergedTickets()).toEqual([...ticketSeq("HOLO", 101, 12), ...ticketSeq("CROTON", 201, 8)]);

  gate.hold(DEMO);
  await pickMergedRange("2d");
  expect(mergedTickets()).toEqual(firstTen);
  expect(mergedRegion().querySelector("[data-count]")).toBeNull();
  expect(region.queryByRole("button", { name: "Show more" })).toBeNull();
  expect(region.queryByRole("link", { name: /more$/ })).toBeNull();

  await gate.release();
  expect(mergedTickets()).toEqual(firstTen);
  expect(mergedRegion().querySelector("[data-count]")?.textContent).toBe("23");
  expect(region.getByRole("button", { name: "Show more" })).toBeTruthy();
  expect(region.getByRole("link", { name: "13 more" })).toBeTruthy();
});

const withMergedRows = (base: Fetch, merged_rows: 5 | 10 | 20 | "all" | null): Fetch =>
  async (url, init) => (url === `${DEMO}/prefs` ? Response.json({ day_log: null, merged_rows, updated_ms: null }) : base(url, init));

test("with fourteen merges today and merged_rows of all in prefs, Merged lists all fourteen with no Show more button or more link", async () => {
  const merges = [4, 11, 1, 14, 7, 2, 13, 9, 5, 12, 3, 10, 6, 8].map((n) => merged(100 + n, `DEMO-${100 + n}`, NOW - (15 - n) * 10 * MINUTE));
  await mount("#/", withMergedRows(fleet({ items: [], shipped: merges }, { items: [] }), "all"));

  const region = within(mergedRegion());
  expect(mergedTickets()).toEqual(ticketSeq("DEMO", 114, 14, -1));
  expect(region.queryByRole("button", { name: "Show more" })).toBeNull();
  expect(region.queryByRole("link", { name: /more$/ })).toBeNull();
});

test("with fourteen merges today and merged_rows of 5 in prefs, Merged lists five and Show more reveals five more each press", async () => {
  const merges = [4, 11, 1, 14, 7, 2, 13, 9, 5, 12, 3, 10, 6, 8].map((n) => merged(100 + n, `DEMO-${100 + n}`, NOW - (15 - n) * 10 * MINUTE));
  await mount("#/", withMergedRows(fleet({ items: [], shipped: merges }, { items: [] }), 5));

  const region = within(mergedRegion());
  expect(mergedTickets()).toEqual(ticketSeq("DEMO", 114, 5, -1));
  expect(region.getByRole("link", { name: "9 more" })).toBeTruthy();
  expect(region.getByRole("button", { name: "Show more" })).toBeTruthy();

  await clickShowMore();
  expect(mergedTickets()).toEqual(ticketSeq("DEMO", 114, 10, -1));
  expect(region.getByRole("link", { name: "4 more" })).toBeTruthy();
  expect(region.getByRole("button", { name: "Show more" })).toBeTruthy();

  await clickShowMore();
  expect(mergedTickets()).toEqual(ticketSeq("DEMO", 114, 14, -1));
  expect(region.queryByRole("button", { name: "Show more" })).toBeNull();
  expect(region.queryByRole("link", { name: /more$/ })).toBeNull();
});

test("with fifty-one merges today across two /shipped pages and merged_rows of all, Merged lists all fifty-one with no Show more button or more link", async () => {
  const asked: string[] = [];
  const firstPage = mergesOn(201, "HOLO", 50, on(14, 14, 50));
  const secondPage = [merged(251, "HOLO-251", on(14, 14, 0)), ...mergesOn(252, "HOLO", 49, on(13, 23, 55))];
  const thirdPage = [merged(301, "HOLO-301", on(12, 12, 0))];
  await mountWeek("#/", withMergedRows(weekFleet({ [DEMO]: [firstPage, secondPage, thirdPage] }, asked), "all"));

  const region = within(mergedRegion());
  expect(mergedTickets()).toEqual(ticketSeq("HOLO", 201, 51));
  expect(mergedRegion().querySelector("[data-count]")?.textContent).toBe("51");
  expect(screen.getByRole("img", { name: "51 merged today" })).toBeTruthy();
  expect(region.queryByRole("button", { name: "Show more" })).toBeNull();
  expect(region.queryByRole("link", { name: /more$/ })).toBeNull();
  expect(asked.filter((url) => url.startsWith(`${DEMO}/shipped?limit=50`))).toEqual([
    `${DEMO}/shipped?limit=50`,
    `${DEMO}/shipped?limit=50&before=250`,
  ]);
});

test("a failed /shipped continuation on refresh shows newly fetched merges alongside cached rows beyond the last successful page", async () => {
  const asked: string[] = [];
  const allRows: ShippedRow[] = [
    ...mergesOn(201, "HOLO", 50, on(14, 14, 50)),
    merged(251, "HOLO-251", on(14, 14, 0)),
    ...mergesOn(252, "HOLO", 49, on(13, 23, 55)),
  ];
  const pagesFor = (): ShippedRow[][] => [allRows.slice(0, 50), allRows.slice(50)];
  let failContinuation = false;
  const { client } = await mountWeek("#/", withMergedRows(async (url, init) => {
    if (failContinuation && url.startsWith(`${DEMO}/shipped?limit=50&before=`)) {
      asked.push(url);
      return new Response("unavailable", { status: 503 });
    }
    return weekFleet({ [DEMO]: pagesFor() }, asked)(url, init);
  }, "all"));
  expect(mergedTickets()).toEqual(ticketSeq("HOLO", 201, 51));

  asked.length = 0;
  failContinuation = true;
  allRows.unshift(merged(301, "HOLO-301", on(14, 14, 51)));
  await act(() => client.refetchQueries({ queryKey: ["route", DEMO, "/shipped?limit=50"], type: "active" }));
  for (let round = 0; round < 4; round += 1) await act(settle);

  expect(asked.filter((url) => url.startsWith(`${DEMO}/shipped?limit=50`))).toEqual([
    `${DEMO}/shipped?limit=50`,
    `${DEMO}/shipped?limit=50&before=249`,
  ]);
  expect(mergedTickets()).toEqual(["HOLO-301", ...ticketSeq("HOLO", 201, 51)]);
  expect(mergedRegion().querySelector("[data-count]")?.textContent).toBe("52");
  expect(screen.getByRole("img", { name: "52 merged today" })).toBeTruthy();
  expect(within(mergedRegion()).queryByText("Nothing merged yet today.")).toBeNull();

  asked.length = 0;
  allRows.unshift(merged(302, "HOLO-302", on(14, 14, 52)));
  await act(() => client.refetchQueries({ queryKey: ["route", DEMO, "/shipped?limit=50"], type: "active" }));
  for (let round = 0; round < 4; round += 1) await act(settle);

  expect(asked.filter((url) => url.startsWith(`${DEMO}/shipped?limit=50`))).toEqual([
    `${DEMO}/shipped?limit=50`,
    `${DEMO}/shipped?limit=50&before=248`,
  ]);
  expect(mergedTickets()).toEqual(["HOLO-302", "HOLO-301", ...ticketSeq("HOLO", 201, 51)]);
  expect(mergedRegion().querySelector("[data-count]")?.textContent).toBe("53");
  expect(screen.getByRole("img", { name: "53 merged today" })).toBeTruthy();
});

test("on a cold load, a slow /shipped continuation shows the first page of Today merges instead of the empty state while pending", async () => {
  const firstPage = mergesOn(201, "HOLO", 50, on(14, 14, 50));
  const secondPage = [merged(251, "HOLO-251", on(14, 14, 0)), ...mergesOn(252, "HOLO", 49, on(13, 23, 55))];
  const base = withMergedRows(weekFleet({ [DEMO]: [firstPage, secondPage] }), "all");
  let releaseContinuation!: () => void;
  const continuationGate = new Promise<void>((resolve) => {
    releaseContinuation = resolve;
  });
  await mountWeek("#/", async (url, init) => {
    if (url === `${DEMO}/shipped?limit=50&before=250`) await continuationGate;
    return base(url, init);
  });

  expect(mergedTickets()).toEqual(ticketSeq("HOLO", 201, 50));
  expect(mergedRegion().querySelector("[data-count]")?.textContent).toBe("50");
  expect(screen.getByRole("img", { name: "50 merged today" })).toBeTruthy();
  expect(within(mergedRegion()).queryByText("Nothing merged yet today.")).toBeNull();

  releaseContinuation();
  for (let round = 0; round < 4; round += 1) await act(settle);

  expect(mergedTickets()).toEqual(ticketSeq("HOLO", 201, 51));
  expect(mergedRegion().querySelector("[data-count]")?.textContent).toBe("51");
  expect(screen.getByRole("img", { name: "51 merged today" })).toBeTruthy();
});

test("a failed /shipped continuation on first load keeps the already fetched Today page visible until a later refresh succeeds", async () => {
  const firstPage = mergesOn(201, "HOLO", 50, on(14, 14, 50));
  const secondPage = [merged(251, "HOLO-251", on(14, 14, 0)), ...mergesOn(252, "HOLO", 49, on(13, 23, 55))];
  const base = withMergedRows(weekFleet({ [DEMO]: [firstPage, secondPage] }), "all");
  let failContinuation = true;
  const { client } = await mountWeek("#/", async (url, init) => {
    if (failContinuation && url === `${DEMO}/shipped?limit=50&before=250`) return new Response("unavailable", { status: 503 });
    return base(url, init);
  });

  expect(mergedTickets()).toEqual(ticketSeq("HOLO", 201, 50));
  expect(mergedRegion().querySelector("[data-count]")?.textContent).toBe("50");
  expect(within(mergedRegion()).queryByText("Nothing merged yet today.")).toBeNull();

  failContinuation = false;
  await act(() => client.refetchQueries({ queryKey: ["route", DEMO, "/shipped?limit=50"], type: "active" }));
  for (let round = 0; round < 4; round += 1) await act(settle);

  expect(mergedTickets()).toEqual(ticketSeq("HOLO", 201, 51));
  expect(mergedRegion().querySelector("[data-count]")?.textContent).toBe("51");
});

test("in 7d with forty-one merges, merged_rows of 20 pages twenty at a time and merged_rows of all lists every row with no Show more button", async () => {
  const base = weekFleet({
    [DEMO]: [[...mergesOn(101, "HOLO", 16, on(14, 14, 40)), ...mergesOn(120, "HOLO", 10, on(11, 15, 0))]],
    [WRITER]: [mergesOn(201, "CROTON", 15, on(12, 16, 0))],
  });
  const allFortyOne = [...ticketSeq("HOLO", 101, 16), ...ticketSeq("CROTON", 201, 15), ...ticketSeq("HOLO", 120, 10)];

  await mountWeek("#/", withMergedRows(base, 20));
  const region20 = within(mergedRegion());
  await pickMergedRange("7d");
  expect(mergedTickets()).toEqual(allFortyOne.slice(0, 20));
  expect(region20.getByRole("link", { name: "21 more" })).toBeTruthy();

  await clickShowMore();
  expect(mergedTickets()).toEqual(allFortyOne.slice(0, 40));
  expect(region20.getByRole("link", { name: "1 more" })).toBeTruthy();
  expect(region20.getByRole("button", { name: "Show more" })).toBeTruthy();

  await clickShowMore();
  expect(mergedTickets()).toEqual(allFortyOne);
  expect(region20.queryByRole("button", { name: "Show more" })).toBeNull();
  expect(region20.queryByRole("link", { name: /more$/ })).toBeNull();
  cleanup();

  await mountWeek("#/", withMergedRows(base, "all"));
  const regionAll = within(mergedRegion());
  await pickMergedRange("7d");
  expect(mergedTickets()).toEqual(allFortyOne);
  expect(regionAll.queryByRole("button", { name: "Show more" })).toBeNull();
  expect(regionAll.queryByRole("link", { name: /more$/ })).toBeNull();
});

const weekContainer = () => within(column("landed")).getByRole("heading", { name: "This week" }).closest("[data-week]")!.parentElement!;

const LOG_HEIGHT_CLASS = "min-[1200px]:h-[max(calc(var(--panel-height)-2.625rem-var(--section-top,0px)),var(--log-floor))]";
const COLUMN_TOP_CLASS = "[--column-top:min(0.875rem,calc((var(--panel-height)-2.625rem-var(--section-top,0px)-var(--log-floor))*1000))]";

test("with the header effect set to Lava, the week chart and log column start at the now column's first section, the log lifted by its taller header at 1680px, and the log height and --column-top subtract that offset from --panel-height", async () => {
  localStorage.setItem("holophyte.next.effect", "lava");
  await mount("#/", fleet({ items: [], runs: threeRuns }, { items: [] }));

  const band = screen.getByRole("main").querySelector<HTMLElement>("[data-haze]")!;
  const grid = column("now").parentElement!;
  const page = grid.parentElement!;
  const weekWrap = weekContainer();
  const mergedWrap = within(column("landed")).getByRole("region", { name: "Merged" }).parentElement!;
  const log = column("log");

  expect(band.style.height).toBe(`${BAND_HEIGHT_PX}px`);
  expect(classes(band)).not.toContain(`h-[${BAND_HEIGHT_PX}px]`);
  expect(page.style.getPropertyValue("--section-top")).toBe("calc(var(--now-head-height, 0px) + 2.5rem)");
  expect(classes(weekWrap)).toEqual(expect.arrayContaining(["min-[1200px]:mt-(--section-top)", "min-[1200px]:sticky", "min-[1200px]:top-(--column-top)"]));
  expect(classes(log)).toEqual(expect.arrayContaining(["min-[1200px]:mt-(--section-top)", "min-[1680px]:mt-[calc(var(--section-top)-(2.75rem-30px)/2)]", "min-[1200px]:sticky", "min-[1200px]:top-(--column-top)", LOG_HEIGHT_CLASS]));
  expect(classes(grid)).toContain(COLUMN_TOP_CLASS);
  expect(classes(column("now"))).not.toContain("min-[1200px]:mt-(--section-top)");
  expect(classes(mergedWrap)).not.toContain("min-[1200px]:mt-(--section-top)");
});

test("with the header effect set to none, the page sets no --section-top, neither column carries the top margin, and log height and --column-top fall back to 0px", async () => {
  localStorage.setItem("holophyte.next.effect", "none");
  await mount("#/", fleet({ items: [], runs: threeRuns }, { items: [] }));

  const grid = column("now").parentElement!;
  const page = grid.parentElement!;
  const weekWrap = weekContainer();
  const log = column("log");

  expect(screen.getByRole("main").querySelector("[data-haze]")).toBeNull();
  expect(page.style.getPropertyValue("--section-top")).toBe("");
  expect(classes(weekWrap).some((name) => name.includes("--section-top"))).toBe(false);
  expect(classes(log)).not.toContain("min-[1200px]:mt-(--section-top)");
  expect(classes(log)).toContain(LOG_HEIGHT_CLASS);
  expect(classes(grid)).toContain(COLUMN_TOP_CLASS);
});

test("the page's --now-head-height follows the measured height of the now column's header block as it resizes", async () => {
  const observed: { target: Element; fire: (height: number) => void }[] = [];
  const saved = globalThis.ResizeObserver;
  globalThis.ResizeObserver = class {
    #callback: ResizeObserverCallback;
    constructor(callback: ResizeObserverCallback) { this.#callback = callback; }
    observe(target: Element) {
      observed.push({ target, fire: (height) => this.#callback([{ target, borderBoxSize: [{ blockSize: height, inlineSize: 0 }] } as unknown as ResizeObserverEntry], this as unknown as ResizeObserver) });
    }
    unobserve() {}
    disconnect() {}
  } as unknown as typeof ResizeObserver;
  try {
    localStorage.setItem("holophyte.next.effect", "lava");
    await mount("#/", fleet({ items: [], runs: threeRuns }, { items: [] }));
    const page = column("now").parentElement!.parentElement!;
    const head = column("now").querySelector("[data-overview-head]")!.parentElement!;
    const headObserver = observed.find((entry) => entry.target === head)!;

    act(() => headObserver.fire(120));
    expect(page.style.getPropertyValue("--now-head-height")).toBe("120px");
    act(() => headObserver.fire(184));
    expect(page.style.getPropertyValue("--now-head-height")).toBe("184px");
    expect(page.style.getPropertyValue("--section-top")).toBe("calc(var(--now-head-height, 0px) + 2.5rem)");
  } finally {
    globalThis.ResizeObserver = saved;
  }
});
