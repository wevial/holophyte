import dataclasses
import getpass
import os
import sqlite3
import sys
from pathlib import Path

import store
import store.board
import store.read
from holophyte.babysit.thread_text import COMMENT_HEADER
from holophyte.board.provider import board_for
from holophyte.cli.operator import (
    _git,
    _operator_store,
    _origin_tip,
    _step,
    _StepFailed,
    _undo,
)
from holophyte.loop.claim import claimed_run
from holophyte.loop.gates import InfraFailure
from holophyte.pr.github import comment_on_pull, open_pull_request, rest
from holophyte.pr.pr_status import parse_pr_url
from store import steer_notes

REFUSALS = (_StepFailed, InfraFailure, ValueError, store.RevisionMoved,
            store.ApproveRefused, sqlite3.Error)


def take_branch(target, identifier, branch, note, close_pr):
    conn = _operator_store(target)
    try:
        ticket_id = _ticket(target, conn, identifier)
        try:
            project_id, title, revision = _waiting(conn, ticket_id)
            own = claimed_run(target, {"id": identifier, "title": title,
                                       "budget_min": 0})
            own = dataclasses.replace(own, wt=own.wt.absolute())
            _require_free(target.path, own)
            sha = _source_commit(target.path, branch)
            pull = _replaced_pull(target, branch, sha, close_pr)
        except REFUSALS as refused:
            raise SystemExit(f"[holo2] {identifier}: {_reason(refused)};"
                             " nothing changed") from None
        text = (f"The work starts from branch {branch} at commit {sha}: its"
                " commits are already on your branch. Continue from them."
                f"\n\n{note.strip()}")

        def release():
            with store.transaction(conn):
                steered = steer_notes.steer(conn, ticket_id, text,
                                            getpass.getuser(), hint=True)
                moved = store.board.move_ticket(conn, project_id, identifier,
                                                "ready", revision)
                status = store.read.ticket_by_id(conn, ticket_id).status
                if status not in ("ready", "blocked_on_deps"):
                    raise _StepFailed(f"the ticket is {status}, which no claim"
                                      " takes")
            return moved, steered.intervention_id

        moved, recorded = _place(target.path, identifier, own, sha, release)
        print(f"[holo2] {identifier} takes {branch} at {sha[:12]}: {own.branch}"
              f" is checked out there in {own.wt}; moved {identifier} to ready"
              f" (revision {moved}); {branch} is kept as it was")
        if pull is not None:
            _close_pull(target, identifier, pull, recorded)
    finally:
        conn.close()


def _ticket(target, conn, identifier):
    team = board_for(target).team
    own = conn.execute(
        "SELECT t.id FROM tickets t JOIN projects p ON p.id = t.projectId"
        " WHERE t.linearIdentifier = ? AND p.linearTeamId = ?",
        (identifier, team)).fetchone()
    if own is None:
        raise SystemExit(f"[holo2] {identifier}: no such ticket on the"
                         f" configured board {team} in {target.store_path};"
                         " nothing changed")
    return own[0]


def _reason(refused):
    return "; ".join(map(str, getattr(refused, "problems", (refused,))))


def _waiting(conn, ticket_id):
    (project_id, title, revision, column, status, live, last, phase, ended,
     outcome, resume) = conn.execute(
        "SELECT t.projectId, t.title, t.revision, t.boardColumn, t.status,"
        " t.activeRunId, t.lastRunId, r.phase, r.endedAt, r.outcome,"
        " r.resumePhase"
        " FROM tickets t"
        " LEFT JOIN runs r ON r.id = COALESCE(t.activeRunId, t.lastRunId)"
        " WHERE t.id = ?", (ticket_id,)).fetchone()
    if live is not None:
        raise _StepFailed(f"run {live} is live in {phase}")
    if last is not None and (ended is None or outcome == "paused"
                             or status == "blocked_on_operator"):
        raise _StepFailed(f"run {last} is parked ({phase})")
    if resume in steer_notes.GATE_PHASES:
        raise _StepFailed(f"the next run resumes run {last}'s candidate at"
                          f" {resume}")
    if column != "backlog" or status in steer_notes.SEALED:
        raise _StepFailed(f"the ticket is {status} in column {column}, not"
                          " waiting in backlog")
    return project_id, title, revision


def _answer(repo, *args):
    done = _git(repo, *args)
    if done.returncode not in (0, 1):
        raise _StepFailed(f"git {args[0]} failed: {done.stderr.strip()}")
    return done.returncode == 0


def _local_tip(repo, head):
    return _git(repo, "show-ref", "--verify", "--hash", head).stdout.strip()


def _has_origin(repo):
    return "origin" in _git(repo, "remote").stdout.splitlines()


def _require_free(repo, own):
    head = f"refs/heads/{own.branch}"
    if _local_tip(repo, head):
        raise _StepFailed(f"its own branch {own.branch} already exists")
    if os.path.lexists(own.wt):
        raise _StepFailed(f"its worktree path {own.wt} already exists")
    if _has_origin(repo) and _origin_tip(repo, "origin", head):
        raise _StepFailed(f"its own branch {own.branch} already exists on"
                          " origin")


def _source_commit(repo, branch):
    head = f"refs/heads/{branch}"
    sha, mains = _local_tip(repo, head), ["refs/heads/main"]
    if _has_origin(repo):
        remote = _origin_tip(repo, "origin", head)
        if sha and remote and sha != remote:
            raise _StepFailed(f"{branch} is at {sha[:12]} in the checkout and"
                              f" at {remote[:12]} on origin")
        main = _origin_tip(repo, "origin", "refs/heads/main")
        mains += [main] if main else []
        _fetch(repo, [name for name, tip in ((head, remote),
                                             ("refs/heads/main", main)) if tip])
        sha = sha or remote
    if not sha:
        raise _StepFailed(f"there is no branch {branch} in the checkout or on"
                          " origin")
    if not _answer(repo, "merge-base", sha, mains[0]):
        raise _StepFailed(f"{branch} at {sha[:12]} shares no history with main")
    if any(_answer(repo, "merge-base", "--is-ancestor", sha, main)
           for main in mains):
        raise _StepFailed(f"{branch} at {sha[:12]} holds no commit beyond main")
    _require_committed(repo, branch)
    return sha


def _fetch(repo, heads):
    if not heads:
        return
    # An empty refmap, so no remote-tracking ref moves before the last check passes.
    done = _git(repo, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head",
                "--no-recurse-submodules", "--refmap=", "origin", *heads)
    if done.returncode != 0:
        raise _StepFailed(f"git fetch of origin failed: {done.stderr.strip()}")


def _replaced_pull(target, branch, sha, close_pr):
    url = open_pull_request(target, branch)
    if url is None:
        return None
    if not close_pr:
        raise _StepFailed(f"{branch} is the head of the open pull request"
                          f" {url}; --close-pr closes it once the ticket has"
                          " the branch")
    pull = parse_pr_url(url)
    answer = rest(target, pull, "GET", f"repos/{pull.repo}/pulls/{pull.number}")
    head, base = answer.get("head") or {}, answer.get("base") or {}
    source, own = ((end.get("repo") or {}).get("full_name")
                   for end in (head, base))
    if source is None or source != own:
        raise _StepFailed(f"the open pull request {url} comes from {branch} in"
                          f" {source or 'a repository that is gone'}, not in"
                          f" {own or pull.repo}")
    if head.get("sha") != sha:
        raise _StepFailed(f"the open pull request {url} is at"
                          f" {str(head.get('sha'))[:12]}, and {branch} is at"
                          f" {sha[:12]}")
    return pull


def _close_pull(target, identifier, pull, recorded):
    body = (f"{COMMENT_HEADER.format(model='holophyte')}\n\n{identifier}"
            " replaces this pull request: the work continues from its commits"
            " on that ticket's own branch.")
    step = "comment"
    try:
        comment_on_pull(target, pull, body)
        step = "close"
        rest(target, pull, "PATCH", f"repos/{pull.repo}/pulls/{pull.number}",
             {"state": "closed"})
    except InfraFailure as refused:
        left_open = SystemExit(
            f"[holo2] {identifier}: the {step} of {pull.url} failed, so it is"
            f" left open: {refused}; {identifier} keeps the branch and stays"
            " ready, so close the pull request by hand")
        left_open.recorded = recorded
        raise left_open from None
    print(f"[holo2] {identifier}: commented on {pull.url} and closed it")


def _require_committed(repo, branch):
    listed = _git(repo, "worktree", "list", "--porcelain").stdout
    for first, *state in map(str.splitlines, listed.strip().split("\n\n")):
        worktree = Path(first.removeprefix("worktree "))
        if f"branch refs/heads/{branch}" not in state or not worktree.is_dir():
            continue
        status = _git(worktree, "status", "--porcelain",
                      "--untracked-files=normal", "--ignore-submodules=none")
        if status.returncode != 0:
            raise _StepFailed(f"git status failed in {worktree}:"
                              f" {status.stderr.strip()}")
        if status.stdout.strip():
            raise _StepFailed(f"the worktree {worktree} holds uncommitted"
                              f" changes on {branch}")


def _place(repo, identifier, own, sha, release):
    head, undo = f"refs/heads/{own.branch}", []
    try:
        _step(undo, repo, ["update-ref", head, sha, ""],
              ["update-ref", "-d", head, sha])
        _step(undo, repo, ["worktree", "add", "--quiet", str(own.wt),
                           own.branch],
              ["worktree", "remove", "--force", "--force", str(own.wt)])
        return release()
    except BaseException as failed:
        stuck = _undo(undo)
        left = (f"undoing it stopped at {stuck}, so {own.branch} and {own.wt}"
                " need a human" if stuck else "nothing changed")
        if isinstance(failed, REFUSALS):
            raise SystemExit(f"[holo2] {identifier}: {_reason(failed)};"
                             f" {left}") from None
        if stuck:
            print(f"[holo2] {identifier}: {left}", file=sys.stderr)
        raise
