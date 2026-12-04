"""Merge-gate fail-closed pinning checks and babysitter queue-retry exemption.

Run: python3 -m unittest discover -s tests -p 'test_merge_gate_checks.py' -v
"""
from __future__ import annotations

import json
import shlex
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
from babysit_fixture import ConflictingMainHelpers  # noqa: E402
from fake_agent import APPROVE, Commit, Idle  # noqa: E402
from loop_fixture import (  # noqa: E402
    UNTRIMMED,
    LoopFixture,
    MergeModeFixture,
)
from test_merge_queue import (  # noqa: E402
    FAILED,
    GROUP_SHA,
    QUEUE_SHA,
    UNIT,
    group_run,
    queue_read,
)
from test_pipeline_checks import check_table  # noqa: E402
from test_retire_checks import LockDuringApprove  # noqa: E402

import holophyte.pr.github  # noqa: E402
import holophyte.pr.merge_queue  # noqa: E402
import store.pipelines  # noqa: E402
from holophyte.config import pipeline_settings  # noqa: E402
from holophyte.loop import gates  # noqa: E402
from holophyte.stages import record  # noqa: E402


class PinReadFailureGateTests(LoopFixture):
    def check_attempts(self, stage_id):
        return [(sha, outcome, edge, json.loads(detail))
                for sha, outcome, edge, detail in self.read(
                    "SELECT inputSha, outcome, edge, detail FROM stageAttempts"
                    f" WHERE stageId = '{stage_id}' ORDER BY id")]

    def test_a_transient_pin_read_failure_fails_closed_without_config_recovery(self):
        self.configure(
            UNTRIMMED + check_table("lint", "implement", ["true"], "required"))
        self.project.config()
        real_pinned = record.pinned_checks
        calls = 0

        def fail_once(project):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError("transient config read failure")
            return real_pinned(project)

        with patch.object(record, "pinned_checks", side_effect=fail_once):
            self.loop(Commit("work", path="app.txt"), APPROVE)

        self.assertEqual(self.read("SELECT outcome, failureKind FROM runs"),
                         [("failed", "verify")])
        self.assertEqual(self.git("rev-parse", "main").strip(), self.base)
        self.assertEqual(self.check_attempts("lint"), [])
        [(failure_text,)] = self.read(
            "SELECT text FROM ledger WHERE kind = 'failure'")
        self.assertIn("did not complete", failure_text)
        self.assertIn("not pinned", failure_text)

    def test_an_unreadable_config_after_empty_cache_fails_closed_at_the_gate(self):
        self.configure(UNTRIMMED)
        self.project.config()

        with patch.object(pipeline_settings, "load_config",
                          side_effect=OSError("config unreadable")):
            self.loop(Commit("work", path="app.txt"), APPROVE)

        self.assertEqual(self.read("SELECT outcome, failureKind FROM runs"),
                         [("failed", "verify")])
        self.assertEqual(self.git("rev-parse", "main").strip(), self.base)
        [(failure_text,)] = self.read(
            "SELECT text FROM ledger WHERE kind = 'failure'")
        self.assertIn("did not complete", failure_text)
        self.assertIn("not pinned", failure_text)

    def test_a_refused_pipeline_pin_fails_closed_without_reusing_round_passes(self):
        self.configure(
            UNTRIMMED + check_table("lint", "implement", ["true"], "required"))

        with patch.object(store.pipelines, "pin_pipeline",
                          side_effect=sqlite3.OperationalError("database is locked")):
            self.loop(Commit("work", path="app.txt"), APPROVE)

        self.assertEqual(self.read("SELECT outcome, failureKind FROM runs"),
                         [("failed", "verify")])
        self.assertEqual(self.git("rev-parse", "main").strip(), self.base)
        self.assertFalse(any(detail.get("gate")
                             for *_, detail in self.check_attempts("lint")))
        [(failure_text,)] = self.read(
            "SELECT text FROM ledger WHERE kind = 'failure'")
        self.assertIn("did not complete", failure_text)
        self.assertIn("not pinned", failure_text)


class RefreshedQueueRetryTests(ConflictingMainHelpers, MergeModeFixture):
    def move_remote_main(self, path, body):
        test = self

        class MoveRemoteMain(Idle):
            def play(self, cwd, turn):
                test.remote_main(path, body)
                return super().play(cwd, turn)

        return MoveRemoteMain("")

    def stage_attempts(self, stage_id):
        return [(sha, outcome, edge, json.loads(detail))
                for sha, outcome, edge, detail in self.read(
                    "SELECT inputSha, outcome, edge, detail FROM stageAttempts"
                    f" WHERE stageId = '{stage_id}' ORDER BY id")]

    def test_a_babysitter_fix_after_a_gated_refresh_and_queue_ejection_skips_the_lock(
            self):
        lock = gates.merge_lock_path(self.project)
        self.configure(
            UNTRIMMED
            + '[merge]\nmode = "pr"\napprove = "auto"\npr_quiet_sec = 0\n'
            + check_table(
                "locked_refresh", "implement",
                [f"test ! -f from_main.txt || test -e {shlex.quote(str(lock))}"],
                "required"))
        self.fake_route(
            states=[self.pr_state(mergeable="CONFLICTING"), self.pr_state()],
            merge_queue=[
                queue_read(queued=False, merged=False),
                queue_read(queued=False, merged=True),
            ],
            merge_groups=[[group_run("failure")]])
        self.job_log.write_text(FAILED + "\n")
        naps = []

        def check_runs(target, pull, sha):
            return [UNIT] if sha == GROUP_SHA else []

        with patch.object(gates, "MERGE_LOCK_WAIT_SEC", 0), \
                patch.object(holophyte.pr.github, "SLEEP", naps.append), \
                patch.object(holophyte.pr.merge_queue, "monotonic",
                             side_effect=lambda: sum(naps)), \
                patch("holophyte.pr.pr_status._check_runs_of", check_runs):
            self.loop(
                Commit("work", path="app.txt"), APPROVE,
                self.move_remote_main("from_main.txt", "from main\n"),
                Commit("fix queue failure", path="fix.txt"),
                LockDuringApprove(lock), Idle(""),
                provider=self.provider())

        self.assertEqual(self.read("SELECT outcome, mergeSha FROM runs"),
                         [("merged", QUEUE_SHA)])
        original, refreshed, fixed = [sha for _, sha in self.pushed()]
        self.assertEqual(len({original, refreshed, fixed}), 3)
        enqueued = [v["sha"] for kind, v in self.api_calls()
                    if kind == "enqueue"]
        self.assertEqual(enqueued, [refreshed, fixed])
        attempts = self.stage_attempts("locked_refresh")
        self.assertEqual(attempts[0][:3], (original, "pass", "next"))
        self.assertEqual(attempts[-1][:3], (refreshed, "pass", "next"))
        self.assertTrue(attempts[-1][3]["gate"])
        self.assertFalse(any(sha == fixed for sha, *_ in attempts))
        self.assertEqual(gates.read_merge_lock(lock)[0], 7)


if __name__ == "__main__":
    unittest.main()
