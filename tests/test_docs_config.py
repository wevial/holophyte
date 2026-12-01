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


ADVERSARY_LEVEL_RE = re.compile(
    r'`?"(' + "|".join(re.escape(level) for level in ADVERSARY_LEVELS) + r')"`?')
NEGATION_RE = re.compile(
    r"\b(?:no|none|never|skip(?:s|ped|ping)?|disable[sd]?|not|without|except)\b",
    re.IGNORECASE)
LEGACY_REJECT_RE = r"\b(?:not|no longer|never|reject(?:ed|s)?|refus(?:ed|es)?)\b"
TIER_DEPTH_TERMS = frozenset({"low", "medium", "high", "light", "full"})


def _prose_clauses(text):
    lines = ["" if line.lstrip().startswith("|") else line.strip()
             for line in text.splitlines()]
    blocks = re.split(r"\n\s*\n|\n(?=[-*+]\s+)", "\n".join(lines))
    return [
        clause.strip()
        for block in blocks
        for clause in re.split(r"[.;](?:\s+|$)", " ".join(block.split()))
        if clause.strip()
    ]


def _clauses_for_level(clauses, level):
    matched = []
    for clause in clauses:
        if set(ADVERSARY_LEVEL_RE.findall(clause)) != {level}:
            continue
        first = ADVERSARY_LEVEL_RE.search(clause)
        colon = clause.rfind(":", 0, first.start())
        matched.append(clause[colon + 1:].strip() if colon != -1 else clause)
    return matched


def _pairs(text, tier, depth):
    others = "|".join(sorted(TIER_DEPTH_TERMS - {tier, depth}))
    between = rf"(?:(?![,;.]|\b(?:and|{others})\b).)*?"
    return bool(
        re.search(rf"\b{tier}\b{between}\b{depth}\b", text, re.IGNORECASE)
        or re.search(rf"\b{depth}\b{between}\b{tier}\b", text, re.IGNORECASE))


def _tier_excluded_if_named(text, tier):
    return all(
        NEGATION_RE.search(part)
        for part in re.split(r"[,()]", text)
        if re.search(rf"\b{tier}\b", part, re.IGNORECASE))


def _maps_legacy_boolean(text, boolean, level):
    other = "|".join(
        re.escape(tok)
        for tok in ("`true`", "`false`",
                    *(f'`"{lvl}"`' for lvl in ADVERSARY_LEVELS))
        if tok not in (f"`{boolean}`", f'`"{level}"`'))
    forward = (
        rf"`{boolean}`(?:(?![.;]|{other}|{LEGACY_REJECT_RE}).)*?"
        rf'`?"{level}"`?')
    parenthetical = (
        rf'`?"{level}"`?\s*\((?:(?![()]|{other}|{LEGACY_REJECT_RE}).)*?'
        rf"`{boolean}`[^()]*\)")
    return bool(
        re.search(forward, text, re.IGNORECASE)
        or re.search(parenthetical, text, re.IGNORECASE))


def _states_off_rule(clause):
    body = ADVERSARY_LEVEL_RE.sub("", clause)
    return (
        bool(NEGATION_RE.search(body) or re.search(r"\boff\b", body, re.IGNORECASE))
        and not re.search(
            r"\b(?:runs?|gets?)\s+(?:a\s+)?`?(?:full|light)`?"
            r"(?:\s+adversary)?\s+pass\b",
            body, re.IGNORECASE))


def _states_high_rule(clause):
    body = ADVERSARY_LEVEL_RE.sub("", clause)
    return (
        _pairs(body, "high", adversary.DEPTHS["high"])
        and _tier_excluded_if_named(body, "medium")
        and _tier_excluded_if_named(body, "low")
        and (bool(re.search(r"\bonly\b", body, re.IGNORECASE))
             or bool(re.search(r"\bmedium\b", body, re.IGNORECASE))))


def _states_auto_rule(clause):
    body = ADVERSARY_LEVEL_RE.sub("", clause)
    return (
        _pairs(body, "medium", adversary.DEPTHS["medium"])
        and _pairs(body, "high", adversary.DEPTHS["high"])
        and _tier_excluded_if_named(body, "low"))


LEVEL_RULES = (
    ("off", _states_off_rule),
    ("high", _states_high_rule),
    ("auto", _states_auto_rule),
)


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

    def _assert_adversary_level_rules(self, clauses):
        matched = {}
        for level, predicate in LEVEL_RULES:
            with self.subTest(rule=level):
                level_clauses = _clauses_for_level(clauses, level)
                hits = [clause for clause in level_clauses if predicate(clause)]
                self.assertTrue(hits, level_clauses)
                matched[level] = hits
        return matched

    def test_adversary_config_doc_lists_levels_default_and_legacy_booleans(self):
        review = sections((DOCS / "config.md").read_text())["review"]
        row = re.search(r"^\| `adversary` \|.*$", review, re.MULTILINE).group()
        _, default_cell, details = [cell.strip() for cell in row.strip("|").split("|")]
        self.assertEqual(REVIEW_KEYS["adversary"], "off")
        self.assertEqual(default_cell, f'Default: `"{REVIEW_KEYS["adversary"]}"`')
        for level in ADVERSARY_LEVELS:
            with self.subTest(level=level):
                self.assertIn(f'`"{level}"`', details)
        self._assert_adversary_level_rules(_prose_clauses(details))
        for boolean, level in (("true", "auto"), ("false", "off")):
            with self.subTest(legacy=boolean):
                self.assertTrue(
                    _maps_legacy_boolean(details, boolean, level), details)
        accepted = (*(f'`"{level}"`' for level in ADVERSARY_LEVELS),
                    "`true`", "`false`")
        error_clauses = [
            clause for clause in _prose_clauses(review)
            if re.search(r"\badversary\b", clause)
            and "startup error" in clause.lower()
        ]
        self.assertTrue(
            any(all(tok in clause for tok in accepted) for clause in error_clauses),
            error_clauses)

    def test_adversary_reviewing_doc_states_passes_and_exclusions_per_level(self):
        reviewing = (DOCS / "reviewing.md").read_text()
        section = reviewing.split("## Adversarial pass", 1)[1].split("\n## ", 1)[0]
        self.assertNotIn("`[review] adversary = true`", " ".join(section.split()))
        clauses = _prose_clauses(section)
        matched = self._assert_adversary_level_rules(clauses)
        general_low_exclusion = any(
            not ADVERSARY_LEVEL_RE.search(c)
            and re.search(r"\blow\b", c, re.IGNORECASE)
            and _tier_excluded_if_named(c, "low")
            for c in clauses)
        self.assertTrue(
            general_low_exclusion
            or any(re.search(r"\b(?:only|low)\b", c, re.IGNORECASE)
                   for c in matched["auto"]),
            matched["auto"])
        depth_when = dict(re.findall(
            r"^\| `(\w+)` \| ([^|]+?) \|", section, re.MULTILINE))
        full_when = depth_when.get(adversary.DEPTHS["high"], "")
        self.assertIn('`"high"`', full_when)
        self.assertIn('`"auto"`', full_when)
        self.assertNotIn('`"off"`', full_when)
        self.assertRegex(ADVERSARY_LEVEL_RE.sub("", full_when), r"(?i)\bhigh\b")
        self.assertNotRegex(full_when, r"(?i)\b(?:medium|low)\b")
        light_when = depth_when.get(adversary.DEPTHS["medium"], "")
        self.assertIn('`"auto"`', light_when)
        self.assertNotIn('`"high"`', light_when)
        self.assertNotIn('`"off"`', light_when)
        self.assertRegex(light_when, r"(?i)\bmedium\b")
        self.assertRegex(light_when, r"(?i)\bfix\b")
        self.assertNotRegex(light_when, r"(?i)\blow\b")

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
