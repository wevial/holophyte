"""The label follows the store; a GitHub failure is recorded, never undone into it."""
import json
from urllib.parse import quote

import store
import store.read
from holophyte.deadline import CallRefused
from holophyte.loop.gates import InfraFailure
from holophyte.pr.github import rest
from holophyte.pr.pr_status import parse_pr_url
from holophyte.redact import safe_print as print

LABEL = "holophyte:paused"
KIND = "pause_notice"


def show_latest_hold(target, conn, run_id):
    (pr_url,) = conn.execute("SELECT prUrl FROM runs WHERE id = ?",
                             (run_id,)).fetchone()
    pull = _pull(conn, run_id, pr_url)
    if pull is None:
        return
    shown = None
    while (held := _held(conn, run_id)) != shown:
        (_label if held else _unlabel)(target, conn, run_id, pull)
        shown = held


def _held(conn, run_id):
    newest, _ = store.read.pull_request_runs(conn, run_id)[-1]
    return store.parked_pause(conn, newest) is not None or conn.execute(
        "SELECT 1 FROM runs r JOIN interventions i ON i.id = r.stopRequested"
        " WHERE r.id = ? AND r.outcome = 'paused' AND i.action = 'pause'",
        (newest,)).fetchone() is not None


def _label(target, conn, run_id, pull):
    issue = f"repos/{pull.repo}/issues/{pull.number}"
    _attempt(conn, run_id, "label", lambda: rest(
        target, pull, "POST", f"{issue}/labels", {"labels": [LABEL]}))


def _unlabel(target, conn, run_id, pull):
    posted = conn.execute(
        "SELECT json_extract(payload, '$.commentId') FROM runEvents"
        " WHERE runId = ? AND kind = ? AND json_extract(payload, '$.commentId')"
        " IS NOT NULL ORDER BY id DESC LIMIT 1", (run_id, KIND)).fetchone()
    if posted is not None:
        _attempt(conn, run_id, "delete comment", lambda: rest(
            target, pull, "DELETE",
            f"repos/{pull.repo}/issues/comments/{posted[0]}"))
    _attempt(conn, run_id, "unlabel", lambda: rest(
        target, pull, "DELETE",
        f"repos/{pull.repo}/issues/{pull.number}/labels/{quote(LABEL, safe='')}"))


def _pull(conn, run_id, pr_url):
    if not pr_url:
        return None
    pull = parse_pr_url(pr_url)
    if pull is None:
        _failed(conn, run_id, "read pull request", f"unreadable url {pr_url}")
    return pull


def _attempt(conn, run_id, step, call):
    try:
        return call()
    except (InfraFailure, CallRefused) as refused:
        _failed(conn, run_id, step, str(refused))
        return None


def _failed(conn, run_id, step, error):
    store.record_event(conn, run_id, KIND, f"pause notice {step} failed: {error}",
                       level="detail",
                       payload=json.dumps({"step": step, "error": error}))
    print(f"[holo2] run {run_id}: pause notice {step} failed: {error}")
