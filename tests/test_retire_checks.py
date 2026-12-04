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
    MergeModeFixture,
    StubProvider,
    a_task,
)
from retire_fixture import (  # noqa: E402
    SOUND_RETIRE,
    TRIMMED,
    RetireFixture,
)
from test_pipeline_checks import PausingCommit, check_table  # noqa: E402

from holophyte.loop import merge_gate, stop  # noqa: E402
from holophyte.loop.retire import SUBJECT  # noqa: E402
from holophyte.stages import record  # noqa: E402


class MainMoves(type(APPROVE)):
    """An approval turn during which `main` advances with a new file."""

    def __init__(self, test, path, body):
        super().__init__(APPROVE.text)
        self.test, self.path, self.body = test, path, body

    def play(self, cwd, turn):
        self.test.on_main(self.path, self.body)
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


class PrGateCheckTests(MergeModeFixture):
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

    def stage_attempts(self, stage_id):
        return [(sha, outcome, edge, json.loads(detail))
                for sha, outcome, edge, detail in self.read(
                    "SELECT inputSha, outcome, edge, detail FROM stageAttempts"
                    f" WHERE stageId = '{stage_id}' ORDER BY id")]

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
            APPROVE, provider=self.provider())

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
            APPROVE, provider=self.provider())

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
              'ui_capture = "true"\nui_capture_local = true\n')
        self.fake_route(push_sh=push_sh, states=[self.pr_state()])
        task = dict(a_task(), body=self.BODY,
                    verify="git ls-files --error-unmatch KO-131.capture.ts")

        self.loop(
            Commit("work", path="KO-131.capture.ts", body="spec\n"),
            APPROVE, provider=StubProvider(task))

        self.assertEqual(self.read("SELECT outcome, failureKind FROM runs"),
                         [("failed", "verify")])
        self.assertIsNone(self.pushed_branch_sha(bare))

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


if __name__ == "__main__":
    unittest.main()
