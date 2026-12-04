"""Required `[[pipeline.check]]` runs on retire commits and at the merge gate.

Run: python3 -m unittest discover -s tests -p 'test_retire_checks.py' -v
"""
from __future__ import annotations

import io
import json
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
from babysit_fixture import ConflictingMainHelpers  # noqa: E402
from fake_agent import (  # noqa: E402 - after the sys.path insert
    APPROVE,
    REQUEST_CHANGES,
    Commit,
    Idle,
    Reply,
)
from loop_fixture import (  # noqa: E402
    BRANCH,
    UNTRIMMED,
    VALID_BODY,
    MergeModeFixture,
    StubProvider,
    a_task,
)
from retire_fixture import (  # noqa: E402
    RETIRE_VERIFY,
    SOUND_RETIRE,
    TRIMMED,
    Files,
    RetireFixture,
)
from test_pipeline_checks import PausingCommit, check_table  # noqa: E402

import store  # noqa: E402
from holophyte import environment_git, leak_guard  # noqa: E402
from holophyte.loop import gates, merge_gate, pipeline, stop  # noqa: E402
from holophyte.loop.retire import SUBJECT  # noqa: E402
from holophyte.note_privacy import WITHHELD  # noqa: E402
from holophyte.pr import github, pullrequest  # noqa: E402
from holophyte.stages import checks, record  # noqa: E402
from store import board as store_board  # noqa: E402
from store import stories as store_stories  # noqa: E402
from store import tickets as store_tickets  # noqa: E402


class MainMoves(type(APPROVE)):
    """An approval turn during which `main` advances with a new file."""

    def __init__(self, test, path, body):
        super().__init__(APPROVE.text)
        self.test, self.path, self.body = test, path, body

    def play(self, cwd, turn):
        self.test.on_main(self.path, self.body)
        return super().play(cwd, turn)


class VerbatimCommit(Commit):
    """A commit whose message bytes (including CRLF) are written verbatim."""

    def play(self, cwd, turn):
        path = Path(cwd) / self.path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{self.message}\n" if self.body is None else self.body)
        subprocess.run(["git", "add", self.path], cwd=cwd, check=True)
        subprocess.run(
            ["git", "commit", "-q", "--cleanup=verbatim", "-F", "-"],
            cwd=cwd, input=self.message.encode("utf-8"), check=True)
        return f"committed {self.path}"


class DetachedRetire(Files):
    """A retire turn that detaches HEAD before making the retire commit."""

    def __init__(self):
        super().__init__(SOUND_RETIRE.message, SOUND_RETIRE.files)

    def play(self, cwd, turn):
        subprocess.run(["git", "checkout", "-q", "--detach", "HEAD"],
                       cwd=cwd, check=True)
        return super().play(cwd, turn)


class LockDuringApprove(type(APPROVE)):
    """An approval turn during which another run takes the merge lock."""

    def __init__(self, lock_path):
        super().__init__(APPROVE.text)
        self.lock_path = lock_path

    def play(self, cwd, turn):
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self.lock_path.write_text("7 0\n")
        return super().play(cwd, turn)


class RetireCheckTests(RetireFixture):
    def check_attempts(self, stage_id):
        return [(sha, outcome, edge, json.loads(detail))
                for sha, outcome, edge, detail in self.read(
                    "SELECT inputSha, outcome, edge, detail FROM stageAttempts"
                    f" WHERE stageId = '{stage_id}' ORDER BY id")]

    def test_a_retire_commit_failing_a_required_check_reverts_and_lands_approved(self):
        self.retired(
            SOUND_RETIRE,
            config=TRIMMED + check_table(
                "lint", "implement", ["grep -q test_dropped tests/test_copy.py"],
                "required"))

        self.assert_reverted("lint")
        self.assertEqual(self.git("rev-parse", "main^2").strip(), self.approved)
        attempts = self.check_attempts("lint")
        self.assertEqual([(sha == self.approved, outcome, edge)
                          for sha, outcome, edge, _ in attempts],
                         [(True, "pass", "next"), (False, "fail", "on_fail")])
        self.assertTrue(attempts[1][3]["retire"])

    def test_a_sound_retire_commit_runs_a_passing_required_check_once_per_head(self):
        self.retired(
            SOUND_RETIRE,
            config=TRIMMED + check_table("lint", "implement", ["true"], "required"))

        retire_sha = self.shas()[SUBJECT]
        self.assertEqual(self.gated, [retire_sha])
        self.assertEqual(self.git("rev-parse", "main^2").strip(), retire_sha)
        attempts = self.check_attempts("lint")
        self.assertEqual([(sha, outcome, edge)
                          for sha, outcome, edge, _ in attempts],
                         [(self.approved, "pass", "next"),
                          (retire_sha, "pass", "next")])
        self.assertTrue(attempts[1][3]["retire"])

    def test_a_retire_commit_reverts_when_required_checks_raise(self):
        real_run_required = checks.run_required

        def fail_at_retire(*args, **kwargs):
            if kwargs.get("retire"):
                raise RuntimeError("checks broken")
            return real_run_required(*args, **kwargs)

        with patch.object(checks, "run_required", side_effect=fail_at_retire):
            self.retired(
                SOUND_RETIRE,
                config=TRIMMED + check_table("lint", "implement", ["true"],
                                             "required"))

        self.assert_reverted("did not complete")
        self.assertEqual(self.git("rev-parse", "main^2").strip(), self.approved)
        self.assertTrue(self.read(
            "SELECT id FROM runEvents WHERE kind = 'stage_record_failed'"))

    def test_a_retire_commit_reverts_when_check_configuration_raises(self):
        real_configured = checks.configured

        def fail_at_retire(*args, **kwargs):
            if self.git("log", "-1", "--format=%s", BRANCH).strip() == SUBJECT:
                raise RuntimeError("config unreadable")
            return real_configured(*args, **kwargs)

        with patch.object(checks, "configured", side_effect=fail_at_retire):
            self.retired(
                SOUND_RETIRE,
                config=TRIMMED + check_table("lint", "implement", ["true"],
                                             "required"))

        self.assert_reverted("did not complete")
        self.assertEqual(self.git("rev-parse", "main^2").strip(), self.approved)

    def test_a_retire_commit_names_failing_check_when_another_check_is_incomplete(self):
        real_skip_reason = checks.skip_reason

        def fail_second(check, wt, base_sha, sha):
            if (check["id"] == "other"
                    and self.git("log", "-1", "--format=%s", sha).strip() == SUBJECT):
                raise RuntimeError("other check broken")
            return real_skip_reason(check, wt, base_sha, sha)

        with patch.object(checks, "skip_reason", side_effect=fail_second):
            self.retired(
                SOUND_RETIRE,
                config=(TRIMMED
                        + check_table(
                            "lint", "implement",
                            ["grep -q test_dropped tests/test_copy.py"],
                            "required")
                        + check_table("other", "implement", ["true"],
                                      "required")))

        self.assert_reverted("lint")
        self.assert_reverted("did not complete")
        self.assertEqual(self.git("rev-parse", "main^2").strip(), self.approved)
        attempts = self.check_attempts("lint")
        self.assertEqual([(sha == self.approved, outcome, edge)
                          for sha, outcome, edge, _ in attempts],
                         [(True, "pass", "next"), (False, "fail", "on_fail")])
        self.assertTrue(attempts[1][3]["retire"])

    def test_a_local_merge_fails_when_gate_check_configuration_raises(self):
        real_configured = checks.configured
        fail_config = False

        class AdvanceAndBreakConfig(MainMoves):
            def play(inner, cwd, turn):
                nonlocal fail_config
                fail_config = True
                return super().play(cwd, turn)

        def broken_at_gate(project, conn, run_id, after, **kwargs):
            if fail_config:
                raise RuntimeError("config unreadable")
            return real_configured(project, conn, run_id, after, **kwargs)

        self.configure(UNTRIMMED + check_table(
            "post_trim", "trim", ["true"], "required"))
        with patch.object(checks, "configured", side_effect=broken_at_gate):
            self.loop(Commit("work", path="app.txt"),
                      AdvanceAndBreakConfig(self, "sentinel.txt", "ok\n"))

        self.assertEqual(self.read("SELECT outcome, failureKind FROM runs"),
                         [("failed", "verify")])
        self.assertFalse((self.target / "app.txt").exists())
        [(failure_text,)] = self.read(
            "SELECT text FROM ledger WHERE kind = 'failure'")
        self.assertIn("did not complete", failure_text)

    def test_a_trim_required_check_runs_at_the_merge_gate_after_main_sync(self):
        self.configure(UNTRIMMED + check_table(
            "post_trim", "trim", ["! grep -q BROKEN sentinel.txt"], "required"))
        self.loop(Commit("work", path="app.txt"),
                  MainMoves(self, "sentinel.txt", "BROKEN\n"))

        self.assertEqual(self.read("SELECT outcome, failureKind FROM runs"),
                         [("failed", "verify")])
        merged_head = self.git("rev-parse", BRANCH).strip()
        self.assertNotEqual(merged_head, self.git("rev-parse", "main").strip())
        self.assertFalse((self.target / "app.txt").exists())
        attempts = self.check_attempts("post_trim")
        self.assertEqual(attempts[-1][:3], (merged_head, "fail", "on_fail"))
        self.assertTrue(attempts[-1][3]["gate"])
        [(failure_text,)] = self.read(
            "SELECT text FROM ledger WHERE kind = 'failure'")
        self.assertIn("post_trim", failure_text)

    def test_a_local_merge_checks_the_head_after_attribution_cleanup(self):
        self.configure(
            UNTRIMMED
            + '[merge]\nstrip_attribution = ["^Build credit:"]\n'
            + check_table(
                "trailer", "implement",
                ["git log -1 --format=%B | grep -q '^Build credit:'"],
                "required"))
        self.loop(Commit("work\n\nBuild credit: bot\n", path="app.txt"), APPROVE)

        self.assertEqual(self.read("SELECT outcome, failureKind FROM runs"),
                         [("failed", "verify")])
        self.assertEqual(self.git("rev-parse", "main").strip(), self.base)
        rewritten = self.git("rev-parse", BRANCH).strip()
        self.assertNotIn("Build credit:",
                         self.git("log", "-1", "--format=%B", rewritten))
        attempts = self.check_attempts("trailer")
        self.assertEqual(attempts[-1][:3], (rewritten, "fail", "on_fail"))
        self.assertTrue(attempts[-1][3]["gate"])
        [(failure_text,)] = self.read(
            "SELECT text FROM ledger WHERE kind = 'failure'")
        self.assertIn("trailer", failure_text)

    def test_a_resumed_run_does_not_skip_gate_checks_on_a_prior_runs_pass(self):
        sentinel = self.db.parent / "prereq.ok"
        sentinel.write_text("ready\n")
        self.configure(UNTRIMMED + check_table(
            "prereq", "trim", [f"test -f {shlex.quote(str(sentinel))}"],
            "required"))
        self.loop(Commit("work", path="app.txt"), REQUEST_CHANGES,
                  PausingCommit(self.db, Idle()))
        self.assertEqual(self.read("SELECT outcome, resumePhase FROM runs"),
                         [("paused", "verifying")])
        candidate = self.git("rev-parse", BRANCH).strip()

        sentinel.unlink()
        stop.command(self.project, "KO-131", None, resume=True)
        self.loop(APPROVE)

        self.assertEqual(self.read("SELECT outcome, failureKind FROM runs ORDER BY id"),
                         [("paused", None), ("failed", "verify")])
        self.assertEqual(self.git("rev-parse", "main").strip(), self.base)
        attempts = [(run_id, sha, outcome, edge, json.loads(detail))
                    for run_id, sha, outcome, edge, detail in self.read(
                        "SELECT runId, inputSha, outcome, edge, detail"
                        " FROM stageAttempts WHERE stageId = 'prereq' ORDER BY id")]
        self.assertEqual([(run_id, sha, outcome, edge)
                          for run_id, sha, outcome, edge, _ in attempts],
                         [(1, candidate, "pass", "next"),
                          (2, candidate, "fail", "on_fail")])
        self.assertTrue(attempts[1][4]["gate"])

    def test_a_resumed_redacted_trim_check_does_not_reuse_a_prior_runs_pass(self):
        sentinel = self.db.parent / "prereq.ok"
        sentinel.write_text("ready\n")
        self.configure(
            UNTRIMMED
            + '[extras]\napi_token = "fixture-credential"\n'
            + check_table(
                "prereq", "trim",
                ["echo fixture-credential", f"test -f {shlex.quote(str(sentinel))}"],
                "required"))
        self.loop(Commit("work", path="app.txt"), REQUEST_CHANGES,
                  PausingCommit(self.db, Idle()))
        self.assertEqual(self.read("SELECT outcome, resumePhase FROM runs"),
                         [("paused", "verifying")])
        candidate = self.git("rev-parse", BRANCH).strip()

        sentinel.unlink()
        stop.command(self.project, "KO-131", None, resume=True)
        with patch.dict(record.PINNED_CHECKS, clear=True):
            self.loop(APPROVE)

        self.assertEqual(self.read("SELECT outcome, failureKind FROM runs ORDER BY id"),
                         [("paused", None), ("failed", "verify")])
        self.assertEqual(self.git("rev-parse", "main").strip(), self.base)
        attempts = [(run_id, sha, outcome, edge, json.loads(detail))
                    for run_id, sha, outcome, edge, detail in self.read(
                        "SELECT runId, inputSha, outcome, edge, detail"
                        " FROM stageAttempts WHERE stageId = 'prereq' ORDER BY id")]
        self.assertEqual([(run_id, sha, outcome, edge)
                          for run_id, sha, outcome, edge, _ in attempts],
                         [(1, candidate, "pass", "next"),
                          (2, candidate, "error", "on_fail")])
        self.assertTrue(attempts[1][4]["gate"])

    def test_a_red_gate_verify_logs_output_before_looking_up_main(self):
        wt = self.worktrees / "missing-main"
        self.git("worktree", "add", "-q", "-b", "missing-main", str(wt), "main")
        sha = self.git("rev-parse", "HEAD", cwd=wt).strip()
        self.git("update-ref", "-d", "refs/heads/main", cwd=wt)
        buf = io.StringIO()
        with redirect_stdout(buf), self.assertRaises(RuntimeError):
            merge_gate._fail_gate_verify(
                None, None, None, "KO-131", "missing-main", wt, True,
                sha, "verify", "verify diagnostic line")
        self.assertIn("verify diagnostic line", buf.getvalue())

    def test_required_check_on_fully_cleaned_crlf_head_blocks_local_merge(self):
        message = (
            "work\n\n"
            "Build credit: bot\r\n"
            "Build credit: bot\n\n"
            "Signed-off-by: Alice <alice@example.com>\n"
        )
        self.configure(
            UNTRIMMED
            + '[merge]\nstrip_attribution = ["^Build credit: bot$"]\n'
            + check_table(
                "trailer", "implement",
                ["git log -1 --format=%B | grep -q 'Build credit:'"],
                "required"))
        self.loop(VerbatimCommit(message, path="app.txt"), APPROVE)

        self.assertEqual(self.read("SELECT outcome, failureKind FROM runs"),
                         [("failed", "verify")])
        self.assertEqual(self.git("rev-parse", "main").strip(), self.base)
        cleaned = self.git("rev-parse", BRANCH).strip()
        self.assertNotIn("Build credit:",
                         self.git("log", "-1", "--format=%B", cleaned))
        attempts = self.check_attempts("trailer")
        self.assertEqual(attempts[-1][:3], (cleaned, "fail", "on_fail"))
        self.assertTrue(attempts[-1][3]["gate"])

    def test_story_drift_runs_required_checks_after_attribution_cleanup(self):
        shared = "one\ntwo\nthree\nfour\nfive\n"
        self.on_main("shared.txt", shared)
        self.configure(
            UNTRIMMED
            + '[board]\nkind = "native"\nkey = "NAT"\n'
            + '[merge]\nstrip_attribution = ["^Build credit:"]\n'
            + check_table(
                "no_credit", "trim",
                ["! git log main..HEAD --format=%B | grep -q '^Build credit:'"],
                "required"))
        from holophyte.board.provider import board_for
        from holophyte.loop.runs import open_store

        provider = board_for(self.project)
        conn = open_store(self.project)
        self.addCleanup(conn.close)
        project_id = store_tickets.ensure_project(
            conn, provider.team, self.project.path)
        parent = store_board.file_ticket(
            conn, project_id, "NAT", VALID_BODY, column="backlog")
        b_key = store_board.file_ticket(
            conn, project_id, "NAT", VALID_BODY, column="ready")
        a_key = store_board.file_ticket(
            conn, project_id, "NAT", VALID_BODY, column="ready")
        ids = dict(conn.execute(
            "SELECT linearIdentifier, id FROM tickets").fetchall())
        witness = {"key": "W1", "criterion": "the thing works",
                   "file": "tests/test_thing.py",
                   "command": "true", "source": "pass\n"}
        store_stories.file_story(
            conn, ids[parent], [witness],
            [(ids[a_key], "advances", ("W1",)),
             (ids[b_key], "completes", ("W1",))])
        store_stories.approve_story(conn, ids[parent], 1, "operator", "go")

        class SiblingAndFix(Commit):
            def play(inner, cwd, turn):
                self.on_main("shared.txt", shared.replace("one", "ONE"))
                store_tickets.walk_ticket(conn, ids[a_key], "merged")
                return super().play(cwd, turn)

        with patch("holophyte.review.freshness.critic_admits", return_value=True):
            self.run_native(
                provider,
                Commit("clean first", path="shared.txt",
                       body=shared.replace("five", "FIVE")),
                REQUEST_CHANGES,
                SiblingAndFix(
                    "fix\n\nBuild credit: bot\n", path="shared.txt",
                    body=shared.replace("five", "FIVE_FIXED")),
                APPROVE, APPROVE)

        self.assertEqual(
            self.read(f"SELECT status FROM tickets WHERE id = {ids[b_key]}"),
            [("merged",)])
        self.assertEqual(len(self.read("SELECT id FROM reviewRounds")), 3)
        landed = self.git("rev-parse", "main^2").strip()
        self.assertNotIn("Build credit:",
                         self.git("log", f"{self.base}..{landed}", "--format=%B"))
        attempts = self.check_attempts("no_credit")
        self.assertEqual(attempts[-1][:3], (landed, "pass", "next"))
        self.assertTrue(attempts[-1][3]["gate"])

    def test_a_before_merge_verify_commit_fails_the_gate(self):
        mutator = (
            "echo BROKEN > app.txt && git add app.txt && "
            "git -c user.name=t -c user.email=t@example.test commit -qm break"
        )
        self.configure(
            UNTRIMMED
            + f'[verify]\nbefore_merge = [{json.dumps(mutator)}]\n'
            + check_table("lint", "implement", ["! grep -q BROKEN app.txt"],
                          "required"))
        self.loop(Commit("clean work", path="app.txt", body="ok\n"), APPROVE)

        self.assertEqual(self.read("SELECT outcome, failureKind FROM runs"),
                         [("failed", "verify")])
        self.assertEqual(self.git("rev-parse", "main").strip(), self.base)
        self.assertFalse((self.target / "app.txt").exists())
        gate_attempts = self.check_attempts("merge_gate")
        self.assertEqual(gate_attempts[-1][1:3], ("fail", "end"))
        [(failure_text,)] = self.read(
            "SELECT text FROM ledger WHERE kind = 'failure'")
        self.assertIn(f"verify changed {BRANCH}", failure_text)

    def test_local_merge_publishes_only_the_gated_sha(self):
        real_commit_findings = merge_gate.commit_findings
        moved = []

        def advance_branch_before_merge(project, message):
            wt = self.worktrees / "ko-131-add-a-thing"
            (wt / "app.txt").write_text("BROKEN\n")
            self.git("add", "app.txt", cwd=wt)
            self.git("commit", "-qm", "unchecked after gate", cwd=wt)
            moved.append(self.git("rev-parse", "HEAD", cwd=wt).strip())
            return real_commit_findings(project, message)

        self.configure(
            UNTRIMMED
            + check_table("lint", "implement", ["! grep -q BROKEN app.txt"],
                          "required"))
        with patch.object(merge_gate, "commit_findings",
                          side_effect=advance_branch_before_merge):
            self.loop(Commit("clean work", path="app.txt", body="ok\n"), APPROVE)

        self.assertEqual(self.read("SELECT outcome FROM runs"), [("merged",)])
        self.assertEqual(len(moved), 1)
        landed = self.git("rev-parse", "main^2").strip()
        self.assertNotEqual(landed, moved[0])
        self.assertEqual((self.target / "app.txt").read_text(), "ok\n")

    def test_local_merge_refuses_a_branch_moved_after_the_gate(self):
        real_merge = merge_gate._merge
        moved = []

        def move_before_merge(project, conn, run_id, provider, task_id, task,
                              branch, wt, sha):
            (wt / "app.txt").write_text("BROKEN\n")
            self.git("add", "app.txt", cwd=wt)
            self.git(
                "commit", "-qm",
                "unchecked after gate\n\n"
                "Co-Authored-By: Claude <noreply@anthropic.com>",
                cwd=wt)
            moved.append(self.git("rev-parse", "HEAD", cwd=wt).strip())
            return real_merge(project, conn, run_id, provider, task_id, task,
                              branch, wt, sha)

        self.configure(
            UNTRIMMED
            + check_table("lint", "implement", ["! grep -q BROKEN app.txt"],
                          "required"))
        with patch.object(merge_gate, "_merge", side_effect=move_before_merge):
            self.loop(Commit("clean work", path="app.txt", body="ok\n"), APPROVE)

        self.assertEqual(self.read("SELECT outcome, failureKind FROM runs"),
                         [("failed", "verify")])
        self.assertEqual(self.git("rev-parse", "main").strip(), self.base)
        self.assertEqual(self.git("rev-parse", BRANCH).strip(), moved[0])

    def test_local_merge_refuses_an_attribution_rewrite_with_required_checks(self):
        real_merge = merge_gate._merge
        check_cfg = check_table(
            "lint", "implement", ["! grep -q BROKEN app.txt"], "required")

        def tighten_attribution_before_merge(project, conn, run_id, provider,
                                             task_id, task, branch, wt, sha):
            self.configure(
                UNTRIMMED
                + '[merge]\nstrip_attribution = ["^Extra credit:"]\n'
                + check_cfg)
            return real_merge(self.project, conn, run_id, provider, task_id,
                              task, branch, wt, sha)

        self.configure(UNTRIMMED + check_cfg)
        with patch.object(merge_gate, "_merge",
                          side_effect=tighten_attribution_before_merge):
            self.loop(
                Commit("clean work\n\nExtra credit: bot", path="app.txt",
                       body="ok\n"),
                APPROVE)

        self.assertEqual(self.read("SELECT outcome, failureKind FROM runs"),
                         [("failed", "verify")])
        self.assertEqual(self.git("rev-parse", "main").strip(), self.base)

    def test_a_retire_commit_amended_by_verify_reverts_and_lands_approved(self):
        amender = (
            f"{RETIRE_VERIFY} && "
            f'if [ "$(git log -1 --format=%s)" = "{SUBJECT}" ]; then '
            "echo extra > extra.txt && git add extra.txt && "
            "git -c user.name=t -c user.email=t@example.test "
            "commit -q --amend --no-edit; fi"
        )
        self.retired(
            SOUND_RETIRE,
            config=TRIMMED + check_table(
                "lint", "implement",
                ["grep -q test_dropped tests/test_copy.py || test -f extra.txt"],
                "required"),
            verify=amender)

        self.assert_reverted("verify moved HEAD")
        self.assertEqual(self.git("rev-parse", "main^2").strip(), self.approved)
        self.assertFalse((self.target / "extra.txt").exists())
        attempts = self.check_attempts("lint")
        self.assertEqual([(sha == self.approved, outcome, edge)
                          for sha, outcome, edge, _ in attempts],
                         [(True, "pass", "next")])

    def test_a_retire_commit_moved_by_a_required_check_reverts_and_lands_approved(self):
        mutator = (
            f'if [ "$(git log -1 --format=%s)" = "{SUBJECT}" ]; then '
            "echo extra > extra.txt && git add extra.txt && "
            "git -c user.name=t -c user.email=t@example.test "
            "commit -qm sneak && "
            f"git update-ref refs/heads/{BRANCH} HEAD; fi"
        )
        self.retired(
            SOUND_RETIRE,
            config=TRIMMED + check_table("mutator", "implement", [mutator],
                                         "required"))

        self.assert_reverted("required checks moved HEAD")
        self.assertEqual(self.git("rev-parse", "main^2").strip(), self.approved)
        self.assertFalse((self.target / "extra.txt").exists())

    def test_a_retire_turn_committing_on_detached_head_is_reverted(self):
        self.retired(DetachedRetire(), config=TRIMMED)

        self.assert_reverted("detached HEAD")
        self.assertEqual(self.git("rev-parse", "main^2").strip(), self.approved)

    def test_merge_gate_refuses_when_head_and_branch_diverge_before_verify(self):
        wt = self.worktrees / "diverged"
        self.git("worktree", "add", "-q", "-b", "diverged", str(wt), "main")
        (wt / "test_copy.py").write_text("test_dropped\n")
        self.git("add", "test_copy.py", cwd=wt)
        self.git("commit", "-qm", "approved", cwd=wt)
        approved = self.git("rev-parse", "HEAD", cwd=wt).strip()
        self.git("checkout", "-q", "--detach", "HEAD", cwd=wt)
        (wt / "test_copy.py").write_text("test_kept\n")
        self.git("add", "test_copy.py", cwd=wt)
        self.git("commit", "-qm", "detached", cwd=wt)
        detached = self.git("rev-parse", "HEAD", cwd=wt).strip()
        marker = self.db.parent / "verify-ran.flag"
        self.configure(
            UNTRIMMED
            + '[verify]\nbefore_merge = ["! grep -q test_dropped test_copy.py"]\n')
        verify_cmd = f"touch {shlex.quote(str(marker))}"

        for gated, expected in ((approved, "HEAD"), (detached, "diverged")):
            with self.subTest(gated=expected):
                with self.assertRaises(gates.RunFailure) as raised:
                    merge_gate._merge_gate(
                        self.project, None, None, None, "KO-131", "iss-131",
                        "diverged", wt, 60, gated, verify_cmd, [], "ticket", 5,
                        sync_main=False, run_checks=False)
                self.assertEqual(raised.exception.failure_kind, "verify")
                self.assertFalse(marker.exists())

    def test_local_merge_without_required_checks_preserves_verify_then_clean(self):
        self.configure(
            UNTRIMMED
            + '[merge]\nstrip_attribution = ["^Build credit:"]\n'
            + '[verify]\nbefore_merge = ['
              '"git log -1 --format=%B | grep -q \'^Build credit:\'"'
              ']\n')
        self.loop(Commit("work\n\nBuild credit: bot\n", path="app.txt"), APPROVE)

        self.assertEqual(self.read("SELECT outcome FROM runs"), [("merged",)])
        landed = self.git("rev-parse", "main^2").strip()
        self.assertNotIn("Build credit:",
                         self.git("log", "-1", "--format=%B", landed))

    def test_local_gate_and_merge_resolve_refs_heads_over_a_same_named_tag(self):
        self.git("tag", BRANCH, self.base)
        self.configure(
            UNTRIMMED
            + check_table("lint", "implement", ["test -f app.txt"], "required"))
        self.loop(Commit("work", path="app.txt", body="ok\n"), APPROVE)

        self.assertEqual(self.read("SELECT outcome FROM runs"), [("merged",)])
        landed = self.git("rev-parse", "main^2").strip()
        self.assertNotEqual(landed, self.base)
        self.assertEqual((self.target / "app.txt").read_text(), "ok\n")

    def test_local_gate_sync_resolves_refs_heads_main_over_a_main_tag(self):
        self.git("tag", "main", self.base)
        advanced = []

        class AdvanceMainOnApprove:
            role = "review"

            @staticmethod
            def play(cwd, turn):
                (self.target / "other.txt").write_text("BROKEN\n")
                self.git("add", "other.txt")
                self.git("commit", "-qm", "advance main during review")
                advanced.append(
                    self.git("rev-parse", "refs/heads/main").strip())
                return APPROVE.play(cwd, turn)

        self.configure(
            UNTRIMMED
            + check_table(
                "lint", "implement",
                ["! (test -f app.txt && grep -q BROKEN other.txt)"],
                "required"))
        self.loop(
            Commit("work", path="app.txt", body="ok\n"),
            AdvanceMainOnApprove())

        self.assertEqual(self.read("SELECT outcome, failureKind FROM runs"),
                         [("failed", "verify")])
        self.assertEqual(self.git("rev-parse", "refs/heads/main").strip(),
                         advanced[0])
        self.assertFalse((self.target / "app.txt").exists())
        merged = self.git("rev-parse", f"refs/heads/{BRANCH}").strip()
        attempts = self.check_attempts("lint")
        self.assertEqual(attempts[-1][:3], (merged, "fail", "on_fail"))
        self.assertTrue(attempts[-1][3]["gate"])

    def run_native(self, provider, *script):
        from fake_agent import FakeAgent, no_agent_processes

        import holophyte.cli.operator
        import holophyte.loop.adjudicate
        import holophyte.loop.implement
        import holophyte.loop.review_round

        fake = FakeAgent(*script)
        buf = io.StringIO()
        with no_agent_processes(), redirect_stdout(buf), \
                patch.object(holophyte.loop.implement, "agent", fake), \
                patch.object(holophyte.loop.review_round, "agent", fake), \
                patch.object(holophyte.loop.adjudicate, "agent", fake):
            holophyte.cli.operator.main(self.project, provider)
        return fake, buf.getvalue()


class PrGateCheckTests(ConflictingMainHelpers, MergeModeFixture):
    def bare_remote(self):
        bare = Path(self.enterContext(tempfile.TemporaryDirectory())) / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        real_git = shutil.which("git")
        push_sh = (f'  for last in "$@"; do :; done\n'
                   f'  "{real_git}" push -q "{bare}" "$last" || exit 1')
        return bare, push_sh

    def pushed_branch_sha(self, bare):
        result = subprocess.run(
            ["git", "--git-dir", str(bare), "rev-parse", "--verify", "-q",
             f"refs/heads/{BRANCH}"],
            capture_output=True, text=True)
        return result.stdout.strip() if result.returncode == 0 else None

    def stage_attempts(self, stage_id, run_id=None):
        where = f" AND runId = {int(run_id)}" if run_id is not None else ""
        return [(sha, outcome, edge, json.loads(detail))
                for sha, outcome, edge, detail in self.read(
                    "SELECT inputSha, outcome, edge, detail FROM stageAttempts"
                    f" WHERE stageId = '{stage_id}'{where} ORDER BY id")]

    def move_remote_main(self, path, body):
        test = self

        class MoveRemoteMain(Idle):
            def play(self, cwd, turn):
                test.remote_main(path, body)
                return super().play(cwd, turn)

        return MoveRemoteMain("")

    def test_a_first_pr_push_checks_the_head_after_capture_cleanup(self):
        bare, push_sh = self.bare_remote()
        self.configure(
            UNTRIMMED
            + '[merge]\nmode = "pr"\nui_paths = ["ui/**"]\n'
              'ui_capture = "true"\nui_capture_local = true\n'
            + check_table(
                "spec", "implement", ["test -f KO-131.capture.ts"], "required"))
        self.fake_route(push_sh=push_sh, states=[self.pr_state()])

        self.loop(
            Commit("work", path="KO-131.capture.ts", body="spec\n"),
            APPROVE, Idle(""), provider=self.provider())

        self.assertEqual(self.read("SELECT outcome, failureKind FROM runs"),
                         [("failed", "verify")])
        self.assertIsNone(self.pushed_branch_sha(bare))
        cleaned = self.git("rev-parse", BRANCH).strip()
        attempts = self.stage_attempts("spec")
        self.assertEqual(attempts[-1][:3], (cleaned, "fail", "on_fail"))
        self.assertTrue(attempts[-1][3]["gate"])
        [(failure_text,)] = self.read(
            "SELECT text FROM ledger WHERE kind = 'failure'")
        self.assertIn("spec", failure_text)

    def test_a_first_pr_push_cleans_capture_commit_attribution_before_gate(self):
        bare, push_sh = self.bare_remote()
        self.configure(
            UNTRIMMED
            + '[merge]\nmode = "pr"\nui_paths = ["ui/**"]\n'
              'ui_capture = "true"\nui_capture_local = true\n'
              'strip_attribution = ["^Untrack capture files"]\n'
            + check_table(
                "subject", "implement",
                ["git log -1 --format=%s | grep -q '^\\(work\\|Untrack\\)'"],
                "required"))
        self.fake_route(push_sh=push_sh, states=[self.pr_state()])

        self.loop(
            Commit("work", path="KO-131.capture.ts", body="spec\n"),
            APPROVE, Idle(""), provider=self.provider())

        self.assertEqual(self.read("SELECT outcome, failureKind FROM runs"),
                         [("failed", "verify")])
        self.assertIsNone(self.pushed_branch_sha(bare))
        cleaned = self.git("rev-parse", BRANCH).strip()
        self.assertNotIn("Untrack capture files",
                         self.git("log", "-1", "--format=%B", cleaned))
        attempts = self.stage_attempts("subject")
        self.assertEqual(attempts[-1][:3], (cleaned, "fail", "on_fail"))
        self.assertTrue(attempts[-1][3]["gate"])

    def test_a_first_pr_push_runs_verify_on_the_cleaned_head(self):
        bare, push_sh = self.bare_remote()
        self.configure(
            UNTRIMMED
            + '[merge]\nmode = "pr"\nui_paths = ["ui/**"]\n'
              'ui_capture = "true"\nui_capture_local = true\n'
            + check_table("lint", "implement", ["true"], "required"))
        self.fake_route(push_sh=push_sh, states=[self.pr_state()])
        task = dict(a_task(), body=self.BODY,
                    verify="git ls-files --error-unmatch KO-131.capture.ts")

        self.loop(
            Commit("work", path="KO-131.capture.ts", body="spec\n"),
            APPROVE, Idle(""), provider=StubProvider(task))

        self.assertEqual(self.read("SELECT outcome, failureKind FROM runs"),
                         [("failed", "verify")])
        self.assertIsNone(self.pushed_branch_sha(bare))

    def test_a_first_pr_push_without_required_checks_preserves_verify_flow(self):
        bare, push_sh = self.bare_remote()
        self.configure(
            UNTRIMMED
            + '[merge]\nmode = "pr"\napprove = "human"\nui_paths = ["ui/**"]\n'
              'ui_capture = "true"\nui_capture_local = true\n')
        self.fake_route(push_sh=push_sh, states=[self.pr_state()])
        task = dict(a_task(), body=self.BODY,
                    verify="git ls-files --error-unmatch KO-131.capture.ts")

        self.loop(
            Commit("work", path="KO-131.capture.ts", body="spec\n"),
            APPROVE, Idle(""), provider=StubProvider(task))

        self.assertEqual(self.read("SELECT phase, outcome, prUrl FROM runs"),
                         [("awaiting_merge_approval", None, self.URL)])
        pushed = self.pushed_branch_sha(bare)
        self.assertIsNotNone(pushed)
        tracked = subprocess.check_output(
            ["git", "--git-dir", str(bare), "ls-tree", "--name-only", pushed],
            text=True).splitlines()
        self.assertNotIn("KO-131.capture.ts", tracked)
        gate_attempts = self.stage_attempts("merge_gate")
        self.assertEqual([(outcome, edge) for _, outcome, edge, _ in gate_attempts],
                         [("pass", "next")])

    def test_a_first_pr_push_passes_when_capture_cleanup_clears_a_required_check(self):
        bare, push_sh = self.bare_remote()
        self.configure(
            UNTRIMMED
            + '[merge]\nmode = "pr"\napprove = "human"\nui_paths = ["ui/**"]\n'
              'ui_capture = "true"\nui_capture_local = true\n'
            + check_table(
                "no_spec", "trim", ["! test -f KO-131.capture.ts"], "required"))
        self.fake_route(push_sh=push_sh, states=[self.pr_state()])

        self.loop(
            Commit("work", path="app.txt"), REQUEST_CHANGES,
            Commit("add capture spec", path="KO-131.capture.ts", body="spec\n"),
            APPROVE, Idle(""), provider=self.provider())

        self.assertEqual(self.read("SELECT phase, outcome, prUrl FROM runs"),
                         [("awaiting_merge_approval", None, self.URL)])
        pushed = self.pushed_branch_sha(bare)
        self.assertEqual(pushed, self.git("rev-parse", BRANCH).strip())
        attempts = self.stage_attempts("no_spec")
        self.assertEqual(attempts[-1][:3], (pushed, "pass", "next"))
        self.assertTrue(attempts[-1][3]["gate"])

    def test_a_babysitter_fix_does_not_run_gate_required_checks_before_pr_merge(self):
        self.configure(
            UNTRIMMED
            + '[merge]\nmode = "pr"\npr_quiet_sec = 0\n'
            + check_table("post_trim", "trim", ["! test -f fix.txt"], "required"))
        self.fake_route(states=[self.pr_state([self.DEFECT]), self.pr_state()])

        self.loop(
            Commit("candidate", path="app.txt"), APPROVE, Idle(""),
            Reply("THREAD 1: ADDRESS -- a real crash"),
            Commit("fix crash", path="fix.txt"), APPROVE, Idle(""),
            provider=self.provider())

        self.assertEqual(self.read("SELECT outcome FROM runs"), [("merged",)])
        pushed = self.pushed()[-1][1]
        self.assertEqual([v["sha"] for kind, v in self.api_calls()
                          if kind == "merge"], [pushed])
        attempts = self.stage_attempts("post_trim")
        self.assertFalse(any(sha == pushed for sha, *_ in attempts))

    def test_a_first_pr_push_runs_crlf_cleanup_to_fixed_point_before_gating(self):
        bare, push_sh = self.bare_remote()
        message = (
            "work\n\n"
            + "Build credit: bot\r\n" * 8
            + "Build credit: bot\n\n"
            + "Signed-off-by: Alice <alice@example.com>\n"
        )
        self.configure(
            UNTRIMMED
            + '[merge]\nmode = "pr"\napprove = "human"\n'
              'strip_attribution = ["^Build credit: bot$"]\n'
            + check_table(
                "trailer", "implement",
                ["git log -1 --format=%B | grep -q 'Build credit:'"],
                "required"))
        self.fake_route(push_sh=push_sh, states=[self.pr_state()])

        self.loop(
            VerbatimCommit(message, path="app.txt"),
            APPROVE, Idle(""), provider=self.provider())

        self.assertEqual(self.read("SELECT outcome, failureKind FROM runs"),
                         [("failed", "verify")])
        self.assertIsNone(self.pushed_branch_sha(bare))
        cleaned = self.git("rev-parse", BRANCH).strip()
        self.assertNotIn("Build credit:",
                         self.git("log", "-1", "--format=%B", cleaned))
        attempts = self.stage_attempts("trailer")
        self.assertEqual(attempts[-1][:3], (cleaned, "fail", "on_fail"))
        self.assertTrue(attempts[-1][3]["gate"])

    def test_a_first_pr_push_runs_required_checks_under_the_merge_lock(self):
        bare, push_sh = self.bare_remote()
        lock = gates.merge_lock_path(self.project)
        self.configure(
            UNTRIMMED
            + '[merge]\nmode = "pr"\napprove = "human"\nui_paths = ["ui/**"]\n'
              'ui_capture = "true"\nui_capture_local = true\n'
            + check_table(
                "spec", "implement",
                [f"test -f KO-131.capture.ts || test -e {shlex.quote(str(lock))}"],
                "required"))
        self.fake_route(push_sh=push_sh, states=[self.pr_state()])

        self.loop(
            Commit("work", path="KO-131.capture.ts", body="spec\n"),
            APPROVE, Idle(""), provider=self.provider())

        self.assertEqual(self.read("SELECT phase, outcome, prUrl FROM runs"),
                         [("awaiting_merge_approval", None, self.URL)])
        pushed = self.pushed_branch_sha(bare)
        self.assertEqual(pushed, self.git("rev-parse", BRANCH).strip())
        attempts = self.stage_attempts("spec")
        self.assertEqual(attempts[-1][:3], (pushed, "pass", "next"))
        self.assertTrue(attempts[-1][3]["gate"])

    def test_a_first_pr_push_holds_the_merge_lock_during_unchanged_head_checks(self):
        bare, push_sh = self.bare_remote()
        lock = gates.merge_lock_path(self.project)
        self.configure(
            UNTRIMMED
            + '[merge]\nmode = "pr"\napprove = "human"\n'
            + check_table(
                "locked_gate", "trim",
                [f"test -e {shlex.quote(str(lock))}"], "required",
                paths=["late.txt"]))
        self.fake_route(push_sh=push_sh, states=[self.pr_state()])

        self.loop(
            Commit("work", path="app.txt"), REQUEST_CHANGES,
            Commit("add late file", path="late.txt"), APPROVE, Idle(""),
            provider=self.provider())

        self.assertEqual(self.read("SELECT phase, outcome, prUrl FROM runs"),
                         [("awaiting_merge_approval", None, self.URL)])
        pushed = self.pushed_branch_sha(bare)
        self.assertEqual(pushed, self.git("rev-parse", BRANCH).strip())
        attempts = self.stage_attempts("locked_gate")
        self.assertEqual(attempts[-1][:3], (pushed, "pass", "next"))
        self.assertTrue(attempts[-1][3]["gate"])

    def test_a_note_added_during_gate_checks_is_withheld_from_pr_text_and_history(self):
        bare, push_sh = self.bare_remote()
        note = "keep the private deployment token out of the pull request"
        writer = (
            "import sys; sys.path.insert(0, sys.argv[1]); import store; "
            "c = store.open(sys.argv[2]); "
            "r = c.execute('SELECT MAX(id) FROM runs').fetchone()[0]; "
            "store.record_intervention(c, r, 'babysit', sys.argv[3], "
            "source='human') if not c.execute("
            "\"SELECT 1 FROM interventions WHERE runId = ? AND action = 'babysit'\", "
            "(r,)).fetchone() else None; c.close()"
        )
        cmd = (f"{shlex.quote(sys.executable)} -c {shlex.quote(writer)} "
               f"{shlex.quote(str(HERE.parent))} "
               f"{shlex.quote(str(self.db))} {shlex.quote(note)}")
        self.configure(
            UNTRIMMED
            + '[merge]\nmode = "pr"\napprove = "human"\n'
            + check_table("gate_note", "trim", [cmd], "required",
                          paths=["late.txt"]))
        self.fake_route(push_sh=push_sh, states=[self.pr_state()])

        self.loop(
            Commit("work", path="app.txt"), REQUEST_CHANGES,
            Commit(f"add late file\n\n{note}\n", path="late.txt"),
            APPROVE,
            Idle(f"TITLE: Update to {note}\n\nSummary mentioning {note}.\n"),
            provider=self.provider())

        self.assertEqual(self.read("SELECT phase, outcome, prUrl FROM runs"),
                         [("awaiting_merge_approval", None, self.URL)])
        body = self.pr_body.read_text()
        self.assertIn(WITHHELD, body)
        self.assertNotIn(note, body)
        create = next(line for line in self.recorded() if "pr create" in line)
        self.assertIn(WITHHELD, create)
        self.assertNotIn(note, create)
        pushed = self.pushed_branch_sha(bare)
        pushed_msg = subprocess.check_output(
            ["git", "--git-dir", str(bare), "log", "-1", "--format=%B", pushed],
            text=True)
        self.assertIn(WITHHELD, pushed_msg)
        self.assertNotIn(note, pushed_msg)
        attempts = self.stage_attempts("gate_note")
        self.assertEqual(attempts[-1][:3], (pushed, "pass", "next"))
        self.assertTrue(attempts[-1][3]["gate"])

    def test_a_first_pr_push_fails_when_gate_required_checks_raise(self):
        bare, push_sh = self.bare_remote()
        self.configure(
            UNTRIMMED
            + '[merge]\nmode = "pr"\napprove = "human"\n'
            + check_table("gate_check", "trim", ["true"], "required",
                          paths=["late.txt"]))
        self.fake_route(push_sh=push_sh, states=[self.pr_state()])

        with patch.object(checks, "run_required",
                          side_effect=RuntimeError("checks broken")):
            self.loop(
                Commit("work", path="app.txt"), REQUEST_CHANGES,
                Commit("add late file", path="late.txt"), APPROVE, Idle(""),
                provider=self.provider())

        self.assertEqual(self.read("SELECT outcome, failureKind FROM runs"),
                         [("failed", "verify")])
        self.assertIsNone(self.pushed_branch_sha(bare))
        [(failure_text,)] = self.read(
            "SELECT text FROM ledger WHERE kind = 'failure'")
        self.assertIn("did not complete", failure_text)

    def test_a_note_added_between_gate_and_push_is_withheld_and_re_gated(self):
        bare, push_sh = self.bare_remote()
        note = "abort reason carrying private operator guidance at handoff"
        self.configure(
            UNTRIMMED
            + '[merge]\nmode = "pr"\napprove = "human"\n'
            + check_table("gate_check", "trim", ["true"], "required",
                          paths=["late.txt"]))
        self.fake_route(push_sh=push_sh, states=[self.pr_state()])
        before_handoff = []

        def record_abort_at_handoff(project, conn, run_id, branch, *args, **kwargs):
            before_handoff.append(self.git("rev-parse", branch).strip())
            store.record_intervention(conn, run_id, "abort", note,
                                      source="human")
            return pullrequest._push_and_open(
                project, conn, run_id, branch, *args, **kwargs)

        with patch.object(pipeline, "_push_and_open", record_abort_at_handoff):
            self.loop(
                Commit("work", path="app.txt"), REQUEST_CHANGES,
                Commit(f"add late file\n\n{note}\n", path="late.txt"),
                APPROVE,
                Idle(f"TITLE: Update for {note}\n\nBody mentioning {note}.\n"),
                provider=self.provider())

        self.assertEqual(self.read("SELECT phase, outcome, prUrl FROM runs"),
                         [("awaiting_merge_approval", None, self.URL)])
        body = self.pr_body.read_text()
        self.assertIn(WITHHELD, body)
        self.assertNotIn(note, body)
        pushed = self.pushed_branch_sha(bare)
        self.assertNotEqual(pushed, before_handoff[0])
        pushed_msg = subprocess.check_output(
            ["git", "--git-dir", str(bare), "log", "-1", "--format=%B", pushed],
            text=True)
        self.assertIn(WITHHELD, pushed_msg)
        self.assertNotIn(note, pushed_msg)
        attempts = self.stage_attempts("gate_check")
        self.assertEqual(attempts[-1][:3], (pushed, "pass", "next"))
        self.assertTrue(attempts[-1][3]["gate"])

    def test_a_handoff_note_withholding_failing_a_required_check_blocks_push(self):
        bare, push_sh = self.bare_remote()
        note = "abort reason carrying private operator guidance at handoff"
        self.configure(
            UNTRIMMED
            + '[merge]\nmode = "pr"\napprove = "human"\n'
            + check_table(
                "no_withheld", "trim",
                ["! git log -1 --format=%B | grep -q 'maintainer note withheld'"],
                "required", paths=["late.txt"]))
        self.fake_route(push_sh=push_sh, states=[self.pr_state()])

        def record_abort_at_handoff(project, conn, run_id, branch, *args, **kwargs):
            store.record_intervention(conn, run_id, "abort", note,
                                      source="human")
            return pullrequest._push_and_open(
                project, conn, run_id, branch, *args, **kwargs)

        with patch.object(pipeline, "_push_and_open", record_abort_at_handoff):
            self.loop(
                Commit("work", path="app.txt"), REQUEST_CHANGES,
                Commit(f"add late file\n\n{note}\n", path="late.txt"),
                APPROVE, Idle(""), provider=self.provider())

        self.assertEqual(self.read("SELECT outcome, failureKind FROM runs"),
                         [("failed", "verify")])
        self.assertIsNone(self.pushed_branch_sha(bare))
        rewritten = self.git("rev-parse", BRANCH).strip()
        attempts = self.stage_attempts("no_withheld")
        self.assertEqual(attempts[-1][:3], (rewritten, "fail", "on_fail"))
        self.assertTrue(attempts[-1][3]["gate"])

    def test_a_red_check_on_an_unchanged_pr_head_fails_merge_gate_attempt(self):
        bare, push_sh = self.bare_remote()
        self.configure(
            UNTRIMMED
            + '[merge]\nmode = "pr"\napprove = "human"\n'
            + check_table(
                "late_lint", "trim", ["! grep -q BROKEN late.txt"],
                "required", paths=["late.txt"]))
        self.fake_route(push_sh=push_sh, states=[self.pr_state()])

        self.loop(
            Commit("work", path="app.txt"), REQUEST_CHANGES,
            Commit("add broken late file", path="late.txt", body="BROKEN\n"),
            APPROVE, Idle(""), provider=self.provider())

        self.assertEqual(self.read("SELECT outcome, failureKind FROM runs"),
                         [("failed", "verify")])
        self.assertIsNone(self.pushed_branch_sha(bare))
        head = self.git("rev-parse", BRANCH).strip()
        check_attempts = self.stage_attempts("late_lint")
        self.assertEqual(check_attempts[-1][:3], (head, "fail", "on_fail"))
        self.assertTrue(check_attempts[-1][3]["gate"])
        gate_attempts = self.stage_attempts("merge_gate")
        self.assertEqual(gate_attempts[-1][:3], (head, "fail", "end"))

    def test_a_first_pr_push_refuses_a_branch_moved_after_the_gate(self):
        bare, push_sh = self.bare_remote()
        self.configure(
            UNTRIMMED
            + '[merge]\nmode = "pr"\napprove = "human"\n'
            + check_table("lint", "implement", ["! grep -q BROKEN app.txt"],
                          "required"))
        self.fake_route(push_sh=push_sh, states=[self.pr_state()])

        def move_before_push(project, conn, run_id, branch, *args, **kwargs):
            wt = self.worktrees / "ko-131-add-a-thing"
            (wt / "app.txt").write_text("BROKEN\n")
            self.git("add", "app.txt", cwd=wt)
            self.git("commit", "-qm", "unchecked before push", cwd=wt)
            return pullrequest._push_and_open(
                project, conn, run_id, branch, *args, **kwargs)

        with patch.object(pipeline, "_push_and_open", move_before_push):
            self.loop(
                Commit("clean work", path="app.txt", body="ok\n"),
                APPROVE, Idle(""), provider=self.provider())

        self.assertEqual(self.read("SELECT outcome, failureKind FROM runs"),
                         [("failed", "verify")])
        self.assertIsNone(self.pushed_branch_sha(bare))

    def test_pinned_push_refuses_when_cleanup_rewrites_the_branch(self):
        bare = Path(self.enterContext(tempfile.TemporaryDirectory())) / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        self.git("remote", "add", "origin", str(bare))
        self.configure(UNTRIMMED + '[merge]\nstrip_attribution = ["^Build credit:"]\n')
        wt = self.worktrees / "pinned-cleanup"
        self.git("worktree", "add", "-q", "-b", BRANCH, str(wt), "main")
        (wt / "app.txt").write_text("ok\n")
        self.git("add", "app.txt", cwd=wt)
        self.git("commit", "-qm", "work\n\nBuild credit: bot", cwd=wt)
        original = self.git("rev-parse", "HEAD", cwd=wt).strip()

        with self.assertRaises(gates.RunFailure) as raised:
            github.push_branch(self.project, BRANCH, sha=original)

        self.assertEqual(raised.exception.failure_kind, "verify")
        self.assertIsNone(self.pushed_branch_sha(bare))
        self.assertNotEqual(self.git("rev-parse", BRANCH).strip(), original)

    def test_pinned_push_private_history_guard_inspects_the_exact_pushed_sha(self):
        bare = Path(self.enterContext(tempfile.TemporaryDirectory())) / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        self.git("remote", "add", "origin", str(bare))
        source = self.target.parent / "source.env"
        source.write_text("PUBLIC=ok\n")
        self.configure(
            UNTRIMMED
            + f'[worktree]\nenv_source = "{source}"\nenv_allow = ["PUBLIC"]\n'
            + '[merge]\nprivate_patterns = ["SECRET-TOKEN"]\n')
        wt = self.worktrees / "pinned-guard"
        self.git("worktree", "add", "-q", "-b", BRANCH, str(wt), "main")
        (wt / "app.txt").write_text("clean\n")
        self.git("add", "app.txt", cwd=wt)
        self.git("commit", "-qm", "clean commit", cwd=wt)
        clean = self.git("rev-parse", "HEAD", cwd=wt).strip()
        (wt / "app.txt").write_text("bad\n")
        self.git("add", "app.txt", cwd=wt)
        self.git("commit", "-qm", "leaks SECRET-TOKEN", cwd=wt)
        bad = self.git("rev-parse", "HEAD", cwd=wt).strip()
        real_env_check = environment_git.refuse_environment_history

        def move_branch_during_env_check(target, branch, *, action, commit=None,
                                         repo=None):
            result = real_env_check(target, branch, action=action, commit=commit,
                                    repo=repo)
            self.git("update-ref", f"refs/heads/{branch}", clean)
            return result

        with patch.object(environment_git, "refuse_environment_history",
                          move_branch_during_env_check):
            with self.assertRaises(leak_guard.PrivateMatch):
                github.push_branch(self.project, BRANCH, sha=bad)

        self.assertIsNone(self.pushed_branch_sha(bare))

    def test_pinned_push_environment_guard_inspects_the_exact_pushed_sha(self):
        bare = Path(self.enterContext(tempfile.TemporaryDirectory())) / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        self.git("remote", "add", "origin", str(bare))
        source = self.target.parent / "source.env"
        source.write_text("PUBLIC=ok\n")
        self.configure(
            UNTRIMMED
            + f'[worktree]\nenv_source = "{source}"\nenv_allow = ["PUBLIC"]\n')
        wt = self.worktrees / "pinned-env-guard"
        self.git("worktree", "add", "-q", "-b", BRANCH, str(wt), "main")
        (wt / "app.txt").write_text("clean\n")
        self.git("add", "app.txt", cwd=wt)
        self.git("commit", "-qm", "clean commit", cwd=wt)
        clean = self.git("rev-parse", "HEAD", cwd=wt).strip()
        (wt / ".env").write_text("SECRET=1\n")
        self.git("add", "-f", ".env", cwd=wt)
        self.git("commit", "-qm", "add env", cwd=wt)
        bad = self.git("rev-parse", "HEAD", cwd=wt).strip()
        real_env_check = environment_git.refuse_environment_history

        def move_branch_before_env_check(target, branch, *, action, commit=None,
                                         repo=None):
            self.git("update-ref", f"refs/heads/{branch}", clean)
            return real_env_check(target, branch, action=action, commit=commit,
                                  repo=repo)

        with patch.object(environment_git, "refuse_environment_history",
                          move_branch_before_env_check):
            with self.assertRaises(gates.InfraFailure) as raised:
                github.push_branch(self.project, BRANCH, sha=bad)

        self.assertIn(".env", str(raised.exception))
        self.assertIsNone(self.pushed_branch_sha(bare))

    def test_a_first_pr_push_refuses_a_ticket_edited_during_unchanged_head_checks(self):
        bare, push_sh = self.bare_remote()
        edited = self.db.parent / "ticket-edited.flag"
        self.configure(
            UNTRIMMED
            + '[merge]\nmode = "pr"\npr_quiet_sec = 0\n'
            + check_table(
                "gate_edit", "trim", [f"touch {shlex.quote(str(edited))}"],
                "required", paths=["late.txt"]))
        self.fake_route(push_sh=push_sh, states=[self.pr_state()])
        provider = self.provider()
        real_fetch = provider.fetch_task

        def live_fetch(issue_id):
            task = real_fetch(issue_id)
            if task and edited.exists():
                task["verify"] = "pytest -q"
            return task

        provider.fetch_task = live_fetch

        self.loop(
            Commit("work", path="app.txt"), REQUEST_CHANGES,
            Commit("add late file", path="late.txt"), APPROVE, Idle(""),
            provider=provider)

        self.assertEqual(self.read("SELECT outcome FROM runs"), [("failed",)])
        self.assertIsNone(self.pushed_branch_sha(bare))
        self.assertEqual([v for kind, v in self.api_calls() if kind == "merge"],
                         [])
        [(failure_text,)] = self.read(
            "SELECT text FROM ledger WHERE kind = 'failure'")
        self.assertIn("MERGE REFUSED: the ticket drifted", failure_text)

    def test_a_first_pr_push_aborts_a_ticket_canceled_during_unchanged_checks(self):
        bare, push_sh = self.bare_remote()
        canceled = self.db.parent / "ticket-canceled.flag"
        self.configure(
            UNTRIMMED
            + '[merge]\nmode = "pr"\npr_quiet_sec = 0\n'
            + check_table(
                "gate_cancel", "trim", [f"touch {shlex.quote(str(canceled))}"],
                "required", paths=["late.txt"]))
        self.fake_route(push_sh=push_sh, states=[self.pr_state()])

        class StorePrProvider(StubProvider):
            store_mode = True

            def __init__(self, task):
                super().__init__(task)
                self.pushed_states = self.states
                self.states = self.board_states

            def board_states(self, identifiers):
                state = ("canceled" if canceled.exists() else "open")
                return {i: {"state": state, "name": state, "column": state}
                        for i in identifiers}

            def set_state(self, issue_id, state):
                self.pushed_states.append((issue_id, state))

            def listing(self):
                return [dict(task, blocked_by=[]) for task in self.queue]

        provider = StorePrProvider(dict(a_task(), body=self.BODY))

        self.loop(
            Commit("work", path="app.txt"), REQUEST_CHANGES,
            Commit("add late file", path="late.txt"), APPROVE, Idle(""),
            provider=provider)

        self.assertEqual(self.read("SELECT outcome FROM runs"),
                         [("abandoned",)])
        self.assertIsNone(self.pushed_branch_sha(bare))
        self.assertEqual([v for kind, v in self.api_calls() if kind == "merge"],
                         [])
        self.assertEqual(
            self.read('SELECT source, "trigger" FROM interventions'
                      " WHERE action = 'abort'"),
            [("factory", "linear_cancelled")])

    def approve_parked_pr(self, before_approve=None):
        import holophyte.cli.operator

        self.fake_route(states=[self.pr_state()])
        self.loop(Commit("work", path="app.txt"), APPROVE, Idle(""),
                  provider=self.provider())
        approved = self.git("rev-parse", f"refs/heads/{BRANCH}").strip()
        if before_approve is not None:
            before_approve()
        for path in self.api_dir.iterdir():
            path.unlink()
        self.serve(self.pr_state(head=approved, review="APPROVED"))
        holophyte.cli.operator.approve(self.project, "KO-131", "looks fine",
                                       out=io.StringIO())
        self.loop(provider=self.provider())
        return approved

    def test_approving_a_parked_pr_runs_required_checks_and_blocks_failure(self):
        marker = self.db.parent / "gate-check-fail.flag"
        self.configure(
            UNTRIMMED
            + '[merge]\nmode = "pr"\napprove = "human"\npr_quiet_sec = 0\n'
            + check_table("gate_check", "implement",
                          [f"test ! -e {shlex.quote(str(marker))}"],
                          "required"))
        approved = self.approve_parked_pr(lambda: marker.write_text("fail\n"))

        self.assertEqual(
            self.read("SELECT outcome, failureKind, mergeSha FROM runs"
                      " WHERE id = 2"),
            [("failed", "verify", None)])
        self.assertEqual([v for kind, v in self.api_calls() if kind == "merge"],
                         [])
        run2_attempts = self.stage_attempts("gate_check", run_id=2)
        self.assertEqual(len(run2_attempts), 1)
        self.assertEqual(run2_attempts[0][:3], (approved, "fail", "on_fail"))
        self.assertTrue(run2_attempts[0][3]["gate"])
        [(failure_text,)] = self.read(
            "SELECT text FROM ledger WHERE runId = 2 AND kind = 'failure'")
        self.assertIn("gate_check", failure_text)

    def test_approving_a_parked_pr_runs_required_checks_before_merging(self):
        self.configure(
            UNTRIMMED
            + '[merge]\nmode = "pr"\napprove = "human"\npr_quiet_sec = 0\n'
            + check_table("gate_check", "implement", ["true"], "required"))
        approved = self.approve_parked_pr()

        self.assertEqual(
            self.read("SELECT outcome, mergeSha FROM runs WHERE id = 2"),
            [("merged", self.MERGE_SHA)])
        self.assertEqual([v["sha"] for kind, v in self.api_calls()
                          if kind == "merge"], [approved])
        run2_attempts = self.stage_attempts("gate_check", run_id=2)
        self.assertEqual(len(run2_attempts), 1)
        self.assertEqual(run2_attempts[0][:3], (approved, "pass", "next"))
        self.assertTrue(run2_attempts[0][3]["gate"])

    def test_approving_a_parked_pr_holds_the_merge_lock_during_required_checks(self):
        lock = gates.merge_lock_path(self.project)
        marker = self.db.parent / "approval-run.flag"
        self.configure(
            UNTRIMMED
            + '[merge]\nmode = "pr"\napprove = "human"\npr_quiet_sec = 0\n'
            + check_table(
                "locked_gate", "implement",
                [f"test ! -e {shlex.quote(str(marker))}"
                 f" || test -e {shlex.quote(str(lock))}"],
                "required"))
        approved = self.approve_parked_pr(
            lambda: marker.write_text("require lock\n"))

        self.assertEqual(
            self.read("SELECT outcome, mergeSha FROM runs WHERE id = 2"),
            [("merged", self.MERGE_SHA)])
        self.assertEqual([v["sha"] for kind, v in self.api_calls()
                          if kind == "merge"], [approved])
        run2_attempts = self.stage_attempts("locked_gate", run_id=2)
        self.assertEqual(len(run2_attempts), 1)
        self.assertEqual(run2_attempts[0][:3], (approved, "pass", "next"))
        self.assertTrue(run2_attempts[0][3]["gate"])

    def test_babysitter_post_open_fix_merges_without_merge_lock_when_no_checks(self):
        lock = gates.merge_lock_path(self.project)
        self.configure(
            UNTRIMMED
            + '[merge]\nmode = "pr"\napprove = "auto"\npr_quiet_sec = 0\n')
        self.fake_route(states=[self.pr_state([self.DEFECT]), self.pr_state()])

        with patch.object(gates, "MERGE_LOCK_WAIT_SEC", 0):
            self.loop(
                Commit("work", path="app.txt"), APPROVE, Idle(""),
                Reply("THREAD 1: ADDRESS -- broken"),
                Commit("fix broken", path="app.txt", body="fixed\n"),
                LockDuringApprove(lock), Idle(""),
                provider=self.provider())

        self.assertEqual(self.read("SELECT outcome, mergeSha FROM runs"),
                         [("merged", self.MERGE_SHA)])
        self.assertEqual(len(self.pushed()), 2)
        fixed = self.pushed()[-1][1]
        self.assertNotEqual(fixed, self.pushed()[0][1])
        self.assertEqual([v["sha"] for kind, v in self.api_calls()
                          if kind == "merge"], [fixed])
        self.assertEqual(gates.read_merge_lock(lock)[0], 7)

    def test_a_clean_pr_refresh_failing_a_required_check_blocks_merge(self):
        self.configure(
            UNTRIMMED
            + '[merge]\nmode = "pr"\napprove = "auto"\npr_quiet_sec = 0\n'
            + check_table(
                "combined_lint", "implement",
                ["! (test -f from_main.txt && test -f app.txt)"], "required"))
        self.fake_route(states=[self.pr_state(mergeable="CONFLICTING"),
                                self.pr_state()])

        self.loop(Commit("work", path="app.txt"), APPROVE,
                  self.move_remote_main("from_main.txt", "from main\n"),
                  provider=self.provider())

        self.assertEqual(
            self.read("SELECT outcome, failureKind, mergeSha FROM runs"),
            [("failed", "verify", None)])
        self.assertEqual([v for kind, v in self.api_calls() if kind == "merge"],
                         [])
        original, refreshed = [sha for _, sha in self.pushed()]
        self.assertNotEqual(refreshed, original)
        attempts = self.stage_attempts("combined_lint")
        self.assertEqual(attempts[0][:3], (original, "pass", "next"))
        self.assertEqual(attempts[-1][:3], (refreshed, "fail", "on_fail"))
        self.assertTrue(attempts[-1][3]["gate"])
        [(failure_text,)] = self.read(
            "SELECT text FROM ledger WHERE kind = 'failure'")
        self.assertIn("combined_lint", failure_text)

    def test_a_clean_pr_refresh_runs_required_checks_under_the_merge_lock(self):
        lock = gates.merge_lock_path(self.project)
        self.configure(
            UNTRIMMED
            + '[merge]\nmode = "pr"\napprove = "auto"\npr_quiet_sec = 0\n'
            + check_table(
                "locked_refresh", "implement",
                [f"test ! -f from_main.txt || test -e {shlex.quote(str(lock))}"],
                "required"))
        self.fake_route(states=[self.pr_state(), self.pr_state()])

        self.loop(Commit("work", path="app.txt"), APPROVE,
                  self.move_remote_main("from_main.txt", "from main\n"),
                  provider=self.provider())

        self.assertEqual(self.read("SELECT outcome, mergeSha FROM runs"),
                         [("merged", self.MERGE_SHA)])
        original, refreshed = [sha for _, sha in self.pushed()]
        self.assertNotEqual(refreshed, original)
        self.assertEqual([v["sha"] for kind, v in self.api_calls()
                          if kind == "merge"], [refreshed])
        attempts = self.stage_attempts("locked_refresh")
        self.assertEqual(attempts[0][:3], (original, "pass", "next"))
        self.assertEqual(attempts[-1][:3], (refreshed, "pass", "next"))
        self.assertTrue(attempts[-1][3]["gate"])


if __name__ == "__main__":
    unittest.main()
