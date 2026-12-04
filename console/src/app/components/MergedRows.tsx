import { Hint } from "./Hint";
import { Sha } from "./MergeFacts";
import { formatClock } from "../../lib/format";
import { localMidnight } from "../../lib/ledger";
import { prLabel } from "../../lib/shipped";
import type { ShippedRow } from "../../lib/types";
import { StateDot } from "./StateDot";
import { TitleText } from "./TitleText";

/** How many merges the Overview lists at a time before "Show more". */
export const MERGED_PAGE_SIZE = 10;

function formatMergeTime(ms: number, todayStart: number): string {
  if (ms >= todayStart) return formatClock(ms);
  return `${new Date(ms).toLocaleDateString("en-US", { weekday: "short" })} ${formatClock(ms)}`;
}

function MergedPr({ url, sha }: { url: string; sha: string | null }) {
  const link = (trigger?: Record<string, unknown>) => (
    <a {...trigger} data-pr href={url} target="_blank" rel="noopener noreferrer" className="hover:text-ink">
      {prLabel(url).replace(/^PR (?=#)/, "")}
    </a>
  );
  return sha ? <Hint tip={sha} describe>{link}</Hint> : link();
}

function ProjectDot({ project, colour }: { project: string; colour: string | undefined }) {
  const dot = (trigger?: Record<string, unknown>) => (
    <span {...trigger} role="img" aria-label={project} className="block size-1.5 shrink-0 rounded-full bg-ink-3" style={{ background: colour }} />
  );
  return project ? <Hint tip={project}>{dot}</Hint> : dot();
}

/** Merged runs as hairline rows, newest first, each with its project's dot. */
export function MergedRows({ rows, colours, now }: { rows: ShippedRow[]; colours: Map<string, string>; now: number }) {
  const todayStart = localMidnight(now);
  return (
    <ul aria-label="Merged runs" className="@container">
      {rows.map((row) => (
        <li
          key={`${row.daemon ?? ""}:${row.id}`}
          data-merge={row.ticket}
          className="grid min-h-10 grid-cols-[16px_84px_minmax(0,1fr)_auto] items-center gap-x-3 border-b border-rule-2 px-2.5 font-mono text-[12px] text-ink-3 max-[720px]:grid-cols-[16px_minmax(0,1fr)_auto] @max-[400px]:grid-cols-[16px_minmax(0,1fr)] @max-[400px]:gap-y-0.5 @max-[400px]:py-2"
        >
          <StateDot state="merged" hideWord />
          <span className="truncate text-ink-2 max-[720px]:hidden @max-[400px]:hidden">{row.ticket}</span>
          <span className="min-w-0 truncate font-read text-[14.5px] font-medium text-ink">
            <TitleText>{row.title ?? row.ticket}</TitleText>
          </span>
          <span className="flex items-center gap-3 whitespace-nowrap @max-[400px]:col-start-2 @max-[400px]:flex-wrap @max-[400px]:gap-x-2 @max-[400px]:gap-y-0.5">
            <ProjectDot project={row.project} colour={colours.get(row.project)} />
            {row.pr_url ? <MergedPr url={row.pr_url} sha={row.merge_sha} /> : <Sha row={row} />}
            <time>{formatMergeTime(row.ended_ms, todayStart)}</time>
          </span>
        </li>
      ))}
    </ul>
  );
}
