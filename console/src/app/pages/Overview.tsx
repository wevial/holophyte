import { useContext, useLayoutEffect, useRef, useState, type CSSProperties, type ReactNode, type RefObject } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { useHeaderEffect } from "../appearance";
import { projectColours, useMergedRows } from "../dayLog";
import { DayLog } from "../components/DayLog";
import { FocusCard, useOpenEntry } from "../components/FocusCard";
import { Hint } from "../components/Hint";
import { MergedRows } from "../components/MergedRows";
import { FirstLoad, Notices } from "../components/Notices";
import { PullRequestGlyph, waitingRows, WaitingRows } from "../components/PrLane";
import { laneGroups, liveRuns, RunningRows, WorkerDots, witnessLines } from "../components/RunLane";
import { Section } from "../components/Section";
import { Segmented } from "../components/Segmented";
import { STATE_ICONS, TONE_TEXT } from "../components/StateDot";
import { WeekBars } from "../components/WeekBars";
import { firstLoadLine, noticeLines, silentHosts, staleConsole, tokenWanted } from "../notices";
import { useOverview } from "../overview";
import { dayAfter, localMonday, prefetchMergedSince, useDayLedger, useMergedSince, usePeerList } from "../queries";
import { keepScope, OriginContext, PollDepsContext, useConsolePeers, type ScopeSearch } from "../scope";
import type { Tone } from "../state";
import type { ShippedRow } from "../../lib/types";

const MERGED_RANGES = [
  { value: "today", label: "Today", back: null, empty: "Nothing merged yet today." },
  { value: "2d", label: "2d", back: 1, empty: "Nothing merged in the last 2 days." },
  { value: "7d", label: "7d", back: 6, empty: "Nothing merged in the last 7 days." },
] as const;

type MergedRange = (typeof MERGED_RANGES)[number]["value"];

function rangeSince(range: MergedRange, now: number): number | null {
  const option = MERGED_RANGES.find((candidate) => candidate.value === range);
  return option?.back == null ? null : dayAfter(new Date(now), -option.back);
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

const SECTION_TOP_STYLE = { "--section-top": "calc(var(--now-head-height, 0px) + 2.5rem)" } as CSSProperties;

const COLUMNS = [
  "grid grid-cols-[minmax(0,780px)]",
  "min-[1200px]:grid-cols-[minmax(0,780px)_290px] min-[1200px]:grid-rows-[auto_auto_1fr] min-[1200px]:gap-x-[46px]",
  "min-[1600px]:grid-cols-[minmax(0,780px)_330px]",
  "min-[1680px]:grid-cols-[minmax(0,1.15fr)_minmax(0,1fr)_380px] min-[1680px]:grid-rows-none min-[1680px]:gap-x-12",
  "[--log-floor:calc(var(--week-bars-height,0px)+6rem)] min-[1680px]:[--log-floor:4rem]",
  "[--column-top:min(0.875rem,calc((var(--panel-height)-2.625rem-var(--section-top,0px)-var(--log-floor))*1000))]",
].join(" ");

export function Overview() {
  const view = useOverview();
  const deps = useContext(PollDepsContext);
  const client = useQueryClient();
  const [range, setRange] = useState<MergedRange>("today");
  const { mergedRows } = useMergedRows();
  const pageSize = mergedRows === "all" ? Number.POSITIVE_INFINITY : mergedRows;
  const scopeKey = `${range}\0${view.project ?? ""}\0${mergedRows}`;
  const [mergedPage, setMergedPage] = useState({ key: scopeKey, limit: pageSize });
  if (mergedPage.key !== scopeKey) setMergedPage({ key: scopeKey, limit: pageSize });
  const mergedLimit = mergedPage.key === scopeKey ? mergedPage.limit : pageSize;
  const picked = MERGED_RANGES.find((option) => option.value === range) ?? MERGED_RANGES[0];
  const since = rangeSince(picked.value, view.now);
  const log = useDayLedger(view.hosts, view.now, deps);
  const week = useMergedSince(view.hosts, localMonday(view.now), deps.fetch);
  const ranged = useMergedSince(view.hosts, since, deps.fetch);
  const colours = projectColours(view.hosts);
  const origin = useContext(OriginContext);
  const { hosts: everyHost } = useConsolePeers();
  const peers = usePeerList(origin, everyHost.length === 0, deps);
  const asking = firstLoadLine(view.hosts, origin, peers);
  const loaded = asking == null;
  const opened = useOpenEntry(view.needs);
  const need = view.needs.length;
  const lanes = laneGroups(view.hosts);
  const running = liveRuns(lanes, view.now);
  const witnesses = witnessLines(lanes, view.now);
  const waiting = waitingRows(view.hosts, view.pullRequests, view.now);
  const shown = (count: number) => (loaded ? count : undefined);
  const merged = since == null ? view.mergedToday : ranged.rows;
  const mergedReady = since == null || ranged.settled;
  const displayed = merged.slice(0, mergedLimit);
  const lastMerged = useRef<ShippedRow[]>([]);
  const hostBases = new Set(view.hosts.map((host) => host.base));
  const kept = !loaded || mergedReady || since == null
    ? []
    : lastMerged.current.filter((row) => row.ended_ms >= since && (row.daemon == null || hostBases.has(row.daemon))).slice(0, mergedLimit);
  const visibleMerged = loaded ? (mergedReady ? displayed : kept) : [];
  useLayoutEffect(() => {
    lastMerged.current = visibleMerged;
  }, [visibleMerged]);
  const mergedCount = mergedReady ? shown(merged.length) : undefined;
  const more = merged.length - mergedLimit;
  const { effect } = useHeaderEffect();
  const hasBand = effect !== "none";
  const sectionTop = hasBand ? " min-[1200px]:mt-(--section-top)" : "";
  const logTop = hasBand ? " min-[1200px]:mt-(--section-top) min-[1680px]:mt-[calc(var(--section-top)-(2.75rem-30px)/2)]" : "";
  const weekBars = useRef<HTMLDivElement>(null);
  const page = useRef<HTMLDivElement>(null);
  const nowHead = useRef<HTMLDivElement>(null);
  useHeightVariable(weekBars, page, "--week-bars-height");
  useHeightVariable(nowHead, page, "--now-head-height");
  return (
    <div
      ref={page}
      style={hasBand ? SECTION_TOP_STYLE : undefined}
      className="pt-3.5 pr-8 pb-7 pl-8 min-[1200px]:pl-[54px]"
    >
      <div className={COLUMNS}>
        <div data-overview-column="now" className="col-start-1 row-start-1 flex min-w-0 flex-col gap-10">
          <div ref={nowHead} className="flex min-w-0 max-w-[780px] flex-col gap-6">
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
          <div ref={weekBars} className={`relative z-20 col-start-2 row-span-full hidden min-w-0 self-start min-[1200px]:sticky min-[1200px]:top-(--column-top) min-[1200px]:block min-[1680px]:static min-[1680px]:z-auto min-[1680px]:self-auto${sectionTop}`}>
            <WeekBars rows={week.rows} now={view.now} colours={colours} />
          </div>
          <div className="col-start-1 row-start-2 mt-10 min-w-0 min-[1680px]:mt-0">
            <Section
              label="Merged"
              count={mergedCount}
              keepBody={kept.length > 0}
              empty={picked.empty}
              aside={(
                <>
                  {mergedReady && more > 0 && (
                    <Link to="/runs" search={(previous: ScopeSearch) => ({ ...keepScope(previous), state: "merged", range })} className="inline-flex items-center gap-1.5 whitespace-nowrap font-sans text-[13px] text-ink-2 hover:text-ink">
                      {more} more <span aria-hidden="true">→</span>
                    </Link>
                  )}
                  <Segmented label="Merged range" options={MERGED_RANGES} value={range} onPick={setRange} onPreview={(option) => prefetchMergedSince(client, view.hosts, rangeSince(option, view.now), deps.fetch)} />
                </>
              )}
            >
              <MergedRows rows={visibleMerged} colours={colours} now={view.now} />
              {mergedReady && more > 0 && (
                <button type="button" onClick={() => setMergedPage({ key: scopeKey, limit: mergedLimit + pageSize })} className="self-start cursor-pointer px-2.5 py-2.5 font-sans text-[13px] text-ink-2 hover:text-ink">
                  Show more
                </button>
              )}
            </Section>
          </div>
        </div>
        <div data-overview-column="log" className={`col-start-2 row-span-full hidden min-w-0 flex-col self-start pt-[calc(var(--week-bars-height,0px)+2rem)] min-[1200px]:sticky min-[1200px]:top-(--column-top) min-[1200px]:flex min-[1200px]:h-[max(calc(var(--panel-height)-2.625rem-var(--section-top,0px)),var(--log-floor))] min-[1680px]:col-start-3 min-[1680px]:row-auto min-[1680px]:pt-0${logTop}`}>
          <DayLog entries={log.entries} className="day-log-fade min-h-0 flex-1" />
        </div>
      </div>
    </div>
  );
}
