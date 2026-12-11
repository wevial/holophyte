"""A merged run's FOLLOW_UP lines: captured pending, settled once at the merge."""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass

from . import record_event
from .enums import FollowUpKind
from .schema import _transaction


@dataclass(frozen=True)
class FollowUp:
    id: int
    runId: int
    ticketId: int
    commitSha: str
    kind: str
    kindGiven: bool
    text: str
    path: str | None
    line: int | None
    fingerprint: str


_COLUMNS = ("id, runId, ticketId, commitSha, kind, kindGiven, text, path,"
            " line, fingerprint")


def _now(now):
    return int(time.time() * 1000) if now is None else now


def _payload(row_id, kind, fingerprint, key=None):
    payload = {"id": row_id, "kind": kind, "fingerprint": fingerprint}
    if key is not None:
        payload["key"] = key
    return json.dumps(payload)


def record_follow_up(conn, run_id, commit_sha, kind, kind_given, text,
                     fingerprint, path=None, line=None, now=None):
    """None when the run already holds this fingerprint."""
    kinds = [member.value for member in FollowUpKind]
    if kind not in kinds:
        raise ValueError(f"kind {kind!r} is not one of {', '.join(kinds)}")
    now = _now(now)
    with _transaction(conn):
        row = conn.execute("SELECT ticketId FROM runs WHERE id = ?",
                           (run_id,)).fetchone()
        if row is None:
            raise ValueError(f"no run {run_id}")
        cursor = conn.execute(
            "INSERT INTO followUps (runId, ticketId, commitSha, kind,"
            " kindGiven, text, path, line, fingerprint, createdAt)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (runId, fingerprint) DO NOTHING",
            (run_id, row[0], commit_sha, kind, int(bool(kind_given)), text,
             path, line, fingerprint, now))
        if not cursor.rowcount:
            return None
        row_id = cursor.lastrowid
        if not kind_given:
            record_event(conn, run_id, "follow_up_kind_missing",
                         f"follow-up {row_id}: kind not given; filed as {kind}",
                         level="detail", now=now,
                         payload=_payload(row_id, kind, fingerprint))
    return row_id


def pending_follow_ups(conn, run_id):
    """Pending rows of the run and of each earlier unmerged run of its ticket."""
    return [FollowUp(*row[:5], bool(row[5]), *row[6:]) for row in conn.execute(
        f"SELECT {_COLUMNS} FROM followUps WHERE settledAt IS NULL"
        " AND (runId = ? OR runId IN (SELECT earlier.id FROM runs earlier"
        "   JOIN runs merging ON merging.id = ?"
        "   WHERE earlier.ticketId = merging.ticketId"
        "   AND earlier.outcome IS NOT 'merged'))"
        " ORDER BY id", (run_id, run_id))]


def filed_drafts(conn, follow_up_id):
    """Drafts other rows of this project filed or joined for the fingerprint."""
    return list(dict.fromkeys(key for (key,) in conn.execute(
        "SELECT coalesce(f.filedAs, f.duplicateOf) FROM followUps f"
        " JOIN runs r ON r.id = f.runId"
        " JOIN followUps this ON this.id = ?"
        " JOIN runs thisRun ON thisRun.id = this.runId"
        " WHERE r.projectId = thisRun.projectId AND f.id <> this.id"
        " AND f.fingerprint = this.fingerprint AND f.kind = 'feature'"
        " AND (f.filedAs IS NOT NULL OR EXISTS (SELECT 1 FROM followUps d"
        "   JOIN runs dr ON dr.id = d.runId WHERE d.filedAs = f.duplicateOf"
        "   AND dr.projectId = thisRun.projectId))"
        " ORDER BY f.id DESC", (follow_up_id,))))


def _settle(conn, follow_up_id, event, summary, now, named=None, **columns):
    now = _now(now)
    sets = "".join(f", {column} = ?" for column in columns)
    with _transaction(conn):
        row = conn.execute(
            "SELECT runId, kind, fingerprint FROM followUps WHERE id = ?",
            (follow_up_id,)).fetchone()
        if row is None:
            raise ValueError(f"no follow-up {follow_up_id}")
        run_id, kind, fingerprint = row
        changed = conn.execute(
            f"UPDATE followUps SET settledAt = ?{sets}"
            " WHERE id = ? AND settledAt IS NULL",
            (now, *columns.values(), follow_up_id)).rowcount
        if not changed:
            return False
        key = named or columns.get("filedAs") or columns.get("duplicateOf")
        record_event(conn, run_id, event,
                     f"follow-up {follow_up_id}: {summary}", level="detail",
                     now=now, payload=_payload(follow_up_id, kind, fingerprint,
                                               key))
    return True


def settle_filed(conn, follow_up_id, key, now=None):
    return _settle(conn, follow_up_id, "follow_up_filed",
                   f"filed as {key}", now, filedAs=key)


def settle_duplicate(conn, follow_up_id, key, now=None, of="open draft"):
    return _settle(conn, follow_up_id, "follow_up_duplicate",
                   f"duplicate of {of} {key}", now, duplicateOf=key)


def settle_superseded(conn, follow_up_id, commit_sha, now=None):
    return _settle(conn, follow_up_id, "follow_up_superseded",
                   f"superseded by fix commit {commit_sha}", now,
                   named=commit_sha)


def settle_ledger(conn, follow_up_id, now=None):
    return _settle(conn, follow_up_id, "follow_up_ledger",
                   "kept in the findings ledger", now)


def settle_unfiled(conn, follow_up_id, error, now=None):
    return _settle(conn, follow_up_id, "follow_up_unfiled",
                   f"not filed: {error}", now, error=error)


_SETTLED_STATES = {"follow_up_filed": "filed",
                   "follow_up_duplicate": "duplicate",
                   "follow_up_ledger": "ledger",
                   "follow_up_superseded": "superseded",
                   "follow_up_unfiled": "unfiled",
                   "follow_up_addressed": "addressed"}
_EVENTLESS_SETTLE_STATES = {"guardrail": "ledger", "feature": "superseded"}
_ADDRESSABLE_STATES = frozenset({"ledger", "unfiled"})
_SHA_RE = re.compile(r"[0-9a-fA-F]{7,40}\Z")
_TICKET_RE = re.compile(r"([A-Z][A-Z0-9]*)-[1-9][0-9]*\Z")


class FollowUpNotFound(ValueError):
    pass


class AddressRefused(ValueError):
    def __init__(self, message, state):
        super().__init__(message)
        self.state = state


def _validate_inputs(follow_up_id, by, note):
    if type(follow_up_id) is not int or follow_up_id <= 0:
        raise ValueError(
            f"follow-up id must be a positive integer, got {follow_up_id!r}")
    if not isinstance(by, str) or not by:
        raise ValueError(
            "reference must be a ticket key or a 7-40 hex commit SHA")
    if note is not None and not isinstance(note, str):
        raise ValueError("note must be text")
    prefix = None
    if not _SHA_RE.fullmatch(by):
        match = _TICKET_RE.fullmatch(by)
        if not match:
            raise ValueError(
                f"{by!r} is not a ticket key of the project or a 7-40 hex"
                " commit SHA")
        prefix = match.group(1)
    return prefix, note.strip() or None if note is not None else None


def _project_prefixes(conn, project_id):
    prefixes = set()
    row = conn.execute("SELECT linearTeamId FROM projects WHERE id = ?",
                       (project_id,)).fetchone()
    if row and row[0].startswith("native:"):
        prefixes.add(row[0].removeprefix("native:"))
    for (identifier,) in conn.execute(
            "SELECT DISTINCT linearIdentifier FROM tickets WHERE projectId = ?",
            (project_id,)):
        prefix, sep, _ = identifier.partition("-")
        if sep and prefix:
            prefixes.add(prefix)
    return prefixes


def _latest_state(conn, run_id, follow_up_id, kind, settled_at):
    if settled_at is None:
        return "pending"
    marks = ", ".join("?" for _ in _SETTLED_STATES)
    row = conn.execute(
        "SELECT e.kind FROM runEvents e WHERE e.runId = ?"
        f" AND e.kind IN ({marks}) AND CASE WHEN json_valid(e.payload)"
        " THEN json_extract(e.payload, '$.id') END = ?"
        " ORDER BY e.seq DESC LIMIT 1",
        (run_id, *_SETTLED_STATES, follow_up_id)).fetchone()
    event_kind = None if row is None else row[0]
    return _SETTLED_STATES.get(event_kind, _EVENTLESS_SETTLE_STATES[kind])


def address_follow_up(conn, follow_up_id, by, note=None, now=None):
    prefix, clean_note = _validate_inputs(follow_up_id, by, note)
    now = _now(now)
    with _transaction(conn):
        row = conn.execute(
            "SELECT f.id, f.runId, t.linearIdentifier, f.kind, f.text,"
            " f.path, f.line, f.createdAt, f.settledAt, f.filedAs,"
            " f.duplicateOf, f.error, f.fingerprint, r.projectId"
            " FROM followUps f JOIN runs r ON r.id = f.runId"
            " JOIN tickets t ON t.id = f.ticketId WHERE f.id = ?",
            (follow_up_id,)).fetchone()
        if row is None:
            raise FollowUpNotFound(f"no follow-up {follow_up_id}")
        if prefix is not None:
            prefixes = _project_prefixes(conn, row[13])
            if prefix not in prefixes:
                expected = ", ".join(f"{p}-N" for p in sorted(prefixes))
                raise ValueError(
                    f"{by!r} is not a ticket key ({expected}) or a 7-40 hex"
                    " commit SHA")
        state = _latest_state(conn, row[1], follow_up_id, row[3], row[8])
        if state not in _ADDRESSABLE_STATES:
            raise AddressRefused(
                f"follow-up {follow_up_id} is {state}; only ledger and"
                " unfiled follow-ups can be addressed", state)
        summary = f"follow-up {follow_up_id}: addressed by {by}"
        if clean_note is not None:
            summary += f" ({clean_note})"
        payload = json.dumps({"id": follow_up_id, "kind": row[3],
                              "fingerprint": row[12], "by": by,
                              "note": clean_note})
        record_event(conn, row[1], "follow_up_addressed", summary,
                     level="detail", now=now, payload=payload)
    return WindowFollowUp(*row[:12], state="addressed", addressed_by=by)


@dataclass(frozen=True)
class WindowFollowUp:
    id: int
    runId: int
    ticket: str
    kind: str
    text: str
    path: str | None
    line: int | None
    createdAt: int
    settledAt: int | None
    filedAs: str | None
    duplicateOf: str | None
    error: str | None
    state: str
    addressed_by: str | None = None


def follow_ups_since(conn, since, until=None):
    marks = ", ".join("?" for _ in _SETTLED_STATES)
    rows = conn.execute(
        "SELECT f.id, f.runId, t.linearIdentifier, f.kind, f.text, f.path,"
        " f.line, f.createdAt, f.settledAt, f.filedAs, f.duplicateOf, f.error,"
        " (SELECT e.kind FROM runEvents e WHERE e.runId = f.runId"
        f"  AND e.kind IN ({marks}) AND CASE WHEN json_valid(e.payload)"
        "  THEN json_extract(e.payload, '$.id') END = f.id"
        "  ORDER BY e.seq DESC LIMIT 1),"
        " (SELECT json_extract(e.payload, '$.by') FROM runEvents e"
        "  WHERE e.runId = f.runId AND e.kind = 'follow_up_addressed'"
        "  AND CASE WHEN json_valid(e.payload)"
        "  THEN json_extract(e.payload, '$.id') END = f.id"
        "  ORDER BY e.seq DESC LIMIT 1)"
        " FROM followUps f JOIN tickets t ON t.id = f.ticketId"
        " WHERE (f.createdAt >= ? OR (? IS NULL AND f.settledAt IS NULL))"
        " AND (? IS NULL OR f.createdAt < ?)"
        " ORDER BY f.createdAt DESC, f.id DESC",
        (*_SETTLED_STATES, since, until, until, until)).fetchall()
    result = []
    for row in rows:
        state = ("pending" if row[8] is None else _SETTLED_STATES.get(
            row[12], _EVENTLESS_SETTLE_STATES[row[3]]))
        result.append(WindowFollowUp(
            *row[:12], state=state,
            addressed_by=row[13] if state == "addressed" else None))
    return result
