"""`--take-branch KEY BRANCH --note TEXT` seats an existing branch's commits
where the ticket's next claim continues them, and a refusal changes nothing.
The command line runs on a real repository, a real store and a real local
`origin`; only GitHub and the agents' turns are scripted.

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

    def push_elsewhere(self, *names):
        """One commit past `main`, pushed as origin's `names` from another clone."""
        other = self.target.parent / "other"
        self.git("clone", "-q", str(self.target.parent / "origin.git"), str(other))
        self.git("-c", "user.name=Other", "-c", "user.email=other@example.invalid",
                 "commit", "-q", "--allow-empty", "-m", "elsewhere", cwd=other)
        self.git("push", "-q", "origin",
                 *(f"HEAD:refs/heads/{name}" for name in names), cwd=other)
        return self.git("rev-parse", "HEAD", cwd=other).strip()

    def tip(self, name):
        return self.git("rev-parse", f"refs/heads/{name}").strip()

    def take(self, branch=SOURCE):
        """The command's exit, as the shell sees it, and what it printed."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = holophyte.cli.entry.cli(
                    [str(self.target), "--take-branch", "NAT-1", branch,
                     "--note", NOTE]) or 0
            except SystemExit as stopped:
                code = stopped.code
        if isinstance(code, str):
            return 1, code
        return code, out.getvalue() + err.getvalue()

    def everything(self):
        """Every ref, object and worktree, the worktree directory and the store."""
        held = sorted(self.worktrees.iterdir()) if self.worktrees.exists() else []
        return (self.git("for-each-ref"), self.git("worktree", "list"), held,
                self.git("cat-file", "--batch-all-objects", "--batch-check"),
                self.git("config", "--local", "--list"),
                list(self.conn.iterdump()))

    def assert_refused(self, *named, branch=SOURCE):
        before = self.everything()
        code, said = self.take(branch)
        self.assertEqual(code, 1, said)
        for text in named:
            self.assertIn(text, said)
        self.assertEqual(self.everything(), before)

    def ticket(self):
        return self.conn.execute(
            "SELECT boardColumn, status FROM tickets").fetchone()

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
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=worktree).strip(), sha)
        self.assertEqual(self.git("symbolic-ref", "--short", "HEAD",
                                  cwd=worktree).strip(), own)
        self.assertEqual(self.ticket(), ("ready", "ready"))
        self.assertEqual(self.tip(SOURCE), sha)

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
        sha = self.push_elsewhere(SOURCE)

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

    def test_a_refusal_keeps_none_of_the_commits_it_read_from_origin(self):
        self.backlog()
        self.origin()
        self.push_elsewhere("main", SOURCE)
        self.assert_refused("there is no branch no/such", branch="no/such")
        self.assert_refused("holds no commit beyond main")
        self.git("push", "-q", "--force", "origin", "main")
        self.pulls(head=[{"url": "https://github.com/example/repo/pull/7"}])
        self.assert_refused("pull/7")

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

    def test_changes_git_is_configured_to_hide_in_a_submodule_are_refused(self):
        self.backlog()
        self.branch()
        library, checkout = (self.target.parent / name for name in ("lib", "a"))
        self.git("clone", "-q", str(self.target), str(library))
        self.git("worktree", "add", "-q", str(checkout), SOURCE)
        outer, inner = checkout / "outer", checkout / "outer" / "inner"
        for holder, name in ((checkout, "outer"), (outer, "inner")):
            self.git("-c", "protocol.file.allow=always", "submodule", "--quiet",
                     "add", "--name", name, str(library), name, cwd=holder)
            self.git("config", f"submodule.{name}.ignore", "dirty", cwd=holder)
        for holder in (outer, checkout):
            self.git("add", "-A", cwd=holder)
            self.git("-c", "user.name=Other",
                     "-c", "user.email=other@example.invalid",
                     "commit", "-q", "-m", "use the library", cwd=holder)
        for submodule in (outer, inner):
            with self.subTest(submodule=submodule.name):
                tracked = submodule / self.git("ls-files", "*.*", ":!.gitmodules",
                                               cwd=submodule).splitlines()[0]
                committed = tracked.read_text()
                tracked.write_text("not committed\n")
                self.assert_refused(str(checkout), "uncommitted")
                tracked.write_text(committed)
        code, said = self.take()
        self.assertEqual(code, 0, said)

    def test_changes_hidden_by_index_flags_are_refused(self):
        self.backlog()
        self.branch()
        checkout = self.target.parent / "a"
        self.git("worktree", "add", "-q", str(checkout), SOURCE)
        spike = checkout / "spike.txt"
        committed = spike.read_text()
        for flag in ("assume-unchanged", "skip-worktree"):
            self.git("update-index", f"--{flag}", "spike.txt", cwd=checkout)
            for hide in (lambda: spike.write_text("not committed\n"), spike.unlink):
                with self.subTest(flag=flag):
                    hide()
                    self.assertEqual(self.git("status", "--short", cwd=checkout), "")
                    self.assert_refused(str(checkout), "uncommitted")
                    spike.write_text(committed)
            self.git("update-index", f"--no-{flag}", "spike.txt", cwd=checkout)

    def test_a_hidden_change_of_the_same_size_and_time_is_refused(self):
        self.backlog()
        self.branch()
        checkout = self.target.parent / "a"
        self.git("worktree", "add", "-q", str(checkout), SOURCE)
        self.git("config", "core.trustctime", "false")
        spike, then = checkout / "spike.txt", (1_700_000_000, 1_700_000_000)
        os.utime(spike, then)
        self.git("update-index", "--refresh", cwd=checkout)
        self.git("update-index", "--assume-unchanged", "spike.txt", cwd=checkout)
        spike.write_text(spike.read_text().swapcase())
        os.utime(spike, then)
        index = self.git("rev-parse", "--path-format=absolute", "--git-path",
                         "index", cwd=checkout).strip()
        os.utime(index, then)
        self.assert_refused(str(checkout), "uncommitted")

    def test_files_a_sparse_checkout_leaves_out_are_not_changes(self):
        self.backlog()
        self.branch()
        checkout = self.target.parent / "a"
        self.git("worktree", "add", "-q", str(checkout), SOURCE)
        self.git("sparse-checkout", "set", "--no-cone", "/*", "!/spike.txt",
                 cwd=checkout)
        self.assertFalse((checkout / "spike.txt").exists())
        code, said = self.take()
        self.assertEqual(code, 0, said)

    def test_a_ticket_outside_the_configured_boards_team_is_refused(self):
        self.backlog()
        self.branch()
        self.configure(NATIVE.replace("NAT", "NEW"))
        self.assert_refused("team native:NAT", "team native:NEW")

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

    def github(self, answer, origin="https://github.com/example/repo",
               host="github.com"):
        """A `gh` on PATH, logged in to git.corp.example, that runs `answer`
        with the query's variables in $asked when the query is for `host`."""
        bindir = self.target.parent / "bin"
        bindir.mkdir(exist_ok=True)
        gh = bindir / "gh"
        gh.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                      "if sys.argv[1] == 'auth':\n"
                      "    sys.exit('GH_ENTERPRISE_TOKEN' not in os.environ"
                      " and sys.argv[-1] != 'git.corp.example')\n"
                      f"assert {host!r} in sys.argv, sys.argv\n"
                      "asked = json.load(sys.stdin)['variables']\n" + answer)
        gh.chmod(0o755)
        for patcher in (
                patch.dict(os.environ, {"PATH": f"{bindir}:{os.environ['PATH']}",
                                        "GH_ENTERPRISE_TOKEN": "dummy"}),
                patch.object(holophyte.pr.github, "origin_url",
                             return_value=origin)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def pulls(self, head=(), named=(), **kwargs):
        """GitHub's answer for example/repo's SOURCE: the open pull requests
        whose head it is, and those opened in example/repo under its name."""
        answer = json.dumps({"data": {"repository": {
            "ref": {"associatedPullRequests": {"nodes": head}} if head else None,
            "pullRequests": {"nodes": named}}}})
        self.github("assert (asked['owner'], asked['name'], asked['ref']) =="
                    f" ('example', 'repo', 'refs/heads/{SOURCE}'), asked\n"
                    f"print({answer!r})\n", **kwargs)

    def test_the_head_of_an_open_pull_request_is_refused(self):
        self.backlog()
        self.branch()
        for origin, repo in (
                ("https://github.com/example/repo", "example/repo"),
                ("https://github.com/example/repo", "upstream/repo"),
                ("ssh://git@ssh.github.com:443/example/repo.git", "example/repo"),
                ("ssh://git@github.com:22/example/repo.git", "example/repo"),
                ("https://user:secret@github.com/example/repo", "example/repo")):
            with self.subTest(origin=origin, repo=repo):
                url = f"https://github.com/{repo}/pull/7"
                self.pulls(head=[{"url": url}], origin=origin)
                self.assert_refused(SOURCE, url)

    def test_the_head_of_an_enterprise_pull_request_is_refused(self):
        self.backlog()
        self.branch()
        for host, origin in (
                ("git.corp.example", "ssh://git@git.corp.example:2222/example/repo"),
                ("acme.ghe.com", "acme@acme.ghe.com:example/repo.git"),
                ("named.example", "https://named.example:8443/example/repo.git")):
            with self.subTest(origin=origin), \
                    patch.dict(os.environ, {"GH_HOST": "named.example"}):
                url = f"https://{host}/example/repo/pull/7"
                self.pulls(head=[{"url": url}], host=host, origin=origin)
                self.assert_refused(SOURCE, url)

    def test_a_forks_branch_of_the_same_name_and_commit_does_not_block(self):
        _, worktree = self.backlog()
        sha = self.branch()
        self.pulls(named=[{"url": "https://github.com/example/repo/pull/8",
                           "headRefOid": sha}])

        code, said = self.take()

        self.assertEqual(code, 0, said)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=worktree).strip(), sha)

    def test_an_origin_on_another_forge_is_taken_and_gh_never_queries_it(self):
        self.backlog()
        self.branch()
        self.github("sys.exit('asked')\n",
                    origin="https://gitlab.com/example/repo.git")
        code, said = self.take()
        self.assertEqual(code, 0, said)

    def test_an_origin_on_another_forge_is_never_sent_the_github_token(self):
        self.backlog()
        self.branch()
        sent = []
        with patch.dict(os.environ, {"GH_TOKEN": "dummy"}), \
                patch.object(holophyte.pr.github, "GH", "no-such-gh"), \
                patch.object(holophyte.pr.github, "origin_url",
                             return_value="https://gitlab.com/example/repo"), \
                patch("urllib.request.OpenerDirector.open",
                      side_effect=lambda request, *_, **__: sent.append(request)):
            code, said = self.take()
        self.assertEqual((code, sent), (0, []), said)

    def test_github_that_cannot_be_read_is_refused(self):
        self.backlog()
        self.branch()
        self.github("sys.exit('HTTP 502: the gateway is down')\n")
        self.assert_refused("HTTP 502: the gateway is down")
        self.github("print(json.dumps({'data': {'repository': None}}))\n")
        self.assert_refused("GitHub answered", "unreadably")
        self.github("", origin="https://github.com/example")
        self.assert_refused("cannot read the GitHub repository")
        self.github("", origin="git@github-work:example/repo.git")
        self.assert_refused("github-work", "GH_HOST")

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

    def test_a_refused_move_keeps_no_commit_of_a_branch_only_origin_holds(self):
        self.backlog(INVALID_BODY)
        self.origin()
        self.push_elsewhere(SOURCE)
        self.assert_refused("placeholder", "nothing changed")

    def test_a_failed_placement_names_the_fetched_commits_it_leaves(self):
        own, _ = self.backlog()
        self.origin()
        self.push_elsewhere(SOURCE)
        self.worktrees.write_text("in the way\n")
        code, said = self.take()
        self.assertEqual(code, 1, said)
        self.assertIn("commits fetched from origin stay", said)
        self.assertNotIn(own, self.branches())
        self.assertEqual(self.ticket(), ("backlog", "ready"))
