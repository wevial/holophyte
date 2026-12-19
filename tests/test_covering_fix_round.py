"""A babysit covering review that asks for new changes gets an automatic fix round."""
from __future__ import annotations

import json
import sys
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))  # factory.py imports store/ticket_template by name
sys.path.insert(0, str(HERE))
import babysit_fixture as cases  # noqa: E402
from fake_agent import APPROVE, Commit, Idle, Reply  # noqa: E402
from loop_fixture import BRANCH, MergeModeFixture  # noqa: E402

import store  # noqa: E402
import store.read  # noqa: E402
from holophyte.loop.stop import abort_run  # noqa: E402
from holophyte.review.json_reply import read_reply  # noqa: E402
from store.operator_notes import send_back  # noqa: E402

NEW_FINDING = "Blocker: src/loader.py:4 drops the empty-input default."
OTHER_FINDING = "Blocker: src/parser.py:9 reads past the end of the buffer."
THIRD_FINDING = "Blocker: src/writer.py:12 leaks the file handle."
FOURTH_FINDING = "Blocker: src/encoder.py:21 truncates multibyte output."
CONTRACT_PATH = "app/(client)/contracts/[id]/page.tsx"


def changes(finding):
    return Reply(f"{finding}\n"
                 "CRITERION 1: met — tests/test_thing.py::test_it_works\n"
                 "VERDICT: REQUEST_CHANGES")


def code_finding(message, path=CONTRACT_PATH, line=12):
    return {"path": path, "line": line, "severity": "p1",
            "category": "correctness", "target": "code", "message": message}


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

    def fix_note(self, fake, turn=6):
        return fake.turns[turn].goal.partition(
            "Fix note from the review of the fix at")[2]

    def json_fix_note(self, *findings):
        fake = self.rejected_fix('approve = "auto"\n',
                                 Commit("fix: address finding"),
                                 APPROVE, Idle("Updated summary."),
                                 review=json_changes(*findings))
        return fake, self.fix_note(fake)

    def test_json_covering_review_keeps_code_path_and_drops_description(self):
        code_message = "drops the missing contract guard."
        desc = "The pull request summary omits the contract route."
        fake, note = self.json_fix_note(
            code_finding(code_message),
            {"path": None, "line": None, "severity": "p2", "category": "docs",
             "target": "description", "message": desc})

        self.assertEqual(fake.roles[4:7], ["implement", "review", "implement"])
        self.assertIn(f"Fix {CONTRACT_PATH}:12 \u2014 {code_message}", note)
        self.assertNotIn(desc, fake.turns[6].goal)
        self.assertEqual(self.automatic_rounds(), 1)
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("merged",)])

    def test_json_code_finding_quoting_description_tag_stays_in_fix_note(self):
        code_message = 'path: "PR description" is matched without a closing quote.'
        _, note = self.json_fix_note(code_finding(code_message))

        self.assertIn(f"Fix {CONTRACT_PATH}:12 \u2014 {code_message}", note)

    def test_json_code_message_starting_with_related_filename_stays_intact(self):
        code_message = f"{CONTRACT_PATH}.bak overwrites the route."
        _, note = self.json_fix_note(code_finding(code_message))

        self.assertIn(f"Fix {CONTRACT_PATH}:12 \u2014 {code_message}", note)

    def test_json_code_message_preserves_significant_whitespace(self):
        code_message = "Preserve the template literal `Contract  pending`."
        _, note = self.json_fix_note(code_finding(code_message))

        self.assertIn(f"Fix {CONTRACT_PATH}:12 \u2014 {code_message}", note)

    def test_json_code_message_preserves_fenced_line_breaks_in_fix_note(self):
        code_message = (
            "Restore the two-line error copy:\n\n"
            "```text\nContract not found.\nTry a different ID.\n```")
        _, note = self.json_fix_note(code_finding(code_message))

        self.assertIn(f"Fix {CONTRACT_PATH}:12 \u2014 {code_message}", note)

    def test_json_code_message_preserves_first_line_indentation_in_fix_note(self):
        code_message = (
            "    const contract = await loadContract(id);\n"
            "    if (!contract) return notFound();")
        desc = "The pull request summary omits the contract route."
        _, note = self.json_fix_note(
            code_finding(code_message),
            {"path": None, "line": None, "severity": "p2", "category": "docs",
             "target": "description", "message": desc})

        self.assertIn(f"Fix {CONTRACT_PATH}:12 \u2014 {code_message}", note)
        self.assertNotIn(desc, note)

    def test_json_covering_review_repeats_a_legacy_parsed_sole_finding(self):
        loader = code_finding("drops the empty-input default.",
                              "src/loader.py", 4)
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
            code_finding("drops the trailing newline.", "criteria", 12))
        second = json_changes(
            code_finding("writes tabs instead of spaces.", "criteria", 12),
            scope=("scripted-1.txt", "scripted-5.txt"))
        fake = self.rejected_fix('approve = "auto"\n',
                                 Commit("fix: keep trailing newline",
                                        path="scripted-5.txt"),
                                 second,
                                 Commit("fix: indent with spaces",
                                        path="scripted-5.txt"),
                                 APPROVE, Idle(""), review=first)

        first_note = self.fix_note(fake, 6)
        self.assertIn("Fix criteria:12 \u2014 drops the trailing newline.",
                      first_note)
        self.assertNotIn("Meet acceptance criterion C12", first_note)
        self.assertIn("Fix criteria:12 \u2014 writes tabs instead of spaces.",
                      self.fix_note(fake, 8))
        self.assertEqual(self.automatic_rounds(), 2)
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("merged",)])

    def spend_two_rounds(self):
        self.rejected_fix('approve = "auto"\n',
                          Commit("fix: keep the empty-input default"),
                          changes(OTHER_FINDING),
                          Commit("fix: bound buffer read"),
                          changes(THIRD_FINDING))
        self.assertEqual(self.automatic_rounds(), 2)

    def test_second_attempt_on_same_pr_after_two_rounds_parks_as_used_up(self):
        self.spend_two_rounds()
        with closing(store.open(str(self.project.store_path))) as conn:
            (run_id,), = conn.execute("SELECT MAX(id) FROM runs").fetchall()
            send_back(conn, run_id, "close the leaked file handle", "maintainer")
        for path in self.api_dir.iterdir():
            path.unlink()
        self.serve(self.pr_state(), self.pr_state())

        fake, _ = self.loop(Commit("fix: close the leaked file handle"),
                            changes(FOURTH_FINDING), provider=self.provider())

        self.assertEqual(fake.roles, ["implement", "review"])
        self.assertIn("the automatic fix rounds are used up ([merge]"
                      " covering_fix_rounds = 2)", self.question())
        self.assertEqual(self.automatic_rounds(), 2)
        self.assertEqual(self.read("SELECT outcome, prUrl FROM runs ORDER BY id"),
                         [("abandoned", self.URL), (None, self.URL)])
        self.assertFalse(self.merges())

    def test_failed_attempt_automatic_rounds_count_against_same_pr_cap(self):
        class DirtyReply(Idle):
            def play(self, cwd, turn):
                (cwd / "unfinished.txt").write_text("unfinished\n")
                return self.reply

        with patch("holophyte.loop.implement._sweep_tree"):
            self.rejected_fix('approve = "auto"\n',
                              Commit("fix: keep the empty-input default"),
                              changes(OTHER_FINDING),
                              DirtyReply("stuck mid-fix"))
        self.assertEqual(self.automatic_rounds(), 2)
        self.assertEqual(self.read("SELECT outcome, prUrl FROM runs ORDER BY id"),
                         [("failed", self.URL)])
        with closing(store.open(str(self.project.store_path))) as conn:
            ticket = store.read.ticket_by_identifier(conn, "KO-131")
            store.requeue(conn, ticket.id, "retry the same pull request")
        self.open_answer.write_text(json.dumps(
            {"data": {"repository":
                      {"pullRequests": {"nodes": [{"url": self.URL}]}}}}))
        for path in self.api_dir.iterdir():
            path.unlink()
        self.serve(self.pr_state([self.DEFECT]), self.pr_state())

        fake, _ = self.loop(Commit("fresh candidate"), APPROVE, Idle(""),
                            Reply("THREAD 1: ADDRESS -- a real crash"),
                            Commit("fix: retry default load()"),
                            changes(FOURTH_FINDING), provider=self.provider())

        self.assertEqual(fake.roles[4:], ["implement", "review"])
        self.assertIn("the automatic fix rounds are used up ([merge]"
                      " covering_fix_rounds = 2)", self.question())
        self.assertEqual(self.automatic_rounds(), 2)
        self.assertEqual(self.read("SELECT outcome, prUrl FROM runs ORDER BY id"),
                         [("failed", self.URL), (None, self.URL)])
        self.assertFalse(self.merges())

    def test_second_attempt_on_different_pr_gets_its_own_automatic_fix_rounds(self):
        second_url = "https://github.com/example/repo/pull/8"
        self.spend_two_rounds()
        with closing(store.open(str(self.project.store_path))) as conn:
            (run_id,), = conn.execute("SELECT MAX(id) FROM runs").fetchall()
            abort_run(self.project, conn, run_id, "start over on a new PR",
                      provider=self.provider(), close=True)
            ticket = store.read.ticket_by_identifier(conn, "KO-131")
            store.requeue(conn, ticket.id, "fresh attempt on a new PR")
        gh = self.calls.parent / "gh"
        gh.write_text(gh.read_text().replace(self.URL, second_url))
        for path in self.api_dir.iterdir():
            path.unlink()
        self.serve(self.pr_state([self.DEFECT]), self.pr_state())

        self.loop(Commit("fresh candidate"), APPROVE, Idle(""),
                  Reply("THREAD 1: ADDRESS -- a real crash"),
                  Commit("fix: new PR default load()"), changes(NEW_FINDING),
                  Commit("fix: new PR empty-input default"),
                  changes(OTHER_FINDING),
                  Commit("fix: new PR buffer read"), APPROVE, Idle(""),
                  provider=self.provider())

        self.assertEqual(self.read("SELECT outcome, prUrl FROM runs ORDER BY id"),
                         [("abandoned", self.URL), ("merged", second_url)])
        self.assertEqual(
            self.read("SELECT runId, count(*) FROM runEvents"
                      " WHERE kind = 'covering_fix_round'"
                      " GROUP BY runId ORDER BY runId"),
            [(1, 2), (2, 2)])
        self.assertEqual(len(self.merges()), 1)


if __name__ == "__main__":
    unittest.main()
