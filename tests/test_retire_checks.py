"""Required `[[pipeline.check]]` runs on retire commits and at the merge gate.

Run: python3 -m unittest discover -s tests -p 'test_retire_checks.py' -v
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
from fake_agent import APPROVE, Commit  # noqa: E402 - after the sys.path insert
from loop_fixture import BRANCH, UNTRIMMED  # noqa: E402
from retire_fixture import (  # noqa: E402
    OLD,
    RETIRE_BODY,
    TRIMMED,
    Files,
    RetireFixture,
    unittest_module,
)
from test_pipeline_checks import check_table  # noqa: E402

from holophyte.loop.retire import SUBJECT  # noqa: E402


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

    def sound_retire(self):
        return Files(f"{SUBJECT}\n\n{RETIRE_BODY}", {
            "tests/test_old.py": OLD,
            "tests/test_copy.py": unittest_module("CopyTests", "test_kept")})

    def test_a_retire_commit_failing_a_required_check_reverts_and_lands_approved(self):
        self.retired(
            self.sound_retire(),
            config=TRIMMED + check_table(
                "lint", "implement", ["grep -q test_dropped tests/test_copy.py"],
                "required"))

        self.assert_reverted("lint")
        attempts = self.check_attempts("lint")
        self.assertEqual([(sha == self.approved, outcome, edge)
                          for sha, outcome, edge, _ in attempts],
                         [(True, "pass", "next"), (False, "fail", "on_fail")])
        self.assertTrue(attempts[1][3]["retire"])

    def test_a_sound_retire_commit_runs_a_passing_required_check_once_per_head(self):
        self.retired(
            self.sound_retire(),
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
        main_head = self.git("rev-parse", "main").strip()
        merged_head = self.git("rev-parse", BRANCH).strip()
        self.assertNotEqual(merged_head, main_head)
        self.assertFalse((self.target / "app.txt").exists())
        attempts = self.check_attempts("post_trim")
        self.assertEqual(attempts[-1][:3], (merged_head, "fail", "on_fail"))
        self.assertTrue(attempts[-1][3]["gate"])
        [(failure_text,)] = self.read(
            "SELECT text FROM ledger WHERE kind = 'failure'")
        self.assertIn("post_trim", failure_text)


if __name__ == "__main__":
    unittest.main()
