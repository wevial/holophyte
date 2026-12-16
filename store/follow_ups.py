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
                " THEN COALESCE("
                "   (SELECT lt.linearIdentifier FROM tickets lt"
                "    WHERE lt.id = json_extract(e.payload, '$.ticket_id')),"
                "   json_extract(e.payload, '$.key')) END"
                " FROM runEvents e WHERE e.runId = f.runId"
                " AND e.kind IN ('follow_up_linked', 'follow_up_unlinked')"
                f" AND {_PAYLOAD_ID} = f.id ORDER BY e.seq DESC LIMIT 1")
_LATEST_LINK_TICKET_ID = (
    "SELECT CASE WHEN e.kind = 'follow_up_linked'"
    " THEN json_extract(e.payload, '$.ticket_id') END"
    " FROM runEvents e WHERE e.runId = f.runId"
    " AND e.kind IN ('follow_up_linked', 'follow_up_unlinked')"
    f" AND {_PAYLOAD_ID} = f.id ORDER BY e.seq DESC LIMIT 1")
_LATEST_LINK_RAW_KEY = (
    "SELECT CASE WHEN e.kind = 'follow_up_linked'"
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


def _effective_state(kind, settled_at, event_kind, linked_key):
    if settled_at is None:
        return "pending", None, "pending"
    base = _SETTLED_STATES.get(event_kind, _EVENTLESS_SETTLE_STATES[kind])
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
    state, being_fixed_by, base = _effective_state(
        row[3], row[8], row[14], row[15])
    return row, state, being_fixed_by, base


def _check_addressable(conn, follow_up_id, by, is_ticket, *,
                       ticket_verified=False):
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
    return row


_KNOWN_OPEN_BOARD_STATES = frozenset(
    {"Todo", "In Progress", "Backlog", "Ready", "Triage"})
_FACTORY_MERGE_ACTIVE = frozenset({"pr_merge_requested", "merge_queue_enqueued"})


def _active_factory_merge(conn, ticket_id):
    row = conn.execute(
        "SELECT e.id, e.kind, e.runId, e.payload, r.prUrl FROM runEvents e"
        " JOIN runs r ON r.id = e.runId"
        " WHERE r.ticketId = ?"
        " AND e.kind IN ('pr_merge_requested', 'merge_queue_enqueued',"
        "                'merge_queue_left', 'pr_merge_cleared')"
        " AND COALESCE(r.outcome, '') != 'merged'"
        " ORDER BY e.id DESC LIMIT 1",
        (ticket_id,)).fetchone()
    if row is None or row[1] not in _FACTORY_MERGE_ACTIVE:
        return None
    event_id, kind, run_id, payload, pr_url = row
    data = {}
    if payload:
        try:
            parsed = json.loads(payload)
            if isinstance(parsed, dict):
                data = parsed
        except ValueError:
            pass
    mode = ("queue" if kind == "merge_queue_enqueued"
            else data.get("mode") or "queue")
    return (event_id, kind, run_id, data.get("pr_url") or pr_url,
            data.get("sha"), mode)


def _closed_ticket_state(status, column, board_state, state_type, merged_run):
    if (status == "merged" or merged_run or state_type == "completed"
            or (state_type is None and board_state == "Done")):
        return "merged"
    if (column == "canceled" or state_type == "canceled"
            or (state_type is None
                and board_state in ("Canceled", "Cancelled", "Duplicate"))):
        return "canceled"
    return "abandoned" if status == "abandoned" else None


def _ticket_state_type_sql(conn):
    columns = {col[1] for col in conn.execute("PRAGMA table_info(tickets)")}
    return "t.boardStateType" if "boardStateType" in columns else "NULL"


def _check_linkable(conn, follow_up_id, key, *,
                    allow_unverified_board_state=False,
                    resolved_board_state=None):
    row, state, _, _ = _fetch_follow_up(conn, follow_up_id)
    if state not in _LINKABLE_STATES:
        raise AddressRefused(
            f"follow-up {follow_up_id} is {state}; only ledger, unfiled or"
            " linked follow-ups can be linked", state)
    state_type_sql = _ticket_state_type_sql(conn)
    ticket = conn.execute(
        "SELECT t.id, t.status, t.boardColumn, t.boardState,"
        f" {state_type_sql},"
        " EXISTS (SELECT 1 FROM runs r WHERE r.ticketId = t.id"
        "         AND ((r.outcome = 'merged'"
        "               AND NOT EXISTS (SELECT 1 FROM runEvents e"
        "                               WHERE e.runId = r.id"
        "                               AND e.kind = 'reverted'))"
        "              OR (r.endedAt IS NULL AND r.mergeSha IS NOT NULL)"
        "              OR (r.id = t.lastRunId AND r.endedAt IS NULL"
        "                  AND r.phase = 'blocked_on_operator'"
        "                  AND r.parkKind IS NOT 'contradiction')))"
        " FROM tickets t WHERE t.projectId = ? AND t.linearIdentifier = ?",
        (row[13], key)).fetchone()
    if ticket is None:
        raise ValueError(f"{key!r} is not a ticket of this project")
    ticket_id, status, column, board_state, state_type, merged_run = ticket
    effective_type = (
        state_type if state_type is not None
        else resolved_board_state[1]
        if (resolved_board_state is not None
            and resolved_board_state[0] == board_state)
        else None)
    closed = _closed_ticket_state(
        status, column, board_state, effective_type, merged_run)
    if closed is not None:
        raise AddressRefused(
            f"{key} is {closed}; link an open ticket instead", closed)
    if (effective_type is None and board_state is not None
            and board_state not in _KNOWN_OPEN_BOARD_STATES
            and not allow_unverified_board_state):
        raise AddressRefused(
            f"{key} has unverified board state {board_state!r};"
            " resolve its board state before linking", "unknown")
    return row, ticket_id


def _link_preflight(conn, follow_up_id, key, *, live_board=False):
    row, ticket_id = _check_linkable(
        conn, follow_up_id, key, allow_unverified_board_state=live_board)
    state_type_sql = _ticket_state_type_sql(conn)
    board_state, state_type = conn.execute(
        f"SELECT t.boardState, {state_type_sql} FROM tickets t WHERE t.id = ?",
        (ticket_id,)).fetchone()
    ambiguous = (
        board_state
        if (live_board and state_type is None and board_state is not None
            and board_state not in _KNOWN_OPEN_BOARD_STATES)
        else None)
    active = _active_factory_merge(conn, ticket_id)
    merge_pr = None if active is None else active[3]
    return row, ticket_id, ambiguous, merge_pr


def _check_unlinkable(conn, follow_up_id):
    row, state, linked_key, base = _fetch_follow_up(conn, follow_up_id)
    if state != "being_fixed":
        raise AddressRefused(
            f"follow-up {follow_up_id} is {state}; only a linked follow-up"
            " can be unlinked", state)
    return row, linked_key, base


def _record_follow_up_event(conn, run_id, follow_up_id, kind, fingerprint,
                            event, detail, now, **extra):
    if extra.get("note") is not None:
        detail = f"{detail} ({extra['note']})"
    payload = json.dumps({"id": follow_up_id, "kind": kind,
                          "fingerprint": fingerprint, **extra})
    record_event(conn, run_id, event, f"follow-up {follow_up_id}: {detail}",
                 level="detail", now=now, payload=payload)


def address_follow_up(conn, follow_up_id, by, note=None, now=None, *,
                      ticket_verified=False):
    is_ticket, clean_note = _validate_inputs(follow_up_id, by, note)
    now = _now(now)
    with _transaction(conn):
        row = _check_addressable(
            conn, follow_up_id, by, is_ticket,
            ticket_verified=ticket_verified)
        _record_follow_up_event(
            conn, row[1], follow_up_id, row[3], row[12],
            "follow_up_addressed", f"addressed by {by}", now,
            by=by, note=clean_note)
    return WindowFollowUp(*row[:12], state="addressed", addressed_by=by)


def link_follow_up(conn, follow_up_id, key, note=None, now=None, *,
                   resolved_board_state=None):
    clean_note = _validate_link_inputs(follow_up_id, key, note)
    now = _now(now)
    with _transaction(conn):
        row, ticket_id = _check_linkable(
            conn, follow_up_id, key,
            resolved_board_state=resolved_board_state)
        _record_follow_up_event(
            conn, row[1], follow_up_id, row[3], row[12],
            "follow_up_linked", f"linked to {key}", now,
            key=key, ticket_id=ticket_id, note=clean_note)
    return WindowFollowUp(*row[:12], state="being_fixed", being_fixed_by=key)


def unlink_follow_up(conn, follow_up_id, now=None):
    _validate_id(follow_up_id)
    now = _now(now)
    with _transaction(conn):
        row, linked_key, base = _check_unlinkable(conn, follow_up_id)
        _record_follow_up_event(
            conn, row[1], follow_up_id, row[3], row[12],
            "follow_up_unlinked", f"unlinked from {linked_key}", now,
            key=linked_key)
    return WindowFollowUp(*row[:12], state=base)


def _record_linked_follow_ups(conn, project_id, ticket_id, ticket_key, event,
                              detail, now, **extra):
    rows = conn.execute(
        "SELECT f.id, f.runId, f.kind, f.fingerprint, f.settledAt,"
        f" ({_LATEST_EVENT}), ({_LATEST_LINK_TICKET_ID}),"
        f" ({_LATEST_LINK_RAW_KEY})"
        " FROM followUps f JOIN runs r ON r.id = f.runId"
        " WHERE r.projectId = ? AND f.settledAt IS NOT NULL"
        " ORDER BY f.id",
        (*_SETTLED_STATES, project_id)).fetchall()
    ids = []
    for (follow_up_id, source_run_id, kind, fingerprint, settled_at,
         ev, link_ticket_id, link_key) in rows:
        state, _, _ = _effective_state(kind, settled_at, ev, link_key)
        if state != "being_fixed":
            continue
        matched = (link_ticket_id == ticket_id
                   if link_ticket_id is not None and ticket_id is not None
                   else link_ticket_id is None and link_key == ticket_key)
        if matched:
            _record_follow_up_event(
                conn, source_run_id, follow_up_id, kind, fingerprint,
                event, detail, now, **extra)
            ids.append(follow_up_id)
    return ids


def settle_linked_follow_ups(conn, run_id, now=None):
    now = _now(now)
    with _transaction(conn):
        origin = conn.execute(
            "SELECT r.projectId, t.id, t.linearIdentifier FROM runs r"
            " JOIN tickets t ON t.id = r.ticketId WHERE r.id = ?",
            (run_id,)).fetchone()
        if origin is None:
            return []
        project_id, ticket_id, key = origin
        return _record_linked_follow_ups(
            conn, project_id, ticket_id, key, "follow_up_addressed",
            f"addressed by {key}", now, by=key, note=None)


def unlink_ticket_follow_ups(conn, project_id, key, now=None, *,
                             ticket_id=None):
    now = _now(now)
    with _transaction(conn):
        if ticket_id is None:
            found = conn.execute(
                "SELECT id FROM tickets WHERE projectId = ?"
                " AND linearIdentifier = ?",
                (project_id, key)).fetchone()
            ticket_id = None if found is None else found[0]
        elif project_id is None or key is None:
            found = conn.execute(
                "SELECT projectId, linearIdentifier FROM tickets WHERE id = ?",
                (ticket_id,)).fetchone()
            if found is None:
                return []
            project_id = found[0] if project_id is None else project_id
            key = found[1] if key is None else key
        return _record_linked_follow_ups(
            conn, project_id, ticket_id, key, "follow_up_unlinked",
            f"unlinked from {key} (ticket canceled)", now, key=key)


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
