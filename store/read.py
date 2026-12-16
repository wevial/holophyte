from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

import store.schema
from store.run_reads import (  # noqa: F401
    SQLITE_INT64_MAX,
    SQLITE_INT64_MIN,
    ApprovedCandidate,
    ChainRun,
    CriteriaEvent,
    EndedRun,
    FailedAttempt,
    LiveRun,
    MergedRun,
    ParkFacts,
    PrRun,
    RecentFailedRun,
    RecentRun,
    RunSnapshot,
    Toil,
    _pr_seen_media,
    _pr_seen_media_sql,
    admission_changes,
    approved_candidate,
    babysit_note,
    criteria_events,
    ended_runs,
    failed_attempts_since,
    finished_runs,
    implementer_labels,
    last_ended_runs,
    last_event_at,
    last_independent_verdict,
    latest_human_intervention_at,
    latest_intervention,
    live_runs,
    merged_runs,
    newest_run_id,
    park_facts,
    recent_failed_runs,
    recent_runs,
    reverted_runs,
    reverted_tickets,
    round_caps,
    run_chains,
    run_counts,
    run_snapshot,
    runs_for_prs,
    stranded_runs,
    stranded_tickets,
    toil_since,
    witness_prechecks,
)

_lock_wait = ContextVar("read_lock_wait", default=None)


@contextmanager
def lock_wait(seconds):
    """Per context: no other thread's reads change, and a writer still queues."""
    token = _lock_wait.set(seconds)
    try:
        yield
    finally:
        _lock_wait.reset(token)


def open_readonly(path) -> sqlite3.Connection:
    """`row_factory` stays unset: each read's tuple shape is its contract."""
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    wait = _lock_wait.get()
    return sqlite3.connect(uri, uri=True, timeout=(
        store.schema.BUSY_TIMEOUT_S if wait is None else wait))


@dataclass(frozen=True)
class Ticket:
    id: int
    linearIssueId: str
    linearIdentifier: str
    status: str
    activeRunId: int | None
    lastRunId: int | None
    blockedQuestion: str | None = None
    boardState: str | None = None
    boardStateType: str | None = None
    pushState: str | None = None
    pushFrom: str | None = None
    pushAt: int | None = None


def _ticket_state_type_sql(conn, alias=""):
    columns = {row[1] for row in conn.execute("PRAGMA table_info(tickets)")}
    return f"{alias}boardStateType" if "boardStateType" in columns else "NULL"


def ticket_by_id(conn, ticket_id):
    state_type = _ticket_state_type_sql(conn)
    row = conn.execute(
        "SELECT id, linearIssueId, linearIdentifier, status,"
        " activeRunId, lastRunId, blockedQuestion, boardState,"
        f" {state_type}, pushState, pushFrom, pushAt FROM tickets"
        " WHERE id = ?",
        (ticket_id,)).fetchone()
    if row is None:
        return None
    return Ticket(id=row[0], linearIssueId=row[1], linearIdentifier=row[2],
                  status=row[3], activeRunId=row[4], lastRunId=row[5],
                  blockedQuestion=row[6], boardState=row[7],
                  boardStateType=row[8], pushState=row[9], pushFrom=row[10],
                  pushAt=row[11])


@dataclass(frozen=True)
class BlockedTicket:
    id: int
    linearIdentifier: str
    blockedQuestion: str | None
    runId: int | None = None
    askedMs: int | None = None
    prUrl: str | None = None
    parkKind: str | None = None
    prSeenChecks: str | None = None
    prSeenReview: str | None = None
    prSeenThreads: int | None = None
    prSeenOpenThreads: int | None = None
    prSeenOpenThreadsFloor: int | None = None
    prSeenTitle: str | None = None
    prSeenState: str | None = None
    prSeenAdditions: int | None = None
    prSeenDeletions: int | None = None
    prSeenChangedFiles: int | None = None
    prSeenPreviewUrl: str | None = None
    prSeenScreenshots: str | None = None
    prSeenVideos: str | None = None
    title: str | None = None
    ticketUrl: str | None = None
    boardState: str | None = None
    boardStateType: str | None = None
    outcome: str | None = None
    reviewRoundCount: int = 0
    waitsOn: tuple[tuple[str, str | None], ...] = ()


def blocked_tickets(conn, project_id=None):
    columns = {row[1] for row in conn.execute("PRAGMA table_info(runs)")}
    pr_state = "r.prSeenState" if "prSeenState" in columns else "NULL AS prSeenState"
    state_type = _ticket_state_type_sql(conn, "t.")
    where, params = "t.status = 'blocked_on_operator'", ()
    if project_id is not None:
        where += " AND t.projectId = ?"
        params = (project_id,)
    rows = conn.execute(
        "SELECT t.id, t.linearIdentifier, t.blockedQuestion, r.id,"
        " (SELECT MAX(i.at) FROM interventions i"
        "  WHERE i.runId = r.id AND i.\"action\" = 'redirect'),"
        " r.lastHeartbeat, r.prUrl, r.prSeenChecks, r.prSeenReview,"
        " r.prSeenThreads, t.url, t.boardState, r.parkKind, r.prSeenTitle,"
        " t.title, r.outcome, r.prSeenOpenThreads, r.prSeenOpenThreadsFloor,"
        f" {pr_state},"
        " (SELECT COUNT(*) FROM reviewRounds rr WHERE rr.runId = r.id"
        " AND rr.verdict != 'error'),"
        " t.projectId, t.dependsOn,"
        f" {_pr_seen_media_sql(columns)}, {state_type}"
        " FROM tickets t LEFT JOIN runs r ON r.id = t.lastRunId"
        f" WHERE {where} ORDER BY t.id", params).fetchall()
    deps = _dependency_rows(conn) if any(
        json.loads(row[21]) for row in rows) else {}
    return [BlockedTicket(id=row[0], linearIdentifier=row[1],
                          blockedQuestion=row[2], runId=row[3],
                          askedMs=row[4] if row[4] is not None else row[5],
                          prUrl=row[6], prSeenChecks=row[7],
                          prSeenReview=row[8], prSeenThreads=row[9], ticketUrl=row[10],
                          boardState=row[11], boardStateType=row[28],
                          parkKind=row[12],
                          prSeenTitle=row[13], title=row[14], outcome=row[15],
                          prSeenOpenThreads=row[16],
                          prSeenOpenThreadsFloor=row[17], prSeenState=row[18],
                          reviewRoundCount=row[19],
                          waitsOn=_unmerged(deps, row[20], json.loads(row[21])),
                          **_pr_seen_media(row[22:28]))
            for row in rows]


def _dependency_rows(conn):
    return {(row[0], row[1]): row[2:] for row in conn.execute(
        "SELECT t.projectId, t.linearIssueId, t.linearIdentifier, t.status,"
        " r.prUrl FROM tickets t"
        " LEFT JOIN runs r ON r.id = COALESCE(t.activeRunId, t.lastRunId)")}


def _unmerged(deps, project_id, depends_on):
    waits = []
    for issue in depends_on:
        identifier, status, pr_url = deps.get((project_id, issue),
                                              (issue, None, None))
        if status != "merged":
            waits.append((identifier, pr_url))
    return tuple(waits)


@dataclass(frozen=True)
class OpenTicket:
    id: int
    linearIdentifier: str
    title: str
    status: str
    timeBoxMs: int | None
    activeRunId: int | None
    blockedQuestion: str | None
    waitsOn: tuple[str, ...]
    mirroredAt: int
    ticketUrl: str | None = None
    boardColumn: str | None = None
    priority: int | None = None
    labels: tuple[str, ...] = ()
    revision: int = 0


def open_tickets(conn, project_id=None):
    scope = "" if project_id is None else " AND projectId = ?"
    params = () if project_id is None else (project_id,)
    rows = conn.execute(
        "SELECT id, linearIssueId, linearIdentifier, title, status,"
        " timeBoxMs, activeRunId, blockedQuestion, dependsOn, mirroredAt, url,"
        " boardColumn, priority, labels, revision"
        " FROM tickets WHERE status NOT IN ('merged', 'abandoned')"
        + scope + " ORDER BY linearIdentifier", params).fetchall()
    mirrored = {row[1]: row[2] for row in rows}
    closed = {row[0] for row in conn.execute(
        "SELECT linearIssueId FROM tickets"
        " WHERE status IN ('merged', 'abandoned')")}
    return [OpenTicket(id=row[0], linearIdentifier=row[2], title=row[3],
                       status=row[4], timeBoxMs=row[5], activeRunId=row[6],
                       blockedQuestion=row[7],
                       waitsOn=tuple(mirrored.get(dep, dep)
                                     for dep in json.loads(row[8])
                                     if dep not in closed),
                       mirroredAt=row[9], ticketUrl=row[10],
                       boardColumn=row[11], priority=row[12],
                       labels=tuple(json.loads(row[13])), revision=row[14])
            for row in rows]


def _holds(needle, *texts):
    return any(needle in (text or "").lower() for text in texts)


def _matching_tickets(conn, needle):
    rows = conn.execute("SELECT linearIdentifier, title, status, body, labels"
                        " FROM tickets ORDER BY linearIdentifier")
    return (row for row in rows
            if _holds(needle, *row[:2], row[3], *json.loads(row[4] or "[]")))


def search_tickets(conn, query):
    return [row[0] for row in _matching_tickets(conn, query.lower())]


def search(conn, text, limit, findings_of=None):
    needle = text.lower()
    run_id = int(text) if text.isascii() and text.isdigit() else None
    runs = conn.execute(
        "SELECT r.id, t.linearIdentifier, t.title, r.phase, r.outcome,"
        " r.startedAt FROM runs r JOIN tickets t ON t.id = r.ticketId"
        " ORDER BY r.startedAt DESC, r.id DESC")
    scouts = conn.execute(
        "SELECT s.id, s.phase, s.title, (SELECT json_extract(r.report,"
        " '$.title') FROM scoutReports r WHERE r.scoutId = s.id"
        " AND r.pass = 1), s.ask FROM scouts s ORDER BY s.id DESC")
    return {"tickets": list(islice(_matching_tickets(conn, needle), limit)),
            "runs": list(islice((row for row in runs if row[0] == run_id
                                 or _holds(needle, *row[1:3])), limit)),
            "scouts": list(islice((row for row in scouts
                                   if _holds(needle, *row[2:])), limit)),
            "findings": list(islice(
                _matching_findings(conn, needle, findings_of), limit))}


def _matching_findings(conn, needle, findings_of):
    rounds = conn.execute("SELECT runId, round, findings FROM reviewRounds"
                          " ORDER BY runId DESC, round DESC")
    for run_id, number, findings in rounds:
        for stored in json.loads(findings):
            for served in ([stored] if findings_of is None
                           else findings_of([stored])):
                if _holds(needle, *(row.get(key) for row in (stored, served)
                                    for key in ("message", "title", "path"))):
                    yield run_id, number, served


@dataclass(frozen=True)
class StoryMember:
    linearIdentifier: str
    status: str


@dataclass(frozen=True)
class OpenStory:
    linearIdentifier: str
    title: str
    children: tuple[StoryMember, ...]


def open_stories(conn):
    rows = conn.execute(
        "SELECT p.linearIdentifier, p.title, c.linearIdentifier, c.status"
        " FROM stories s JOIN tickets p ON p.id = s.ticketId"
        " LEFT JOIN (SELECT DISTINCT storyId, ticketId FROM storyChildren) k"
        " ON k.storyId = s.ticketId LEFT JOIN tickets c ON c.id = k.ticketId"
        " WHERE p.status NOT IN ('merged', 'abandoned')"
        " ORDER BY p.linearIdentifier, c.linearIdentifier").fetchall()
    stories = {}
    for parent, title, child, status in rows:
        children = stories.setdefault(parent, (title, []))[1]
        if child is not None:
            children.append(StoryMember(child, status))
    return [OpenStory(linearIdentifier=parent, title=title,
                      children=tuple(children))
            for parent, (title, children) in stories.items()]


@dataclass(frozen=True)
class MirroredTicket:
    id: int
    linearIdentifier: str
    title: str
    status: str
    body: str
    acceptanceCriteria: tuple[str, ...]
    verificationCommands: tuple[str, ...]
    timeBoxMs: int | None
    activeRunId: int | None
    mirroredAt: int
    ticketUrl: str | None = None
    revision: int = 0
    claimedRevision: int | None = None
    claimedSnapshot: str | None = None


def ticket_by_identifier(conn, identifier):
    row = conn.execute(
        "SELECT t.id, t.linearIdentifier, t.title, t.status, t.body,"
        " t.acceptanceCriteria, t.verificationCommands, t.timeBoxMs,"
        " t.activeRunId, t.mirroredAt, t.url, t.revision, r.revision,"
        " r.ticketSnapshot FROM tickets t LEFT JOIN runs r"
        " ON r.id = t.activeRunId WHERE t.linearIdentifier = ?",
        (identifier,)).fetchone()
    if row is None:
        return None
    return MirroredTicket(id=row[0], linearIdentifier=row[1], title=row[2],
                          status=row[3], body=row[4],
                          acceptanceCriteria=tuple(json.loads(row[5])),
                          verificationCommands=tuple(json.loads(row[6])),
                          timeBoxMs=row[7], activeRunId=row[8],
                          mirroredAt=row[9], ticketUrl=row[10],
                          revision=row[11], claimedRevision=row[12],
                          claimedSnapshot=row[13])


@dataclass(frozen=True)
class TicketRevision:
    revision: int
    at: int
    author: str
    title: str
    body: str
    priority: int | None
    labels: tuple[str, ...]
    column: str | None


def ticket_revisions(conn, ticket_id):
    return [TicketRevision(revision=row[0], at=row[1], author=row[2],
                           title=row[3], body=row[4], priority=row[5],
                           labels=tuple(json.loads(row[6])), column=row[7])
            for row in conn.execute(
                "SELECT revision, at, author, title, body, priority, labels,"
                " boardColumn FROM ticketRevisions WHERE ticketId = ?"
                " ORDER BY revision DESC", (ticket_id,))]


@dataclass(frozen=True)
class PendingNote:
    id: int
    ticketId: int
    issueId: str
    identifier: str
    at: int
    text: str


def pending_notes(conn, project_id):
    return [PendingNote(*row) for row in conn.execute(
        "SELECT n.id, n.ticketId, t.linearIssueId, t.linearIdentifier, n.at,"
        " n.text FROM ticketNotes n JOIN tickets t ON t.id = n.ticketId"
        " WHERE t.projectId = ? AND n.postedAt IS NULL"
        " AND t.goneSince IS NULL ORDER BY n.at, n.id", (project_id,))]


@dataclass(frozen=True)
class TicketNote:
    id: int
    at: int
    author: str
    kind: str
    text: str
    postedAt: int | None
    postError: str | None


def ticket_notes(conn, ticket_id):
    return [TicketNote(*row) for row in conn.execute(
        "SELECT id, at, author, kind, text, postedAt, postError"
        " FROM ticketNotes WHERE ticketId = ? ORDER BY at, id", (ticket_id,))]


@dataclass(frozen=True)
class TicketRun:
    id: int
    attempt: int
    phase: str
    outcome: str | None
    rounds: int
    prUrl: str | None
    startedAt: int
    endedAt: int | None


def ticket_runs(conn, ticket_id):
    return [TicketRun(*row) for row in conn.execute(
        "SELECT r.id, r.attempt, r.phase, r.outcome,"
        " (SELECT COUNT(*) FROM reviewRounds rr WHERE rr.runId = r.id),"
        " r.prUrl, r.startedAt, r.endedAt FROM runs r WHERE r.ticketId = ?"
        " ORDER BY r.attempt DESC, r.id DESC", (ticket_id,))]


def pull_request_runs(conn, run_id):
    return conn.execute(
        "SELECT s.id, s.endedAt FROM runs r JOIN runs s"
        " ON s.ticketId = r.ticketId AND (s.id = r.id OR s.prUrl = r.prUrl)"
        " WHERE r.id = ? ORDER BY s.id", (run_id,)).fetchall()


@dataclass(frozen=True)
class ReviewRound:
    id: int
    linearIdentifier: str
    round: int
    verdict: str
    reviewerModel: str
    verificationResults: str
    findings: str
    startedAt: int
    endedAt: int | None


def review_rounds(conn):
    """In no particular order: the caller sorts and must not lean on SQLite's."""
    rows = conn.execute(
        "SELECT rr.id, t.linearIdentifier, rr.round, rr.verdict,"
        " rr.reviewerModel, rr.verificationResults, rr.findings,"
        " rr.startedAt, rr.endedAt"
        " FROM reviewRounds rr JOIN runs r ON r.id = rr.runId"
        " JOIN tickets t ON t.id = r.ticketId").fetchall()
    return [ReviewRound(id=row[0], linearIdentifier=row[1], round=row[2],
                        verdict=row[3], reviewerModel=row[4],
                        verificationResults=row[5], findings=row[6],
                        startedAt=row[7], endedAt=row[8])
            for row in rows]


@dataclass(frozen=True)
class EndedRound:
    round: int
    findings: str


def newest_ended_rounds(conn, run_id, count=2):
    rows = conn.execute(
        "SELECT round, findings FROM reviewRounds"
        " WHERE runId = ? AND endedAt IS NOT NULL"
        " ORDER BY round DESC LIMIT ?", (run_id, count)).fetchall()
    return [EndedRound(round=row[0], findings=row[1]) for row in rows]


@dataclass(frozen=True)
class RunDetail:
    id: int
    linearIdentifier: str
    title: str
    phase: str
    attempt: int
    startedAt: int
    endedAt: int | None
    lastHeartbeat: int
    outcome: str | None
    timeBoxMs: int | None
    branch: str | None
    host: str | None
    mergeSha: str | None
    reviewRoundCap: int | None
    prUrl: str | None = None
    workingMs: int | None = None
    workStartedAt: int | None = None
    verifyMs: int | None = None
    verifyStartedAt: int | None = None
    ticketUrl: str | None = None
    approvedAt: int | None = None
    approvedBy: str | None = None
    ticketId: int | None = None
    outcomeReason: str | None = None
    failureKind: str | None = None
    parkKind: str | None = None


def run_detail(conn, run_id):
    row = conn.execute(
        "SELECT r.id, t.linearIdentifier, t.title, r.phase, r.attempt,"
        " r.startedAt, r.endedAt, r.lastHeartbeat, r.outcome, r.timeBoxMs,"
        " r.branch, r.host, r.mergeSha, r.reviewRoundCap, r.prUrl,"
        " r.workingMs, r.workStartedAt, t.url, r.approvedAt, r.approvedBy,"
        " r.verifyMs, r.verifyStartedAt, r.ticketId, r.outcomeReason,"
        " r.failureKind, r.parkKind"
        " FROM runs r JOIN tickets t ON t.id = r.ticketId"
        " WHERE r.id = ?", (run_id,)).fetchone()
    if row is None:
        return None
    return RunDetail(id=row[0], linearIdentifier=row[1], title=row[2],
                     phase=row[3], attempt=row[4], startedAt=row[5],
                     endedAt=row[6], lastHeartbeat=row[7], outcome=row[8],
                     timeBoxMs=row[9], branch=row[10], host=row[11],
                     mergeSha=row[12], reviewRoundCap=row[13],
                     prUrl=row[14], workingMs=row[15], workStartedAt=row[16],
                     ticketUrl=row[17], approvedAt=row[18], approvedBy=row[19],
                     verifyMs=row[20], verifyStartedAt=row[21],
                     ticketId=row[22], outcomeReason=row[23],
                     failureKind=row[24], parkKind=row[25])


@dataclass(frozen=True)
class RunRound:
    round: int
    startedAt: int
    endedAt: int | None
    verdict: str
    reviewerModel: str
    findings: str
    reply: str | None


def rounds_of(conn, run_id):
    reply = ("reply" if "reply" in {row[1] for row in conn.execute(
        "PRAGMA table_info(reviewRounds)")} else "NULL")
    rows = conn.execute(
        "SELECT round, startedAt, endedAt, verdict, reviewerModel, findings,"
        f" {reply} FROM reviewRounds WHERE runId = ? ORDER BY round",
        (run_id,)).fetchall()
    return [RunRound(round=row[0], startedAt=row[1], endedAt=row[2],
                     verdict=row[3], reviewerModel=row[4], findings=row[5],
                     reply=row[6])
            for row in rows]


@dataclass(frozen=True)
class NarrativeEvent:
    at: int
    kind: str
    summary: str


def narrative_events(conn, run_id, detail_kinds=()):
    marks = ", ".join("?" for _ in detail_kinds)
    rows = conn.execute(
        "SELECT at, kind, summary FROM runEvents"
        " WHERE runId = ? AND (level = 'narrative'"
        + (f" OR kind IN ({marks})" if detail_kinds else "")
        + ") ORDER BY seq",
        (run_id, *detail_kinds)).fetchall()
    return [NarrativeEvent(at=row[0], kind=row[1], summary=row[2])
            for row in rows]


def latest_event_summary(conn, run_id, kind):
    row = conn.execute(
        "SELECT summary FROM runEvents WHERE runId = ? AND kind = ?"
        " ORDER BY seq DESC LIMIT 1", (run_id, kind)).fetchone()
    return row[0] if row else None


@dataclass(frozen=True)
class RunEvent:
    id: int
    runId: int
    ticket: str | None
    at: int
    kind: str
    summary: str


def narrative_events_after(conn, after_id, since):
    rows = conn.execute(
        "SELECT runEvents.id, runEvents.runId, tickets.linearIdentifier,"
        " runEvents.at, runEvents.kind, runEvents.summary"
        " FROM runEvents JOIN runs ON runs.id = runEvents.runId"
        " LEFT JOIN tickets ON tickets.id = runs.ticketId"
        " WHERE runEvents.id > ? AND runEvents.at >= ?"
        " AND runEvents.level = 'narrative' ORDER BY runEvents.id",
        (after_id, since)).fetchall()
    return [RunEvent(*row) for row in rows]


@dataclass(frozen=True)
class LedgerEntry:
    id: int
    runId: int
    ticketId: int
    at: int
    kind: str
    text: str
    source: str
    cleared: str | None = None
    waitedMs: int | None = None


_LEDGER_MARKS = (
    " (SELECT MAX(i.at) FROM interventions i"
    "  WHERE i.runId = ledger.runId AND i.\"action\" = 'redirect'"
    "  AND i.at < ledger.at),"
    " (SELECT r.endedAt FROM runs r"
    "  WHERE r.id = ledger.runId AND r.endedAt < ledger.at)")


def _cleared_by(kind, at, asked, ended):
    """The rule docs/reference/http.md states; the two change together."""
    if kind != "intervention":
        return None, None
    if asked is None and ended is None:
        return None, None
    # Timestamps alone: a tuple `max` would break a tie on the name.
    if ended is None or (asked is not None and asked > ended):
        return "question", at - asked
    return "failed", at - ended


def _ledger_entry(cls, row, **owner):
    cleared, waited = _cleared_by(row[4], row[3], row[7], row[8])
    return cls(id=row[0], runId=row[1], at=row[3], kind=row[4], text=row[5],
               source=row[6], cleared=cleared, waitedMs=waited, **owner)


def ledger(conn, run_id):
    rows = conn.execute(
        "SELECT ledger.id, ledger.runId, ledger.ticketId, ledger.at,"
        " ledger.kind, ledger.text, ledger.source," + _LEDGER_MARKS +
        " FROM ledger WHERE ledger.runId = ? ORDER BY ledger.at, ledger.id",
        (run_id,)).fetchall()
    return [_ledger_entry(LedgerEntry, row, ticketId=row[2]) for row in rows]


@dataclass(frozen=True)
class LedgerWindowEntry:
    id: int
    runId: int
    ticket: str
    at: int
    kind: str
    text: str
    source: str
    cleared: str | None = None
    waitedMs: int | None = None
    prUrl: str | None = None


_LAUNCH_BACKOFF_SHOWN = (
    "NOT (ledger.kind = 'intervention' AND"
    " (ledger.text LIKE 'supervisor launch_loop:%' OR"
    " ledger.text LIKE 'supervisor launch_backoff:%') AND EXISTS"
    " (SELECT 1 FROM projects p WHERE p.id = tickets.projectId"
    " AND p.launchBackoffReason IS NOT NULL"
    " AND ledger.at >= json_extract(p.launchBackoffReason, '$.since')))")


def ledger_since(conn, since, kind=None, ticket=None, limit=200,
                 hide_launch_backoff=False):
    where = ["ledger.at >= ?"]
    if hide_launch_backoff:
        where.append(_LAUNCH_BACKOFF_SHOWN)
    args = [since]
    if kind is not None:
        where.append("ledger.kind = ?")
        args.append(kind)
    if ticket is not None:
        where.append("tickets.linearIdentifier = ?")
        args.append(ticket)
    args.append(limit)
    rows = conn.execute(
        "SELECT ledger.id, ledger.runId, tickets.linearIdentifier, ledger.at,"
        " ledger.kind, ledger.text, ledger.source," + _LEDGER_MARKS +
        ", (SELECT r.prUrl FROM runs r WHERE r.id = ledger.runId)"
        " FROM ledger JOIN tickets ON tickets.id = ledger.ticketId"
        f" WHERE {' AND '.join(where)} ORDER BY ledger.at DESC, ledger.id DESC"
        " LIMIT ?", args).fetchall()
    return [_ledger_entry(LedgerWindowEntry, row, ticket=row[2], prUrl=row[9])
            for row in rows]


def ledger_after(conn, after_id, since, limit=200):
    rows = conn.execute(
        "SELECT ledger.id, ledger.runId, tickets.linearIdentifier, ledger.at,"
        " ledger.kind, ledger.text, ledger.source," + _LEDGER_MARKS +
        " FROM ledger JOIN tickets ON tickets.id = ledger.ticketId"
        " WHERE ledger.id > ? AND ledger.at >= ? AND " + _LAUNCH_BACKOFF_SHOWN +
        " ORDER BY ledger.id LIMIT ?", (after_id, since, limit)).fetchall()
    return [_ledger_entry(LedgerWindowEntry, row, ticket=row[2])
            for row in rows]


@dataclass(frozen=True)
class Strike:
    runId: int
    strikes: int
    lastSeen: int


def strike(conn, run_id):
    row = conn.execute(
        "SELECT runId, strikes, lastSeen FROM sweepStrikes WHERE runId = ?",
        (run_id,)).fetchone()
    if row is None:
        return None
    return Strike(runId=row[0], strikes=row[1], lastSeen=row[2])


@dataclass(frozen=True)
class SupervisorBeat:
    pid: int
    startedAt: int
    lastBeat: int
    passes: int
    host: str | None


def supervisor_beat(conn):
    row = conn.execute(
        "SELECT pid, startedAt, lastBeat, passes, host"
        " FROM supervisorHeartbeats"
        " ORDER BY lastBeat DESC, startedAt DESC LIMIT 1").fetchone()
    if row is None:
        return None
    return SupervisorBeat(pid=row[0], startedAt=row[1], lastBeat=row[2],
                          passes=row[3], host=row[4])


def ready_tickets(conn, project_id=None):
    """History subtracts nothing: liveness, not a record, stops a second start."""
    where = "t.status = 'ready' AND t.activeRunId IS NULL"
    params = ()
    if project_id is not None:
        where += " AND t.projectId = ?"
        params = (project_id,)
    return conn.execute(
        f"SELECT t.id, t.lastRunId FROM tickets t WHERE {where}"
        " ORDER BY t.id", params).fetchall()


@dataclass(frozen=True)
class QueuedTicket:
    linearIdentifier: str
    ticketUrl: str | None
    title: str
    outcomeReason: str | None
    prUrl: str | None
    endedAt: int


def queued_tickets(conn, project_id):
    rows = conn.execute(
        "SELECT t.linearIdentifier, t.url, t.title, r.outcomeReason, r.prUrl,"
        " r.endedAt FROM tickets t JOIN runs r ON r.id = t.lastRunId"
        " WHERE t.status = 'ready' AND t.activeRunId IS NULL"
        " AND COALESCE(t.boardColumn, '') NOT IN ('backlog', 'canceled')"
        " AND r.endedAt IS NOT NULL AND t.projectId = ?"
        " ORDER BY r.endedAt, t.id",
        (project_id,)).fetchall()
    return [QueuedTicket(*row) for row in rows]


@dataclass(frozen=True)
class ClaimableTicket:
    id: int
    linearIssueId: str
    linearIdentifier: str
    revision: int
    title: str
    body: str
    timeBoxMs: int | None
    priority: int | None
    labels: tuple[str, ...]
    url: str | None
    boardState: str | None
    filedAt: int | None
    lastRunId: int | None
    acceptanceCriteria: tuple[str, ...] = ()
    verificationCommands: tuple[str, ...] = ()


_CLAIM_ORDER = {
    "identifier": "linearIdentifier",
    "priority": "CASE WHEN priority BETWEEN 1 AND 4 THEN priority ELSE 5 END,"
                " linearIdentifier",
}


def claimable(conn, project_id, order="identifier"):
    import store.tickets
    rows = conn.execute(
        "SELECT id, linearIssueId, linearIdentifier, revision, title, body,"
        " timeBoxMs, priority, labels, url, boardState, filedAt, lastRunId,"
        " acceptanceCriteria, verificationCommands FROM tickets"
        " WHERE projectId = ? AND status = 'ready' AND activeRunId IS NULL"
        " AND boardColumn = 'ready' AND goneSince IS NULL"
        f" ORDER BY {_CLAIM_ORDER[order]}", (project_id,)).fetchall()
    verdicts = store.tickets.pickable_tickets(conn, project_id)
    return [ClaimableTicket(*row[:8], tuple(json.loads(row[8])), *row[9:13],
                            tuple(json.loads(row[13])),
                            tuple(json.loads(row[14])))
            for row in rows if verdicts.get(row[2])]


def parked_on_pull_request(outcome, pr_url, park_kind):
    return (outcome != "paused" and bool(pr_url)
            and park_kind in ("pull_request", "ci", "route"))

_STUCK_NOTE_KINDS = {"needs_spec": ("critic", "stale", "validation"),
                     "abandoned": ("cancel",), "closed": ("verdict",)}


@dataclass(frozen=True)
class StuckWait:
    linearIdentifier: str
    ticketUrl: str | None
    title: str
    boardState: str | None
    boardColumn: str | None
    dependency: str
    dependencyState: str
    reason: str | None
    behind: int


@dataclass(frozen=True)
class _WaitRow:
    id: int
    projectId: int
    issueId: str
    identifier: str
    url: str | None
    title: str
    boardState: str | None
    boardColumn: str | None
    status: str
    dependsOn: tuple[str, ...]
    activeRunId: int | None
    blockedQuestion: str | None
    prUrl: str | None
    parkKind: str | None
    outcome: str | None
    outcomeReason: str | None


def _stuck_state(dep):
    if dep.status in ("needs_spec", "abandoned"):
        return dep.status
    if dep.status == "blocked_on_operator" and not parked_on_pull_request(
            dep.outcome, dep.prUrl, dep.parkKind):
        return "parked"
    if (dep.status == "in_flight" and dep.activeRunId is None
            and dep.outcome == "failed"):
        return "failed"
    return None


def _stuck_reason(conn, dep, state):
    if state == "parked":
        return dep.blockedQuestion
    if state == "failed":
        return dep.outcomeReason
    kinds = _STUCK_NOTE_KINDS[state]
    row = conn.execute(
        "SELECT text FROM ticketNotes WHERE ticketId = ? AND kind IN"
        f" ({', '.join('?' for _ in kinds)}) ORDER BY at DESC, id DESC"
        " LIMIT 1", (dep.id, *kinds)).fetchone()
    return None if row is None else row[0]


def _queued_behind(ticket, waiting):
    seen, frontier = set(), [ticket.issueId]
    while frontier:
        issue = frontier.pop()
        for other in waiting:
            if issue in other.dependsOn and other.issueId not in seen \
                    and other.issueId != ticket.issueId:
                seen.add(other.issueId)
                frontier.append(other.issueId)
    return len(seen)


def _wait_rows(conn):
    return [_WaitRow(*row[:9], tuple(json.loads(row[9])), *row[10:])
            for row in conn.execute(
                "SELECT t.id, t.projectId, t.linearIssueId, t.linearIdentifier,"
                " t.url, t.title, t.boardState, t.boardColumn, t.status,"
                " t.dependsOn, t.activeRunId, t.blockedQuestion, r.prUrl,"
                " r.parkKind,"
                " r.outcome, r.outcomeReason FROM tickets t"
                " LEFT JOIN runs r ON r.id = t.lastRunId"
                " ORDER BY t.linearIdentifier")]


def related_tickets(conn, run_id):
    rows = _wait_rows(conn)
    ticket_id = conn.execute("SELECT ticketId FROM runs WHERE id = ?",
                             (run_id,)).fetchone()
    ticket = next((row for row in rows
                   if ticket_id and row.id == ticket_id[0]), None)
    if ticket is None:
        return (), ()
    by_issue = {(row.projectId, row.issueId): row for row in rows}
    depends_on = tuple(by_issue[(ticket.projectId, issue)]
                       for issue in ticket.dependsOn
                       if (ticket.projectId, issue) in by_issue)
    followed_by = tuple(row for row in rows if row.projectId == ticket.projectId
                        and ticket.issueId in row.dependsOn)
    return depends_on, followed_by


def _ended_stories(conn):
    return {child: (story, state) for child, story, state in conn.execute(
        "SELECT c.ticketId, s.ticketId, s.state FROM storyChildren c"
        " JOIN stories s ON s.ticketId = c.storyId"
        " JOIN tickets t ON t.id = c.ticketId"
        " WHERE s.state IN ('closed', 'abandoned') AND t.status = 'ready'"
        " AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.ticketId = t.id"
        " AND r.endedAt IS NULL)")}


def _waited_on(ticket, by_issue, by_id, ended):
    if ticket.id in ended:
        story_id, state = ended[ticket.id]
        return by_id[story_id], state
    if ticket.status != "blocked_on_deps":
        return None
    deps = [by_issue.get((ticket.projectId, issue))
            for issue in ticket.dependsOn]
    dep = next((dep for dep in deps if dep and _stuck_state(dep)), None)
    return None if dep is None else (dep, _stuck_state(dep))


def stuck_waits(conn):
    rows = _wait_rows(conn)
    by_issue = {(row.projectId, row.issueId): row for row in rows}
    by_id = {row.id: row for row in rows}
    ended = _ended_stories(conn)
    waits = []
    for ticket in rows:
        found = _waited_on(ticket, by_issue, by_id, ended)
        if found is None:
            continue
        dep, state = found
        waiting = [row for row in rows if row.projectId == ticket.projectId
                   and row.status == "blocked_on_deps"]
        waits.append(StuckWait(
            linearIdentifier=ticket.identifier, ticketUrl=ticket.url,
            title=ticket.title, boardState=ticket.boardState,
            boardColumn=ticket.boardColumn, dependency=dep.identifier,
            dependencyState=state,
            reason=_stuck_reason(conn, dep, state),
            behind=_queued_behind(ticket, waiting)))
    return waits
