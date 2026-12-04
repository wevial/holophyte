"""A DROP ruling on a repeated finding keeps it out of the consolidated fix list."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
from fake_agent import IMPLEMENT, PASS, Consolidate, Reply  # noqa: E402
from test_adversary import Change, attack, finding  # noqa: E402
from test_consolidate import (  # noqa: E402
    ON,
    ConsolidationFixture,
    asked,
)

KEPT = "- src/app.py:3 [p1] load() returns None\n"
DROPPED = "- src/db.py:7 [p1] the cache is never warmed\n"
FRESH = finding("src/cli.py", 5, "an empty argv crashes", "reproduced")
ADVERSARY_DROP = finding("src/db.py", 7, "the cache is never warmed", "traced")
RULED = Reply("THREAD 1: FIX -- load() still breaks the criterion\n"
              "THREAD 2: DROP -- warming the cache is out of scope")


class DroppedFindingTests(ConsolidationFixture):
    def run_repeated_review(self):
        self.configure(ON)
        fake, _ = self.loop(
            Change("poetry.lock"), asked(KEPT, DROPPED), attack(),
            Consolidate(), Change("poetry.lock", "relocked\n"),
            asked(KEPT, DROPPED), attack(FRESH), RULED, Consolidate(),
            Change("src/app.py"), PASS)
        return fake

    def test_the_fix_turn_gets_the_fix_ruling_and_the_fresh_finding_not_the_drop(
            self):
        fake = self.run_repeated_review()
        goal = [turn for turn in fake.turns if turn.role == IMPLEMENT][2].goal
        for sent in ("load() returns None",
                     "load() still breaks the criterion",
                     "an empty argv crashes"):
            self.assertIn(sent, goal)
        self.assertNotIn("the cache is never warmed", goal)

    def test_a_dropped_adversary_finding_is_kept_from_the_fix_turn(self):
        self.configure(ON)
        fake, _ = self.loop(
            Change("poetry.lock"), asked(KEPT), attack(ADVERSARY_DROP),
            Consolidate(), Change("poetry.lock", "relocked\n"), asked(KEPT),
            attack(ADVERSARY_DROP, FRESH), RULED, Consolidate(),
            Change("src/app.py"), PASS)
        goal = [turn for turn in fake.turns if turn.role == IMPLEMENT][2].goal
        self.assertIn("load() still breaks the criterion", goal)
        self.assertIn("an empty argv crashes", goal)
        self.assertNotIn("the cache is never warmed", goal)

    def test_a_json_dropped_finding_is_kept_from_the_consolidated_fix_turn(self):
        self.configure(ON)
        reply = Reply(json.dumps({
            "verdict": "REQUEST_CHANGES",
            "criteria": [
                {"id": "C1", "status": "met", "reason": "covered",
                 "witness": "tests/test_thing.py::test_it_works"},
            ],
            "findings": [
                {"path": "src/app.py", "line": 3, "severity": "p1",
                 "category": "correctness", "target": "code",
                 "message": "load() returns None"},
                {"path": "src/db.py", "line": 7, "severity": "p1",
                 "category": "performance", "target": "code",
                 "message": "the cache is never warmed"},
            ],
            "follow_ups": [],
            "scope": [{"path": "poetry.lock", "status": "needed",
                       "reason": "the scripted change"}],
            "refuted": [],
        }))
        fake, _ = self.loop(
            Change("poetry.lock"), reply, attack(),
            Consolidate(), Change("poetry.lock", "relocked\n"),
            reply, attack(FRESH), RULED, Consolidate(),
            Change("src/app.py"), PASS)
        goal = [turn for turn in fake.turns if turn.role == IMPLEMENT][2].goal
        for sent in ("load() returns None",
                     "load() still breaks the criterion",
                     "an empty argv crashes"):
            self.assertIn(sent, goal)
        self.assertNotIn("the cache is never warmed", goal)

    def test_a_retained_json_message_starting_with_its_path_stays_intact(self):
        self.configure(ON)
        kept_message = "src/app.py.bak overwrites the application on startup"
        reply = Reply(json.dumps({
            "verdict": "REQUEST_CHANGES",
            "criteria": [
                {"id": "C1", "status": "met", "reason": "covered",
                 "witness": "tests/test_thing.py::test_it_works"},
            ],
            "findings": [
                {"path": "src/app.py", "line": 3, "severity": "p1",
                 "category": "correctness", "target": "code",
                 "message": kept_message},
                {"path": "src/db.py", "line": 7, "severity": "p1",
                 "category": "performance", "target": "code",
                 "message": "the cache is never warmed"},
            ],
            "follow_ups": [],
            "scope": [{"path": "poetry.lock", "status": "needed",
                       "reason": "the scripted change"}],
            "refuted": [],
        }))
        fake, _ = self.loop(
            Change("poetry.lock"), reply, attack(),
            Consolidate(), Change("poetry.lock", "relocked\n"),
            reply, attack(FRESH), RULED, Consolidate(),
            Change("src/app.py"), PASS)
        goals = [turn.goal for turn in fake.turns if turn.role == IMPLEMENT]
        self.assertIn(kept_message, goals[1])
        self.assertIn(kept_message, goals[2])
        self.assertNotIn("the cache is never warmed", goals[2])


if __name__ == "__main__":
    unittest.main()
