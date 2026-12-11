from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import store.read
import store.schema
from holophyte.board.provider import LinearBoard, board_for
from holophyte.config.config_tables import sweep_config
from holophyte.host.supervisor import (
    CRITERION_STUCK,
    REVIEW_STUCK,
    SWEEP_EVENT,
    criteria_stuck,
)
from holophyte.loop.runs import open_store
from holophyte.redact import known_secrets, outbound
from holophyte.serve.serve_runs import (
    advisories,
    ledger_entry,
    no_store,
    parse_limit,
    parse_since,
    parse_until,
    run_rounds,
)
from store.follow_ups import (
    AddressRefused,
    FollowUpNotFound,
    _check_addressable,
    _check_linkable,
    _check_unlinkable,
    _validate_id,
    _validate_inputs,
    _validate_link_inputs,
    address_follow_up,
    follow_ups_since,
    link_follow_up,
    unlink_follow_up,
)

FINDINGS_LIMIT = 100
FINDINGS_CAP = 500
ADJUDICATION_KINDS = ("round", "adjudication")
CONTRADICTION = "contradiction"
SWEEP_ACTED = "; failing the run and releasing its leases"


def findings(project, query):
    try:
        since = parse_since(query)
        until = parse_until(query)
        if until is not None and until <= since:
            raise ValueError("until must be after since")
        limit = parse_limit(query, default=FINDINGS_LIMIT, cap=FINDINGS_CAP)
    except ValueError as bad:
        return 400, {"error": str(bad)}
    if not project.store_path.exists():
        return 503, no_store(project)
    conn = store.read.open_readonly(project.store_path)
    try:
        run_ids = [run_id for (run_id,) in conn.execute(
            "SELECT runId FROM reviewRounds WHERE endedAt >= ?"
            " AND (? IS NULL OR endedAt < ?)"
            " GROUP BY runId ORDER BY max(endedAt) DESC, runId DESC LIMIT ?",
            (since, until, until, limit))]
        runs = [window_run(conn, project, run_id) for run_id in run_ids]
        follow_ups = [follow_up_body(row)
                      for row in follow_ups_since(conn, since, until)]
        defects = ticket_defects(
            conn, since, until, limit,
            sweep_config(project).review_overlap_threshold)
    finally:
        conn.close()
    return 200, {"since": since, "until": until, "limit": limit, "runs": runs,
                 "follow_ups": follow_ups, "ticket_defects": defects}


def ticket_defects(conn, since, until, limit, threshold):
    stops = conn.execute(
        "SELECT e.runId, e.kind, e.summary, e.payload, e.at, r.ticketId,"
        " r.revision, t.linearIdentifier FROM runs r"
        " CROSS JOIN runEvents e ON e.runId = r.id"
        " JOIN tickets t ON t.id = r.ticketId"
        " WHERE r.revision IS NOT NULL AND EXISTS (SELECT 1 FROM"
        " ticketRevisions v WHERE v.ticketId = r.ticketId"
        " AND v.revision > r.revision)"
        " AND e.kind IN (?, ?) AND e.at >= ? AND (? IS NULL OR e.at < ?)"
        " ORDER BY e.at DESC, e.id DESC",
        (CONTRADICTION, SWEEP_EVENT, since, until, until))
    defects, seen = [], set()
    for run_id, event, summary, payload, at, ticket_id, claimed, ticket in stops:
        kind = stop_kind(event, summary)
        if kind is None or run_id in seen:
            continue
        seen.add(run_id)
        revised = revision_after(conn, run_id, ticket_id, claimed, at)
        if revised is None:
            continue
        defects.append({
            "ticket": ticket, "run": run_id, "kind": kind,
            "criteria": stopped_criteria(conn, run_id, kind, payload,
                                         threshold),
            "reason": summary, "at": at, "revision": revised[0],
            "revised_ms": revised[1],
            "requeue_note": requeue_note(conn, run_id)})
        if len(defects) >= limit:
            break
    return defects


def stop_kind(event, summary):
    if event == CONTRADICTION:
        return CONTRADICTION
    for kind in (CRITERION_STUCK, REVIEW_STUCK):
        if (summary.startswith(f"supervisor sweep: {kind} (")
                and summary.endswith(SWEEP_ACTED)):
            return kind
    return None


def revision_after(conn, run_id, ticket_id, claimed, at):
    later = conn.execute(
        "SELECT revision FROM runs WHERE ticketId = ? AND id > ?"
        " ORDER BY id LIMIT 1", (ticket_id, run_id)).fetchone()
    if later is not None and later[0] is None:
        return None
    ceiling = "" if later is None else " AND revision <= ?"
    return conn.execute(
        "SELECT revision, at FROM ticketRevisions WHERE ticketId = ?"
        " AND revision > ? AND at >= ?" + ceiling + " ORDER BY revision LIMIT 1",
        (ticket_id, claimed, at, *(later or ()))).fetchone()


def stopped_criteria(conn, run_id, kind, payload, threshold):
    if kind == CONTRADICTION:
        return [each.get("id") or f"C{each['criterion']}"
                for each in json.loads(payload or "{}").get("criteria", [])]
    stuck = (criteria_stuck(conn, run_id, threshold)
             if kind == CRITERION_STUCK else None)
    return [] if stuck is None else [f"C{n}" for n in stuck[1]]


def requeue_note(conn, run_id):
    row = conn.execute(
        "SELECT note FROM interventions WHERE runId = ? AND \"action\" = ?"
        " ORDER BY id LIMIT 1", (run_id, "requeue")).fetchone()
    return None if row is None else row[0]


def window_run(conn, project, run_id):
    run = store.read.run_detail(conn, run_id)
    return {"run": run.id, "ticket": run.linearIdentifier, "title": run.title,
            "phase": run.phase, "outcome": run.outcome,
            "ended_ms": run.endedAt, "pr_url": run.prUrl,
            "rounds": run_rounds(conn, project, run.id),
            "ledger": [ledger_entry(entry, {})
                       for entry in store.read.ledger(conn, run.id)
                       if entry.kind in ADJUDICATION_KINDS],
            "advisories": advisories(store.read.narrative_events(conn, run.id))}


def follow_up_body(row):
    return {"id": row.id, "run": row.runId, "ticket": row.ticket,
            "kind": row.kind, "text": row.text, "path": row.path,
            "line": row.line, "created_ms": row.createdAt,
            "settled_ms": row.settledAt, "state": row.state,
            "filed_as": row.filedAs, "duplicate_of": row.duplicateOf,
            "error": row.error, "addressed_by": row.addressed_by,
            "being_fixed_by": row.being_fixed_by}


def _open_preflight(path):
    store_path = Path(path)
    if (not Path(f"{store_path}-wal").exists()
            and not Path(f"{store_path}-shm").exists()):
        uri = store_path.resolve().as_uri() + "?mode=rw"
        try:
            conn = sqlite3.connect(
                uri, uri=True, timeout=store.schema.BUSY_TIMEOUT_S)
        except sqlite3.OperationalError:
            pass
        else:
            try:
                conn.execute("PRAGMA query_only = ON")
                return conn
            except sqlite3.Error:
                conn.close()
                raise
    return store.read.open_readonly(store_path)


def _parse_address_body(body):
    follow_up_id = body.get("id")
    if type(follow_up_id) is not int or not 0 < follow_up_id < 2**63:
        return None, (400, {"error": "id must be a positive integer"})
    by = body.get("by")
    if not isinstance(by, str) or not by.strip():
        return None, (400, {"error": "by must name a ticket key or a 7-40 hex"
                                     " commit SHA"})
    note = body.get("note")
    if note is not None and not isinstance(note, str):
        return None, (400, {"error": "note must be text"})
    by = by.strip()
    try:
        is_ticket, _ = _validate_inputs(follow_up_id, by, note)
    except ValueError as bad:
        return None, (400, {"error": str(bad)})
    return (follow_up_id, by, note, is_ticket), None


def _verify_on_board(project, board, by):
    try:
        found = board.has_ticket(by)
    except (RuntimeError, OSError, json.JSONDecodeError) as failed:
        message = outbound(f"could not verify {by} on the board: {failed}",
                           known_secrets(project.config()))
        return 503, {"error": message}
    if not found:
        return 400, {
            "error": f"{by!r} is not a ticket of this project"
                     " (expected an existing ticket key or a 7-40 hex"
                     " commit SHA)"}
    return None


def _preflight_address(project, follow_up_id, by, note, is_ticket):
    if not project.store_path.exists():
        return False, (503, no_store(project))
    board = board_for(project) if is_ticket else None
    live_board = isinstance(board, LinearBoard)
    conn = _open_preflight(project.store_path)
    try:
        _check_addressable(conn, follow_up_id, by, note=note,
                           ticket_verified=live_board)
    except FollowUpNotFound as missing:
        return False, (404, {"error": "no such follow-up", "id": follow_up_id,
                             "detail": str(missing)})
    except AddressRefused as refused:
        return False, (409, {"error": str(refused), "state": refused.state})
    except ValueError as bad:
        return False, (400, {"error": str(bad)})
    finally:
        conn.close()
    if live_board:
        failure = _verify_on_board(project, board, by)
        return (False, failure) if failure is not None else (True, None)
    return False, None


def address_finding_action(project, body, *, prepare=None):
    parsed, error = _parse_address_body(body)
    if error is not None:
        return error
    follow_up_id, by, note, is_ticket = parsed
    verified, error = _preflight_address(
        project, follow_up_id, by, note, is_ticket)
    if error is not None:
        return error
    target = project if prepare is None else prepare()
    try:
        conn = open_store(target)
        try:
            row = address_follow_up(conn, follow_up_id, by, note=note,
                                    ticket_verified=verified)
        finally:
            conn.close()
    except FollowUpNotFound as missing:
        return 404, {"error": "no such follow-up", "id": follow_up_id,
                     "detail": str(missing)}
    except AddressRefused as refused:
        return 409, {"error": str(refused), "state": refused.state}
    except ValueError as bad:
        return 400, {"error": str(bad)}
    return 200, {"ok": True,
                 "detail": f"follow-up {row.id} addressed by"
                           f" {row.addressed_by}",
                 **follow_up_body(row)}


def _parse_link_body(body):
    follow_up_id = body.get("id")
    if type(follow_up_id) is not int or not 0 < follow_up_id < 2**63:
        return None, (400, {"error": "id must be a positive integer"})
    key = body.get("key")
    if not isinstance(key, str) or not key.strip():
        return None, (400, {"error": "key must name an open ticket of this"
                                     " project"})
    note = body.get("note")
    if note is not None and not isinstance(note, str):
        return None, (400, {"error": "note must be text"})
    key = key.strip()
    try:
        _validate_link_inputs(follow_up_id, key, note)
    except ValueError as bad:
        return None, (400, {"error": str(bad)})
    return (follow_up_id, key, note), None


def _parse_unlink_body(body):
    follow_up_id = body.get("id")
    try:
        _validate_id(follow_up_id)
    except ValueError:
        return None, (400, {"error": "id must be a positive integer"})
    return follow_up_id, None


def _verify_open_on_board(project, board, key):
    try:
        state = board.ticket_state(key)
    except (RuntimeError, OSError, json.JSONDecodeError) as failed:
        message = outbound(f"could not verify {key} on the board: {failed}",
                           known_secrets(project.config()))
        return 503, {"error": message}
    if state is None:
        return 400, {"error": f"{key!r} is not a ticket of this project"}
    if state == "completed":
        return 409, {"error": f"{key} is merged; link an open ticket instead",
                     "state": "merged"}
    if state == "canceled":
        return 409, {"error": f"{key} is canceled; link an open ticket instead",
                     "state": "canceled"}
    return None


def _preflight_link(project, follow_up_id, key, note):
    if not project.store_path.exists():
        return False, (503, no_store(project))
    board = board_for(project)
    live_board = isinstance(board, LinearBoard)
    conn = _open_preflight(project.store_path)
    try:
        _check_linkable(conn, follow_up_id, key, note=note,
                        ticket_verified=live_board)
    except FollowUpNotFound as missing:
        return False, (404, {"error": "no such follow-up", "id": follow_up_id,
                             "detail": str(missing)})
    except AddressRefused as refused:
        return False, (409, {"error": str(refused), "state": refused.state})
    except ValueError as bad:
        return False, (400, {"error": str(bad)})
    finally:
        conn.close()
    if live_board:
        failure = _verify_open_on_board(project, board, key)
        return (False, failure) if failure is not None else (True, None)
    return False, None


def _preflight_unlink(project, follow_up_id):
    if not project.store_path.exists():
        return 503, no_store(project)
    conn = _open_preflight(project.store_path)
    try:
        _check_unlinkable(conn, follow_up_id)
    except FollowUpNotFound as missing:
        return 404, {"error": "no such follow-up", "id": follow_up_id,
                     "detail": str(missing)}
    except AddressRefused as refused:
        return 409, {"error": str(refused), "state": refused.state}
    except ValueError as bad:
        return 400, {"error": str(bad)}
    finally:
        conn.close()
    return None


def link_finding_action(project, body, *, prepare=None):
    parsed, error = _parse_link_body(body)
    if error is not None:
        return error
    follow_up_id, key, note = parsed
    verified, error = _preflight_link(project, follow_up_id, key, note)
    if error is not None:
        return error
    target = project if prepare is None else prepare()
    try:
        conn = open_store(target)
        try:
            row = link_follow_up(conn, follow_up_id, key, note=note,
                                 ticket_verified=verified)
        finally:
            conn.close()
    except FollowUpNotFound as missing:
        return 404, {"error": "no such follow-up", "id": follow_up_id,
                     "detail": str(missing)}
    except AddressRefused as refused:
        return 409, {"error": str(refused), "state": refused.state}
    except ValueError as bad:
        return 400, {"error": str(bad)}
    return 200, {"ok": True,
                 "detail": f"follow-up {row.id} linked to"
                           f" {row.being_fixed_by}",
                 **follow_up_body(row)}


def unlink_finding_action(project, body, *, prepare=None):
    follow_up_id, error = _parse_unlink_body(body)
    if error is not None:
        return error
    error = _preflight_unlink(project, follow_up_id)
    if error is not None:
        return error
    target = project if prepare is None else prepare()
    try:
        conn = open_store(target)
        try:
            row = unlink_follow_up(conn, follow_up_id)
        finally:
            conn.close()
    except FollowUpNotFound as missing:
        return 404, {"error": "no such follow-up", "id": follow_up_id,
                     "detail": str(missing)}
    except AddressRefused as refused:
        return 409, {"error": str(refused), "state": refused.state}
    except ValueError as bad:
        return 400, {"error": str(bad)}
    return 200, {"ok": True, "detail": f"follow-up {row.id} unlinked",
                 **follow_up_body(row)}


FINDING_ACTIONS = {
    "finding-address": address_finding_action,
    "finding-link": link_finding_action,
    "finding-unlink": unlink_finding_action,
}
