"""Tests for ticket_template: parse + validate ticketTemplate.md tickets.

Run: python3 -m unittest discover tests -v
"""
import io
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import holophyte.board.projection  # noqa: E402 - after the sys.path insert above
import holophyte.config.project  # noqa: E402
import holophyte.loop.claim  # noqa: E402
import store
import store.read
import store.tickets
from holophyte.tickets import ticket_template as tt  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent

FILLED = """\
# Add export endpoint

## Summary

Add a CSV export endpoint for the orders list.

## What / Why / How

**What:** GET /orders.csv streams the current user's orders as CSV.

**Why:** Ops needs orders in spreadsheets without database access.

**How:** Reuse the orders query service and stream via the csv module.

## In scope

- CSV serialization of the orders list

## Out of scope

- Excel-specific formatting

## Acceptance criteria

- [ ] Given 3 orders, when GET /orders.csv, then 4 lines including header.
- [ ] Given no orders, when GET /orders.csv, then only the header row.

## Verify command(s)

```
.venv/bin/python -m unittest test_orders_export
```

## Implementation notes

- Endpoint lives beside the other order routes.

## Estimate & dependencies

Estimate: 30 min · Depends on: none

## Open questions

- None
"""

BLOCKQUOTE = """\
> Machine-checkable dependencies are Linear **blocks** relations — the loop
> enforces only those. Anything outside Linear (DNS, human review, hardware)
> gates via triage: the ticket stays in Backlog until resolved, then moves to
> Todo. Keep this line in sync with the relations for human readers.
"""

FILLED_WITH_BLOCKQUOTE = FILLED.replace(
    "Estimate: 30 min · Depends on: none\n",
    "Estimate: 30 min · Depends on: none\n\n" + BLOCKQUOTE)

CONTRACTS = """\
## Contract checks

```
config/tunnel.yml: 8622
```

"""

FILLED_WITH_CONTRACTS = FILLED.replace("## Implementation notes",
                                       CONTRACTS + "## Implementation notes")

# What Linear stores after normalizing an authored body: the bold run swallows
# the space after the colon, and "- " list markers come back as "* ".
LINEAR_NORMALIZED = (FILLED.replace("**What:**", "**What: **")
                           .replace("**Why:**", "**Why: **")
                           .replace("**How:**", "**How: **")
                           .replace("- None", "* None"))


# The same body with the What/Why/How keys authored without bold.
PLAIN_KEYS = (FILLED.replace("**What:**", "What:")
                    .replace("**Why:**", "Why:")
                    .replace("**How:**", "How:"))


class BoldOptionalKeyTests(unittest.TestCase):
    """`What:`, `**What:**` and `**What: **` are one key: the bold run is
    how Linear serialises the line, not part of the contract."""

    def test_three_key_forms_parse_and_validate_the_same(self):
        expected = tt.parse(FILLED)
        self.assertEqual(tt.validate(expected), [])
        for name, body in (("plain", PLAIN_KEYS),
                           ("linear", LINEAR_NORMALIZED)):
            with self.subTest(form=name):
                t = tt.parse(body)
                self.assertEqual((t.what, t.why, t.how),
                                 (expected.what, expected.why, expected.how))
                self.assertEqual(tt.validate(t), tt.validate(expected))


class ParseTests(unittest.TestCase):
    def setUp(self):
        self.t = tt.parse(FILLED)

    def test_sections_in_template_order(self):
        self.assertEqual(self.t.order, tt.SECTION_ORDER)

    def test_what_why_how(self):
        self.assertEqual(self.t.what,
                         "GET /orders.csv streams the current user's orders as CSV.")
        self.assertIn("spreadsheets", self.t.why)
        self.assertIn("csv module", self.t.how)

    def test_scope_bullets(self):
        self.assertEqual(self.t.in_scope,
                         ["CSV serialization of the orders list"])
        self.assertEqual(self.t.out_of_scope, ["Excel-specific formatting"])

    def test_acceptance_criteria(self):
        self.assertEqual(len(self.t.acceptance), 2)
        self.assertTrue(self.t.acceptance[0].startswith("Given 3 orders"))

    def test_verify_commands_from_fence(self):
        self.assertEqual(self.t.verify_commands,
                         [".venv/bin/python -m unittest test_orders_export"])

    def test_estimate_and_dependencies(self):
        self.assertEqual(self.t.estimate_min, 30)
        self.assertEqual(self.t.depends_on, [])

    def test_depends_on_ids_split(self):
        t = tt.parse(FILLED.replace(
            "Depends on: none", "Depends on: KO-1, KO-23"))
        self.assertEqual(t.depends_on, ["KO-1", "KO-23"])

    def test_estimate_line_ignores_trailing_blockquote(self):
        t = tt.parse(FILLED_WITH_BLOCKQUOTE)
        self.assertEqual(t.estimate_min, 30)
        self.assertEqual(t.depends_on, [])

    def test_depends_on_ids_split_with_blockquote(self):
        t = tt.parse(FILLED_WITH_BLOCKQUOTE.replace(
            "Depends on: none", "Depends on: KO-1, KO-23"))
        self.assertEqual(t.depends_on, ["KO-1", "KO-23"])


class ValidateTests(unittest.TestCase):
    def assert_problems_contain(self, text, fragment):
        problems = tt.validate(tt.parse(text))
        self.assertTrue(any(fragment in p for p in problems),
                        f"{fragment!r} not in {problems}")

    def test_filled_ticket_with_blockquote_is_valid(self):
        self.assertEqual(tt.validate(tt.parse(FILLED_WITH_BLOCKQUOTE)), [])

    def test_blank_lines_at_the_end_keep_a_ticket_valid(self):
        self.assertEqual(tt.validate(tt.parse(FILLED + "\n\n")), [])

    def test_label_with_its_text_below_is_not_missing(self):
        for label in ("What", "Why", "How"):
            for text in ("```sh\nholo notes\n```", "Read the notes.",
                         '```html title="Find <!-- notes -->"\n<li>\n```'):
                with self.subTest(label=label, text=text):
                    t = tt.parse(FILLED.replace(f"**{label}:** ",
                                                f"**{label}:**\n\n{text}\n\n"))
                    self.assertEqual(getattr(t, label.lower()),
                                     text.splitlines()[0].split(" title")[0])
                    self.assertEqual(tt.validate(t), [])

    def test_code_block_holding_headings_or_labels_keeps_the_ticket_valid(self):
        for fence in ("```", "~~~"):
            block = (f"{fence}sh\n# a comment\n## list the notes\n"
                     f"## In scope\n## Mock-up\n**UI change:** minor\n"
                     f"What: an example\n{fence}")
            for label in ("What", "Why", "How"):
                for gap in (" ", "\n\n"):
                    with self.subTest(fence=fence, label=label, gap=gap):
                        t = tt.parse(FILLED.replace(
                            f"**{label}:** ", f"**{label}:**{gap}{block}\n\n"))
                        self.assertEqual(getattr(t, label.lower()),
                                         f"{fence}sh")
                        self.assertIsNone(t.ui_change)
                        self.assertEqual(tt.validate(t), [])

    def test_field_lines_in_a_block_are_not_beside_the_header(self):
        estimate = "## Estimate & dependencies\n\nEstimate: 30 min · Depends on: none\n"
        body = '+++\nui_change = "none"\nestimate = 30\n+++\n' + FILLED.replace(
            estimate, "")
        for fence in ("```", "~~~"):
            for gap in (" ", "\n\n"):
                with self.subTest(fence=fence, gap=gap):
                    text = body.replace(
                        "**How:** ", f"**How:**{gap}{fence}md\n"
                        f"**UI change:** minor\n**Blast radius:** high\n{fence}\n")
                    self.assertEqual(tt.validate(tt.parse(text)), [])
                    self.assert_problems_contain(
                        text.replace("\n## In scope\n",
                                     "\n**UI change:** minor\n\n## In scope\n"),
                        "'**UI change:**' line beside a header")

    def test_unclosed_code_block_keeps_the_sections_after_it(self):
        for label in ("What", "How"):
            for gap in (" ", "\n\n"):
                with self.subTest(label=label, gap=gap):
                    t = tt.parse(FILLED.replace(f"**{label}:** ",
                                                f"**{label}:**{gap}```sh\n"))
                    self.assertEqual(tt.validate(t), [])
                    self.assertEqual(t.order, tt.parse(FILLED).order)

    def test_stray_fence_keeps_the_risk_fields_and_reproduce(self):
        t = tt.parse(FILLED.replace("**How:** ", "```\n**How:** ").replace(
            "## In scope", "**Blast radius:** high\n\n"
            "## Reproduce\n\n```\nholo run\n```\n\n## In scope"))
        self.assertEqual((t.blast_radius, t.reproduce),
                         ("high", "```\nholo run\n```"))

    def test_code_blocks_leave_the_sections_around_them_in_place(self):
        verify = ".venv/bin/python -m unittest test_orders_export"
        comment = (FILLED.replace("**How:** ", "**How:**\n\n```\n<!-- \n```\n")
                   .replace(verify, "grep -q -- '-->' orders.md"))
        listed = FILLED.replace(
            "## In scope", "- ```sh\n  holo notes\n  ```\n\n"
            "```\n## In scope\n```\n\n"
            "## Reproduce\n\n```\nholo run\n```\n\n## In scope")
        later = FILLED.replace("## Estimate", "```sh\n\n## Estimate").replace(
            "## Open questions", "```\n\n## Open questions")
        order = tt.parse(FILLED).order
        for text, expected in (
                (comment, order), (later, order),
                (listed, [*order[:2], "Reproduce", *order[2:]])):
            with self.subTest(text=text):
                t = tt.parse(text)
                self.assertEqual(t.order, expected)
                self.assertEqual(tt.validate(t), [])

    def test_fence_opened_after_text_keeps_the_risk_fields_after_it(self):
        t = tt.parse(FILLED.replace(
            "## In scope", "Run this: ```sh\nholo run\n```\n\n"
            "**UI change:** none\n\n**Blast radius:** high\n\n"
            "```\nexample\n```\n\n## In scope"))
        self.assertEqual((t.ui_change, t.blast_radius), ("none", "high"))

    def test_comment_marks_in_two_blocks_leave_the_label_between_them(self):
        t = tt.parse(FILLED.replace("**What:** ", "**What:**\n```\n<!--\n```\n")
                     .replace("**How:** ", "**How:**\n```\n-->\n```\n"))
        self.assertEqual((t.what, t.how), ("```", "```"))

    def test_comment_marks_shown_in_prose_leave_the_labels_between_them(self):
        t = tt.parse(FILLED.replace("**What:** ", "**What:** Escape `<!--`. ")
                     .replace("**How:** ", "**How:** Close with `-->`. "))
        self.assertEqual(tt.validate(t), [])
        self.assertTrue(t.why.startswith("Ops needs orders"))

    def test_text_around_a_comment_reads_as_it_does_without_the_block_rules(self):
        for line in ("<!-- 1 < 2 -->## Example", "##<!-- 1 < 2 --> Example",
                     "<!-- 1 < 2 --># Example", "<!--\n1 < 2\n-->## Example"):
            with self.subTest(line=line):
                t = tt.parse(FILLED.replace("\n## What", f"\n{line}\n\n## What"))
                self.assertEqual(tt.validate(t), [])
                self.assertEqual(t.order, tt.parse(FILLED).order)

    def test_only_the_opening_character_closes_a_code_block(self):
        for fence, other in (("~~~", "```"), ("```", "~~~")):
            with self.subTest(fence=fence):
                block = (f"{fence}markdown\n{fence}{other}\n## Example\n"
                         f"**How:** Example.\n{fence}{fence[0]}")
                text = FILLED.replace("**What:** ", f"**What:**\n\n{block}\n\n")
                self.assertEqual(tt.validate(tt.parse(text)), [])
                self.assertTrue(tt.parse(text).how.startswith("Reuse the orders"))

    def test_sample_label_in_a_closed_block_does_not_fill_a_missing_how(self):
        how = next(line for line in FILLED.splitlines()
                   if line.startswith("**How:**"))
        for block in ("```md\n**How:** Example instruction.\n```",
                      "````md\n**How:** Example.\n```sh\nls\n```\n````"):
            with self.subTest(block=block):
                self.assert_problems_contain(
                    FILLED.replace(how, "").replace(
                        "**What:** ", f"**What:**\n\n{block}\n\n"),
                    "'**How:**' line missing")

    def test_fence_marks_shown_in_prose_keep_reproduce(self):
        for mark, block in (("~~~", "~~~\nholo run\n~~~"),
                            ("```", "```sh\nholo run\n```"),
                            ("```", "```\nholo run\n```")):
            for end in (".", ""):
                with self.subTest(mark=mark, block=block, end=end):
                    t = tt.parse(FILLED.replace(
                        "## In scope", f"Show the delimiter {mark}{end}\n\n"
                        f"## Reproduce\n\n{block}\n\n## In scope"))
                    self.assertEqual(t.reproduce, block)
                    self.assertEqual(tt.validate(t), [])

    def test_label_with_nothing_before_the_next_label_or_section_is_missing(self):
        for label in ("What", "Why", "How"):
            line = next(line for line in FILLED.splitlines()
                        if line.startswith(f"**{label}:**"))
            for empty in ("**%s:**", "**%s:**\n\n<!-- the text\ngoes here -->",
                          "**%s:**\n\n<!-- such as\n**%s:** An example.\n-->",
                          "**%s:**\n\n<!-- such as\n\n## Reproduce\n\nRun it.\n-->"):
                with self.subTest(label=label, empty=empty):
                    self.assert_problems_contain(
                        FILLED.replace(line, empty.replace("%s", label)),
                        f"'**{label}:**' line missing")

    def test_empty_what_is_missing_when_a_how_block_shows_a_what_line(self):
        what = next(line for line in FILLED.splitlines()
                    if line.startswith("**What:**"))
        text = FILLED.replace(what, "**What:**").replace(
            "**How:** ", "**How:** ```\n**UI change:** minor\nWhat:\n"
            "Print the configuration.\n```\n")
        self.assert_problems_contain(text, "'**What:**' line missing")

    def test_why_is_optional(self):
        why = next(line for line in FILLED.splitlines()
                   if line.startswith("**Why:**"))
        self.assertEqual(tt.validate(tt.parse(FILLED.replace(why, ""))), [])
        self.assertEqual(tt.blocking(tt.validate(tt.parse(
            FILLED.replace(why, "**Why:** ")))), [])

    def test_ticket_with_contract_checks_is_valid(self):
        self.assertEqual(tt.validate(tt.parse(FILLED_WITH_CONTRACTS)), [])

    def test_absolute_contract_path_rejected(self):
        for bad in ("/etc/tunnel.yml: 8622", "../outside/tunnel.yml: 8622"):
            self.assert_problems_contain(
                FILLED_WITH_CONTRACTS.replace("config/tunnel.yml: 8622", bad),
                "contract check path must")

    def test_contract_check_without_a_literal_rejected(self):
        self.assert_problems_contain(
            FILLED_WITH_CONTRACTS.replace("config/tunnel.yml: 8622",
                                          "config/tunnel.yml:"),
            "empty expected literal")

    def test_contract_checks_section_with_an_empty_fence_rejected(self):
        self.assert_problems_contain(
            FILLED_WITH_CONTRACTS.replace("config/tunnel.yml: 8622\n", ""),
            "no 'relative/path: expected literal' declarations")

    def test_reproduce_section_is_optional_but_never_empty(self):
        section = ("## Reproduce\n\n1. Open /orders.csv with two orders.\n\n"
                   "Seen on: the preview deployment at commit abc1234.\n\n")
        filled = FILLED.replace("## In scope", section + "## In scope")
        self.assertEqual(tt.validate(tt.parse(filled)), [])
        self.assertEqual(tt.validate(tt.parse(FILLED)), [])
        empty = FILLED.replace("## In scope", "## Reproduce\n\n## In scope")
        self.assertTrue(any("Reproduce" in problem for problem in
                            tt.validate(tt.parse(empty))))

    def test_linear_normalized_body_still_needs_its_fields(self):
        self.assert_problems_contain(
            LINEAR_NORMALIZED.replace(
                "**What: ** GET /orders.csv streams the current user's "
                "orders as CSV.\n", ""),
            "'**What:**' line missing")

    def test_linear_normalized_open_questions_still_must_be_none(self):
        self.assert_problems_contain(
            LINEAR_NORMALIZED.replace("* None", "* Which CSV dialect?"),
            "'- None'")

    def test_a_what_line_without_its_colon_is_still_rejected(self):
        self.assert_problems_contain(
            FILLED.replace("**What:** GET", "What GET"),
            "'**What:**' line missing")

    def test_missing_section(self):
        self.assert_problems_contain(
            FILLED.replace("## Out of scope\n\n- Excel-specific formatting\n", ""),
            "missing section '## Out of scope'")

    def test_duplicate_section(self):
        self.assert_problems_contain(
            FILLED + "\n## Summary\n\ntwice\n",
            "duplicate section '## Summary'")

    def test_unknown_section(self):
        self.assert_problems_contain(FILLED + "\n## Bonus\n\nx\n",
                                     "unknown section '## Bonus'")

    def test_no_acceptance_criteria(self):
        self.assert_problems_contain(
            FILLED.replace("- [ ] Given 3 orders", "- Given 3 orders")
                  .replace("- [ ] Given no orders", "- Given no orders"),
            "no '- [ ]")

    def test_all_criteria_checked_off(self):
        self.assert_problems_contain(
            FILLED.replace("- [ ] Given", "- [x] Given"),
            "already checked off")

    def test_empty_verify_fence(self):
        self.assert_problems_contain(
            FILLED.replace(".venv/bin/python -m unittest test_orders_export\n", ""),
            "no runnable command lines")

    def test_absolute_path_in_verify_command(self):
        for bad in ("pytest /srv/repo/tests",
                    "cd ~/other && pytest",
                    "git -C C:\\repo status"):
            self.assert_problems_contain(
                FILLED.replace(".venv/bin/python -m unittest test_orders_export", bad),
                "non-relative path")

    def test_relative_flag_argument_is_not_flagged(self):
        text = FILLED.replace(".venv/bin/python -m unittest test_orders_export",
                              "ruff check . && .venv/bin/python -m pytest tests/ -q")
        self.assertEqual(tt.validate(tt.parse(text)), [])

    def test_bad_estimate_line(self):
        self.assert_problems_contain(
            FILLED.replace("Estimate: 30 min · Depends on: none",
                           "Estimate: half a day"),
            "'Estimate & dependencies' must read")

    def test_orchestration_line_outside_the_modes_is_named(self):
        self.assert_problems_contain(
            FILLED.replace("Depends on: none\n",
                           "Depends on: none\nOrchestration: sometimes\n"),
            "'Orchestration: sometimes'")

    def test_orchestration_line_with_a_mode_or_absent_is_valid(self):
        with_mode = FILLED.replace(
            "Depends on: none\n", "Depends on: none\nOrchestration: subagents\n")
        self.assertEqual(tt.validate(tt.parse(with_mode)), [])
        self.assertEqual(tt.validate(tt.parse(FILLED)), [])

    def test_implementer_line_naming_two_words_is_named(self):
        self.assert_problems_contain(
            FILLED.replace("Depends on: none\n",
                           "Depends on: none\nImplementer: sonnet haiku\n"),
            "'Implementer: sonnet haiku'")

    def test_autolinked_file_name_is_not_a_placeholder(self):
        # Linear rewrites a bare "factory.py:1632" into this exact link.
        linked = FILLED.replace(
            "- Endpoint lives beside the other order routes.",
            "- Landmark: [factory.py:1632](<http://factory.py:1632>) "
            "in the loop.")
        self.assertEqual(tt.validate(tt.parse(linked)), [])

    def test_linked_depends_on_id_is_accepted(self):
        linked = FILLED.replace(
            "Depends on: none",
            "Depends on: [KO-182](https://linear.app/relos/issue/KO-182/x)")
        t = tt.parse(linked)
        self.assertEqual(t.depends_on, ["KO-182"])
        self.assertEqual(tt.validate(t), [])

    def test_genuine_angle_bracket_placeholder_still_fails(self):
        self.assert_problems_contain(
            FILLED.replace(
                "- Endpoint lives beside the other order routes.",
                "- [factory.py:1632](<http://factory.py:1632>) and "
                "<name the landmark here>"),
            "placeholder")

    def test_bad_dependency_id(self):
        self.assert_problems_contain(
            FILLED.replace("Depends on: none", "Depends on: fix auth"),
            "not a ticket ID")

    def test_open_questions_not_none(self):
        self.assert_problems_contain(
            FILLED.replace("- None", "- Which CSV dialect?"),
            "'- None'")

    def test_unfilled_placeholders_fail(self):
        problems = tt.validate(tt.parse(
            FILLED.replace("Add a CSV export endpoint for the orders list.",
                           "<Describe the outcome in one or two sentences.>")))
        self.assertTrue(any("placeholder" in p for p in problems), problems)
        self.assertTrue(any("{{" in p for p in tt.validate(tt.parse(
            FILLED.replace("Add export endpoint", "{{TITLE}}")))), problems)

    def test_missing_h1(self):
        problems = tt.validate(tt.parse(FILLED.replace("# Add export endpoint\n", "")))
        self.assertTrue(any("H1 title" in p for p in problems), problems)

    def test_extra_h1_rejected(self):
        problems = tt.validate(tt.parse(FILLED + "\n# Another doc\n"))
        self.assertTrue(any("extra H1" in p for p in problems), problems)


class TemplateFileTests(unittest.TestCase):
    """The real ticketTemplate.md must parse; unfilled, it must NOT validate."""

    def setUp(self):
        self.text = (ROOT / "holophyte/tickets/templates/ticketTemplate.md").read_text()
        self.t = tt.parse(self.text)

    def test_all_sections_recognized_in_order(self):
        header_held = ("Mock-up", "Evidence", "Estimate & dependencies")
        self.assertEqual(self.t.order,
                         [n for n in tt.TEMPLATE_ORDER if n not in header_held])

    def test_header_values_are_read(self):
        self.assertEqual(self.t.ui_change, "none")
        self.assertEqual(self.t.estimate_min, 30)
        self.assertEqual(self.t.depends_on, [])

    def test_rules_block_inside_fence_not_treated_as_commands(self):
        self.assertEqual(
            [c for c in self.t.verify_commands if c.startswith(("-", "Rules:"))],
            [])

    def test_unfilled_template_fails_validation_with_placeholders(self):
        problems = tt.validate(self.t)
        self.assertTrue(problems)
        self.assertTrue(any("placeholder" in p for p in problems), problems)
        self.assertEqual([p for p in problems if p.startswith("header")], [])

    def test_the_template_header_requests_no_implementer_profile(self):
        self.assertIsNone(self.t.implementer)


class CliTests(unittest.TestCase):
    def run_cli(self, *paths):
        return subprocess.run(
            [sys.executable, str(ROOT / "ticket_template.py"), *paths],
            capture_output=True, text=True)

    def test_valid_file_exits_zero(self):
        with tempfile.NamedTemporaryFile("w", suffix=".md") as f:
            f.write(FILLED)
            f.flush()
            r = self.run_cli(f.name)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("OK", r.stdout)

    def test_invalid_file_exits_nonzero_and_lists_problems(self):
        with tempfile.NamedTemporaryFile("w", suffix=".md") as f:
            f.write(FILLED.replace("## Summary", "## Summaries"))
            f.flush()
            r = self.run_cli(f.name)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("INVALID", r.stdout)
        self.assertIn("missing section", r.stdout)

    def test_real_template_file_exits_nonzero(self):
        r = self.run_cli(str(ROOT / "holophyte/tickets/templates/ticketTemplate.md"))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("INVALID", r.stdout)
        self.assertIn("unfilled template placeholder in title", r.stdout)

    def test_no_args_usage_exit_two(self):
        r = self.run_cli()
        self.assertEqual(r.returncode, 2)
        self.assertIn("usage: python3 ticket_template.py [--repo PATH] TICKET.md "
                      "[...]", r.stderr)
        self.assertEqual(r.stdout, "")

    def test_help_flags_print_usage_on_stdout_and_exit_zero(self):
        for flag in ("--help", "-h"):
            with self.subTest(flag=flag):
                r = self.run_cli(flag)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn(
                    "usage: python3 ticket_template.py [--repo PATH] TICKET.md "
                    "[...]",
                    r.stdout)
                self.assertEqual(r.stderr, "")


GITIGNORED_CRITERION = FILLED.replace(
    "- [ ] Given 3 orders, when GET /orders.csv, then 4 lines including header.",
    "- [ ] Given 3 orders, when exported, then `artifacts/report.html` lists "
    "them.")
# Criterion 1 is already checked off and names the ignored path; criterion 2
# is still open and reads as a post-merge witness. Both keep their document
# numbers.
MIXED_CHECKED_CRITERIA = FILLED.replace(
    "- [ ] Given 3 orders, when GET /orders.csv, then 4 lines including header.",
    "- [x] Given 3 orders, when exported, then `artifacts/report.html` lists "
    "them.").replace(
    "- [ ] Given no orders, when GET /orders.csv, then only the header row.",
    "- [ ] Given no orders, when checked after the merge, then only the "
    "header row.")
TRACKED_CRITERION = FILLED.replace(
    "- [ ] Given 3 orders, when GET /orders.csv, then 4 lines including header.",
    "- [ ] Given 3 orders, when `src/lotuspod/cli.py` runs, then 4 lines.")


class GitignoredPathTests(unittest.TestCase):
    """A path the target repository ignores can never be on the candidate
    branch the reviewer sees, so naming one in a witnessed field is a
    blocker -- but only when the repository is named."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        (self.repo / "test_orders_export.py").touch()
        (self.repo / "src/lotuspod").mkdir(parents=True)
        (self.repo / "src/lotuspod/cli.py").touch()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        (self.repo / ".gitignore").write_text("artifacts/*\n")
        self.ticket = Path(self.tmp.name) / "TICKET.md"

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, text, *args):
        self.ticket.write_text(text)
        return subprocess.run(
            [sys.executable, str(ROOT / "ticket_template.py"),
             str(self.ticket), *args],
            capture_output=True, text=True)

    def test_gitignored_criterion_path_is_a_blocker_with_repo(self):
        r = self.run_cli(GITIGNORED_CRITERION, "--repo", str(self.repo))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("INVALID", r.stdout)
        self.assertIn("gitignored path in Acceptance criteria #1: "
                      "artifacts/report.html", r.stdout)

    def test_checked_off_criteria_are_scanned_under_their_document_number(self):
        problems = tt.validate(tt.parse(MIXED_CHECKED_CRITERIA), repo=self.repo)
        self.assertIn("gitignored path in Acceptance criteria #1: "
                      "artifacts/report.html", problems)
        self.assertIn(
            f"{tt.ADVISORY_PREFIX}criterion 2 reads as an operator or "
            "post-merge witness; the reviewer can only witness the "
            "candidate branch", problems)

    def test_unignored_path_reports_no_path_problem(self):
        r = self.run_cli(TRACKED_CRITERION, "--repo", str(self.repo))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("gitignored path", r.stdout)

    def test_gitignored_verify_command_path_is_a_blocker(self):
        text = FILLED.replace(".venv/bin/python -m unittest test_orders_export",
                              ".venv/bin/python artifacts/check.py")
        problems = tt.validate(tt.parse(text), repo=self.repo)
        self.assertIn("gitignored path in verify command: artifacts/check.py",
                      problems)

    def test_dot_prefixed_gitignored_path_is_a_blocker(self):
        (self.repo / ".gitignore").write_text("artifacts/*\n.cache/*\n")
        text = FILLED.replace(
            "- [ ] Given 3 orders, when GET /orders.csv, "
            "then 4 lines including header.",
            "- [ ] Given 3 orders, when exported, then `.cache/report.html` "
            "lists them.")
        problems = tt.validate(tt.parse(text), repo=self.repo)
        self.assertIn("gitignored path in Acceptance criteria #1: "
                      ".cache/report.html", problems)

    def test_the_prescribed_venv_interpreter_is_not_a_path_problem(self):
        # ticketTemplate.md itself tells verify commands to address the venv
        # interpreter by path, and every real repository ignores .venv.
        (self.repo / ".gitignore").write_text(".venv/\n")
        problems = tt.validate(tt.parse(FILLED), repo=self.repo)
        self.assertEqual(
            [p for p in problems if "gitignored path" in p], [])

    def test_a_directory_that_is_not_a_repository_yields_one_advisory(self):
        elsewhere = Path(self.tmp.name) / "plain"
        elsewhere.mkdir()
        (elsewhere / "test_orders_export.py").touch()
        (elsewhere / "artifacts").mkdir()
        (elsewhere / "artifacts/report.html").touch()
        problems = tt.validate(tt.parse(GITIGNORED_CRITERION), repo=elsewhere)
        self.assertEqual(tt.blocking(problems), [])
        advisories = [p for p in problems if "could not check paths" in p]
        self.assertEqual(len(advisories), 1, problems)

    def test_body_problem_names_the_gitignored_path_for_the_target(self):
        problem = holophyte.board.projection.body_problem(
            {"body": GITIGNORED_CRITERION}, self.repo)
        self.assertEqual(
            problem,
            "gitignored path in Acceptance criteria #1: artifacts/report.html")
        self.assertIsNone(
            holophyte.board.projection.body_problem(
                {"body": TRACKED_CRITERION}, self.repo
            )
        )

    def test_body_naming_only_missing_paths_is_claimable(self):
        text = TRACKED_CRITERION.replace(
            "`src/lotuspod/cli.py` runs",
            "`src/lotuspod/cli.py` runs and `tests/test_counts.py` passes"
        ).replace(".venv/bin/python -m unittest test_orders_export",
                  ".venv/bin/python -m unittest tests.test_counts")
        self.assertIsNone(
            holophyte.board.projection.body_problem({"body": text}, self.repo)
        )

    def test_body_problem_names_a_path_outside_the_repository(self):
        text = TRACKED_CRITERION.replace("`src/lotuspod/cli.py`",
                                         "`../elsewhere/cli.py`")
        self.assertEqual(
            holophyte.board.projection.body_problem({"body": text}, self.repo),
            "path is outside the repository in Acceptance criteria #1: "
            "../elsewhere/cli.py")

    def test_a_ticket_on_a_pull_request_is_not_refused_for_its_paths(self):
        # KO-598: a parked candidate's pull request holds the files its
        # verify names; main does not, and the claim must not refuse it.
        text = TRACKED_CRITERION.replace(
            ".venv/bin/python -m unittest test_orders_export",
            "ruff check tests/test_counts.py")
        task = {"id": "KO-598", "issue_id": "iss-598", "title": "Counts",
                "body": text, "verify": "ruff check tests/test_counts.py",
                "criteria": ["works"], "budget_min": 5}
        self.assertIsNotNone(holophyte.board.projection.body_problem(task, self.repo))
        holo = Path(self.tmp.name) / "holo"
        target = holophyte.config.project.Project(
            path=self.repo, holo_dir=holo, store_path=holo / "store.db",
            config_path=holo / "config.toml", worktrees=holo / "wt")
        conn = store.open(Path(self.tmp.name) / "store.db")
        self.addCleanup(conn.close)
        store.init(conn)
        project = store.tickets.ensure_project(conn, "team", str(self.repo))
        ticket = holophyte.board.projection.mirror_task(conn, project, task)
        run = store.claim(conn, project, ticket)
        store.tickets.transition(conn, ticket, "in_flight")
        store.park(conn, run, "awaiting_merge_approval",
                   pr_url="https://github.com/o/r/pull/7")
        store.tickets.transition(conn, ticket, "blocked_on_operator")
        conn.commit()
        out = io.StringIO()
        with redirect_stdout(out):
            admitted = holophyte.loop.claim._admit_ticket(
                target, conn, project, None, task, None)
        self.assertIsNone(admitted)
        self.assertNotIn("skipped: path does not exist", out.getvalue())
        self.assertIn("parked on PR https://github.com/o/r/pull/7",
                      out.getvalue())
        self.assertEqual(store.read.ticket_by_id(conn, ticket).status,
                         "blocked_on_operator")


class DiscoverPatternTests(unittest.TestCase):
    """KO-667: `discover -s tests -p NAME.py` names a module inside `tests`,
    not a file at the repository root."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        (self.repo / "tests").mkdir()

    def missing(self, pattern, note="- Endpoint lives beside the other order routes.",
                command=".venv/bin/python -m unittest discover -s tests -p '{}'"):
        text = FILLED.replace(
            ".venv/bin/python -m unittest test_orders_export",
            command.format(pattern)
        ).replace("- Endpoint lives beside the other order routes.", note)
        return [p for p in tt.validate(tt.parse(text), repo=self.repo)
                if "does not exist" in p]

    def test_a_pattern_declared_new_under_the_start_directory_passes(self):
        self.assertEqual(self.missing(
            "test_example.py", "- Add a new test file `tests/test_example.py`."), [])

    def test_a_missing_pattern_is_named_under_the_start_directory(self):
        self.assertEqual(self.missing("test_example.py"), [
            "path does not exist in verify command: tests/test_example.py"])
        (self.repo / "tests/test_example.py").touch()
        self.assertEqual(self.missing("test_example.py"), [])

    def test_a_glob_pattern_is_not_a_path(self):
        self.assertEqual(self.missing("test_babysit*"), [])

    def test_the_pattern_resolves_only_at_its_own_argument(self):
        (self.repo / "tests/test_example.py").touch()
        command = ("python3 -m unittest discover -s tests -p {0} && "
                   "python3 -m unittest discover -s other -p {0} && "
                   "python3 {0}")
        self.assertEqual(self.missing("test_example.py", command=command), [
            "path does not exist in verify command: other/test_example.py",
            "path does not exist in verify command: test_example.py"])


class PathCandidateTests(unittest.TestCase):
    def test_code_spans_links_and_prose_yield_relative_paths_only(self):
        text = ("Given `artifacts/report.html` and [cli.py](http://cli.py) "
                "at /abs/path or https://x.y/z, when --flag=docs/a.md runs, "
                "then e.g. 3.5 orders and 'tests/test_*.py' are ignored.")
        self.assertEqual(tt.path_candidates(text),
                         ["artifacts/report.html", "cli.py", "docs/a.md"])


class OperatorWitnessTests(unittest.TestCase):
    def test_post_merge_criterion_is_an_advisory_naming_its_number(self):
        text = FILLED.replace(
            "- [ ] Given no orders, when GET /orders.csv, then only the header row.",
            "- [ ] Given no orders, when checked after the merge, then only "
            "the header row.")
        problems = tt.validate(tt.parse(text))
        self.assertEqual(tt.blocking(problems), [])
        self.assertIn(
            f"{tt.ADVISORY_PREFIX}criterion 2 reads as an operator or "
            "post-merge witness; the reviewer can only witness the "
            "candidate branch", problems)


if __name__ == "__main__":
    unittest.main()


class SectionOrderTests(unittest.TestCase):
    """validate() enforces the docstring's 'required sections in order' claim."""

    def test_reordered_sections_fail(self):
        summary_block = (
            "## Summary\n"
            "\n"
            "Add a CSV export endpoint for the orders list.\n")
        # move Summary to the very end: violates 'before What / Why / How'
        head = FILLED.replace(summary_block, "", 1).rstrip("\n")
        reordered = head + "\n\n" + summary_block
        problems = tt.validate(tt.parse(reordered))
        self.assertTrue(any("out of template order" in p for p in problems),
                        f"expected order error, got {problems}")


def with_criteria(unchecked, checked=0):
    """FILLED with its 2 criteria replaced by `unchecked` + `checked` items."""
    items = [f"- [ ] Given case {i}, when run, then result {i}."
             for i in range(1, unchecked + 1)]
    items += [f"- [x] Given done case {i}, when run, then result {i}."
              for i in range(1, checked + 1)]
    return FILLED.replace(
        "- [ ] Given 3 orders, when GET /orders.csv, then 4 lines including "
        "header.\n"
        "- [ ] Given no orders, when GET /orders.csv, then only the header "
        "row.",
        "\n".join(items))


def with_extra_criteria(*entries):
    """FILLED at the criteria cap (10 checkboxes) plus `entries` verbatim."""
    at_cap = with_criteria(10)
    last = "- [ ] Given case 10, when run, then result 10."
    assert last in at_cap
    return at_cap.replace(last, "\n".join((last,) + entries))


def with_in_scope(n, marker="-"):
    """FILLED with its single In-scope bullet replaced by `n` entries.

    `marker` is prepended to each entry as written, so a caller can spell the
    list with any Markdown list syntax.
    """
    return FILLED.replace(
        "- CSV serialization of the orders list",
        "\n".join(f"{marker} Scope item {i}" for i in range(1, n + 1)))


def with_extra_in_scope(*entries):
    """FILLED at the In-scope cap (6 bullets) plus `entries` verbatim."""
    at_cap = with_in_scope(6)
    last = "- Scope item 6"
    assert last in at_cap
    return at_cap.replace(last, "\n".join((last,) + entries))


class ScopeCapTests(unittest.TestCase):
    """Scope caps are mechanical: over the cap, the ticket is rejected."""

    def assert_problems_contain(self, text, fragment):
        problems = tt.validate(tt.parse(text))
        self.assertTrue(any(fragment in p for p in problems),
                        f"{fragment!r} not in {problems}")

    def test_ticket_at_every_cap_is_valid(self):
        at_caps = with_criteria(10).replace(
            "- CSV serialization of the orders list",
            "\n".join(f"- Scope item {i}" for i in range(1, 7))).replace(
            "Estimate: 30 min", "Estimate: 90 min")
        ticket = tt.parse(at_caps)
        self.assertEqual((ticket.estimate_min, len(ticket.in_scope),
                          len(ticket.acceptance)), (90, 6, 10))
        self.assertEqual(tt.validate(ticket), [])

    def test_estimate_over_cap_is_invalid(self):
        self.assert_problems_contain(
            FILLED.replace("Estimate: 30 min", "Estimate: 91 min"),
            "estimate is 91 min; the cap is 90 min")

    def test_criteria_over_cap_are_invalid(self):
        self.assert_problems_contain(
            with_criteria(11),
            "'Acceptance criteria' has 11 items; the cap is 10")

    def test_criteria_already_checked_off_still_count_toward_the_cap(self):
        self.assert_problems_contain(
            with_criteria(6, checked=5),
            "'Acceptance criteria' has 11 items; the cap is 10")

    def test_plain_bullet_criteria_count_toward_the_cap(self):
        """The cap counts criteria, not checkbox syntax. A plain bullet is
        still a criterion the implementer must satisfy, so it cannot be the
        one over the cap that slips past."""
        self.assert_problems_contain(
            with_extra_criteria("- Given case 11, when run, then result 11."),
            "'Acceptance criteria' has 11 items; the cap is 10")

    def test_numbered_criteria_count_toward_the_cap(self):
        self.assert_problems_contain(
            with_extra_criteria("11. Given case 11, when run, then result 11.",
                                "12) Given case 12, when run, then result 12."),
            "'Acceptance criteria' has 12 items; the cap is 10")

    def test_non_checkbox_criterion_is_rejected_on_its_own(self):
        """Even under the cap, an entry the template does not define is a
        blocker — the ticket says what it means with '- [ ]'."""
        text = FILLED.replace(
            "- [ ] Given no orders, when GET /orders.csv, then only the "
            "header row.",
            "- Given no orders, when GET /orders.csv, then only the header "
            "row.")
        self.assert_problems_contain(
            text, "acceptance criterion is not a '- [ ] ...' checkbox: "
                  "Given no orders")
        self.assertTrue(tt.blocking(tt.validate(tt.parse(text))))

    def test_in_scope_over_cap_is_invalid(self):
        self.assert_problems_contain(
            with_in_scope(7), "'In scope' has 7 entries; the cap is 6")

    def test_in_scope_counts_every_list_marker(self):
        """"+" and "1." render as list items just like "-", so a cap that
        recognized only some markers would be bypassable by typing another."""
        for marker in ("*", "+"):
            with self.subTest(marker=marker):
                self.assert_problems_contain(
                    with_in_scope(7, marker),
                    "'In scope' has 7 entries; the cap is 6")
        self.assert_problems_contain(
            with_in_scope(7, "1."), "'In scope' has 7 entries; the cap is 6")

    def test_mixed_marker_in_scope_entries_count_toward_the_cap(self):
        for extra in ("+ Scope item 7", "7. Scope item 7", "7) Scope item 7",
                      "* Scope item 7"):
            with self.subTest(extra=extra):
                self.assert_problems_contain(
                    with_extra_in_scope(extra),
                    "'In scope' has 7 entries; the cap is 6")

    def test_plus_criteria_count_toward_the_cap(self):
        self.assert_problems_contain(
            with_extra_criteria(
                "+ [ ] Given case 11, when run, then result 11."),
            "'Acceptance criteria' has 11 items; the cap is 10")

    def test_plus_non_checkbox_criterion_counts_toward_the_cap(self):
        self.assert_problems_contain(
            with_extra_criteria("+ Given case 11, when run, then result 11."),
            "'Acceptance criteria' has 11 items; the cap is 10")


class ScopeAdvisoryTests(unittest.TestCase):
    """A chained What line is flagged, but never changes the verdict."""

    CHAINED = {
        " and ": "Parses the orders query and updates the CSV writer.",
        ";": "Parses the orders query; updates the CSV writer.",
        ", then ": "Parses the orders query, then updates the CSV writer.",
    }

    def test_chained_what_line_is_advised_but_stays_valid(self):
        for marker, what in self.CHAINED.items():
            with self.subTest(marker=marker):
                problems = tt.validate(tt.parse(FILLED.replace(
                    "GET /orders.csv streams the current user's orders as "
                    "CSV.", what)))
                advisories = [p for p in problems
                              if p.startswith(tt.ADVISORY_PREFIX)]
                self.assertEqual(len(advisories), 1, problems)
                self.assertIn(repr(marker), advisories[0])
                self.assertEqual(tt.blocking(problems), [])

    def test_advisory_does_not_mask_a_real_problem(self):
        text = FILLED.replace(
            "GET /orders.csv streams the current user's orders as CSV.",
            self.CHAINED[" and "]).replace("- None", "- Which CSV dialect?")
        self.assertTrue(tt.blocking(tt.validate(tt.parse(text))))


class InterpreterAdvisoryTests(unittest.TestCase):
    """A verify command must not assume an ambient python/pip (bugs.md #5)."""

    def advisories(self, command):
        text = FILLED.replace(
            ".venv/bin/python -m unittest test_orders_export", command)
        problems = tt.validate(tt.parse(text))
        self.assertEqual(tt.blocking(problems), [], problems)
        return [p for p in problems
                if p.startswith(tt.ADVISORY_PREFIX) and "verify command" in p]

    def test_bare_interpreter_or_pip_is_advised_but_stays_valid(self):
        for cmd in ("python3 -m lotuspod --help",
                    "python -m unittest",
                    "pip install -e . && .venv/bin/python -m unittest"):
            with self.subTest(cmd=cmd):
                advisories = self.advisories(cmd)
                self.assertEqual(len(advisories), 1, advisories)
                self.assertIn(cmd, advisories[0])
                self.assertIn(".venv", advisories[0])

    def test_activated_or_venv_path_interpreter_is_not_advised(self):
        for cmd in (". .venv/bin/activate && python3 -m unittest",
                    "source .venv/bin/activate && pip install -e .",
                    ".venv/bin/python -m unittest",
                    ".venv/bin/pip install -e .",
                    "ruff check ."):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.advisories(cmd), [])

    def test_activation_must_precede_the_bare_token(self):
        self.assertEqual(
            len(self.advisories("python3 -m build && . .venv/bin/activate")), 1)


class SuiteAdvisoryTests(unittest.TestCase):
    """KO-641: the pull request check runs the whole suite, not the ticket."""

    def run_cli(self, *commands):
        with tempfile.NamedTemporaryFile("w", suffix=".md") as f:
            f.write(FILLED.replace(
                ".venv/bin/python -m unittest test_orders_export",
                "\n".join(commands)))
            f.flush()
            r = subprocess.run(
                [sys.executable, str(ROOT / "ticket_template.py"), f.name],
                capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("OK", r.stdout)
        return [line for line in r.stdout.splitlines()
                if "pull request check" in line]

    def test_whole_suite_discover_is_advised_naming_the_line(self):
        line = "HOLOPHYTE_HOME=$(mktemp -d) python3 -m unittest discover -s tests"
        (advisory,) = self.run_cli(line)
        self.assertIn(tt.ADVISORY_PREFIX, advisory)
        self.assertIn(line, advisory)
        self.assertIn("full suite runs as a pull request check", advisory)

    def test_focused_modules_are_not_advised(self):
        self.assertEqual(self.run_cli(
            "python3 -m unittest discover -s tests -p 'test_serve.py'",
            "python3 -m unittest tests.test_board"), [])


def with_note(note):
    return FILLED.replace("- Endpoint lives beside the other order routes.",
                          f"- {note}")


class SchemaVersionAdvisoryTests(unittest.TestCase):
    """KO-708: a literal schema version goes stale once another ticket bumps
    the schema first; filing refuses it, the claim only advises."""

    def test_each_literal_shape_is_advised_naming_its_line(self):
        for note in ("The store moves to schema version 12 with the column.",
                     "Bump `SCHEMA_VERSION` to 12 with the migration.",
                     "Set SCHEMA_VERSION = 12 beside the migration."):
            with self.subTest(note=note):
                problems = tt.validate(tt.parse(with_note(note)))
                self.assertEqual(len(problems), 1, problems)
                self.assertTrue(problems[0].startswith(tt.ADVISORY_PREFIX))
                self.assertIn(note, problems[0])
        self.assertEqual(tt.validate(tt.parse(with_note(
            "The migration is one above main's SCHEMA_VERSION."))), [])

    def test_the_claim_still_takes_a_body_whose_only_problems_filing_refuses(self):
        body = with_note("Set SCHEMA_VERSION = 12.").replace(
            ".venv/bin/python -m unittest test_orders_export",
            "python3 -m unittest discover -s tests")
        problems = tt.validate(tt.parse(body))
        self.assertEqual(len(tt.filing_refusals(problems)), 2, problems)
        self.assertIsNone(holophyte.board.projection.body_problem({"body": body}))


class StorySectionTests(unittest.TestCase):
    STORY = "## Story\n\nRole: completes W2\n\n"

    def test_story_after_implementation_notes_validates(self):
        body = FILLED.replace("## Estimate & dependencies",
                              self.STORY + "## Estimate & dependencies")
        self.assertEqual(tt.validate(tt.parse(body)), [])

    def test_misplaced_or_duplicate_story_is_refused(self):
        early = FILLED.replace("## Acceptance criteria",
                               self.STORY + "## Acceptance criteria")
        problems = tt.validate(tt.parse(early))
        self.assertEqual(problems, [
            "sections out of template order: '## Implementation notes' "
            "must come before '## Story'"])
        twice = FILLED.replace("## Estimate & dependencies",
                               self.STORY * 2 + "## Estimate & dependencies")
        self.assertIn("duplicate section '## Story' (2x)",
                      tt.validate(tt.parse(twice)))


class EvidenceTests(unittest.TestCase):
    def body(self, states):
        return with_ui_change("minor", states=states)

    def test_optional_ordered_states_and_limit(self):
        self.assertEqual(tt.parse(FILLED).evidence_states, [])
        self.assertEqual(tt.validate(tt.parse(FILLED)), [])
        states = ["Orders page empty", "Export dialog open", "Export complete"]
        ticket = tt.parse(self.body(states))
        self.assertEqual(ticket.evidence_states, states)
        self.assertEqual(tt.validate(ticket), [])
        problems = tt.validate(tt.parse(self.body(states * 2 + ["Seventh"])))
        self.assertTrue(any("Evidence" in p and "6" in p for p in problems))

    def test_test_and_command_output_evidence_names_the_rejected_line(self):
        for state in (
            "The route and hook test output for both flag states.",
            "The new test file's output on main and after the fix.",
            "The output of the build command.", "The TERMINAL after the build.",
            "vitest results", "unittest results", "pytest results", "stdout",
            "The exit code.", "Passing tests", "A failing test", "Tests passing",
            "Test failing", "Command output from the build.",
        ):
            with self.subTest(state=state):
                self.assertEqual(tt.validate(tt.parse(self.body([state]))), [
                    f"Evidence state #1 {state!r}: Evidence lists UI states to "
                    "screenshot or record; a test's result belongs in an "
                    "acceptance criterion.",
                ])

    def test_ui_evidence_and_no_ui_change_are_valid(self):
        for state in (
            "The Overview in Night and Dawn with one section folded.",
            "A screenshot of the test page.", 'The page titled "Tests".',
        ):
            with self.subTest(state=state):
                self.assertEqual(tt.validate(tt.parse(self.body([state]))), [])
        for states in ((), ("",), ("None",), ("None: no UI change.",)):
            with self.subTest(states=states):
                self.assertEqual(tt.validate(tt.parse(
                    with_ui_change("none", states=states))), [])

    def test_cli_rejects_test_output_evidence_with_repo(self):
        state = "The route and hook test output for both flag states."
        with tempfile.TemporaryDirectory() as tmp:
            ticket = Path(tmp) / "ticket.md"
            body = self.body([state]).replace(
                "- Endpoint lives beside the other order routes.",
                "- Use the existing route.").replace(
                ".venv/bin/python -m unittest test_orders_export",
                "python3 -m unittest discover -s tests -p 'test_ticket_template.py'")
            ticket.write_text(body)
            result = subprocess.run(
                ["python3", "ticket_template.py", "--repo", ".", str(ticket)],
                cwd=ROOT, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(state, result.stdout)
        self.assertIn("Evidence lists UI states to screenshot or record; "
                      "a test's result belongs in an acceptance criterion.",
                      result.stdout)

    def test_marker_only_states_report_each_index(self):
        ticket = tt.parse(self.body([
            "Orders page empty", "-", "*  ", "+", "4.", "5) <!-- state -->",
        ]))
        self.assertEqual(tt.validate(ticket), [
            "Evidence state #2 is empty",
            "Evidence state #3 is empty",
            "Evidence state #4 is empty",
            "Evidence state #5 is empty",
            "Evidence state #6 is empty",
        ])
        self.assertEqual(ticket.evidence_states,
                         ["Orders page empty", "", "", "", "", ""])

    def test_nonempty_list_states_and_blank_lines(self):
        ticket = tt.parse(self.body([
            "", "<!-- capture states -->", "- Orders page empty",
            "* Export dialog open", "+ Export complete", "4. Orders refreshed",
            "5) Confirmation dismissed", "Plain state", "",
        ]))
        self.assertEqual(ticket.evidence_states, [
            "Orders page empty", "Export dialog open", "Export complete",
            "Orders refreshed", "Confirmation dismissed", "Plain state",
        ])
        self.assertEqual(tt.validate(ticket), [])

    def test_claim_freezes_evidence_and_live_edit_is_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = store.open(Path(tmp) / "store.db")
            self.addCleanup(conn.close)
            store.init(conn)
            project = store.tickets.ensure_project(conn, "team", "/repos/test")
            body = self.body(["Orders page empty"])
            ticket = store.tickets.mirror_ticket(
                conn, project, "issue", "KO-522", "Export",
                acceptance_criteria=["works"], verification_commands=["test"],
                body=body)
            run = store.claim(conn, project, ticket)
            task = dict(title="Export", criteria=["works"], verify="test",
                        body=body.replace("Orders page empty", "Export dialog open"))
            self.assertEqual(store.contract_drift(
                store.run_contract(conn, run),
                store.contract_snapshot(*holophyte.board.projection.task_contract(task))),
                ("evidenceStates",))


APPROVAL = "Approved 2026-10-07: the three-step onboarding flow"


def with_ui_change(value, mockup=None, states=()):
    body = FILLED if value is None else FILLED.replace(
        "**How:**", f"**UI change:** {value}\n\n**How:**")
    if mockup is not None:
        body = body.replace("## In scope",
                            f"## Mock-up\n\n{mockup}\n\n## In scope")
    if states:
        body = body.replace("## Implementation notes",
                            "## Evidence\n\n" + "\n".join(states)
                            + "\n\n## Implementation notes")
    return body


class MockupTests(unittest.TestCase):
    def test_an_accepted_link_bare_in_code_or_in_bold_validates(self):
        for url in ("https://claude.ai/artifact/3f2a9c",
                    "https://lotuspod.example.org/onboarding-flow.html",
                    "`https://claude.ai/artifact/3f2a9c`",
                    "**https://claude.ai/artifact/3f2a9c**"):
            with self.subTest(url=url):
                ticket = tt.parse(with_ui_change("major", f"{url}\n\n{APPROVAL}"))
                self.assertEqual(tt.validate(ticket), [])

    def test_a_foreign_wrapped_or_unapproved_link_is_blocking(self):
        for mockup in (
                f"https://example.com/mock.png\n\n{APPROVAL}",
                f"[the mock-up](https://claude.ai/artifact/3f2a9c)\n\n{APPROVAL}",
                "https://claude.ai/artifact/3f2a9c"):
            with self.subTest(mockup=mockup):
                problems = tt.validate(tt.parse(with_ui_change("major", mockup)))
                self.assertEqual(len([p for p in tt.blocking(problems)
                                      if "'## Mock-up'" in p]), 1)

    def test_a_second_url_of_any_scheme_or_a_suffixed_url_is_blocking(self):
        for mockup in (
                "https://claude.ai/artifact/3f2a9c\nHTTPS://example.com/mock.png",
                "https://claude.ai/artifact/3f2a9c\nftp://example.com/mock.png",
                "https://claude.ai/artifact/3f2a9c\ndata:text/html,hello",
                "`https://claude.ai/artifact/3f2a9c(extra)`"):
            with self.subTest(mockup=mockup):
                problems = tt.validate(tt.parse(
                    with_ui_change("major", f"{mockup}\n\n{APPROVAL}")))
                self.assertTrue([p for p in tt.blocking(problems)
                                 if "'## Mock-up'" in p], problems)

    def test_the_template_placeholders_left_in_are_blocking(self):
        ticket = tt.parse(with_ui_change(
            "major", "<https://claude.ai/artifact/ID>\n\n"
                     "Approved 2026-10-07: <what was approved>"))
        self.assertIn("unfilled template placeholder in Mock-up: "
                      "<https://claude.ai/artifact/ID>",
                      tt.blocking(tt.validate(ticket)))

    def test_an_unknown_ui_change_declaration_is_blocking(self):
        self.assertEqual(
            [p for p in tt.blocking(tt.validate(tt.parse(with_ui_change("huge"))))
             if "'**UI change:**'" in p],
            ["'**UI change:**' must read major, minor or none, not 'huge'"])
        for line, value in (("UI change: Major", "Major"),
                            ("**UI change: **MINOR", "MINOR")):
            with self.subTest(line=line):
                ticket = tt.parse(FILLED.replace(
                    "**How:**", f"{line}\n\n**How:**"))
                self.assertEqual(ticket.ui_change, value)
                self.assertEqual(tt.validate(ticket), [])

    def test_a_blast_radius_other_than_high_or_medium_is_blocking(self):
        for value in ("low", "extreme"):
            with self.subTest(value=value):
                body = FILLED.replace(
                    "**How:**", f"**Blast radius:** {value}\n\n**How:**")
                self.assertEqual(tt.blocking(tt.validate(tt.parse(body))), [
                    f"'**Blast radius:**' must read high or medium, not {value!r}"])

    def test_three_undeclared_evidence_states_get_one_advisory(self):
        states = ("Onboarding step one", "Onboarding step two",
                  "Onboarding done")
        problems = tt.validate(tt.parse(with_ui_change(None, states=states)))
        self.assertEqual(len(problems), 1)
        self.assertTrue(problems[0].startswith(tt.ADVISORY_PREFIX))
        self.assertIn("**UI change:**", problems[0])
        self.assertEqual(
            tt.validate(tt.parse(with_ui_change("minor", states=states))), [])
        self.assertEqual(
            tt.validate(tt.parse(with_ui_change(None, states=states[:2]))), [])
