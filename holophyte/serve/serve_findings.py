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


def _parse_id(body):
    follow_up_id = body.get("id")
    try:
        _validate_id(follow_up_id)
    except ValueError:
        return None, (400, {"error": "id must be a positive integer"})
    return follow_up_id, None


def _parse_ref_body(body, field, missing_error, validate):
    follow_up_id, error = _parse_id(body)
    if error is not None:
        return None, error
    ref = body.get(field)
    if not isinstance(ref, str) or not ref.strip():
        return None, (400, {"error": missing_error})
    note = body.get("note")
    if note is not None and not isinstance(note, str):
        return None, (400, {"error": "note must be text"})
    ref = ref.strip()
    try:
        parsed = validate(follow_up_id, ref, note)
    except ValueError as bad:
        return None, (400, {"error": str(bad)})
    return (follow_up_id, ref, note, parsed), None


def _verify_on_board(project, board, key, *, open_only=False, origin=None):
    try:
        if origin is not None and not board.has_issue(*origin):
            return (400, {"error": f"{key!r} is not a ticket of this project"}), None
        state = board.ticket_state(key) if open_only else board.has_ticket(key)
    except (RuntimeError, OSError, json.JSONDecodeError) as failed:
        message = outbound(f"could not verify {key} on the board: {failed}",
                           known_secrets(project.config()))
        return (503, {"error": message}), None
    if not open_only:
        if state:
            return None, None
        return (400, {
            "error": f"{key!r} is not a ticket of this project"
                     " (expected an existing ticket key or a 7-40 hex"
                     " commit SHA)"}), None
    if state is None:
        return (400, {"error": f"{key!r} is not a ticket of this project"}), None
    ticket_state, issue_id = state
    if ticket_state in ("completed", "canceled"):
        word = "merged" if ticket_state == "completed" else "canceled"
        return (409, {"error": f"{key} is {word}; link an open ticket instead",
                      "state": word}), None
    return None, issue_id


def _finding_error(follow_up_id, error):
    if isinstance(error, FollowUpNotFound):
        return 404, {"error": "no such follow-up", "id": follow_up_id,
                     "detail": str(error)}
    if isinstance(error, AddressRefused):
        return 409, {"error": str(error), "state": error.state}
    return 400, {"error": str(error)}


def _preflight_call(path, follow_up_id, check):
    conn = _open_preflight(path)
    try:
        return check(conn), None
    except (FollowUpNotFound, AddressRefused, ValueError) as failed:
        return None, _finding_error(follow_up_id, failed)
    finally:
        conn.close()


def _run_finding_action(project, follow_up_id, preflight, apply, detail, *,
                        board_check=None, post_board_check=None, prepare=None):
    if not project.store_path.exists():
        return 503, no_store(project)
    board = board_for(project) if board_check is not None else None
    live_board = isinstance(board, LinearBoard)
    team = board.team if live_board else None
    linear_project = board.project_id if live_board else None
    checked, failure = _preflight_call(
        project.store_path, follow_up_id,
        lambda conn: preflight(conn, team, linear_project))
    if failure is not None:
        return failure
    issue_id = None
    if live_board:
        failure, issue_id = board_check(project, board, checked)
        if failure is not None:
            return failure
        if post_board_check is not None:
            _, failure = _preflight_call(
                project.store_path, follow_up_id,
                lambda conn: post_board_check(
                    conn, team, linear_project, issue_id))
            if failure is not None:
                return failure
    conn = open_store(project if prepare is None else prepare())
    try:
        row = apply(conn, team, linear_project, issue_id)
    except (FollowUpNotFound, AddressRefused, ValueError) as failed:
        return _finding_error(follow_up_id, failed)
    finally:
        conn.close()
    return 200, {"ok": True, "detail": detail(row), **follow_up_body(row)}


def address_finding_action(project, body, *, prepare=None):
    parsed, error = _parse_ref_body(
        body, "by",
        "by must name a ticket key or a 7-40 hex commit SHA",
        _validate_inputs)
    if error is not None:
        return error
    follow_up_id, by, note, (is_ticket, _) = parsed
    return _run_finding_action(
        project, follow_up_id,
        lambda conn, team, _: _check_addressable(
            conn, follow_up_id, by, is_ticket,
            ticket_verified=team is not None),
        lambda conn, team, _, __: address_follow_up(
            conn, follow_up_id, by, note=note,
            ticket_verified=team is not None),
        lambda row: f"follow-up {row.id} addressed by {row.addressed_by}",
        board_check=((lambda p, b, _: _verify_on_board(p, b, by))
                     if is_ticket else None),
        prepare=prepare)


def _link_origin(conn, follow_up_id, key, team, linear_project):
    return _check_linkable(
        conn, follow_up_id, key, verified_team=team,
        verified_project=linear_project, check_ticket=team is None)[3]


def link_finding_action(project, body, *, prepare=None):
    parsed, error = _parse_ref_body(
        body, "key",
        "key must name an open ticket of this project",
        _validate_link_inputs)
    if error is not None:
        return error
    follow_up_id, key, note, _ = parsed
    return _run_finding_action(
        project, follow_up_id,
        lambda conn, team, linear_project: _link_origin(
            conn, follow_up_id, key, team, linear_project),
        lambda conn, team, linear_project, issue_id: link_follow_up(
            conn, follow_up_id, key, note=note, verified_team=team,
            verified_project=linear_project, ticket_issue_id=issue_id),
        lambda row: f"follow-up {row.id} linked to {row.being_fixed_by}",
        board_check=lambda p, b, origin: _verify_on_board(
            p, b, key, open_only=True, origin=origin),
        post_board_check=lambda conn, team, linear_project, issue_id: (
            _check_linkable(
                conn, follow_up_id, key, verified_team=team,
                verified_project=linear_project, ticket_issue_id=issue_id)),
        prepare=prepare)


def unlink_finding_action(project, body, *, prepare=None):
    follow_up_id, error = _parse_id(body)
    if error is not None:
        return error
    return _run_finding_action(
        project, follow_up_id,
        lambda conn, _, __: _check_unlinkable(conn, follow_up_id),
        lambda conn, _, __, ___: unlink_follow_up(conn, follow_up_id),
        lambda row: f"follow-up {row.id} unlinked",
        prepare=prepare)


FINDING_ACTIONS = {
    "finding-address": address_finding_action,
    "finding-link": link_finding_action,
    "finding-unlink": unlink_finding_action,
}
