"""A pause of a run parked for approval holds it where it is parked: nothing
releases it toward a merge until `--resume`, a merge made on GitHub still
lands, and the operator's commands run through the real command line.

Run: python3 -m unittest discover -s tests -p 'test_pause_parked.py' -v
"""
import contextlib
import io
import sys
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
import test_pullrequest_parked  # noqa: E402
from fake_agent import APPROVE, Commit, Idle  # noqa: E402
from loop_fixture import MergeModeFixture, StubProvider, a_task  # noqa: E402

import holophyte.cli.entry  # noqa: E402
import holophyte.host.reconcile  # noqa: E402
import holophyte.loop.pause_notice  # noqa: E402
import holophyte.pr.pr_status  # noqa: E402
import store  # noqa: E402
from holophyte.serve.views import attention  # noqa: E402

BOARD = '[board]\nproject_id = "p-1"\nteam = "T"\n'


class PausedWhileParking(StubProvider):
    """A board the operator pauses from as the ticket leaves In Progress:
    after the worker's last stop check, before the run is parked."""

    def __init__(self, pause):
        super().__init__(a_task())
        self.pause = pause

    def set_state(self, issue_id, state):
        super().set_state(issue_id, state)
        if state == "Todo":
            self.pause()


class IssueLabels:
    """The labels GitHub holds on the pull request. `during` maps a method to
    what the operator runs while GitHub is still answering its first call."""

    def __init__(self, **during):
        self.on = set()
        self.during = during

    def rest(self, target, pull, method, path, payload=None):
        self.during.pop(method, lambda: None)()
        if method == "POST":
            self.on.update(payload["labels"])
        else:
            self.on.discard(unquote(path.rpartition("/")[2]))


class PauseParkedTests(MergeModeFixture):
    Parked = test_pullrequest_parked.ParkedPullRequestTests
    OPEN_PULL, T1, T2 = Parked.OPEN_PULL, Parked.T1, Parked.T2

    def cli(self, *args):
        """What the command printed, or the refusal it exited with."""
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                holophyte.cli.entry.cli([str(self.target), *args])
        except SystemExit as refused:
            return str(refused)
        return out.getvalue()

    def pause_park(self):
        self.cli("--pause", "KO-131", "--note", "hold the release")
        self.assert_park_paused()

    def assert_park_paused(self):
        self.assertEqual(
            self.read("SELECT r.phase, i.action, i.guidance FROM runs r"
                      " JOIN interventions i ON i.id = r.stopRequested"),
            [("awaiting_merge_approval", "pause", "hold the release")])

    def resume_park(self):
        self.cli("--resume", "KO-131", "--note", "release is out")
        self.assertEqual(self.read("SELECT stopRequested FROM runs"), [(None,)])

    def parked_on_quiet_checks(self, seen="SUCCESS"):
        """A green pull request, approved automatically, in its quiet period;
        the park recorded its checks as `seen`."""
        fresh = datetime.now(timezone.utc).isoformat()
        self.configure(BOARD + '[merge]\nmode = "pr"\napprove = "auto"\n')
        self.fake_route(states=[self.pr_state(updated_at=fresh)])
        self.green = self.Parked.open_pull(self, fresh, 0, checks="SUCCESS")
        self.red = self.Parked.open_pull(self, fresh, 0, checks="FAILURE")
        self.pending = self.Parked.open_pull(self, fresh, 0, checks="PENDING")
        self.Parked.fake_client(
            self, self.green if seen == "SUCCESS" else self.pending)
        with patch.object(sys, "stdout", io.StringIO()):
            self.loop(Commit("the scripted work"), APPROVE, Idle(""),
                      provider=self.provider())
        self.assertEqual(self.read("SELECT phase, parkKind FROM runs"),
                         [("awaiting_merge_approval", "ci")])
        self.parked_ago(200)

    def parked_ago(self, seconds):
        """`[merge] pr_poll_sec` counts from the run's last heartbeat."""
        with contextlib.closing(store.open(self.db)) as conn, conn:
            conn.execute("UPDATE runs SET lastHeartbeat = ?",
                         (int((time.time() - seconds) * 1000),))

    def labels(self, **during):
        labels = IssueLabels(**during)
        self.enterContext(patch.object(
            holophyte.loop.pause_notice, "rest", labels.rest))
        return labels

    def reconcile(self, pull, later=300, points=5000):
        """One sweep reading `pull`, `later` seconds from now, GitHub
        answering with `points` of its hourly budget left."""
        budget = holophyte.host.reconcile.GitHubBudget()
        self.Parked.fake_client(self, pull, rate={
            "remaining": points, "resetAt": "2999-01-01T00:00:00Z"})
        now = time.time() + later
        with contextlib.closing(store.open(self.db)) as conn, \
                patch("holophyte.host.ci_wake.time", return_value=now), \
                patch("holophyte.host.reconcile.GITHUB_BUDGET", budget), \
                patch.object(sys, "stdout", io.StringIO()):
            holophyte.host.reconcile._reconcile_pull_requests(
                self.project, conn, 1, StubProvider())

    def test_an_approval_of_a_paused_ticket_merges_nothing_until_it_is_resumed(self):
        self.configure(BOARD + '[merge]\napprove = "human"\n')
        self.loop(Commit("the scripted work"), APPROVE)

        self.cli("--pause", "KO-131", "--note", "hold the release")
        refusal = self.cli("--approve", "KO-131")
        self.loop()

        self.assertNotIn("the scripted work", self.subjects())
        self.assertIn("paused: hold the release", refusal)
        self.assertIn("--resume KO-131", refusal)

        self.cli("--resume", "KO-131", "--note", "release is out")
        self.assertEqual(self.read("SELECT status, blockedQuestion FROM tickets"),
                         [("blocked_on_operator", "merge?")])
        self.cli("--approve", "KO-131")
        self.loop()

        self.assertIn("the scripted work", self.subjects())
        self.assertEqual(self.read("SELECT outcome FROM runs ORDER BY id"),
                         [("abandoned",), ("merged",)])

    def test_a_pause_during_an_approval_refuses_it(self):
        self.configure(BOARD + '[merge]\napprove = "human"\n')
        self.loop(Commit("the scripted work"), APPROVE)
        approve = store.approve

        def paused_first(*args, **kwargs):
            self.pause_park()
            return approve(*args, **kwargs)

        with patch.object(store, "approve", paused_first):
            refusal = self.cli("--approve", "KO-131")

        self.assertIn("paused: hold the release", refusal)
        self.assertEqual(self.read("SELECT status FROM tickets"),
                         [("blocked_on_operator",)])

    def test_a_resume_during_an_approval_does_not_skip_the_readiness_check(self):
        """Paused when `--approve` reads the run, resumed before it would write."""
        self.configure(BOARD + '[merge]\nmode = "pr"\napprove = "human"\n')
        fresh = datetime.now(timezone.utc).isoformat()
        self.fake_route(states=[self.pr_state(updated_at=fresh)])
        self.Parked.fake_client(
            self, self.Parked.open_pull(self, fresh, 0, checks="FAILURE"))
        self.loop(Commit("the scripted work"), APPROVE, Idle(""),
                  provider=self.provider())
        self.pause_park()
        approve = store.approve

        def resumed_first(*args, **kwargs):
            self.resume_park()
            return approve(*args, **kwargs)

        with patch.object(store, "approve", resumed_first):
            paused = self.cli("--approve", "KO-131")

        self.assertIn("paused: hold the release", paused)
        self.assertEqual(self.read("SELECT status FROM tickets"),
                         [("blocked_on_operator",)])

        self.resume_park()
        self.assertIn("nothing approved", self.cli("--approve", "KO-131"))

    def test_a_pause_the_worker_never_acted_on_holds_the_run_it_parked(self):
        paused_in = []

        def pause():
            paused_in.extend(self.read("SELECT phase FROM runs"))
            self.cli("--pause", "KO-131", "--note", "hold the release")

        self.configure(BOARD + '[merge]\napprove = "human"\n')
        self.loop(Commit("the scripted work"), APPROVE,
                  provider=PausedWhileParking(pause))
        self.assertEqual(len(paused_in), 1)
        self.assertNotIn(paused_in[0][0], store.PARKED_PHASES)
        self.assertEqual(self.read("SELECT phase, endedAt FROM runs"),
                         [("awaiting_merge_approval", None)])

        refusal = self.cli("--approve", "KO-131")

        self.assertIn("paused: hold the release", refusal)
        self.assertEqual(self.read("SELECT status FROM tickets"),
                         [("blocked_on_operator",)])

        self.cli("--resume", "KO-131", "--note", "release is out")
        self.cli("--approve", "KO-131")

        self.assertEqual(self.read("SELECT status FROM tickets"), [("ready",)])

    def test_green_checks_release_a_paused_run_once_resumed_and_quiet(self):
        self.parked_on_quiet_checks()
        self.pause_park()

        self.reconcile(self.green)

        self.assertEqual(self.read("SELECT status FROM tickets"),
                         [("blocked_on_operator",)])

        self.resume_park()
        self.reconcile(self.green, later=0)

        self.assertEqual(self.read("SELECT status FROM tickets"),
                         [("blocked_on_operator",)])

        self.reconcile(self.green)

        self.assertEqual(self.read("SELECT status FROM tickets"), [("ready",)])

    def test_checks_that_went_green_during_the_pause_release_it_once_resumed(self):
        self.parked_on_quiet_checks(seen="PENDING")
        self.pause_park()
        self.reconcile(self.green, later=0)
        self.assertEqual(self.read("SELECT status FROM tickets"),
                         [("blocked_on_operator",)])

        self.resume_park()
        self.reconcile(self.green, later=0)

        self.assertEqual(self.read("SELECT status FROM tickets"), [("ready",)])

    def test_checks_red_then_green_during_the_pause_release_it_once_resumed(self):
        self.parked_on_quiet_checks(seen="PENDING")
        self.pause_park()
        self.reconcile(self.red, later=0)
        self.reconcile(self.green, later=0)

        self.resume_park()
        self.assert_green_checks_release_the_park()

    def reconcile_during(self, command, pull, **sweep):
        """A sweep the operator runs `command` under while GitHub answers."""
        read = holophyte.pr.pr_status.pull_status

        def pull_status(*args):
            status = read(*args)
            self.cli(command, "KO-131", "--note", "hold the release")
            return status

        with patch.object(holophyte.pr.pr_status, "pull_status", pull_status):
            self.reconcile(pull, **sweep)

    def reconcile_paused_mid_read(self, pull, **sweep):
        self.reconcile_during("--pause", pull, **sweep)
        self.assert_park_paused()

    def assert_green_checks_release_the_park(self):
        self.assertEqual(self.read("SELECT status FROM tickets"),
                         [("blocked_on_operator",)])
        self.parked_ago(200)
        self.reconcile(self.green, later=0)
        self.assertEqual(self.read("SELECT status FROM tickets"), [("ready",)])

    def test_a_pause_during_a_read_of_green_checks_releases_nothing(self):
        self.parked_on_quiet_checks(seen="PENDING")

        self.reconcile_paused_mid_read(self.green, later=0)

        self.resume_park()
        self.assert_green_checks_release_the_park()

    def test_throttled_sweeps_around_a_resume_keep_the_green_wake(self):
        self.parked_on_quiet_checks(seen="PENDING")
        self.parked_ago(0)

        self.reconcile_paused_mid_read(self.green, later=0)
        self.resume_park()
        self.reconcile(self.green, later=0)

        self.assert_green_checks_release_the_park()

    def test_low_budget_sweeps_around_a_resume_keep_the_green_wake(self):
        self.parked_on_quiet_checks(seen="PENDING")

        self.reconcile_paused_mid_read(self.green, later=0, points=10)
        self.resume_park()
        self.reconcile(self.green, later=0, points=10)

        self.assert_green_checks_release_the_park()

    def test_a_resume_during_a_read_of_green_checks_keeps_the_wake(self):
        self.parked_on_quiet_checks(seen="PENDING")
        self.pause_park()

        self.reconcile_during("--resume", self.green, later=0)

        self.assertEqual(self.read("SELECT stopRequested FROM runs"), [(None,)])
        self.assert_green_checks_release_the_park()

    def test_overdue_checks_do_not_expire_a_park_paused_while_github_is_read(self):
        self.parked_on_quiet_checks(seen="PENDING")
        park = "SELECT t.blockedQuestion, r.parkKind FROM tickets t, runs r"
        before = self.read(park)

        self.reconcile_paused_mid_read(self.pending, later=10**6)

        self.assertEqual(self.read(park), before)
        self.resume_park()
        self.reconcile(self.green, later=0)
        self.assertEqual(self.read("SELECT status FROM tickets"), [("ready",)])

    def test_empty_wakes_keep_the_question_of_a_park_paused_mid_read(self):
        self.parked_on_quiet_checks(seen="PENDING")
        with contextlib.closing(store.open(self.db)) as conn:
            store.record_event(conn, 1, "pr_empty_wakes", "2")
        question = self.read("SELECT blockedQuestion FROM tickets")

        self.reconcile_paused_mid_read(self.pending, later=0)

        self.assertEqual(self.read("SELECT blockedQuestion FROM tickets"), question)

    def test_a_review_comment_made_during_the_pause_wakes_it_once_resumed(self):
        """GitHub was down when the run parked, so the park saw no activity."""
        self.configure(BOARD + '[merge]\nmode = "pr"\napprove = "human"\n')
        self.fake_route()
        self.Parked.fake_client(self, OSError("GitHub is down"))
        self.loop(Commit("the scripted work"), APPROVE, Idle(""),
                  provider=self.provider())
        self.assertEqual(self.read("SELECT phase, prSeenAt FROM runs"),
                         [("awaiting_merge_approval", None)])
        self.parked_ago(200)
        self.pause_park()
        commented = self.Parked.open_pull(self, self.T2, 1)
        self.reconcile(self.Parked.open_pull(self, self.T1, 0))
        self.reconcile(commented)
        self.assertEqual(self.read("SELECT status FROM tickets"),
                         [("blocked_on_operator",)])

        self.resume_park()
        self.reconcile(commented)

        self.assertEqual(self.read("SELECT status FROM tickets"), [("ready",)])

    def test_a_resume_overtaking_the_pauses_label_leaves_none(self):
        self.parked_on_quiet_checks()
        labels = self.labels(POST=self.resume_park)

        self.cli("--pause", "KO-131", "--note", "hold the release")

        self.assertEqual(self.read("SELECT stopRequested FROM runs"), [(None,)])
        self.assertEqual(labels.on, set())

    def test_a_pause_overtaking_the_resumes_unlabel_keeps_the_label(self):
        self.parked_on_quiet_checks()
        labels = self.labels(DELETE=self.pause_park)
        self.pause_park()

        self.cli("--resume", "KO-131", "--note", "release is out")

        self.assert_park_paused()
        self.assertEqual(labels.on, {"holophyte:paused"})

    def test_a_pull_request_closed_on_github_loses_the_pause_label(self):
        self.parked_on_quiet_checks()
        labels = self.labels()
        self.pause_park()
        self.assertEqual(labels.on, {"holophyte:paused"})

        self.reconcile(self.Parked.CLOSED_PULL)

        self.assertEqual(self.read("SELECT outcome FROM runs"), [("rejected",)])
        self.assertEqual(labels.on, set())

    def test_a_pull_request_merged_on_github_lands_its_paused_run(self):
        self.parked_on_quiet_checks()
        labels = self.labels()
        self.pause_park()

        self.reconcile(self.Parked.MERGED_PULL)

        self.assertEqual(labels.on, set())

        self.assertEqual(self.read("SELECT outcome, mergeSha FROM runs"),
                         [("merged", self.MERGE_SHA)])
        self.assertEqual(self.read("SELECT status FROM tickets"), [("merged",)])

    def test_attention_lists_a_paused_park_as_paused_until_its_resume(self):
        self.parked_on_quiet_checks()

        def listed():
            return [(item["kind"], item.get("note"), item["asked_ms"])
                    for item in attention(self.project)[1]["items"]
                    if item.get("ticket") == "KO-131"]

        waiting = listed()
        self.assertEqual([item[:2] for item in waiting], [("pr_open", None)])
        self.cli("--pause", "KO-131", "--note", "hold the release")
        ((paused_ms,),) = self.read(
            "SELECT at FROM interventions WHERE action = 'pause'")
        self.assertGreater(paused_ms, waiting[0][2])
        self.assertEqual(listed(), [("paused", "hold the release", paused_ms)])
        self.cli("--resume", "KO-131", "--note", "release is out")
        self.assertEqual(listed(), waiting)


if __name__ == "__main__":
    unittest.main()
