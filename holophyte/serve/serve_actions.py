from __future__ import annotations

import io
import json
import sys
import traceback

import store.read
import store.steer_notes
from holophyte.admission import project_of
from holophyte.host.ci_wake import parked_approval
from holophyte.loop.gates import InfraFailure
from holophyte.loop.reexec import LOOP_UNIT, SUPERVISOR_UNIT, start_loop, systemctl_user
from holophyte.loop.runs import open_store
from holophyte.pr import github
from holophyte.pr.pr_ready import READY_MUTATION
from holophyte.pr.pr_status import parse_pr_url
from holophyte.redact import known_secrets, outbound
from holophyte.serve.serve_runs import no_store
from store.operate import intervention_actor
from store.operator_notes import send_back

ACTIONS_PREFIX = "/actions/"
UNIT_ACTIONS = {
    "restart-supervisor": ("restart", SUPERVISOR_UNIT, "restart_supervisor"),
    "launch-loop": ("start", LOOP_UNIT, "launch_loop")}
REQUEUE_ACTION = "requeue"
RECORDS = {**{action: (row,) for action, (*_, row) in UNIT_ACTIONS.items()},
           REQUEUE_ACTION: ("requeue",), "send-back": ("operator_note",),
           "merge": ("approve",), "ask": ("babysit",), "hold": ("hold",),
           "release-hold": ("release_hold",), "pause": ("pause",),
           "resume": ("resume",), "abort": ("abort", "abort_close"),
           "steer": ("steer", "operator_note"), "mark-ready": ("babysit",),
           "scout": (), "scout-file": (), "scout-set-aside": (),
           "scout-stop": (), "scout-message": (), "queue-jump": ("queue_jump",),
           "queue-remove": ("queue_remove",), "revert": ("revert",),
           "finding-address": (), "finding-link": (), "finding-unlink": ()}
ACTIONS = frozenset(RECORDS)
# The store refuses an empty requeue note.
DEFAULT_REQUEUE_NOTE = "requeued from the console"
MAX_BODY = 64 * 1024


def parse_action_body(raw):
    if len(raw) > MAX_BODY:
        raise ValueError(f"body must be under {MAX_BODY} bytes")
    if not raw.strip():
        return {}
    try:
        body = json.loads(raw)
    except ValueError:
        raise ValueError("body must be JSON") from None
    if not isinstance(body, dict):
        raise ValueError("body must be a JSON object")
    return body


def unit_action(project, action, unit_name, asked=None):
    """An intervention that cannot be recorded first does not run."""
    verb, template, intervention = UNIT_ACTIONS[action]
    unit = template + unit_name
    who, route = asked or ("the daemon", f"POST /actions/{action}")
    note = f"operator asked {who} to {verb} {unit} ({route})"
    written = record_on_newest_run(project, intervention, note)
    recorded = None if written is None else written[1]
    if recorded is None and action == "launch-loop":
        recorded = record_on_project(project, intervention, note)
    if recorded is None:
        detail = ("the store holds no run to record the intervention"
                  " against; nothing run")
        return 200, {"action": action, "ok": False, "detail": detail,
                     "unit": unit}
    if action == "launch-loop":
        _, ok, detail = start_loop(unit_name)
    else:
        ok, detail = systemctl_user(verb, unit)
    return 200, {"action": action, "ok": ok, "detail": detail, "unit": unit,
                 "recorded": recorded}


def record_action_intervention(project, action, note):
    written = record_on_newest_run(project, action, note)
    return None if written is None else written[0]


def record_on_newest_run(project, action, note):
    if not project.store_path.exists():
        return None
    conn = open_store(project)
    try:
        run_id = store.read.newest_run_id(conn)
        return None if run_id is None else (run_id, store.record_intervention(
            conn, run_id, action, note, source="human", trigger="manual"))
    finally:
        conn.close()


def action_store(project):
    conn = open_store(project)
    conn.execute("CREATE TEMP TABLE written (id INTEGER, action TEXT)")
    conn.execute("CREATE TEMP TRIGGER note_written AFTER INSERT ON"
                 " main.interventions BEGIN INSERT INTO written"
                 " VALUES (NEW.id, NEW.action); END")
    return conn


def written_on(conn, action):
    names = RECORDS[action]
    (row,) = conn.execute(
        "SELECT MAX(id) FROM temp.written"
        f" WHERE action IN ({','.join('?' * len(names))})", names).fetchone()
    return row


def record_on_project(project, action, note):
    if not project.store_path.exists():
        return None
    conn = open_store(project)
    try:
        key = project_of(conn, project)
        return None if key is None else store.record_project_intervention(
            conn, action, note, source="human", trigger="manual",
            project_id=key)
    finally:
        conn.close()


def tickets_named(conn, identifier):
    """`linearIdentifier` is not unique: one held twice names nobody."""
    (count,) = conn.execute(
        "SELECT COUNT(*) FROM tickets WHERE linearIdentifier = ?",
        (identifier,)).fetchone()
    return count


def requeue_action(project, body):
    action = REQUEUE_ACTION
    identifier = body.get("ticket")
    if not isinstance(identifier, str) or not identifier.strip():
        return 400, {"error": "ticket must name a mirrored ticket (KO-n)"}
    note = body.get("note")
    force = body.get("force", False)
    if not isinstance(force, bool):
        return 400, {"error": "force must be true or false"}
    amend = body.get("amend")
    if "amend" in body and not isinstance(amend, str):
        return 400, {"error": "amend must be text"}
    if not isinstance(note, str) or not note.strip():
        if force:
            return 400, {"error": "force requires a note: the written"
                                  " diagnosis"}
        note = DEFAULT_REQUEUE_NOTE
    identifier = identifier.strip()
    if not project.store_path.exists():
        return 503, no_store(project)
    conn = action_store(project)
    try:
        ticket = store.read.ticket_by_identifier(conn, identifier)
        if ticket is None:
            return 200, {"action": action, "ok": False, "ticket": identifier,
                         "detail": f"{identifier}: no such ticket in the store"}
        named = tickets_named(conn, identifier)
        if named > 1:
            return 200, {"action": action, "ok": False, "ticket": identifier,
                         "detail": f"{identifier} names {named} tickets in the"
                                   " store; refusing to pick one"}
        attempt = store.read.ticket_by_id(conn, ticket.id)
        latest = attempt.activeRunId or attempt.lastRunId
        requested = body.get("run", latest)
        if requested != latest:
            return 200, {"action": action, "ok": False, "ticket": identifier,
                         "detail": f"run {requested} is not {identifier}'s latest"
                                   f" attempt; run {latest} is"}
        try:
            run_id, steer_note = requeue_amended(conn, ticket.id, note, force,
                                                 amend)
        except (store.RequeueRefused, ValueError) as refused:
            return 200, {"action": action, "ok": False, "ticket": identifier,
                         "detail": str(refused)}
        recorded = written_on(conn, action)
    finally:
        conn.close()
    reply = {"action": action, "ok": True, "ticket": identifier,
             "detail": f"{identifier} requeued after run {run_id}",
             "run": run_id, "recorded": recorded}
    if steer_note is not None:
        reply["steer_note"] = steer_note
    return 200, reply


def requeue_amended(conn, ticket_id, note, force, amend):
    if amend is None or not amend.strip():
        return store.requeue(conn, ticket_id, note, force=force), None
    with store.transaction(conn):
        run_id = store.requeue(conn, ticket_id, note, force=force)
        steered = store.steer_notes.steer(conn, ticket_id, amend,
                                          intervention_actor("human"))
    return run_id, steered.id


def send_back_action(project, run_id, note, author):
    if type(run_id) is not int or not 0 < run_id < 2**63:
        return 400, {"error": "run must be a positive integer"}
    if not project.store_path.exists():
        return 503, no_store(project)
    conn = action_store(project)
    try:
        event_id = send_back(conn, run_id, note, author)
        recorded = written_on(conn, "send-back")
    except (store.ApproveRefused, ValueError) as refused:
        return 200, {"ok": False, "detail": str(refused)}
    finally:
        conn.close()
    return 200, {"ok": True, "run": run_id, "event_id": event_id,
                 "recorded": recorded,
                 "detail": f"Sent back with operator_note event {event_id}"}


def held_draft(conn, run_id):
    return conn.execute(
        "SELECT r.prUrl, t.id FROM runs r JOIN tickets t ON t.lastRunId = r.id"
        " WHERE r.id = ? AND r.phase = 'awaiting_merge_approval'"
        " AND r.prSeenState = 'draft' AND EXISTS (SELECT 1 FROM runEvents e"
        " WHERE e.runId = r.id AND e.kind = 'pr_draft_held')",
        (run_id,)).fetchone() or (None, None)


def mark_ready_action(project, body):
    run_id = body.get("run")
    if type(run_id) is not int or not 0 < run_id < 2**63:
        return 400, {"error": "run must be a positive integer"}
    author = body.get("author")
    if not isinstance(author, str) or not author.strip():
        author = "maintainer"
    if not project.store_path.exists():
        return 503, no_store(project)
    conn = action_store(project)
    try:
        url, ticket_id = held_draft(conn, run_id)
        pull = parse_pr_url(url)
        if pull is None:
            return 200, {"ok": False, "run": run_id, "detail":
                         f"run {run_id} is not a draft held for review"}
        try:
            node = github.rest(project, pull, "GET",
                               f"repos/{pull.repo}/pulls/{pull.number}")
            github.graphql(project, pull, READY_MUTATION,
                           {"pull": node["node_id"]})
        except (InfraFailure, KeyError, TypeError) as failed:
            return 200, {"ok": False, "run": run_id,
                         "detail": f"{pull.url} was not marked ready: {failed}"}
        store.record_event(conn, run_id, "pr_ready",
                           f"{pull.url} marked ready for review from the"
                           f" console by {author.strip()}")
        detail = f"{pull.url} marked ready for review"
        try:
            detail += wake_ready(conn, run_id, ticket_id, pull)
        except store.ApproveRefused as refused:
            detail += f"; run {run_id} was not woken: {refused}"
        recorded = written_on(conn, "mark-ready")
    finally:
        conn.close()
    return 200, {"ok": True, "run": run_id, "recorded": recorded,
                 "detail": detail}


def wake_ready(conn, run_id, ticket_id, pull):
    with store.transaction(conn):
        if held_draft(conn, run_id)[1] != ticket_id:
            raise store.ApproveRefused(f"run {run_id} is no longer the draft"
                                       " held for review")
        store.set_pr_seen_state(conn, run_id, "ready")
        if parked_approval(conn, run_id) is not None:
            return ""
        reason = f"{pull.url} was marked ready for review"
        store.record_event(conn, run_id, "ci_wake", reason)
        store.babysit(conn, ticket_id, reason, source="human")
    return f"; run {run_id} sent back to the babysitter"


def steer_action(project, body):
    identifier = body.get("ticket")
    if not isinstance(identifier, str) or not identifier.strip():
        return 400, {"error": "ticket must name a mirrored ticket (KO-n)"}
    hint, now = body.get("hint", False), body.get("now", False)
    if type(hint) is not bool or type(now) is not bool:
        return 400, {"error": "hint and now must be true or false"}
    identifier = identifier.strip()
    if not project.store_path.exists():
        return 503, no_store(project)
    from holophyte.cli.operator import steered_line
    conn = action_store(project)
    said = io.StringIO()
    try:
        ticket = store.read.ticket_by_identifier(conn, identifier)
        named = 0 if ticket is None else tickets_named(conn, identifier)
        if named != 1:
            detail = (f"{identifier}: no such ticket in the store" if not named
                      else f"{identifier} names {named} tickets in the store;"
                           " refusing to pick one")
            return 200, {"ok": False, "ticket": identifier, "detail": detail}
        line = steered_line(project, conn, ticket.id, identifier,
                            body.get("note"), body.get("author", "maintainer"),
                            hint=hint, now=now, out=said)
        recorded = written_on(conn, "steer")
    except (store.ApproveRefused, ValueError) as refused:
        return 200, {"ok": False, "ticket": identifier, "detail": str(refused)}
    finally:
        conn.close()
    warned = [text.removeprefix("[holo2] ") for text in said.getvalue().splitlines()]
    return 200, {"ok": True, "ticket": identifier, "recorded": recorded,
                 "detail": "\n".join([*warned, line])}


def action_failure(project, action, failure):
    """`SystemExit` counts: the store's `SchemaNewer` is one."""
    try:
        secrets = known_secrets(project.config())
    except (Exception, SystemExit):
        secrets = known_secrets(None)
    print(outbound(f"[holo2] action {action} failed:\n"
                   + traceback.format_exc(), secrets),
          file=sys.stderr, end="")
    return 500, {"error": outbound(
        f"{type(failure).__name__}: {failure}", secrets)}
