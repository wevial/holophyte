"""The terminal adjudication's criteria gate, driven end to end with fake agents.

Run: python3 -m unittest discover -s tests -p 'test_adjudication_criteria.py' -v
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
from fake_agent import (  # noqa: E402
    IMPLEMENT,
    PASS,
    REQUEST_CHANGES,
    Commit,
    Idle,
    Reply,
)
from loop_fixture import (  # noqa: E402
    BRANCH,
    UNTRIMMED,
    VALID_BODY,
    LoopFixture,
    MergeModeFixture,
    StubProvider,
    a_task,
)
from pause_fixture import PauseReply  # noqa: E402

import holophyte.pr.pr_media  # noqa: E402
import store  # noqa: E402
from holophyte.agents import review_workspace  # noqa: E402
from holophyte.loop.review_round import round_prompt  # noqa: E402
from holophyte.loop.stop import command, resume_paused  # noqa: E402
from tests.test_mockup_review import fetched_mockup  # noqa: E402
from tests.test_steer import SteerFixture  # noqa: E402
from tests.test_steer_live import Steering  # noqa: E402

CRITERION = "Given the thing, when it runs, then it works"
PROSE_PASS = ("Mergeable.\nCRITERION 1: met — the commit message records "
              "the measurement\nVERDICT: PASS")
LEFT_UNWITNESSED = Reply(
    "Blocker: the measurement is missing.\n"
    "CRITERION 1: unwitnessed — the measurement is not in the pull "
    "request description\nVERDICT: REQUEST_CHANGES")
MISTYPED = ("CRITERION 1: met \u2014 "
            "tests/test_thing.py::test_it_work")
EXACT = "CRITERION 1: met \u2014 tests/test_thing.py::test_it_works"
LEFT_OPEN = ("The newest review round left these criteria unmet or "
             f"unwitnessed:\nC1. {CRITERION}\n")
NO_TEST_CRITERION = ("Given `README.md`, when it is read, then it names the "
                     "thing. (The lines read are the witness; No test is "
                     "required.)")


class PausingCommit:
    role = IMPLEMENT

    def __init__(self, db, message, **kwargs):
        self.db, self.commit = db, Commit(message, **kwargs)

    def play(self, cwd, turn):
        reply = self.commit.play(cwd, turn)
        conn = store.open(self.db)
        try:
            ((run,),) = conn.execute(
                "SELECT id FROM runs WHERE endedAt IS NULL").fetchall()
            store.pause(conn, run, "reboot writer")
        finally:
            conn.close()
        return reply


class Removal:
    role = IMPLEMENT

    def __init__(self, message, path):
        self.message, self.path = message, path

    def play(self, cwd, turn):
        (cwd / self.path).unlink()
        return Commit(self.message).play(cwd, turn)


class CheckoutReply:
    """The adjudicator citing `README.md:1` by its absolute path in the
    checkout it read: the run's worktree, or the table seat's own."""
    role = "adjudicate"
    VERDICT = "CRITERION 1: met \u2014 `{}/README.md:1`\nVERDICT: PASS"

    def __init__(self, test, seat):
        self.test, self.seat = test, seat

    def play(self, cwd, turn):
        if not self.seat:
            return self.VERDICT.format(cwd)
        head = self.test.git("rev-parse", "HEAD", cwd=cwd).strip()
        review_workspace.publish_review_refs(cwd, self.test.base, head)
        self.test.addCleanup(review_workspace.cleanup_review_refs, cwd, None)
        seat = SimpleNamespace(
            turn=lambda goal: ["sh", "-c", "pwd"], named=" ".join,
            reported_session=lambda output, ask: None)
        env = {key: value for key, value in os.environ.items()
               if key != "HOLOPHYTE_REVIEW_RESUME"}
        with review_workspace.review_scratch(cwd) as scratch:
            checkout = review_workspace.table_review(
                seat, "judge", cwd, scratch, 60, env, "adjudicate")
        self.test.assertNotEqual(Path(checkout), cwd)
        return self.VERDICT.format(checkout)


class AdjudicationCriteriaTests(LoopFixture):
    def adjudicate(self, verdict):
        """Two review rounds, the second leaving criterion 1 unwitnessed,
        then the adjudicator's reply `verdict`."""
        fake, _ = self.loop(Commit("first cut"), REQUEST_CHANGES,
                            Commit("fix round 1"), LEFT_UNWITNESSED,
                            Commit("fix round 2"), Reply(verdict))
        self.assertEqual(fake.roles, ["implement", "review", "implement",
                                      "review", "implement", "adjudicate"])
        return fake

    def assert_failed_naming_criterion_1(self, status):
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("failed",)])
        self.assertEqual(self.git("rev-parse", "main").strip(), self.base)
        self.assertIn(BRANCH, self.branches())
        self.assertIn("fix round 2", self.subjects(BRANCH))
        ((reason,),) = self.read("SELECT outcomeReason FROM runs")
        self.assertTrue(reason.startswith("terminal adjudication: FAIL"), reason)
        self.assertIn(f"criterion C1 {status}", reason)
        ((verdict, findings),) = self.read(
            "SELECT verdict, findings FROM reviewRounds WHERE round = 3")
        self.assertEqual(verdict, "changes_requested")
        self.assertEqual([(f["path"], f["line"]) for f in json.loads(findings)],
                         [("criteria", 1)])

    def test_a_pass_overturning_an_unwitnessed_criterion_with_prose_fails(self):
        self.adjudicate(PROSE_PASS)
        self.assert_failed_naming_criterion_1("unwitnessed")

    def test_a_resumed_adjudication_still_refuses_a_prose_pass(self):
        self.loop(Commit("first cut"), REQUEST_CHANGES,
                  Commit("fix round 1"), LEFT_UNWITNESSED,
                  Commit("fix round 2"), PauseReply(self.db, Reply(PROSE_PASS)))
        self.assertEqual(self.read("SELECT outcome, resumePhase FROM runs"),
                         [("paused", "reviewing")])

        command(self.project, "KO-131", None, resume=True)
        self.loop()

        self.assertEqual(self.read("SELECT outcome FROM runs ORDER BY id"),
                         [("paused",), ("failed",)])
        self.assertEqual(self.git("rev-parse", "main").strip(), self.base)
        ((reason,),) = self.read("SELECT outcomeReason FROM runs"
                                 " WHERE outcome = 'failed'")
        self.assertIn("criterion C1 unwitnessed", reason)

    def test_a_run_resumed_after_its_final_fix_still_refuses_a_prose_pass(self):
        self.loop(Commit("first cut"), REQUEST_CHANGES,
                  Commit("fix round 1"), LEFT_UNWITNESSED,
                  PausingCommit(self.db, "fix round 2"))
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("paused",)])

        command(self.project, "KO-131", None, resume=True)
        fake, _ = self.loop(Reply(PROSE_PASS))

        self.assertEqual(fake.roles, ["adjudicate"])
        self.assertIn(LEFT_OPEN, fake.turns[0].goal)
        self.assertEqual(self.read("SELECT outcome FROM runs ORDER BY id"),
                         [("paused",), ("failed",)])
        self.assertEqual(self.git("rev-parse", "main").strip(), self.base)
        ((reason,),) = self.read("SELECT outcomeReason FROM runs"
                                 " WHERE outcome = 'failed'")
        self.assertIn("criterion C1 unwitnessed", reason)

    def test_a_pass_with_no_criterion_line_is_an_infra_failure(self):
        self.adjudicate("Mergeable as it stands.\nVERDICT: PASS")
        ((klass, reason),) = self.read("SELECT outcomeClass, outcomeReason FROM runs")
        self.assertEqual(klass, "infra")
        self.assertFalse(reason.startswith("terminal adjudication: FAIL"), reason)
        self.assertIn(BRANCH, self.branches())

    def test_a_pass_reading_criterion_not_met_fails(self):
        self.adjudicate("Mergeable.\nCRITERION 1: not met — no measurement"
                        "\nVERDICT: PASS")
        self.assert_failed_naming_criterion_1("not met")

    def test_a_pass_naming_an_existing_test_merges(self):
        self.adjudicate("Mergeable.\nCRITERION 1: met — "
                        "tests/test_thing.py::test_it_works\nVERDICT: PASS")
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("merged",)])
        self.assertIn("fix round 2", self.subjects())

    def recite(self, restated):
        """The adjudicator's PASS cites a test by a name its file lacks;
        the re-cite turn replies `restated`."""
        return self.recite_after(LEFT_UNWITNESSED, Commit("fix round 2"),
                                 MISTYPED, restated)

    def recite_after(self, review, fix, cited, restated, *after):
        fake, _ = self.loop(Commit("first cut"), REQUEST_CHANGES,
                            Commit("fix round 1"), review, fix,
                            Reply(f"Mergeable.\n{cited}\nVERDICT: PASS"),
                            restated, *after)
        return fake

    def test_a_mistyped_test_name_restated_exactly_passes(self):
        fake = self.recite(Reply(EXACT))

        self.assertEqual(fake.roles[-2:], ["adjudicate", "adjudicate"])
        self.assertIn("- tests/test_thing.py::test_it_works\n",
                      fake.turns[-1].goal)
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("merged",)])
        self.assertEqual(self.read(
            "SELECT verdict FROM reviewRounds WHERE round = 3"), [("pass",)])
        ((entry,),) = self.read(
            "SELECT text FROM ledger WHERE kind = 'adjudication'")
        self.assertIn(f"Cited: {MISTYPED}\n", entry)
        self.assertIn(f"Restated: {EXACT}\n", entry)

    def test_a_restated_name_still_missing_fails_after_two_asks(self):
        fake = self.recite(Reply(
            "CRITERION 1: met \u2014 tests/test_thing.py::test_works"))

        self.assertEqual(fake.roles.count("adjudicate"), 2)
        self.assert_failed_naming_criterion_1("unwitnessed")
        ((findings,),) = self.read(
            "SELECT findings FROM reviewRounds WHERE round = 3")
        self.assertIn("named test not found: tests/test_thing.py::test_works",
                      json.loads(findings)[0]["message"])

    def test_a_restated_name_with_no_test_path_fails(self):
        witnessed = Reply(f"Blocker: tidy up.\n{EXACT}\nVERDICT: REQUEST_CHANGES")
        fake = self.recite_after(witnessed, Commit("fix round 2"), MISTYPED,
                                 Reply("CRITERION 1: met \u2014 test_it_work"))

        self.assertEqual(fake.roles.count("adjudicate"), 2)
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("failed",)])
        self.assertEqual(self.git("rev-parse", "main").strip(), self.base)

    def test_a_bare_typo_beside_valid_citations_of_another_file_still_fails(self):
        cited = ("CRITERION 1: met \u2014 tests/test_other.py::test_other_works"
                 " and tests/test_thing.py::test_it_work")
        fake = self.recite_after(
            LEFT_UNWITNESSED,
            Commit("fix round 2", path="tests/test_other.py",
                   body="def test_other_works():\n    pass\n\n\n"
                        "def test_other_holds():\n    pass\n"),
            cited, Reply("CRITERION 1: met \u2014 "
                         "tests/test_other.py::test_other_works and "
                         "tests/test_other.py::test_other_holds and test_it_work"))

        self.assertEqual(fake.roles.count("adjudicate"), 2)
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("failed",)])
        self.assertEqual(self.git("rev-parse", "main").strip(), self.base)

    def test_a_re_cite_answering_not_met_fails_on_that_answer(self):
        answer = "CRITERION 1: not met \u2014 the test was never added"
        self.recite(Reply(answer))

        self.assert_failed_naming_criterion_1("not met")
        ((entry,),) = self.read(
            "SELECT text FROM ledger WHERE kind = 'adjudication'")
        self.assertIn(f"Restated: {answer}\n", entry)

    def test_a_pause_during_the_first_turn_stops_before_the_re_cite(self):
        paused, _ = self.loop(
            Commit("first cut"), REQUEST_CHANGES, Commit("fix round 1"),
            LEFT_UNWITNESSED, Commit("fix round 2"),
            PauseReply(self.db, Reply(f"Mergeable.\n{MISTYPED}\nVERDICT: PASS")))
        self.assertEqual(paused.roles.count("adjudicate"), 1)
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("paused",)])

        command(self.project, "KO-131", None, resume=True)
        resumed, _ = self.loop(Reply(EXACT))

        self.assertEqual(resumed.roles, ["adjudicate"])
        self.assertEqual(self.read(
            "SELECT r.outcome, rr.verdict FROM reviewRounds rr"
            " JOIN runs r ON r.id = rr.runId WHERE rr.round = 3"),
            [("merged", "pass")])

    def test_the_re_cite_prompt_lists_every_file_the_refused_line_cites(self):
        cited = ("CRITERION 1: met \u2014 tests/test_other.py::test_other_works"
                 " and tests/test_thing.py::test_it_work")
        fake = self.recite_after(
            LEFT_UNWITNESSED,
            Commit("fix round 2", path="tests/test_other.py",
                   body="def test_other_works():\n    pass\n"),
            cited, Reply(f"{EXACT} and tests/test_other.py::test_other_works"),
            Idle())

        recite = fake.turns[fake.roles.index("adjudicate") + 1].goal
        self.assertIn("- tests/test_other.py::test_other_works\n", recite)
        self.assertIn("- tests/test_thing.py::test_it_works\n", recite)
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("merged",)])

    def test_a_re_cite_paused_on_resumes_without_asking_again(self):
        self.recite(PauseReply(self.db, Reply(EXACT)))
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("paused",)])

        command(self.project, "KO-131", None, resume=True)
        fake, _ = self.loop()

        self.assertEqual(fake.roles, [])
        self.assertEqual(self.read("SELECT outcome FROM runs ORDER BY id"),
                         [("paused",), ("merged",)])

    def test_a_pass_citing_a_file_the_worktree_lacks_fails_unasked(self):
        self.adjudicate("Mergeable.\nCRITERION 1: met \u2014 "
                        "tests/test_absent.py::test_it_works\nVERDICT: PASS")
        self.assert_failed_naming_criterion_1("unwitnessed")

    def test_the_prompt_names_the_criterion_left_open_and_the_fail_verdict(self):
        fake = self.adjudicate("Not mergeable.\nVERDICT: FAIL")
        prompt = fake.turns[-1].goal
        self.assertIn(LEFT_OPEN, prompt)
        self.assertIn("the round is FAIL regardless of the verdict line", prompt)
        self.assertNotIn("REQUEST_CHANGES", prompt)

    def test_a_json_code_finding_on_a_criteria_file_does_not_leave_c1_open(self):
        criteria_code = Reply(json.dumps({
            "verdict": "REQUEST_CHANGES",
            "criteria": [{"id": "C1", "status": "met", "reason": "covered",
                          "witness": "tests/test_thing.py::test_it_works"}],
            "findings": [{"path": "criteria", "line": 1, "severity": "p1",
                          "category": "correctness", "target": "code",
                          "message": "drops the trailing newline"}],
            "follow_ups": [], "refuted": [],
            "scope": [{"path": "criteria", "status": "needed",
                       "reason": "the scripted work"}],
        }))
        fake, _ = self.loop(Commit("first cut", path="criteria"),
                            REQUEST_CHANGES,
                            Commit("fix round 1", path="criteria"),
                            criteria_code,
                            Commit("fix round 2", path="criteria"),
                            Reply(PROSE_PASS))

        self.assertNotIn(LEFT_OPEN, fake.turns[-1].goal)
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("merged",)])

    def adjudicate_open(self, criteria, *answers, verdict="PASS",
                        status="not met", reply=None,
                        fix=Commit("fix round 2")):
        """The last review round leaves every one of `criteria` at `status`;
        the adjudicator then replies with one `met` line an answer."""
        left = "".join(f"CRITERION {n}: {status} \u2014 not shown\n"
                       for n in range(1, len(criteria) + 1))
        met = "".join(f"CRITERION {n}: met \u2014 {answer}\n"
                      for n, answer in enumerate(answers, 1))
        fake, _ = self.loop(
            Commit("first cut"), REQUEST_CHANGES, Commit("fix round 1"),
            Reply(f"Blocker: not shown.\n{left}VERDICT: REQUEST_CHANGES"),
            fix, reply or Reply(f"Judged.\n{met}VERDICT: {verdict}"),
            provider=StubProvider(dict(a_task(), criteria=criteria)))
        self.assertEqual(fake.roles.count("adjudicate"), 1)
        return fake.turns[-1].goal

    def document(self, path, body=None, *, link=None):
        file = self.target / path
        file.parent.mkdir(exist_ok=True)
        if link is None:
            file.write_text(body)
        else:
            file.symlink_to(link)
        self.git("add", "-A")
        self.git("commit", "-qm", f"add {path}")
        self.base = self.git("rev-parse", "main").strip()

    def test_a_cited_line_overturns_a_criterion_that_requires_no_test(self):
        self.adjudicate_open([NO_TEST_CRITERION],
                             "`README.md:2` names the thing",
                             fix=Commit("fix round 2", path="README.md",
                                        body="base\nthe thing\n"))
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("merged",)])
        self.assertEqual(self.read(
            "SELECT verdict FROM reviewRounds WHERE round = 3"), [("pass",)])

    def test_prose_alone_fails_a_criterion_that_requires_no_test(self):
        self.adjudicate_open([NO_TEST_CRITERION], "README.md names the thing")
        self.assert_failed_naming_criterion_1("unwitnessed")

    def test_a_cited_file_the_candidate_removed_fails(self):
        self.document("docs/guide.md", "one\n")
        self.adjudicate_open([NO_TEST_CRITERION], "`docs/guide.md:1`",
                             fix=Removal("fix round 2", "docs/guide.md"))
        self.assert_failed_naming_criterion_1("unwitnessed")

    def test_a_cited_line_the_candidate_removed_fails(self):
        self.document("docs/guide.md", "one\ntwo\n")
        self.adjudicate_open([NO_TEST_CRITERION], "`docs/guide.md:2`",
                             fix=Commit("fix round 2", path="docs/guide.md",
                                        body="one\n"))
        self.assert_failed_naming_criterion_1("unwitnessed")

    def test_a_cited_line_alone_fails_a_criterion_without_the_phrase(self):
        self.adjudicate_open([CRITERION], "README.md:1 names the thing")
        self.assert_failed_naming_criterion_1("unwitnessed")

    def test_a_quoted_path_with_a_space_is_read_whole(self):
        self.document("docs/Release Notes.md", "one\ntwo\n")
        self.adjudicate_open([NO_TEST_CRITERION],
                             "`docs/Release Notes.md:2` names the thing",
                             status="unwitnessed")
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("merged",)])

    def test_a_file_name_holding_a_time_is_read_to_its_last_colon(self):
        self.document("docs/2027-01-02T12:30:00Z.md", "one\ntwo\n")
        self.adjudicate_open([NO_TEST_CRITERION],
                             "`docs/2027-01-02T12:30:00Z.md:2`")
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("merged",)])

    def test_two_citations_in_one_quotation_are_read_apart(self):
        self.document("docs/guide.md", "one\ntwo\n")
        self.adjudicate_open([NO_TEST_CRITERION],
                             "`docs/guide.md:2, README.md:1`")
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("merged",)])

    def test_an_absent_quoted_path_is_not_read_as_the_file_its_end_names(self):
        self.document("Notes.md", "one\ntwo\n")
        self.adjudicate_open([NO_TEST_CRITERION],
                             "`docs/Missing Notes.md:2` names the thing")
        self.assert_failed_naming_criterion_1("unwitnessed")

    def test_a_cited_symlink_is_read_as_the_document_it_names(self):
        self.document("docs/guide.md", "one\ntwo\n")
        self.document("docs/alias.md", link="guide.md")
        self.adjudicate_open([NO_TEST_CRITERION], "`docs/alias.md:2`")
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("merged",)])

    def test_a_cited_dangling_symlink_fails(self):
        self.document("docs/alias.md", link="absent.md")
        self.adjudicate_open([NO_TEST_CRITERION], "`docs/alias.md:1`")
        self.assert_failed_naming_criterion_1("unwitnessed")

    def test_a_cited_symlink_to_a_file_outside_the_candidate_fails(self):
        outside = self.db.parent / "outside.md"
        outside.write_text("one\n")
        self.document("docs/alias.md", link=outside)
        self.adjudicate_open([NO_TEST_CRITERION], "`docs/alias.md:1`")
        self.assert_failed_naming_criterion_1("unwitnessed")

    def test_a_link_is_read_by_its_destination_not_its_label(self):
        self.adjudicate_open([NO_TEST_CRITERION],
                             "[README.md:1](/workspace/docs/README.md:1)")
        self.assert_failed_naming_criterion_1("unwitnessed")

    def test_a_link_label_gives_no_line_to_another_destination(self):
        self.adjudicate_open([NO_TEST_CRITERION],
                             "[docs/absent.md:1](README.md)")
        self.assert_failed_naming_criterion_1("unwitnessed")

    def test_an_absolute_path_in_the_worktree_is_read_in_the_candidate(self):
        self.adjudicate_open([NO_TEST_CRITERION],
                             reply=CheckoutReply(self, seat=False))
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("merged",)])

    def test_an_absolute_path_in_a_seat_checkout_is_read_in_the_candidate(self):
        self.adjudicate_open([NO_TEST_CRITERION],
                             reply=CheckoutReply(self, seat=True))
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("merged",)])

    def test_the_prompt_asks_each_open_criterion_for_its_own_witness(self):
        prompt = self.adjudicate_open([NO_TEST_CRITERION, CRITERION],
                                      verdict="FAIL")
        self.assertIn("No test is required for C1: a `met` line must cite the "
                      "file and line", prompt)
        self.assertIn("Only a named test overturns that for C2: a `met` line "
                      "must name a test that exists", prompt)


class SteeredAdjudicationTests(SteerFixture):
    def test_an_adjudication_repeated_after_a_steer_still_refuses_a_prose_pass(self):
        fake, _ = self.loop(
            Commit("first cut"), REQUEST_CHANGES,
            Commit("fix round 1"), LEFT_UNWITNESSED,
            Commit("fix round 2"), Steering(self, PASS, "-n", "also log it"),
            Commit("the steer"), Reply(PROSE_PASS))

        self.assertEqual(fake.roles[-3:], ["adjudicate", "implement", "adjudicate"])
        self.assertIn(LEFT_OPEN, fake.turns[-1].goal)
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("failed",)])
        self.assertEqual(self.git("rev-parse", "main").strip(), self.base)
        ((reason,),) = self.read("SELECT outcomeReason FROM runs")
        self.assertIn("criterion C1 unwitnessed", reason)

    def test_a_steered_adjudication_paused_and_resumed_still_refuses_a_prose_pass(self):
        paused, _ = self.loop(
            Commit("first cut"), REQUEST_CHANGES,
            Commit("fix round 1"), LEFT_UNWITNESSED,
            Commit("fix round 2"), Steering(self, PASS, "-n", "also log it"),
            Commit("the steer"),
            Steering(self, Reply(PROSE_PASS), "-n", "and the host", pause=True))
        self.assertEqual(paused.roles[-3:], ["adjudicate", "implement", "adjudicate"])
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("paused",)])
        resume_paused(self.project, self.conn, self.ticket, "go on")

        resumed, _ = self.loop(Commit("the second steer"), Reply(PROSE_PASS))

        self.assertEqual(resumed.roles, ["implement", "adjudicate"])
        self.assertIn(LEFT_OPEN, resumed.turns[-1].goal)
        self.assertEqual(self.read("SELECT outcome FROM runs ORDER BY id"),
                         [("paused",), ("failed",)])
        self.assertEqual(self.git("rev-parse", "main").strip(), self.base)
        ((reason,),) = self.read("SELECT outcomeReason FROM runs"
                                 " WHERE outcome = 'failed'")
        self.assertIn("criterion C1 unwitnessed", reason)

    def test_a_resume_whose_raised_cap_runs_a_review_gates_on_that_review(self):
        self.loop(Commit("first cut"), REQUEST_CHANGES,
                  Commit("fix round 1"), Reply(
                      "Blocker: tidy up.\nCRITERION 1: met — "
                      "tests/test_thing.py::test_it_works\n"
                      "VERDICT: REQUEST_CHANGES"),
                  Commit("fix round 2"), Steering(self, PASS, "-n", "also log it"),
                  Commit("the steer"),
                  Steering(self, Reply("Not yet.\nVERDICT: FAIL"), "-n",
                           "and the host", pause=True))
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("paused",)])
        self.configure("[loop]\nreview_rounds = 4\n")
        resume_paused(self.project, self.conn, self.ticket, "go on")

        resumed, _ = self.loop(Commit("the second steer"), LEFT_UNWITNESSED,
                               Commit("fix round 4"), Reply(PROSE_PASS))

        self.assertEqual(resumed.roles, ["implement", "review", "implement",
                                         "adjudicate"])
        self.assertIn(LEFT_OPEN, resumed.turns[-1].goal)
        self.assertEqual(self.read("SELECT outcome FROM runs ORDER BY id"),
                         [("paused",), ("failed",)])
        self.assertEqual(self.git("rev-parse", "main").strip(), self.base)
        ((reason,),) = self.read("SELECT outcomeReason FROM runs"
                                 " WHERE outcome = 'failed'")
        self.assertIn("criterion C1 unwitnessed", reason)


EVIDENCE_BODY = VALID_BODY.replace(
    "## Implementation notes",
    "## Evidence\n\nDialog open\n\n## Implementation notes")


class AdjudicationEvidenceTests(MergeModeFixture):
    def setup_capture(self, body):
        self.BODY = body
        self.fake_route()
        self.captures = (script := self.db.parent / "capture.py").with_name("log")
        script.write_text(
            "import subprocess, sys\nfrom pathlib import Path\nhead = subprocess"
            ".check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()\n"
            f"open({str(self.captures)!r}, 'a').write(head + '\\n')\n"
            "Path(sys.argv[1], '01-dialog.png').write_bytes(b'png')\n")
        self.configure(
            UNTRIMMED
            + '[loop]\nreview_rounds = 1\n'
            + '[merge]\nmode = "pr"\nui_paths = ["ui/**"]\n'
            + f'ui_capture = "{sys.executable} {script}"\n')
        self.enterContext(patch.object(holophyte.pr.pr_media, "repo_is_private",
                                       return_value=False))

    def test_terminal_adjudication_prompt_holds_the_capture_section_at_its_head(self):
        (self.target / "ui").mkdir()
        (self.target / "ui" / "app.txt").write_text("base\n")
        self.git("add", "ui/app.txt")
        self.git("commit", "-qm", "ui base")
        self.base = self.git("rev-parse", "main").strip()
        self.setup_capture(EVIDENCE_BODY)
        self.loop(Commit("first cut", path="ui/app.txt"), REQUEST_CHANGES,
                  PausingCommit(self.db, "fix round 1", path="ui/app.txt"),
                  provider=self.provider())
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("paused",)])

        wt = self.worktrees / "ko-131-add-a-thing"
        head = self.git("rev-parse", "HEAD", cwd=wt).strip()
        review_prompt = round_prompt(
            self.project, 1, "KO-131", wt, self.base, head, EVIDENCE_BODY,
            "echo ok", [CRITERION], "standard", True, "ok")
        start = review_prompt.index(f"## Evidence\n\nCaptured at {head[:12]}")
        end = review_prompt.index("\n\nA state marked not captured", start)
        capture_section = review_prompt[start:end]

        command(self.project, "KO-131", None, resume=True)
        resumed, _ = self.loop(Reply("Not mergeable.\nVERDICT: FAIL"),
                               provider=self.provider())

        self.assertEqual(resumed.roles, ["adjudicate"])
        prompt = resumed.turns[0].goal
        self.assertIn(capture_section, prompt)
        self.assertIn(f"Captured at {head[:12]}", prompt)
        self.assertIn("- Dialog open — captured", prompt)
        self.assertIn("A state marked not captured, or a capture that failed, "
                      "counts against the candidate.", prompt)
        self.assertNotIn("report it as a review finding", prompt)
        self.assertEqual(self.captures.read_text().splitlines().count(head), 1)

    def test_terminal_adjudication_explains_skipped_capture_for_non_ui_change(self):
        self.setup_capture(EVIDENCE_BODY)
        fake, _ = self.loop(Commit("first cut", path="work.txt"), REQUEST_CHANGES,
                            Commit("fix round 1", path="work.txt"),
                            Reply("Not mergeable.\nVERDICT: FAIL"),
                            provider=self.provider())

        self.assertEqual(fake.roles[-1], "adjudicate")
        prompt = fake.turns[-1].goal
        self.assertFalse(self.captures.exists())
        self.assertIn("no capture was taken", prompt)
        self.assertIn("the change touches no UI path", prompt)
        self.assertIn("does not count against the candidate", prompt)
        self.assertNotIn("counts against the candidate", prompt)

    def test_terminal_adjudication_omits_capture_without_evidence_or_ui_change(self):
        self.setup_capture(VALID_BODY)
        fake, _ = self.loop(Commit("first cut", path="work.txt"), REQUEST_CHANGES,
                            Commit("fix round 1", path="work.txt"),
                            Reply("Not mergeable.\nVERDICT: FAIL"),
                            provider=self.provider())

        self.assertEqual(fake.roles[-1], "adjudicate")
        prompt = fake.turns[-1].goal
        self.assertFalse(self.captures.exists())
        self.assertNotIn("capture", prompt.lower())

    def test_terminal_adjudication_omits_capture_and_findings_with_mockup(self):
        self.setup_capture(VALID_BODY)
        self.loop(Commit("first cut", path="work.txt"), REQUEST_CHANGES,
                  PausingCommit(self.db, "fix round 1", path="work.txt"),
                  provider=self.provider())
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("paused",)])

        wt = self.worktrees / "ko-131-add-a-thing"
        fetched_mockup(wt)
        command(self.project, "KO-131", None, resume=True)
        resumed, _ = self.loop(Reply("Not mergeable.\nVERDICT: FAIL"),
                               provider=self.provider())

        self.assertEqual(resumed.roles, ["adjudicate"])
        prompt = resumed.turns[0].goal
        self.assertFalse(self.captures.exists())
        self.assertNotIn("capture", prompt.lower())
        self.assertNotIn("is a finding", prompt)
        self.assertNotIn("Design-match check", prompt)


if __name__ == "__main__":
    unittest.main()
