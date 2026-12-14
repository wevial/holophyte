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


def _payload(row_id, kind, fingerprint, key=None, linear_project_id=None):
    payload = {"id": row_id, "kind": kind, "fingerprint": fingerprint}
    if key is not None:
        payload["key"] = key
    if linear_project_id is not None:
        payload["linear_project_id"] = linear_project_id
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


def _settle(conn, follow_up_id, event, summary, now, named=None,
            linear_project_id=None, **columns):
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
                     now=now, payload=_payload(
                         follow_up_id, kind, fingerprint, key,
                         linear_project_id=linear_project_id))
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


def settle_ledger(conn, follow_up_id, now=None, *, linear_project_id=None):
    return _settle(conn, follow_up_id, "follow_up_ledger",
                   "kept in the findings ledger", now,
                   linear_project_id=linear_project_id)


def settle_unfiled(conn, follow_up_id, error, now=None, *,
                   linear_project_id=None):
    return _settle(conn, follow_up_id, "follow_up_unfiled",
                   f"not filed: {error}", now,
                   linear_project_id=linear_project_id, error=error)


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
_LATEST_EVENT_PROJECT = (
    "SELECT CASE WHEN json_valid(e.payload)"
    " THEN json_extract(e.payload, '$.linear_project_id') END"
    " FROM runEvents e WHERE e.runId = f.runId"
    f" AND e.kind IN ({', '.join('?' * len(_SETTLED_STATES))})"
    f" AND {_PAYLOAD_ID} = f.id ORDER BY e.seq DESC LIMIT 1"
)
_LATEST_LINK = ("SELECT CASE WHEN e.kind = 'follow_up_linked'"
                " THEN e.payload END"
                " FROM runEvents e WHERE e.runId = f.runId"
                " AND e.kind IN ('follow_up_linked', 'follow_up_unlinked')"
                f" AND {_PAYLOAD_ID} = f.id ORDER BY e.seq DESC LIMIT 1")


class FollowUpNotFound(ValueError):
    pass


class AddressRefused(ValueError):
    def __init__(self, message, state):
        super().__init__(message)
        self.state = state


def _link_target(link_payload):
    if not link_payload:
        return None, None, None
    data = json.loads(link_payload)
    return data.get("key"), data.get("issue_id"), data.get("stale_key")


def _current_key(conn, project_id, linked_key, linked_issue_id,
                 stale_key=None):
    if linked_issue_id is None:
        return linked_key
    row = conn.execute(
        "SELECT linearIdentifier FROM tickets WHERE projectId = ?"
        " AND linearIssueId = ?", (project_id, linked_issue_id)).fetchone()
    if row is None or row[0] == stale_key:
        return linked_key
    return row[0]


def _matches_ticket(linked_key, linked_issue_id, key, issue_id):
    if linked_issue_id is not None and issue_id is not None:
        return linked_issue_id == issue_id
    return linked_key == key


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
        f" p.linearTeamId, t.linearIssueId, ({_LATEST_EVENT}),"
        f" ({_LATEST_EVENT_PROJECT}), ({_LATEST_LINK})"
        " FROM followUps f JOIN runs r ON r.id = f.runId"
        " JOIN tickets t ON t.id = f.ticketId"
        " JOIN projects p ON p.id = r.projectId WHERE f.id = ?",
        (*_SETTLED_STATES, *_SETTLED_STATES, follow_up_id)).fetchone()
    if row is None:
        raise FollowUpNotFound(f"no follow-up {follow_up_id}")
    linked_key, linked_issue_id, stale_key = _link_target(row[18])
    resolved = _current_key(
        conn, row[13], linked_key, linked_issue_id, stale_key)
    state, being_fixed_by, base = _effective_state(
        row[3], row[8], row[16], resolved)
    return row, state, being_fixed_by, base, row[14], row[15], row[17]


def _check_addressable(conn, follow_up_id, by, is_ticket, *,
                       ticket_verified=False):
    row, state, _, _, _, _, _ = _fetch_follow_up(conn, follow_up_id)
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


def _closed_mirror_state(status, column, live_verified, merged_run=False):
    if status == "merged" or merged_run:
        return "merged"
    if live_verified:
        return None
    if column == "canceled":
        return "canceled"
    return "abandoned" if status == "abandoned" else None


def _check_linkable(conn, follow_up_id, key, *, verified_team=None,
                    verified_project=None, ticket_issue_id=None,
                    check_ticket=True):
    row, state, _, _, team, origin_issue_id, finding_project = (
        _fetch_follow_up(conn, follow_up_id))
    if state not in _LINKABLE_STATES:
        raise AddressRefused(
            f"follow-up {follow_up_id} is {state}; only ledger, unfiled or"
            " linked follow-ups can be linked", state)
    if verified_team is not None and verified_team != team:
        raise ValueError(f"{key!r} is not a ticket of this project")
    if (verified_project is not None and finding_project is not None
            and verified_project != finding_project):
        raise ValueError(f"{key!r} is not a ticket of this project")
    origin = ((origin_issue_id, row[2]) if finding_project is None else None)
    if not check_ticket:
        return row, ticket_issue_id, None, origin
    ticket = conn.execute(
        "SELECT t.status, t.boardColumn, t.linearIssueId, t.linearIdentifier,"
        " EXISTS (SELECT 1 FROM runs r WHERE r.ticketId = t.id"
        "         AND ((r.outcome = 'merged'"
        "               AND NOT EXISTS (SELECT 1 FROM runEvents e"
        "                               WHERE e.runId = r.id"
        "                               AND e.kind = 'reverted'))"
        "              OR (r.id = t.lastRunId AND r.endedAt IS NULL"
        "                  AND r.phase = 'blocked_on_operator'"
        "                  AND r.parkKind IS NOT 'contradiction')))"
        " FROM tickets t WHERE t.projectId = ?"
        " AND ((? IS NOT NULL AND t.linearIssueId = ?)"
        "      OR (? IS NULL AND t.linearIdentifier = ?))",
        (row[13], ticket_issue_id, ticket_issue_id,
         ticket_issue_id, key)).fetchone()
    if ticket is None:
        if verified_team is None:
            raise ValueError(f"{key!r} is not a ticket of this project")
        return row, ticket_issue_id, None, origin
    status, column, issue_id, mirror_key, merged_run = ticket
    closed = _closed_mirror_state(
        status, column, verified_team is not None, bool(merged_run))
    if closed is not None:
        raise AddressRefused(
            f"{key} is {closed}; link an open ticket instead", closed)
    return row, ticket_issue_id or issue_id, mirror_key, origin


def _check_unlinkable(conn, follow_up_id):
    row, state, linked_key, base, _, _, _ = _fetch_follow_up(conn, follow_up_id)
    if state != "being_fixed":
        raise AddressRefused(
            f"follow-up {follow_up_id} is {state}; only a linked follow-up"
            " can be unlinked", state)
    return row, linked_key, base


def _record_follow_up_event(conn, run_id, follow_up_id, kind, fingerprint,
                            event, detail, now, **extra):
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
        detail = f"addressed by {by}" + (
            f" ({clean_note})" if clean_note is not None else "")
        _record_follow_up_event(
            conn, row[1], follow_up_id, row[3], row[12],
            "follow_up_addressed", detail, now, by=by, note=clean_note)
    return WindowFollowUp(*row[:12], state="addressed", addressed_by=by)


def link_follow_up(conn, follow_up_id, key, note=None, now=None, *,
                   verified_team=None, verified_project=None,
                   ticket_issue_id=None):
    clean_note = _validate_link_inputs(follow_up_id, key, note)
    now = _now(now)
    with _transaction(conn):
        row, issue_id, mirror_key, _ = _check_linkable(
            conn, follow_up_id, key, verified_team=verified_team,
            verified_project=verified_project,
            ticket_issue_id=ticket_issue_id)
        detail = f"linked to {key}" + (
            f" ({clean_note})" if clean_note is not None else "")
        extra = {"key": key, "note": clean_note}
        if issue_id is not None:
            extra["issue_id"] = issue_id
        if mirror_key is not None and mirror_key != key:
            extra["stale_key"] = mirror_key
        _record_follow_up_event(
            conn, row[1], follow_up_id, row[3], row[12],
            "follow_up_linked", detail, now, **extra)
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


def _linked_to_ticket(conn, project_id, key, issue_id=None):
    rows = conn.execute(
        "SELECT f.id, f.runId, f.kind, f.fingerprint, f.settledAt,"
        f" ({_LATEST_EVENT}), ({_LATEST_LINK})"
        " FROM followUps f JOIN runs r ON r.id = f.runId"
        " WHERE r.projectId = ? AND f.settledAt IS NOT NULL"
        " ORDER BY f.id",
        (*_SETTLED_STATES, project_id)).fetchall()
    matched = []
    for row in rows:
        linked_key, linked_issue_id, stale_key = _link_target(row[6])
        state = _effective_state(row[2], row[4], row[5], linked_key)[0]
        if (state == "being_fixed"
                and _matches_ticket(linked_key, linked_issue_id,
                                    key, issue_id)):
            resolved_key = (linked_key
                            if stale_key is not None and key == stale_key
                            else key)
            matched.append((row[0], row[1], row[2], row[3], resolved_key))
    return matched


def linked_tickets(conn, project_id):
    rows = conn.execute(
        "SELECT f.kind, f.settledAt,"
        f" ({_LATEST_EVENT}), ({_LATEST_LINK})"
        " FROM followUps f JOIN runs r ON r.id = f.runId"
        " WHERE r.projectId = ? AND f.settledAt IS NOT NULL"
        " ORDER BY f.id",
        (*_SETTLED_STATES, project_id)).fetchall()
    seen = {}
    for kind, settled_at, event_kind, link_payload in rows:
        linked_key, linked_issue_id, stale_key = _link_target(link_payload)
        resolved = _current_key(
            conn, project_id, linked_key, linked_issue_id, stale_key)
        if _effective_state(kind, settled_at, event_kind, resolved)[0] == "being_fixed":
            seen.setdefault((linked_issue_id, resolved),
                            (resolved, linked_issue_id))
    return list(seen.values())


def settle_linked_follow_ups(conn, run_id, now=None):
    now = _now(now)
    with _transaction(conn):
        origin = conn.execute(
            "SELECT r.projectId, t.linearIdentifier, t.linearIssueId"
            " FROM runs r JOIN tickets t ON t.id = r.ticketId"
            " WHERE r.id = ?", (run_id,)).fetchone()
        if origin is None:
            return []
        project_id, key, issue_id = origin
        linked = _linked_to_ticket(conn, project_id, key, issue_id=issue_id)
        for follow_up_id, source_run_id, kind, fingerprint, resolved_key in linked:
            _record_follow_up_event(
                conn, source_run_id, follow_up_id, kind, fingerprint,
                "follow_up_addressed", f"addressed by {resolved_key}", now,
                by=resolved_key, note=None)
    return [row[0] for row in linked]


def unlink_ticket_follow_ups(conn, project_id, key, now=None, *,
                             issue_id=None):
    now = _now(now)
    with _transaction(conn):
        if issue_id is None:
            row = conn.execute(
                "SELECT linearIssueId FROM tickets WHERE projectId = ?"
                " AND linearIdentifier = ?", (project_id, key)).fetchone()
            if row is not None:
                issue_id = row[0]
        linked = _linked_to_ticket(conn, project_id, key, issue_id=issue_id)
        for follow_up_id, source_run_id, kind, fingerprint, resolved_key in linked:
            _record_follow_up_event(
                conn, source_run_id, follow_up_id, kind, fingerprint,
                "follow_up_unlinked",
                f"unlinked from {resolved_key} (ticket canceled)", now,
                key=resolved_key)
    return [row[0] for row in linked]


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
        f"SELECT {_WINDOW_COLUMNS}, t.projectId, ({_LATEST_EVENT}),"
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
        linked_key, linked_issue_id, stale_key = _link_target(row[15])
        resolved = _current_key(
            conn, row[12], linked_key, linked_issue_id, stale_key)
        state, being_fixed_by, _ = _effective_state(
            row[3], row[8], row[13], resolved)
        result.append(WindowFollowUp(
            *row[:12], state=state,
            addressed_by=row[14] if state == "addressed" else None,
            being_fixed_by=being_fixed_by))
    return result
