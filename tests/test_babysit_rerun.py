"""KO-707: a red Actions check's failed jobs are rerun once before the fix turn."""
from __future__ import annotations

import io
import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))  # factory.py imports store by name
sys.path.insert(0, str(HERE))  # `discover -s tests` and `-m unittest` alike
import babysit_fixture as cases  # noqa: E402
from fake_agent import APPROVE, Commit, Idle, Reply  # noqa: E402
from loop_fixture import UNTRIMMED, MergeModeFixture, StubProvider, a_task  # noqa: E402

import holophyte.cli.operator  # noqa: E402 - after the sys.path insert above
import holophyte.pr.github  # noqa: E402 - after the sys.path insert above
import holophyte.pr.pr_status  # noqa: E402 - after the sys.path insert above
import store  # noqa: E402 - after the sys.path insert above

RUN_READ = "repos/example/repo/actions/runs/77"
RERUN = f"{RUN_READ}/rerun-failed-jobs"
JOB = "https://github.com/example/repo/actions/runs/77/job/"


TEST_Y = "tests/test_y.py"
CASE = ("import time\nimport unittest\n\n\n"
        "class Case(unittest.TestCase):\n    def test_x(self):\n        {}\n")
FAILING = CASE.format("self.assertTrue(1 == 2)")
PASSING = CASE.format("self.assertTrue(1 == 1)")
SLEEPING = CASE.format("time.sleep(30)")
SHARD_LOG = "2024-05-01T10:00:00.1Z FAIL: test_x (test_y.Case.test_x)"


class BabysitRerunTests(cases.BabysitHelpers, MergeModeFixture):
    """A flake goes green on its rerun and keeps the fix turn unspent."""
    UNIT = {"name": "unit", "status": "completed", "conclusion": "failure",
            "html_url": JOB + "42", "id": 42, "app": {"slug": "github-actions"}}
    # GitHub runs a rerun's jobs as new jobs of the same workflow run.
    RERUN_RED = dict(UNIT, html_url=JOB + "43", id=43)
    QUEUED = dict(RERUN_RED, status="queued", conclusion=None)
    GREEN = dict(RERUN_RED, conclusion="success")
    UNLISTED = None  # A starting rerun: GitHub lists no check run on the head.

    def red_check(self, *after_rerun, green_after_fix=False, refuse_rerun=False,
                  config="", rollup="SUCCESS",
                  log="FAIL: test_x (tests.test_y.Case.test_x)",
                  workflow_runs=None, states=None):
        """`UNIT` red on the candidate; once a rerun was sent, the rows of
        `after_rerun` read in order, the last for good (the rerun's own red
        job without them); green on a later head when `green_after_fix`.
        `rollup` is the head's status rollup state, None for none."""
        self.configure('[merge]\nmode = "pr"\n' + config + UNTRIMMED)
        self.fake_route(refuse_rerun=refuse_rerun,
                        states=states or [self.pr_state(checks=rollup)],
                        workflow_runs=workflow_runs)
        self.job_log.write_text(log)
        self.naps = []
        self.enterContext(patch.object(holophyte.pr.github, "SLEEP", self.naps.append))
        heads, served = [], list(after_rerun or [self.RERUN_RED])
        def check_runs(target, pull, sha):
            heads.extend([sha] if sha not in heads else [])
            if green_after_fix and sha != heads[0]:
                return [self.GREEN]
            if not self.reruns():
                return [self.UNIT]
            row = served.pop(0) if len(served) > 1 else served[0]
            return [] if row is self.UNLISTED else [row]
        self.enterContext(patch("holophyte.pr.pr_status._check_runs_of", check_runs))

    def reruns(self):
        return [line for line in self.recorded() if "rerun-failed-jobs" in line]

    def events(self, kind):
        return [summary for (summary,) in self.read(
            f"SELECT summary FROM runEvents WHERE kind = '{kind}' ORDER BY id")]

    def assert_merged_without_a_fix_turn(self, fake):
        self.assertEqual(fake.roles, ["implement", "review", "implement"])
        candidate = self.pushed()[-1][1]
        self.assertEqual([v["sha"] for kind, v in self.api_calls()
                          if kind == "merge"], [candidate])
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("merged",)])

    def test_a_check_green_on_its_rerun_merges_without_a_fix_turn(self):
        self.red_check(self.QUEUED, self.GREEN)
        fake, _ = self.loop(Commit("the scripted work"), APPROVE, Idle(""),
                            provider=self.provider())
        (rerun,) = self.reruns()
        self.assertIn("--method POST " + RERUN, rerun)
        (event,) = self.events("check_rerun")
        self.assertIn("unit", event)
        self.assertIn("77", event)
        self.assert_merged_without_a_fix_turn(fake)

    def test_a_red_read_from_before_the_rerun_is_read_again(self):
        # Review finding: the first read after the POST still showed the
        # rerun job's old failure, and the fix turn was spent on it.
        self.red_check(self.UNIT, self.QUEUED, self.GREEN)
        fake, _ = self.loop(Commit("the scripted work"), APPROVE, Idle(""),
                            provider=self.provider())
        self.assertEqual(len(self.reruns()), 1)
        self.assert_merged_without_a_fix_turn(fake)

    def test_a_rerun_that_never_reports_parks_at_the_check_wait_deadline(self):
        # Review finding: a fixed nap before the settle overran the deadline.
        self.red_check(self.UNIT, config="check_wait_sec = 60\n")
        clock = {"side_effect": lambda: sum(self.naps)}
        with patch("holophyte.babysit.babysitter.monotonic", **clock), \
                patch("holophyte.babysit.check_fix.monotonic", **clock):
            fake, _ = self.loop(Commit("the scripted work"), APPROVE, Idle(""),
                                provider=self.provider())
        self.assertEqual(sum(self.naps), 60)
        self.assertEqual(fake.roles, ["implement", "review", "implement"])
        self.assertIn("the rerun of unit did not report within 60s",
                      self.question())

    def loop_on_a_nap_clock(self, *extra):
        clock = {"side_effect": lambda: sum(self.naps)}
        with patch("holophyte.babysit.babysitter.monotonic", **clock), \
                patch("holophyte.babysit.check_fix.monotonic", **clock):
            fake, _ = self.loop(Commit("the scripted work"), APPROVE, Idle(""),
                                *extra, provider=self.provider())
        return fake

    def test_a_rerun_never_listed_reads_pending_and_parks_unmerged(self):
        self.red_check(self.UNLISTED, rollup=None,
                       config="check_wait_sec = 60\nmissing_check_sec = 30\n")
        folded, real = [], holophyte.pr.pr_status.pr_state
        def pr_state(target, pull):
            state = real(target, pull)
            folded.extend([state.checks] if self.reruns() else [])
            return state
        self.enterContext(patch.object(holophyte.pr.pr_status, "pr_state", pr_state))
        self.loop_on_a_nap_clock()
        self.assertEqual(len(self.reruns()), 1)
        self.assertEqual(folded, ["pending"] * 3)
        self.assertEqual(sum(self.naps), 60)
        self.assertFalse([v for kind, v in self.api_calls() if kind == "merge"])
        self.assertEqual(self.read("SELECT phase, outcome FROM runs"),
                         [("awaiting_merge_approval", None)])
        self.assertIn("the rerun of unit did not report within 60s",
                      self.question())

    def test_a_rerun_listed_red_after_an_unlisted_read_gets_the_fix_turn(self):
        self.red_check(self.UNLISTED, self.RERUN_RED, rollup=None,
                       green_after_fix=True)
        task = dict(a_task(), body=self.BODY)
        fake, _ = self.loop(Commit("the scripted work"), APPROVE, Idle(""),
                            Commit("fix: the unit failure"), APPROVE, Idle(""),
                            provider=StubProvider(task))
        self.assertEqual(fake.roles, ["implement", "review", "implement"] * 2)
        self.assertIn("CHECK unit", fake.turns[3].goal)
        _, fixed = (sha for _, sha in self.pushed())
        self.assertEqual([v["sha"] for kind, v in self.api_calls()
                          if kind == "merge"], [fixed])

    def test_a_rerun_listed_green_after_missing_check_sec_unlisted_merges(self):
        self.red_check(self.UNLISTED, self.UNLISTED, self.GREEN, rollup=None,
                       config="check_wait_sec = 120\nmissing_check_sec = 30\n")
        fake = self.loop_on_a_nap_clock()
        self.assertEqual(sum(self.naps), 60)
        self.assert_merged_without_a_fix_turn(fake)

    def test_a_check_still_red_after_its_rerun_gets_the_fix_turn(self):
        self.red_check(green_after_fix=True)
        task = dict(a_task(), body=self.BODY)
        fake, _ = self.loop(Commit("the scripted work"), APPROVE, Idle(""),
                            Commit("fix: the unit failure"), APPROVE, Idle(""),
                            provider=StubProvider(task))
        self.assertEqual(fake.roles, ["implement", "review", "implement"] * 2)
        self.assertIn("CHECK unit", fake.turns[3].goal)
        calls = self.recorded()
        pushes = [n for n, line in enumerate(calls) if line.startswith("git push")]
        (rerun,) = [n for n, line in enumerate(calls) if RERUN in line]
        self.assertLess(pushes[0], rerun)
        self.assertLess(rerun, pushes[1])  # The fix's push follows the rerun.
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("merged",)])

    def test_a_check_red_after_its_rerun_and_fix_parks_without_a_second_rerun(self):
        self.red_check()
        fake, _ = self.loop(Commit("the scripted work"), APPROVE, Idle(""),
                            Commit("fix: the unit failure"), provider=self.provider())
        self.assertEqual(fake.roles,
                         ["implement", "review", "implement", "implement"])
        self.assertEqual(len(self.reruns()), 1)
        self.assertEqual(self.read("SELECT phase, outcome FROM runs"),
                         [("awaiting_merge_approval", None)])
        self.assertIn("checks failure on the head commit", self.question())

    def test_a_refused_rerun_is_warned_and_the_fix_turn_runs(self):
        self.red_check(green_after_fix=True, refuse_rerun=True)
        fake, _ = self.loop(Commit("the scripted work"), APPROVE, Idle(""),
                            Commit("fix: the unit failure"), APPROVE, Idle(""),
                            provider=self.provider())
        self.assertEqual(fake.roles, ["implement", "review", "implement"] * 2)
        self.assertIn("CHECK unit", fake.turns[3].goal)
        (warning,) = [w for w in self.events("warning") if "rerun" in w]
        self.assertIn("unit", warning)
        self.assertIn("HTTP 403", warning)
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("merged",)])

    def test_an_approval_rerun_to_green_keeps_its_sha_on_a_quiet_wait_park(self):
        self.configure('[merge]\nmode = "pr"\napprove = "human"\n'
                       'check_wait_sec = 60\n')
        self.fake_route(states=[self.pr_state()])
        self.naps, red = [], []
        self.enterContext(patch.object(holophyte.pr.github, "SLEEP", self.naps.append))
        self.enterContext(patch(
            "holophyte.pr.pr_status._check_runs_of", lambda *_: [
                self.UNIT if red and not self.reruns() else self.GREEN]))
        self.loop(Commit("the scripted work"), APPROVE, Idle(""),
                  provider=self.provider())
        self.assertIn("waiting for a human to say merge", self.question())
        approved = self.pushed()[-1][1]
        self.serve(self.pr_state(head=approved, review="APPROVED"))
        holophyte.cli.operator.approve(self.project, "KO-131", "merge it",
                                       out=io.StringIO())
        red.append(True)
        self.serve(self.pr_state(
            updated_at=datetime.now(timezone.utc).isoformat()))
        clock = {"side_effect": lambda: sum(self.naps)}
        with patch("holophyte.babysit.babysitter.monotonic", **clock), \
                patch("holophyte.babysit.check_fix.monotonic", **clock):
            self.loop(provider=self.provider())
        self.assertEqual(len(self.reruns()), 1)
        self.assertIn("quiet wait exceeded 60s", self.question())
        self.assertEqual(self.read("SELECT payload FROM runEvents WHERE runId = 2"
                                   " AND kind = 'approval_parked'"),
                         [(f'{{"sha": "{approved}"}}',)])

    def rerun_summary(self):
        (summary,) = self.events("check_rerun")
        return summary

    def test_a_failure_reproduced_locally_skips_the_rerun_for_the_fix_turn(self):
        self.red_check(green_after_fix=True, log=SHARD_LOG)
        fake, _ = self.loop(Commit("a failing test", path=TEST_Y, body=FAILING),
                            APPROVE, Idle(""),
                            Commit("fix: the unit failure"), APPROVE, Idle(""),
                            provider=self.provider())
        self.assertEqual(self.reruns(), [])
        ((skip_id, summary, payload),) = self.read(
            "SELECT id, summary, payload FROM runEvents"
            " WHERE kind = 'check_rerun_skipped'")
        self.assertIn("test_y.Case.test_x", summary)
        self.assertIn("AssertionError", json.loads(payload)["output"])
        ((round_id,),) = self.read(
            "SELECT id FROM runEvents WHERE kind = 'check_fix_round'")
        self.assertLess(skip_id, round_id)
        self.assertEqual(fake.roles, ["implement", "review", "implement"] * 2)
        self.assertIn("- FAIL: test_x (test_y.Case.test_x)", fake.turns[3].goal)
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("merged",)])

    def test_a_reproduced_failure_red_again_after_its_fix_parks_with_no_rerun(self):
        self.red_check(log=SHARD_LOG)
        fake, _ = self.loop(Commit("a failing test", path=TEST_Y, body=FAILING),
                            APPROVE, Idle(""), Commit("fix: the unit failure"),
                            provider=self.provider())
        self.assertEqual(fake.roles,
                         ["implement", "review", "implement", "implement"])
        self.assertEqual(self.reruns(), [])
        self.assertEqual(len(self.events("check_rerun_skipped")), 1)
        self.assertIn("checks failure on the head commit", self.question())

    def test_a_failure_passing_locally_is_rerun_and_merges_green(self):
        self.red_check(self.QUEUED, self.GREEN, log=SHARD_LOG)
        fake, _ = self.loop(Commit("a passing test", path=TEST_Y, body=PASSING),
                            APPROVE, Idle(""), provider=self.provider())
        self.assertEqual(len(self.reruns()), 1)
        candidate = self.pushed()[-1][1]
        self.assertTrue(self.rerun_summary().endswith(
            f"; local run: passed at {candidate[:12]}"))
        self.assertEqual(self.events("check_rerun_skipped"), [])
        self.assert_merged_without_a_fix_turn(fake)

    def test_a_job_log_with_no_unittest_id_is_rerun(self):
        self.red_check(self.QUEUED, self.GREEN,
                       log="python did not pass: failure")
        fake, _ = self.loop(Commit("the scripted work"), APPROVE, Idle(""),
                            provider=self.provider())
        self.assertEqual(len(self.reruns()), 1)
        self.assertTrue(self.rerun_summary().endswith(
            "; local run: no unittest test id in the failed job logs"))
        self.assert_merged_without_a_fix_turn(fake)

    def test_a_named_module_missing_from_the_worktree_is_rerun(self):
        self.red_check(self.QUEUED, self.GREEN)
        self.loop(Commit("the scripted work"), APPROVE, Idle(""),
                  provider=self.provider())
        self.assertEqual(len(self.reruns()), 1)
        self.assertTrue(self.rerun_summary().endswith(
            "; local run: module tests.test_y not found in the worktree"))

    def test_a_local_run_over_its_cap_is_stopped_and_rerun(self):
        self.red_check(self.QUEUED, self.GREEN, log=SHARD_LOG)
        started = monotonic()
        with patch("holophyte.babysit.check_fix.LOCAL_RUN_SEC", 2):
            fake, _ = self.loop(
                Commit("a slow test", path=TEST_Y, body=SLEEPING), APPROVE,
                Idle(""), provider=self.provider())
        self.assertLess(monotonic() - started, 30)
        self.assertEqual(len(self.reruns()), 1)
        self.assertTrue(self.rerun_summary().endswith(
            "; local run: timed out after 2 s"))
        self.assert_merged_without_a_fix_turn(fake)


    def test_a_class_fixture_error_beside_a_reproduced_failure_skips_the_rerun(self):
        self.red_check(log="ERROR: setUpClass (checks.test_sample.SetupBroken)\n"
                       + SHARD_LOG)
        self.loop(Commit("a failing test", path=TEST_Y, body=FAILING),
                  APPROVE, Idle(""), Commit("fix: the unit failure"),
                  provider=self.provider())
        self.assertEqual(self.reruns(), [])
        ((payload,),) = self.read("SELECT payload FROM runEvents"
                                  " WHERE kind = 'check_rerun_skipped'")
        self.assertEqual(json.loads(payload)["ids"], ["test_y.Case.test_x"])

    def test_a_failure_is_reproduced_only_for_the_module_that_ran_it(self):
        for package in ("first", "second"):
            (self.target / package).mkdir()
            (self.target / package / "test_shared.py").write_text(PASSING)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "two passing shared tests")
        self.red_check(log="FAIL: test_x (first.test_shared.Case.test_x)\n"
                       "FAIL: test_x (second.test_shared.Case.test_x)")
        self.loop(Commit("a failing test", path="first/test_shared.py",
                         body=FAILING),
                  APPROVE, Idle(""), Commit("fix: the unit failure"),
                  provider=self.provider())
        self.assertEqual(self.reruns(), [])
        ((payload,),) = self.read("SELECT payload FROM runEvents"
                                  " WHERE kind = 'check_rerun_skipped'")
        self.assertEqual(json.loads(payload)["reproduced"],
                         ["first.test_shared.Case.test_x"])

    def test_in_progress_workflow_run_is_awaited_before_rerun_and_merges_green(self):
        self.red_check(self.QUEUED, self.GREEN,
                       workflow_runs=["in_progress", "in_progress", "completed"])
        fake, _ = self.loop(Commit("the scripted work"), APPROVE, Idle(""),
                            provider=self.provider())
        calls = [line.split("--method ", 1)[1]
                 for line in self.recorded() if RUN_READ in line]
        self.assertEqual(calls, [f"GET {RUN_READ}"] * 3 + [f"POST {RERUN}"])
        self.assertEqual(len(self.naps), 3)
        self.assert_merged_without_a_fix_turn(fake)

    def test_second_job_failing_during_wait_is_not_read_as_rerun_result(self):
        macos_running = dict(self.UNIT, name="macos", status="in_progress",
                             conclusion=None, html_url=JOB + "44", id=44)
        macos_red = dict(macos_running, status="completed",
                         conclusion="failure")
        macos_green = dict(macos_red, html_url=JOB + "45", id=45,
                           conclusion="success")
        self.red_check(workflow_runs=["in_progress", "completed"])
        after_rerun = [[self.GREEN, macos_red], [self.GREEN, macos_green]]

        def check_runs(target, pull, sha):
            if self.reruns():
                return (after_rerun.pop(0) if len(after_rerun) > 1
                        else after_rerun[0])
            reads = sum(f"GET {RUN_READ}" in line for line in self.recorded())
            return ([self.UNIT, macos_red] if reads >= 2
                    else [self.UNIT, macos_running])

        self.enterContext(patch("holophyte.pr.pr_status._check_runs_of",
                                check_runs))
        fake, _ = self.loop(Commit("the scripted work"), APPROVE, Idle(""),
                            provider=self.provider())
        self.assertEqual(len(self.reruns()), 1)
        (event,) = self.events("check_rerun")
        self.assertIn("unit", event)
        self.assertIn("macos", event)
        self.assert_merged_without_a_fix_turn(fake)

    def test_workflow_run_still_in_progress_after_check_wait_warns_and_fixes(self):
        self.red_check(green_after_fix=True, config="check_wait_sec = 60\n",
                       workflow_runs=["in_progress"])
        fake = self.loop_on_a_nap_clock(
            Commit("fix: the unit failure"), APPROVE, Idle(""))
        self.assertEqual(self.reruns(), [])
        self.assertEqual(sum(self.naps), 60)
        (warning,) = [w for w in self.events("warning") if "rerun" in w]
        self.assertIn("unit", warning)
        self.assertIn("77", warning)
        self.assertIn("in progress", warning)
        self.assertIn("60s", warning)
        self.assertEqual(fake.roles, ["implement", "review", "implement"] * 2)
        self.assertIn("CHECK unit", fake.turns[3].goal)
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("merged",)])

    def test_pause_during_workflow_run_wait_stops_without_sending_a_rerun(self):
        self.red_check(self.GREEN, workflow_runs=["in_progress", "completed"])

        def sleep_and_pause(seconds):
            self.naps.append(seconds)
            if len(self.naps) > 1:
                return
            conn = store.open(self.db)
            try:
                (run_id,) = conn.execute(
                    "SELECT id FROM runs WHERE endedAt IS NULL").fetchone()
                store.pause(conn, run_id, "operator pause during wait")
            finally:
                conn.close()

        self.enterContext(patch.object(holophyte.pr.github, "SLEEP",
                                       sleep_and_pause))
        fake, _ = self.loop(Commit("the scripted work"), APPROVE, Idle(""),
                            provider=self.provider())
        self.assertEqual(len(self.naps), 1)
        self.assertEqual(self.reruns(), [])
        self.assertEqual(fake.roles, ["implement", "review", "implement"])
        self.assertEqual(self.read("SELECT outcome, resumePhase FROM runs"),
                         [("paused", "merge_gate")])

    def test_new_commit_pushed_during_wait_ends_wait_without_sending_a_rerun(self):
        foreign = self.git("commit-tree", f"{self.base}^{{tree}}",
                           "-m", "foreign commit").strip()
        self.red_check(self.GREEN, config="check_wait_sec = 600\n",
                       workflow_runs=["in_progress"])

        def push_foreign_during_wait(seconds):
            self.naps.append(seconds)
            if len(self.naps) == 1:
                self.serve(self.pr_state(head=foreign, checks="PENDING"))

        self.enterContext(patch.object(holophyte.pr.github, "SLEEP",
                                       push_foreign_during_wait))
        with patch("holophyte.pr.pr_head._remote_head", return_value=foreign):
            fake, _ = self.loop(Commit("the scripted work"), APPROVE, Idle(""),
                                provider=self.provider())
        self.assertEqual(len(self.naps), 1)
        self.assertEqual(self.reruns(), [])
        self.assertEqual(fake.roles, ["implement", "review", "implement"])
        self.assertIn("someone else pushed", self.question())
        self.assertEqual(self.read("SELECT phase, outcome FROM runs"),
                         [("awaiting_merge_approval", None)])

    def test_unreadable_workflow_run_status_tries_rerun_and_handles_refusal(self):
        self.red_check(green_after_fix=True, refuse_rerun=True,
                       workflow_runs=[None])
        fake, _ = self.loop(Commit("the scripted work"), APPROVE, Idle(""),
                            Commit("fix: the unit failure"), APPROVE, Idle(""),
                            provider=self.provider())
        calls = [line.split("--method ", 1)[1]
                 for line in self.recorded() if RUN_READ in line]
        self.assertEqual(calls, [f"GET {RUN_READ}", f"POST {RERUN}"])
        self.assertEqual(self.naps, [])
        (warning,) = [w for w in self.events("warning") if "rerun" in w]
        self.assertIn("HTTP 403", warning)
        self.assertEqual(fake.roles, ["implement", "review", "implement"] * 2)
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("merged",)])

    def test_sibling_failing_during_local_run_is_not_read_as_rerun_result(self):
        macos_running = dict(self.UNIT, name="macos", status="in_progress",
                             conclusion=None, html_url=JOB + "44", id=44)
        macos_red = dict(macos_running, status="completed",
                         conclusion="failure")
        macos_green = dict(macos_red, html_url=JOB + "45", id=45,
                           conclusion="success")
        self.red_check(log=SHARD_LOG, workflow_runs=["completed"])
        after_rerun = [[self.GREEN, macos_red], [self.GREEN, macos_green]]

        def check_runs(target, pull, sha):
            if self.reruns():
                return (after_rerun.pop(0) if len(after_rerun) > 1
                        else after_rerun[0])
            reads = sum(f"GET {RUN_READ}" in line for line in self.recorded())
            return ([self.UNIT, macos_red] if reads >= 1
                    else [self.UNIT, macos_running])

        self.enterContext(patch("holophyte.pr.pr_status._check_runs_of",
                                check_runs))
        fake, _ = self.loop(Commit("a passing test", path=TEST_Y, body=PASSING),
                            APPROVE, Idle(""), provider=self.provider())
        self.assertEqual(len(self.reruns()), 1)
        (event,) = self.events("check_rerun")
        self.assertIn("unit", event)
        self.assertIn("macos", event)
        self.assert_merged_without_a_fix_turn(fake)

    def test_newly_failing_workflow_discovered_during_wait_refreshes_before_rerun(self):
        run88_read = "repos/example/repo/actions/runs/88"
        job88 = "https://github.com/example/repo/actions/runs/88/job/"
        lint_red = dict(self.UNIT, name="lint", html_url=job88 + "50", id=50)
        lint_green = dict(lint_red, html_url=job88 + "52", id=52,
                          conclusion="success")
        docs_running = dict(self.UNIT, name="docs", status="in_progress",
                            conclusion=None, html_url=job88 + "51", id=51)
        docs_red = dict(docs_running, status="completed", conclusion="failure")
        docs_green = dict(docs_red, html_url=job88 + "53", id=53,
                          conclusion="success")
        self.red_check(workflow_runs=["in_progress", "completed", "completed"])
        after_rerun = [[self.GREEN, lint_green, docs_red],
                       [self.GREEN, lint_green, docs_green]]

        def check_runs(target, pull, sha):
            if len(self.reruns()) >= 2:
                return (after_rerun.pop(0) if len(after_rerun) > 1
                        else after_rerun[0])
            calls = self.recorded()
            if any(f"GET {run88_read}" in line for line in calls):
                return [self.UNIT, lint_red, docs_red]
            if sum(f"GET {RUN_READ}" in line for line in calls) >= 2:
                return [self.UNIT, lint_red, docs_running]
            return [self.UNIT]

        self.enterContext(patch("holophyte.pr.pr_status._check_runs_of",
                                check_runs))
        fake, _ = self.loop(Commit("the scripted work"), APPROVE, Idle(""),
                            provider=self.provider())
        self.assertEqual(len(self.reruns()), 2)
        (event,) = self.events("check_rerun")
        self.assertIn("unit", event)
        self.assertIn("lint", event)
        self.assertIn("docs", event)
        self.assert_merged_without_a_fix_turn(fake)

    def test_workflow_wait_timeout_awaits_failed_check_on_fix_commit(self):
        lint_green = dict(self.GREEN, name="lint", html_url=JOB + "90", id=90)
        self.red_check(config="check_wait_sec = 60\n",
                       workflow_runs=["in_progress"])
        heads = []

        def check_runs(target, pull, sha):
            if sha not in heads:
                heads.append(sha)
            return [self.UNIT] if sha == heads[0] else [lint_green]

        self.enterContext(patch("holophyte.pr.pr_status._check_runs_of",
                                check_runs))
        self.loop_on_a_nap_clock(
            Commit("fix: the unit failure"), APPROVE, Idle(""))
        self.assertEqual(self.reruns(), [])
        self.assertEqual(sum(self.naps), 120)
        self.assertFalse([v for kind, v in self.api_calls() if kind == "merge"])
        self.assertEqual(self.read("SELECT phase, outcome FROM runs"),
                         [("awaiting_merge_approval", None)])
        self.assertIn("pending checks exceeded 60s on the pull request",
                      self.question())

    def test_pause_during_final_status_poll_at_deadline_stops_without_fix_turn(self):
        self.red_check(green_after_fix=True, config="check_wait_sec = 60\n",
                       workflow_runs=["in_progress"])
        real = holophyte.pr.pr_status.pr_state
        paused = []

        def pr_state_and_pause(target, pull):
            state = real(target, pull)
            if not paused and sum(self.naps) >= 60:
                paused.append(True)
                conn = store.open(self.db)
                try:
                    (run_id,) = conn.execute(
                        "SELECT id FROM runs WHERE endedAt IS NULL").fetchone()
                    store.pause(conn, run_id, "operator pause at deadline")
                finally:
                    conn.close()
            return state

        self.enterContext(patch.object(holophyte.pr.pr_status, "pr_state",
                                       pr_state_and_pause))
        fake = self.loop_on_a_nap_clock(
            Commit("fix: the unit failure"), APPROVE, Idle(""))
        self.assertTrue(paused)
        self.assertEqual(self.reruns(), [])
        self.assertEqual(self.events("warning"), [])
        self.assertEqual(self.events("check_fix_round"), [])
        self.assertEqual(fake.roles, ["implement", "review", "implement"])
        self.assertEqual(self.read("SELECT outcome, resumePhase FROM runs"),
                         [("paused", "merge_gate")])

    def test_sibling_failing_before_completed_read_is_not_rerun_result(self):
        macos_red = dict(self.UNIT, name="macos", html_url=JOB + "44", id=44)
        macos_green = dict(macos_red, html_url=JOB + "45", id=45,
                           conclusion="success")
        self.red_check(log="python did not pass: failure",
                       workflow_runs=["completed"])
        after_rerun = [[self.GREEN, macos_red], [self.GREEN, macos_green]]

        def check_runs(target, pull, sha):
            if self.reruns():
                return (after_rerun.pop(0) if len(after_rerun) > 1
                        else after_rerun[0])
            reads = sum(f"GET {RUN_READ}" in line for line in self.recorded())
            return [self.UNIT, macos_red] if reads >= 1 else [self.UNIT]

        self.enterContext(patch("holophyte.pr.pr_status._check_runs_of",
                                check_runs))
        fake, _ = self.loop(Commit("the scripted work"), APPROVE, Idle(""),
                            provider=self.provider())
        self.assertEqual(len(self.reruns()), 1)
        (event,) = self.events("check_rerun")
        self.assertIn("unit", event)
        self.assertIn("macos", event)
        self.assert_merged_without_a_fix_turn(fake)

    def test_advisory_bot_comment_during_wait_does_not_spend_rerun_allowance(
            self):
        self.red_check(
            self.QUEUED, self.GREEN,
            config='bot_threads = "advisory"\n',
            workflow_runs=["in_progress", "completed"],
            states=[self.pr_state(), self.pr_state([self.NIT]),
                    self.pr_state()])
        fake, _ = self.loop(Commit("the scripted work"), APPROVE, Idle(""),
                            provider=self.provider())
        self.assertEqual(len(self.reruns()), 1)
        self.assertEqual(len(self.events("bot_finding")), 1)
        self.assertEqual(self.events("check_fix_round"), [])
        self.assert_merged_without_a_fix_turn(fake)

    def test_declined_bot_thread_during_wait_preserves_rerun_eligibility(self):
        self.red_check(
            self.QUEUED, self.GREEN,
            config='bot_authors = ["style-bot"]\n',
            workflow_runs=["in_progress", "completed", "completed"],
            states=[self.pr_state(), self.pr_state([self.NIT]),
                    self.pr_state()])
        fake, _ = self.loop(Commit("the scripted work"), APPROVE, Idle(""),
                            Reply("THREAD 1: DECLINE -- style preference"),
                            provider=self.provider())
        self.assertEqual(len(self.reruns()), 1)
        self.assertEqual(self.events("check_fix_round"), [])
        self.assertEqual(fake.roles,
                         ["implement", "review", "implement", "adjudicate"])
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("merged",)])

    def test_slow_initial_workflow_status_read_counts_against_check_wait(self):
        self.red_check(self.GREEN, green_after_fix=True,
                       config="check_wait_sec = 60\n",
                       workflow_runs=["in_progress", "completed"])
        now = [0.0]
        real_rest = holophyte.pr.github.rest

        def slow_rest(target, pull, method, path, *args, **kwargs):
            if method == "GET" and "/actions/runs/" in path:
                now[0] += 75
            return real_rest(target, pull, method, path, *args, **kwargs)

        def sleep_on_clock(seconds):
            self.naps.append(seconds)
            now[0] += seconds

        self.enterContext(patch.object(holophyte.pr.github, "rest", slow_rest))
        self.enterContext(patch.object(holophyte.pr.github, "SLEEP",
                                       sleep_on_clock))
        clock = {"side_effect": lambda: now[0]}
        with patch("holophyte.babysit.babysitter.monotonic", **clock), \
                patch("holophyte.babysit.check_fix.monotonic", **clock):
            fake, _ = self.loop(Commit("the scripted work"), APPROVE, Idle(""),
                                Commit("fix: the unit failure"), APPROVE,
                                Idle(""), provider=self.provider())
        self.assertEqual(self.reruns(), [])
        self.assertEqual(self.naps, [])
        (warning,) = [w for w in self.events("warning") if "rerun" in w]
        self.assertIn("unit", warning)
        self.assertIn("77", warning)
        self.assertIn("in progress", warning)
        self.assertIn("60s", warning)
        self.assertEqual(fake.roles, ["implement", "review", "implement"] * 2)
        self.assertIn("CHECK unit", fake.turns[3].goal)
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("merged",)])

    def test_foreign_head_during_slow_initial_status_read_stops_without_fix_round(
            self):
        foreign = self.git("commit-tree", f"{self.base}^{{tree}}",
                           "-m", "foreign commit").strip()
        self.red_check(self.GREEN, config="check_wait_sec = 60\n",
                       workflow_runs=["in_progress"])
        now = [0.0]
        real_rest = holophyte.pr.github.rest

        def slow_rest(target, pull, method, path, *args, **kwargs):
            if method == "GET" and "/actions/runs/" in path:
                now[0] += 75
                self.serve(self.pr_state(head=foreign, checks="PENDING"))
            return real_rest(target, pull, method, path, *args, **kwargs)

        def sleep_on_clock(seconds):
            self.naps.append(seconds)
            now[0] += seconds

        self.enterContext(patch.object(holophyte.pr.github, "rest", slow_rest))
        self.enterContext(patch.object(holophyte.pr.github, "SLEEP",
                                       sleep_on_clock))
        clock = {"side_effect": lambda: now[0]}
        with patch("holophyte.babysit.babysitter.monotonic", **clock), \
                patch("holophyte.babysit.check_fix.monotonic", **clock), \
                patch("holophyte.pr.pr_head._remote_head",
                      return_value=foreign):
            fake, _ = self.loop(Commit("the scripted work"), APPROVE, Idle(""),
                                Commit("fix: should not run"), APPROVE,
                                Idle(""), provider=self.provider())
        self.assertEqual(self.reruns(), [])
        self.assertEqual(self.naps, [])
        self.assertEqual(self.events("warning"), [])
        self.assertEqual(self.events("check_fix_round"), [])
        self.assertEqual(fake.roles, ["implement", "review", "implement"])
        self.assertIn("someone else pushed", self.question())
        self.assertEqual(self.read("SELECT phase, outcome FROM runs"),
                         [("awaiting_merge_approval", None)])

    def test_live_maintainer_note_during_wait_interrupts_and_is_processed_once(
            self):
        self.red_check(green_after_fix=True,
                       workflow_runs=["in_progress", "completed"])
        note = "also log the port"

        def sleep_and_note(seconds):
            self.naps.append(seconds)
            if len(self.naps) > 1:
                return
            conn = store.open(self.db)
            try:
                (run_id,) = conn.execute(
                    "SELECT id FROM runs WHERE endedAt IS NULL").fetchone()
                store.operator_notes.note_live(conn, run_id, note, "maintainer")
            finally:
                conn.close()

        self.enterContext(patch.object(holophyte.pr.github, "SLEEP",
                                       sleep_and_note))
        fake, _ = self.loop(Commit("the scripted work"), APPROVE, Idle(""),
                            Commit("fix: log the port"), APPROVE, Idle(""),
                            provider=self.provider())
        self.assertEqual(len(self.naps), 1)
        self.assertEqual(self.reruns(), [])
        self.assertEqual(len(self.events("operator_note_consumed")), 1)
        self.assertEqual(fake.roles, ["implement", "review", "implement"] * 2)
        threads_section = fake.turns[3].goal.split("Threads to address:")[1]
        self.assertIn(note, threads_section)
        self.assertEqual(threads_section.count("Cite operator_note event "), 1)
        self.assertNotIn("THREAD 2", threads_section)
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("merged",)])


if __name__ == "__main__":
    unittest.main()
