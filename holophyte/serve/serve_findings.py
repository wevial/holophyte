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
    _check_unlinkable,
    _link_preflight,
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


def _finding_error(follow_up_id, error):
    if isinstance(error, FollowUpNotFound):
        return 404, {"error": "no such follow-up", "id": follow_up_id,
                     "detail": str(error)}
    if isinstance(error, AddressRefused):
        return 409, {"error": str(error), "state": error.state}
    return 400, {"error": str(error)}


def _call_finding(conn, follow_up_id, fn):
    try:
        return fn(conn), None
    except (FollowUpNotFound, AddressRefused, ValueError) as failed:
        return None, _finding_error(follow_up_id, failed)
    finally:
        conn.close()


def _verify_link_board_state(project, board, key, board_state):
    try:
        answer = board.states([key]).get(key)
    except (RuntimeError, OSError, json.JSONDecodeError) as failed:
        message = outbound(
            f"could not verify {key}'s board state {board_state!r}"
            f" on the board: {failed}",
            known_secrets(project.config()))
        return None, (503, {"error": message})
    state = None if answer is None else answer.get("state")
    if state == "completed":
        return None, (409, {
            "error": f"{key} is merged; link an open ticket instead",
            "state": "merged"})
    if state == "canceled":
        return None, (409, {
            "error": f"{key} is canceled; link an open ticket instead",
            "state": "canceled"})
    if state != "open":
        return None, (409, {
            "error": f"{key} is abandoned; link an open ticket instead",
            "state": "abandoned"})
    return (board_state, "open"), None


def _verify_link_merge(project, key, pr_url):
    from holophyte.pr import pr_status
    pull = pr_status.parse_pr_url(pr_url)
    if pull is None:
        return None
    try:
        status = pr_status.pull_status(project, pull)
    except Exception as failed:
        message = outbound(
            f"could not verify {key}'s pull request {pull.url}"
            f" on GitHub: {failed}",
            known_secrets(project.config()))
        return 503, {"error": message}
    if status.merged:
        return 409, {
            "error": f"{key} is merged; link an open ticket instead",
            "state": "merged"}
    return None


def _run_finding_action(project, follow_up_id, preflight, apply, detail, *,
                        board_check=None, live_check=None, prepare=None):
    if not project.store_path.exists():
        return 503, no_store(project)
    board = (board_for(project)
             if board_check is not None or live_check is not None else None)
    live_board = isinstance(board, LinearBoard)
    checked, failure = _call_finding(
        _open_preflight(project.store_path), follow_up_id,
        lambda conn: preflight(conn, live_board))
    if failure is not None:
        return failure
    if live_board and board_check is not None:
        if (failure := board_check(project, board)) is not None:
            return failure
    if live_check is not None:
        if (failure := live_check(project, board, checked)) is not None:
            return failure
    row, failure = _call_finding(
        open_store(project if prepare is None else prepare()), follow_up_id,
        lambda conn: apply(conn, live_board))
    if failure is not None:
        return failure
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
        lambda conn, verified: _check_addressable(
            conn, follow_up_id, by, is_ticket, ticket_verified=verified),
        lambda conn, verified: address_follow_up(
            conn, follow_up_id, by, note=note, ticket_verified=verified),
        lambda row: f"follow-up {row.id} addressed by {row.addressed_by}",
        board_check=((lambda p, b: _verify_on_board(p, b, by))
                     if is_ticket else None),
        prepare=prepare)


def link_finding_action(project, body, *, prepare=None):
    parsed, error = _parse_ref_body(
        body, "key",
        "key must name an open ticket of this project",
        _validate_link_inputs)
    if error is not None:
        return error
    follow_up_id, key, note, _ = parsed
    resolved = []

    def check_live(proj, board, checked):
        _, _, ambiguous, merge_pr = checked
        if ambiguous is not None:
            state, failure = _verify_link_board_state(
                proj, board, key, ambiguous)
            if failure is not None:
                return failure
            resolved.append(state)
        if merge_pr is not None:
            return _verify_link_merge(proj, key, merge_pr)
        return None

    return _run_finding_action(
        project, follow_up_id,
        lambda conn, live: _link_preflight(
            conn, follow_up_id, key, live_board=live),
        lambda conn, _: link_follow_up(
            conn, follow_up_id, key, note=note,
            resolved_board_state=resolved[0] if resolved else None),
        lambda row: f"follow-up {row.id} linked to {row.being_fixed_by}",
        live_check=check_live,
        prepare=prepare)


def unlink_finding_action(project, body, *, prepare=None):
    follow_up_id, error = _parse_id(body)
    if error is not None:
        return error
    return _run_finding_action(
        project, follow_up_id,
        lambda conn, _: _check_unlinkable(conn, follow_up_id),
        lambda conn, _: unlink_follow_up(conn, follow_up_id),
        lambda row: f"follow-up {row.id} unlinked",
        prepare=prepare)


FINDING_ACTIONS = {
    "finding-address": address_finding_action,
    "finding-link": link_finding_action,
    "finding-unlink": unlink_finding_action,
}
