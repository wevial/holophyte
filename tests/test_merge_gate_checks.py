"""Merge-gate fail-closed pinning checks and babysitter queue-retry exemption.

Run: python3 -m unittest discover -s tests -p 'test_merge_gate_checks.py' -v
"""
from __future__ import annotations

import io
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
from fake_agent import APPROVE, Commit, Idle, Reply  # noqa: E402
from loop_fixture import (  # noqa: E402
    BRANCH,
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

import holophyte.cli.operator  # noqa: E402
import holophyte.pr.github  # noqa: E402
import holophyte.pr.merge_queue  # noqa: E402
import store  # noqa: E402
import store.pipelines  # noqa: E402
from holophyte.config import pipeline_settings  # noqa: E402
from holophyte.loop import gates  # noqa: E402
from holophyte.stages import checks, record  # noqa: E402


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

    def test_run_required_resolves_stages_from_validated_pin_without_live_fallback(
            self):
        self.configure(
            UNTRIMMED + check_table("post_trim", "trim",
                                    ["! grep -q BROKEN sentinel.txt"],
                                    "required"))
        real_run_required = checks.run_required
        real_run_pipelines = store.pipelines.run_pipelines
        in_required = [False]
        required_reads = [0]

        class AdvanceMainAndRemoveLiveCheck(Idle):
            role = "review"

            def play(inner, cwd, turn):
                (self.target / "sentinel.txt").write_text("BROKEN\n")
                self.git("add", "sentinel.txt")
                self.git("commit", "-q", "-m", "main adds BROKEN")
                self.configure(UNTRIMMED)
                return APPROVE.play(cwd, turn)

        def tracked_run_required(*args, **kwargs):
            in_required[0] = True
            required_reads[0] = 0
            try:
                return real_run_required(*args, **kwargs)
            finally:
                in_required[0] = False

        def drop_after_validation(conn, run_ids):
            if in_required[0]:
                required_reads[0] += 1
                if required_reads[0] > 1:
                    return {}
            return real_run_pipelines(conn, run_ids)

        with patch.object(checks, "run_required",
                          side_effect=tracked_run_required), \
                patch.object(store.pipelines, "run_pipelines",
                             side_effect=drop_after_validation):
            self.loop(
                Commit("work", path="app.txt"),
                AdvanceMainAndRemoveLiveCheck(""))

        self.assertEqual(self.read("SELECT outcome, failureKind FROM runs"),
                         [("failed", "verify")])
        self.assertFalse((self.target / "app.txt").exists())
        self.assertEqual(required_reads[0], 1)
        merged_head = self.git("rev-parse", BRANCH).strip()
        attempts = self.check_attempts("post_trim")
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0][1:3], ("pass", "next"))
        self.assertEqual(attempts[1][:3], (merged_head, "fail", "on_fail"))
        self.assertTrue(attempts[1][3]["gate"])
        [(failure_text,)] = self.read(
            "SELECT text FROM ledger WHERE kind = 'failure'")
        self.assertIn("post_trim", failure_text)

    def test_a_runtime_check_error_does_not_fail_the_gate_on_an_empty_check_pin(
            self):
        self.configure(UNTRIMMED)

        with patch.object(checks, "run",
                          side_effect=RuntimeError("checks unavailable")):
            self.loop(Commit("work", path="app.txt"), APPROVE)

        self.assertEqual(self.read("SELECT outcome, failureKind FROM runs"),
                         [("merged", None)])
        self.assertTrue((self.target / "app.txt").exists())
        events = [json.loads(payload) for (payload,) in self.read(
            "SELECT payload FROM runEvents WHERE kind = 'stage_record_failed'")]
        self.assertEqual([(event["write"], event.get("phase"))
                          for event in events],
                         [("pipeline_checks", "run")] * 2)

    def test_a_non_table_pipeline_config_fails_closed_at_the_merge_gate(self):
        self.configure('pipeline = "invalid"\n' + UNTRIMMED)
        with self.assertRaises(SystemExit) as stopped:
            pipeline_settings.pipeline_checks(self.project)
        self.assertIn("[pipeline] must be a table", str(stopped.exception))

        self.loop(Commit("work", path="app.txt"), APPROVE)

        self.assertEqual(self.read("SELECT outcome, failureKind FROM runs"),
                         [("failed", "verify")])
        self.assertEqual(self.git("rev-parse", "main").strip(), self.base)
        [(failure_text,)] = self.read(
            "SELECT text FROM ledger WHERE kind = 'failure'")
        self.assertIn("did not complete", failure_text)
        self.assertIn("not pinned", failure_text)
        events = [json.loads(payload) for (payload,) in self.read(
            "SELECT payload FROM runEvents WHERE kind = 'stage_record_failed'")]
        self.assertIn(("pipeline_checks", "pin"),
                      [(event["write"], event.get("phase")) for event in events])

    def test_a_malformed_pinned_check_definition_fails_closed_at_local_gate(
            self):
        self.configure(
            UNTRIMMED + check_table("lint", "implement",
                                    ["! test -f broken.txt"], "required"))

        class AdvanceMainAndCorruptPin(Idle):
            role = "review"

            def play(inner, cwd, turn):
                (self.target / "broken.txt").write_text("BROKEN\n")
                self.git("add", "broken.txt")
                self.git("commit", "-q", "-m", "main adds broken")
                with sqlite3.connect(self.db) as conn:
                    [(pid, doc)] = conn.execute(
                        "SELECT id, document FROM pipelines").fetchall()
                    parsed = json.loads(doc)
                    for stage in parsed["stages"]:
                        if stage.get("id") == "lint":
                            stage["after"] = "review"
                    conn.execute(
                        "UPDATE pipelines SET document = ? WHERE id = ?",
                        (json.dumps(parsed), pid))
                record.PINNED_CHECKS.clear()
                return APPROVE.play(cwd, turn)

        self.loop(Commit("work", path="app.txt"),
                  AdvanceMainAndCorruptPin(""))

        self.assertEqual(self.read("SELECT outcome, failureKind FROM runs"),
                         [("failed", "verify")])
        self.assertFalse((self.target / "app.txt").exists())
        merged_head = self.git("rev-parse", BRANCH).strip()
        attempts = self.check_attempts("lint")
        self.assertEqual(len(attempts), 1)
        self.assertNotEqual(attempts[0][0], merged_head)
        [(failure_text,)] = self.read(
            "SELECT text FROM ledger WHERE kind = 'failure'")
        self.assertIn("did not complete", failure_text)
        self.assertIn("lint", failure_text)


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

    def _legacy_guarded(self):
        real_guarded = record.guarded
        return patch.object(
            record, "guarded",
            side_effect=lambda conn, run_id, write, fn, **extra: real_guarded(
                conn, run_id, write, fn))

    def test_approving_a_parked_pr_with_a_legacy_failed_pin_fails_closed(self):
        self.configure(
            UNTRIMMED
            + '[merge]\nmode = "pr"\napprove = "human"\npr_quiet_sec = 0\n')
        self.fake_route(states=[self.pr_state()])
        real_pin = store.pipelines.pin_pipeline

        def legacy_pin(conn, run_id, name, document, now=None):
            stripped = {k: v for k, v in document.items()
                        if k != "checks_unpinned"}
            return real_pin(conn, run_id, name, stripped, now=now)

        with self._legacy_guarded(), \
                patch.object(store.pipelines, "pin_pipeline",
                             side_effect=legacy_pin), \
                patch.object(record, "pinned_checks",
                             side_effect=OSError("config unreadable")), \
                patch.object(record, "checks_unpinned", return_value=False):
            self.loop(Commit("work", path="app.txt"), APPROVE, Idle(""),
                      provider=self.provider())
        approved = self.git("rev-parse", f"refs/heads/{BRANCH}").strip()
        for path in self.api_dir.iterdir():
            path.unlink()
        self.serve(self.pr_state(head=approved, review="APPROVED"))
        holophyte.cli.operator.approve(self.project, "KO-131", "looks fine",
                                       out=io.StringIO())

        with patch.dict(record.PINNED_CHECKS, clear=True):
            self.loop(provider=self.provider())

        self.assertEqual(
            self.read("SELECT outcome, failureKind, mergeSha FROM runs"
                      " WHERE id = 2"),
            [("failed", "verify", None)])
        self.assertEqual([v for kind, v in self.api_calls() if kind == "merge"],
                         [])
        [(failure_text,)] = self.read(
            "SELECT text FROM ledger WHERE runId = 2 AND kind = 'failure'")
        self.assertIn("did not complete", failure_text)
        self.assertIn("not pinned", failure_text)
        with sqlite3.connect(self.db) as conn:
            pinned = store.pipelines.run_pipelines(conn, [2])[2]
        self.assertTrue(pinned.get("checks_unpinned"))

    def test_approving_a_parked_pr_after_a_legacy_runtime_check_error_merges(
            self):
        self.configure(
            UNTRIMMED
            + '[merge]\nmode = "pr"\napprove = "human"\npr_quiet_sec = 0\n')
        self.fake_route(states=[self.pr_state()])
        with self._legacy_guarded(), \
                patch.object(checks, "run",
                             side_effect=RuntimeError("checks unavailable")), \
                patch.object(record, "checks_unpinned", return_value=False):
            self.loop(Commit("work", path="app.txt"), APPROVE, Idle(""),
                      provider=self.provider())
        approved = self.git("rev-parse", f"refs/heads/{BRANCH}").strip()
        legacy_events = [json.loads(payload) for (payload,) in self.read(
            "SELECT payload FROM runEvents WHERE runId = 1"
            " AND kind = 'stage_record_failed'")]
        self.assertTrue(legacy_events)
        self.assertTrue(all(event["write"] == "pipeline_checks"
                            and "phase" not in event
                            for event in legacy_events))
        for path in self.api_dir.iterdir():
            path.unlink()
        self.serve(self.pr_state(head=approved, review="APPROVED"))
        holophyte.cli.operator.approve(self.project, "KO-131", "looks fine",
                                       out=io.StringIO())

        with patch.dict(record.PINNED_CHECKS, clear=True):
            self.loop(provider=self.provider())

        self.assertEqual(
            self.read("SELECT outcome, failureKind FROM runs WHERE id = 2"),
            [("merged", None)])
        self.assertEqual(
            [v["sha"] for kind, v in self.api_calls() if kind == "merge"],
            [approved])
        with sqlite3.connect(self.db) as conn:
            pinned = store.pipelines.run_pipelines(conn, [2])[2]
        self.assertFalse(pinned.get("checks_unpinned"))

    def test_a_resumed_babysitter_fix_skips_required_checks_and_merge_lock(
            self):
        lock = gates.merge_lock_path(self.project)
        self.configure(
            UNTRIMMED
            + '[merge]\nmode = "pr"\napprove = "auto"\npr_quiet_sec = 0\n'
            + check_table("post_trim", "trim", ["! test -f fix.txt"], "required"))
        self.fake_route(states=[self.pr_state(checks="pending")])
        self.loop(Commit("work", path="app.txt"), APPROVE, Idle(""),
                  provider=self.provider())
        original = self.git("rev-parse", f"refs/heads/{BRANCH}").strip()
        for path in self.api_dir.iterdir():
            path.unlink()
        self.serve(self.pr_state([self.DEFECT], head=original), self.pr_state())
        holophyte.cli.operator.babysit_ticket(
            self.project, "KO-131", holophyte.cli.operator.BABYSIT_DEFAULT_NOTE,
            out=io.StringIO())

        with patch.object(gates, "MERGE_LOCK_WAIT_SEC", 0):
            self.loop(
                Reply("THREAD 1: ADDRESS -- real bug"),
                Commit("fix bug", path="fix.txt"),
                LockDuringApprove(lock), Idle(""),
                provider=self.provider())

        self.assertEqual(
            self.read("SELECT outcome, failureKind, mergeSha FROM runs"
                      " WHERE id = 2"),
            [("merged", None, self.MERGE_SHA)])
        fixed = self.pushed()[-1][1]
        self.assertNotEqual(fixed, original)
        self.assertEqual(
            [v["sha"] for kind, v in self.api_calls() if kind == "merge"],
            [fixed])
        self.assertFalse(any(sha == fixed
                             for sha, *_ in self.stage_attempts("post_trim")))
        self.assertEqual(gates.read_merge_lock(lock)[0], 7)

    def test_a_resumed_babysitter_fix_with_a_failed_pin_fails_closed(self):
        self.configure(
            UNTRIMMED
            + '[merge]\nmode = "pr"\napprove = "auto"\npr_quiet_sec = 0\n'
            + check_table("post_trim", "trim", ["! test -f fix.txt"], "required"))
        self.fake_route(states=[self.pr_state(checks="pending")])
        self.loop(Commit("work", path="app.txt"), APPROVE, Idle(""),
                  provider=self.provider())
        original = self.git("rev-parse", f"refs/heads/{BRANCH}").strip()
        for path in self.api_dir.iterdir():
            path.unlink()
        self.serve(self.pr_state([self.DEFECT], head=original), self.pr_state())
        holophyte.cli.operator.babysit_ticket(
            self.project, "KO-131", holophyte.cli.operator.BABYSIT_DEFAULT_NOTE,
            out=io.StringIO())

        with patch.object(store.pipelines, "inherit_pipeline",
                          side_effect=sqlite3.OperationalError(
                              "database is locked")):
            self.loop(
                Reply("THREAD 1: ADDRESS -- real bug"),
                Commit("fix bug", path="fix.txt"),
                APPROVE, Idle(""),
                provider=self.provider())

        self.assertEqual(
            self.read("SELECT outcome, failureKind, mergeSha FROM runs"
                      " WHERE id = 2"),
            [("failed", "verify", None)])
        fixed = self.pushed()[-1][1]
        self.assertNotEqual(fixed, original)
        self.assertEqual(
            [v for kind, v in self.api_calls() if kind == "merge"], [])
        [(failure_text,)] = self.read(
            "SELECT text FROM ledger WHERE runId = 2 AND kind = 'failure'")
        self.assertIn("did not complete", failure_text)
        self.assertIn("not pinned", failure_text)

    def test_a_parked_refresh_preserves_pending_required_checks_across_resume(
            self):
        self.configure(
            UNTRIMMED
            + '[merge]\nmode = "pr"\napprove = "auto"\npr_quiet_sec = 0\n'
            + 'pr_main_refreshes = 1\n'
            + check_table("post_trim", "trim",
                          ["! test -f from_main.txt"], "required"))
        self.fake_route(
            states=[self.pr_state(mergeable="CONFLICTING"), self.pr_state()])
        self.loop(
            Commit("work", path="app.txt"), APPROVE,
            self.move_remote_main("from_main.txt", "from main\n"),
            provider=self.provider())
        self.assertEqual(
            self.read("SELECT id, phase, outcome FROM runs"),
            [(1, "awaiting_merge_approval", None)])
        original, refreshed = [sha for _, sha in self.pushed()]
        self.assertNotEqual(original, refreshed)
        for path in self.api_dir.iterdir():
            path.unlink()
        self.serve(self.pr_state([self.DEFECT], head=refreshed),
                   self.pr_state())
        holophyte.cli.operator.babysit_ticket(
            self.project, "KO-131", holophyte.cli.operator.BABYSIT_DEFAULT_NOTE,
            out=io.StringIO())

        self.loop(
            Reply("THREAD 1: ADDRESS -- real bug"),
            Commit("fix bug", path="fix.txt"),
            APPROVE, Idle(""),
            provider=self.provider())

        self.assertEqual(
            self.read("SELECT outcome, failureKind, mergeSha FROM runs"
                      " WHERE id = 2"),
            [("failed", "verify", None)])
        fixed = self.pushed()[-1][1]
        self.assertNotEqual(fixed, refreshed)
        self.assertEqual(
            [v for kind, v in self.api_calls() if kind == "merge"], [])
        attempts = self.stage_attempts("post_trim")
        self.assertEqual(attempts[0][:3], (original, "pass", "next"))
        self.assertEqual(attempts[-1][:3], (fixed, "fail", "on_fail"))
        self.assertTrue(attempts[-1][3]["gate"])
        [(failure_text,)] = self.read(
            "SELECT text FROM ledger WHERE runId = 2 AND kind = 'failure'")
        self.assertIn("post_trim", failure_text)

    def test_a_resumed_babysitter_fix_with_malformed_pinned_check_fails_closed(
            self):
        self.configure(
            UNTRIMMED
            + '[merge]\nmode = "pr"\napprove = "auto"\npr_quiet_sec = 0\n'
            + check_table("post_trim", "trim", ["! test -f fix.txt"],
                          "required"))
        self.fake_route(states=[self.pr_state(checks="pending")])
        self.loop(Commit("work", path="app.txt"), APPROVE, Idle(""),
                  provider=self.provider())
        original = self.git("rev-parse", f"refs/heads/{BRANCH}").strip()
        with sqlite3.connect(self.db) as conn:
            [(pid, doc)] = conn.execute(
                "SELECT id, document FROM pipelines").fetchall()
            parsed = json.loads(doc)
            for stage in parsed["stages"]:
                if stage.get("id") == "post_trim":
                    stage["after"] = "review"
            conn.execute(
                "UPDATE pipelines SET document = ? WHERE id = ?",
                (json.dumps(parsed), pid))
        for path in self.api_dir.iterdir():
            path.unlink()
        self.serve(self.pr_state([self.DEFECT], head=original), self.pr_state())
        holophyte.cli.operator.babysit_ticket(
            self.project, "KO-131", holophyte.cli.operator.BABYSIT_DEFAULT_NOTE,
            out=io.StringIO())

        with patch.dict(record.PINNED_CHECKS, clear=True):
            self.loop(
                Reply("THREAD 1: ADDRESS -- real bug"),
                Commit("fix bug", path="fix.txt"),
                APPROVE, Idle(""),
                provider=self.provider())

        self.assertEqual(
            self.read("SELECT outcome, failureKind, mergeSha FROM runs"
                      " WHERE id = 2"),
            [("failed", "verify", None)])
        self.assertEqual(
            [v for kind, v in self.api_calls() if kind == "merge"], [])
        [(failure_text,)] = self.read(
            "SELECT text FROM ledger WHERE runId = 2 AND kind = 'failure'")
        self.assertIn("did not complete", failure_text)
        self.assertIn("post_trim", failure_text)

    def test_a_pre_upgrade_parked_pr_runs_required_checks_after_a_babysitter_fix(
            self):
        self.configure(
            UNTRIMMED
            + '[merge]\nmode = "pr"\napprove = "auto"\npr_quiet_sec = 0\n'
            + check_table("post_trim", "trim", ["! test -f broken.txt"],
                          "required"))
        self.fake_route(states=[self.pr_state(checks="pending")])
        self.loop(Commit("work", path="app.txt"), APPROVE, Idle(""),
                  provider=self.provider())
        wt = self.worktrees / "ko-131-add-a-thing"
        (wt / "broken.txt").write_text("BROKEN\n")
        self.git("add", "broken.txt", cwd=wt)
        self.git("commit", "-q", "-m", "pre-upgrade unchecked commit", cwd=wt)
        pre_upgrade = self.git("rev-parse", f"refs/heads/{BRANCH}").strip()
        with sqlite3.connect(self.db) as conn:
            conn.execute(
                "UPDATE runs SET candidateSha = ?, approvedSha = ? WHERE id = 1",
                (pre_upgrade, pre_upgrade))
            conn.execute(
                "DELETE FROM runEvents WHERE kind = 'pr_checks_gate'")
        for path in self.api_dir.iterdir():
            path.unlink()
        self.serve(self.pr_state([self.DEFECT], head=pre_upgrade),
                   self.pr_state())
        holophyte.cli.operator.babysit_ticket(
            self.project, "KO-131", holophyte.cli.operator.BABYSIT_DEFAULT_NOTE,
            out=io.StringIO())

        self.loop(
            Reply("THREAD 1: ADDRESS -- real bug"),
            Commit("fix bug", path="fix.txt"),
            APPROVE, Idle(""),
            provider=self.provider())

        self.assertEqual(
            self.read("SELECT outcome, failureKind, mergeSha FROM runs"
                      " WHERE id = 2"),
            [("failed", "verify", None)])
        fixed = self.pushed()[-1][1]
        self.assertNotEqual(fixed, pre_upgrade)
        self.assertEqual(
            [v for kind, v in self.api_calls() if kind == "merge"], [])
        attempts = self.stage_attempts("post_trim")
        self.assertEqual(attempts[-1][:3], (fixed, "fail", "on_fail"))
        self.assertTrue(attempts[-1][3]["gate"])
        [(failure_text,)] = self.read(
            "SELECT text FROM ledger WHERE runId = 2 AND kind = 'failure'")
        self.assertIn("post_trim", failure_text)


if __name__ == "__main__":
    unittest.main()
