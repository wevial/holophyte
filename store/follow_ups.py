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
_LINKABLE_STATES = _ADDRESSABLE_STATES | frozenset({"being_fixed"})
_SHA_RE = re.compile(r"[0-9a-fA-F]{7,40}\Z")
_TICKET_RE = re.compile(r"([A-Z][A-Z0-9]*)-[1-9][0-9]*\Z")
_WINDOW_COLUMNS = ("f.id, f.runId, t.linearIdentifier, f.kind, f.text, f.path,"
                   " f.line, f.createdAt, f.settledAt, f.filedAs,"
                   " f.duplicateOf, f.error")
_PAYLOAD_ID = ("CASE WHEN json_valid(e.payload)"
               " THEN json_extract(e.payload, '$.id') END")
_LATEST_EVENT = ("SELECT e.kind FROM runEvents e WHERE e.runId = f.runId"
                 f" AND e.kind IN ({', '.join('?' * len(_SETTLED_STATES))})"
                 f" AND {_PAYLOAD_ID} = f.id ORDER BY e.seq DESC LIMIT 1")
_LATEST_LINK = ("SELECT CASE WHEN e.kind = 'follow_up_linked'"
                " THEN json_extract(e.payload, '$.key') END"
                " FROM runEvents e WHERE e.runId = f.runId"
                " AND e.kind IN ('follow_up_linked', 'follow_up_unlinked')"
                f" AND {_PAYLOAD_ID} = f.id ORDER BY e.seq DESC LIMIT 1")


class FollowUpNotFound(ValueError):
    pass


class AddressRefused(ValueError):
    def __init__(self, message, state):
        super().__init__(message)
        self.state = state


def _state_of(kind, settled_at, event_kind):
    if settled_at is None:
        return "pending"
    return _SETTLED_STATES.get(event_kind, _EVENTLESS_SETTLE_STATES[kind])


def _effective_state(kind, settled_at, event_kind, linked_key):
    base = _state_of(kind, settled_at, event_kind)
    if base in _ADDRESSABLE_STATES and linked_key is not None:
        return "being_fixed", linked_key, base
    return base, None, base


def _validate_id(follow_up_id):
    if type(follow_up_id) is not int or not 0 < follow_up_id < 2**63:
        raise ValueError(
            f"follow-up id must be a positive integer, got {follow_up_id!r}")


def _clean_note(note):
    if note is not None and not isinstance(note, str):
        raise ValueError("note must be text")
    return note.strip() or None if note is not None else None


def _validate_inputs(follow_up_id, by, note):
    _validate_id(follow_up_id)
    if not isinstance(by, str) or not by:
        raise ValueError(
            "reference must be a ticket key or a 7-40 hex commit SHA")
    clean_note = _clean_note(note)
    if _SHA_RE.fullmatch(by):
        return False, clean_note
    if _TICKET_RE.fullmatch(by):
        return True, clean_note
    raise ValueError(
        f"{by!r} is not a ticket key of the project or a 7-40 hex"
        " commit SHA")


def _validate_link_inputs(follow_up_id, key, note):
    _validate_id(follow_up_id)
    if not isinstance(key, str) or not _TICKET_RE.fullmatch(key):
        raise ValueError(f"{key!r} is not a ticket key of the project")
    return _clean_note(note)


def _fetch_follow_up(conn, follow_up_id):
    row = conn.execute(
        f"SELECT {_WINDOW_COLUMNS}, f.fingerprint, r.projectId,"
        f" ({_LATEST_EVENT}), ({_LATEST_LINK})"
        " FROM followUps f JOIN runs r ON r.id = f.runId"
        " JOIN tickets t ON t.id = f.ticketId WHERE f.id = ?",
        (*_SETTLED_STATES, follow_up_id)).fetchone()
    if row is None:
        raise FollowUpNotFound(f"no follow-up {follow_up_id}")
    state, linked_key, base = _effective_state(row[3], row[8], row[14], row[15])
    return row, state, linked_key, base


def _check_addressable(conn, follow_up_id, by, note=None, *,
                       ticket_verified=False):
    is_ticket, clean_note = _validate_inputs(follow_up_id, by, note)
    row, state, _, _ = _fetch_follow_up(conn, follow_up_id)
    if state not in _ADDRESSABLE_STATES:
        raise AddressRefused(
            f"follow-up {follow_up_id} is {state}; only ledger and"
            " unfiled follow-ups can be addressed", state)
    if is_ticket and not ticket_verified:
        exists = conn.execute(
            "SELECT 1 FROM tickets WHERE projectId = ?"
            " AND linearIdentifier = ?", (row[13], by)).fetchone()
        if exists is None:
            raise ValueError(
                f"{by!r} is not a ticket of this project"
                " (expected an existing ticket key or a 7-40 hex commit SHA)")
    return row, clean_note


def _check_linkable(conn, follow_up_id, key, note=None, *,
                    ticket_verified=False):
    clean_note = _validate_link_inputs(follow_up_id, key, note)
    row, state, _, _ = _fetch_follow_up(conn, follow_up_id)
    if state not in _LINKABLE_STATES:
        raise AddressRefused(
            f"follow-up {follow_up_id} is {state}; only ledger, unfiled or"
            " linked follow-ups can be linked", state)
    ticket = conn.execute(
        "SELECT status, boardColumn FROM tickets WHERE projectId = ?"
        " AND linearIdentifier = ?", (row[13], key)).fetchone()
    if ticket is not None:
        status, column = ticket
        if status == "merged":
            raise AddressRefused(
                f"{key} is merged; link an open ticket instead", "merged")
        if column == "canceled":
            raise AddressRefused(
                f"{key} is canceled; link an open ticket instead", "canceled")
        if status == "abandoned":
            raise AddressRefused(
                f"{key} is abandoned; link an open ticket instead", "abandoned")
    elif not ticket_verified:
        raise ValueError(f"{key!r} is not a ticket of this project")
    return row, clean_note


def _check_unlinkable(conn, follow_up_id):
    _validate_id(follow_up_id)
    row, state, linked_key, base = _fetch_follow_up(conn, follow_up_id)
    if state != "being_fixed":
        raise AddressRefused(
            f"follow-up {follow_up_id} is {state}; only a linked follow-up"
            " can be unlinked", state)
    return row, linked_key, base


def address_follow_up(conn, follow_up_id, by, note=None, now=None, *,
                      ticket_verified=False):
    _validate_inputs(follow_up_id, by, note)
    now = _now(now)
    with _transaction(conn):
        row, clean_note = _check_addressable(
            conn, follow_up_id, by, note, ticket_verified=ticket_verified)
        summary = f"follow-up {follow_up_id}: addressed by {by}"
        if clean_note is not None:
            summary += f" ({clean_note})"
        payload = json.dumps({"id": follow_up_id, "kind": row[3],
                              "fingerprint": row[12], "by": by,
                              "note": clean_note})
        record_event(conn, row[1], "follow_up_addressed", summary,
                     level="detail", now=now, payload=payload)
    return WindowFollowUp(*row[:12], state="addressed", addressed_by=by)


def link_follow_up(conn, follow_up_id, key, note=None, now=None, *,
                   ticket_verified=False):
    _validate_link_inputs(follow_up_id, key, note)
    now = _now(now)
    with _transaction(conn):
        row, clean_note = _check_linkable(
            conn, follow_up_id, key, note, ticket_verified=ticket_verified)
        summary = f"follow-up {follow_up_id}: linked to {key}"
        if clean_note is not None:
            summary += f" ({clean_note})"
        payload = json.dumps({"id": follow_up_id, "kind": row[3],
                              "fingerprint": row[12], "key": key,
                              "note": clean_note})
        record_event(conn, row[1], "follow_up_linked", summary,
                     level="detail", now=now, payload=payload)
    return WindowFollowUp(*row[:12], state="being_fixed", being_fixed_by=key)


def unlink_follow_up(conn, follow_up_id, now=None):
    _validate_id(follow_up_id)
    now = _now(now)
    with _transaction(conn):
        row, linked_key, base = _check_unlinkable(conn, follow_up_id)
        summary = f"follow-up {follow_up_id}: unlinked from {linked_key}"
        payload = json.dumps({"id": follow_up_id, "kind": row[3],
                              "fingerprint": row[12], "key": linked_key})
        record_event(conn, row[1], "follow_up_unlinked", summary,
                     level="detail", now=now, payload=payload)
    return WindowFollowUp(*row[:12], state=base)


def _linked_to_ticket(conn, project_id, key):
    rows = conn.execute(
        f"SELECT f.id, f.runId, f.kind, f.fingerprint, f.settledAt,"
        f" ({_LATEST_EVENT}), ({_LATEST_LINK})"
        " FROM followUps f JOIN runs r ON r.id = f.runId"
        " WHERE r.projectId = ? AND f.settledAt IS NOT NULL"
        " ORDER BY f.id",
        (*_SETTLED_STATES, project_id)).fetchall()
    return [(row[0], row[1], row[2], row[3])
            for row in rows
            if _effective_state(row[2], row[4], row[5], row[6])[:2]
            == ("being_fixed", key)]


def settle_linked_follow_ups(conn, run_id, now=None):
    now = _now(now)
    with _transaction(conn):
        origin = conn.execute(
            "SELECT r.projectId, t.linearIdentifier FROM runs r"
            " JOIN tickets t ON t.id = r.ticketId WHERE r.id = ?",
            (run_id,)).fetchone()
        if origin is None:
            return []
        project_id, key = origin
        linked = _linked_to_ticket(conn, project_id, key)
        settled = []
        for follow_up_id, source_run_id, kind, fingerprint in linked:
            summary = f"follow-up {follow_up_id}: addressed by {key}"
            payload = json.dumps({"id": follow_up_id, "kind": kind,
                                  "fingerprint": fingerprint, "by": key,
                                  "note": None})
            record_event(conn, source_run_id, "follow_up_addressed", summary,
                         level="detail", now=now, payload=payload)
            settled.append(follow_up_id)
    return settled


def unlink_ticket_follow_ups(conn, project_id, key, now=None):
    now = _now(now)
    with _transaction(conn):
        linked = _linked_to_ticket(conn, project_id, key)
        unlinked = []
        for follow_up_id, source_run_id, kind, fingerprint in linked:
            summary = (f"follow-up {follow_up_id}: unlinked from {key}"
                       " (ticket canceled)")
            payload = json.dumps({"id": follow_up_id, "kind": kind,
                                  "fingerprint": fingerprint, "key": key})
            record_event(conn, source_run_id, "follow_up_unlinked", summary,
                         level="detail", now=now, payload=payload)
            unlinked.append(follow_up_id)
    return unlinked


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
    being_fixed_by: str | None = None


def follow_ups_since(conn, since, until=None):
    rows = conn.execute(
        f"SELECT {_WINDOW_COLUMNS}, ({_LATEST_EVENT}),"
        " (SELECT json_extract(e.payload, '$.by') FROM runEvents e"
        "  WHERE e.runId = f.runId AND e.kind = 'follow_up_addressed'"
        f"  AND {_PAYLOAD_ID} = f.id ORDER BY e.seq DESC LIMIT 1),"
        f" ({_LATEST_LINK})"
        " FROM followUps f JOIN tickets t ON t.id = f.ticketId"
        " WHERE (f.createdAt >= ? OR (? IS NULL AND f.settledAt IS NULL))"
        " AND (? IS NULL OR f.createdAt < ?)"
        " ORDER BY f.createdAt DESC, f.id DESC",
        (*_SETTLED_STATES, since, until, until, until)).fetchall()
    result = []
    for row in rows:
        state, being_fixed_by, _ = _effective_state(
            row[3], row[8], row[12], row[14])
        result.append(WindowFollowUp(
            *row[:12], state=state,
            addressed_by=row[13] if state == "addressed" else None,
            being_fixed_by=being_fixed_by))
    return result
