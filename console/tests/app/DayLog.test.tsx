import { afterEach, expect, test } from "bun:test";
import { cleanup, render } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import type { PeersState } from "../../src/hooks/usePeers";
import type { LedgerEntry } from "../../src/lib/contract.gen";
import { DayLog } from "../../src/app/components/DayLog";
import { EVERYTHING } from "../../src/app/dayLog";
import { consoleQueryClient, type ContractBodies } from "../../src/app/fleet";
import { PeersContext, PollDepsContext } from "../../src/app/scope";
import { fakeDeps } from "../harness";

const entry = (kind: string, source = "loop", text = ""): LedgerEntry => ({
  at: 0, run: null, ticket: null, pr_url: null, kind, source, text,
});

const MERGE = entry("merge");
const OPERATOR = entry("intervention", "operator", "human requeue: retry");
const ROUND = entry("round", "loop", "Round 1: APPROVE");
const THREE = [MERGE, OPERATOR, ROUND];

const fillOf = (element: Element) => [...element.classList].filter((name) => /^(bg|from|to)-/.test(name));
const cellOf = (row: HTMLElement) => row.querySelector("[data-tone]")!.parentElement!;
const partsOf = (cell: Element) => [...cell.children].map((child) => child.getAttribute("data-rail") ?? child.getAttribute("data-tone"));
const SOLID = ["bg-rule"];
const FADE = ["bg-linear-to-b", "from-rule", "to-transparent"];

function renderLog(entries: LedgerEntry[]) {
  const peers: PeersState<ContractBodies> = { hosts: [], polledAgo: 0, polls: 1, now: 0 };
  const fake = fakeDeps(async () => Response.json({ day_log: null, updated_ms: null }));
  return render(
    <QueryClientProvider client={consoleQueryClient()}>
      <PollDepsContext.Provider value={fake.deps}>
        <PeersContext.Provider value={peers}>
          <DayLog entries={entries} preview={EVERYTHING} />
        </PeersContext.Provider>
      </PollDepsContext.Provider>
    </QueryClientProvider>,
  ).getAllByRole("listitem");
}

afterEach(cleanup);

test("glyph elements carry no background class across merged, failed, needs-you, operator and quiet dot rows", () => {
  const rows = renderLog([MERGE, entry("failure"), entry("park"), OPERATOR, ROUND]);
  const glyphs = rows.map((row) => row.querySelector("[data-tone]")!);
  expect(glyphs.map((glyph) => glyph.getAttribute("data-tone"))).toEqual(["live", "bad", "ask", "act", "ink-3"]);
  for (const glyph of glyphs) {
    expect(glyph.getAttribute("aria-hidden")).toBe("true");
    expect(fillOf(glyph)).toEqual([]);
  }
});

test("a middle row with a glyph draws decorative rail segments above and below the glyph without covering it", () => {
  const rows = renderLog(THREE);
  const cell = cellOf(rows[1]!);
  expect(cell.classList.contains("flex")).toBe(true);
  expect(cell.classList.contains("flex-col")).toBe(true);
  expect(cell.classList.contains("gap-0.5")).toBe(true);
  expect(partsOf(cell)).toEqual(["above", "act", "below"]);
  const [above, , below] = [...cell.children] as [Element, Element, Element];
  for (const segment of [above, below]) {
    expect(segment.getAttribute("aria-hidden")).toBe("true");
    expect(segment.classList.contains("absolute")).toBe(false);
    expect(fillOf(segment)).toEqual(SOLID);
  }
  expect(above.classList.contains("h-1.5")).toBe(true);
  expect(below.classList.contains("flex-1")).toBe(true);
});

test("the first row has no rail above its glyph and the last row fades only below its glyph", () => {
  const three = renderLog(THREE);
  const firstCell = cellOf(three[0]!);
  expect(three[0]!.querySelector('[data-rail="above"]')).toBeNull();
  expect(partsOf(firstCell)).toEqual(["live", "below"]);
  expect(firstCell.classList.contains("pt-2")).toBe(true);
  const firstBelow = firstCell.lastElementChild!;
  expect(firstBelow.getAttribute("aria-hidden")).toBe("true");
  expect(fillOf(firstBelow)).toEqual(SOLID);

  const lastCell = cellOf(three[2]!);
  expect(partsOf(lastCell)).toEqual(["above", "ink-3", "below"]);
  expect(fillOf(lastCell.firstElementChild!)).toEqual(SOLID);
  expect(fillOf(lastCell.lastElementChild!)).toEqual(FADE);
  cleanup();

  const one = renderLog([MERGE]);
  const onlyCell = cellOf(one[0]!);
  expect(one[0]!.querySelector('[data-rail="above"]')).toBeNull();
  expect(partsOf(onlyCell)).toEqual(["live", "below"]);
  expect(fillOf(onlyCell.lastElementChild!)).toEqual(FADE);
});

test("a row without a glyph keeps one continuous decorative rail segment", () => {
  const many = Array.from({ length: 27 }, () => MERGE);
  const rows = renderLog(many);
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
