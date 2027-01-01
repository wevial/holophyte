import contextlib
import getpass
import os
import re
import shutil
import sqlite3
import subprocess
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
    _Rehearsed,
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
ORIGIN_URL = re.compile(
    r"(?:[\w+]+://(?:[^/@]*@)?(?P<host>[^/:@]+)(?::\d+)?/"
    r"|(?:[^/:@]+@)?(?P<scp_host>[^/:@]+):)(?P<path>.*)")
HEAD_PULLS_QUERY = """
query($owner: String!, $name: String!, $ref: String!) {
  repository(owner: $owner, name: $name) {
    ref(qualifiedName: $ref) {
      associatedPullRequests(states: OPEN, first: 1) { nodes { url } }
    }
  }
}"""
GH_TOKENS = (*github.TOKEN_VARS, "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
SKIP_WORKTREE = ("S", "s")
NO_SHORTCUTS = ("-c", "core.sparseCheckout=true", "-c", "core.splitIndex=false",
                "-c", "sparse.expectFilesOutsideOfPatterns=false",
                "-c", "core.fsmonitor=false")


def take_branch(target, identifier, branch, note):
    conn = _operator_store(target)
    try:
        ticket_id = _ticket_by_identifier(target, conn, identifier)

        def release(rehearsed=False):
            with store.transaction(conn):
                steer_notes.steer(conn, ticket_id, text, getpass.getuser(),
                                  hint=True)
                moved = store.board.move_ticket(conn, project_id, identifier,
                                                "ready", revision)
                status = store.read.ticket_by_id(conn, ticket_id).status
                if status not in ("ready", "blocked_on_deps"):
                    raise _StepFailed(f"the ticket is {status}, which no claim"
                                      " takes")
                if rehearsed:
                    raise _Rehearsed
            return moved

        try:
            project_id, title, revision = _waiting(conn, ticket_id,
                                                   board_for(target).team)
            own = claimed_run(target, {"id": identifier, "title": title,
                                       "budget_min": 0})
            _require_free(target.path, own)
            sha = _source_commit(target.path, branch)
            pull = _open_pull(target, branch)
            if pull is not None:
                raise _StepFailed(f"{branch} is the head of the open pull"
                                  f" request {pull}")
            text = (f"The work starts from branch {branch} at commit {sha}: its"
                    " commits are already on your branch. Continue from them."
                    f"\n\n{note.strip()}")
            head = f"refs/heads/{branch}"
            fetched = not _local_tip(target.path, head)
            if fetched:
                with contextlib.suppress(_Rehearsed):
                    release(rehearsed=True)
                _fetch(target.path, [head])
        except REFUSALS as refused:
            raise SystemExit(f"[holo2] {identifier}: {_reason(refused)};"
                             " nothing changed") from None
        undone = ("the branch, the worktree and the note are undone; the commits"
                  " fetched from origin stay, on no branch"
                  if fetched else "nothing changed")
        moved = _place(target.path, identifier, own, sha, release, undone)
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


def _open_pull(target, branch):
    origin = _github_origin(target)
    if origin is None:
        return None
    data = github.graphql(target, origin, HEAD_PULLS_QUERY, {
        "owner": origin.owner, "name": origin.name,
        "ref": f"refs/heads/{branch}"})
    try:
        head = data["repository"]["ref"]
        pulls = head["associatedPullRequests"]["nodes"] if head else []
        return pulls[0]["url"] if pulls else None
    except (KeyError, TypeError):
        raise InfraFailure(f"GitHub answered the open pull requests of {branch}"
                           " unreadably") from None


def _github_origin(target):
    url = ORIGIN_URL.match(github.origin_url(target) or "")
    if url is None:
        return None
    host = (url["host"] or url["scp_host"]).lower()
    host = "github.com" if host == "ssh.github.com" else host
    if not _is_github(target, host):
        if "github" in host:
            raise InfraFailure(f"cannot tell whether origin's host {host} is"
                               " GitHub: set GH_HOST to it or log `gh` in to it")
        return None
    owner, _, name = url["path"].strip("/").removesuffix(".git").partition("/")
    if not owner or not name or "/" in name:
        raise InfraFailure("cannot read the GitHub repository off origin's URL")
    return github.PullRequest(host=host, owner=owner, name=name, number=0, url="")


def _is_github(target, host):
    if host in ("github.com", os.environ.get("GH_HOST", "").strip().lower()) \
            or host.endswith(".ghe.com"):
        return True
    if shutil.which(github.GH) is None:
        return False
    logins_only = {key: value for key, value in os.environ.items()
                   if key not in GH_TOKENS}
    try:
        return subprocess.run(
            [github.GH, "auth", "token", "--hostname", host], cwd=target.path,
            env=logins_only, stdin=subprocess.DEVNULL, capture_output=True,
            timeout=github.PR_TIMEOUT).returncode == 0
    except subprocess.TimeoutExpired:
        raise InfraFailure(f"{github.GH} auth token did not answer in"
                           f" {github.PR_TIMEOUT}s") from None


def _answer(repo, *args, env):
    done = _git(repo, *args, env=env)
    if done.returncode not in (0, 1):
        raise _StepFailed(f"git failed in {repo}: {done.stderr.strip()}")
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
    status = _read(worktree, "--no-optional-locks", "status", "--porcelain",
                   "--untracked-files=normal", "--ignore-submodules=none")
    rows = _read(worktree, "ls-files", "-v", "--stage", "-z").split("\0")[:-1]
    tracked = [(row[0], row[2:8], worktree / row.partition("\t")[2])
               for row in rows]
    return bool(status.strip()) or _hidden_change(worktree, tracked) or any(
        _uncommitted(path) for _, mode, path in tracked
        if mode == "160000" and (path / ".git").exists())


def _hidden_change(worktree, tracked):
    hidden = [(tag, path) for tag, _, path in tracked
              if tag.islower() or tag in SKIP_WORKTREE]
    if not hidden:
        return False
    sparse = _git(worktree, "config", "--type=bool", "core.sparseCheckout")
    if sparse.stdout.strip() != "true" and any(
            tag in SKIP_WORKTREE and not os.path.lexists(path)
            for tag, path in hidden):
        return True
    index = _read(worktree, "rev-parse", "--path-format=absolute", "--git-path",
                  "index").strip()
    with tempfile.TemporaryDirectory() as scratch:
        return not _answer(worktree, *NO_SHORTCUTS, "update-index",
                           "--really-refresh",
                           env={"GIT_INDEX_FILE": shutil.copy2(index, scratch)})


def _read(worktree, *args):
    done = _git(worktree, *args)
    if done.returncode != 0:
        raise _StepFailed(f"git failed in {worktree}: {done.stderr.strip()}")
    return done.stdout


def _place(repo, identifier, own, sha, release, undone):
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
                " need a human" if stuck else undone)
        if isinstance(failed, REFUSALS):
            raise SystemExit(f"[holo2] {identifier}: {_reason(failed)};"
                             f" {left}") from None
        if stuck:
            print(f"[holo2] {identifier}: {left}", file=sys.stderr)
        raise
