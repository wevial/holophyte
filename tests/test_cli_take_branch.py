"""`--take-branch KEY BRANCH --note TEXT` seats an existing branch's commits
where the ticket's next claim continues them, and a refusal changes nothing.
The command line runs on a real repository, a real store and a real local
`origin`; only GitHub and the agents' turns are scripted.

Run: python3 -m unittest discover -s tests -p 'test_cli_take_branch.py' -v
"""
import contextlib
import errno
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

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
from holophyte.config.project import Project  # noqa: E402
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
        if origin.exists():
            return
        self.git("init", "-q", "--bare", "-b", "main", str(origin))
        self.git("remote", "add", "origin", str(origin))
        self.git("push", "-q", "origin", "main")

    def push_elsewhere(self, *names):
        """One commit past `main`, pushed as origin's `names` from another clone."""
        other = self.target.parent / "other"
        self.git("clone", "-q", str(self.target.parent / "origin.git"), str(other))
        (other / "elsewhere.txt").write_text("elsewhere\n")
        self.git("add", "-A", cwd=other)
        self.git("-c", "user.name=Other", "-c", "user.email=other@example.invalid",
                 "commit", "-q", "-m", "elsewhere", cwd=other)
        self.git("push", "-q", "origin",
                 *(f"HEAD:refs/heads/{name}" for name in names), cwd=other)
        return self.git("rev-parse", "HEAD", cwd=other).strip()

    def tip(self, name):
        return self.git("rev-parse", f"refs/heads/{name}").strip()

    def take(self, branch=SOURCE, project=None):
        """The command's exit, as the shell sees it, and what it printed."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = holophyte.cli.entry.cli(
                    [str(project or self.target), "--take-branch", "NAT-1", branch,
                     "--note", NOTE]) or 0
            except SystemExit as stopped:
                code = stopped.code
        if isinstance(code, str):
            return 1, code
        return code, out.getvalue() + err.getvalue()

    def everything(self):
        """Every ref, object and worktree, the worktree directory and the store."""
        held = sorted(self.worktrees.iterdir()) if self.worktrees.is_dir() else None
        return (self.git("for-each-ref"), self.git("worktree", "list"), held,
                self.conn.execute("PRAGMA user_version").fetchone(),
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

    def test_a_project_named_by_a_relative_path_is_readied_where_it_is_claimed(self):
        _, worktree = self.backlog()
        sha = self.branch()
        with contextlib.chdir(self.target.parent):
            code, said = self.take(project=self.target.name)
        self.assertEqual(code, 0, said)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=worktree).strip(), sha)
        first = Started("finish the thing")
        _, out = self.run_loop(first, APPROVE)
        self.assertEqual(first.at, sha, out)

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

    def test_only_a_take_that_succeeds_adopts_a_legacy_state_directory(self):
        self.backlog()
        self.branch()
        self.conn.close()
        legacy = self.target.parent / f"{self.target.name}.holophyte"
        self.project.holo_dir.rename(legacy)

        def held():
            return {path.name: path.read_bytes() for path in legacy.iterdir()}
        before = held()
        for branch, in_the_way in (("no/such", False), (SOURCE, True)):
            with self.subTest(branch=branch):
                if in_the_way:
                    self.worktrees.write_text("in the way\n")
                code, said = self.take(branch)
                self.assertEqual(code, 1, said)
                self.assertIn("nothing changed", said)
                self.assertEqual(held(), before)
                self.assertFalse(self.project.holo_dir.exists())
        self.worktrees.unlink()

        code, said = self.take()

        self.assertEqual(code, 0, said)
        self.assertFalse(legacy.exists())
        self.conn = open_store(self.project)
        self.addCleanup(self.conn.close)
        self.assertEqual(self.ticket(), ("ready", "ready"))

    def test_a_take_whose_adoption_fails_is_reported_as_done(self):
        _, worktree = self.backlog()
        sha = self.branch()
        self.conn.close()
        legacy = self.target.parent / f"{self.target.name}.holophyte"
        self.project.holo_dir.rename(legacy)
        self.project.holo_dir.symlink_to(self.target.parent / "no-such-directory")

        code, said = self.take()

        self.assertEqual(code, 0, said)
        self.assertIn("the take is done", said)
        self.assertIn(str(self.project.holo_dir), said)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=worktree).strip(), sha)
        self.project.holo_dir.unlink()
        self.conn = open_store(Project.locate(self.target))
        self.addCleanup(self.conn.close)
        self.assertEqual(self.ticket(), ("ready", "ready"))

    def test_an_adoption_stopped_partway_is_finished_by_the_commands_it_prints(self):
        self.backlog()
        self.branch()
        self.conn.close()
        state = self.project.holo_dir
        beside = self.target.parent / f"{self.target.name}.holophyte"
        (state / "store.db").rename(f"{beside}.db")
        (state / "config.toml").rename(f"{beside}.toml")
        (state / "config.toml").symlink_to(self.target.parent / "no-such" / "file")

        # Both renames refuse, as they do between two filesystems.
        apart = OSError(errno.EXDEV, os.strerror(errno.EXDEV))
        with patch("os.replace", side_effect=apart), \
                patch("os.rename", side_effect=apart):
            code, said = self.take()

        self.assertEqual(code, 0, said)
        self.assertIn("the take is done", said)
        self.assertTrue((state / "store.db").is_file(), said)
        subprocess.run(["sh", "-ec", said.partition("by hand with: ")[2]],
                       check=True)
        project = Project.locate(self.target)
        self.assertEqual(project.config()["board"]["kind"], "native")
        self.conn = open_store(project)
        self.addCleanup(self.conn.close)
        self.assertEqual(self.ticket(), ("ready", "ready"))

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
        self.assertEqual(self.git("status", "--porcelain", cwd=worktree), "")
        self.assertEqual((worktree / "elsewhere.txt").read_text(), "elsewhere\n")
        self.git("fsck", "--connectivity-only")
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

    def older_store(self):
        self.conn.execute(f"PRAGMA user_version = {store.SCHEMA_VERSION - 1}")

    def test_a_refusal_leaves_an_older_store_unmigrated(self):
        self.backlog()
        self.origin()
        self.older_store()
        self.assert_refused("there is no branch no/such", branch="no/such")
        self.branch()
        store.board.move_ticket(self.conn, self.project_id, "NAT-1", "ready", 1)
        self.assert_refused("NAT-1", "ready")

    def test_a_refused_move_leaves_an_older_store_unmigrated(self):
        self.backlog(INVALID_BODY)
        self.origin()
        self.push_elsewhere(SOURCE)
        self.older_store()
        self.assert_refused("placeholder", "nothing changed")

    def test_a_take_that_succeeds_migrates_an_older_store(self):
        _, worktree = self.backlog()
        sha = self.branch()
        self.older_store()
        code, said = self.take()
        self.assertEqual(code, 0, said)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=worktree).strip(), sha)
        self.assertEqual(self.ticket(), ("ready", "ready"))
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone(),
                         (store.SCHEMA_VERSION,))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM interventions WHERE action = 'steer'"
            ).fetchone(), (1,))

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

    def test_an_unfinished_rebase_of_the_branch_is_refused(self):
        self.backlog()
        self.branch()
        self.git("branch", "other", "main")
        checkout = self.target.parent / "a"
        self.git("worktree", "add", "-q", str(checkout), "other")
        (checkout / "spike.txt").write_text("conflicting\n")
        self.git("add", "-A", cwd=checkout)
        self.git("commit", "-q", "-m", "a conflicting commit", cwd=checkout)
        self.git("checkout", "-q", SOURCE, cwd=checkout)
        for backend in ("--merge", "--apply"):
            with self.subTest(backend=backend):
                stopped = subprocess.run(
                    ["git", "rebase", backend, "other"], cwd=checkout,
                    capture_output=True, text=True)
                self.assertNotEqual(stopped.returncode, 0, stopped.stdout)
                self.assertNotIn(f"[{SOURCE}]", self.git("worktree", "list"))
                self.assert_refused(str(checkout), "unfinished rebase", SOURCE)
                self.git("rebase", "--abort", cwd=checkout)
        code, said = self.take()
        self.assertEqual(code, 0, said)

    def test_uncommitted_changes_in_a_bisect_of_the_branch_are_refused(self):
        self.backlog()
        self.branch()
        self.git("branch", "-f", SOURCE, self.branch("further", SOURCE))
        checkout = self.target.parent / "a"
        self.git("worktree", "add", "-q", str(checkout), SOURCE)
        self.git("bisect", "start", SOURCE, "main", cwd=checkout)
        self.assertNotIn(f"[{SOURCE}]", self.git("worktree", "list"))
        (checkout / "unsaved.txt").write_text("not committed\n")
        self.assert_refused(str(checkout), "uncommitted")

    def test_uncommitted_changes_at_a_path_holding_a_newline_are_refused(self):
        self.backlog()
        self.branch()
        checkout = self.target.parent / "two\n\nlines"
        self.git("worktree", "add", "-q", str(checkout), SOURCE)
        (checkout / "unsaved.txt").write_text("not committed\n")
        self.assert_refused(str(checkout), "uncommitted")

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
        for ignored in ("false", "true"):
            with self.subTest(ignoreStat=ignored):
                self.git("config", "core.ignoreStat", ignored)
                self.assert_refused(str(checkout), "uncommitted")

    def test_only_files_a_sparse_checkout_leaves_out_may_be_missing(self):
        self.backlog()
        self.branch()
        checkout = self.target.parent / "a"
        self.git("worktree", "add", "-q", str(checkout), SOURCE)
        self.git("sparse-checkout", "set", "--no-cone", "/*", "!/spike.txt",
                 cwd=checkout)
        self.assertFalse((checkout / "spike.txt").exists())
        kept = checkout / "README.md"
        committed = kept.read_text()
        self.git("update-index", "--skip-worktree", "README.md", cwd=checkout)
        kept.unlink()
        self.assertEqual(self.git("status", "--short", cwd=checkout), "")
        self.assert_refused(str(checkout), "uncommitted")
        kept.write_text(committed)
        code, said = self.take()
        self.assertEqual(code, 0, said)

    def test_hidden_entries_without_a_change_are_not_refused(self):
        self.backlog()
        self.branch()
        checkout = self.target.parent / "a"
        self.git("worktree", "add", "-q", str(checkout), SOURCE)
        latin = os.fsdecode(b"caf\xe9.txt")
        (checkout / latin).write_text("committed\n")
        self.git("add", "-A", cwd=checkout)
        self.git("update-index", "--add", "--cacheinfo",
                 f"160000,{self.tip('main')},vendored", cwd=checkout)
        self.git("commit", "-q", "-m", "a submodule", cwd=checkout)
        (checkout / "vendored").mkdir()
        self.git("sparse-checkout", "set", "--no-cone", "/*", "!/vendored/",
                 cwd=checkout)
        self.assertIn("S vendored", self.git("ls-files", "-v", cwd=checkout))
        self.assertFalse((checkout / "vendored").exists())
        self.git("update-index", "--assume-unchanged", latin, cwd=checkout)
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

    def test_the_tickets_own_branch_where_origin_pushes_is_refused(self):
        own, _ = self.backlog()
        self.branch()
        pushed = self.target.parent / "pushed.git"
        self.origin_pushes_to(str(pushed))
        self.assert_refused("ls-remote of origin's push URL failed")
        self.git("init", "-q", "--bare", str(pushed))
        self.git("push", "-q", str(pushed), f"main:refs/heads/{own}")
        self.assert_refused(own, "already exists on origin's push URL")

    def test_something_at_the_tickets_worktree_path_is_refused(self):
        _, worktree = self.backlog()
        self.branch()
        worktree.mkdir(parents=True)
        self.assert_refused(str(worktree), "already exists")

    def origin_pushes_to(self, address):
        """A local `origin` that fetches for real and pushes to `address`, which
        an https address answers as an empty repository and an ssh one as origin."""
        self.origin()
        self.git("config", "remote.origin.pushurl", address)
        bindir = self.target.parent / "bin"
        https = bindir / "git-remote-https"
        if https.exists():
            return
        if not (bindir / "ssh").exists():
            self.ssh()
        https.write_text("#!/bin/sh\nwhile read -r command && test \"$command\"\n"
                         "do test \"$command\" = list || echo fetch\necho\ndone\n")
        https.chmod(0o755)
        real = self.git("--exec-path").strip()
        patcher = patch.dict(os.environ, {
            "GIT_EXEC_PATH": str(bindir),
            "PATH": f"{bindir}:{os.environ['PATH']}:{real}"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def github(self, answer, origin="https://github.com/example/repo",
               host="github.com"):
        """A `gh` on PATH, logged in to git.corp.example, that runs `answer`
        with the query's variables in $asked when the query is for `host`."""
        self.origin_pushes_to(origin)
        gh = self.target.parent / "bin" / "gh"
        gh.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                      "if sys.argv[1] == 'auth':\n"
                      "    sys.exit('GH_ENTERPRISE_TOKEN' not in os.environ"
                      " and sys.argv[-1] != 'git.corp.example')\n"
                      f"assert {host!r} in sys.argv, sys.argv\n"
                      "asked = json.load(sys.stdin)['variables']\n" + answer)
        gh.chmod(0o755)
        patcher = patch.dict(os.environ, {"GH_ENTERPRISE_TOKEN": "dummy"})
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
        named = patch.dict(os.environ, {"GH_HOST": "named.example"})
        named.start()
        self.addCleanup(named.stop)
        for host, origin in (
                ("git.corp.example", "ssh://git@git.corp.example:2222/example/repo"),
                ("acme.ghe.com", "acme@acme.ghe.com:example/repo.git"),
                ("named.example", "https://named.example:8443/example/repo.git")):
            with self.subTest(origin=origin):
                url = f"https://{host}/example/repo/pull/7"
                self.pulls(head=[{"url": url}], host=host, origin=origin)
                self.assert_refused(SOURCE, url)

    def ssh(self, **hostnames):
        """An `ssh` on PATH whose configuration names these hosts' HostName, and
        through which every host serves `origin`."""
        bindir = self.target.parent / "bin"
        bindir.mkdir(exist_ok=True)
        ssh = bindir / "ssh"
        origin = str(self.target.parent / "origin.git")
        ssh.write_text(f"#!{sys.executable}\nimport os, sys\n"
                       "if sys.argv[1] != '-G':\n"
                       "    os.execvp('git-upload-pack',"
                       f" ['git-upload-pack', {origin!r}])\n"
                       "host = sys.argv[-1].rpartition('@')[2]\n"
                       f"print('user git\\nhostname', {hostnames!r}[host])\n")
        ssh.chmod(0o755)
        return ssh

    def test_an_ssh_alias_of_github_is_asked_as_github(self):
        self.backlog()
        self.branch()
        self.ssh(work="github.com")
        url = "https://github.com/example/repo/pull/7"
        for origin in ("git@work:example/repo.git", "work:example/repo",
                       "[git@work:22]:example/repo.git",
                       "git@[work]:example/repo.git",
                       "ssh://git@work:22/example/repo.git"):
            with self.subTest(origin=origin):
                self.pulls(head=[{"url": url}], origin=origin)
                self.assert_refused(SOURCE, url)
        configured = self.ssh(work="ssh.github.com").rename(
            self.target.parent / "configured-ssh")
        self.git("config", "core.sshCommand", str(configured))
        self.assert_refused(SOURCE, url)

    def test_origins_fetch_and_push_repositories_are_both_asked(self):
        self.backlog()
        self.branch()
        self.github("pulls = [{'url': os.environ['PULL']}]"
                    " if asked['owner'] == os.environ['OWNER'] else []\n"
                    "print(json.dumps({'data': {'repository': {'ref':"
                    " {'associatedPullRequests': {'nodes': pulls}}}}}))\n",
                    origin="https://github.com/fork/repo.git")
        other = self.target.parent / "another.git"
        self.git("config", "remote.origin.url", "git@github.com:example/repo.git")
        self.git("init", "-q", "--bare", str(other))
        self.git("remote", "add", "origin", "https://gitlab.com/another/repo",
                 cwd=other)
        before = self.everything()
        for owner in ("example", "fork"):
            for selected in ({}, {"GIT_DIR": str(other)}):
                url = f"https://github.com/{owner}/repo/pull/7"
                with self.subTest(owner=owner, selected=selected):
                    with patch.dict(os.environ, selected, OWNER=owner, PULL=url):
                        code, said = self.take()
                    self.assertEqual(code, 1, said)
                    self.assertIn(url, said)
                    self.assertEqual(self.everything(), before)

    def test_the_repository_and_name_the_branch_is_published_as_are_asked(self):
        self.backlog()
        self.branch()
        fork = "https://github.com/someone/repo"
        url = "https://github.com/example/repo/pull/7"
        self.git("remote", "add", "fork", fork)
        settings = {"remote": f"branch.{SOURCE}.remote",
                    "merge": f"branch.{SOURCE}.merge",
                    "pushRemote": f"branch.{SOURCE}.pushRemote"}
        for name, configured, tracked in (
                ("renamed", {"remote": "fork", "merge": "refs/heads/renamed"}, False),
                ("renamed", {"remote": fork, "merge": "refs/heads/renamed"}, False),
                (SOURCE, {"pushRemote": "fork"}, False),
                (SOURCE, {}, True)):
            self.github(f"mine = (asked['owner'], asked['ref']) =="
                        f" ('someone', 'refs/heads/{name}')\n"
                        f"pulls = [{{'url': {url!r}}}] if mine else []\n"
                        "print(json.dumps({'data': {'repository': {'ref':"
                        " {'associatedPullRequests': {'nodes': pulls}}}}}))\n")
            with self.subTest(name=name, configured=configured, tracked=tracked):
                for key, value in configured.items():
                    self.git("config", settings[key], value)
                tracking = f"refs/remotes/fork/{SOURCE}"
                if tracked:
                    self.git("update-ref", tracking, SOURCE)
                self.assert_refused(url)
                for key in configured:
                    self.git("config", "--unset", settings[key])

    def test_without_gh_each_host_is_sent_only_its_own_token(self):
        self.backlog()
        self.branch()
        url, sent = "https://git.corp.example/example/repo/pull/7", []

        def answer(_, request, *args, **kwargs):
            sent.append((request.full_url,
                         request.get_header("Authorization")))
            return io.BytesIO(json.dumps({"data": {"repository": {"ref": {
                "associatedPullRequests": {"nodes": [{"url": url}]}}}}}).encode())
        tokens = {"GH_TOKEN": "cloud", "GH_ENTERPRISE_TOKEN": "server",
                  "GH_HOST": "git.corp.example"}
        for host, environ, expected, said in (
                ("git.corp.example", tokens,
                 [("https://git.corp.example/api/graphql", "Bearer server")], url),
                ("github.com", tokens,
                 [("https://api.github.com/graphql", "Bearer cloud")], url),
                ("acme.ghe.com", tokens,
                 [("https://api.acme.ghe.com/graphql", "Bearer cloud")], url),
                ("git.corp.example", tokens | {"GH_ENTERPRISE_TOKEN": ""}, [],
                 "GH_ENTERPRISE_TOKEN")):
            sent.clear()
            self.origin_pushes_to(f"https://{host}/example/repo")
            with self.subTest(host=host, expected=expected), \
                    patch.dict(os.environ, environ), \
                    patch.object(holophyte.pr.github, "GH", "no-such-gh"), \
                    patch("urllib.request.OpenerDirector.open", answer):
                self.assert_refused(said)
                self.assertEqual(sent, expected)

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
                    origin="git@github-like:example/repo.git")
        self.ssh(**{"github-like": "gitlab.com"})
        code, said = self.take()
        self.assertEqual(code, 0, said)

    def test_an_origin_on_another_forge_is_never_sent_the_github_token(self):
        self.backlog()
        self.branch()
        self.origin_pushes_to("https://gitlab.com/example/repo")
        sent = []
        with patch.dict(os.environ, {"GH_TOKEN": "dummy"}), \
                patch.object(holophyte.pr.github, "GH", "no-such-gh"), \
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
        self.ssh()
        self.github("", origin="git@work:example/repo.git")
        self.assert_refused("work", "ssh -G")

    def probed(self, answer):
        """The requests sent when an unknown origin host gives `answer`."""
        sent = []

        def reply(_, request, *args, **kwargs):
            sent.append(request)
            raise answer
        return sent, patch("urllib.request.OpenerDirector.open", reply)

    def test_an_unknown_host_that_may_be_github_enterprise_is_refused(self):
        self.backlog()
        self.branch()
        self.github("sys.exit('asked')\n",
                    origin="ssh://git@code.corp.example:2222/example/repo.git")
        self.ssh(**{"code.corp.example": "code.corp.example"})
        meta = "https://code.corp.example/api/v3/meta"
        for answer in (URLError("no route"),
                       HTTPError(meta, 401, "", {}, None),
                       HTTPError(meta, 302, "", {"Location": "/login"}, None),
                       HTTPError(meta, 404, "", {"X-GitHub-Request-Id": "1"}, None)):
            sent, patched = self.probed(answer)
            with self.subTest(answer=answer), patched:
                self.assert_refused("code.corp.example", "GH_HOST")
                self.assertEqual(sent, [meta])

    def test_an_unknown_host_without_githubs_api_is_taken(self):
        self.backlog()
        self.branch()
        self.github("sys.exit('asked')\n",
                    origin="https://code.corp.example:8443/example/repo.git")
        meta = "https://code.corp.example:8443/api/v3/meta"
        sent, patched = self.probed(HTTPError(meta, 404, "", {}, None))
        with patched:
            code, said = self.take()
        self.assertEqual((code, sent), (0, [meta]), said)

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

    def test_a_failed_placement_keeps_no_commit_of_a_branch_only_origin_holds(self):
        self.backlog()
        self.origin()
        self.push_elsewhere(SOURCE)
        self.worktrees.write_text("in the way\n")
        self.assert_refused("worktree add", "nothing changed")
        self.worktrees.unlink()
        (self.target / ".git" / "info" / "attributes").write_text("* filter=no\n")
        self.git("config", "filter.no.smudge", "false")
        self.git("config", "filter.no.required", "true")
        self.assert_refused("smudge filter", "nothing changed")
