import contextlib
import contextvars
import json
import os
import sqlite3
import subprocess
import tempfile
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


LANDED_MERGES_DIR = "landed-merges"


def _landed_merges_dir(project):
    holo_dir = getattr(project, "holo_dir", None)
    return None if holo_dir is None else Path(holo_dir) / LANDED_MERGES_DIR


def save_landed_merge(project, run_id, merge_sha):
    directory = _landed_merges_dir(project)
    if (directory is None or run_id is None
            or not isinstance(merge_sha, str) or not merge_sha):
        return None
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{run_id}.json"
    fd, temporary = tempfile.mkstemp(
        prefix=f".{run_id}-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({"run_id": run_id, "merge_sha": merge_sha}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return target


def clear_landed_merge(project, run_id):
    directory = _landed_merges_dir(project)
    if directory is None or run_id is None:
        return
    with contextlib.suppress(FileNotFoundError):
        (directory / f"{run_id}.json").unlink()


def _read_landed_merge(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    run_id, merge_sha = data.get("run_id"), data.get("merge_sha")
    if (isinstance(run_id, bool) or not isinstance(run_id, int)
            or not isinstance(merge_sha, str) or not merge_sha):
        return None
    return run_id, merge_sha


def _recover_one_landed_merge(target, conn, project_id, provider, run_id,
                              merge_sha):
    from holophyte.board.projection import mirror_status, release_run
    from holophyte.revert.close import close_reverted

    row = conn.execute(
        "SELECT r.projectId, r.ticketId, r.phase, r.outcome, r.mergeSha,"
        " r.endedAt, t.status FROM runs r JOIN tickets t ON t.id = r.ticketId"
        " WHERE r.id = ?",
        (run_id,)).fetchone()
    if row is None:
        return True
    row_project, ticket_id, phase, outcome, existing_sha, ended_at, status = row
    if row_project != project_id:
        return False
    if ended_at is None and phase == "blocked_on_operator":
        if existing_sha is None:
            retry_locked(
                lambda: store.record_merge_landed(conn, run_id, merge_sha))
        return follow_ups.settle_linked(conn, run_id)
    if ended_at is not None:
        if outcome != "merged":
            return True
        settled = follow_ups.settle_linked(conn, run_id)
        if status != "merged":
            retry_locked(
                lambda: mirror_status(conn, ticket_id, "merged", provider))
        return settled
    retry_locked(
        lambda: release_run(conn, run_id, True, merge_sha=merge_sha))
    settled = follow_ups.settle_linked(conn, run_id)
    follow_ups.settle(target, conn, run_id)
    if status != "merged":
        retry_locked(
            lambda: mirror_status(conn, ticket_id, "merged", provider))
    close_reverted(conn, run_id, provider)
    return settled


def recover_landed_merges(target, conn, project_id, provider):
    directory = _landed_merges_dir(target)
    if directory is None or not directory.is_dir():
        return []
    recovered = []
    for path in sorted(directory.glob("*.json")):
        entry = _read_landed_merge(path)
        if entry is None:
            continue
        run_id, merge_sha = entry
        try:
            done = _recover_one_landed_merge(
                target, conn, project_id, provider, run_id, merge_sha)
        except sqlite3.OperationalError as err:
            if not is_locked_error(err):
                raise
            print(f"[holo2] landed merge recovery for run {run_id}"
                  f" deferred while store is locked: {err}")
            continue
        if done:
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
            recovered.append(run_id)
    return recovered


def record_landed_merge(conn, run_id, merge_sha, project=None, *,
                        raise_locked=False):
    note_landed_merge(run_id, merge_sha)
    if conn is None or run_id is None:
        return True
    try:
        retry_locked(
            lambda: store.record_merge_landed(conn, run_id, merge_sha))
    except sqlite3.OperationalError as err:
        if not is_locked_error(err):
            raise
        save_landed_merge(project, run_id, merge_sha)
        print(f"[holo2] landed merge {merge_sha[:12]} of run {run_id}"
              f" not recorded yet: {err}")
        if raise_locked:
            raise
        return False
    follow_ups.settle_linked(conn, run_id)
    return True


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
                record_landed_merge(conn, run_id, merge_sha, project=project)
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
