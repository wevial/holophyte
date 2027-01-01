"""A pause of a run parked for approval holds it where it is parked: nothing
releases it toward a merge until `--resume`, a merge made on GitHub still
lands, and the operator's commands run through the real command line.

Run: python3 -m unittest discover -s tests -p 'test_pause_parked.py' -v
"""
import contextlib
import io
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
import test_pullrequest_parked  # noqa: E402
from fake_agent import APPROVE, Commit, Idle  # noqa: E402
from loop_fixture import MergeModeFixture, StubProvider, a_task  # noqa: E402

import holophyte.cli.entry  # noqa: E402
import holophyte.host.reconcile  # noqa: E402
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


class PauseParkedTests(MergeModeFixture):
    Parked = test_pullrequest_parked.ParkedPullRequestTests
    OPEN_PULL = Parked.OPEN_PULL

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
        self.assertEqual(
            self.read("SELECT r.phase, i.action, i.guidance FROM runs r"
                      " JOIN interventions i ON i.id = r.stopRequested"),
            [("awaiting_merge_approval", "pause", "hold the release")])

    def resume_park(self):
        self.cli("--resume", "KO-131", "--note", "release is out")
        self.assertEqual(self.read("SELECT stopRequested FROM runs"), [(None,)])

    def parked_on_pending_checks(self):
        """A pull request approved automatically, its checks still running."""
        self.parked_at = datetime.now(timezone.utc)
        self.configure(BOARD + '[merge]\nmode = "pr"\napprove = "auto"\n')
        self.fake_route(states=[self.pr_state(updated_at=self.parked_at.isoformat())])
        self.pending = self.pull("PENDING")
        self.Parked.fake_client(self, self.pending)
        with patch.object(sys, "stdout", io.StringIO()):
            self.loop(Commit("the scripted work"), APPROVE, Idle(""),
                      provider=self.provider())
        self.assertEqual(self.read("SELECT phase, parkKind FROM runs"),
                         [("awaiting_merge_approval", "ci")])
        with contextlib.closing(store.open(self.db)) as conn, conn:
            conn.execute("UPDATE runs SET lastHeartbeat = lastHeartbeat - 200000")

    def pull(self, checks, updated=0):
        """The pull request last updated `updated` seconds after the park."""
        at = self.parked_at + timedelta(seconds=updated)
        return self.Parked.open_pull(self, at.isoformat(), 0, checks=checks)

    def reconcile(self, pull, later=0):
        """One sweep reading `pull`, `later` seconds after the park."""
        self.Parked.fake_client(self, pull)
        now = self.parked_at.timestamp() + later
        with contextlib.closing(store.open(self.db)) as conn, \
                patch("holophyte.host.ci_wake.time", return_value=now), \
                patch.object(sys, "stdout", io.StringIO()):
            holophyte.host.reconcile._reconcile_pull_requests(
                self.project, conn, 1, StubProvider())

    def reconcile_paused_mid_read(self, pull, later=0):
        """A sweep the operator pauses the run under while GitHub answers."""
        read = holophyte.pr.pr_status.pull_status

        def pull_status(*args):
            status = read(*args)
            self.pause_park()
            return status

        with patch.object(holophyte.pr.pr_status, "pull_status", pull_status):
            self.reconcile(pull, later)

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

    def test_checks_green_during_the_pause_release_it_once_resumed_and_quiet(self):
        """`[merge] pr_quiet_sec` is 300 and counts from the last update."""
        self.parked_on_pending_checks()
        green = self.pull("SUCCESS", updated=100)
        held = [("blocked_on_operator",)]
        self.pause_park()
        self.reconcile(green, later=401)
        self.assertEqual(self.read("SELECT status FROM tickets"), held)

        self.resume_park()
        self.reconcile(green, later=399)
        self.assertEqual(self.read("SELECT status FROM tickets"), held)

        self.reconcile(green, later=401)
        self.assertEqual(self.read("SELECT status FROM tickets"), [("ready",)])

    def test_a_pause_during_a_read_of_green_checks_releases_nothing(self):
        self.parked_on_pending_checks()

        self.reconcile_paused_mid_read(self.pull("SUCCESS"))

        self.assertEqual(self.read("SELECT status FROM tickets"),
                         [("blocked_on_operator",)])

    def test_overdue_checks_do_not_expire_a_park_paused_while_github_is_read(self):
        self.parked_on_pending_checks()
        park = "SELECT t.blockedQuestion, r.parkKind FROM tickets t, runs r"
        before = self.read(park)

        self.reconcile_paused_mid_read(self.pending, later=10**6)

        self.assertEqual(self.read(park), before)

    def test_empty_wakes_keep_the_question_of_a_park_paused_mid_read(self):
        self.parked_on_pending_checks()
        with contextlib.closing(store.open(self.db)) as conn:
            store.record_event(conn, 1, "pr_empty_wakes", "2")
        question = self.read("SELECT blockedQuestion FROM tickets")

        self.reconcile_paused_mid_read(self.pending)

        self.assertEqual(self.read("SELECT blockedQuestion FROM tickets"), question)

    def test_a_pull_request_merged_on_github_lands_its_paused_run(self):
        self.parked_on_pending_checks()
        self.pause_park()

        self.reconcile(self.Parked.MERGED_PULL)

        self.assertEqual(self.read("SELECT outcome, mergeSha FROM runs"),
                         [("merged", self.MERGE_SHA)])
        self.assertEqual(self.read("SELECT status FROM tickets"), [("merged",)])

    def test_attention_lists_a_paused_park_as_paused_until_its_resume(self):
        self.parked_on_pending_checks()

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
