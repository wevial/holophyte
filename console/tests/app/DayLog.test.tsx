import { afterEach, expect, test } from "bun:test";
import { act, cleanup, render, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createHashHistory, createRootRoute, createRouter, RouterProvider } from "@tanstack/react-router";
import type { PeersState } from "../../src/hooks/usePeers";
import type { LedgerEntry } from "../../src/lib/contract.gen";
import { DayLog } from "../../src/app/components/DayLog";
import { EVERYTHING, type DayLogFilter } from "../../src/app/dayLog";
import { consoleQueryClient, type ContractBodies } from "../../src/app/fleet";
import { OriginContext, PeersContext, PollDepsContext } from "../../src/app/scope";
import { fakeDeps, settle } from "../harness";

const ORIGIN = "http://writer-host:7710";
const NOW = new Date(2026, 9, 15, 12, 0).getTime();
const at = (hour: number, minute: number) => new Date(2026, 9, 15, hour, minute).getTime();

const entry = (time: number, kind: string, source: string, ticket: string, text: string): LedgerEntry => ({
  at: time, run: 1, ticket, pr_url: null, kind, source, text, project: "/srv/dev/demo",
});

const fillOf = (element: Element) => [...element.classList].filter((name) => /^(bg|from|to)-/.test(name));
const SOLID = ["bg-rule"];
const FADE = ["bg-linear-to-b", "from-rule", "to-transparent"];

async function renderLog(entries: LedgerEntry[], preview: DayLogFilter = EVERYTHING) {
  window.location.hash = "#/";
  const peers: PeersState<ContractBodies> = { hosts: [], polledAgo: 0, polls: 1, now: NOW };
  const fake = fakeDeps(async () => Response.json({ day_log: null, updated_ms: null }));
  const queries = consoleQueryClient();
  const root = createRootRoute({
    component: () => (
      <QueryClientProvider client={queries}>
        <OriginContext.Provider value={ORIGIN}>
          <PollDepsContext.Provider value={fake.deps}>
            <PeersContext.Provider value={peers}>
              <DayLog entries={entries} preview={preview} />
            </PeersContext.Provider>
          </PollDepsContext.Provider>
        </OriginContext.Provider>
      </QueryClientProvider>
    ),
  });
  const view = render(<RouterProvider router={createRouter({ routeTree: root, history: createHashHistory() })} />);
  await act(settle);
  await act(settle);
  return within(view.container).getAllByRole("listitem");
}

afterEach(() => {
  cleanup();
  window.location.hash = "";
});

test("glyph elements carry no background class across merged, failed, needs-you, operator and quiet dot rows", async () => {
  const rows = await renderLog([
    entry(at(11, 25), "merge", "loop", "DEMO-5", "MERGED to main as 5acc138."),
    entry(at(11, 20), "failure", "factory", "DEMO-4", "verify failed"),
    entry(at(11, 15), "park", "factory", "DEMO-3", "which flag name should ship?"),
    entry(at(11, 10), "intervention", "operator", "DEMO-2", "human requeue: retry after flaky check"),
    entry(at(11, 5), "round", "loop", "DEMO-1", "Round 1: APPROVE"),
  ]);
  const glyphs = rows.map((row) => row.querySelector("[data-tone]")!);
  expect(glyphs.map((glyph) => glyph.getAttribute("data-tone"))).toEqual(["live", "bad", "ask", "act", "ink-3"]);
  for (const glyph of glyphs) {
    expect(glyph.getAttribute("aria-hidden")).toBe("true");
    expect([...glyph.classList].filter((name) => name.startsWith("bg-"))).toEqual([]);
  }
});

test("a middle row with a glyph draws decorative rail segments above and below the glyph without covering it", async () => {
  const rows = await renderLog([
    entry(at(11, 30), "merge", "loop", "DEMO-3", "MERGED to main."),
    entry(at(11, 20), "intervention", "operator", "DEMO-2", "human steer: keep the rail broken"),
    entry(at(11, 10), "round", "loop", "DEMO-1", "Round 1: APPROVE"),
  ]);
  const glyph = rows[1]!.querySelector("[data-tone]")!;
  const cell = glyph.parentElement!;
  expect(cell.classList.contains("flex")).toBe(true);
  expect(cell.classList.contains("flex-col")).toBe(true);
  expect(cell.classList.contains("gap-0.5")).toBe(true);
  const children = [...cell.children];
  expect(children.map((child) => child.getAttribute("data-rail") ?? child.getAttribute("data-tone"))).toEqual(["above", "act", "below"]);
  const [above, , below] = children as [Element, Element, Element];
  for (const segment of [above, below]) {
    expect(segment.getAttribute("aria-hidden")).toBe("true");
    expect(segment.classList.contains("absolute")).toBe(false);
    expect(fillOf(segment)).toEqual(SOLID);
  }
  expect(above.classList.contains("h-1.5")).toBe(true);
  expect(below.classList.contains("flex-1")).toBe(true);
});

test("the first row has no rail above its glyph and the last row fades only below its glyph", async () => {
  const three = await renderLog([
    entry(at(11, 30), "merge", "loop", "DEMO-3", "MERGED to main."),
    entry(at(11, 20), "intervention", "operator", "DEMO-2", "human requeue: retry"),
    entry(at(11, 10), "round", "loop", "DEMO-1", "Round 1: APPROVE"),
  ]);
  const firstCell = three[0]!.querySelector("[data-tone]")!.parentElement!;
  expect(three[0]!.querySelector('[data-rail="above"]')).toBeNull();
  expect([...firstCell.children].map((child) => child.getAttribute("data-rail") ?? child.getAttribute("data-tone"))).toEqual(["live", "below"]);
  expect(firstCell.classList.contains("pt-2")).toBe(true);
  const firstBelow = firstCell.lastElementChild!;
  expect(firstBelow.getAttribute("aria-hidden")).toBe("true");
  expect(fillOf(firstBelow)).toEqual(SOLID);

  const lastCell = three[2]!.querySelector("[data-tone]")!.parentElement!;
  expect([...lastCell.children].map((child) => child.getAttribute("data-rail") ?? child.getAttribute("data-tone"))).toEqual(["above", "ink-3", "below"]);
  expect(fillOf(lastCell.firstElementChild!)).toEqual(SOLID);
  expect(fillOf(lastCell.lastElementChild!)).toEqual(FADE);
  cleanup();

  const one = await renderLog([entry(at(11, 30), "merge", "loop", "DEMO-1", "MERGED to main.")]);
  const onlyCell = one[0]!.querySelector("[data-tone]")!.parentElement!;
  expect(one[0]!.querySelector('[data-rail="above"]')).toBeNull();
  expect([...onlyCell.children].map((child) => child.getAttribute("data-rail") ?? child.getAttribute("data-tone"))).toEqual(["live", "below"]);
  expect(fillOf(onlyCell.lastElementChild!)).toEqual(FADE);
});

test("a row without a glyph keeps one continuous decorative rail segment", async () => {
  const many = Array.from({ length: 27 }, (_, index) =>
    entry(at(11, 59 - index), "merge", "loop", `DEMO-${index + 1}`, "MERGED to main."),
  );
  const rows = await renderLog(many);
  const overflow = rows.at(-1)!;
  expect(overflow.textContent).toBe("and 2 earlier today");
  expect(overflow.querySelector("[data-tone]")).toBeNull();
  expect(overflow.querySelector('[data-rail="above"]')).toBeNull();
  expect(overflow.querySelector('[data-rail="below"]')).toBeNull();
  const segments = [...overflow.querySelectorAll("[data-rail]")];
  expect(segments).toHaveLength(1);
  const segment = segments[0]!;
  expect(segment.getAttribute("aria-hidden")).toBe("true");
  expect(segment.parentElement!.children).toHaveLength(1);
  expect(segment.classList.contains("flex-1")).toBe(true);
  expect(fillOf(segment)).toEqual(FADE);
});
