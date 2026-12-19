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
GO_HDR = 'package sent\n\nimport "testing"\n\n'


def _leaf(fn, sub):
    return f'func {fn}(t *testing.T) {{ t.Run("{sub}", func(t *testing.T) {{}}) }}\n'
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


class GoSubtestProtectionTests(RetireFixture):
    def run_go_retire(self, criterion, review_note, work, *retire_turns,
                      reproduce=False, verify="true"):
        body = VALID_BODY.replace(
            "- [ ] Given the thing, when it runs, then it works"
            " (a test witnesses this)",
            f"- [ ] {criterion}")
        if reproduce:
            body = body.replace(
                "## In scope",
                "## Reproduce\n\nRun the failing test.\n\n## In scope")
        task = dict(a_task(), verify=verify, criteria=[criterion], body=body)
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
        self.assertEqual(set(protected), {
            f"{SENT}::TestThreadSent", f"{SENT}::Default", f"{SENT}::Linked"})
        self.assertTrue(all(protected.values()))

    def test_cited_go_parent_does_not_protect_sibling_tests_or_helper_runs(self):
        fake, result, protected = self.run_go_retire(
            "Given a sent thread, then default and linked modes hold.",
            f"{SENT}::TestThreadSent covers Default and Linked.",
            (Files("work", {SENT: THREAD_SENT_WITH_OTHERS}),),
            Idle("every candidate passes the gate"),
        )
        self.assertIn(f"{SENT}::Default", protected)
        self.assertIn(f"{SENT}::Linked", protected)
        self.assertEqual(result["candidates"], [
            f"{SENT}::HelperCase", f"{SENT}::Noise", f"{SENT}::TestOther"])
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
        self.assertEqual(set(protected), {
            f"{SENT}::Default", f"{SENT}::TestThreadSent"})
        self.assertTrue(protected[f"{SENT}::Default"])
        self.assertEqual(result["candidates"], [
            "tests/other_test.go::Default", "tests/other_test.go::TestOtherPkg",
            f"{SENT}::Linked", f"{SENT}::TestUnrelated"])
        self.assertIn(f"{SENT}::TestUnrelated", fake.turns[-1].goal)
        self.assertNotIn(f"{SENT}::Default", fake.turns[-1].goal)

    def test_reproduction_held_go_parent_protects_later_subtest(self):
        repro = (
            'package sent\n\nimport "testing"\n\n'
            'func TestThreadSent(t *testing.T) {\n'
            '\tt.Run("Default", func(t *testing.T) {})\n'
            '}\n'
        )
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
            verify="test -f fixed.txt",
        )
        self.assertEqual(protected[f"{SENT}::TestThreadSent"],
                         "held at the reproduction commit")
        self.assertEqual(protected[f"{SENT}::Default"],
                         "held at the reproduction commit")
        self.assertIn(f"{SENT}::Linked", protected)
        self.assertEqual(result["candidates"], [f"{SENT}::TestExtra"])

    def test_criterion_named_go_subtest_with_punctuation_protects_it(self):
        punctuated = (
            'package sent\n\nimport "testing"\n\n'
            'func TestThreadSent(t *testing.T) {\n'
            '\tt.Run("Default:linked", func(t *testing.T) {})\n'
            '\tt.Run("Linked", func(t *testing.T) {})\n'
            '}\n'
            '\nfunc TestUnrelated(t *testing.T) {}\n'
        )
        fake, result, protected = self.run_go_retire(
            "Given a sent thread, then the linked default holds"
            " (TestThreadSent/Default:linked).",
            "verified by running go test",
            (Files("work", {SENT: punctuated}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::Default:linked", f"{SENT}::TestThreadSent"})
        self.assertEqual(result["candidates"], [
            f"{SENT}::Linked", f"{SENT}::TestUnrelated"])
        self.assertNotIn(f"{SENT}::Default:linked", fake.turns[-1].goal)

    def test_cited_go_parent_protects_subtests_in_called_same_file_helper(self):
        with_helpers = (
            'package sent\n\nimport "testing"\n\n'
            'func TestThreadSent(t *testing.T) {\n'
            '\trunSent(t)\n'
            '\t_ = "unusedHelper(t)"\n'
            '}\n'
            '\nfunc runSent(t *testing.T) {\n'
            '\tt.Run("Default", func(t *testing.T) {})\n'
            '\tt.Run("Group", runInner)\n'
            '}\n'
            '\nfunc runInner(t *testing.T) {\n'
            '\tt.Run("Nested", func(t *testing.T) {})\n'
            '}\n'
            '\nfunc unusedHelper(t *testing.T) {\n'
            '\tt.Run("HelperCase", func(t *testing.T) {})\n'
            '}\n'
            '\nfunc TestOther(t *testing.T) {\n'
            '\totherHelper(t)\n'
            '}\n'
            '\nfunc otherHelper(t *testing.T) {\n'
            '\tt.Run("OtherCase", func(t *testing.T) {})\n'
            '}\n'
        )
        fake, result, protected = self.run_go_retire(
            "Given a sent thread, then default and nested modes hold.",
            f"{SENT}::TestThreadSent covers Default and Group/Nested.",
            (Files("work", {SENT: with_helpers}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestThreadSent", f"{SENT}::Default",
            f"{SENT}::Group", f"{SENT}::Nested"})
        self.assertEqual(result["candidates"], [
            f"{SENT}::HelperCase", f"{SENT}::OtherCase", f"{SENT}::TestOther"])
        self.assertNotIn(f"{SENT}::Default", fake.turns[-1].goal)
        self.assertNotIn(f"{SENT}::Nested", fake.turns[-1].goal)

    def test_reproduction_held_base_go_parent_protects_later_subtest(self):
        base = (
            'package sent\n\nimport "testing"\n\n'
            'func TestThreadSent(t *testing.T) {\n'
            '\tt.Run("Base", func(t *testing.T) {})\n'
            '}\n'
        )
        repro = (
            'package sent\n\nimport "testing"\n\n'
            'func TestThreadSent(t *testing.T) {\n'
            '\tt.Run("Base", func(t *testing.T) {})\n'
            '\tt.Run("Default", func(t *testing.T) {})\n'
            '}\n'
        )
        fixed = (
            'package sent\n\nimport "testing"\n\n'
            'func TestThreadSent(t *testing.T) {\n'
            '\tt.Run("Base", func(t *testing.T) {})\n'
            '\tt.Run("Default", func(t *testing.T) {})\n'
            '\tt.Run("Linked", func(t *testing.T) {})\n'
            '}\n'
            '\nfunc TestExtra(t *testing.T) {\n'
            '\tt.Run("ExtraCase", func(t *testing.T) {})\n'
            '}\n'
        )
        self.on_main(SENT, base)
        _, result, protected = self.run_go_retire(
            "Given a sent thread, then the bug stays fixed.",
            "verified by running go test",
            (
                Files("reproduce", {SENT: repro}),
                Files("fix", {"fixed.txt": "fixed\n", SENT: fixed}),
            ),
            Idle("every candidate passes the gate"),
            reproduce=True,
            verify="test -f fixed.txt",
        )
        self.assertEqual(protected[f"{SENT}::Default"],
                         "held at the reproduction commit")
        self.assertIn(f"{SENT}::Linked", protected)
        self.assertEqual(result["candidates"], [
            f"{SENT}::ExtraCase", f"{SENT}::TestExtra"])

    def test_criterion_named_literal_child_under_computed_go_subtest_is_protected(self):
        computed = (
            'package triage\n\nimport "testing"\n\n'
            'func TestTriage(t *testing.T) {\n'
            '\tfor _, tool := range []string{"mark_read", "mark_unread"} {\n'
            '\t\tt.Run(tool, func(t *testing.T) {\n'
            '\t\t\tt.Run("missing-uid-mixed", func(t *testing.T) {})\n'
            '\t\t\tt.Run("other-case", func(t *testing.T) {})\n'
            '\t\t})\n'
            '\t}\n'
            '}\n'
            '\nfunc TestUnrelated(t *testing.T) {}\n'
        )
        triage = "internal/triage_test.go"
        fake, result, protected = self.run_go_retire(
            "Given triage, then missing uids fail"
            " (TestTriage/mark_read/missing-uid-mixed).",
            "verified by running go test",
            (Files("work", {triage: computed}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{triage}::TestTriage", f"{triage}::missing-uid-mixed"})
        self.assertEqual(result["candidates"], [
            f"{triage}::TestUnrelated", f"{triage}::other-case"])
        self.assertNotIn(f"{triage}::missing-uid-mixed", fake.turns[-1].goal)
        self.assertIn(f"{triage}::other-case", fake.turns[-1].goal)

    def test_cited_go_parent_protects_subtests_in_table_driven_callbacks(self):
        table_callbacks = (
            'package sent\n\nimport "testing"\n\n'
            'type row struct { name string; run func(*testing.T) }\n'
            'var pkgCases = []row{{name: "pkg", run: runPkg}}\n\n'
            'func TestThreadSent(t *testing.T) {\n'
            '\tcases := []row{{"first", runSent}, {name: "second", run: runLinked}}\n'
            '\tfor _, tc := range cases { t.Run(tc.name, tc.run) }\n'
            '\tfor _, tc := range pkgCases { t.Run(tc.name, tc.run) }\n'
            '}\n'
            'func runSent(t *testing.T) { t.Run("Nested", func(t *testing.T) {}) }\n'
            'func runLinked(t *testing.T) {\n'
            '\tt.Run("LinkedNested", func(t *testing.T) {})\n'
            '}\n'
            'func runPkg(t *testing.T) { t.Run("PkgNested", func(t *testing.T) {}) }\n'
            'func unusedRun(t *testing.T) {\n'
            '\tt.Run("UnusedCase", func(t *testing.T) {})\n'
            '}\n'
            'func TestOther(t *testing.T) {\n'
            '\tfor _, tc := range []row{{name: "other", run: otherRun}} {\n'
            '\t\tt.Run(tc.name, tc.run)\n'
            '\t}\n'
            '}\n'
            'func otherRun(t *testing.T) {\n'
            '\tt.Run("OtherCase", func(t *testing.T) {})\n'
            '}\n'
        )
        fake, result, protected = self.run_go_retire(
            "Given a sent thread, then table-driven callbacks hold.",
            f"{SENT}::TestThreadSent covers the table-driven subtests.",
            (Files("work", {SENT: table_callbacks}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestThreadSent", f"{SENT}::Nested",
            f"{SENT}::LinkedNested", f"{SENT}::PkgNested"})
        self.assertEqual(result["candidates"], [
            f"{SENT}::OtherCase", f"{SENT}::TestOther", f"{SENT}::UnusedCase"])
        self.assertNotIn(f"{SENT}::Nested", fake.turns[-1].goal)
        self.assertIn(f"{SENT}::UnusedCase", fake.turns[-1].goal)

    def test_method_resolution_does_not_conflate_t_run_with_same_file_run_method(self):
        suites = (
            'package sent\n\nimport "testing"\n\n'
            'type integrationSuite struct{}\n\n'
            'func (s *integrationSuite) Run(t *testing.T) {\n'
            '\tt.Run("IntegrationCase", func(t *testing.T) {})\n'
            '}\n\n'
            'type sentSuite struct{}\n\n'
            'func (s *sentSuite) Run(t *testing.T) {\n'
            '\tt.Run("SentSuiteCase", func(t *testing.T) {})\n'
            '}\n\n'
            'func TestIntegration(t *testing.T) {\n'
            '\t(&integrationSuite{}).Run(t)\n'
            '}\n\n'
            'func TestThreadSent(t *testing.T) {\n'
            '\tt.Run("Default", func(t *testing.T) {})\n'
            '}\n\n'
            'func TestSentSuite(t *testing.T) {\n'
            '\ts := &sentSuite{}\n'
            '\ts.Run(t)\n'
            '}\n'
        )
        fake, result, protected = self.run_go_retire(
            "Given a sent thread, then default holds (TestThreadSent/Default).",
            "verified by running go test",
            (Files("work", {SENT: suites}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestThreadSent", f"{SENT}::Default"})
        self.assertEqual(result["candidates"], [
            f"{SENT}::IntegrationCase", f"{SENT}::SentSuiteCase",
            f"{SENT}::TestIntegration", f"{SENT}::TestSentSuite"])
        self.assertIn(f"{SENT}::IntegrationCase", fake.turns[-1].goal)

    def test_cited_go_parent_protects_only_matching_receiver_method_subtests(self):
        suites = (
            'package sent\n\nimport "testing"\n\n'
            'type integrationSuite struct{}\n\n'
            'func (s *integrationSuite) Run(t *testing.T) {\n'
            '\tt.Run("IntegrationCase", func(t *testing.T) {})\n'
            '}\n\n'
            'type sentSuite struct{}\n\n'
            'func (s *sentSuite) Run(t *testing.T) {\n'
            '\tt.Run("SentSuiteCase", func(t *testing.T) {})\n'
            '}\n\n'
            'func TestIntegration(t *testing.T) {\n'
            '\t(&integrationSuite{}).Run(t)\n'
            '}\n\n'
            'func TestSentSuite(t *testing.T) {\n'
            '\ts := &sentSuite{}\n'
            '\ts.Run(t)\n'
            '}\n'
        )
        _, result, protected = self.run_go_retire(
            "Given an integration run, then suite cases hold.",
            f"{SENT}::TestIntegration covers IntegrationCase.",
            (Files("work", {SENT: suites}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestIntegration", f"{SENT}::IntegrationCase"})
        self.assertEqual(result["candidates"], [
            f"{SENT}::SentSuiteCase", f"{SENT}::TestSentSuite"])

    def test_criterion_named_go_subtest_with_escaped_quotes_protects_it(self):
        escaped = (
            'package sent\n\nimport "testing"\n\n'
            'func TestThreadSent(t *testing.T) {\n'
            '\tt.Run("contains \\"quote\\"", func(t *testing.T) {})\n'
            '\tt.Run("Other", func(t *testing.T) {})\n'
            '}\n'
        )
        fake, result, protected = self.run_go_retire(
            'Given quoted subtests, then escaping holds'
            ' (TestThreadSent/contains_"quote").',
            "verified by running go test",
            (Files("work", {SENT: escaped}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestThreadSent", f'{SENT}::contains \\"quote\\"'})
        self.assertEqual(result["candidates"], [f"{SENT}::Other"])
        self.assertNotIn(f'{SENT}::contains \\"quote\\"', fake.turns[-1].goal)
        self.assertNotIn(f"{SENT}::TestThreadSent", fake.turns[-1].goal)

    def test_criterion_named_subtest_via_local_var_callback_preserves_group(self):
        callback_var = (
            'package sent\n\nimport "testing"\n\n'
            'func TestThreadSent(t *testing.T) {\n'
            '\tcb := runSent\n'
            '\tt.Run("Group", cb)\n'
            '\tt.Run("Other", func(t *testing.T) {})\n'
            '}\n\n'
            'func runSent(t *testing.T) {\n'
            '\tt.Run("Nested", func(t *testing.T) {})\n'
            '}\n\n'
            'func TestOther(t *testing.T) {\n'
            '\tt.Run("Unrelated", func(t *testing.T) {})\n'
            '}\n'
        )
        fake, result, protected = self.run_go_retire(
            "Given a sent thread, then nested holds (TestThreadSent/Group/Nested).",
            "verified by running go test",
            (Files("work", {SENT: callback_var}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestThreadSent", f"{SENT}::Group", f"{SENT}::Nested"})
        self.assertEqual(result["candidates"], [
            f"{SENT}::Other", f"{SENT}::TestOther", f"{SENT}::Unrelated"])
        self.assertNotIn(f"{SENT}::Nested", fake.turns[-1].goal)

    def test_struct_field_receiver_resolution_distinguishes_containing_types(self):
        holders = (
            'package sent\n\nimport "testing"\n\n'
            'type sentSuite struct{}\n'
            'func (s *sentSuite) Run(t *testing.T) {\n'
            '\tt.Run("Default", func(t *testing.T) {})\n'
            '}\n\n'
            'type otherSuite struct{}\n'
            'func (s *otherSuite) Run(t *testing.T) {\n'
            '\tt.Run("OtherCase", func(t *testing.T) {})\n'
            '}\n\n'
            'type sentHolder struct { suite *sentSuite }\n'
            'type otherHolder struct { suite *otherSuite }\n\n'
            'func TestThreadSent(t *testing.T) {\n'
            '\th := sentHolder{suite: &sentSuite{}}\n'
            '\th.suite.Run(t)\n'
            '}\n\n'
            'func TestOther(t *testing.T) {\n'
            '\th := otherHolder{suite: &otherSuite{}}\n'
            '\th.suite.Run(t)\n'
            '}\n'
        )
        fake, result, protected = self.run_go_retire(
            "Given a sent holder, then default holds.",
            f"{SENT}::TestThreadSent covers Default.",
            (Files("work", {SENT: holders}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestThreadSent", f"{SENT}::Default"})
        self.assertEqual(result["candidates"], [
            f"{SENT}::OtherCase", f"{SENT}::TestOther"])
        self.assertNotIn(f"{SENT}::Default", fake.turns[-1].goal)
        self.assertIn(f"{SENT}::OtherCase", fake.turns[-1].goal)

    def test_criterion_named_child_under_string_prefix_computed_group(self):
        computed_prefix = (
            'package sent\n\nimport "testing"\n\n'
            'func TestThreadSent(t *testing.T) {\n'
            '\tfor _, mode := range []string{"send", "draft"} {\n'
            '\t\tt.Run("mode="+mode, func(t *testing.T) {\n'
            '\t\t\tt.Run("Default", func(t *testing.T) {})\n'
            '\t\t\tt.Run("Other", func(t *testing.T) {})\n'
            '\t\t})\n'
            '\t}\n'
            '}\n\n'
            'func TestUnrelated(t *testing.T) {}\n'
        )
        fake, result, protected = self.run_go_retire(
            "Given a sent mode, then default holds"
            " (TestThreadSent/mode=send/Default).",
            "verified by running go test",
            (Files("work", {SENT: computed_prefix}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestThreadSent", f"{SENT}::mode=", f"{SENT}::Default"})
        self.assertEqual(result["candidates"], [
            f"{SENT}::Other", f"{SENT}::TestUnrelated"])
        self.assertNotIn(f"{SENT}::Default", fake.turns[-1].goal)
        self.assertNotIn(f"{SENT}::TestThreadSent", fake.turns[-1].goal)

    def test_local_anonymous_callback_inherits_invoking_group_path(self):
        local_cb = (
            'package sent\n\nimport "testing"\n\n'
            'func TestThreadSent(t *testing.T) {\n'
            '\tcb := func(t *testing.T) {\n'
            '\t\tt.Run("Nested", func(t *testing.T) {})\n'
            '\t}\n'
            '\totherCb := func(t *testing.T) {\n'
            '\t\tt.Run("OtherNested", func(t *testing.T) {})\n'
            '\t}\n'
            '\tt.Run("Group", cb)\n'
            '\tt.Run("OtherGroup", otherCb)\n'
            '}\n'
        )
        fake, result, protected = self.run_go_retire(
            "Given a local callback, then nested holds"
            " (TestThreadSent/Group/Nested).",
            "verified by running go test",
            (Files("work", {SENT: local_cb}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestThreadSent", f"{SENT}::Group", f"{SENT}::Nested"})
        self.assertEqual(result["candidates"], [
            f"{SENT}::OtherGroup", f"{SENT}::OtherNested"])
        self.assertNotIn(f"{SENT}::Nested", fake.turns[-1].goal)

    def test_custom_run_method_with_literal_first_arg_protects_inner_subtest(self):
        literal_run = (
            'package sent\n\nimport "testing"\n\n'
            'type sentSuite struct{}\n'
            'func (s *sentSuite) Run(name string, t *testing.T) {\n'
            '\tt.Run("Default", func(t *testing.T) {})\n'
            '\tt.Run("Other", func(t *testing.T) {})\n'
            '}\n\n'
            'func TestThreadSent(t *testing.T) {\n'
            '\tsuite := &sentSuite{}\n'
            '\tsuite.Run("sent", t)\n'
            '}\n\n'
            'func TestUnrelated(t *testing.T) {}\n'
        )
        fake, result, protected = self.run_go_retire(
            "Given a custom runner, then default holds (TestThreadSent/Default).",
            "verified by running go test",
            (Files("work", {SENT: literal_run}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestThreadSent", f"{SENT}::Default"})
        self.assertEqual(result["candidates"], [
            f"{SENT}::Other", f"{SENT}::TestUnrelated", f"{SENT}::sent"])
        self.assertNotIn(f"{SENT}::Default", fake.turns[-1].goal)

    def test_later_block_shadowing_t_keeps_real_subtests_protected(self):
        shadowed = (
            'package sent\n\nimport "testing"\n\n'
            'type suite struct{}\n'
            'func (s *suite) Run(name string, fn func(*testing.T)) {}\n\n'
            'func TestThreadSent(t *testing.T) {\n'
            '\tt.Run("Real", func(t *testing.T) {})\n'
            '\t{\n'
            '\t\tt := &suite{}\n'
            '\t\tt.Run("FakeBlock", func(t *testing.T) {})\n'
            '\t}\n'
            '\tif t := &suite{}; t != nil {\n'
            '\t\tt.Run("FakeIf", func(t *testing.T) {})\n'
            '\t}\n'
            '\tt.Run("AfterIf", func(t *testing.T) {})\n'
            '\tswitch {\n'
            '\tcase true:\n'
            '\t\tt := &suite{}\n'
            '\t\tt.Run("FakeCase", func(t *testing.T) {})\n'
            '\tdefault:\n'
            '\t\tt.Run("InDefault", func(t *testing.T) {})\n'
            '\t}\n'
            '}\n'
        )
        fake, result, protected = self.run_go_retire(
            "Given a sent thread, then real subtests survive shadowing.",
            f"{SENT}::TestThreadSent covers Real, AfterIf, and InDefault.",
            (Files("work", {SENT: shadowed}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestThreadSent", f"{SENT}::Real",
            f"{SENT}::AfterIf", f"{SENT}::InDefault"})
        self.assertEqual(result["candidates"], [
            f"{SENT}::FakeBlock", f"{SENT}::FakeCase", f"{SENT}::FakeIf"])
        self.assertNotIn(f"{SENT}::Real", fake.turns[-1].goal)
        self.assertNotIn(f"{SENT}::AfterIf", fake.turns[-1].goal)
        self.assertNotIn(f"{SENT}::InDefault", fake.turns[-1].goal)

    def test_nested_run_on_outer_receiver_uses_outer_subtest_path(self):
        nested = (
            'package sent\n\nimport "testing"\n\n'
            'func TestThreadSent(t *testing.T) {\n'
            '\tt.Run("Group", func(inner *testing.T) {\n'
            '\t\tt.Run("Child", func(t2 *testing.T) {})\n'
            '\t\tinner.Run("Nested", func(t3 *testing.T) {})\n'
            '\t})\n'
            '}\n'
        )
        fake, result, protected = self.run_go_retire(
            "Given a sent thread, then child holds (TestThreadSent/Child).",
            "verified by running go test",
            (Files("work", {SENT: nested}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestThreadSent", f"{SENT}::Child"})
        self.assertEqual(result["candidates"], [
            f"{SENT}::Group", f"{SENT}::Nested"])
        self.assertNotIn(f"{SENT}::Child", fake.turns[-1].goal)

    def test_nested_run_receiver_alias_and_helper_calls_follow_receiver_path(self):
        nested = (
            'package sent\n\nimport "testing"\n\n'
            'func TestThreadSent(t *testing.T) {\n'
            '\tt.Run("Group", func(inner *testing.T) {\n'
            '\t\tsub := inner\n'
            '\t\tsub.Run("Nested", func(t *testing.T) {})\n'
            '\t\trunChild(t)\n'
            '\t\trunGrouped(inner)\n'
            '\t})\n'
            '}\n\n'
            'func runChild(t *testing.T) {\n'
            '\tt.Run("HelperChild", func(t *testing.T) {})\n'
            '}\n\n'
            'func runGrouped(t *testing.T) {\n'
            '\tt.Run("HelperGrouped", func(t *testing.T) {})\n'
            '}\n'
        )
        fake, result, protected = self.run_go_retire(
            "Given a sent thread, then nested and helper child hold"
            " (TestThreadSent/Group/Nested, TestThreadSent/HelperChild).",
            "verified by running go test",
            (Files("work", {SENT: nested}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestThreadSent", f"{SENT}::Group",
            f"{SENT}::Nested", f"{SENT}::HelperChild"})
        self.assertEqual(result["candidates"], [f"{SENT}::HelperGrouped"])
        self.assertNotIn(f"{SENT}::Nested", fake.turns[-1].goal)
        self.assertNotIn(f"{SENT}::HelperChild", fake.turns[-1].goal)

    def test_criterion_named_go_subtest_matches_utf8_byte_and_octal_escapes(self):
        escaped = (
            'package sent\n\nimport "testing"\n\n'
            'func TestThreadSent(t *testing.T) {\n'
            '\tt.Run("caf\\xc3\\xa9", func(t *testing.T) {})\n'
            '\tt.Run("\\303\\251", func(t *testing.T) {})\n'
            '\tt.Run("\\u00e9_uni", func(t *testing.T) {})\n'
            '\tt.Run("Other", func(t *testing.T) {})\n'
            '}\n'
        )
        fake, result, protected = self.run_go_retire(
            "Given UTF-8 subtest names, then escaped forms match"
            " (TestThreadSent/caf\u00e9, TestThreadSent/\u00e9,"
            " TestThreadSent/\u00e9_uni).",
            "verified by running go test",
            (Files("work", {SENT: escaped}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestThreadSent",
            f'{SENT}::caf\\xc3\\xa9',
            f'{SENT}::\\303\\251',
            f'{SENT}::\\u00e9_uni',
        })
        self.assertEqual(result["candidates"], [f"{SENT}::Other"])
        self.assertNotIn(f'{SENT}::caf\\xc3\\xa9', fake.turns[-1].goal)

    def test_reproduction_held_go_subtest_only_protects_under_held_path(self):
        old_path = "tests/old_thread_test.go"
        shared = (
            'package sent\n\nimport "testing"\n\n'
            'func helperOne(t *testing.T) { t.Helper() }\n'
            'func helperTwo(t *testing.T) { t.Helper() }\n'
            'func helperThree(t *testing.T) { t.Helper() }\n'
            'func helperFour(t *testing.T) { t.Helper() }\n'
            'func helperFive(t *testing.T) { t.Helper() }\n\n'
        )
        repro = (
            shared
            + 'func TestA(t *testing.T) {\n'
            '\tt.Run("Group", func(t *testing.T) {\n'
            '\t\thelperOne(t)\n'
            '\t})\n'
            '}\n'
        )
        fixed = (
            shared
            + 'func TestA(t *testing.T) {\n'
            '\tt.Run("Group", func(t *testing.T) {\n'
            '\t\thelperOne(t)\n'
            '\t\tt.Run("KeptLater", func(t *testing.T) {})\n'
            '\t})\n'
            '}\n\n'
            'func TestB(t *testing.T) {\n'
            '\tt.Run("Group", func(t *testing.T) {\n'
            '\t\tt.Run("DropLater", func(t *testing.T) {})\n'
            '\t})\n'
            '}\n'
        )
        _, result, protected = self.run_go_retire(
            "Given a held subtest path, then only its descendants stay protected.",
            "verified by running go test",
            (
                Files("reproduce", {old_path: repro}),
                Files("fix", {
                    "fixed.txt": "fixed\n",
                    old_path: None,
                    SENT: fixed,
                }),
            ),
            Idle("every candidate passes the gate"),
            reproduce=True,
            verify="test -f fixed.txt",
        )
        self.assertEqual(protected[f"{SENT}::TestA"],
                         "held at the reproduction commit")
        self.assertEqual(protected[f"{SENT}::Group"],
                         "held at the reproduction commit")
        self.assertIn(f"{SENT}::KeptLater", protected)
        self.assertEqual(result["candidates"], [
            f"{SENT}::DropLater", f"{SENT}::TestB"])

    def test_criterion_named_go_subtest_requires_rooted_edge_from_parent(self):
        unrooted = (
            'package sent\n\nimport "testing"\n\n'
            'func TestThreadSent(t *testing.T) {}\n\n'
            'func unusedHelper(t *testing.T) {\n'
            '\tt.Run("Default", func(t *testing.T) {})\n'
            '}\n\n'
            'func TestCalled(t *testing.T) {\n'
            '\tcalledHelper(t)\n'
            '}\n\n'
            'func calledHelper(t *testing.T) {\n'
            '\tt.Run("Connected", func(t *testing.T) {})\n'
            '}\n'
        )
        fake, result, protected = self.run_go_retire(
            "Given subtest criteria, then only rooted helpers match"
            " (TestThreadSent/Default, TestCalled/Connected).",
            "verified by running go test",
            (Files("work", {SENT: unrooted}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestCalled", f"{SENT}::Connected"})
        self.assertEqual(result["candidates"], [
            f"{SENT}::Default", f"{SENT}::TestThreadSent"])
        self.assertIn(f"{SENT}::Default", fake.turns[-1].goal)
        self.assertIn(f"{SENT}::TestThreadSent", fake.turns[-1].goal)

    def test_package_level_multi_var_callbacks_pair_each_initializer(self):
        pkg_vars = (
            GO_HDR
            + 'var mainCB, spareCB = runMain, runSpare\n'
            'func TestThreadSent(t *testing.T) { t.Run("Group", mainCB) }\n'
            + _leaf("runMain", "MainCase") + _leaf("runSpare", "SpareCase")
        )
        fake, result, protected = self.run_go_retire(
            "Given package callback vars, then only the used initializer is protected.",
            f"{SENT}::TestThreadSent covers Group/MainCase.",
            (Files("work", {SENT: pkg_vars}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestThreadSent", f"{SENT}::Group", f"{SENT}::MainCase"})
        self.assertEqual(result["candidates"], [f"{SENT}::SpareCase"])
        self.assertIn(f"{SENT}::SpareCase", fake.turns[-1].goal)

    def test_local_callback_overwrite_uses_binding_active_at_each_call_site(self):
        overwrite = (
            GO_HDR
            + 'func TestOverwrite(t *testing.T) {\n'
            '\tcb := runOld; cb = runNew; t.Run("Group", cb)\n}\n'
            'func TestSequenced(t *testing.T) {\n'
            '\tcb := runBefore; t.Run("First", cb)\n'
            '\tcb = runAfter; t.Run("Second", cb)\n}\n'
            + _leaf("runOld", "OldCase") + _leaf("runNew", "NewCase")
            + _leaf("runBefore", "BeforeCase") + _leaf("runAfter", "AfterCase")
        )
        _, result, protected = self.run_go_retire(
            "Given overwritten callbacks, then each call uses its active binding"
            " (TestSequenced/First/BeforeCase).",
            f"{SENT}::TestOverwrite covers Group/NewCase.",
            (Files("work", {SENT: overwrite}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestOverwrite", f"{SENT}::Group", f"{SENT}::NewCase",
            f"{SENT}::TestSequenced", f"{SENT}::First", f"{SENT}::BeforeCase",
        })
        self.assertEqual(result["candidates"], [
            f"{SENT}::AfterCase", f"{SENT}::OldCase", f"{SENT}::Second"])

    def test_local_callback_branch_joins_merge_possible_targets(self):
        branched = (
            GO_HDR
            + 'func TestBranch(t *testing.T) {\n'
            '\tcb := runBase\n'
            '\tif len(t.Name()) > 0 { cb = runBranch }\n'
            '\tt.Run("Join", cb)\n}\n'
            'func TestIfElse(t *testing.T) {\n'
            '\tcb := runDead\n'
            '\tif len(t.Name()) > 0 { cb = runThen } else { cb = runElse }\n'
            '\tt.Run("Both", cb)\n}\n'
            + _leaf("runBase", "BaseCase") + _leaf("runBranch", "BranchCase")
            + _leaf("runDead", "DeadCase") + _leaf("runThen", "ThenCase")
            + _leaf("runElse", "ElseCase")
        )
        _, result, protected = self.run_go_retire(
            "Given branched callbacks, then joins merge only reachable bindings.",
            f"{SENT}::TestBranch and {SENT}::TestIfElse cover reachable branches.",
            (Files("work", {SENT: branched}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestBranch", f"{SENT}::Join",
            f"{SENT}::BaseCase", f"{SENT}::BranchCase",
            f"{SENT}::TestIfElse", f"{SENT}::Both",
            f"{SENT}::ThenCase", f"{SENT}::ElseCase",
        })
        self.assertEqual(result["candidates"], [f"{SENT}::DeadCase"])

    def test_deep_acyclic_go_helper_chain_completes_without_recursion_error(self):
        depth = sys.getrecursionlimit() + 100
        helpers = [f'func h{i}(t *testing.T) {{ h{i + 1}(t) }}\n' for i in range(depth)]
        helpers.append(_leaf(f"h{depth}", "DeepLeaf"))
        deep = (
            GO_HDR
            + 'func TestThreadSent(t *testing.T) { h0(t) }\n'
            + "".join(helpers)
            + 'func TestUnrelated(t *testing.T) {}\n'
        )
        _, result, protected = self.run_go_retire(
            "Given a deep helper chain, then protection traversal completes.",
            f"{SENT}::TestThreadSent covers DeepLeaf.",
            (Files("work", {SENT: deep}), Idle("nothing to trim")),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestThreadSent", f"{SENT}::DeepLeaf"})
        self.assertEqual(result["candidates"], [f"{SENT}::TestUnrelated"])

    def test_unquoted_go_subtest_citation_protects_only_cited_subtest_not_sibling(self):
        siblings = (
            GO_HDR
            + 'func TestThreadSent(t *testing.T) {\n'
            '\tt.Run("Keep", func(t *testing.T) {\n'
            '\t\tt.Run("KeepChild", func(t *testing.T) {})\n\t})\n'
            '\tt.Run("Drop", func(t *testing.T) {})\n}\n'
        )
        fake, result, protected = self.run_go_retire(
            "Given an unquoted subtest citation, then siblings stay candidates.",
            f"{SENT}::TestThreadSent/Keep. covers the kept subtest.",
            (Files("work", {SENT: siblings}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestThreadSent", f"{SENT}::Keep", f"{SENT}::KeepChild"})
        self.assertEqual(result["candidates"], [f"{SENT}::Drop"])
        self.assertIn(f"{SENT}::Drop", fake.turns[-1].goal)
        self.assertNotIn(f"{SENT}::Keep", fake.turns[-1].goal)

    def test_type_switch_guard_propagates_arm_callback_bindings(self):
        type_switch = (
            GO_HDR
            + 'type box struct { ok bool }\n'
            'func TestTypeSwitch(t *testing.T) {\n'
            '\tvar x any = 1\n\tcb := runOld\n'
            '\tswitch v := x.(type) {\n'
            '\tcase int:\n\t\t_ = v\n\t\tcb = runInt\n'
            '\tdefault:\n\t\tcb = runOther\n\t}\n'
            '\tif b := box{ok: true}; b.ok { t.Run("Group", cb) }\n}\n'
            + _leaf("runOld", "OldCase") + _leaf("runInt", "IntCase")
            + _leaf("runOther", "OtherCase")
        )
        _, result, protected = self.run_go_retire(
            "Given a type switch, then arm assignments replace the prior callback.",
            f"{SENT}::TestTypeSwitch covers Group/IntCase and Group/OtherCase.",
            (Files("work", {SENT: type_switch}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestTypeSwitch", f"{SENT}::Group",
            f"{SENT}::IntCase", f"{SENT}::OtherCase",
        })
        self.assertEqual(result["candidates"], [f"{SENT}::OldCase"])

    def test_closure_callback_uses_bindings_active_at_each_invocation(self):
        closures = (
            GO_HDR
            + 'func TestReassigned(t *testing.T) {\n'
            '\tcb := runOld\n\tinvoke := func() { t.Run("Group", cb) }\n'
            '\tcb = runNew\n\tinvoke()\n}\n'
            'func TestMultiInvoke(t *testing.T) {\n'
            '\tcb := runFirst\n\tinvoke := func() { t.Run("Multi", cb) }\n'
            '\tinvoke()\n\tcb = runSecond\n\tinvoke()\n}\n'
            + _leaf("runOld", "OldCase") + _leaf("runNew", "NewCase")
            + _leaf("runFirst", "FirstCase") + _leaf("runSecond", "SecondCase")
        )
        _, result, protected = self.run_go_retire(
            "Given closures capturing callbacks, then invocation-time bindings apply"
            " (TestReassigned/Group/NewCase).",
            f"{SENT}::TestMultiInvoke covers Multi/FirstCase and Multi/SecondCase.",
            (Files("work", {SENT: closures}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestReassigned", f"{SENT}::Group", f"{SENT}::NewCase",
            f"{SENT}::TestMultiInvoke", f"{SENT}::Multi",
            f"{SENT}::FirstCase", f"{SENT}::SecondCase",
        })
        self.assertEqual(result["candidates"], [f"{SENT}::OldCase"])

    def test_blocking_select_does_not_preserve_pre_select_callback(self):
        selects = (
            'package sent\n\nimport "testing"\n\n'
            'func TestBlockingSelect(t *testing.T) {\n'
            '\tready := make(chan struct{})\n'
            '\tclose(ready)\n'
            '\tcb := runOld\n'
            '\tselect {\n'
            '\tcase <-ready:\n'
            '\t\tcb = runNew\n'
            '\t}\n'
            '\tt.Run("Group", cb)\n'
            '}\n\n'
            'func TestSelectDefault(t *testing.T) {\n'
            '\tready := make(chan struct{})\n'
            '\tif testing.Short() {\n'
            '\t\tclose(ready)\n'
            '\t}\n'
            '\tcb := runDefOld\n'
            '\tselect {\n'
            '\tcase <-ready:\n'
            '\t\tcb = runDefNew\n'
            '\tdefault:\n'
            '\t}\n'
            '\tt.Run("WithDefault", cb)\n'
            '}\n\n'
            'func runOld(t *testing.T) { t.Run("OldCase", func(t *testing.T) {}) }\n'
            'func runNew(t *testing.T) { t.Run("NewCase", func(t *testing.T) {}) }\n'
            'func runDefOld(t *testing.T) {\n'
            '\tt.Run("DefOldCase", func(t *testing.T) {})\n'
            '}\n'
            'func runDefNew(t *testing.T) {\n'
            '\tt.Run("DefNewCase", func(t *testing.T) {})\n'
            '}\n'
        )
        _, result, protected = self.run_go_retire(
            "Given select statements, then blocking select drops the pre-select"
            " binding while default preserves it.",
            f"{SENT}::TestBlockingSelect and {SENT}::TestSelectDefault cover both.",
            (Files("work", {SENT: selects}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestBlockingSelect", f"{SENT}::Group", f"{SENT}::NewCase",
            f"{SENT}::TestSelectDefault", f"{SENT}::WithDefault",
            f"{SENT}::DefOldCase", f"{SENT}::DefNewCase",
        })
        self.assertEqual(result["candidates"], [f"{SENT}::OldCase"])

    def test_held_literal_star_and_computed_parent_do_not_crash_protection(self):
        repro = (
            'package sent\n\nimport "testing"\n\n'
            'func TestA(t *testing.T) {\n'
            '\tlabel := "dyn"\n'
            '\tt.Run("*", func(t *testing.T) {\n'
            '\t\tt.Run("Group", func(t *testing.T) {})\n'
            '\t})\n'
            '\tt.Run(label, func(t *testing.T) {\n'
            '\t\tt.Run("Group", func(t *testing.T) {})\n'
            '\t})\n'
            '}\n'
        )
        fixed = (
            'package sent\n\nimport "testing"\n\n'
            'func TestA(t *testing.T) {\n'
            '\tlabel := "dyn"\n'
            '\tt.Run("*", func(t *testing.T) {\n'
            '\t\tt.Run("Group", func(t *testing.T) {\n'
            '\t\t\tt.Run("StarChild", func(t *testing.T) {})\n'
            '\t\t})\n'
            '\t})\n'
            '\tt.Run(label, func(t *testing.T) {\n'
            '\t\tt.Run("Group", func(t *testing.T) {\n'
            '\t\t\tt.Run("ComputedChild", func(t *testing.T) {})\n'
            '\t\t})\n'
            '\t})\n'
            '}\n\n'
            'func TestExtra(t *testing.T) {\n'
            '\tt.Run("ExtraCase", func(t *testing.T) {})\n'
            '}\n'
        )
        _, result, protected = self.run_go_retire(
            "Given held literal star and computed parents, then children stay"
            " protected without error.",
            "verified by running go test",
            (
                Files("reproduce", {SENT: repro}),
                Files("fix", {"fixed.txt": "fixed\n", SENT: fixed}),
            ),
            Idle("every candidate passes the gate"),
            reproduce=True,
            verify="test -f fixed.txt",
        )
        self.assertIn(f"{SENT}::StarChild", protected)
        self.assertIn(f"{SENT}::ComputedChild", protected)
        self.assertEqual(result["candidates"], [
            f"{SENT}::ExtraCase", f"{SENT}::TestExtra"])

    def test_callback_captured_t_keeps_enclosing_path_distinct_from_run_label(self):
        captured = (
            'package sent\n\nimport "testing"\n\n'
            'func TestWithParam(t *testing.T) {\n'
            '\tcb := func(inner *testing.T) {\n'
            '\t\tt.Run("OuterLeaf", func(t2 *testing.T) {})\n'
            '\t\tinner.Run("GroupLeaf", func(t3 *testing.T) {})\n'
            '\t}\n'
            '\tt.Run("Group", cb)\n'
            '}\n\n'
            'func TestNoParam(t *testing.T) {\n'
            '\tcb := func(_ *testing.T) {\n'
            '\t\tt.Run("BlankParamLeaf", func(t2 *testing.T) {})\n'
            '\t}\n'
            '\tt.Run("BlankGroup", cb)\n'
            '}\n'
        )
        _, result, protected = self.run_go_retire(
            "Given callbacks capturing outer t, then captured runs keep the"
            " enclosing path while parameter runs use the Run label"
            " (TestWithParam/OuterLeaf, TestWithParam/Group/GroupLeaf,"
            " TestNoParam/BlankParamLeaf).",
            "verified by running go test",
            (Files("work", {SENT: captured}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestWithParam", f"{SENT}::OuterLeaf",
            f"{SENT}::Group", f"{SENT}::GroupLeaf",
            f"{SENT}::TestNoParam", f"{SENT}::BlankParamLeaf",
        })
        self.assertEqual(result["candidates"], [f"{SENT}::BlankGroup"])

    def test_unused_function_argument_remains_candidate_while_invoked_args_protect(
        self,
    ):
        args_code = (
            GO_HDR
            + 'func TestThreadSent(t *testing.T) {\n'
            '\tignore(runUnused)\n'
            '\tignore(func(t *testing.T) {\n'
            '\t\tt.Run("UnusedLit", func(t *testing.T) {})\n\t})\n'
            '\trunDirect(t, runDirectUsed)\n'
            '\trunGrouped(t, runGroupedUsed)\n'
            '\tforward(t, runForwardedUsed, runForwardedUnused)\n}\n'
            'func ignore(fn func(*testing.T)) {}\n'
            'func runDirect(t *testing.T, fn func(*testing.T)) { fn(t) }\n'
            'func runGrouped(t *testing.T, fn func(*testing.T)) {\n'
            '\tt.Run("Group", fn)\n}\n'
            'func forward(t *testing.T, good, bad func(*testing.T)) {\n'
            '\trunDirect(t, good); _ = bad\n}\n'
            + _leaf("runUnused", "UnusedCase")
            + _leaf("runDirectUsed", "DirectCase")
            + _leaf("runGroupedUsed", "GroupedCase")
            + _leaf("runForwardedUsed", "ForwardedCase")
            + _leaf("runForwardedUnused", "ForwardedUnusedCase")
        )
        _, result, protected = self.run_go_retire(
            "Given helper function arguments, then only invoked callbacks are"
            " protected (TestThreadSent/Group/GroupedCase).",
            f"{SENT}::TestThreadSent covers DirectCase, Group/GroupedCase,"
            " and ForwardedCase.",
            (Files("work", {SENT: args_code}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestThreadSent", f"{SENT}::DirectCase",
            f"{SENT}::Group", f"{SENT}::GroupedCase", f"{SENT}::ForwardedCase",
        })
        self.assertEqual(result["candidates"], [
            f"{SENT}::ForwardedUnusedCase",
            f"{SENT}::UnusedCase", f"{SENT}::UnusedLit",
        ])

    def test_compact_slice_and_pointer_params_preserve_callback_position(self):
        compact = (
            GO_HDR
            + 'func TestCompact(t *testing.T) {\n'
            '\thelper(t, nil, nil, leaf)\n'
            '\thelperCompactT(t, nil, leafTwo)\n'
            '\thelperGrouped(t, nil, nil, leafThree)\n}\n'
            'func helper(t *testing.T, \u6570[]int, p*int,'
            ' cb func(*testing.T)) { cb(t) }\n'
            'func helperCompactT(t*testing.T, n[]int, cb func(*testing.T)) {\n'
            '\tt.Run("Compact", cb)\n}\n'
            'func helperGrouped(t *testing.T, \u6570, \u5024 []int,'
            ' cb func(*testing.T)) { cb(t) }\n'
            + _leaf("leaf", "LeafCase") + _leaf("leafTwo", "TwoCase")
            + _leaf("leafThree", "ThreeCase") + _leaf("unused", "ExtraCase")
        )
        _, result, protected = self.run_go_retire(
            "Given compact and Unicode parameter declarations, then callback"
            " slots stay aligned (TestCompact/LeafCase,"
            " TestCompact/Compact/TwoCase, TestCompact/ThreeCase).",
            "verified by running go test",
            (Files("work", {SENT: compact}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestCompact", f"{SENT}::LeafCase",
            f"{SENT}::Compact", f"{SENT}::TwoCase", f"{SENT}::ThreeCase",
        })
        self.assertEqual(result["candidates"], [f"{SENT}::ExtraCase"])

    def test_closure_invocations_keep_distinct_captured_bindings(self):
        distinct = (
            GO_HDR
            + 'func TestA(t *testing.T) {\n'
            '\tnext := first\n'
            '\tcb := func(inner *testing.T) { next(inner) }\n'
            '\tt.Run("First", cb)\n'
            '\tt.Run("FirstAgain", cb)\n'
            '\tnext = second\n'
            '\tt.Run("Second", cb)\n}\n'
            + _leaf("first", "FirstCase") + _leaf("second", "SecondCase")
        )
        _, result, protected = self.run_go_retire(
            "Given one closure invoked across captured callback updates,"
            " then citing one subtest protects only its active binding"
            " (TestA/First).",
            "verified by running go test",
            (Files("work", {SENT: distinct}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestA", f"{SENT}::First", f"{SENT}::FirstCase",
        })
        self.assertEqual(result["candidates"], [
            f"{SENT}::FirstAgain", f"{SENT}::Second", f"{SENT}::SecondCase",
        ])

    def test_recursive_callback_factory_resolves_without_recursion_error(self):
        recursive = (
            GO_HDR
            + 'func wrap(n int, fn func(*testing.T)) func(*testing.T) {\n'
            '\tif n <= 0 { return fn }\n'
            '\treturn wrap(n-1, wrap(n-1, fn))\n}\n'
            'func TestWrap(t *testing.T) {\n'
            '\tt.Run("Zero", wrap(0, leafZero))\n'
            '\tt.Run("One", wrap(1, leafOne))\n}\n'
            + _leaf("leafZero", "ZeroCase") + _leaf("leafOne", "OneCase")
            + _leaf("unused", "UnusedCase")
        )
        _, result, protected = self.run_go_retire(
            "Given a recursive callback factory, then resolution terminates and"
            " protects returned leaves (TestWrap/Zero/ZeroCase,"
            " TestWrap/One/OneCase).",
            "verified by running go test",
            (Files("work", {SENT: recursive}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestWrap", f"{SENT}::Zero", f"{SENT}::ZeroCase",
            f"{SENT}::One", f"{SENT}::OneCase",
        })
        self.assertEqual(result["candidates"], [f"{SENT}::UnusedCase"])

    def test_instantiated_generic_callback_value_protects_subtest(self):
        generic = (
            GO_HDR
            + 'func TestGeneric(t *testing.T) {\n'
            '\tt.Run("Group", leaf[int])\n\tdirect[string](t)\n}\n'
            'func leaf[T any](t *testing.T) {\n'
            '\tt.Run("Leaf", func(t *testing.T) {})\n}\n'
            'func direct[T any](t *testing.T) {\n'
            '\tt.Run("DirectLeaf", func(t *testing.T) {})\n}\n'
            'func unused[T any](t *testing.T) {\n'
            '\tt.Run("UnusedLeaf", func(t *testing.T) {})\n}\n'
        )
        _, result, protected = self.run_go_retire(
            "Given generic callback values and calls, then instantiated targets"
            " protect their subtests (TestGeneric/Group/Leaf,"
            " TestGeneric/DirectLeaf).",
            "verified by running go test",
            (Files("work", {SENT: generic}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestGeneric", f"{SENT}::Group",
            f"{SENT}::Leaf", f"{SENT}::DirectLeaf",
        })
        self.assertEqual(result["candidates"], [f"{SENT}::UnusedLeaf"])

    def test_multi_t_helper_binds_each_formal_to_its_argument_path(self):
        multi_t = (
            GO_HDR
            + 'func TestForward(t *testing.T) {\n'
            '\tt.Run("Group", func(child *testing.T) { helper(t, child) })\n}\n'
            'func TestReversed(t *testing.T) {\n'
            '\tt.Run("RevGroup", func(child *testing.T) { helperRev(child, t) })\n}\n'
            'func helper(parent *testing . T, child *testing . T) {\n'
            '\tparent.Run("OnParent", func(t *testing.T) {})\n'
            '\tchild.Run("OnChild", func(t *testing.T) {})\n}\n'
            'func helperRev(first, second *testing . T) {\n'
            '\tfirst.Run("FirstSub", func(t *testing.T) {})\n'
            '\tsecond.Run("SecondSub", func(t *testing.T) {})\n}\n'
        )
        _, result, protected = self.run_go_retire(
            "Given helpers with multiple testing formals, then each subtest"
            " binds to its formal's argument path (TestForward/Group/OnChild,"
            " TestReversed/SecondSub).",
            "verified by running go test",
            (Files("work", {SENT: multi_t}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestForward", f"{SENT}::Group", f"{SENT}::OnChild",
            f"{SENT}::TestReversed", f"{SENT}::SecondSub",
        })
        self.assertEqual(result["candidates"], [
            f"{SENT}::FirstSub", f"{SENT}::OnParent", f"{SENT}::RevGroup",
        ])

    def test_factory_returned_closure_retains_bound_callback_argument(self):
        code = (
            GO_HDR
            + 'func bind(fn func(*testing.T)) func(*testing.T) {\n'
            '\treturn func(t *testing.T) { fn(t) }\n}\n'
            'func passthrough(fn func(*testing.T)) func(*testing.T) { return fn }\n'
            'func TestA(t *testing.T) {\n'
            '\tt.Run("Group", bind(leaf))\n'
            '\tt.Run("Direct", passthrough(directLeaf))\n}\n'
            + _leaf("leaf", "Leaf") + _leaf("directLeaf", "DirectLeaf")
            + _leaf("unused", "Extra")
        )
        _, result, protected = self.run_go_retire(
            "Given a factory returning a closure over its callback arg, then"
            " both wrapped and direct returns protect their subtests"
            " (TestA/Group/Leaf, TestA/Direct/DirectLeaf).",
            "verified by running go test",
            (Files("work", {SENT: code}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestA", f"{SENT}::Group", f"{SENT}::Leaf",
            f"{SENT}::Direct", f"{SENT}::DirectLeaf",
        })
        self.assertEqual(result["candidates"], [f"{SENT}::Extra"])

    def test_deep_returned_callback_factory_chain_resolves_without_recursion_error(
        self,
    ):
        depth = sys.getrecursionlimit() + 100
        parts = [
            GO_HDR,
            'func TestChain(t *testing.T) { t.Run("Group", f0(leaf)) }\n',
        ]
        for i in range(depth):
            parts.append(
                f'func f{i}(fn func(*testing.T)) func(*testing.T) {{\n'
                f'\treturn f{i + 1}(fn)\n}}\n'
            )
        parts.append(
            f'func f{depth}(fn func(*testing.T)) func(*testing.T) {{ return fn }}\n'
            + _leaf("leaf", "Leaf") + _leaf("extra", "Extra")
        )
        _, result, protected = self.run_go_retire(
            "Given a deep factory return chain, then resolution completes"
            " without RecursionError (TestChain/Group/Leaf).",
            "verified by running go test",
            (Files("work", {SENT: "".join(parts)}), Idle("nothing to trim")),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestChain", f"{SENT}::Group", f"{SENT}::Leaf",
        })
        self.assertEqual(result["candidates"], [f"{SENT}::Extra"])

    def test_recursive_helper_swapping_receivers_protects_nested_subtest(self):
        code = (
            GO_HDR
            + 'func TestA(t *testing.T) {\n'
            '\tt.Run("Group", func(child *testing.T) { walk(1, t, child) })\n'
            '\tdive(t)\n}\n'
            'func walk(n int, a, b *testing.T) {\n'
            '\ta.Run("Leaf", func(t *testing.T) {})\n'
            '\tif n > 0 { walk(n-1, b, a) }\n}\n'
            'func dive(t *testing.T) {\n'
            '\tt.Run("Step", func(c *testing.T) { dive(c) })\n}\n'
        )
        _, result, protected = self.run_go_retire(
            "Given a recursive helper swapping testing receivers, then the"
            " swapped child path is protected while path-extending recursion"
            " terminates (TestA/Group/Leaf).",
            "verified by running go test",
            (Files("work", {SENT: code}),),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestA", f"{SENT}::Group", f"{SENT}::Leaf",
        })
        self.assertEqual(result["candidates"], [f"{SENT}::Step"])

    def test_closure_invocations_past_variant_limit_do_not_reuse_first_binding(
        self,
    ):
        count = 65
        body = [
            GO_HDR,
            'func TestA(t *testing.T) {\n'
            '\tnext := f0\n'
            '\tcb := func(inner *testing.T) { next(inner) }\n'
            '\tt.Run("G0", cb)\n\tt.Run("G0Again", cb)\n',
        ]
        for i in range(1, count):
            body.append(f'\tnext = f{i}\n\tt.Run("G{i}", cb)\n')
        body.append('}\n\n')
        for i in range(count):
            body.append(_leaf(f"f{i}", f"Leaf{i}"))
        _, result, protected = self.run_go_retire(
            "Given more than 64 distinct closure bindings, then the 65th group"
            " protects only its own leaf and does not inherit the first"
            " (TestA/G64).",
            "verified by running go test",
            (Files("work", {SENT: "".join(body)}), Idle("nothing to trim")),
            Idle("every candidate passes the gate"),
        )
        self.assertEqual(set(protected), {
            f"{SENT}::TestA", f"{SENT}::G64", f"{SENT}::Leaf64",
        })
        self.assertIn(f"{SENT}::Leaf0", result["candidates"])
        self.assertIn(f"{SENT}::G0", result["candidates"])
        self.assertIn(f"{SENT}::G0Again", result["candidates"])

    def test_iife_keeps_callback_bindings_and_ignores_unused_args(self):
        code = (
            GO_HDR
            + 'func TestThreadSent(t *testing.T) {\n'
            '\tfunc(cb func(*testing.T)) { cb(t) }(leaf)\n'
            '\tfunc(cb func(*testing.T)) {\n'
            '\t\tt.Run("In", func(t *testing.T) {})\n\t}(unused)\n'
            '\tt.Run("G", func(f, _ func(*testing.T)) func(*testing.T) {\n'
            '\t\treturn f\n\t}(fac, unused))\n}\n'
            + _leaf("leaf", "Default") + _leaf("fac", "Fac")
            + _leaf("unused", "Extra")
        )
        _, result, protected = self.run_go_retire(
            "Given an IIFE with callbacks, invoked ones stay protected.",
            f"verified by {SENT}::TestThreadSent",
            (Files("work", {SENT: code}),), Idle("keep all"),
        )
        want = {f"{SENT}::{n}" for n in (
            "TestThreadSent", "Default", "In", "G", "Fac")}
        self.assertEqual(set(protected), want)
        self.assertEqual(result["candidates"], [f"{SENT}::Extra"])

    def test_standalone_cited_go_subtest_protects_nested_descendants(self):
        code = (
            GO_HDR
            + 'func TestThreadSent(t *testing.T) {\n'
            '\tt.Run("Group", func(t *testing.T) {\n'
            '\t\tt.Run("Default", func(t *testing.T) {\n'
            '\t\t\tt.Run("Deep", func(t *testing.T) {})\n'
            '\t\t})\n'
            '\t})\n'
            '\tt.Run("Other", func(t *testing.T) {})\n}\n'
            + _leaf("TestOther", "Unrelated")
        )
        fake, result, protected = self.run_go_retire(
            "Given a standalone cited Go subtest, nested descendants hold.",
            f'{SENT}::"Group" covers Default and Deep.',
            (Files("work", {SENT: code}),), Idle("keep all"),
        )
        want = {f"{SENT}::{n}" for n in (
            "TestThreadSent", "Group", "Default", "Deep")}
        self.assertEqual(set(protected), want)
        self.assertEqual(result["candidates"], [
            f"{SENT}::Other", f"{SENT}::TestOther", f"{SENT}::Unrelated"])
        self.assertNotIn(f"{SENT}::Default", fake.turns[-1].goal)

    def test_disambiguated_go_subtest_names_protect_repeated_and_reject_invalid(self):
        code = (
            GO_HDR
            + 'func TestThreadSent(t *testing.T) {\n'
            '\tt.Run("Default", func(t *testing.T) {})\n'
            '\tt.Run("Default", func(t *testing.T) {})\n'
            '\tt.Run("Group", func(t *testing.T) {\n'
            '\t\tt.Run("First", func(t *testing.T) {})\n\t})\n'
            '\tt.Run("Group", func(t *testing.T) {\n'
            '\t\tt.Run("Nested", func(t *testing.T) {})\n\t})\n'
            '\tt.Run("Bad", func(t *testing.T) {})\n'
            '\tt.Run("Other", func(t *testing.T) {})\n}\n'
        )
        _, result, protected = self.run_go_retire(
            "Given disambiguated Go names, valid suffixes match and invalid"
            " ones do not (TestThreadSent/Default#01,"
            " TestThreadSent/Group#01/Nested, TestThreadSent/Bad#00,"
            " TestThreadSent/Bad#1, TestThreadSent/Bad#001,"
            " TestThreadSent#01/Bad).",
            "verified by running go test",
            (Files("work", {SENT: code}),), Idle("keep all"),
        )
        want = {f"{SENT}::{n}" for n in (
            "TestThreadSent", "Default", "Group", "Nested")}
        self.assertEqual(set(protected), want)
        self.assertEqual(result["candidates"], [
            f"{SENT}::Bad", f"{SENT}::First", f"{SENT}::Other"])

    def test_invoked_closure_callback_assignments_protect_rebound_subtest(self):
        code = (
            GO_HDR
            + 'func TestThreadSent(t *testing.T) {\n'
            '\tcb := first\n'
            '\tset := func() { cb = second }\n'
            '\tset()\n'
            '\tshadow := func() { cb := unused; _ = cb }\n'
            '\tshadow()\n'
            '\tt.Run("Group", cb)\n'
            '\tcb2 := unused\n'
            '\tassign := func(fn func(*testing.T)) { cb2 = fn }\n'
            '\tassign(third)\n'
            '\tt.Run("Param", cb2)\n'
            '\tvar cb3 func(*testing.T)\n'
            '\tmakeAnon := func() {\n'
            '\t\tcb3 = func(t *testing.T) { t.Run("Anon", func(t *testing.T) {}) }\n'
            '\t}\n'
            '\tmakeAnon()\n'
            '\tt.Run("Dyn", cb3)\n}\n'
            + _leaf("first", "First") + _leaf("second", "Default")
            + _leaf("third", "Third") + _leaf("unused", "Unused")
        )
        _, result, protected = self.run_go_retire(
            "Given closure calls reassigning callbacks, rebound subtests hold.",
            f"{SENT}::TestThreadSent covers Default, Third, and Anon.",
            (Files("work", {SENT: code}),), Idle("keep all"),
        )
        want = {f"{SENT}::{n}" for n in (
            "TestThreadSent", "Group", "Default",
            "Param", "Third", "Dyn", "Anon")}
        self.assertEqual(set(protected), want)
        self.assertEqual(result["candidates"], [f"{SENT}::First", f"{SENT}::Unused"])

    def test_unquoted_go_subtest_citation_with_trailing_bang_is_witnessed_and_protected(
        self,
    ):
        code = (
            GO_HDR
            + 'func TestThreadSent(t *testing.T) {\n'
            '\tt.Run("Default!", func(t *testing.T) {\n'
            '\t\tt.Run("Child", func(t *testing.T) {})\n\t})\n'
            '\tt.Run("Default", func(t *testing.T) {})\n'
            '\tt.Run("Other", func(t *testing.T) {})\n}\n'
        )
        fake, result, protected = self.run_go_retire(
            "Given a Go subtest ending in !, unquoted review citation stays witnessed.",
            f"{SENT}::TestThreadSent/Default! covers the punctuated subtest.",
            (Files("work", {SENT: code}),), Idle("keep all"),
        )
        self.assertEqual(fake.roles, ["implement", "review", "implement"])
        want = {f"{SENT}::{n}" for n in ("TestThreadSent", "Default!", "Child")}
        self.assertEqual(set(protected), want)
        self.assertEqual(result["candidates"], [f"{SENT}::Default", f"{SENT}::Other"])
        self.assertNotIn(f"{SENT}::Default!", fake.turns[-1].goal)


if __name__ == "__main__":
    unittest.main()
