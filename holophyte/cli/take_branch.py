import contextlib
import dataclasses
import functools
import getpass
import http.client
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

import store
import store.board
import store.read
from holophyte.board.provider import board_for
from holophyte.cli.operator import (
    NO_HOOKS,
    _git,
    _origin_tip,
    _step,
    _StepFailed,
    _ticket_by_identifier,
    _undo,
)
from holophyte.config.project import adopt_legacy_state, pending_adoption
from holophyte.loop.claim import claimed_run
from holophyte.loop.gates import InfraFailure
from holophyte.loop.runs import open_store
from holophyte.pr import github
from store import steer_notes

REFUSALS = (_StepFailed, InfraFailure, ValueError, store.RevisionMoved,
            store.ApproveRefused, sqlite3.Error, OSError)
SCP_ADDRESS = re.compile(
    r"^(?!\w[\w.+-]*:(?://|:))"
    r"\[?(?P<login>[^/:\[\]]*@)?\[?(?P<host>[^/:@\[\]]+(?::\d+(?=\]))?)\]?:/?"
    r"(?P<path>.*)")
REMOTE_ADDRESS = re.compile(
    r"(?P<scheme>[\w.+-]+)://(?:(?P<user>[^/]*)@)?(?P<host>[^/:@]+)"
    r"(?::(?P<port>\d*))?/(?P<path>.*)")
HEAD_PULLS_QUERY = """
query($owner: String!, $name: String!, $ref: String!) {
  repository(owner: $owner, name: $name) {
    ref(qualifiedName: $ref) {
      associatedPullRequests(states: OPEN, first: 1) { nodes { url } }
    }
  }
}"""
ENTERPRISE_TOKENS = ("GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
OTHER_FORGES = ("gitlab.com", "bitbucket.org", "codeberg.org", "git.sr.ht")
FORGE_SCHEMES = ("ssh", "git+ssh", "ssh+git", "https", "http", "git")
NO_SUCH_API = (404, 410)
REBASED_HEADS = ("rebase-merge/head-name", "rebase-merge/update-refs",
                 "rebase-apply/head-name")
SKIP_WORKTREE = ("S", "s")
SUBMODULE = "160000"
PATHS = "surrogateescape"


def take_branch(target, identifier, branch, note):
    with _preflight_store(target) as (conn, rehearsing):
        team = board_for(target).team
        ticket_id = _ticket(target, conn, identifier, team)
        try:
            project_id, title, revision = _waiting(conn, ticket_id, team)
            ready = functools.partial(_ready, ticket_id, project_id, identifier,
                                      revision)

            def release(text, keep):
                moved = ready(conn, text, keep)
                if rehearsing:
                    with contextlib.closing(open_store(target)) as migrated:
                        moved = ready(migrated, text, lambda: None)
                return moved

            own = claimed_run(target, {"id": identifier, "title": title,
                                       "budget_min": 0})
            own = dataclasses.replace(own, wt=own.wt.absolute())
            _require_free(target.path, own)
            with _scratch_objects(target.path) as scratch:
                sha, start = _source_commit(target.path, branch, scratch)
                pull = _open_pull(target, branch)
                if pull is not None:
                    raise _StepFailed(f"{branch} is the head of the open pull"
                                      f" request {pull}")
                text = (f"The work starts from branch {branch} at commit {sha}:"
                        " its commits are already on your branch. Continue from"
                        f" them.\n\n{note.strip()}")
                moved, recorded = _place(target.path, identifier, own, sha, start,
                                         scratch,
                                         lambda keep: release(text, keep))
        except REFUSALS as refused:
            raise SystemExit(f"[holo2] {identifier}: {_reason(refused)};"
                             " nothing changed") from None
        print(f"[holo2] {identifier} takes {branch} at {sha[:12]}: {own.branch}"
              f" is checked out there in {own.wt}; moved {identifier} to ready"
              f" (revision {moved}); {branch} is kept as it was")
    _adopt(target, identifier)
    return recorded


@contextlib.contextmanager
def _preflight_store(target):
    path = target.store_path
    if not path.exists():
        raise SystemExit(f"[holo2] no store at {path}")
    with tempfile.TemporaryDirectory(prefix="holophyte-take-") as scratch:
        try:
            conn, rehearsing = store.open(str(path), migrate=False), False
        except store.SchemaOlder:
            copy = Path(scratch, "store.db")
            with contextlib.closing(sqlite3.connect(path)) as older, \
                    contextlib.closing(sqlite3.connect(copy)) as held:
                older.backup(held)
            conn, rehearsing = store.open(str(copy)), True
        with contextlib.closing(conn):
            yield conn, rehearsing


def _ready(ticket_id, project_id, identifier, revision, conn, text, keep):
    with store.transaction(conn):
        steered = steer_notes.steer(conn, ticket_id, text, getpass.getuser(),
                                    hint=True)
        moved = store.board.move_ticket(conn, project_id, identifier, "ready",
                                        revision)
        status = store.read.ticket_by_id(conn, ticket_id).status
        if status not in ("ready", "blocked_on_deps"):
            raise _StepFailed(f"the ticket is {status}, which no claim takes")
        keep()
    return moved, steered.intervention_id


def _adopt(target, identifier):
    moves = []
    try:
        _, moves = pending_adoption(target.path, target.holo_dir)
        adopt_legacy_state(target.path, target.holo_dir)
    except (OSError, SystemExit) as failed:
        print(f"[holo2] {identifier}: the take is done, but adopting the older"
              f" state layout into {target.holo_dir} failed: {failed}; fix that"
              " before the next factory command,"
              f" {_rest_of_adoption(target.holo_dir, moves)}", file=sys.stderr)


def _rest_of_adoption(destination, moves):
    left = [(source, destination / name) for source, name in moves
            if os.path.lexists(source)]
    started = any(os.path.lexists(destination / name) for _, name in moves)
    if not left or not started:
        return "which adopts what is left"
    return ("and before it finish the move, which stopped partway, by hand with: "
            + " && ".join(shlex.join(["mv", "-f", str(source.absolute()),
                                      str(landing.absolute())])
                          for source, landing in left))


def _ticket(target, conn, identifier, board_team):
    own = conn.execute(
        "SELECT t.id FROM tickets t JOIN projects p ON p.id = t.projectId"
        " WHERE t.linearIdentifier = ? AND p.linearTeamId = ?",
        (identifier, board_team)).fetchall()
    return own[0][0] if len(own) == 1 \
        else _ticket_by_identifier(target, conn, identifier)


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
    asked = dict.fromkeys(
        (address, head) for remote, head in _published(target.path, branch)
        for address in _addresses(target.path, remote))
    for address, head in asked:
        repository = _github_repository(target, address)
        pull = repository and _pull_headed_by(target, repository, head)
        if pull:
            return pull
    return None


def _published(repo, branch):
    head = f"refs/heads/{branch}"
    yield "origin", head
    for remote in _git(repo, "remote").stdout.splitlines():
        if _local_tip(repo, f"refs/remotes/{remote}/{branch}"):
            yield remote, head
    pushed = _git(repo, "for-each-ref",
                  "--format=%(push:remotename)%0a%(push:remoteref)", head)
    remote, ref = (pushed.stdout.splitlines() + ["", ""])[:2]
    if remote not in ("", "."):
        yield remote, ref or head
    remote, ref = (_git(repo, "config", f"branch.{branch}.{key}").stdout.strip()
                   for key in ("remote", "merge"))
    if ref and remote not in ("", ".") \
            and (remote, ref) != ("origin", "refs/heads/main"):
        yield remote, ref


def _addresses(repo, remote):
    return [address for which in ((), ("--push", "--all"))
            for address in _git(repo, "remote", "get-url", *which, remote
                                ).stdout.splitlines()] \
        or _git(repo, "ls-remote", "--get-url", "--", remote).stdout.splitlines()


def _pull_headed_by(target, repository, head):
    variables = {"owner": repository.owner, "name": repository.name,
                 "ref": head}
    ask = github.graphql if shutil.which(github.GH) else _graphql_with_token
    data = ask(target, repository, HEAD_PULLS_QUERY, variables)
    try:
        ref = data["repository"]["ref"]
        pulls = ref["associatedPullRequests"]["nodes"] if ref else []
        return pulls[0]["url"] if pulls else None
    except (KeyError, TypeError):
        raise InfraFailure(f"GitHub answered the open pull requests of {head}"
                           " unreadably") from None


def _graphql_with_token(_target, repository, query, variables):
    host = repository.host
    names = github.TOKEN_VARS if _is_github_cloud(host) else ENTERPRISE_TOKENS
    token = next(filter(None, (os.environ.get(name, "").strip()
                               for name in names)), None)
    if token is None:
        raise InfraFailure(f"cannot read the pull requests on {host}: no"
                           f" {github.GH!r} on PATH and no {' or '.join(names)}"
                           " in the environment")
    answer = github._call_with_api(
        host, "POST", "graphql", {"query": query, "variables": variables}, token,
        github.JSON)
    if not isinstance(answer, dict) or answer.get("errors"):
        raise InfraFailure(f"GitHub GraphQL refused: {github._short(answer)}")
    return answer.get("data")


def _github_repository(target, address):
    url = REMOTE_ADDRESS.match(
        SCP_ADDRESS.sub(r"ssh://\g<login>\g<host>/\g<path>", address))
    if url is None or url["scheme"] not in FORGE_SCHEMES:
        return None
    owner, _, name = url["path"].strip("/").removesuffix(".git").partition("/")
    readable = owner and name and "/" not in name
    for named in _hosts(target, url):
        host = named.lower().rstrip(".")
        host = "github.com" if host == "ssh.github.com" else host
        if _is_github(target, host):
            break
    else:
        if readable:
            _require_other_forge(url, host)
        return None
    if not readable:
        raise InfraFailure("cannot read the GitHub repository off a remote's URL")
    return github.PullRequest(host=host, owner=owner, name=name, number=0, url="")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


def _require_other_forge(url, host):
    if host.endswith(tuple(f".{forge}" for forge in OTHER_FORGES)) \
            or host in OTHER_FORGES:
        return
    web = url["scheme"] in ("http", "https")
    root = f"{url['scheme']}://{host}" if web else f"https://{host}"
    port = f":{url['port']}" if web and url["port"] else ""
    other = False
    try:
        urllib.request.build_opener(_NoRedirect).open(
            f"{root}{port}/api/v3/meta", timeout=github.PR_TIMEOUT).close()
    except urllib.error.HTTPError as answer:
        other = answer.code in NO_SUCH_API and not any(
            name.lower().startswith("x-github-") for name in answer.headers)
        answer.close()
    except (OSError, ValueError, http.client.HTTPException):
        pass
    if not other:
        raise InfraFailure(f"cannot rule out that {host} is a GitHub Enterprise"
                           " Server, so its pull requests are unread: log `gh` in"
                           " to it or set GH_HOST to it")


def _hosts(target, url):
    yield url["host"]
    if "ssh" in url["scheme"]:
        yield _ssh_hostname(target, url)


def _ssh_hostname(target, url):
    login = f"{url['user']}@" if url["user"] else ""
    asked = ["-G", *(["-p", url["port"]] if url["port"] else []),
             f"{login}{url['host']}"]
    command = os.environ.get("GIT_SSH_COMMAND") or _git(
        target.path, "config", "core.sshCommand").stdout.strip()
    argv = ["sh", "-c", f'{command} "$@"', command, *asked] if command \
        else [os.environ.get("GIT_SSH") or "ssh", *asked]
    try:
        answer = subprocess.run(argv, cwd=target.path, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, errors="replace",
                                timeout=github.PR_TIMEOUT)
        named = re.search(r"^hostname (\S+)$", answer.stdout, re.MULTILINE)
    except (OSError, subprocess.TimeoutExpired):
        named = None
    if named is None or answer.returncode != 0:
        raise InfraFailure(f"cannot tell whether the SSH host {url['host']}"
                           " is GitHub: `ssh -G` did not name its HostName")
    return named[1]


def _is_github_cloud(host):
    return host == "github.com" or host.endswith(".ghe.com")


def _is_github(target, host):
    if _is_github_cloud(host) \
            or host == os.environ.get("GH_HOST", "").strip().lower():
        return True
    if shutil.which(github.GH) is None:
        return False
    logins_only = {key: value for key, value in os.environ.items()
                   if key not in (*github.TOKEN_VARS, *ENTERPRISE_TOKENS)}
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
    if not _has_origin(repo):
        return
    fetched = _git(repo, "remote", "get-url", "origin").stdout.splitlines()
    pushed = _git(repo, "remote", "get-url", "--push", "--all", "origin"
                  ).stdout.splitlines()
    for remote, label in [("origin", "origin"), *(
            (url, "origin's push URL") for url in pushed if url not in fetched)]:
        if _origin_tip(repo, remote, head, label):
            raise _StepFailed(f"its own branch {own.branch} already exists on"
                              f" {label}")


def _source_commit(repo, branch, scratch):
    head = f"refs/heads/{branch}"
    local, mains = _local_tip(repo, head), ["refs/heads/main"]
    sha = local
    if _has_origin(repo):
        remote = _origin_tip(repo, "origin", head)
        if local and remote and local != remote:
            raise _StepFailed(f"{branch} is at {local[:12]} in the checkout"
                              f" and at {remote[:12]} on origin")
        main = _origin_tip(repo, "origin", "refs/heads/main")
        mains += [main] if main else []
        _fetch(repo, [name for name, tip in (
            (head, remote), ("refs/heads/main", main)) if tip], scratch)
        sha = local or remote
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
    return sha, local or _local_tip(repo, mains[0])


@contextlib.contextmanager
def _scratch_objects(repo):
    objects = _git(repo, "rev-parse", "--path-format=absolute", "--git-path",
                   "objects").stdout.strip()
    with tempfile.TemporaryDirectory(prefix="tmp_objdir-take-",
                                     dir=objects,
                                     ignore_cleanup_errors=True) as scratch:
        info = Path(scratch, "info")
        info.mkdir()
        (info / "alternates").write_text(f"{objects}\n")
        yield {"GIT_OBJECT_DIRECTORY": scratch}


def _fetch(repo, heads, scratch):
    if not heads:
        return
    # An empty refmap, so no remote-tracking ref names a commit only scratch holds.
    done = _git(repo, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head",
                "--no-auto-maintenance", "--no-recurse-submodules", "--refmap=",
                "origin", *heads, env=scratch)
    if done.returncode != 0:
        raise _StepFailed(f"git fetch of origin failed: {done.stderr.strip()}")


def _require_committed(repo, branch):
    listed = _read(repo, "worktree", "list", "--porcelain", "-z", errors=PATHS)
    for first, *state in (record.split("\0") for record in
                          listed.removesuffix("\0\0").split("\0\0")):
        worktree = Path(first.removeprefix("worktree "))
        if not worktree.is_dir():
            continue
        held = f"branch refs/heads/{branch}" in state
        if not held and not any(line.startswith("prunable") for line in state):
            git_dir = Path(_read(worktree, "rev-parse", "--absolute-git-dir",
                                 errors=PATHS).removesuffix("\n"))
            _require_no_rebase(git_dir, worktree, branch)
            held = branch in _lines(git_dir / "BISECT_START")
        if held and _uncommitted(worktree):
            raise _StepFailed(f"the worktree {worktree} holds uncommitted"
                              f" changes on {branch}")


def _require_no_rebase(git_dir, worktree, branch):
    for name in REBASED_HEADS:
        if f"refs/heads/{branch}" in _lines(git_dir / name):
            raise _StepFailed(f"the worktree {worktree} holds an unfinished rebase"
                              f" of {branch}, with uncommitted changes or commits"
                              " not on it: finish or abort it there")


def _lines(path):
    try:
        return path.read_text(errors=PATHS).splitlines()
    except FileNotFoundError:
        return []


def _uncommitted(worktree):
    status = _read(worktree, "--no-optional-locks", "status", "--porcelain",
                   "--untracked-files=normal", "--ignore-submodules=none")
    tracked = [(tag, entry, entry.partition("\t")[2]) for tag, _, entry in (
        row.partition(" ") for row in _read(
            worktree, "ls-files", "-v", "--stage", "-z",
            errors=PATHS).split("\0")[:-1])]
    return bool(status.strip()) or _hidden_change(worktree, tracked) or any(
        _uncommitted(worktree / path) for _, entry, path in tracked
        if entry.startswith(SUBMODULE) and (worktree / path / ".git").exists())


def _hidden_change(worktree, tracked):
    absent = {path: entry for tag, entry, path in tracked
              if tag in SKIP_WORKTREE and not os.path.lexists(worktree / path)}
    left_out = _left_out(worktree, absent)
    hidden = [entry for tag, entry, path in tracked if path not in left_out
              and (tag.islower() or tag in SKIP_WORKTREE)]
    if not hidden:
        return False
    with tempfile.TemporaryDirectory() as scratch:
        # An index built anew holds no file times, so git compares the contents.
        env = {"GIT_INDEX_FILE": str(Path(scratch, "index"))}
        alone = ("-c", "core.splitIndex=false", "-c", "core.fsmonitor=false",
                 "update-index")
        _read(worktree, *alone, "-z", "--index-info", env=env,
              text="".join(f"{entry}\0" for entry in hidden), errors=PATHS)
        return not _answer(worktree, *alone, "--really-refresh", env=env)


def _left_out(worktree, absent):
    sparse = _git(worktree, "config", "--type=bool", "core.sparseCheckout")
    if not absent or sparse.stdout.strip() != "true":
        return set()
    files = {path for path, entry in absent.items()
             if not entry.startswith(SUBMODULE)}
    wanted = _read(worktree, "sparse-checkout", "check-rules", "-z",
                   text="".join(f"{path}\0" for path in files), errors=PATHS)
    return set(absent) - set(wanted.split("\0"))


def _read(worktree, *args, **given):
    done = _git(worktree, *args, **given)
    if done.returncode != 0:
        raise _StepFailed(f"git failed in {worktree}: {done.stderr.strip()}")
    return done.stdout


def _place(repo, identifier, own, sha, start, scratch, release):
    head, undo, undone = f"refs/heads/{own.branch}", [], "nothing changed"
    first = not own.wt.parent.exists()

    def keep():
        nonlocal undone
        if start == sha:
            return
        packs = Path(scratch["GIT_OBJECT_DIRECTORY"]).with_name("pack")
        packs.mkdir(exist_ok=True)
        _read(repo, "pack-objects", "--revs", "--quiet", str(packs / "pack"),
              env=scratch, text=f"{sha}\n^{start}\n")
        undone = ("the branch, the worktree and the note are undone; the commits"
                  " fetched from origin stay, on no branch")
        _step(undo, repo, ["update-ref", head, sha, start],
              ["update-ref", head, start, sha])

    try:
        _step(undo, repo, ["update-ref", head, start, ""],
              ["update-ref", "-d", head, start])
        _step(undo, repo, ["worktree", "add", "--quiet", "--no-checkout",
                           str(own.wt), own.branch],
              ["worktree", "remove", "--force", "--force", str(own.wt)])
        _read(own.wt, *NO_HOOKS, "read-tree", "--reset", "-u",
              "--no-recurse-submodules", sha, env=scratch)
        return release(keep)
    except BaseException as failed:
        stuck = _undo(undo)
        if first and not stuck:
            with contextlib.suppress(OSError):
                own.wt.parent.rmdir()
        left = (f"undoing it stopped at {stuck}, so {own.branch} and {own.wt}"
                " need a human" if stuck else undone)
        if isinstance(failed, REFUSALS):
            raise SystemExit(f"[holo2] {identifier}: {_reason(failed)};"
                             f" {left}") from None
        if stuck:
            print(f"[holo2] {identifier}: {left}", file=sys.stderr)
        raise
