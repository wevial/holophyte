"""`--take-branch KEY BRANCH --note TEXT` seats an existing branch's commits
where the ticket's next claim continues them, and a refusal changes nothing.
The command line runs on a real repository, a real store and a real local
`origin`; only GitHub, behind a scripted `gh`, and the agents' turns are fakes.

Run: python3 -m unittest discover -s tests -p 'test_cli_take_branch.py' -v
"""
import contextlib
import io
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_agent import (  # noqa: E402
    APPROVE,
    Commit,
    FakeAgent,
    _git,
    no_agent_processes,
)
from loop_fixture import INVALID_BODY, VALID_BODY, LoopFixture  # noqa: E402

import holophyte.cli.entry  # noqa: E402
import holophyte.cli.operator  # noqa: E402
import holophyte.holo.cli  # noqa: E402
import holophyte.loop.implement  # noqa: E402
import holophyte.loop.review_round  # noqa: E402
import holophyte.pr.github  # noqa: E402
import store  # noqa: E402
import store.board  # noqa: E402
import store.tickets  # noqa: E402
from holophyte.board.provider import board_for  # noqa: E402
from holophyte.loop.claim import claimed_run  # noqa: E402
from holophyte.loop.runs import open_store  # noqa: E402
from holophyte.review.freshness import park_stale  # noqa: E402

NATIVE = '[board]\nkind = "native"\nkey = "NAT"\n'
SOURCE = "spike/the-thing"
NOTE = "Keep the parser; the error text is still wrong."
PULL = "https://github.com/example/repo/pull/7"
GITHUB = """
given = sys.argv.index("--method")
method, path = sys.argv[given + 1:given + 3]
with open(held) as file:
    github = json.load(file)
sent = json.load(sys.stdin) if "--input" in sys.argv else None
if method in ("POST", "PATCH") and path != "graphql":
    reader = sqlite3.connect(f"file:{github['store']}?mode=ro", uri=True)
    github["tickets"] += reader.execute("SELECT boardColumn, status FROM tickets")
    with open(held, "w") as file:
        json.dump(github, file)
if path == "graphql":
    found = sent["variables"]["branch"] == github["branch"]
    nodes = [{"url": github["pull"]["html_url"]}] if found else []
    print(json.dumps({"data": {"repository": {"pullRequests": {"nodes": nodes}}}}))
elif method == github["refuses"]:
    sys.exit("gh: Resource not accessible (HTTP 403)")
elif method == "GET" and path == "repos/example/repo/pulls/7":
    print(json.dumps(github["pull"]))
else:
    github["writes"].append([path, sent])
    with open(held, "w") as file:
        json.dump(github, file)
"""


class Started(Commit):
    """An implementer commit that first records the commit it starts at."""

    at = None

    def play(self, cwd, turn):
        self.at = _git(cwd, "rev-parse", "HEAD")
        return super().play(cwd, turn)


class TakeBranchTests(LoopFixture):
    def setUp(self):
        super().setUp()
        self.configure(NATIVE)
        self.github_file = self.target.parent / "github.json"
        self.board = board_for(self.project)
        self.conn = open_store(self.project)
        self.addCleanup(self.conn.close)
        self.project_id = store.tickets.ensure_project(
            self.conn, self.board.team, self.project.path)

    def backlog(self, body=VALID_BODY, column="backlog"):
        """File NAT-1; the branch and worktree its claim uses."""
        self.assertEqual(store.board.file_ticket(
            self.conn, self.project_id, "NAT", body, column=column), "NAT-1")
        run = claimed_run(self.project, {"id": "NAT-1", "title": "Add a thing",
                                         "budget_min": 5})
        return run.branch, run.wt

    def branch(self, name=SOURCE, start="main"):
        """A branch one commit past `start`, checked out nowhere; its tip."""
        where = self.target.parent / "elsewhere"
        self.git("worktree", "add", "-q", "-b", name, str(where), start)
        (where / "spike.txt").write_text(f"{name}\n")
        self.git("add", "-A", cwd=where)
        self.git("commit", "-q", "-m", f"work on {name}", cwd=where)
        self.git("worktree", "remove", str(where))
        return self.tip(name)

    def origin(self):
        origin = self.target.parent / "origin.git"
        self.git("init", "-q", "--bare", "-b", "main", str(origin))
        self.git("remote", "add", "origin", str(origin))
        self.git("push", "-q", "origin", "main")

    def tip(self, name):
        return self.git("rev-parse", f"refs/heads/{name}").strip()

    def take(self, branch=SOURCE, project=None, flags=()):
        """The command's exit, as the shell sees it, and what it printed."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = holophyte.cli.entry.cli(
                    [str(project or self.target), "--take-branch", "NAT-1", branch,
                     "--note", NOTE, *flags]) or 0
            except SystemExit as stopped:
                code = stopped.code
        if isinstance(code, str):
            return 1, code
        return code, out.getvalue() + err.getvalue()

    def everything(self):
        """Every ref and worktree, the worktree directory, the store and GitHub."""
        held = sorted(self.worktrees.iterdir()) if self.worktrees.exists() else []
        return (self.git("for-each-ref"), self.git("worktree", "list"), held,
                self.git("config", "--local", "--list"),
                list(self.conn.iterdump()),
                self.github_file.exists() and self.writes())

    def assert_refused(self, *named, branch=SOURCE, flags=()):
        before = self.everything()
        code, said = self.take(branch, flags=flags)
        self.assertEqual(code, 1, said)
        for text in named:
            self.assertIn(text, said)
        self.assertEqual(self.everything(), before)

    def ticket(self):
        return self.conn.execute(
            "SELECT boardColumn, status FROM tickets").fetchone()

    def assert_taken(self, own, worktree, sha):
        """NAT-1 is ready on its own branch at `sha`, with no upstream, and SOURCE
        is kept there."""
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=worktree).strip(), sha)
        self.assertEqual(self.git("symbolic-ref", "--short", "HEAD",
                                  cwd=worktree).strip(), own)
        self.assertEqual(self.git("for-each-ref", "--format=%(upstream)",
                                  f"refs/heads/{own}").strip(), "")
        self.assertEqual(self.ticket(), ("ready", "ready"))
        self.assertEqual(self.tip(SOURCE), sha)

    def run_loop(self, *script):
        fake = FakeAgent(*script)
        with no_agent_processes(), \
                contextlib.redirect_stdout(io.StringIO()) as out, \
                patch.object(holophyte.loop.implement, "agent", fake), \
                patch.object(holophyte.loop.review_round, "agent", fake), \
                patch("holophyte.review.freshness.critic_admits",
                      return_value=True):
            holophyte.cli.operator.main(self.project, self.board)
        return fake, out.getvalue()

    def test_a_backlog_ticket_is_readied_on_the_branchs_commit(self):
        own, worktree = self.backlog()
        sha = self.branch()

        code, said = self.take()

        self.assertEqual(code, 0, said)
        self.assert_taken(own, worktree, sha)

    def test_a_project_named_by_a_relative_path_is_readied_where_it_is_claimed(self):
        _, worktree = self.backlog()
        sha = self.branch()
        with contextlib.chdir(self.target.parent):
            code, said = self.take(project=self.target.name)
        self.assertEqual(code, 0, said)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=worktree).strip(), sha)

    def test_a_key_an_earlier_board_also_used_names_the_configured_boards(self):
        linear = store.tickets.ensure_project(self.conn, "linear-team",
                                              self.target.parent / "before")
        store.tickets.mirror_ticket(self.conn, linear, "linear-uuid", "NAT-1",
                                    "Another thing")
        _, worktree = self.backlog()
        sha = self.branch()
        code, said = self.take()
        self.assertEqual(code, 0, said)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=worktree).strip(), sha)
        self.assertEqual(self.conn.execute(
            "SELECT boardColumn FROM tickets WHERE projectId = ?",
            (self.project_id,)).fetchall(), [("ready",)])

    def test_a_key_only_another_board_holds_is_refused(self):
        other = store.tickets.ensure_project(self.conn, "other-team",
                                             self.target.parent / "other")
        self.assertEqual(store.board.file_ticket(
            self.conn, other, "NAT", VALID_BODY, column="backlog"), "NAT-1")
        self.branch()
        self.assert_refused("NAT-1: no such ticket on the configured board",
                            self.board.team)

    def test_the_next_claim_starts_there_and_its_prompt_carries_the_note(self):
        self.backlog()
        sha = self.branch()
        code, said = self.take()
        self.assertEqual(code, 0, said)
        first = Started("finish the thing")

        fake, out = self.run_loop(first, APPROVE)

        self.assertEqual(first.at, sha, out)
        for text in (SOURCE, sha, NOTE):
            self.assertIn(text, fake.turns[0].goal)
        self.assertNotIn(NOTE, fake.turns[1].goal)
        self.assertEqual(self.ticket()[1], "merged", out)
        self.assertLessEqual({f"work on {SOURCE}", "finish the thing"},
                             set(self.subjects()))
        self.assertEqual(self.tip(SOURCE), sha)

    def test_a_branch_only_origin_holds_is_fetched_and_taken(self):
        own, worktree = self.backlog()
        self.origin()
        other = self.target.parent / "other"
        self.git("clone", "-q", str(self.target.parent / "origin.git"), str(other))
        self.git("checkout", "-q", "-b", SOURCE, cwd=other)
        self.git("-c", "user.name=Other", "-c", "user.email=other@example.invalid",
                 "commit", "-q", "--allow-empty", "-m", "elsewhere", cwd=other)
        self.git("push", "-q", "origin", SOURCE, cwd=other)
        sha = self.git("rev-parse", "HEAD", cwd=other).strip()

        code, said = self.take()

        self.assertEqual(code, 0, said)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=worktree).strip(), sha)
        self.assertEqual(self.ticket(), ("ready", "ready"))
        self.assertEqual(self.branches(), sorted([own, "main"]))
        self.assertEqual(self.git("for-each-ref", "--format=%(upstream)",
                                  f"refs/heads/{own}").strip(), "")
        self.assertEqual(self.git("ls-remote", "origin", f"refs/heads/{SOURCE}"),
                         f"{sha}\trefs/heads/{SOURCE}\n")

    def test_a_branch_that_does_not_exist_is_refused(self):
        self.backlog()
        self.origin()
        self.assert_refused("there is no branch no/such", branch="no/such")
        self.branch()
        self.assert_refused("there is no branch", branch=f"{SOURCE}~0")

    def test_a_branch_with_nothing_beyond_main_is_refused(self):
        self.backlog()
        self.git("branch", SOURCE, "main")
        self.assert_refused(SOURCE, "holds no commit beyond main")

    def test_a_branch_origins_main_already_holds_is_refused(self):
        self.backlog()
        self.origin()
        self.branch()
        self.git("push", "-q", "origin", f"{SOURCE}:main")
        self.assert_refused(SOURCE, "holds no commit beyond main")

    def test_a_branch_sharing_no_history_with_main_is_refused(self):
        self.backlog()
        orphan = self.git("commit-tree", "-m", "unrelated", "main^{tree}").strip()
        self.git("branch", SOURCE, orphan)
        self.assert_refused(SOURCE, "shares no history with main")

    def test_a_branch_differing_from_origins_is_refused(self):
        self.backlog()
        self.origin()
        pushed = self.branch()
        self.git("push", "-q", "origin", SOURCE)
        ahead = self.branch("further", SOURCE)
        self.git("update-ref", f"refs/heads/{SOURCE}", ahead)
        self.assert_refused(SOURCE, pushed[:12], ahead[:12], "on origin")

    def test_uncommitted_changes_on_the_branch_are_refused(self):
        self.backlog()
        self.branch()
        clean, checkout = (self.target.parent / name for name in ("a", "b"))
        for path in (clean, checkout):
            self.git("worktree", "add", "-q", "--force", str(path), SOURCE)
        (checkout / "unsaved.txt").write_text("not committed\n")
        self.assert_refused(str(checkout), "uncommitted")
        self.assertEqual((checkout / "unsaved.txt").read_text(), "not committed\n")

    def test_a_submodule_change_git_is_configured_to_hide_is_refused(self):
        self.backlog()
        self.branch()
        library, checkout = (self.target.parent / name for name in ("lib", "a"))
        self.git("clone", "-q", str(self.target), str(library))
        self.git("worktree", "add", "-q", str(checkout), SOURCE)
        self.git("-c", "protocol.file.allow=always", "submodule", "--quiet",
                 "add", "--name", "lib", str(library), "lib", cwd=checkout)
        self.git("commit", "-q", "-m", "use the library", cwd=checkout)
        self.git("config", "submodule.lib.ignore", "all", cwd=checkout)
        (checkout / "lib" / "unsaved.txt").write_text("not committed\n")
        self.assert_refused(str(checkout), "uncommitted")

    def test_a_ticket_outside_backlog_is_refused(self):
        self.backlog(column="ready")
        self.branch()
        self.assert_refused("NAT-1", "ready")

    def claimed(self):
        """NAT-1 back in backlog while a run holds it; the ticket and run."""
        self.backlog(column="ready")
        (ticket,) = self.conn.execute("SELECT id FROM tickets").fetchone()
        store.tickets.transition(self.conn, ticket, "in_flight")
        run = store.claim(self.conn, self.project_id, ticket)
        store.board.move_ticket(self.conn, self.project_id, "NAT-1", "backlog", 1)
        self.branch()
        return ticket, run

    def test_a_ticket_with_a_live_run_is_refused(self):
        _, run = self.claimed()
        self.assert_refused(f"run {run} is live")

    def test_a_ticket_with_a_parked_run_is_refused(self):
        ticket, run = self.claimed()
        store.set_phase(self.conn, run, "working")
        store.park(self.conn, run, "blocked_on_operator", note="which one?")
        store.walk_ticket(self.conn, ticket, "blocked_on_operator")
        self.assert_refused(f"run {run} is parked")

    def test_a_ticket_with_a_paused_run_is_refused(self):
        _, run = self.claimed()
        store.release(self.conn, run, "paused", resume_phase="reviewing")
        self.assert_refused(f"run {run} is parked (paused)")

    def test_a_ticket_whose_approved_candidate_resumes_is_refused(self):
        ticket, run = self.claimed()
        for phase in ("working", "verifying", "reviewing"):
            store.set_phase(self.conn, run, phase)
        store.park(self.conn, run, "awaiting_merge_approval",
                   candidate_sha=self.tip(SOURCE))
        store.walk_ticket(self.conn, ticket, "blocked_on_operator")
        store.approve(self.conn, run, "merge it")
        self.assertEqual(self.ticket(), ("backlog", "ready"))
        self.assert_refused(f"run {run}'s candidate at merge_gate")

    def test_a_ticket_the_claim_would_still_skip_is_refused(self):
        self.backlog()
        self.branch()
        with contextlib.redirect_stdout(io.StringIO()):
            park_stale(self.project, self.conn, self.project_id, self.board,
                       self.board.fetch_task("NAT-1"), ["main moved on"])
        self.assertEqual(self.ticket(), ("backlog", "needs_spec"))
        self.assert_refused("the ticket is needs_spec, which no claim takes")

    def test_the_tickets_own_branch_already_there_is_refused(self):
        own, _ = self.backlog()
        self.branch()
        self.git("branch", own, "main")
        self.assert_refused(own, "already exists")

    def test_the_tickets_own_branch_on_origin_is_refused(self):
        own, _ = self.backlog()
        self.branch()
        self.origin()
        self.git("push", "-q", "origin", f"main:refs/heads/{own}")
        self.assert_refused(own, "already exists on origin")

    def test_something_at_the_tickets_worktree_path_is_refused(self):
        _, worktree = self.backlog()
        self.branch()
        worktree.mkdir(parents=True)
        self.assert_refused(str(worktree), "already exists")

    def github(self, script):
        """A `gh` on PATH that runs `script`."""
        bindir = self.target.parent / "bin"
        bindir.mkdir()
        gh = bindir / "gh"
        gh.write_text(f"#!{sys.executable}\nimport json, sqlite3, sys\n{script}")
        gh.chmod(0o755)
        for patcher in (
                patch.dict(os.environ, {"PATH": f"{bindir}:{os.environ['PATH']}"}),
                patch.object(holophyte.pr.github, "origin_url",
                             return_value="https://github.com/example/repo")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def pull_request(self, sha, source="example/repo", branch=SOURCE, refuses=""):
        """PULL open on `branch` at `sha`; GitHub refuses the `refuses` method."""
        self.github_file.write_text(json.dumps({
            "branch": branch, "refuses": refuses, "writes": [],
            "store": str(self.project.store_path), "tickets": [],
            "pull": {"html_url": PULL,
                     "head": {"sha": sha,
                              "repo": source and {"full_name": source}},
                     "base": {"repo": {"full_name": "example/repo"}}}}))
        self.github(f"held = {str(self.github_file)!r}\n{GITHUB}")

    def writes(self):
        """What GitHub was told to change, in order."""
        return json.loads(self.github_file.read_text())["writes"]

    def assert_ready_at_each_request(self, count):
        """Another connection saw the ticket ready as each write arrived."""
        self.assertEqual(json.loads(self.github_file.read_text())["tickets"],
                         [["ready", "ready"]] * count)

    def test_close_pr_readies_the_ticket_then_comments_and_closes(self):
        own, worktree = self.backlog()
        sha = self.branch()
        self.pull_request(sha)

        code, said = self.take(flags=["--close-pr"])

        self.assertEqual(code, 0, said)
        self.assert_taken(own, worktree, sha)
        self.assert_ready_at_each_request(2)
        (commented, comment), closed = self.writes()
        self.assertEqual(commented, "repos/example/repo/issues/7/comments")
        self.assertTrue(comment["body"].startswith(
            "---- Comment by holophyte ----\n\n"), comment)
        self.assertIn("NAT-1", comment["body"])
        self.assertNotIn(NOTE, comment["body"])
        self.assertEqual(closed, ["repos/example/repo/pulls/7",
                                  {"state": "closed"}])

    def test_an_open_pull_request_without_close_pr_is_refused(self):
        self.backlog()
        self.pull_request(self.branch())
        self.assert_refused(SOURCE, PULL, "--close-pr")

    def test_close_pr_refuses_a_pull_request_at_another_commit(self):
        self.backlog()
        sha = self.branch()
        other = self.tip("main")
        self.pull_request(other)
        self.assert_refused(PULL, sha[:12], other[:12], flags=["--close-pr"])

    def test_close_pr_refuses_a_pull_request_from_a_fork(self):
        self.backlog()
        self.pull_request(self.branch(), source="someone/repo")
        self.assert_refused(PULL, "someone/repo", flags=["--close-pr"])

    def test_close_pr_refuses_a_pull_request_whose_fork_is_gone(self):
        self.backlog()
        self.pull_request(self.branch(), source=None)
        self.assert_refused(PULL, "a repository that is gone",
                            flags=["--close-pr"])

    def assert_ready_with_the_pull_request_left_open(self, step, refuses):
        own, worktree = self.backlog()
        sha = self.branch()
        self.pull_request(sha, refuses=refuses)
        code, said = self.take(flags=["--close-pr"])
        self.assertEqual(code, 1, said)
        self.assertIn(f"the {step} of {PULL} failed", said)
        self.assertIn("HTTP 403", said)
        self.assert_taken(own, worktree, sha)

    def test_a_refused_comment_leaves_the_ticket_ready_and_closes_nothing(self):
        self.assert_ready_with_the_pull_request_left_open("comment", "POST")
        self.assert_ready_at_each_request(1)
        self.assertEqual(self.writes(), [])

    def test_a_refused_close_leaves_the_ticket_ready(self):
        self.assert_ready_with_the_pull_request_left_open("close", "PATCH")
        self.assert_ready_at_each_request(2)
        self.assertEqual([path for path, _ in self.writes()],
                         ["repos/example/repo/issues/7/comments"])

    def holo_take(self):
        """`holo take --close-pr --json`: its exit code and its one result."""
        with contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()):
            code = holophyte.holo.cli.main(
                ["take", "NAT-1", SOURCE, NOTE, "--close-pr", "--json",
                 "-p", str(self.target)])
        return code, json.loads(out.getvalue())

    def test_holo_json_cites_the_steer_row_a_refused_close_leaves(self):
        self.backlog()
        self.pull_request(self.branch(), refuses="PATCH")
        code, result = self.holo_take()
        (steer,) = self.conn.execute(
            "SELECT id FROM interventions WHERE action = 'steer'").fetchone()
        self.assertEqual((code, result["ok"], result["recorded"]),
                         (1, False, steer))
        self.assertIn(f"the close of {PULL} failed", result["detail"])
        self.assertIn("HTTP 403", result["detail"])

    def test_a_take_that_fails_leaves_the_pull_request_alone(self):
        self.backlog(INVALID_BODY)
        self.pull_request(self.branch())
        self.assert_refused("placeholder", flags=["--close-pr"])

    def test_close_pr_takes_a_branch_with_no_open_pull_request(self):
        own, worktree = self.backlog()
        sha = self.branch()
        self.pull_request(sha, branch="another")
        code, said = self.take(flags=["--close-pr"])
        self.assertEqual(code, 0, said)
        self.assert_taken(own, worktree, sha)
        self.assertEqual(self.writes(), [])

        first = Started("finish the thing")
        fake, out = self.run_loop(first, APPROVE)

        self.assertEqual(first.at, sha, out)
        for text in (SOURCE, sha, NOTE):
            self.assertIn(text, fake.turns[0].goal)

    def test_take_branch_with_close_pr_refuses_pr_comment(self):
        self.backlog()
        self.branch()
        before = self.everything()
        code, said = self.take(flags=["--close-pr", "--pr-comment", "Moved."])
        self.assertEqual(code, 2, said)
        self.assertIn("--pr-comment belongs to --abort", said)
        self.assertEqual(self.everything(), before)

    def test_github_that_cannot_be_read_is_refused(self):
        self.backlog()
        self.branch()
        self.github("sys.exit('HTTP 502: the gateway is down')\n")
        self.assert_refused("HTTP 502: the gateway is down")

    def test_a_refused_move_removes_the_branch_the_worktree_and_the_note(self):
        own, worktree = self.backlog(INVALID_BODY)
        sha = self.branch()
        placed, real = [], store.board.move_ticket

        def move(*args, **kwargs):
            placed.append((self.tip(own), worktree.is_dir()))
            return real(*args, **kwargs)

        with patch.object(store.board, "move_ticket", move):
            self.assert_refused("placeholder")

        self.assertEqual(placed, [(sha, True)])
