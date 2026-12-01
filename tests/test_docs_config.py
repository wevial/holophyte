"""Keep the operator reference aligned with the accepted configuration keys."""
import re
import unittest
from pathlib import Path

from holophyte.agents.harness import ADAPTERS, T3_KEYS, T3_TOKEN_KEY
from holophyte.config.config_tables import (
    AGENT_FALLBACK_KEYS,
    BOARD_KEYS,
    BOARD_MODE_KEYS,
    CONSOLE_KEYS,
    LOOP_KEYS,
    MERGE_KEYS,
    REPORT_KEYS,
    SUPERVISOR_KEYS,
)
from holophyte.config.pipeline_settings import CHECK_KEYS, NOTE_TARGETS
from holophyte.config.reader import AGENT_CONFIG_KEYS, KNOWN_KEYS, REVIEW_ROUTE_KEYS
from holophyte.config.review_settings import ADVERSARY_LEVELS, REVIEW_KEYS
from holophyte.config.serve_settings import SERVE_KEYS
from holophyte.questions import COMPLEXITY_KEYS, FAILURE_KEYS, TITLE_KEYS
from holophyte.review import adversary, review_runner

DOCS = Path(__file__).resolve().parents[1] / "docs"
TABLES = {
    **KNOWN_KEYS,
    "agents": (set(AGENT_CONFIG_KEYS.values()) | set(AGENT_FALLBACK_KEYS)
               | set(REVIEW_ROUTE_KEYS) | set(KNOWN_KEYS["agents"])),
    "loop": LOOP_KEYS,
    "board": set(BOARD_KEYS) | set(BOARD_MODE_KEYS),
    "merge": MERGE_KEYS,
    "supervisor": SUPERVISOR_KEYS,
    "serve": SERVE_KEYS,
    "console": CONSOLE_KEYS,
    "report": REPORT_KEYS,
    # The nested bucket validator has no exported key table.
    "merge.media_bucket": {"endpoint", "bucket", "public_base", "retention_days"},
    "questions.failures": FAILURE_KEYS,
    "questions.complexity": COMPLEXITY_KEYS,
    "questions.titles": TITLE_KEYS,
    "pipeline.notes": NOTE_TARGETS,
    "pipeline.check": CHECK_KEYS,
}


def sections(document):
    parts = re.split(r"^## `\[([^\]]+)\]`\s*$", document, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2]))


def entries(section):
    """Only an entry heading or first table cell counts, not a passing mention."""
    return re.findall(r"^(?:### |\| )`([^`]+)`", section, re.MULTILINE)


def assert_documented(case, document):
    by_table = sections(document)
    for table, keys in TABLES.items():
        case.assertIn(table, by_table, f"missing section [{table}]")
        documented = entries(by_table[table])
        for key in keys:
            case.assertIn(key, documented, f"[{table}] missing entry `{key}`")


class ConfigReferenceTests(unittest.TestCase):
    def test_reference_covers_code_tables_and_defaults(self):
        document = (DOCS / "config.md").read_text()
        assert_documented(self, document)
        headings = re.findall(r"^## (.+)$", document, re.MULTILINE)
        self.assertCountEqual(headings, [f"`[{table}]`" for table in TABLES])
        by_table = sections(document)
        self.assertIn("default", by_table["verify"].lower())
        for table, keys in TABLES.items():
            for key in keys:
                with self.subTest(table=table, key=key):
                    row = re.search(rf"^\| `{re.escape(key)}` \|.*$",
                                    by_table[table], re.MULTILINE)
                    self.assertIsNotNone(row, f"[{table}] needs a key row: {key}")
                    self.assertIn("default", row.group().lower())

    def test_verify_timeout_caps_ticket_commands_and_the_baseline(self):
        verify = sections((DOCS / "config.md").read_text())["verify"]
        row = re.search(r"^\| `timeout_sec` \|.*$", verify, re.MULTILINE)
        self.assertIsNotNone(row, "[verify] needs a key row: timeout_sec")
        for term in ("baseline", "every run of a ticket's verify commands",
                     "trim", "babysitter", "reproduction keeps its own"):
            with self.subTest(term=term):
                self.assertIn(term, row.group())

    def test_refresh_moved_landmarks_row_gives_its_default_and_off_switch(self):
        loop = sections((DOCS / "config.md").read_text())["loop"]
        row = re.search(r"^\| `refresh_moved_landmarks` \|.*$", loop,
                        re.MULTILINE)
        self.assertIsNotNone(row, "[loop] needs a key row: refresh_moved_landmarks")
        self.assertIs(LOOP_KEYS["refresh_moved_landmarks"], True)
        for term in ("Default: `true`", "rewritten", "backticked span",
                     "Set `false`"):
            with self.subTest(term=term):
                self.assertIn(term, row.group())

    def test_critic_row_names_every_critic_harness_and_the_t3_options(self):
        agents = sections((DOCS / "config.md").read_text())["agents"]
        row = re.search(r"^\| `critic` \|.*$", agents, re.MULTILINE).group()
        for name, adapter in ADAPTERS.items():
            if "critic" in adapter.roles:
                self.assertIn(f'"{name}"', row)
        for option in (*T3_KEYS, T3_TOKEN_KEY):
            self.assertIn(f"`{option}`", row)

    def test_t3_cleanup_paragraph_says_a_token_file_replaces_the_issued_token(self):
        agents = sections((DOCS / "config.md").read_text())["agents"]
        cleanup = re.search(r"^After every turn on the `t3` seat.*?\n\n", agents,
                            re.MULTILINE | re.DOTALL).group()
        for term in ("`token_file`", "instead of issuing one", "`full-access`",
                     "runtime_mode_escalation_denied"):
            with self.subTest(term=term):
                self.assertIn(term, cleanup)

    def test_review_memory_row_gives_its_default_format_and_turns(self):
        agents = sections((DOCS / "config.md").read_text())["agents"]
        row = re.search(r"^\| `review_memory` \|.*$", agents, re.MULTILINE).group()
        _, default_cell, details = [cell.strip() for cell in row.strip("|").split("|")]
        self.assertEqual(review_runner.MEMORY, "4g")
        self.assertEqual(default_cell, f'Default: `"{review_runner.MEMORY}"`')
        for term in ("Positive integer with an `m` or `g` suffix", "`--memory=`",
                     "Applies to every container review and adversary turn",
                     "primary and fallback model routes"):
            with self.subTest(term=term):
                self.assertIn(term, details)

    def test_adversary_config_doc_lists_levels_default_and_legacy_booleans(self):
        review = sections((DOCS / "config.md").read_text())["review"]
        row = re.search(r"^\| `adversary` \|.*$", review, re.MULTILINE).group()
        _, default_cell, details = [cell.strip() for cell in row.strip("|").split("|")]
        self.assertEqual(REVIEW_KEYS["adversary"], "off")
        self.assertEqual(default_cell, f'Default: `"{REVIEW_KEYS["adversary"]}"`')
        levels = (
            ", ".join(f'`"{level}"`' for level in ADVERSARY_LEVELS[:-1])
            + f' or `"{ADVERSARY_LEVELS[-1]}"`')
        self.assertTrue(details.startswith(f"{levels}. "), details)
        parts = details.removeprefix(f"{levels}. ").split(". ")
        self.assertEqual(len(parts), 2, details)
        body, legacy = parts
        raw_clauses = []
        for part in body.split("; "):
            level = re.match(r'^`"([^"]+)"`', part)
            self.assertIsNotNone(level, part)
            raw_clauses.append((level.group(1), part))
        self.assertEqual([level for level, _ in raw_clauses], list(ADVERSARY_LEVELS))
        clauses = dict(raw_clauses)
        self.assertEqual(clauses["off"], '`"off"` runs no adversary pass')
        self.assertEqual(
            clauses["high"],
            '`"high"` runs a full pass on `high` rounds only '
            '(none on `medium` or `low`)')
        self.assertTrue(
            clauses["auto"].startswith(
                '`"auto"` runs a light pass on `medium` rounds '
                'and a full pass on `high` rounds, beside the primary review'),
            clauses["auto"])
        self.assertNotRegex(clauses["auto"], r"\blow\b")
        self.assertEqual(
            legacy,
            '`true` still means `"auto"` and `false` still means `"off"`.')
        collapsed = " ".join(review.split())
        self.assertIn(
            'an `adversary` other than `"off"`, `"high"`, `"auto"`, '
            '`true` or `false`, or an unknown key is a startup error',
            collapsed)

    def test_adversary_reviewing_doc_states_passes_and_exclusions_per_level(self):
        reviewing = (DOCS / "reviewing.md").read_text()
        section = reviewing.split("## Adversarial pass", 1)[1].split("\n## ", 1)[0]
        collapsed = " ".join(section.split())
        self.assertIn(
            'With `[review] adversary` set to `"high"` or `"auto"` (or `true`;',
            collapsed)
        match = re.search(
            r"depends on `\[review\] adversary`: ([^.]+)\.", collapsed)
        self.assertIsNotNone(match, "missing per-level adversary rule")
        raw_clauses = []
        for part in match.group(1).split("; "):
            level = re.match(r'^at `"([^"]+)"`', part)
            self.assertIsNotNone(level, part)
            raw_clauses.append((level.group(1), part))
        self.assertEqual([level for level, _ in raw_clauses], list(ADVERSARY_LEVELS))
        self.assertEqual(dict(raw_clauses), {
            "off": 'at `"off"` (the default, or `false`), no round gets one',
            "high": (
                'at `"high"`, only a `high` round gets a `full` pass '
                '(`medium` and `low` rounds get none)'),
            "auto": (
                'at `"auto"` (or `true`), a `medium` round gets a `light` pass '
                'and a `high` round gets a `full` pass (`low` rounds get none)'),
        })
        rows = re.findall(r"^\| `(\w+)` \| ([^|]+?) \|", section, re.MULTILINE)
        self.assertEqual(rows, [
            (adversary.DEPTHS["high"], '`high` at `"high"` or `"auto"`'),
            (adversary.DEPTHS["medium"], '`medium` at `"auto"`, and every fix pass'),
        ])

    def test_removed_entry_names_missing_key_even_if_mentioned_elsewhere(self):
        document = (DOCS / "config.md").read_text()
        removed, count = re.subn(r"^\| `media_repo` \|.*\n", "", document,
                                flags=re.MULTILINE)
        self.assertEqual(count, 1)
        with self.assertRaisesRegex(
                AssertionError, r"\[merge\] missing entry `media_repo`"):
            assert_documented(self, removed)
        misplaced = removed + "\n| `media_repo` | default empty |\n"
        with self.assertRaisesRegex(
                AssertionError, r"\[merge\] missing entry `media_repo`"):
            assert_documented(self, misplaced)
