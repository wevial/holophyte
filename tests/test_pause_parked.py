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

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
import test_pullrequest_parked  # noqa: E402
from fake_agent import APPROVE, Commit, Idle  # noqa: E402
from loop_fixture import MergeModeFixture, StubProvider, a_task  # noqa: E402

import holophyte.cli.entry  # noqa: E402
import holophyte.host.reconcile  # noqa: E402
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

    def parked_locally(self):
        self.configure(BOARD + '[merge]\napprove = "human"\n')
        self.loop(Commit("the scripted work"), APPROVE)
        self.assertEqual(self.read("SELECT phase FROM runs"),
                         [("awaiting_merge_approval",)])

    def parked_on_quiet_checks(self):
        """A green pull request, approved automatically, in its quiet period."""
        fresh = datetime.now(timezone.utc).isoformat()
        self.configure(BOARD + '[merge]\nmode = "pr"\napprove = "auto"\n')
        self.fake_route(states=[self.pr_state(updated_at=fresh)])
        self.green = self.Parked.open_pull(self, fresh, 0, checks="SUCCESS")
        self.Parked.fake_client(self, self.green)
        with patch.object(sys, "stdout", io.StringIO()):
            self.loop(Commit("the scripted work"), APPROVE, Idle(""),
                      provider=self.provider())
        self.assertEqual(self.read("SELECT phase, parkKind FROM runs"),
                         [("awaiting_merge_approval", "ci")])
        conn = store.open(self.db)
        with conn:
            conn.execute("UPDATE runs SET lastHeartbeat = lastHeartbeat - 200000")
        conn.close()

    def reconcile(self, pull):
        self.Parked.fake_client(self, pull)
        with contextlib.closing(store.open(self.db)) as conn, \
                patch("holophyte.host.ci_wake.time", return_value=time.time() + 300), \
                patch.object(sys, "stdout", io.StringIO()):
            holophyte.host.reconcile._reconcile_pull_requests(
                self.project, conn, 1, StubProvider())

    def test_an_approval_of_a_paused_ticket_merges_nothing_until_it_is_resumed(self):
        self.parked_locally()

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

    def test_green_checks_release_a_paused_run_only_after_its_resume(self):
        self.parked_on_quiet_checks()
        self.cli("--pause", "KO-131", "--note", "hold the release")

        self.reconcile(self.green)

        self.assertEqual(self.read("SELECT status FROM tickets"),
                         [("blocked_on_operator",)])

        self.cli("--resume", "KO-131", "--note", "release is out")
        self.reconcile(self.green)

        self.assertEqual(self.read("SELECT status FROM tickets"), [("ready",)])

    def test_a_pull_request_merged_on_github_lands_its_paused_run(self):
        self.parked_on_quiet_checks()
        self.cli("--pause", "KO-131", "--note", "hold the release")

        self.reconcile(self.Parked.MERGED_PULL)

        self.assertEqual(self.read("SELECT outcome, mergeSha FROM runs"),
                         [("merged", self.MERGE_SHA)])
        self.assertEqual(self.read("SELECT status FROM tickets"), [("merged",)])

    def test_attention_lists_a_paused_park_as_paused_until_its_resume(self):
        self.parked_on_quiet_checks()

        def listed():
            return [(item["kind"], item.get("note"))
                    for item in attention(self.project)[1]["items"]
                    if item.get("ticket") == "KO-131"]

        self.cli("--pause", "KO-131", "--note", "hold the release")
        self.assertEqual(listed(), [("paused", "hold the release")])
        self.cli("--resume", "KO-131", "--note", "release is out")
        self.assertEqual(listed(), [("pr_open", None)])


if __name__ == "__main__":
    unittest.main()
