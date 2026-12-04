"""Shared fixtures for trim and retire loop tests."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
from fake_agent import Reply  # noqa: E402 - after the sys.path insert above
from loop_fixture import VALID_BODY, LoopFixture, StubProvider, a_task  # noqa: E402

import holophyte.loop.pipeline  # noqa: E402 - after the sys.path insert above
from holophyte.loop.retire import SUBJECT  # noqa: E402

TRIMMED = "[trim]\nbudget_min = 1\n"


def unittest_module(cls, *names, helper=False):
    head = "import unittest\n\n\n" + ("def value():\n    return 1\n\n\n"
                                       if helper else "")
    body = "".join(f"    def {name}(self):\n        self.assertTrue("
                   f"{'value()' if helper else 'True'})\n\n" for name in names)
    return f"{head}class {cls}(unittest.TestCase):\n{body}"


class Files:
    """One turn that writes, or with a None body removes, files in one commit."""

    role = "implement"

    def __init__(self, message, files):
        self.message, self.files = message, files

    def play(self, cwd, turn):
        for path, body in self.files.items():
            path = cwd / path
            if body is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body)
        subprocess.run(["git", "add", "--", *self.files], cwd=cwd, check=True)
        subprocess.run(["git", "commit", "-q", "-m", self.message], cwd=cwd,
                       check=True)
        return "committed"


RETIRE_VERIFY = "python3 -m unittest discover -s tests -p 'test_*.py'"
WITNESS = "Given the thing, then it lands. (`tests/test_new.py` witnesses it.)"
OLD = unittest_module("OldTests", "test_one", "test_two")
NEW = ("import unittest\nfrom pathlib import Path\n\n\n"
       "class NewTests(unittest.TestCase):\n    def test_it(self):\n"
       "        self.assertTrue(Path('thing.txt').exists())\n")
COPY = unittest_module("CopyTests", "test_kept", "test_dropped")
RETIRE_BODY = ("RETIRED tests/test_old.py::test_three: pins a one-off label\n"
               "RETIRED tests/test_copy.py::test_dropped: protects nothing")


def approving(*cited):
    return Reply("Reviewed the diff; no blockers.\nCRITERION 1: met \u2014 "
                 + ", ".join(("tests/test_new.py::NewTests::test_it", *cited))
                 + "\nVERDICT: APPROVE")


class TrimFixture(LoopFixture):
    def trimmed(self, *script, config=TRIMMED, task=None):
        self.configure(config)
        fake, _ = self.loop(*script, provider=StubProvider(task or a_task()))
        return fake

    def shas(self, rev="main"):
        return {subject: sha for sha, subject in (
            line.split(" ", 1) for line in
            self.git("log", rev, "--format=%H %s").splitlines())}

    def results(self):
        return [json.loads(payload) for (payload,) in self.read(
            "SELECT payload FROM runEvents WHERE kind = 'trim_result'"
            " ORDER BY seq")]

    def trim_summaries(self):
        return [summary for (summary,) in self.read(
            "SELECT summary FROM runEvents WHERE kind = 'trim' ORDER BY seq")]

    def assert_merged(self):
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("merged",)])

    def review_candidates(self, fake):
        return [turn.candidate_sha for turn in fake.turns if turn.role == "review"]

    def on_main(self, path, body):
        (self.target / path).parent.mkdir(parents=True, exist_ok=True)
        (self.target / path).write_text(body)
        self.git("add", "--", path)
        self.git("commit", "-q", "-m", f"add {path}")


class RetireFixture(TrimFixture):
    def retired(self, *turns, config=TRIMMED, cited=(), work=None,
                body=VALID_BODY):
        self.on_main("tests/test_old.py", OLD)
        self.base = self.git("rev-parse", "main").strip()
        self.task = dict(a_task(), verify=RETIRE_VERIFY, criteria=[WITNESS],
                         body=body)
        self.gated, real = [], holophyte.loop.pipeline._merge_gate

        def merge_gate(*args, **kwargs):
            self.gated.append(args[9])
            return real(*args, **kwargs)

        with patch.object(holophyte.loop.pipeline, "_merge_gate", merge_gate):
            fake = self.trimmed(
                *(work or (Files("work", {
                    "thing.txt": "the thing\n", "tests/test_new.py": NEW,
                    "tests/test_old.py": unittest_module(
                        "OldTests", "test_one", "test_two", "test_three"),
                    "tests/test_copy.py": COPY}),)),
                approving(*cited), *turns, config=config, task=self.task)
        self.assert_merged()
        [self.approved] = self.review_candidates(fake)
        return fake

    def retire_results(self):
        return [json.loads(payload) for (payload,) in self.read(
            "SELECT payload FROM runEvents WHERE kind = 'retire_result'"
            " ORDER BY seq")]

    def assert_reverted(self, named):
        self.assertEqual(self.gated, [self.approved])
        self.assertNotIn(SUBJECT, self.shas())
        [result] = self.retire_results()
        self.assertEqual(result["outcome"], "reverted")
        self.assertIn(named, result["reason"])
