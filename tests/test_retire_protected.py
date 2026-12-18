"""Go subtest protection in the retire pass.

Run: python3 -m unittest discover -s tests -p 'test_retire_protected.py' -v
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
from fake_agent import Idle, Reply  # noqa: E402
from loop_fixture import VALID_BODY, a_task  # noqa: E402
from retire_fixture import TRIMMED, Files, RetireFixture  # noqa: E402

SENT = "tests/thread_sent_test.go"
THREAD_SENT = (
    'package sent\n\nimport "testing"\n\n'
    'func TestThreadSent(t *testing.T) {\n'
    '\tt.Run("Default", func(t *testing.T) {\n'
    '\t\t_ = "}"\n'
    '\t})\n'
    '\tt.Run("Linked", func(t *testing.T) {})\n'
    '}\n'
)

THREAD_SENT_WITH_OTHERS = (
    THREAD_SENT
    + '\nfunc helperRun(t *testing.T) {\n'
    '\tt.Run("HelperCase", func(t *testing.T) {})\n'
    '}\n'
    '\nfunc TestOther(t *testing.T) {\n'
    '\tt.Run("Default", func(t *testing.T) {})\n'
    '\tt.Run("Noise", func(t *testing.T) {})\n'
    '}\n'
)


def go_body(criterion, *, reproduce=False):
    body = VALID_BODY.replace(
        "- [ ] Given the thing, when it runs, then it works"
        " (a test witnesses this)",
        f"- [ ] {criterion}",
    )
    if reproduce:
        body = body.replace(
            "## In scope",
            "## Reproduce\n\nRun the failing test.\n\n## In scope",
        )
    return body


class GoSubtestProtectionTests(RetireFixture):
    def run_go_retire(self, criterion, review_note, work, *retire_turns,
                      reproduce=False, verify="true"):
        task = dict(a_task(), verify=verify, criteria=[criterion],
                    body=go_body(criterion, reproduce=reproduce))
        approval = Reply(
            "Reviewed the diff; no blockers.\n"
            f"CRITERION 1: met \u2014 {review_note}\n"
            "VERDICT: APPROVE"
        )
        fake = self.trimmed(*work, approval, *retire_turns,
                            config=TRIMMED, task=task)
        self.assert_merged()
        [result] = self.retire_results()
        protected = {entry["test"]: entry["why"] for entry in result["protected"]}
        return fake, result, protected

    def test_cited_go_parent_protects_its_t_run_subtests(self):
        fake, result, protected = self.run_go_retire(
            "Given a sent thread, then default and linked modes hold.",
            f"{SENT}::TestThreadSent covers the Default and Linked subtests.",
            (Files("work", {SENT: THREAD_SENT}),),
        )
        self.assertEqual(fake.roles, ["implement", "review"])
        self.assertEqual(result["candidates"], [])
        self.assertIn(f"{SENT}::TestThreadSent", protected)
        self.assertIn(f"{SENT}::Default", protected)
        self.assertIn(f"{SENT}::Linked", protected)
        self.assertTrue(protected[f"{SENT}::Default"])
        self.assertTrue(protected[f"{SENT}::Linked"])

    def test_cited_go_parent_does_not_protect_sibling_tests_or_helper_runs(self):
        fake, result, protected = self.run_go_retire(
            "Given a sent thread, then default and linked modes hold.",
            f"{SENT}::TestThreadSent covers Default and Linked.",
            (Files("work", {SENT: THREAD_SENT_WITH_OTHERS}),),
            Idle("every candidate passes the gate"),
        )
        self.assertIn(f"{SENT}::Default", protected)
        self.assertIn(f"{SENT}::Linked", protected)
        self.assertNotIn(f"{SENT}::Default", result["candidates"])
        self.assertNotIn(f"{SENT}::Linked", result["candidates"])
        self.assertEqual(result["candidates"], [
            f"{SENT}::HelperCase",
            f"{SENT}::Noise",
            f"{SENT}::TestOther",
        ])
        self.assertNotIn(f"{SENT}::Default", fake.turns[-1].goal)
        self.assertNotIn(f"{SENT}::Linked", fake.turns[-1].goal)
        self.assertIn(f"{SENT}::TestOther", fake.turns[-1].goal)

    def test_criterion_named_go_subtest_protects_it_and_leaves_others_candidates(self):
        other_file = (
            'package other\n\nimport "testing"\n\n'
            'func TestOtherPkg(t *testing.T) {\n'
            '\tt.Run("Default", func(t *testing.T) {})\n'
            '}\n'
        )
        fake, result, protected = self.run_go_retire(
            "Given a sent thread, then the default behavior holds"
            " (TestThreadSent/Default).",
            "verified by running go test",
            (Files("work", {
                SENT: THREAD_SENT + '\nfunc TestUnrelated(t *testing.T) {}\n',
                "tests/other_test.go": other_file,
            }),),
            Idle("every candidate passes the gate"),
        )
        self.assertIn(f"{SENT}::Default", protected)
        self.assertIn(f"{SENT}::TestThreadSent", protected)
        self.assertTrue(protected[f"{SENT}::Default"])
        self.assertNotIn(f"{SENT}::Default", result["candidates"])
        self.assertNotIn(f"{SENT}::TestThreadSent", result["candidates"])
        self.assertIn(f"{SENT}::TestUnrelated", result["candidates"])
        self.assertIn(f"{SENT}::Linked", result["candidates"])
        self.assertIn("tests/other_test.go::Default", result["candidates"])
        self.assertIn(f"{SENT}::TestUnrelated", fake.turns[-1].goal)
        self.assertNotIn(f"{SENT}::Default", fake.turns[-1].goal)

    def test_reproduction_held_go_parent_protects_later_subtest(self):
        repro = (
            'package sent\n\nimport "testing"\n\n'
            'func TestThreadSent(t *testing.T) {\n'
            '\tt.Run("Default", func(t *testing.T) {})\n'
            '}\n'
        )
        verify = "test -f fixed.txt"
        _, result, protected = self.run_go_retire(
            "Given a sent thread, then the bug stays fixed.",
            "verified by running go test",
            (
                Files("reproduce", {SENT: repro}),
                Files("fix", {
                    "fixed.txt": "fixed\n",
                    SENT: THREAD_SENT + '\nfunc TestExtra(t *testing.T) {}\n',
                }),
            ),
            Idle("every candidate passes the gate"),
            reproduce=True,
            verify=verify,
        )
        self.assertEqual(protected[f"{SENT}::TestThreadSent"],
                         "held at the reproduction commit")
        self.assertEqual(protected[f"{SENT}::Default"],
                         "held at the reproduction commit")
        self.assertIn(f"{SENT}::Linked", protected)
        self.assertEqual(result["candidates"], [f"{SENT}::TestExtra"])


if __name__ == "__main__":
    unittest.main()
