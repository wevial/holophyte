import argparse
import sys
from pathlib import Path
from typing import Annotated, Literal, NotRequired, TypedDict

from holophyte.scout.scout_contract import ScoutDetail, ScoutRoutes, Scouts
from holophyte.serve.contract_emit import ClientDefault, check, render, write
from holophyte.serve.contract_pipeline import Harnesses, PipelineNumbers, PipelinePrompt
from holophyte.serve.contract_pr import PullRequestFacts, WaitsOn
from holophyte.serve.contract_prefs import Prefs
from holophyte.serve.contract_routes import ActiveRoute, RouteLabels, SeatProbes
from holophyte.serve.contract_routes import RouteProbe as RouteProbe
from holophyte.serve.contract_run import Precheck, Reverted, Round, RunStages
from holophyte.serve.contract_search import Search
from holophyte.serve.serve_history import Flow
from holophyte.serve.serve_merge_queue import MergeQueue

ROOT = Path(__file__).resolve().parents[2]
COMMAND = "python3 -m holophyte.serve.contract"
SCHEMA_DIR = Path("console/contract")
ZOD_FILE = Path("console/src/lib/contract.gen.ts")

Level = Literal["attention", "working", "none"]


class ToilWindow(TypedDict):
    interventions: int
    merged: int
    per_merge: float | None
    by_action: dict[str, int]
    by_actor: dict[str, int]


Toil = TypedDict("Toil", {"24h": ToilWindow, "7d": ToilWindow})


class Daemon(TypedDict):
    started_ms: int
    pid: int


class Supervisor(TypedDict):
    state: Literal["live", "stale", "none"]
    pid: int | None
    heartbeat_age_ms: int | None
    host: str | None


class Thresholds(TypedDict):
    heartbeat_stale_ms: int
    strikes: int
    run_cap: float


class StatusRun(TypedDict):
    id: int
    ticket: str
    ticket_url: str | None
    title: str
    phase: str
    stop_requested: str | None
    stop_action: Literal["pause", "abort", "abort_close"] | None
    step: str | None
    started_ms: int
    heartbeat_age_ms: int
    elapsed_ms: int
    working_ms: int | None
    work_started_ms: int | None
    agent_ms: int | None
    verify_ms: int | None
    run_count: int
    verify_started_ms: int | None
    time_box_ms: int | None
    round: int
    max_rounds: int
    strikes: int
    host: str | None
    pr_url: NotRequired[str | None]
    pr: NotRequired[PullRequestFacts | None]
    woke_ms: NotRequired[int | None]


class QueuedTicket(TypedDict):
    ticket: str
    ticket_url: str | None
    title: str
    reason: str | None
    pr_url: str | None
    waiting_ms: int


class WitnessSet(TypedDict):
    story: str
    keys: list[str]
    started_ms: int
    elapsed_ms: int


class Status(TypedDict):
    project: str
    admission: str
    hold_note: str | None
    workers: int
    schema_version: int
    active_routes: dict[str, ActiveRoute]
    route_probes: dict[str, SeatProbes]
    route_labels: RouteLabels
    workers_on_previous_build: int
    host: str
    now: int
    toil: Toil
    daemon: Daemon
    supervisor: Supervisor
    thresholds: Thresholds
    actions: NotRequired[bool]
    config_edit: bool
    reverts: NotRequired[bool]
    colour: NotRequired[Literal["auto", "violet", "teal", "green", "blue"]]
    runs: list[StatusRun]
    queued: list[QueuedTicket]
    witnesses: NotRequired[WitnessSet | None]


class Triage(TypedDict):
    choice: str | None
    confidence: float | None
    backend: str | None
    model: str | None
    requeued: bool | None


class BlockedItem(TypedDict):
    kind: Literal["blocked"]
    ticket: str
    ticket_url: str | None
    title: NotRequired[str]
    question: str | None
    run: int | None
    asked_ms: int | None
    pr_url: str | None
    park_kind: str | None
    pr: PullRequestFacts | None
    level: Literal["attention"]
    project: NotRequired[str]


class PrOpenItem(TypedDict):
    kind: Literal["pr_open"]
    ticket: str
    ticket_url: str | None
    title: str
    run: int | None
    pr_url: str
    park_kind: str | None
    reason: str
    asked_ms: int | None
    pr: PullRequestFacts
    round: NotRequired[int]
    waits_on: NotRequired[list[WaitsOn]]
    level: Literal["attention"]
    project: NotRequired[str]


class PausedItem(TypedDict):
    kind: Literal["paused"]
    ticket: str
    ticket_url: str | None
    title: str
    note: str | None
    run: int | None
    asked_ms: int | None
    pr_url: str | None
    level: Literal["attention"]
    project: NotRequired[str]


class StaleRunItem(TypedDict):
    kind: Literal["stale_run"]
    run: int
    ticket: str
    ticket_url: str | None
    title: NotRequired[str]
    phase: str
    heartbeat_age_ms: int
    pr_url: str | None
    level: Literal["attention"]
    project: NotRequired[str]


class FailedItem(TypedDict):
    kind: Literal["failed"]
    run: int
    ticket: str
    ticket_url: str | None
    title: NotRequired[str]
    reason: str | None
    ended_ms: int
    attempt: int
    pr_url: str | None
    triage: Triage | None
    level: Literal["attention"]
    project: NotRequired[str]


class StuckWaitItem(TypedDict):
    kind: Literal["stuck_wait"]
    ticket: str
    ticket_url: str | None
    title: str
    dependency: str
    dependency_state: Literal["needs_spec", "abandoned", "parked", "failed",
                              "closed"]
    reason: str | None
    behind: int
    level: Literal["attention"]
    project: NotRequired[str]


class SupervisorItem(TypedDict):
    kind: Literal["supervisor"]
    state: Literal["stale", "none"]
    heartbeat_age_ms: int | None
    level: Literal["attention"]
    project: NotRequired[str]


AttentionItem = (BlockedItem | PrOpenItem | PausedItem | StaleRunItem
                 | FailedItem | StuckWaitItem | SupervisorItem)


class Attention(TypedDict):
    level: Level
    items: list[AttentionItem]
    now: int
    project: str


class Peers(TypedDict):
    self: str
    peers: list[str]


class Build(TypedDict):
    daemon: str | None
    sweep: str | None
    head: str | None


class ConsoleBuild(TypedDict):
    served: str | None
    tree: str | None
    stale: bool
    reason: str | None
    failed_ms: int | None
    tried: str | None


SweepState = Literal["none", "unreadable", "running", "killed", "fresh",
                     "stale"]


class Sweep(TypedDict):
    started: int | None
    ended: int | None
    revision: str | None
    pid: int | None
    exit: int | None
    projects: dict[str, str] | None
    error: str | None
    state: SweepState


class HostRun(TypedDict):
    id: int
    ticket: str
    phase: str
    heartbeat_age_ms: int


class HostProject(TypedDict):
    name: str | None
    path: str
    store: str | None
    error: str | None
    host: str | None
    schema_version: int | None
    admission: str | None
    hold_note: str | None
    project_row: int | None
    supervisor: Supervisor | None
    runs: list[HostRun]
    workers_on_previous_build: int | None


class HostStatus(TypedDict):
    now: int
    daemon: Daemon
    build: Build
    console: ConsoleBuild
    sweep: Sweep
    actions: bool
    projects: list[HostProject]


class SweepStaleItem(TypedDict):
    kind: Literal["sweep_stale"]
    project: None
    state: SweepState
    started: int | None
    ended: int | None
    level: Literal["attention"]


class ProjectErrorItem(TypedDict):
    kind: Literal["project_error"]
    project: str | None
    path: str
    level: Literal["attention"]
    error: str


class NoStoreItem(TypedDict):
    kind: Literal["no_store"]
    project: str
    path: str
    level: Literal["attention"]
    detail: str


class NoProjectRowItem(TypedDict):
    kind: Literal["no_project_row"]
    project: str
    path: str
    level: Literal["attention"]
    detail: str


HostAttentionItem = (SweepStaleItem | ProjectErrorItem | NoStoreItem
                     | NoProjectRowItem | AttentionItem)


class HostAttention(TypedDict):
    level: Level
    items: list[HostAttentionItem]
    now: int


class RunDetailRun(TypedDict):
    id: int
    ticket: str
    ticket_url: str | None
    title: str
    phase: str
    attempt: int
    started_ms: int
    ended_ms: int | None
    outcome: str | None
    outcome_reason: str | None
    failure_kind: str | None
    park_kind: str | None
    elapsed_ms: int
    working_ms: int | None
    agent_ms: int | None
    verify_ms: int | None
    time_box_ms: int | None
    branch: str | None
    host: str | None
    heartbeat_age_ms: int | None
    merge_sha: str | None
    commit_url: str | None
    pr_url: str | None
    work_started_ms: int | None
    verify_started_ms: int | None
    approved_at: int | None
    approved_by: str | None
    max_rounds: int
    reverted: NotRequired[Reverted | None]


class AdvisoryFinding(TypedDict):
    tone: Literal["advisory"]
    message: str


class RunEvent(TypedDict):
    at: int
    kind: str
    summary: str


class ChainRound(TypedDict):
    round: int
    verdict: str
    reviewer_model: str | None


class ChainRun(TypedDict):
    id: int
    attempt: int
    outcome: str | None
    phase: str
    started_ms: int
    ended_ms: int | None
    elapsed_ms: int
    working_ms: int | None
    agent_ms: int | None
    verify_ms: int | None
    max_rounds: int
    turn_count: int
    rounds: list[ChainRound]


class RunChain(TypedDict):
    started_ms: int
    elapsed_ms: int
    working_ms: int | None
    agent_ms: int | None
    verify_ms: int | None
    runs: list[ChainRun]


class SteerNote(TypedDict):
    id: int
    kind: Literal["amendment", "hint"]
    note: str
    author: str
    at: int
    run: int | None
    consumed_by: int | None
    consumed_ms: int | None
    interrupt: bool
    withdrawn: bool


class RunCriterion(TypedDict):
    id: str
    n: int
    text: str
    status: Literal["met", "not_met", "unwitnessed"]
    note: str
    run: int
    round: int


class RunDetail(TypedDict):
    run: RunDetailRun
    rounds: list[Round]
    findings: list[AdvisoryFinding]
    events: list[RunEvent]
    chain: NotRequired[RunChain]
    steer_notes: list[SteerNote]
    criteria: list[RunCriterion]
    precheck: Precheck | None


class MergeFact(TypedDict):
    name: str
    ok: bool
    detail: str


class MergeReadiness(TypedDict):
    run: int
    ticket: str | None
    pr_url: str | None
    head_sha: str | None
    ready: bool
    reason: str | None
    detail: str | None
    facts: list[MergeFact]


class ConsoleAsk(TypedDict):
    id: int
    question: str
    author: str
    asked_ms: int
    answered_ms: int | None
    url: str | None
    answer: str | None


class RunAsks(TypedDict):
    run: int
    ticket: str
    pr_url: str | None
    asks: list[ConsoleAsk]


class RunFile(TypedDict):
    path: str
    status: Literal["A", "D", "M", "R"]
    added: int
    deleted: int


class RunFiles(TypedDict):
    run: int
    base: str
    head: str
    files: list[RunFile]
    total_added: int
    total_deleted: int
    truncated: bool


class RunTurn(TypedDict):
    id: int
    role: Literal["implement", "review", "adjudicate", "write", "trim"]
    label: str | None
    route: Literal["primary", "fallback"]
    seconds: float | None
    session_id: str | None
    ended_ms: int
    exit_status: int | None
    timed_out: bool
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: float | None


class RunTurns(TypedDict):
    turns: list[RunTurn]


class TranscriptEntry(TypedDict):
    speaker: Literal["user", "assistant", "command", "tool", "error"]
    text: str
    at_ms: int | None
    tool: str | None
    call: str | None
    summary: str | None
    failed: bool
    cut: bool


class Transcript(TypedDict):
    entries: list[TranscriptEntry]


class ShippedRow(TypedDict):
    id: int
    ticket: str
    ticket_url: str | None
    title: str
    rounds: int
    findings: int
    started_ms: int
    actual_min: float | None
    working_ms: int | None
    agent_ms: int | None
    verify_ms: int | None
    run_count: int
    ended_ms: int
    wall_min: float
    turn_count: int
    estimate_min: float | None
    merge_sha: str | None
    commit_url: str | None
    outcome: str
    outcome_reason: str | None
    pr_url: str | None
    host: str | None
    reverted: NotRequired[Reverted | None]


class Shipped(TypedDict):
    rows: list[ShippedRow]
    next_before: int | None
    limit: int


class HistoryRow(TypedDict):
    id: int
    ticket: str
    ticket_url: str | None
    title: str
    attempt: int
    phase: str
    outcome: str | None
    outcome_reason: str | None
    failure_kind: str | None
    park_kind: str | None
    started_ms: int
    ended_ms: int | None
    elapsed_ms: int
    working_ms: int | None
    estimate_ms: int | None
    heartbeat_age_ms: int | None
    rounds: int
    max_rounds: int
    findings: NotRequired[int]
    merge_sha: NotRequired[str | None]
    commit_url: NotRequired[str | None]
    additions: NotRequired[int | None]
    deletions: NotRequired[int | None]
    resumed_as: NotRequired[int | None]
    implementer: NotRequired[str | None]
    pr_url: str | None
    host: str | None
    reverted: NotRequired[Reverted | None]


class HistoryStateCounts(TypedDict):
    active: int
    merged: int
    failed: int
    abandoned: int


class HistoryCounts(TypedDict):
    state: HistoryStateCounts
    failure: dict[str, int]
    implementer: dict[str, int]


class History(TypedDict):
    rows: list[HistoryRow]
    since: int
    until: int | None
    limit: int
    offset: NotRequired[int]
    sort: NotRequired[Literal["started", "ended", "duration", "rounds",
                              "state"]]
    order: NotRequired[Literal["asc", "desc"]]
    truncated: bool
    total: int
    counts: NotRequired[HistoryCounts]
    implementers: NotRequired[list[str]]
    now: int


class HoldRow(TypedDict):
    id: int
    at: int
    action: Literal["hold", "release_hold", "disable"]
    note: str | None
    actor: Literal["maintainer", "operator", "supervisor"] | None


class Holds(TypedDict):
    admission: Literal["enabled", "held", "disabled"]
    note: str | None
    rows: list[HoldRow]
    limit: int
    truncated: bool


class RunLedgerEntry(TypedDict):
    at: int
    kind: str
    source: str
    text: str
    cleared: NotRequired[str | None]
    waited_ms: NotRequired[int | None]
    action: NotRequired[str]
    tone: NotRequired[str]
    schema_to: NotRequired[int]
    schema_from: NotRequired[int]
    project: NotRequired[str]


class LedgerEntry(RunLedgerEntry):
    run: int | None
    ticket: str | None
    pr_url: str | None
    failure_kind: NotRequired[str]


class ActiveOutage(TypedDict):
    project: int
    run: None
    ticket: None
    kind: Literal["route_down"]
    source: str
    at: int
    reason: str
    text: str


class Ledger(TypedDict):
    entries: list[LedgerEntry]
    active_outages: list[ActiveOutage]
    since: int
    limit: int


class FindingsRun(TypedDict):
    run: int
    ticket: str
    title: str
    phase: str
    outcome: str | None
    ended_ms: int | None
    pr_url: str | None
    rounds: list[Round]
    ledger: list[RunLedgerEntry]
    advisories: list[AdvisoryFinding]


class FollowUpRow(TypedDict):
    id: int
    run: int
    ticket: str
    kind: Literal["feature", "guardrail"]
    text: str
    path: str | None
    line: int | None
    created_ms: int
    settled_ms: int | None
    state: Literal["pending", "filed", "duplicate", "ledger", "superseded",
                   "unfiled", "addressed", "being_fixed"]
    filed_as: str | None
    duplicate_of: str | None
    error: str | None
    addressed_by: NotRequired[str | None]
    being_fixed_by: NotRequired[str | None]


class TicketDefect(TypedDict):
    ticket: str
    run: int
    kind: Literal["contradiction", "criterion_stuck", "review_stuck"]
    criteria: list[str]
    reason: str
    at: int
    revision: int
    revised_ms: int
    requeue_note: str | None


class Findings(TypedDict):
    since: int
    until: Annotated[int | None, ClientDefault(None)]
    limit: int
    runs: list[FindingsRun]
    follow_ups: list[FollowUpRow]
    ticket_defects: Annotated[list[TicketDefect], ClientDefault([])]
    linkable: NotRequired[bool]


class BoardTicket(TypedDict):
    ticket: str
    ticket_url: str | None
    title: str
    time_box_ms: int | None
    run: int | None
    question: str | None
    waits_on: list[str]
    mirrored_ms: int
    column: str | None
    priority: int | None
    labels: list[str]
    revision: int
    reverted: NotRequired[Reverted | None]


class BoardColumn(TypedDict):
    state: Literal["backlog", "needs_spec", "blocked_on_deps", "ready",
                   "blocked_on_operator", "in_flight"]
    tickets: list[BoardTicket]


class BoardStory(TypedDict):
    ticket: str
    title: str
    children: list[str]
    merged: int
    total: int


class Board(TypedDict):
    columns: list[BoardColumn]
    stories: list[BoardStory]
    editable: bool
    now: int


class RevisionStamp(TypedDict):
    revision: int
    at: int
    author: str


class TicketRevision(RevisionStamp):
    title: str
    body: str
    priority: int | None
    labels: list[str]
    column: str | None


class ClaimedSnapshot(TypedDict):
    revision: None
    title: str
    acceptance_criteria: list[str]
    verification_commands: list[str]


class TicketNote(TypedDict):
    id: int
    at: int
    author: str
    kind: str
    text: str
    posted_ms: int | None
    post_error: str | None


class TicketRun(TypedDict):
    run: int
    attempt: int
    phase: str
    outcome: str | None
    rounds: int
    pr_url: str | None
    started_ms: int
    ended_ms: int | None


class TicketSteer(TypedDict):
    id: int
    kind: Literal["amendment", "hint"]
    note: str
    author: str
    at: int
    run: int | None
    read_by: int | None
    read_ms: int | None
    withdrawn: bool


class TicketCriterion(TypedDict):
    id: str
    text: str


class TicketDetail(TypedDict):
    ticket: str
    ticket_url: str | None
    title: str
    status: str
    body: str
    acceptance_criteria: list[str]
    criteria: list[TicketCriterion]
    verification_commands: list[str]
    time_box_ms: int | None
    run: int | None
    mirrored_ms: int
    current: TicketRevision | None
    claimed: TicketRevision | ClaimedSnapshot | None
    revisions: list[RevisionStamp]
    notes: list[TicketNote]
    runs: list[TicketRun]
    steers: list[TicketSteer]
    reverted: NotRequired[Reverted | None]


class TicketSearch(TypedDict):
    q: str
    tickets: list[str]


class TicketCheck(TypedDict):
    problems: list[str]
    advisories: list[str]
    blocks: bool


class StoryChildRow(TypedDict):
    ticket: str
    title: str
    status: Literal["needs_spec", "ready", "in_flight", "blocked_on_deps",
                    "blocked_on_operator", "merged", "abandoned"]
    column: Literal["backlog", "ready", "canceled"] | None
    time_box_ms: int | None
    run: int | None
    merged_ms: int | None
    role: Literal["completes", "advances", "scaffolding"]
    witness_keys: list[str]
    depends_on: list[str]


class StoryWitnessRow(TypedDict):
    key: str
    criterion: str
    verdict: Literal["absent", "red", "green", "error"] | None
    main_sha: str | None
    at: int | None


class StoryDecisionRow(TypedDict):
    id: int
    kind: Literal["unmet", "regressed", "plan_drift"]
    ticket: str | None
    question: str
    options: list[str]
    default_option: str
    answer: str | None
    answered_by: str | None
    answered_ms: int | None
    at: int


class StoryDetail(TypedDict):
    ticket: str
    title: str
    state: Literal["planned", "approved", "parked", "closed", "abandoned"]
    generation: int
    children: list[StoryChildRow]
    witnesses: list[StoryWitnessRow]
    decisions: list[StoryDecisionRow]


class PathMatch(TypedDict):
    entry: str
    count: int


class PathMatches(TypedDict):
    ref: str
    sha: str
    matches: list[PathMatch]


class TrackedDir(TypedDict):
    path: str
    files: int
    dirs: list[str]
    leaves: list[str]


class TrackedTree(TypedDict):
    ref: str
    sha: str
    files: int
    dirs: list[TrackedDir]


ROUTES = {
    "status": (Status, "GET /status"),
    "attention": (Attention, "GET /attention"),
    "peers": (Peers, "GET /peers"),
    "host-status": (HostStatus, "GET /status at a host daemon's root"),
    "host-attention": (HostAttention, "GET /attention at a host daemon's root"),
    "prefs": (Prefs, "GET /prefs at a host daemon's root"),
    "run-detail": (RunDetail, "GET /runs/N"),
    "run-merge": (MergeReadiness, "GET /runs/N/merge"),
    "run-asks": (RunAsks, "GET /runs/N/asks"),
    "run-files": (RunFiles, "GET /runs/N/files"),
    "run-turns": (RunTurns, "GET /runs/N/turns"),
    "run-transcript": (Transcript, "GET /runs/N/turns/T/transcript"),
    "run-stages": (RunStages, "GET /runs/N/stages"),
    "pipeline": (PipelineNumbers, "GET /pipeline"),
    "pipeline-prompt": (PipelinePrompt, "GET /pipeline/prompts/KEY"),
    "harnesses": (Harnesses, "GET /harnesses"),
    "shipped": (Shipped, "GET /shipped"),
    "history": (History, "GET /history"),
    "flow": (Flow, "GET /flow"),
    "holds": (Holds, "GET /holds"),
    "ledger": (Ledger, "GET /ledger"),
    "findings": (Findings, "GET /findings"),
    "board": (Board, "GET /board"),
    "ticket": (TicketDetail, "GET /tickets/KEY"),
    "ticket-check": (TicketCheck, "POST /tickets/check"),
    "ticket-search": (TicketSearch, "GET /tickets?q=TEXT"),
    "search": (Search, "GET /search?q=TEXT"),
    "story": (StoryDetail, "GET /stories/KEY"),
    "scouts": (Scouts, "GET /scouts"),
    "scout": (ScoutDetail, "GET /scouts/ID"),
    "scout-routes": (ScoutRoutes, "GET /scouts/routes"),
    "merge-queue": (MergeQueue, "GET /merge-queue"),
    "path-matches": (PathMatches, "GET /config/path-matches?key=KEY&entry=E"),
    "tracked-tree": (TrackedTree, "GET /config/tracked-tree"),
}


def main(argv=None, root=ROOT):
    parser = argparse.ArgumentParser(prog=COMMAND, description=(
        f"Write {SCHEMA_DIR}/*.schema.json and {ZOD_FILE} from the poll"
        " routes' TypedDicts."))
    parser.add_argument("--check", action="store_true",
                        help="write nothing; exit 1 if a file would change")
    args = parser.parse_args(argv)
    files = render(ROUTES, SCHEMA_DIR, ZOD_FILE, COMMAND)
    if not args.check:
        write(root, files, SCHEMA_DIR)
        return 0
    drift = check(root, files, SCHEMA_DIR)
    if not drift:
        return 0
    for line in drift:
        print(line, file=sys.stderr)
    print(f"regenerate with `{COMMAND}`", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
