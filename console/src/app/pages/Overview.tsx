import { useContext, useLayoutEffect, useRef, useState, type ReactNode, type RefObject } from "react";
import { Link } from "@tanstack/react-router";
import { projectColours } from "../dayLog";
import { DayLog } from "../components/DayLog";
import { FocusCard, useOpenEntry } from "../components/FocusCard";
import { Hint } from "../components/Hint";
import { MergedRows, SHOWN_MERGES } from "../components/MergedRows";
import { FirstLoad, Notices } from "../components/Notices";
import { PullRequestGlyph, waitingRows, WaitingRows } from "../components/PrLane";
import { laneGroups, liveRuns, RunningRows, WorkerDots, witnessLines } from "../components/RunLane";
import { Section } from "../components/Section";
import { Segmented } from "../components/Segmented";
import { STATE_ICONS, TONE_TEXT } from "../components/StateDot";
import { WeekBars } from "../components/WeekBars";
import { firstLoadLine, noticeLines, silentHosts, staleConsole, tokenWanted } from "../notices";
import { useOverview } from "../overview";
import { isConfirmedProjectless, localMonday, useDayLedger, useMergedSince, usePeerList, useTodayShipped } from "../queries";
import { keepScope, OriginContext, PollDepsContext, useConsolePeers, type ScopeSearch } from "../scope";
import type { Tone } from "../state";
import { localMidnight } from "../../lib/ledger";
import { mergedRows } from "../../lib/shipped";
import type { ShippedRow } from "../../lib/types";

const MERGED_RANGES = [
  { value: "today", label: "Today", back: null, empty: "Nothing merged yet today." },
  { value: "2d", label: "2d", back: 1, empty: "Nothing merged in the last 2 days." },
  { value: "7d", label: "7d", back: 6, empty: "Nothing merged in the last 7 days." },
] as const;

type MergedRange = (typeof MERGED_RANGES)[number]["value"];

function mergedSince(now: number, back: number | null): number | null {
  if (back == null) return null;
  const day = new Date(now);
  return new Date(day.getFullYear(), day.getMonth(), day.getDate() - back).getTime();
}

function combineMerges(
  primary: ShippedRow[],
  known: ShippedRow[],
  since: number,
  fallbackBases: ReadonlySet<string>,
  project?: string,
): ShippedRow[] {
  if (fallbackBases.size === 0) return primary;
  const keyOf = (row: ShippedRow) => `${row.daemon ?? ""}:${row.id}`;
  const seen = new Set(primary.map(keyOf));
  const extras: ShippedRow[] = [];
  for (const row of mergedRows(known)) {
    if (row.ended_ms < since) continue;
    if (row.daemon == null || !fallbackBases.has(row.daemon)) continue;
    if (project != null && row.project !== project) continue;
    const key = keyOf(row);
    if (seen.has(key)) continue;
    seen.add(key);
    extras.push(row);
  }
  if (extras.length === 0) return primary;
  return [...primary, ...extras].sort((a, b) => b.ended_ms - a.ended_ms || b.id - a.id);
}

function Glyph({ children, className = "" }: { children: ReactNode; className?: string }) {
  return (
    <svg viewBox="0 0 16 16" width={14} height={14} fill="none" stroke="currentColor" strokeWidth={1.6} strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" className={`size-3.5 shrink-0 ${className}`}>
      {children}
    </svg>
  );
}

function GlyphCount({ count, words, tone, icon }: { count: number; words: string; tone: Tone; icon: ReactNode }) {
  const label = `${count} ${words}`;
  return (
    <Hint tip={label}>
      {(trigger) => (
        <span {...trigger} role="img" aria-label={label} className="inline-flex items-center gap-1.5 font-mono text-[13px] text-ink-2">
          <Glyph className={TONE_TEXT[tone]}>{icon}</Glyph>
          {count}
        </span>
      )}
    </Hint>
  );
}

function useHeightVariable(source: RefObject<HTMLElement | null>, target: RefObject<HTMLElement | null>, variable: string) {
  useLayoutEffect(() => {
    const from = source.current;
    const to = target.current;
    if (from == null || to == null || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver((entries) => {
      for (const entry of entries) to.style.setProperty(variable, `${entry.borderBoxSize[0]!.blockSize}px`);
    });
    observer.observe(from);
    return () => observer.disconnect();
  }, [source, target, variable]);
}

const COLUMNS = [
  "grid grid-cols-[minmax(0,780px)]",
  "min-[1200px]:grid-cols-[minmax(0,780px)_290px] min-[1200px]:grid-rows-[auto_auto_1fr] min-[1200px]:gap-x-[46px]",
  "min-[1600px]:grid-cols-[minmax(0,780px)_330px]",
  "min-[1680px]:grid-cols-[minmax(0,1.15fr)_minmax(0,1fr)_380px] min-[1680px]:grid-rows-none min-[1680px]:gap-x-12",
  "[--log-floor:calc(var(--week-bars-height,0px)+6rem)] min-[1680px]:[--log-floor:4rem]",
  "[--column-top:min(0.875rem,calc((var(--panel-height)-2.625rem-var(--log-floor))*1000))]",
].join(" ");

export function Overview() {
  const view = useOverview();
  const deps = useContext(PollDepsContext);
  const [range, setRange] = useState<MergedRange>("today");
  const picked = MERGED_RANGES.find((option) => option.value === range) ?? MERGED_RANGES[0];
  const since = mergedSince(view.now, picked.back);
  const { hosts: everyHost } = useConsolePeers();
  const log = useDayLedger(view.hosts, view.now, deps);
  const week = useMergedSince(view.hosts.filter((host) => host.status != null), localMonday(view.now), deps.fetch, view.project, everyHost);
  const today = useTodayShipped(view.hosts, deps.fetch, view.project, everyHost);
  const ranged = useMergedSince(view.hosts, since, deps.fetch, view.project, everyHost);
  const colours = projectColours(view.hosts);
  const origin = useContext(OriginContext);
  const peers = usePeerList(origin, everyHost.length === 0, deps);
  const asking = firstLoadLine(view.hosts, origin, peers);
  const loaded = asking == null;
  const opened = useOpenEntry(view.needs);
  const need = view.needs.length;
  const lanes = laneGroups(view.hosts);
  const running = liveRuns(lanes, view.now);
  const witnesses = witnessLines(lanes, view.now);
  const waiting = waitingRows(view.hosts, view.pullRequests, view.now);
  const anyProjectless = view.hosts.some(isConfirmedProjectless);
  const anyIdentified = view.hosts.some((host) => host.project != null);
  const mergedLoaded = loaded || today.answered || anyProjectless || anyIdentified;
  const fallbackRows = view.project == null
    ? [...today.known, ...week.rows]
    : [...today.confirmedKnown, ...week.confirmedRows];
  const merged = since == null
    ? combineMerges(view.mergedToday, fallbackRows, localMidnight(view.now), today.failedBases, view.project)
    : combineMerges(ranged.rows, fallbackRows, since, ranged.incompleteBases, view.project);
  const mergedSettled = since == null
    ? merged.length > 0 || (mergedLoaded && today.settled)
    : mergedLoaded && ranged.settled;
  const mergedIncomplete = since == null
    ? !today.complete && (today.settled || today.failedBases.size > 0 || !today.rootsComplete)
    : !ranged.complete;
  const mergedUnavailable = mergedSettled && mergedIncomplete && merged.length === 0;
  const mergedPartial = mergedSettled && mergedIncomplete && merged.length > 0;
  const mergedReady = mergedSettled && !mergedUnavailable;
  const more = merged.length - SHOWN_MERGES;
  const shown = (count: number) => (loaded ? count : undefined);
  const weekBars = useRef<HTMLDivElement>(null);
  const page = useRef<HTMLDivElement>(null);
  useHeightVariable(weekBars, page, "--week-bars-height");
  return (
    <div ref={page} className="pt-3.5 pr-8 pb-7 pl-8 min-[1200px]:pl-[54px]">
      <div className={COLUMNS}>
        <div data-overview-column="now" className="col-start-1 row-start-1 flex min-w-0 flex-col gap-10">
          <div className="flex min-w-0 max-w-[780px] flex-col gap-6">
            {view.answered && (
              <header data-overview-head className="flex flex-col gap-3 pt-4 pl-2.5">
                <div className="flex flex-wrap items-baseline gap-x-8 gap-y-3">
                  <h1 className="flex items-baseline gap-[14px] font-sans text-ink">
                    <span data-numeral className={`text-[64px] font-[220] font-stretch-125% leading-[0.9] tracking-[-0.03em] ${need > 0 ? "text-need" : "text-act"}`}>{need > 0 ? need : running.length}</span>{" "}
                    <span className="text-[22px] font-normal font-stretch-112% leading-none tracking-[-0.01em]">{need > 0 ? "need you" : "running"}</span>
                  </h1>
                  <div data-glyph-counts className="flex flex-wrap items-center gap-x-4 gap-y-1">
                    <GlyphCount count={running.length} words="running" tone="live" icon={STATE_ICONS.running} />
                    <GlyphCount count={waiting.length} words="waiting on a pull request" tone="wait" icon={<PullRequestGlyph />} />
                    <GlyphCount count={view.queued.length} words="queued" tone="ink-2" icon={STATE_ICONS.queued} />
                    <GlyphCount count={view.mergedToday.length} words="merged today" tone="live" icon={STATE_ICONS.merged} />
                  </div>
                </div>
                {need === 0 && (
                  <p className="flex items-center gap-2 font-sans text-[14px] text-ink-2">
                    <Glyph className="text-live">{STATE_ICONS.ready_to_merge}</Glyph>
                    Nothing needs you
                  </p>
                )}
              </header>
            )}
            {asking != null && tokenWanted(everyHost).length === 0 && <FirstLoad line={asking} />}
            <Notices
              stale={staleConsole(everyHost, origin)}
              silent={silentHosts(view.hosts, view.now)}
              lines={noticeLines(view.hosts, log.answers, view.now)}
            />
          </div>
          {loaded && need > 0 && (
            <Section label="Needs you" count={need} empty="">
              <FocusCard entries={view.needs} open={opened.open} toggle={opened.toggle} hosts={view.hosts} now={view.now} />
            </Section>
          )}
          <Section
            label="Running"
            count={shown(running.length)}
            aside={loaded && lanes.length > 0 ? <WorkerDots groups={lanes} /> : undefined}
            empty="Nothing running."
            footer={witnesses.map((line) => (
              <p key={line} data-witnesses className="px-2.5 pt-2.5 font-mono text-[12px] text-ink-3">{line}</p>
            ))}
          >
            <RunningRows rows={running} />
          </Section>
          <Section label="Waiting" count={shown(waiting.length)} empty="Nothing waits on a pull request.">
            <WaitingRows rows={waiting} readiness={view.readiness} />
          </Section>
        </div>
        <div data-overview-column="landed" className="contents min-[1680px]:col-start-2 min-[1680px]:row-start-1 min-[1680px]:flex min-[1680px]:min-w-0 min-[1680px]:flex-col min-[1680px]:gap-10">
          <div ref={weekBars} className="relative z-20 col-start-2 row-span-full hidden min-w-0 self-start min-[1200px]:sticky min-[1200px]:top-(--column-top) min-[1200px]:block min-[1680px]:static min-[1680px]:z-auto min-[1680px]:self-auto">
            <WeekBars rows={week.completeRows} now={view.now} colours={colours} />
          </div>
          <div className="col-start-1 row-start-2 mt-10 min-w-0 min-[1680px]:mt-0">
            <Section
              label="Merged"
              count={mergedReady ? merged.length : undefined}
              empty={picked.empty}
              fallback={mergedUnavailable ? <p role="alert" className="px-2.5 py-2.5 font-sans text-[13px] text-ink-2">Could not load merge history.</p> : undefined}
              footer={mergedPartial ? <p className="px-2.5 pt-2.5 font-mono text-[12px] text-ink-3">Could not load full merge history.</p> : undefined}
              aside={mergedLoaded ? (
                <span className="inline-flex items-center gap-3 py-1">
                  {mergedReady && more > 0 && (
                    <Link to="/runs" search={(previous: ScopeSearch) => ({ ...keepScope(previous), state: "merged", range })} className="inline-flex items-center gap-1.5 font-sans text-[13px] text-ink-2 hover:text-ink">
                      {more} more <span aria-hidden="true">→</span>
                    </Link>
                  )}
                  <Segmented label="Merged range" options={MERGED_RANGES} value={range} onPick={setRange} />
                </span>
              ) : undefined}
            >
              <MergedRows rows={merged.slice(0, SHOWN_MERGES)} colours={colours} now={view.now} />
            </Section>
          </div>
        </div>
        <div data-overview-column="log" className="col-start-2 row-span-full hidden min-w-0 flex-col self-start pt-[calc(var(--week-bars-height,0px)+2rem)] min-[1200px]:sticky min-[1200px]:top-(--column-top) min-[1200px]:flex min-[1200px]:h-[max(calc(var(--panel-height)-2.625rem),var(--log-floor))] min-[1680px]:col-start-3 min-[1680px]:row-auto min-[1680px]:pt-0">
          <DayLog entries={log.entries} className="min-h-0 flex-1" />
        </div>
      </div>
    </div>
  );
}
