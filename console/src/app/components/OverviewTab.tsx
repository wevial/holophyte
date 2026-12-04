import { useState } from "react";
import { useMergedRows, type MergedRows } from "../dayLog";
import { Segmented, type SegmentedOption } from "./Segmented";

type Choice = "5" | "10" | "20" | "all";

const MERGED_ROWS: readonly (SegmentedOption<Choice> & { raw: MergedRows })[] = [
  { value: "5", raw: 5, label: "5" },
  { value: "10", raw: 10, label: "10" },
  { value: "20", raw: 20, label: "20" },
  { value: "all", raw: "all", label: "All" },
];

function RowsGlyph() {
  return (
    <svg viewBox="0 0 16 16" width={16} height={16} fill="none" stroke="currentColor" strokeWidth={1.6} strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" className="size-4 shrink-0">
      <path d="M2.5 4h11M2.5 8h11M2.5 12h7" />
    </svg>
  );
}

/** Settings › Overview: how many merged rows the Overview lists at a time,
 *  saved at the origin daemon on each pick. */
export function OverviewTab() {
  const saved = useMergedRows();
  const [chosen, setChosen] = useState<MergedRows | null>(null);
  const value = chosen ?? saved.mergedRows;
  const pick = (choice: Choice) => {
    const next = MERGED_ROWS.find((option) => option.value === choice)!.raw;
    if (next === value) return;
    setChosen(next);
    saved.setMergedRows(next);
  };
  return (
    <div>
      <div className="grid gap-x-3 gap-y-3 py-4 min-[860px]:grid-cols-[128px_minmax(0,1fr)]">
        <div className="flex items-center gap-1 self-start pt-0.5">
          <h3 id="overview-merged-rows" className="flex min-h-7 items-center gap-2 font-sans text-[14px] font-semibold text-ink">
            <span className="text-ink-2"><RowsGlyph /></span>Merged rows
          </h3>
        </div>
        <div className="min-w-0">
          <p id="overview-merged-rows-help" className="mb-3 font-sans text-[13px] text-ink-3">How many merged rows the Overview lists at a time.</p>
          <Segmented label="Merged rows" options={MERGED_ROWS} value={String(value) as Choice} onPick={pick} describedBy="overview-merged-rows-help" />
        </div>
      </div>
    </div>
  );
}
