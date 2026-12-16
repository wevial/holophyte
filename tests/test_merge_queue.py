"""KO-712: a pull-request-mode run lands through `main`'s merge queue; KO-714:
a removal for red Actions checks on the merge group gets the one fix turn."""
from __future__ import annotations

import io
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))  # factory.py imports store by name
sys.path.insert(0, str(HERE))  # discovery never imports `fake_agent`
from fake_agent import APPROVE, Commit, Idle  # noqa: E402
from loop_fixture import MergeModeFixture  # noqa: E402

import holophyte.babysit.babysitter  # noqa: E402 - after the sys.path insert above
import holophyte.pr.github  # noqa: E402 - after the sys.path insert above
import holophyte.pr.merge_queue  # noqa: E402 - after the sys.path insert above
from holophyte.babysit.maintainer_notes import PREFIX  # noqa: E402 - after the insert
from holophyte.cli.operator import steer_ticket  # noqa: E402 - after the insert
from holophyte.loop.gates import InfraFailure  # noqa: E402 - after the insert

# The queue's merge commit, distinct from the REST merge's `MERGE_SHA`.
QUEUE_SHA = "c0ffee" * 6 + "c0ff"
# The merge-group commit the queue built from main plus the pull request.
GROUP_SHA = "9a0b" * 10
HEAD = MergeModeFixture.HEAD  # The fake serves the branch tip for it.
UNIT = {"name": "unit", "status": "completed", "conclusion": "failure",
        "html_url": "https://github.com/example/repo/actions/runs/5/job/42",
        "id": 42, "app": {"slug": "github-actions"}}
FAILED = "FAIL: test_x (tests.test_y.Case.test_x)"


def queue_read(queued=True, merged=False, commit=True):
    """The queue read's answer as GitHub gives it; `commit=False` is a
    merge read before GitHub has named the merge commit."""
    enqueued_at = MergeModeFixture.ENQUEUED_AT
    events = ([{"__typename": "AddedToMergeQueueEvent", "createdAt": enqueued_at},
               {"__typename": "MergedEvent", "createdAt": "2026-09-23T12:05:00Z"}]
              if merged else
              [{"__typename": "AddedToMergeQueueEvent", "createdAt": enqueued_at}]
              if queued else [])
    return {"data": {"repository": {"pullRequest": {
        "state": "MERGED" if merged else "OPEN", "merged": merged,
        "headRefOid": HEAD,
        "mergeCommit": {"oid": QUEUE_SHA} if merged and commit else None,
        "isInMergeQueue": queued,
        "mergeQueueEntry": {"enqueuedAt": enqueued_at} if queued else None,
        "queueEvents": {"nodes": events}}}}}


def group_run(conclusion, created="2026-09-23T12:05:00Z", number=7):
    """An Actions workflow run of event `merge_group` on pull request
    `number`'s queue branch, at `GROUP_SHA`."""
    return {"event": "merge_group", "head_sha": GROUP_SHA,
            "head_branch": f"gh-readonly-queue/main/pr-{number}-" + "e" * 40,
            "status": "completed", "conclusion": conclusion,
            "created_at": created}


class MergeQueueTests(MergeModeFixture):
    def land(self, reads, config='[merge]\nmode = "pr"\n', steps=(),
             groups=(), group_runs=(), head_runs=()):
        """Run a green, quiet candidate to its landing, the fake agent
        taking `steps` after it, the Actions runs read answering its
        pages `groups` of workflow runs, and `GROUP_SHA` reporting the check runs
        `group_runs`; every other commit reports `head_runs` once queued,
        none before. The naps taken."""
        self.configure(config)
        self.fake_route(merge_queue=reads, merge_groups=groups)
        self.job_log.write_text("".join(f"step {n}\n" for n in range(200))
                                + FAILED)
        naps = []
        with patch.object(holophyte.pr.github, "SLEEP", naps.append), \
                patch.object(holophyte.pr.merge_queue, "monotonic",
                             side_effect=lambda: sum(naps)), \
                patch("holophyte.pr.pr_status._check_runs_of",
                      lambda target, pull, sha: list(
                          group_runs if sha == GROUP_SHA
                          else head_runs if self.enqueued() else ())):
            self.fake, _ = self.loop(Commit("the scripted work"), APPROVE,
                                     Idle(""), *steps, provider=self.provider())
        return naps

    def rest_merges(self):
        return [c for c in self.recorded() if "--method PUT" in c]

    def enqueued(self):
        return [v["sha"] for kind, v in self.api_calls() if kind == "enqueue"]

    def test_a_queued_candidate_is_enqueued_once_and_lands_as_the_queue_merged_it(
            self):
        self.land([queue_read(), queue_read(queued=False, merged=True)])

        ((_, pushed),) = self.pushed()
        enqueues = [v for kind, v in self.api_calls() if kind == "enqueue"]
        self.assertEqual(enqueues, [{"pull": "PR_1", "sha": pushed,
                                     "jump": False}])
        self.assertEqual(self.rest_merges(), [])
        self.assertEqual(self.read("SELECT outcome, mergeSha FROM runs"),
                         [("merged", QUEUE_SHA)])

    def test_a_merge_read_before_its_merge_commit_is_named_is_read_again(self):
        naps = self.land([queue_read(queued=False, merged=True, commit=False),
                          queue_read(queued=False, merged=True)])

        self.assertEqual(len(naps), 1)
        self.assertEqual(self.read("SELECT outcome, mergeSha FROM runs"),
                         [("merged", QUEUE_SHA)])

    def test_a_candidate_removed_from_the_queue_parks_on_its_pull_request(self):
        self.land([queue_read(), queue_read(queued=False)])

        self.assertIn("removed from the merge queue", self.question())
        self.assertEqual(self.read("SELECT phase, prUrl FROM runs"),
                         [("awaiting_merge_approval", self.URL)])
        self.assertEqual(self.rest_merges(), [])

    def test_a_candidate_still_queued_past_the_wait_parks_naming_it(self):
        naps = self.land([queue_read()], '[merge]\nmode = "pr"\n'
                                         'check_wait_sec = 60\n')

        self.assertEqual(sum(naps), 60)
        self.assertIn("still in the merge queue after [merge] check_wait_sec"
                      " = 60s", self.question())
        self.assertEqual(self.rest_merges(), [])

    def test_without_a_queue_rule_the_rest_merge_is_sent_and_nothing_enqueued(
            self):
        self.land(None)

        self.assertEqual(len(self.rest_merges()), 1)
        self.assertNotIn("enqueue", [kind for kind, _ in self.api_calls()])
        self.assertEqual(self.read("SELECT outcome, mergeSha FROM runs"),
                         [("merged", self.MERGE_SHA)])

    def test_a_removal_red_on_the_merge_group_gets_a_fix_turn_and_requeues(
            self):
        # The head is green; only the merge_group run at GROUP_SHA failed.
        self.land([queue_read(), queue_read(queued=False),
                   queue_read(queued=False, merged=True)],
                  steps=(Commit("fix: the unit failure"), APPROVE, Idle("")),
                  groups=[[group_run("failure")]], group_runs=[UNIT])

        fake = self.fake
        self.assertEqual(fake.roles, ["implement", "review", "implement"] * 2)
        for part in ("CHECK unit", GROUP_SHA, FAILED, "step 199"):
            self.assertIn(part, fake.turns[3].goal)
        self.assertNotIn("head commit", fake.turns[3].goal)
        first, fixed = self.pushed()[0][1], self.pushed()[-1][1]
        self.assertIn("fix: the unit", self.git("log", "-1", "--format=%s",
                                                fixed))
        self.assertEqual(fake.turns[4].candidate_sha, fixed)
        self.assertEqual(self.enqueued(), [first, fixed])
        self.assertEqual(self.read("SELECT outcome, mergeSha FROM runs"),
                         [("merged", QUEUE_SHA)])
        self.assertFalse([c for c in self.recorded() if "rerun" in c])

    def test_a_note_steered_in_the_queue_fix_turn_is_taken_and_fixed_before_requeue(
            self):
        fixture, said, phases = self, io.StringIO(), []
        note = "also log the port"

        class SteeringCommit(Commit):
            def play(self, cwd, turn):
                phases.append(fixture.read("SELECT phase FROM runs")[0][0])
                try:
                    steer_ticket(fixture.project, "KO-131", note,
                                 author="maintainer", out=said)
                except SystemExit as refused:
                    said.write(str(refused))
                return super().play(cwd, turn)

        self.land([queue_read(), queue_read(queued=False),
                   queue_read(queued=False, merged=True)],
                  steps=(SteeringCommit("fix: the unit failure"),
                         Commit("apply the maintainer's note"), APPROVE,
                         Idle("")),
                  groups=[[group_run("failure")]], group_runs=[UNIT])

        fake = self.fake
        self.assertEqual(phases, ["merge_gate"])
        self.assertIn("landing at its babysitter's next fix round",
                      said.getvalue())
        self.assertEqual(fake.roles, ["implement", "review", "implement",
                                      "implement", "implement", "review",
                                      "implement"])
        self.assertIn("CHECK unit", fake.turns[3].goal)
        self.assertNotIn(note, fake.turns[3].goal)
        ((event_id,),) = self.read(
            "SELECT id FROM runEvents WHERE kind = 'operator_note'")
        self.assertIn(f"{PREFIX}\noperator_note event {event_id}",
                      fake.turns[4].goal)
        self.assertIn(note, fake.turns[4].goal)
        _, noted = self.enqueued()
        self.assertIn("apply the maintainer's note",
                      self.git("log", "-1", "--format=%s", noted))
        self.assertEqual(self.read("SELECT outcome, mergeSha FROM runs"),
                         [("merged", QUEUE_SHA)])

    def test_a_red_merge_group_run_past_the_first_page_still_gets_the_fix(
            self):
        # A hundred newer queue runs of another pull request fill page 1.
        busy = [group_run("success", "2026-09-23T12:09:00Z", number=8)] * 100
        self.land([queue_read(), queue_read(queued=False),
                   queue_read(queued=False, merged=True)],
                  steps=(Commit("fix: the unit failure"), APPROVE, Idle("")),
                  groups=[busy, [group_run("failure")]], group_runs=[UNIT])

        self.assertIn("CHECK unit", self.fake.turns[3].goal)
        self.assertTrue([c for c in self.recorded()
                         if "event=merge_group" in c and c.endswith("page=2")])
        self.assertEqual(self.read("SELECT outcome, mergeSha FROM runs"),
                         [("merged", QUEUE_SHA)])

    def test_a_removal_with_a_green_merge_group_parks_unfixed_despite_a_red_head(
            self):
        self.land([queue_read(), queue_read(queued=False)],
                  groups=[[group_run("success")]],
                  group_runs=[dict(UNIT, conclusion="success")],
                  head_runs=[UNIT])

        self.assertEqual(self.fake.roles, ["implement", "review", "implement"])
        self.assertIn("removed from the merge queue", self.question())
        self.assertNotIn("unit", self.question())
        self.assertEqual(self.read("SELECT phase, outcome FROM runs"),
                         [("awaiting_merge_approval", None)])

    def test_a_red_merge_group_from_before_the_enqueue_parks_unfixed(self):
        self.land([queue_read(), queue_read(queued=False)],
                  groups=[[group_run("failure", "2026-09-23T11:59:59Z")]],
                  group_runs=[UNIT])

        self.assertEqual(self.fake.roles, ["implement", "review", "implement"])
        self.assertIn("removed from the merge queue", self.question())
        self.assertEqual(self.read("SELECT phase, outcome FROM runs"),
                         [("awaiting_merge_approval", None)])

    def test_a_second_red_removal_after_the_fix_turn_parks_naming_the_checks(
            self):
        self.land([queue_read(), queue_read(queued=False),
                   queue_read(), queue_read(queued=False)],
                  steps=(Commit("fix: the unit failure"), APPROVE, Idle("")),
                  groups=[[group_run("cancelled")]], group_runs=[UNIT])

        self.assertEqual(self.fake.roles,
                         ["implement", "review", "implement"] * 2)
        self.assertEqual(len(self.enqueued()), 2)
        self.assertIn(f"checks unit failed on the merge group {GROUP_SHA[:12]}",
                      self.question())
        self.assertEqual(self.read("SELECT phase, outcome FROM runs"),
                         [("awaiting_merge_approval", None)])


class PlanGatedRulesTests(MergeModeFixture):
    """HOLO-11: a repository whose plan cannot have rules refuses main's
    rules read with a 403; that is no rules, so no checks is green."""

    def test_a_plan_refused_rules_read_with_no_checks_merges_through_rest(
            self):
        self.configure('[merge]\nmode = "pr"\npr_quiet_sec = 0\n')
        self.fake_route(plan_gated_rules=True)
        naps = []
        with patch.object(holophyte.pr.github, "SLEEP", naps.append), \
                patch.object(holophyte.babysit.babysitter, "monotonic",
                             side_effect=lambda: sum(naps)):
            self.loop(Commit("the scripted work"), APPROVE, Idle(""),
                      provider=self.provider())

        self.assertIn("gh api --hostname github.com --method GET"
                      " repos/example/repo/rules/branches/main",
                      self.recorded())
        self.assertEqual(
            len([c for c in self.recorded() if "--method PUT" in c]), 1)
        self.assertEqual(self.read("SELECT outcome, mergeSha FROM runs"),
                         [("merged", self.MERGE_SHA)])

    def test_a_network_failure_on_the_rules_read_still_raises(self):
        pull = holophyte.pr.github.PullRequest(
            "github.com", "example", "repo", 7,
            "https://github.com/example/repo/pull/7")
        down = InfraFailure("GitHub did not answer GET repos/example/repo"
                            "/rules/branches/main: <urlopen error"
                            " [Errno -3] Temporary failure in name"
                            " resolution>")
        with patch.object(holophyte.pr.github, "_call", side_effect=down), \
                self.assertRaisesRegex(InfraFailure, "did not answer"):
            holophyte.pr.merge_queue.merge_queue_required(None, pull)


if __name__ == "__main__":
    unittest.main()
