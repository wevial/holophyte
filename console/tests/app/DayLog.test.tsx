import { afterEach, expect, test } from "bun:test";
import { cleanup, render } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import type { LedgerEntry } from "../../src/lib/contract.gen";
import { DayLog } from "../../src/app/components/DayLog";
import { EVERYTHING } from "../../src/app/dayLog";
import { consoleQueryClient } from "../../src/app/fleet";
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
  return render(
    <QueryClientProvider client={consoleQueryClient()}>
      <PollDepsContext.Provider value={fakeDeps(async () => Response.json({ day_log: null, updated_ms: null })).deps}>
        <PeersContext.Provider value={{ hosts: [], polledAgo: 0, polls: 1, now: 0 }}>
          <DayLog entries={entries} preview={EVERYTHING} />
        </PeersContext.Provider>
      </PollDepsContext.Provider>
    </QueryClientProvider>,
  ).getAllByRole("listitem");
}

afterEach(cleanup);

test("glyph elements carry no background class across merged, failed, needs-you, operator and review dot rows", () => {
  const glyphs = renderLog([MERGE, entry("failure"), entry("park"), OPERATOR, ROUND]).map((row) => row.querySelector("[data-tone]")!);
  expect(glyphs.map((glyph) => [glyph.getAttribute("data-tone"), glyph.getAttribute("aria-hidden"), fillOf(glyph)]))
    .toEqual(["live", "bad", "ask", "act", "ink-3"].map((tone) => [tone, "true", []]));
});

test("a middle row with a glyph draws decorative rail segments above and below the glyph without covering it", () => {
  const cell = cellOf(renderLog(THREE)[1]!);
  expect([...cell.classList]).toEqual(expect.arrayContaining(["flex", "flex-col", "gap-0.5"]));
  expect(partsOf(cell)).toEqual(["above", "act", "below"]);
  const [above, below] = [cell.firstElementChild!, cell.lastElementChild!];
  for (const segment of [above, below]) {
    expect(segment.getAttribute("aria-hidden")).toBe("true");
    expect(segment.classList.contains("absolute")).toBe(false);
    expect(segment.classList.contains("w-px")).toBe(true);
    expect(fillOf(segment)).toEqual(SOLID);
  }
  expect(above.classList.contains("h-1.5")).toBe(true);
  expect(below.classList.contains("flex-1")).toBe(true);
});

test("the first row has no rail above its glyph and the last row fades only below its glyph", () => {
  const three = renderLog(THREE);
  const first = cellOf(three[0]!);
  expect(partsOf(first)).toEqual(["live", "below"]);
  expect(first.classList.contains("pt-2")).toBe(true);
  expect(fillOf(first.lastElementChild!)).toEqual(SOLID);

  const last = cellOf(three[2]!);
  expect(partsOf(last)).toEqual(["above", "ink-3", "below"]);
  expect(fillOf(last.firstElementChild!)).toEqual(SOLID);
  expect(fillOf(last.lastElementChild!)).toEqual(FADE);
});

test("a row without a glyph keeps one continuous decorative rail segment", () => {
  const overflow = renderLog(Array.from({ length: 27 }, () => MERGE)).at(-1)!;
  expect(overflow.textContent).toBe("and 2 earlier today");
  expect(overflow.querySelector("[data-tone]")).toBeNull();
  const segments = [...overflow.querySelectorAll("[data-rail]")];
  expect(segments).toHaveLength(1);
  const segment = segments[0]!;
  const cell = segment.parentElement!;
  expect([...cell.classList]).toEqual(expect.arrayContaining(["flex", "flex-col"]));
  expect(partsOf(cell)).toEqual(["true"]);
  expect(segment.getAttribute("aria-hidden")).toBe("true");
  expect([...segment.classList]).toEqual(expect.arrayContaining(["w-px", "flex-1"]));
  expect(fillOf(segment)).toEqual(FADE);
});
