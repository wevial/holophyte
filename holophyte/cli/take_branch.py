import contextlib
import getpass
import os
import re
import sqlite3
import sys
import tempfile
from pathlib import Path

import store
import store.board
import store.read
from holophyte.board.provider import board_for
from holophyte.cli.operator import (
    _git,
    _operator_store,
    _origin_tip,
    _step,
    _StepFailed,
    _ticket_by_identifier,
    _undo,
)
from holophyte.loop.claim import claimed_run
from holophyte.loop.gates import InfraFailure
from holophyte.pr import github
from store import steer_notes

REFUSALS = (_StepFailed, InfraFailure, ValueError, store.RevisionMoved,
            store.ApproveRefused, sqlite3.Error)
GITHUB_ORIGIN = re.compile(r"(?:[\w+]+://)?(?:[^/@]+@)?[^/:@]*github\.com[:/]",
                           re.IGNORECASE)
HEAD_PULLS_QUERY = """
query($owner: String!, $name: String!, $branch: String!, $ref: String!) {
  repository(owner: $owner, name: $name) {
    ref(qualifiedName: $ref) {
      associatedPullRequests(states: OPEN, first: 1) { nodes { url } }
    }
    pullRequests(headRefName: $branch, states: OPEN, first: 100,
                 orderBy: {field: CREATED_AT, direction: DESC}) {
      nodes { url headRefOid }
    }
  }
}"""


def take_branch(target, identifier, branch, note):
    conn = _operator_store(target)
    try:
        ticket_id = _ticket_by_identifier(target, conn, identifier)
        try:
            project_id, title, revision = _waiting(conn, ticket_id,
                                                   board_for(target).team)
            own = claimed_run(target, {"id": identifier, "title": title,
                                       "budget_min": 0})
            _require_free(target.path, own)
            sha = _source_commit(target.path, branch)
            pull = _open_pull(target, branch, sha)
            if pull is not None:
                raise _StepFailed(f"{branch} is the head of the open pull"
                                  f" request {pull}")
            head = f"refs/heads/{branch}"
            if not _local_tip(target.path, head):
                _fetch(target.path, [head])
        except REFUSALS as refused:
            raise SystemExit(f"[holo2] {identifier}: {_reason(refused)};"
                             " nothing changed") from None
        text = (f"The work starts from branch {branch} at commit {sha}: its"
                " commits are already on your branch. Continue from them."
                f"\n\n{note.strip()}")

        def release():
            with store.transaction(conn):
                steer_notes.steer(conn, ticket_id, text, getpass.getuser(),
                                  hint=True)
                moved = store.board.move_ticket(conn, project_id, identifier,
                                                "ready", revision)
                status = store.read.ticket_by_id(conn, ticket_id).status
                if status not in ("ready", "blocked_on_deps"):
                    raise _StepFailed(f"the ticket is {status}, which no claim"
                                      " takes")
            return moved

        moved = _place(target.path, identifier, own, sha, release)
        print(f"[holo2] {identifier} takes {branch} at {sha[:12]}: {own.branch}"
              f" is checked out there in {own.wt}; moved {identifier} to ready"
              f" (revision {moved}); {branch} is kept as it was")
    finally:
        conn.close()


def _reason(refused):
    return "; ".join(map(str, getattr(refused, "problems", (refused,))))


def _waiting(conn, ticket_id, board_team):
    (team, project_id, title, revision, column, status, live, last, phase, ended,
     outcome, resume) = conn.execute(
        "SELECT p.linearTeamId, t.projectId, t.title, t.revision,"
        " t.boardColumn, t.status, t.activeRunId, t.lastRunId,"
        " r.phase, r.endedAt, r.outcome, r.resumePhase"
        " FROM tickets t JOIN projects p ON p.id = t.projectId"
        " LEFT JOIN runs r ON r.id = COALESCE(t.activeRunId, t.lastRunId)"
        " WHERE t.id = ?", (ticket_id,)).fetchone()
    if team != board_team:
        raise _StepFailed(f"the ticket is on team {team}, and the configured"
                          f" board claims from team {board_team}")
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


def _open_pull(target, branch, sha):
    origin = github._origin_pull(target)
    if origin is None:
        url = github.origin_url(target)
        if url and GITHUB_ORIGIN.match(url):
            raise InfraFailure("cannot read the GitHub repository off origin's"
                               " URL")
        return None
    data = github.graphql(target, origin, HEAD_PULLS_QUERY, {
        "owner": origin.owner, "name": origin.name, "branch": branch,
        "ref": f"refs/heads/{branch}"})
    try:
        repository = data["repository"]
        head = repository["ref"]
        pulls = head["associatedPullRequests"]["nodes"] if head else []
        pulls = pulls + [pull for pull in repository["pullRequests"]["nodes"]
                         if pull["headRefOid"] == sha]
        return pulls[0]["url"] if pulls else None
    except (KeyError, TypeError):
        raise InfraFailure(f"GitHub answered the open pull requests of {branch}"
                           " unreadably") from None


def _answer(repo, *args, env):
    done = _git(repo, *args, env=env)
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
    with _scratch_objects(repo) as scratch:
        if _has_origin(repo):
            remote = _origin_tip(repo, "origin", head)
            if sha and remote and sha != remote:
                raise _StepFailed(f"{branch} is at {sha[:12]} in the checkout"
                                  f" and at {remote[:12]} on origin")
            main = _origin_tip(repo, "origin", "refs/heads/main")
            mains += [main] if main else []
            _fetch(repo, [name for name, tip in (
                (head, remote), ("refs/heads/main", main)) if tip], scratch)
            sha = sha or remote
        if not sha:
            raise _StepFailed(f"there is no branch {branch} in the checkout or"
                              " on origin")
        if not _answer(repo, "merge-base", sha, mains[0], env=scratch):
            raise _StepFailed(f"{branch} at {sha[:12]} shares no history with"
                              " main")
        if any(_answer(repo, "merge-base", "--is-ancestor", sha, main,
                       env=scratch) for main in mains):
            raise _StepFailed(f"{branch} at {sha[:12]} holds no commit beyond"
                              " main")
    _require_committed(repo, branch)
    return sha


@contextlib.contextmanager
def _scratch_objects(repo):
    objects = _git(repo, "rev-parse", "--path-format=absolute", "--git-path",
                   "objects").stdout.strip()
    with tempfile.TemporaryDirectory() as scratch:
        info = Path(scratch, "info")
        info.mkdir()
        (info / "alternates").write_text(f"{objects}\n")
        yield {"GIT_OBJECT_DIRECTORY": scratch}


def _fetch(repo, heads, env=None):
    if not heads:
        return
    # An empty refmap, so no remote-tracking ref moves before the last check passes.
    done = _git(repo, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head",
                "--no-auto-maintenance", "--no-recurse-submodules", "--refmap=",
                "origin", *heads, env=env)
    if done.returncode != 0:
        raise _StepFailed(f"git fetch of origin failed: {done.stderr.strip()}")


def _require_committed(repo, branch):
    listed = _git(repo, "worktree", "list", "--porcelain").stdout
    for first, *state in map(str.splitlines, listed.strip().split("\n\n")):
        worktree = Path(first.removeprefix("worktree "))
        if f"branch refs/heads/{branch}" not in state or not worktree.is_dir():
            continue
        if _uncommitted(worktree):
            raise _StepFailed(f"the worktree {worktree} holds uncommitted"
                              f" changes on {branch}")


def _uncommitted(worktree):
    status = _git(worktree, "--no-optional-locks", "status", "--porcelain",
                  "--untracked-files=normal", "--ignore-submodules=none")
    staged = _git(worktree, "ls-files", "--stage", "-z")
    for name, done in (("status", status), ("ls-files", staged)):
        if done.returncode != 0:
            raise _StepFailed(f"git {name} failed in {worktree}:"
                              f" {done.stderr.strip()}")
    submodules = (worktree / entry.partition("\t")[2]
                  for entry in staged.stdout.split("\0")
                  if entry.startswith("160000 "))
    return bool(status.stdout.strip()) or any(
        _uncommitted(path) for path in submodules if (path / ".git").exists())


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
