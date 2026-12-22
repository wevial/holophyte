import { afterAll, afterEach, beforeAll, expect, test } from "bun:test";
import { act, cleanup, render, screen } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createHashHistory, createRootRoute, createRouter, RouterContextProvider } from "@tanstack/react-router";
import type { Status, StoryDetail } from "../../src/lib/contract.gen";
import type { Fetch } from "../../src/lib/poll";
import { StoryGraph } from "../../src/app/components/StoryGraph";
import { consoleQueryClient } from "../../src/app/fleet";
import { ConsoleApp } from "../../src/app/router";
import type { State } from "../../src/app/state";
import { arrowPath, layoutGraph, type Box, type StoryNode } from "../../src/app/story";
import { fakeDeps, peersFetch, settle } from "../harness";
import { DEMO, NOW, SERVE } from "./needsFleet";

const node = (ticket: string, depends_on: string[] = [], facts: Partial<StoryNode> = {}): StoryNode => ({
  ticket, title: `${ticket} title`, run: null, time_box_ms: null, state: "todo", word: "to do", kind: "ready", depends_on, ...facts,
});
const steps = (nodes: StoryNode[]) => layoutGraph(nodes).steps.map((step) => step.map((each) => each.ticket));

test("layoutGraph puts each node one step past its deepest dependency, in board order within a step", () => {
  const diamond = [node("A"), node("C", ["A"]), node("B", ["A"]), node("D", ["B", "C"])];
  expect(steps(diamond)).toEqual([["A"], ["C", "B"], ["D"]]);
  expect(steps([...diamond, node("E", ["A", "D"])])[3]).toEqual(["E"]);
  const cycle = [node("A", ["D"]), ...diamond.slice(1)];
  expect(steps(cycle).flat().sort()).toEqual(["A", "B", "C", "D"]);
});

test("an arrow runs from its dependency's bottom centre to the waiting card's top centre, its head pointing down", () => {
  const numbers = (text: string) => text.trim().split(/[\s,]+/).map(Number);
  const path = arrowPath({ left: 128, top: 0, width: 340, height: 112 }, { left: 524, top: 164, width: 340, height: 112 });
  const [curve, head] = path.split("M").filter(Boolean);
  const [start, ...controls] = curve!.split("C");
  expect(numbers(start!)).toEqual([298, 112]);
  expect(numbers(controls[0]!).slice(-2)).toEqual([694, 164]);
  const [armA, tip, armB] = head!.split("L").map(numbers);
  expect(tip).toEqual([694, 164]);
  for (const arm of [armA!, armB!]) expect(arm[1]).toBeLessThan(164);
  expect(armA![0]).toBeLessThan(694);
  expect(armB![0]).toBeGreaterThan(694);
});

const box = (left: number, top: number): Box => ({ left, top, width: 340, height: 112 });

function sampleArrow(d: string) {
  const [body, head] = d.split("M").filter(Boolean);
  const tokens = Array.from(body!.matchAll(/[LC]|-?\d+(?:\.\d+)?/g), (match) => match[0]);
  let [x, y] = [Number(tokens[0]), Number(tokens[1])];
  const points: [number, number][] = [[x, y]];
  for (let i = 2; i < tokens.length; ) {
    const cmd = tokens[i++]!;
    if (cmd !== "L" && cmd !== "C") throw new Error(`unexpected SVG command ${cmd}`);
    const args = tokens.slice(i, i + (cmd === "L" ? 2 : 6)).map(Number);
    i += args.length;
    const [nx, ny] = args.slice(-2) as [number, number];
    for (let s = 1; s <= 100; s += 1) {
      const t = s / 100;
      const u = 1 - t;
      points.push(
        cmd === "L"
          ? [x + (nx - x) * t, y + (ny - y) * t]
          : [
              u ** 3 * x + 3 * u * u * t * args[0]! + 3 * u * t * t * args[2]! + t ** 3 * nx,
              u ** 3 * y + 3 * u * u * t * args[1]! + 3 * u * t * t * args[3]! + t ** 3 * ny,
            ],
      );
    }
    [x, y] = [nx, ny];
  }
  const [armA, tip, armB] = head!.split("L").map((part) => part.trim().split(/[\s,]+/).map(Number) as [number, number]);
  return { points, armA: armA!, tip: tip!, armB: armB! };
}

const hitsAny = (points: [number, number][], boxes: Box[]) =>
  points.some(([x, y]) => boxes.some((b) => x >= b.left && x <= b.left + b.width && y >= b.top && y <= b.top + b.height));

test("an arrow skipping a stacked middle card runs beside it from bottom centre to top centre", () => {
  const [first, middle, third] = [box(128, 0), box(128, 164), box(128, 328)];
  const sampled = sampleArrow(arrowPath(first, third, [middle]));
  expect(sampled.points[0]).toEqual([298, 112]);
  expect(sampled.points[sampled.points.length - 1]).toEqual([298, 328]);
  expect(sampled.tip).toEqual([298, 328]);
  expect(sampled.armA[0]).toBeLessThan(298);
  expect(sampled.armB[0]).toBeGreaterThan(298);
  expect(sampled.armA[1]).toBeLessThan(328);
  expect(sampled.armB[1]).toBeLessThan(328);
  expect(hitsAny(sampled.points, [middle])).toBe(false);
});

test("an arrow blocked by the first of two cards in a middle row passes through the gap between them", () => {
  const [first, midLeft, midRight, third] = [box(128, 0), box(128, 164), box(524, 164), box(128, 328)];
  const sampled = sampleArrow(arrowPath(first, third, [midLeft, midRight]));
  expect(hitsAny(sampled.points, [midLeft, midRight])).toBe(false);
  const acrossMiddle = sampled.points.filter(([, y]) => y >= midLeft.top && y <= midLeft.top + midLeft.height);
  expect(acrossMiddle.length).toBeGreaterThan(0);
  for (const [x] of acrossMiddle) {
    expect(x).toBeGreaterThan(midLeft.left + midLeft.width);
    expect(x).toBeLessThan(midRight.left);
  }
});

test("an arrow leaving an upper wrapped card clears a card directly below it in the same step", () => {
  const [upperLeft, upperRight, lowerLeft, nextStep] = [box(128, 0), box(524, 0), box(128, 128), box(128, 292)];
  const sampled = sampleArrow(arrowPath(upperLeft, nextStep, [upperRight, lowerLeft]));
  expect(sampled.points[0]).toEqual([298, 112]);
  expect(sampled.tip).toEqual([298, 292]);
  expect(hitsAny(sampled.points, [upperRight, lowerLeft])).toBe(false);
});

test("an arrow whose direct curve crosses no other card keeps the exact direct path", () => {
  const [topRight, midLeft, botRight] = [box(524, 0), box(128, 164), box(524, 328)];
  expect(arrowPath(topRight, botRight, [midLeft])).toBe(arrowPath(topRight, botRight));
  const [from, besideTo, to] = [box(128, 0), box(128, 164), box(524, 164)];
  expect(arrowPath(from, to, [besideTo])).toBe(arrowPath(from, to));
});

test("an arrow skipping multiple rows clears every intermediate row it passes", () => {
  const [first, row1, row2Left, row2Right, fourth] = [box(128, 0), box(128, 164), box(128, 328), box(524, 328), box(128, 492)];
  const sampled = sampleArrow(arrowPath(first, fourth, [row1, row2Left, row2Right]));
  expect(sampled.points[0]).toEqual([298, 112]);
  expect(sampled.tip).toEqual([298, 492]);
  expect(hitsAny(sampled.points, [row1, row2Left, row2Right])).toBe(false);
});

test("a diagonal arrow crossing both cards of a two-card middle row still passes through the gap between them", () => {
  const rows = [4, 2, 1].map((count, step) => Array.from({ length: count }, (_, col) => box(128 + col * 396, step * 164)));
  const from = rows[0]![3]!;
  const to = rows[2]![0]!;
  const [midLeft, midRight] = rows[1]!;
  const others = rows.flat().filter((card) => card !== from && card !== to);
  const direct = sampleArrow(arrowPath(from, to));
  expect(hitsAny(direct.points, [midLeft!])).toBe(true);
  expect(hitsAny(direct.points, [midRight!])).toBe(true);
  const sampled = sampleArrow(arrowPath(from, to, others));
  expect(sampled.points[0]).toEqual([1486, 112]);
  expect(sampled.tip).toEqual([298, 328]);
  expect(hitsAny(sampled.points, others)).toBe(false);
  const acrossMiddle = sampled.points.filter(([, y]) => y >= midLeft!.top && y <= midLeft!.top + midLeft!.height);
  expect(acrossMiddle.length).toBeGreaterThan(0);
  for (const [x] of acrossMiddle) {
    expect(x).toBeGreaterThan(midLeft!.left + midLeft!.width);
    expect(x).toBeLessThan(midRight!.left);
  }
});

test("a diagonal multi-step arrow crossing only the first card of a two-card row still passes through that row's gap", () => {
  const rows = [4, 4, 3, 2, 1].map((count, step) => Array.from({ length: count }, (_, col) => box(128 + col * 396, step * 164)));
  const from = rows[0]![3]!;
  const to = rows[4]![0]!;
  const [step4Left, step4Right] = rows[3]!;
  const others = rows.flat().filter((card) => card !== from && card !== to);
  const direct = sampleArrow(arrowPath(from, to));
  expect(hitsAny(direct.points, [step4Left!])).toBe(true);
  expect(hitsAny(direct.points, [step4Right!])).toBe(false);
  const sampled = sampleArrow(arrowPath(from, to, others));
  expect(sampled.points[0]).toEqual([1486, 112]);
  expect(sampled.tip).toEqual([298, 656]);
  expect(hitsAny(sampled.points, others)).toBe(false);
  const acrossStep4 = sampled.points.filter(([, y]) => y >= step4Left!.top && y <= step4Left!.top + step4Left!.height);
  expect(acrossStep4.length).toBeGreaterThan(0);
  for (const [x] of acrossStep4) {
    expect(x).toBeGreaterThan(step4Left!.left + step4Left!.width);
    expect(x).toBeLessThan(step4Right!.left);
  }
});

const MERGED = { state: "merged" as State, word: "merged 08:47", kind: "done" as const };
const demo12 = (overrides: Record<string, Partial<StoryNode>> = {}): StoryNode[] => [
  node("DEMO-5", [], MERGED),
  node("DEMO-10", [], MERGED),
  node("DEMO-7", ["DEMO-5"], { state: "running", word: "reviewing · round 2 of 3", kind: "flight", run: 7, time_box_ms: 25 * 60_000 }),
  node("DEMO-11", ["DEMO-10"], { state: "failed", word: "failed", kind: "need", run: 11 }),
  node("DEMO-2", [], { state: "queued", word: "queued", kind: "ready" }),
  node("DEMO-1", ["DEMO-7", "DEMO-11"], { state: "backlog", word: "backlog", kind: "backlog" }),
].map((each) => ({ ...each, ...overrides[each.ticket] }));

const edgesIn = (group: "dim" | "open") =>
  Array.from(document.querySelectorAll(`[data-edges="${group}"] path`), (path) => path.getAttribute("data-edge"));
const GRAPH = "[data-graph]";
const graphOf = (nodes: StoryNode[]) => (
  <RouterContextProvider router={createRouter({ routeTree: createRootRoute(), history: createHashHistory() })}>
    <StoryGraph nodes={nodes} project="demo" />
  </RouterContextProvider>
);
const ancestorsTo = (element: Element, top: Element): Element[] => {
  const chain: Element[] = [];
  for (let at = element.parentElement; at != null && at !== top.parentElement; at = at.parentElement) chain.push(at);
  return chain;
};
const cardOf = (ticket: string) => document.querySelector(`${GRAPH} [data-node="${ticket}"]`)!;

afterEach(() => {
  cleanup();
  window.location.hash = "";
});

test("DEMO-12's graph holds a labelled row per step, its 340 px cards on a wrapping line in board order", () => {
  render(graphOf(demo12()));
  const rows = Array.from(document.querySelectorAll<HTMLElement>(`${GRAPH} [data-graph-step]`));
  expect(rows.map((row) => row.getAttribute("aria-label"))).toEqual(["Step 1", "Step 2", "Step 3"]);
  expect(rows.map((row) => Array.from(row.querySelectorAll("[data-node]"), (card) => card.getAttribute("data-node")))).toEqual([
    ["DEMO-5", "DEMO-10", "DEMO-2"],
    ["DEMO-7", "DEMO-11"],
    ["DEMO-1"],
  ]);
  expect(rows.map((row) => row.querySelector("[data-step-note]")?.textContent ?? null)).toEqual(["3 side by side", "2 side by side", null]);
  for (const row of rows) {
    expect(row.textContent).toStartWith(`Step ${row.dataset.graphStep}`);
    expect(row.querySelector("[data-step-cards]")!.classList.contains("flex-wrap")).toBe(true);
  }
  for (const card of document.querySelectorAll(`${GRAPH} [data-node]`)) expect(card.classList.contains("w-[340px]")).toBe(true);
  expect(cardOf("DEMO-1").getAttribute("aria-label")).toEndWith("Waits on DEMO-7, DEMO-11");
  expect(document.querySelectorAll(`${GRAPH} [data-band]`).length).toBe(2);
});

test("a story that starts with one ticket says so beside Step 1", () => {
  render(graphOf([node("A"), node("B", ["A"])]));
  const notes = Array.from(document.querySelectorAll(`${GRAPH} [data-graph-step]`), (row) => row.querySelector("[data-step-note]")?.textContent ?? null);
  expect(notes).toEqual(["starts the story", null]);
});

test("graph and narrow cards show a long title whole, unclamped and untruncated", () => {
  const title = "Requeue a run whose lease went silent, page the operator once, and keep the run's worktree, branch and review rounds intact for the retry";
  expect(title.length).toBeGreaterThan(120);
  render(graphOf([node("A", [], { title })]));
  const cards = Array.from(document.querySelectorAll('[data-node="A"]'));
  expect(cards.map((card) => (card.closest("[data-graph]") != null ? "graph" : card.closest("[data-step]") != null ? "steps" : "other"))).toEqual(["graph", "steps"]);
  for (const card of cards) {
    const shown = Array.from(card.querySelectorAll("span")).find((span) => span.textContent === title)!;
    expect(shown).toBeDefined();
    const clipping = [shown, ...ancestorsTo(shown, card)].flatMap((element) =>
      Array.from(element.classList).filter((name) => name.startsWith("line-clamp") || name === "truncate" || name.startsWith("overflow-hidden") || name.startsWith("max-h") || name.startsWith("h-[")),
    );
    expect(clipping).toEqual([]);
  }
});

test("DEMO-12's graph draws four open arrows, faint only where both ends merged, and nothing in it scrolls sideways", () => {
  const { unmount } = render(graphOf(demo12()));
  expect(edgesIn("open")).toEqual(["DEMO-5 DEMO-7", "DEMO-10 DEMO-11", "DEMO-7 DEMO-1", "DEMO-11 DEMO-1"]);
  expect(edgesIn("dim")).toEqual([]);
  const graph = screen.getByRole("region", { name: "Dependency graph" });
  const all = [graph, ...graph.querySelectorAll("*")];
  const sideways = ["overflow-x-auto", "overflow-x-scroll", "overflow-auto", "overflow-scroll", "fade-l", "fade-r", "story-scroll"];
  expect(all.filter((element) => sideways.some((name) => element.classList.contains(name)))).toEqual([]);
  expect(all.filter((element) => /sideways|scroll/i.test(element.getAttribute("aria-label") ?? ""))).toEqual([]);
  expect(graph.querySelectorAll("[tabindex]").length).toBe(0);
  unmount();

  render(graphOf(demo12({ "DEMO-7": MERGED })));
  expect(edgesIn("dim")).toEqual(["DEMO-5 DEMO-7"]);
  expect(edgesIn("open").length).toBe(3);
});

test("each card takes its state's look and mark, links its run when it has one and shows its time box", () => {
  render(graphOf(demo12()));
  const looks = ["DEMO-5", "DEMO-7", "DEMO-11", "DEMO-2", "DEMO-1"].map((ticket) => cardOf(ticket).querySelector("[data-card]")!.getAttribute("data-card"));
  expect(looks).toEqual(["merged", "live", "todo", "todo", "backlog"]);
  expect(cardOf("DEMO-11").querySelector("[data-card]")!.getAttribute("data-mark")).toBe("fail");
  expect(cardOf("DEMO-2").querySelector("[data-card]")!.getAttribute("data-mark")).toBe("wait");
  const running = cardOf("DEMO-7");
  expect(running.tagName).toBe("A");
  expect(running.getAttribute("href")).toEndWith("#/runs/demo/7");
  expect(running.querySelector("[data-time-box]")?.textContent).toBe("25m");
  expect(cardOf("DEMO-1").tagName).not.toBe("A");
  expect(screen.queryByRole("link", { name: /^DEMO-1 / })).toBeNull();
});

const working = (await Bun.file(new URL("status.json", SERVE)).json()) as Status;
const pinned = (await Bun.file(new URL("story.json", SERVE)).json()) as StoryDetail;
const happyDOM = (window as unknown as { happyDOM: { setURL: (url: string) => void } }).happyDOM;

beforeAll(() => happyDOM.setURL(`${DEMO}/`));
afterAll(() => happyDOM.setURL("about:blank"));

test("the story page holds the graph's legend, its cards and its key line", async () => {
  const polls = peersFetch(DEMO, {
    [DEMO]: { status: { ...working, project: "/srv/dev/demo", runs: [], queued: [], now: NOW }, attention: { level: "none", now: NOW, project: "/srv/dev/demo", items: [] } },
  });
  const fetch: Fetch = async (url) => (url === `${DEMO}/stories/DEMO-12` ? Response.json({ ...pinned, ticket: "DEMO-12" }) : polls(url));
  window.location.hash = "#/stories/demo/DEMO-12";
  const fake = fakeDeps(fetch);
  fake.clock.now = NOW;
  render(
    <QueryClientProvider client={consoleQueryClient()}>
      <ConsoleApp base={DEMO} pollDeps={fake.deps} />
    </QueryClientProvider>,
  );
  for (let round = 0; round < 4; round += 1) await act(settle);
  const legend = screen.getByRole("list", { name: "Card states" });
  expect(Array.from(legend.querySelectorAll('[role="listitem"]'), (item) => item.textContent)).toEqual(["merged", "in progress", "to do", "backlog", "waiting", "needs you", "failed"]);
  expect(Array.from(document.querySelectorAll(`${GRAPH} [data-node]`), (card) => card.getAttribute("data-node"))).toEqual(["KO-12", "KO-13"]);
  expect(document.querySelector("[data-graph-key]")?.textContent).toContain("the ticket at the arrow waits on the one it comes from");
});
