import contextlib
import contextvars
import sqlite3
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection
from time import monotonic
from typing import Any

import store
import store.read
from holophyte.board.projection import block_ticket, ledger
from holophyte.config.config_tables import merge_config
from holophyte.config.project import Project
from holophyte.loop import follow_ups
from holophyte.loop.gates import MergeParked
from holophyte.redact import safe_print as print

_LANDED_MERGES: contextvars.ContextVar[dict[int, str] | None] = (
    contextvars.ContextVar("_LANDED_MERGES", default=None))


@contextlib.contextmanager
def track_landed_merges():
    landed = {}
    token = _LANDED_MERGES.set(landed)
    try:
        yield landed
    finally:
        _LANDED_MERGES.reset(token)


def note_landed_merge(run_id, merge_sha):
    landed = _LANDED_MERGES.get()
    if (landed is not None and run_id is not None
            and isinstance(merge_sha, str) and merge_sha):
        landed[run_id] = merge_sha


def is_locked_error(err):
    lower = str(err).lower()
    return "locked" in lower or "busy" in lower


def retry_locked(step):
    for attempt in range(3):
        try:
            return step()
        except sqlite3.OperationalError as err:
            if attempt == 2 or not is_locked_error(err):
                raise
            time.sleep(0.05 * (attempt + 1))


def record_landed_merge(conn, run_id, merge_sha):
    note_landed_merge(run_id, merge_sha)
    if conn is None or run_id is None:
        return
    try:
        retry_locked(
            lambda: store.record_merge_landed(conn, run_id, merge_sha))
    except sqlite3.OperationalError as err:
        if not is_locked_error(err):
            raise
        print(f"[holo2] landed merge {merge_sha[:12]} of run {run_id}"
              f" not recorded yet: {err}")
        return
    follow_ups.settle_linked(conn, run_id)


@dataclass(frozen=True)
class Run:
    project: Project
    conn: Connection | None
    run_id: int | None
    provider: Any
    task_id: str
    issue_id: str
    task: str
    branch: str
    wt: Path
    budget_min: float
    started: float
    started_at: int | None = None
    sha: str | None = None
    rnd: int = 0
    pr_url: str | None = None
    merge_sha: str | None = None
    clock: Callable[[], float] = monotonic


def land(run: Run, verify: bool):
    from holophyte.loop.merge_gate import _merge
    from holophyte.pr.pullrequest import _landed_pr

    if run.pr_url is not None:
        return _landed_pr(run.conn, run.run_id, run.provider, run.task_id,
                          run.task, run.branch, run.pr_url, run.merge_sha,
                          run.started, run.budget_min, run.rnd)
    project, conn, run_id, provider = run.project, run.conn, run.run_id, run.provider
    task_id, task, branch, wt = run.task_id, run.task, run.branch, run.wt
    sha, started, budget_min, rnd = run.sha, run.started, run.budget_min, run.rnd
    merge_sha = _merge(project, conn, run_id, provider, task_id, task, branch,
                       wt, sha)
    # Still under the merge lock; a failure parks, since the merge has landed.
    _run_after(project, conn, run_id, provider, task_id, merge_sha,
               merge_config(project).after)
    actual_min = (run.clock() - started) / 60
    ledger(conn, run_id, task_id, "merge",
           f"MERGED to main (branch {branch} deleted). "
           f"Verify: {'passed' if verify else 'n/a'}.\n"
           f"actual: {actual_min:.1f} min · estimate: {budget_min} min · "
           f"rounds: {rnd}", provider)
    print(f"[holo2] merged: {task}")
    return merge_sha


AFTER_TAIL_LINES = 20


def _run_after(project, conn, run_id, provider, task_id, merge_sha, commands):
    for cmd in commands:
        done = subprocess.run(cmd, shell=True, cwd=project.path,
                              capture_output=True, text=True)
        print(f"[holo2] after: {cmd} -> exit {done.returncode}")
        if done.returncode == 0:
            continue
        tail = "\n".join((done.stdout + done.stderr).splitlines()
                         [-AFTER_TAIL_LINES:])
        why = (f"[merge] after command failed with exit {done.returncode}:"
               f" {cmd}\n{tail}")
        if conn is not None and run_id is not None:
            if getattr(provider, "native", False) is True:
                record_landed_merge(conn, run_id, merge_sha)
            ticket_id = store.read.run_snapshot(conn, run_id).ticketId
            if not block_ticket(conn, ticket_id, provider, why):
                print(f"[holo2] {task_id} could not be moved to"
                      " blocked_on_operator; parking the run anyway")
            store.park(conn, run_id, "blocked_on_operator", why)
        print(f"[holo2] parked after merge {merge_sha[:12]}: {why}")
        ledger(conn, run_id, task_id, "note",
               f"MERGED to main at {merge_sha}, then {why}\nThe merge stands;"
               " the run waits in blocked_on_operator.", provider)
        raise MergeParked(f"merged at {merge_sha[:12]}; after command failed:"
                          f" {cmd}")
