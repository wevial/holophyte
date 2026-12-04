"""A babysit covering review that asks for new changes gets an automatic fix round."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))  # factory.py imports store/ticket_template by name
sys.path.insert(0, str(HERE))
import babysit_fixture as cases  # noqa: E402
from fake_agent import APPROVE, Commit, Idle, Reply  # noqa: E402
from loop_fixture import BRANCH, MergeModeFixture  # noqa: E402

NEW_FINDING = "Blocker: src/loader.py:4 drops the empty-input default."
OTHER_FINDING = "Blocker: src/parser.py:9 reads past the end of the buffer."


def changes(finding):
    return Reply(f"{finding}\n"
                 "CRITERION 1: met — tests/test_thing.py::test_it_works\n"
                 "VERDICT: REQUEST_CHANGES")


def json_changes(*findings, scope=("scripted-5.txt",)):
    return Reply(json.dumps({
        "verdict": "REQUEST_CHANGES",
        "criteria": [
            {"id": "C1", "status": "met", "reason": "covered",
             "witness": "tests/test_thing.py::test_it_works"},
        ],
        "findings": list(findings),
        "follow_ups": [],
        "scope": [{"path": path, "status": "needed",
                   "reason": "the scripted fix"} for path in scope],
        "refuted": [],
    }))


class CoveringFixRoundTests(cases.BabysitHelpers, MergeModeFixture):

    def rejected_fix(self, merge, *after, review=None):
        self.configure('[merge]\nmode = "pr"\n' + merge)
        self.fake_route(states=[self.pr_state([self.DEFECT]), self.pr_state()])
        return self.loop(Commit("the scripted work"), APPROVE, Idle(""),
                         Reply("THREAD 1: ADDRESS -- a real crash"),
                         Commit("fix: default load()"),
                         review or changes(NEW_FINDING),
                         *after, provider=self.provider())[0]

    def automatic_rounds(self):
        return self.read("SELECT count(*) FROM runEvents"
                         " WHERE kind = 'covering_fix_round'")[0][0]

    def merges(self):
        return [v for kind, v in self.api_calls() if kind == "merge"]

    def test_a_new_finding_on_the_fix_gets_an_automatic_round_and_merges(self):
        fake = self.rejected_fix('approve = "auto"\n',
                                 Commit("fix: keep the empty-input default"),
                                 APPROVE, Idle(""))

        self.assertEqual(fake.roles[4:7], ["implement", "review", "implement"])
        self.assertIn("src/loader.py:4 drops the empty-input default",
                      fake.turns[6].goal)
        self.assertIn("Fix note from the review of the fix at", fake.turns[6].goal)
        self.assertIn("Fix src/loader.py:4 — drops the empty-input default.\n"
                      "Fix each point above on this branch and keep the ticket's"
                      " verify commands passing.", fake.turns[6].goal)
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("merged",)])
        self.assertEqual(self.automatic_rounds(), 1)
        ledger = [text for text, in self.read("SELECT text FROM ledger")]
        self.assertTrue(any("Automatic fix round 1 of 2" in text for text in ledger),
                        ledger)

    def test_a_repeated_finding_after_an_automatic_round_parks(self):
        fake = self.rejected_fix('approve = "auto"\n',
                                 Commit("fix: keep the empty-input default"),
                                 changes(NEW_FINDING))

        self.assertEqual(fake.roles[4:], ["implement", "review", "implement",
                                          "review"])
        fixed = self.git("rev-parse", BRANCH).strip()
        self.assertIn(f"the review of the fix at {fixed[:12]} repeated its"
                      " findings", self.question())
        self.assertEqual(self.read("SELECT phase, approvedSha FROM runs"),
                         [("awaiting_merge_approval", None)])
        self.assertEqual(self.automatic_rounds(), 1)
        self.assertFalse(self.merges())

    def test_new_findings_past_covering_fix_rounds_park_as_used_up(self):
        fake = self.rejected_fix('covering_fix_rounds = 1\n',
                                 Commit("fix: keep the empty-input default"),
                                 changes(OTHER_FINDING))

        self.assertEqual(fake.roles.count("implement"), 4)
        self.assertIn("the automatic fix rounds are used up ([merge]"
                      " covering_fix_rounds = 1)", self.question())
        self.assertEqual(self.automatic_rounds(), 1)
        self.assertFalse(self.merges())

    def test_zero_covering_fix_rounds_parks_on_the_first_rejection(self):
        fake = self.rejected_fix('covering_fix_rounds = 0\n')

        self.assertEqual(fake.roles[4:], ["implement", "review"])
        self.assertIn("asked for changes; not merged", self.question())
        self.assertEqual(self.automatic_rounds(), 0)

    def test_human_approval_parks_the_approved_automatic_fix_unmerged(self):
        self.rejected_fix('approve = "human"\nreview_fixes = true\n',
                          Commit("fix: keep the empty-input default"), APPROVE,
                          Idle(""))

        fixed = self.git("rev-parse", BRANCH).strip()
        self.assertIn("waiting for a human to say merge", self.question())
        self.assertEqual(self.read("SELECT phase, approvedSha FROM runs"),
                         [("awaiting_merge_approval", fixed)])
        self.assertEqual(self.automatic_rounds(), 1)
        self.assertFalse(self.merges())

    def test_json_covering_review_keeps_code_path_and_drops_description(self):
        code_message = "drops the missing contract guard."
        description_message = "The pull request summary omits the contract route."
        review = json_changes(
            {"path": "app/(client)/contracts/[id]/page.tsx", "line": 12,
             "severity": "p1", "category": "correctness", "target": "code",
             "message": code_message},
            {"path": None, "line": None, "severity": "p2", "category": "docs",
             "target": "description", "message": description_message},
        )
        fake = self.rejected_fix('approve = "auto"\n',
                                 Commit("fix: guard missing contract"),
                                 APPROVE, Idle("Updated summary."),
                                 review=review)

        self.assertEqual(fake.roles[4:7], ["implement", "review", "implement"])
        fix_note = fake.turns[6].goal.partition(
            "Fix note from the review of the fix at")[2]
        self.assertIn(
            f"Fix app/(client)/contracts/[id]/page.tsx:12 \u2014 {code_message}",
            fix_note)
        self.assertNotIn(description_message, fix_note)
        self.assertNotIn(description_message, fake.turns[6].goal)
        self.assertEqual(self.automatic_rounds(), 1)
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("merged",)])

    def test_json_code_finding_quoting_description_tag_stays_in_fix_note(self):
        code_message = 'path: "PR description" is matched without a closing quote.'
        review = json_changes(
            {"path": "app/(client)/contracts/[id]/page.tsx", "line": 12,
             "severity": "p1", "category": "correctness", "target": "code",
             "message": code_message},
        )
        fake = self.rejected_fix('approve = "auto"\n',
                                 Commit("fix: match closing quote"),
                                 APPROVE, Idle(""), review=review)

        fix_note = fake.turns[6].goal.partition(
            "Fix note from the review of the fix at")[2]
        self.assertIn(
            f"Fix app/(client)/contracts/[id]/page.tsx:12 \u2014 {code_message}",
            fix_note)

    def test_json_code_message_starting_with_related_filename_stays_intact(self):
        code_message = (
            "app/(client)/contracts/[id]/page.tsx.bak overwrites the route."
        )
        review = json_changes(
            {"path": "app/(client)/contracts/[id]/page.tsx", "line": 12,
             "severity": "p1", "category": "correctness", "target": "code",
             "message": code_message},
            {"path": None, "line": None, "severity": "p2", "category": "docs",
             "target": "description",
             "message": "The pull request summary omits the backup file."},
        )
        fake = self.rejected_fix('approve = "auto"\n',
                                 Commit("fix: remove backup route"),
                                 APPROVE, Idle("Updated summary."),
                                 review=review)

        fix_note = fake.turns[6].goal.partition(
            "Fix note from the review of the fix at")[2]
        self.assertIn(
            f"Fix app/(client)/contracts/[id]/page.tsx:12 \u2014 {code_message}",
            fix_note)
        self.assertNotIn("The pull request summary omits the backup file.",
                         fake.turns[6].goal)

    def test_json_code_message_preserves_significant_whitespace(self):
        code_message = "Preserve the template literal `Contract  pending`."
        description_message = "The pull request summary omits the contract route."
        review = json_changes(
            {"path": "app/(client)/contracts/[id]/page.tsx", "line": 12,
             "severity": "p1", "category": "correctness", "target": "code",
             "message": code_message},
            {"path": None, "line": None, "severity": "p2", "category": "docs",
             "target": "description", "message": description_message},
        )
        fake = self.rejected_fix('approve = "auto"\n',
                                 Commit("fix: keep template literal spaces"),
                                 APPROVE, Idle("Updated summary."),
                                 review=review)

        fix_note = fake.turns[6].goal.partition(
            "Fix note from the review of the fix at")[2]
        self.assertIn(
            f"Fix app/(client)/contracts/[id]/page.tsx:12 \u2014 {code_message}",
            fix_note)
        self.assertNotIn(description_message, fix_note)
        self.assertNotIn(description_message, fake.turns[6].goal)

    def test_json_code_message_preserves_fenced_line_breaks_in_fix_note(self):
        code_message = (
            "Restore the two-line error copy:\n\n"
            "```text\n"
            "Contract not found.\n"
            "Try a different ID.\n"
            "```"
        )
        description_message = "The pull request summary omits the contract route."
        review = json_changes(
            {"path": "app/(client)/contracts/[id]/page.tsx", "line": 12,
             "severity": "p1", "category": "correctness", "target": "code",
             "message": code_message},
            {"path": None, "line": None, "severity": "p2", "category": "docs",
             "target": "description", "message": description_message},
        )
        fake = self.rejected_fix('approve = "auto"\n',
                                 Commit("fix: restore two-line error copy"),
                                 APPROVE, Idle("Updated summary."),
                                 review=review)

        fix_note = fake.turns[6].goal.partition(
            "Fix note from the review of the fix at")[2]
        self.assertIn(
            f"Fix app/(client)/contracts/[id]/page.tsx:12 \u2014 {code_message}",
            fix_note)
        self.assertNotIn(description_message, fix_note)
        self.assertNotIn(description_message, fake.turns[6].goal)

    def test_json_covering_review_repeats_a_legacy_parsed_sole_finding(self):
        from holophyte.review.json_reply import read_reply

        loader = {"path": "src/loader.py", "line": 4, "severity": "p1",
                  "category": "correctness", "target": "code",
                  "message": "drops the empty-input default."}
        legacy_rendered, _ = read_reply(json_changes(loader).text)
        fake = self.rejected_fix(
            'approve = "auto"\n',
            Commit("fix: keep the empty-input default", path="scripted-5.txt"),
            json_changes(loader, scope=("scripted-1.txt", "scripted-5.txt")),
            review=Reply(str(legacy_rendered)))

        self.assertEqual(fake.roles[4:], ["implement", "review", "implement",
                                          "review"])
        self.assertIn("repeated its findings (round 5 shares 1.00 of round 4's)",
                      self.question())
        self.assertEqual(self.automatic_rounds(), 1)
        self.assertFalse(self.merges())

    def test_json_code_finding_on_criteria_file_formats_as_code_and_advances(self):
        first = json_changes(
            {"path": "criteria", "line": 12, "severity": "p1",
             "category": "correctness", "target": "code",
             "message": "drops the trailing newline."},
        )
        second = json_changes(
            {"path": "criteria", "line": 12, "severity": "p1",
             "category": "correctness", "target": "code",
             "message": "writes tabs instead of spaces."},
            scope=("scripted-1.txt", "scripted-5.txt"),
        )
        fake = self.rejected_fix('approve = "auto"\n',
                                 Commit("fix: keep trailing newline",
                                        path="scripted-5.txt"),
                                 second,
                                 Commit("fix: indent with spaces",
                                        path="scripted-5.txt"),
                                 APPROVE, Idle(""), review=first)

        first_note = fake.turns[6].goal.partition(
            "Fix note from the review of the fix at")[2]
        self.assertIn("Fix criteria:12 \u2014 drops the trailing newline.",
                      first_note)
        self.assertNotIn("Meet acceptance criterion C12", first_note)
        second_note = fake.turns[8].goal.partition(
            "Fix note from the review of the fix at")[2]
        self.assertIn("Fix criteria:12 \u2014 writes tabs instead of spaces.",
                      second_note)
        self.assertEqual(self.automatic_rounds(), 2)
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("merged",)])


if __name__ == "__main__":
    unittest.main()
