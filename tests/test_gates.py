"""Mechanical baseline verification and the merge lock."""
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import tokenize
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import holophyte.config.project  # noqa: E402 - after the sys.path insert above
import holophyte.loop.gates  # noqa: E402 - after the sys.path insert above
from tests.fake_agent import APPROVE, Commit  # noqa: E402
from tests.loop_fixture import LoopFixture  # noqa: E402


class VerifyBlockTests(unittest.TestCase):
    def test_compound_block_preserves_errexit(self):
        with tempfile.TemporaryDirectory() as cwd:
            ok, out = holophyte.loop.gates.run_verify(
                "set -e; false; touch should-not-run\ntrue", cwd)
            self.assertFalse((Path(cwd) / "should-not-run").exists())
            self.assertFalse(ok, out)
            self.assertEqual(out.failure["exit_status"], 1)

    def test_block_stops_at_first_failure_and_names_its_status(self):
        with tempfile.TemporaryDirectory() as cwd:
            ok, out = holophyte.loop.gates.run_verify(
                "false\ntouch should-not-run && true", cwd)
            self.assertFalse(ok, out)
            self.assertIn("clause 1 of 2 exited 1", out)
            self.assertIn("failing clause: false", out)
            self.assertEqual(out.failure["command_index"], 1)
            self.assertEqual(out.failure["exit_status"], 1)
            self.assertFalse((Path(cwd) / "should-not-run").exists())

    def test_passing_blocks_preserve_shell_state_and_explicit_tolerance(self):
        with tempfile.TemporaryDirectory() as cwd:
            (Path(cwd) / "sub").mkdir()
            (Path(cwd) / "sub" / "value").write_text("carried")
            commands = (
                'export VERIFY_VALUE=carried && cd sub\n'
                'test "$(cat value)" = "$VERIFY_VALUE"',
                "false || true\nprintf tolerated",
                "printf one\nprintf two\nprintf three",
                "true && printf chained",
                "cat <<'EOF'\nheredoc\nEOF",
                "printf single",
            )
            for command, expected in zip(
                    commands, ("", "tolerated", "one\ntwo\nthree",
                               "chained", "heredoc", "single")):
                with self.subTest(command=command):
                    ok, out = holophyte.loop.gates.run_verify(command, cwd)
                    self.assertTrue(ok, out)
                    self.assertEqual(out, expected)

    def test_baseline_blocks_stop_at_first_failure_in_both_tiers(self):
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as cwd:
            for tier in ("always", "before_merge"):
                with self.subTest(tier=tier):
                    config = {"verify": {tier: [
                        "false\ntouch should-not-run && true"]}}
                    target = SimpleNamespace(config=lambda: config)
                    ok, out = holophyte.loop.gates.with_baseline(
                        target, cwd, "true", True, "", before_merge=True)
                    self.assertFalse(ok, out)
                    self.assertIn("clause 1 of 2 exited 1", out)
                    self.assertEqual(out.results[-1]["tier"], tier)
                    self.assertEqual(out.results[-1]["exitCode"], 1)
                    self.assertFalse((Path(cwd) / "should-not-run").exists())


class RepeatedPassTests(unittest.TestCase):
    """A verify that passed earlier in the same run, on the same head with
    the same `main`, over a clean worktree, is cited instead of run."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.wt = Path(tmp.name, "wt")
        self.wt.mkdir()
        self.count = Path(tmp.name, "count")
        self.cmd = f"echo ran >> {shlex.quote(str(self.count))}"
        self.git("init", "-q", "-b", "main")
        self.commit("base")
        self.git("checkout", "-q", "-b", "task")
        self.commit("candidate")
        record = patch.object(holophyte.loop.gates, "_PASSES", set())
        record.start()
        self.addCleanup(record.stop)

    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
             *args], cwd=self.wt, check=True, capture_output=True,
            text=True).stdout.strip()

    def commit(self, message):
        self.git("commit", "-q", "--allow-empty", "-m", message)

    def runs(self):
        return len(self.count.read_text().splitlines())

    def verify(self, run_id=7, cmd=None):
        return holophyte.loop.gates.run_verify(cmd or self.cmd, self.wt,
                                          run_id=run_id)

    def test_a_repeat_on_the_same_tree_is_cited_not_run(self):
        self.assertTrue(self.verify()[0])
        ok, out = self.verify()
        self.assertTrue(ok, out)
        self.assertEqual(self.runs(), 1)
        self.assertIn(self.git("rev-parse", "HEAD")[:12], out)
        self.assertIn(self.git("rev-parse", "main")[:12], out)
        self.assertIn("not run again", out)

    def test_a_changed_key_or_dirty_tree_runs_the_command_again(self):
        def new_commit():
            self.commit("fix")

        def main_moves():
            self.git("checkout", "-q", "main")
            self.commit("elsewhere")
            self.git("checkout", "-q", "task")

        def uncommitted():
            (self.wt / "scratch").write_text("x")

        cases = (("a new commit", new_commit, 7), ("main moved", main_moves, 7),
                 ("an uncommitted change", uncommitted, 7),
                 ("another run", lambda: None, 8), ("no run", lambda: None, None))
        for name, change, run_id in cases:
            with (
                self.subTest(name),
                patch.object(holophyte.loop.gates, "_PASSES", set()),
            ):
                self.count.write_text("")
                self.assertTrue(self.verify()[0])
                change()
                ok, out = self.verify(run_id)
                self.assertTrue(ok, out)
                self.assertEqual(self.runs(), 2)
                (self.wt / "scratch").unlink(missing_ok=True)

    def test_an_untracked_file_counts_when_status_hides_them(self):
        self.git("config", "status.showUntrackedFiles", "no")
        self.assertTrue(self.verify()[0])
        (self.wt / "scratch").write_text("x")
        self.assertTrue(self.verify()[0])
        self.assertEqual(self.runs(), 2)

    def test_a_failure_is_not_recorded(self):
        cmd = self.cmd + "; exit 1"
        for _ in range(2):
            self.assertFalse(holophyte.loop.gates.run_verify(
                cmd, self.wt, run_id=7, rerun=False)[0])
        self.assertEqual(self.runs(), 2)


class ImportingTestsTests(unittest.TestCase):
    """After the ticket's unittest verify passes, the gate runs the test
    modules that import a changed module, at most `IMPORTER_CAP` of them."""

    VERIFY = "python3 -m unittest discover -s tests -p 'test_unrelated.py'"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.wt = Path(tmp.name, "wt")
        self.log = Path(tmp.name, "ran")
        self.log.write_text("")
        self.target = SimpleNamespace(config=lambda: {})
        self.write("pkg/__init__.py", "")
        self.write("pkg/a.py", "VALUE = 1\n")
        self.write("pkg/b.py", "VALUE = 1\n")
        self.add_test("test_unrelated", "pkg.b")
        self.add_test("test_a", "pkg.a")
        self.git("init", "-q", "-b", "main")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")
        self.git("checkout", "-q", "-b", "task")

    def write(self, path, text):
        (self.wt / path).parent.mkdir(parents=True, exist_ok=True)
        (self.wt / path).write_text(text)

    def add_test(self, name, module, directory="tests", preamble="", label=None,
                 import_stmt=None):
        imported = import_stmt or f"import {module}"
        self.write(f"{directory}/{name}.py", (
            f"import unittest\n{imported}\n{preamble}\n\n"
            f"class T(unittest.TestCase):\n"
            f"    def test_value(self):\n"
            f"        with open({str(self.log)!r}, 'a') as log:\n"
            f"            log.write({label or name!r} + '\\n')\n"
            f"        self.assertEqual({module}.VALUE, 1)\n"))

    def git(self, *args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
                        *args], cwd=self.wt, check=True, capture_output=True)

    def change_a(self, value):
        self.write("pkg/a.py", f"VALUE = {value}\n")
        self.git("commit", "-q", "-am", "change pkg.a")

    def onto_main(self):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "more tests")
        self.git("branch", "-f", "main")

    def gate(self, verify=None):
        verify = verify or self.VERIFY
        ok, out = holophyte.loop.gates.run_verify(verify, self.wt)
        self.assertTrue(ok, out)
        return holophyte.loop.gates.with_baseline(
            self.target, self.wt, verify, ok, out)

    def ran(self):
        return sorted(self.log.read_text().split())

    def test_a_test_importing_the_changed_module_runs_too(self):
        self.change_a("1  # touched")
        ok, out = self.gate()
        self.assertTrue(ok, out)
        self.assertEqual(self.ran(), ["test_a", "test_unrelated"])

    def test_a_failing_importer_is_a_verify_failure_naming_it(self):
        self.change_a(2)
        ok, out = self.gate()
        self.assertFalse(ok, out)
        self.assertEqual(set(self.ran()), {"test_a", "test_unrelated"})
        self.assertIn("FAILED: tests/test_a.py imports a changed module", out)
        self.assertEqual(out.failure["exit_status"], 1)
        self.assertEqual(out.results[-1]["exitCode"], 1)

    def test_a_blank_line_in_the_verify_keeps_importers_checked(self):
        self.change_a(2)
        ok, out = self.gate(
            "python3 -m unittest discover -s tests -p test_unrelated.py\n\ntrue")
        self.assertFalse(ok, out)
        self.assertIn("FAILED: tests/test_a.py imports a changed module", out)

    def test_attached_discovery_option_values_narrow_what_verify_covers(self):
        self.write("tests/__init__.py", "")
        self.onto_main()
        self.change_a(2)
        ok, out = self.gate(
            "python3 -m unittest discover -stests -ptest_unrelated.py")
        self.assertFalse(ok, out)
        self.assertIn("FAILED: tests/test_a.py imports a changed module", out)

    def test_only_the_capped_number_of_importers_run(self):
        for depth in range(1, 13):
            self.write("tests" + "/nested" * depth + "/__init__.py", "")
            self.add_test("test_deep", "pkg.a", "tests" + "/nested" * depth,
                          label=f"deep{depth:02}")
        self.onto_main()
        self.change_a("1  # touched")
        ok, out = self.gate()
        self.assertTrue(ok, out)
        self.assertEqual(self.ran(), sorted(
            ["test_a", "test_unrelated", *(f"deep{d:02}" for d in range(1, 10))]))

    def test_a_filtered_verify_does_not_cover_the_whole_module(self):
        self.change_a("1  # touched")
        for verify in ("python3 -m unittest tests.test_a.T.test_value",
                       "python3 -m unittest discover -s tests -p test_a.py"
                       " -k test_value"):
            with self.subTest(verify=verify):
                self.log.write_text("")
                ok, out = self.gate(verify)
                self.assertTrue(ok, out)
                self.assertEqual(self.ran(), ["test_a", "test_a"])

    def test_an_importer_named_as_default_discovery_finds_it_runs(self):
        self.add_test("testImporter", "pkg.a")
        self.onto_main()
        self.change_a("1  # touched")
        ok, out = self.gate()
        self.assertTrue(ok, out)
        self.assertIn("testImporter", self.ran())

    def test_a_same_named_importer_outside_the_verified_directory_runs(self):
        self.add_test("test_shared", "pkg.b", "tests/unit", label="unit")
        self.add_test("test_shared", "pkg.a", "tests/integration",
                      label="integration")
        self.onto_main()
        self.change_a("1  # touched")
        ok, out = self.gate(
            "python3 -m unittest discover -s tests/unit -p test_shared.py")
        self.assertTrue(ok, out)
        self.assertEqual(self.ran(), ["integration", "test_a", "unit"])

    def test_the_verify_top_level_directory_carries_to_importers(self):
        self.write("tests/__init__.py", "")
        self.write("tests/support.py", "")
        self.add_test("test_relative", "pkg.a", preamble="from . import support\n")
        self.onto_main()
        self.change_a("1  # touched")
        for verify in ("python3 -m unittest discover -s tests -t ."
                       " -p test_unrelated.py",
                       "python3 -m unittest tests.test_unrelated"):
            with self.subTest(verify=verify):
                self.log.write_text("")
                ok, out = self.gate(verify)
                self.assertTrue(ok, out)
                self.assertIn("test_relative", self.ran())

    def test_discovery_does_not_cover_a_folder_that_is_not_a_package(self):
        self.add_test("test_unrelated_a", "pkg.a", "tests/integration",
                      label="integration")
        self.onto_main()
        self.change_a("1  # touched")
        ok, out = self.gate("python3 -m unittest discover -s tests -p 'test_un*.py'")
        self.assertTrue(ok, out)
        self.assertIn("integration", self.ran())

    def test_a_verify_python_path_is_kept_beside_the_test_directory(self):
        self.write("src/helper.py", "")
        self.write("the src/helper.py", "")
        self.add_test("test_src", "pkg.a", preamble="import helper\n")
        self.onto_main()
        self.change_a("1  # touched")
        for path in ("src", '"$PWD/src"', "'the src'"):
            with self.subTest(path=path):
                self.log.write_text("")
                ok, out = self.gate(f"PYTHONPATH={path} python3 -m unittest"
                                    " discover -s tests -p test_unrelated.py")
                self.assertTrue(ok, out)
                self.assertIn("test_src", self.ran())

    def test_an_exported_python_path_carries_to_importers(self):
        self.write("src/helper.py", "")
        self.add_test("test_src", "pkg.a", preamble="import helper\n")
        self.onto_main()
        self.change_a("1  # touched")
        for export in ("export PYTHONPATH=src", "export PYTHONPATH=src # path"):
            with self.subTest(export=export):
                self.log.write_text("")
                ok, out = self.gate(export + "\n" + self.VERIFY)
                self.assertTrue(ok, out)
                self.assertIn("test_src", self.ran())

    def test_an_importer_named_like_a_test_but_holding_none_leaves_the_gate_green(self):
        self.write("tests/test_helpers.py", "import pkg.a\n")
        self.write("python311", "#!/bin/sh\npython3 \"$@\"\n"
                   "status=$?\n[ $status -eq 5 ] && exit 0\nexit $status\n")
        (self.wt / "python311").chmod(0o755)
        self.onto_main()
        self.change_a("1  # touched")
        for verify in (self.VERIFY,
                       self.VERIFY.replace("python3", "./python311", 1),
                       "set -e\n" + self.VERIFY):
            with self.subTest(verify=verify):
                self.log.write_text("")
                ok, out = self.gate(verify)
                self.assertTrue(ok, out)
                self.assertEqual(self.ran(), ["test_a", "test_unrelated"])

    def test_an_importer_inheriting_its_tests_runs(self):
        (self.wt / "tests/test_a.py").unlink()
        self.write("tests/fixture_base.py", (
            "import unittest\nimport pkg.a\n\n\n"
            "class Base(unittest.TestCase):\n"
            "    def test_value(self):\n"
            "        self.assertEqual(pkg.a.VALUE, 1)\n"))
        self.write("tests/test_inherited.py", (
            "import pkg.a\nfrom fixture_base import Base\n\n\n"
            "class TestInherited(Base):\n    pass\n"))
        self.onto_main()
        self.change_a(2)
        ok, out = self.gate()
        self.assertFalse(ok, out)
        self.assertIn(
            "FAILED: tests/test_inherited.py imports a changed module", out)

    def test_an_importer_that_only_imports_a_test_class_runs(self):
        shared = ("import unittest\n\nVALUE = {}\n\n\n"
                  "class SharedTests(unittest.TestCase):\n"
                  "    def test_value(self):\n"
                  "        self.assertEqual(VALUE, 1)\n")
        self.write("pkg/a.py", shared.format(1))
        self.write("tests/test_a.py", "from pkg.a import SharedTests as Kept\n")
        self.onto_main()
        self.write("pkg/a.py", shared.format(2))
        self.git("commit", "-q", "-am", "change pkg.a")
        ok, out = self.gate()
        self.assertFalse(ok, out)
        self.assertIn("FAILED: tests/test_a.py imports a changed module", out)

    def test_an_importer_that_does_not_parse_is_a_verify_failure(self):
        self.write("tests/test_a.py", "import pkg.a\n\ndef broken(:\n")
        self.change_a("1  # touched")
        ok, out = self.gate()
        self.assertFalse(ok, out)
        self.assertIn("FAILED: tests/test_a.py imports a changed module", out)

    def test_importers_run_in_the_subproject_the_verify_changes_into(self):
        self.write("sub/pkg/__init__.py", "")
        self.write("sub/pkg/a.py", "VALUE = 1\n")
        self.add_test("test_unrelated", "pkg.b", "sub/tests", label="sub_b")
        self.write("sub/pkg/b.py", "VALUE = 1\n")
        self.add_test("test_a", "pkg.a", "sub/tests", label="sub_a")
        self.onto_main()
        self.write("sub/pkg/a.py", "VALUE = 1  # touched\n")
        self.git("commit", "-q", "-am", "change sub pkg.a")
        ok, out = self.gate("cd sub && " + self.VERIFY)
        self.assertTrue(ok, out)
        self.assertEqual(self.ran(), ["sub_a", "sub_b"])

    def test_importers_run_under_a_subproject_named_unlike_a_module(self):
        self.write("back-end/pkg/__init__.py", "")
        self.write("back-end/pkg/a.py", "VALUE = 1\n")
        self.write("back-end/pkg/b.py", "VALUE = 1\n")
        self.add_test("test_unrelated", "pkg.b", "back-end/tests")
        self.add_test("test_a", "pkg.a", "back-end/tests")
        self.onto_main()
        self.write("back-end/pkg/a.py", "VALUE = 2\n")
        self.git("commit", "-q", "-am", "change back-end pkg.a")
        ok, out = self.gate("cd back-end && " + self.VERIFY)
        self.assertFalse(ok, out)
        self.assertIn(
            "FAILED: back-end/tests/test_a.py imports a changed module", out)

    def test_a_relative_importer_of_the_changed_module_runs(self):
        self.write("pkg/test_relative.py", (
            "import unittest\nfrom .a import VALUE\n\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_value(self):\n"
            "        self.assertEqual(VALUE, 1)\n"))
        self.onto_main()
        self.change_a(2)
        ok, out = self.gate()
        self.assertFalse(ok, out)
        self.assertIn("FAILED: pkg/test_relative.py imports a changed module", out)

    def test_a_multiline_parenthesized_importer_fails_the_gate(self):
        self.add_test("test_a", "a", import_stmt="from pkg import (\n    a,\n)")
        self.onto_main()
        self.change_a(2)
        ok, out = self.gate()
        self.assertFalse(ok, out)
        self.assertEqual(set(self.ran()), {"test_a", "test_unrelated"})
        self.assertIn("FAILED: tests/test_a.py imports a changed module", out)

    def test_a_multiline_importer_without_space_before_paren_fails_the_gate(self):
        self.add_test("test_a", "a", import_stmt="from pkg import(\n    a,\n)")
        self.onto_main()
        self.change_a(2)
        ok, out = self.gate()
        self.assertFalse(ok, out)
        self.assertEqual(set(self.ran()), {"test_a", "test_unrelated"})
        self.assertIn("FAILED: tests/test_a.py imports a changed module", out)

    def test_a_multiline_package_importer_without_space_fails_when_init_changes(self):
        self.write("pkg/__init__.py", "VALUE = 1\n")
        self.write("tests/test_pkg.py", (
            "import unittest\nfrom pkg import(\n    VALUE,\n)\n\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_value(self):\n"
            "        self.assertEqual(VALUE, 1)\n"))
        self.onto_main()
        self.write("pkg/__init__.py", "VALUE = 2\n")
        self.git("commit", "-q", "-am", "change pkg.__init__")
        ok, out = self.gate()
        self.assertFalse(ok, out)
        self.assertIn("FAILED: tests/test_pkg.py imports a changed module", out)

    def test_a_multiline_importer_after_a_commented_line_runs(self):
        self.add_test("test_a", "a", import_stmt=(
            "from pkg import (\n    b,  # noqa: E402\n    a,\n)"))
        self.onto_main()
        self.change_a("1  # touched")
        ok, out = self.gate()
        self.assertTrue(ok, out)
        self.assertEqual(self.ran(), ["test_a", "test_unrelated"])

    def test_multiple_multiline_importers_read_blobs_in_one_batch(self):
        self.add_test("test_a", "a", import_stmt=(
            "from pkg import (\n    b,  # see (note) — keep\n    a,\n)"))
        self.add_test("test_more", "a", import_stmt="from pkg import (\n    a,\n)")
        self.onto_main()
        self.change_a("1  # touched")
        with patch.object(subprocess, "run", wraps=subprocess.run) as run:
            ok, out = self.gate()
        self.assertTrue(ok, out)
        self.assertEqual(self.ran(), ["test_a", "test_more", "test_unrelated"])
        blob_reads = [call.args[0] for call in run.call_args_list
                      if call.args[0][:2] in (["git", "cat-file"], ["git", "show"])]
        self.assertEqual(blob_reads, [["git", "cat-file", "--batch"]])

    def add_passing_importers(self, count=9):
        for index in range(1, count + 1):
            self.write(f"tests/test_{index:02}.py", (
                "import unittest\nimport pkg.a\n\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_value(self):\n"
                f"        with open({str(self.log)!r}, 'a') as log:\n"
                f"            log.write('imp{index:02}\\n')\n"
                "        self.assertTrue(hasattr(pkg.a, 'VALUE'))\n"))

    def test_a_quoted_multiline_import_does_not_displace_an_importer_at_the_cap(self):
        self.add_test("test_00_quoted", "pkg.b", label="quoted", preamble=(
            'EXAMPLE = """\nfrom pkg import (\n    a,\n)\n"""\n'
            "INLINE = '''\nfrom pkg import (a,\n    b,\n)\n'''\n"))
        self.add_passing_importers()
        self.onto_main()
        self.change_a(2)
        ok, out = self.gate()
        self.assertFalse(ok, out)
        self.assertIn("test_a", self.ran())
        self.assertNotIn("quoted", self.ran())
        self.assertIn("FAIL: test_value (test_a.T.test_value)", out)

    def test_a_quoted_multiline_package_import_does_not_run_when_init_changes(self):
        self.write("pkg/__init__.py", "VALUE = 1\n")
        self.add_test("test_quoted_init", "pkg.b", label="quoted_init", preamble=(
            'SPACED = """\nfrom pkg import (\n    VALUE,\n)\n"""\n'
            'COMPACT = """\nfrom pkg import(\n    VALUE,\n)\n"""\n'))
        self.onto_main()
        self.write("pkg/__init__.py", "VALUE = 2\n")
        self.git("commit", "-q", "-am", "change pkg.__init__")
        ok, out = self.gate()
        self.assertTrue(ok, out)
        self.assertEqual(self.ran(), ["test_unrelated"])

    def test_a_multiline_importer_after_triple_quotes_or_before_syntax_error_runs(self):
        self.add_test(
            "test_a", "a", label="after_quotes",
            import_stmt='MARKER = \'"""\'\n# """\nfrom pkg import (\n    a,\n)')
        self.write("tests/test_broken_multiline.py",
                   "from pkg import (\n    a,\n)\n\ndef broken(:\n")
        self.onto_main()
        self.change_a("1  # touched")
        ok, out = self.gate()
        self.assertFalse(ok, out)
        self.assertEqual(set(self.ran()), {"after_quotes", "test_unrelated"})
        self.assertIn("test_broken_multiline.py", out)
        self.assertIn("SyntaxError", out)

    def test_a_multiline_importer_after_a_bad_dedent_fails_the_gate(self):
        self.write("tests/test_00_quoted_then_dedent.py", (
            'DOC = """\nfrom pkg import (\n    a,\n)\n"""\n\n'
            'def helper():\n    if True:\n        return 1\n  return 2\n'))
        self.write("tests/test_a.py", (
            'def helper():\n    if True:\n        return 1\n  return 2\n\n\n'
            'from pkg import (\n    a,\n)\n'))
        self.onto_main()
        self.change_a("1  # touched")
        ok, out = self.gate()
        self.assertFalse(ok, out)
        self.assertIn("FAILED: tests/test_a.py imports a changed module", out)
        self.assertIn("IndentationError", out)

    def test_quoted_multiline_imports_after_lexer_errors_do_not_displace_an_importer(
            self):
        self.write("tests/test_00_dedent_then_quoted.py", (
            'def helper():\n    if True:\n        return 1\n  return 2\n\n'
            'DOC = """\nfrom pkg import (\n    a,\n)\n"""\n'))
        self.write("tests/test_00_dedent_on_quote.py", (
            'def helper():\n    if True:\n        return 1\n'
            '  DOC = """\nfrom pkg import (\n    a,\n)\n"""\n'))
        self.write("tests/test_00_unterminated_then_quoted.py", (
            'BROKEN = "unterminated\n'
            'DOC = """\nfrom pkg import (\n    a,\n)\n"""\n'))
        self.write("tests/test_00_unterminated_triple.py", (
            'DOC = """\nfrom pkg import (\n    a,\n)\n'))
        self.write("tests/test_00_broken_fstring_quoted.py", (
            'DOC = f"""\n}\nfrom pkg import (\n    a,\n)\n"""\n'))
        self.write("tests/test_00_same_line_triple_after_fstring_error.py", (
            'DOC = f"}" """\nfrom pkg import (\n    a,\n)\n"""\n'))
        self.write("tests/test_00_same_line_triple_after_num_error.py", (
            'DOC = 1_ """\nfrom pkg import (\n    a,\n)\n"""\n'))
        self.add_passing_importers()
        self.onto_main()
        self.change_a(2)
        ok, out = self.gate()
        self.assertFalse(ok, out)
        self.assertIn("test_a", self.ran())
        self.assertNotIn("test_00_", out)
        self.assertIn("FAIL: test_value (test_a.T.test_value)", out)

    def test_a_multiline_importer_recovers_after_midfile_lexer_errors(self):
        cases = (
            ("dedent_on_from",
             'def helper():\n    if True:\n        return 1\n'
             '  from pkg import (\n    a,\n)\n',
             "IndentationError"),
            ("unterminated_string",
             'BROKEN = "unterminated\nfrom pkg import (\n    a,\n)\n',
             "SyntaxError"),
            ("broken_triple_fstring",
             'BROKEN = f"""\n}\n"""\nfrom pkg import (\n    a,\n)\n',
             "SyntaxError"),
            ("fstring_then_multiline_string",
             'DOC = f"}" """\nhello\n"""\nfrom pkg import (\n    a,\n)\n',
             "SyntaxError"),
            ("fstring_glued_triple_quote",
             'DOC = f"}""""\nhello\n"""\nfrom pkg import (\n    a,\n)\n',
             "SyntaxError"),
            ("invalid_literal_then_multiline_string",
             'DOC = 1_ """\nhello\n"""\nfrom pkg import (\n    a,\n)\n',
             "SyntaxError"),
            ("line_continuation_then_multiline_string",
             'DOC = 1\\  """\nhello\n"""\nfrom pkg import (\n    a,\n)\n',
             "SyntaxError"),
            ("broken_fstring_expr_then_multiline_string",
             'DOC = f"{1_:#x}" """\nhello\n"""\nfrom pkg import (\n    a,\n)\n',
             "SyntaxError"),
            ("unterminated_string_in_triple_fstring_expr",
             'DOC = f"""{\n    "unterminated\n    """example"""\n}"""\n'
             'from pkg import (\n    a,\n)\n',
             "SyntaxError"),
        )
        for index, (label, source, error_kind) in enumerate(cases, 1):
            with self.subTest(case=label):
                self.write("tests/test_a.py", source)
                self.onto_main()
                self.change_a(f"1  # touch {index}")
                ok, out = self.gate()
                self.assertFalse(ok, out)
                self.assertIn(
                    "FAILED: tests/test_a.py imports a changed module", out)
                self.assertIn(error_kind, out)

    def test_a_shift_jis_multiline_importer_fails_the_gate(self):
        (self.wt / "tests/test_00_sjis_quoted.py").write_bytes((
            '# -*- coding: shift_jis -*-\n'
            'import unittest\n'
            'import pkg.b\n'
            'LABEL = "ソ"\n'
            'EXAMPLE = """\nfrom pkg import (\n    a,\n)\n"""\n\n\n'
            'class T(unittest.TestCase):\n'
            '    def test_value(self):\n'
            f'        with open({str(self.log)!r}, "a") as log:\n'
            '            log.write("sjis_quoted\\n")\n'
            '        self.assertEqual(pkg.b.VALUE, 1)\n'
        ).encode("shift_jis"))
        (self.wt / "tests/test_a.py").write_bytes((
            '# -*- coding: shift_jis -*-\n'
            '"""ソ"""\n'
            'import unittest\n'
            'from pkg import (\n'
            '    a,\n'
            ')\n\n\n'
            'class T(unittest.TestCase):\n'
            '    """check value"""\n'
            '    def test_value(self):\n'
            f'        with open({str(self.log)!r}, "a") as log:\n'
            '            log.write("test_a\\n")\n'
            '        self.assertEqual(a.VALUE, 1)\n'
        ).encode("shift_jis"))
        self.onto_main()
        self.change_a(2)
        ok, out = self.gate()
        self.assertFalse(ok, out)
        self.assertEqual(set(self.ran()), {"test_a", "test_unrelated"})
        self.assertIn("FAILED: tests/test_a.py imports a changed module", out)

    def test_a_unicode_escape_surrogate_before_a_multiline_importer_fails_the_gate(
            self):
        (self.wt / "tests/test_00_surrogate_quoted.py").write_bytes(
            b'# coding: unicode_escape\n'
            b'DOC = """\\ud800\n'
            b'from pkg import (\n'
            b'    a,\n'
            b')\n'
            b'"""\n'
        )
        (self.wt / "tests/test_a.py").write_bytes(
            b'# coding: unicode_escape\n'
            b'X = "\\ud800"\n'
            b'from pkg import (\n'
            b'    a,\n'
            b')\n'
        )
        self.onto_main()
        self.change_a("1  # touched")
        ok, out = self.gate()
        self.assertFalse(ok, out)
        self.assertIn("FAILED: tests/test_a.py imports a changed module", out)
        self.assertNotIn("test_00_surrogate_quoted", out)
        self.assertIn("SyntaxError", out)

    def test_a_utf8_bom_first_line_multiline_importer_fails_the_gate(self):
        (self.wt / "tests/test_a.py").write_bytes(b"\xef\xbb\xbf" + (
            "from pkg import (\n"
            "    a,\n"
            ")\n"
            "import unittest\n\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_value(self):\n"
            f"        with open({str(self.log)!r}, 'a') as log:\n"
            "            log.write('test_a\\n')\n"
            "        self.assertEqual(a.VALUE, 1)\n"
        ).encode("utf-8"))
        self.onto_main()
        self.change_a(2)
        ok, out = self.gate()
        self.assertFalse(ok, out)
        self.assertEqual(set(self.ran()), {"test_a", "test_unrelated"})
        self.assertIn("FAILED: tests/test_a.py imports a changed module", out)

    def test_a_latin1_multiline_importer_of_a_non_ascii_package_fails_the_gate(self):
        self.write("café/__init__.py", "")
        self.write("café/a.py", "VALUE = 1\n")
        (self.wt / "tests/test_00_latin1_quoted.py").write_bytes((
            "# -*- coding: latin-1 -*-\n"
            "import unittest\n"
            "import pkg.b\n"
            'DOC = """\nfrom café import (\n    a,\n)\n"""\n\n\n'
            "class T(unittest.TestCase):\n"
            "    def test_value(self):\n"
            f"        with open({str(self.log)!r}, 'a') as log:\n"
            "            log.write('latin1_quoted\\n')\n"
            "        self.assertEqual(pkg.b.VALUE, 1)\n"
        ).encode("latin-1"))
        (self.wt / "tests/test_a.py").write_bytes((
            "# -*- coding: latin-1 -*-\n"
            "import unittest\n"
            "from café import (\n"
            "    a,\n"
            ")\n\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_value(self):\n"
            f"        with open({str(self.log)!r}, 'a') as log:\n"
            "            log.write('test_a\\n')\n"
            "        self.assertEqual(a.VALUE, 1)\n"
        ).encode("latin-1"))
        self.onto_main()
        self.write("café/a.py", "VALUE = 2\n")
        self.git("commit", "-q", "-am", "change café.a")
        ok, out = self.gate()
        self.assertFalse(ok, out)
        self.assertEqual(set(self.ran()), {"test_a", "test_unrelated"})
        self.assertIn("FAILED: tests/test_a.py imports a changed module", out)

    def test_a_multiline_importer_after_a_cr_terminated_comment_fails_the_gate(self):
        body = (
            "class T(unittest.TestCase):\n"
            "    def test_value(self):\n"
            f"        with open({str(self.log)!r}, 'a') as log:\n"
            "            log.write('test_a\\n')\n"
            "        self.assertEqual(a.VALUE, 1)\n"
        )
        cases = (
            ("cr_after_comment",
             "import unittest\nfrom pkg import (\n"
             "    b,  # noqa: E402\r    a,\n)\n\n\n" + body),
            ("cr_before_from_and_after_comment",
             "import unittest\rX = 1\nfrom pkg import (\n"
             "    b,  # noqa: E402\r    a,\n)\n\n\n" + body),
            ("cr_only_file",
             ("# header\rimport unittest\rfrom pkg import (\r"
              "    b,  # noqa: E402\r    a,\r)\r\r\r"
              + body.replace("\n", "\r"))),
        )
        for index, (label, source) in enumerate(cases, 2):
            with self.subTest(case=label):
                self.log.write_text("")
                (self.wt / "tests/test_a.py").write_bytes(source.encode("utf-8"))
                self.onto_main()
                self.change_a(index)
                ok, out = self.gate()
                self.assertFalse(ok, out)
                self.assertEqual(set(self.ran()), {"test_a", "test_unrelated"})
                self.assertIn("FAILED: tests/test_a.py imports a changed module", out)

    def test_quoted_single_line_imports_after_bare_cr_do_not_displace_an_importer(
            self):
        for name, label, quoted in (
            ("test_00_cr_quoted_import", "cr_import",
             'DOC = """hello\rimport pkg.a\r"""\n'
             "OTHER = '''\nhello\rimport pkg.a as a\n'''\n"),
            ("test_00_cr_quoted_from", "cr_from",
             'DOC = """hello\rfrom pkg import a\r"""\n'
             'INLINE = """\nhello\rfrom pkg.a import VALUE\n"""\n'
             "CLOSED = '''hello\rfrom pkg import (a)\r'''\n"),
        ):
            (self.wt / f"tests/{name}.py").write_bytes((
                "import unittest\nimport pkg.b\n" + quoted + "\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_value(self):\n"
                f"        with open({str(self.log)!r}, 'a') as log:\n"
                f"            log.write({label!r} + '\\n')\n"
                "        self.assertEqual(pkg.b.VALUE, 1)\n"
            ).encode("utf-8"))
        self.add_passing_importers()
        self.onto_main()
        self.change_a(2)
        ok, out = self.gate()
        self.assertFalse(ok, out)
        self.assertIn("test_a", self.ran())
        self.assertNotIn("cr_import", self.ran())
        self.assertNotIn("cr_from", self.ran())
        self.assertIn("FAIL: test_value (test_a.T.test_value)", out)

    def test_unterminated_string_in_fstring_expr_does_not_expose_nested_cr_import(
            self):
        for name, content in (
            ("test_00_fstring_expr_cr_import",
             b'DOC = f"""{\n'
             b'    "unterminated\n'
             b'    """example\rimport pkg.a\r"""\n'
             b'}"""\n'),
            ("test_00_nested_fstring_expr_cr_import",
             b'DOC = f"""{\n'
             b'    f"{\n'
             b"        'unterminated\n"
             b'        """example\rimport pkg.a\r"""\n'
             b'    }"\n'
             b'    """other\rimport pkg.a\r"""\n'
             b'}"""\n'),
        ):
            (self.wt / f"tests/{name}.py").write_bytes(content)
        self.add_passing_importers()
        self.onto_main()
        self.change_a(2)
        ok, out = self.gate()
        self.assertFalse(ok, out)
        self.assertIn("test_a", self.ran())
        self.assertNotIn("test_00_", out)
        self.assertIn("FAIL: test_value (test_a.T.test_value)", out)

    def test_unreachable_statements_after_lexer_errors_keep_frozen_base_importers(
            self):
        cases = (
            ("unclosed_fstring_before_from_pkg_a",
             'X = f"{1\nfrom pkg.a import (\n    VALUE,\n)\n'),
            ("unclosed_triple_fstring_before_from_pkg_a",
             'X = f"""{1\n"""\nfrom pkg.a import (\n    VALUE,\n)\n'),
            ("unterminated_backslash_string_before_from_pkg_a",
             'X = "abc \\\nfrom pkg.a import (\n    VALUE,\n)\n'),
            ("unclosed_fstring_before_inline_from_pkg",
             'X = f"{1\nfrom pkg import (a,\n    b,\n)\n'),
            ("unterminated_triple_before_from_pkg_a",
             'DOC = """\nfrom pkg.a import (\n    VALUE,\n)\n'),
            ("unclosed_fstring_closed_later_before_from_pkg_a",
             'X = f"{1\nfrom pkg.a import (\n    VALUE,\n)\nY = 1}"\n'),
            ("cr_before_unterminated_triple_and_from_pkg_a",
             'X = 1\rY = 2\nDOC = """\nfrom pkg.a import (\n    VALUE,\n)\n'),
            ("indent_and_vtab_before_from_pkg_a",
             'if True:\n \x0bfrom pkg.a import (\n    VALUE,\n)\n'),
        )
        for index, (label, source) in enumerate(cases, 1):
            with self.subTest(case=label):
                (self.wt / "tests/test_a.py").write_bytes(source.encode("utf-8"))
                self.onto_main()
                self.change_a(f"1  # touch {index}")
                ok, out = self.gate()
                self.assertFalse(ok, out)
                self.assertIn(
                    "FAILED: tests/test_a.py imports a changed module", out)
                self.assertIn("SyntaxError", out)

    def test_unterminated_string_with_cr_prefixed_import_keeps_the_gate_green(self):
        (self.wt / "tests/test_a.py").unlink()
        for name, content in (
            ("test_00_unterminated_cr_import",
             b'DOC = """hello\n\rimport pkg.a\r\n'),
            ("test_00_unterminated_cr_from",
             b'DOC = """hello\n\rfrom pkg import a\r\n'),
            ("test_00_unterminated_cr_open_from",
             b'DOC = """hello\n\rfrom pkg.a import (\r\n    VALUE,\n)\n'),
        ):
            (self.wt / f"tests/{name}.py").write_bytes(content)
        self.onto_main()
        self.change_a("1  # touched")
        ok, out = self.gate()
        self.assertTrue(ok, out)
        self.assertEqual(self.ran(), ["test_unrelated"])

    def test_a_relative_multiline_importer_without_space_before_import_fails_the_gate(
            self):
        (self.wt / "tests/test_a.py").unlink()
        self.write("pkg/sub/__init__.py", "")
        cases = (
            ("dot_import_space_paren", "pkg/test_relative.py",
             "from .import (\n    a,\n)"),
            ("dot_import_paren", "pkg/test_relative.py",
             "from .import(\n    a,\n)"),
            ("from_dot_import", "pkg/test_relative.py",
             "from.import (\n    a,\n)"),
            ("double_dot_import", "pkg/sub/test_relative.py",
             "from ..import (\n    a,\n)"),
        )
        for index, (label, path, import_stmt) in enumerate(cases, 2):
            with self.subTest(case=label):
                for stale in ("pkg/test_relative.py", "pkg/sub/test_relative.py"):
                    (self.wt / stale).unlink(missing_ok=True)
                self.write(path, (
                    f"import unittest\n{import_stmt}\n\n\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_value(self):\n"
                    "        self.assertEqual(a.VALUE, 1)\n"))
                self.onto_main()
                self.change_a(index)
                ok, out = self.gate()
                self.assertFalse(ok, out)
                self.assertIn(f"FAILED: {path} imports a changed module", out)
                self.assertIn("FAIL: test_value", out)

    def test_unicode_escape_line_shifts_preserve_unreached_fallback_and_skip_quoted(
            self):
        (self.wt / "tests/test_00_unicode_escape_quoted_expanded.py").write_bytes(
            b'# coding: unicode_escape\n'
            b'X = """a\\nb\\nc"""\n'
            b'DOC = """\n'
            b'from pkg.a import (\n'
            b'    VALUE,\n'
            b')\n'
            b'"""\n'
        )
        (self.wt / "tests/test_00_unicode_escape_quoted_collapsed.py").write_bytes(
            b'# coding: unicode_escape\n'
            b'X = "a\\\n'
            b'b\\\n'
            b'c\\\n'
            b'd\\\n'
            b'e"\n'
            b'DOC = """\n'
            b'from pkg.a import (\n'
            b'    VALUE,\n'
            b')\n'
            b'"""\n'
        )
        (self.wt / "tests/test_a.py").write_bytes(
            b'# coding: unicode_escape\n'
            b'X = """a\\nb\\nc"""\n'
            b'DOC = """\n'
            b'from pkg.a import (\n'
            b'    VALUE,\n'
            b')\n'
        )
        self.onto_main()
        self.change_a("1  # touched")
        ok, out = self.gate()
        self.assertFalse(ok, out)
        self.assertIn("FAILED: tests/test_a.py imports a changed module", out)
        self.assertNotIn("test_00_unicode_escape_", out)
        self.assertIn("SyntaxError", out)

    def test_multiline_errortoken_keeps_frozen_base_importer_while_string_skips_it(
            self):
        self.add_test(
            "test_00_backslash_quoted", "pkg.b", label="backslash_quoted",
            preamble='X = "abc \\\nfrom pkg.a import ("\n')
        broken = 'X = "abc \\\nfrom pkg.a import (\n    VALUE,\n)\n'
        (self.wt / "tests/test_a.py").write_bytes(broken.encode("utf-8"))
        self.onto_main()
        self.change_a("1  # touched")

        real_generate_tokens = tokenize.generate_tokens
        py311_tokens = (
            tokenize.TokenInfo(tokenize.NAME, "X", (1, 0), (1, 1), 'X = "abc \\\n'),
            tokenize.TokenInfo(tokenize.OP, "=", (1, 2), (1, 3), 'X = "abc \\\n'),
            tokenize.TokenInfo(
                tokenize.ERRORTOKEN, '"abc \\\nfrom pkg.a import (\n',
                (1, 4), (2, 20), 'X = "abc \\\nfrom pkg.a import (\n'),
            tokenize.TokenInfo(tokenize.INDENT, "    ", (3, 0), (3, 4), "    VALUE,\n"),
            tokenize.TokenInfo(tokenize.NAME, "VALUE", (3, 4), (3, 9), "    VALUE,\n"),
            tokenize.TokenInfo(tokenize.OP, ",", (3, 9), (3, 10), "    VALUE,\n"),
            tokenize.TokenInfo(
                tokenize.NEWLINE, "\n", (3, 10), (3, 11), "    VALUE,\n"),
            tokenize.TokenInfo(tokenize.DEDENT, "", (4, 0), (4, 0), ")\n"),
            tokenize.TokenInfo(tokenize.OP, ")", (4, 0), (4, 1), ")\n"),
            tokenize.TokenInfo(tokenize.NEWLINE, "\n", (4, 1), (4, 2), ")\n"),
            tokenize.TokenInfo(tokenize.ENDMARKER, "", (5, 0), (5, 0), ""),
        )

        def generate_tokens_311(readline):
            text = "".join(iter(readline, ""))
            if text == broken:
                yield from py311_tokens
                return
            yield from real_generate_tokens(io.StringIO(text).readline)

        with patch.object(tokenize, "generate_tokens",
                          side_effect=generate_tokens_311):
            ok, out = self.gate()
        self.assertFalse(ok, out)
        self.assertIn("FAILED: tests/test_a.py imports a changed module", out)
        self.assertIn("SyntaxError", out)
        self.assertNotIn("backslash_quoted", self.ran())

    def test_moving_head_after_grep_still_reads_the_searched_commits_blobs(self):
        self.add_test("test_a", "a", import_stmt="from pkg import (\n    a,\n)")
        self.onto_main()
        self.change_a(2)
        self.git("checkout", "-q", "-b", "next_commit")
        self.write("tests/test_a.py", "import unittest\n")
        self.git("commit", "-q", "-am", "drop importer on next commit")
        moved_to = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=self.wt, text=True).strip()
        self.git("checkout", "-q", "task")

        real_run = subprocess.run
        moved = False

        def move_head_after_grep(*args, **kwargs):
            nonlocal moved
            result = real_run(*args, **kwargs)
            if not moved and args and args[0][:2] == ["git", "grep"]:
                moved = True
                real_run(["git", "update-ref", "HEAD", moved_to],
                         cwd=self.wt, check=True, capture_output=True)
            return result

        with patch.object(subprocess, "run", side_effect=move_head_after_grep):
            ok, out = self.gate()
        self.assertTrue(moved)
        self.assertFalse(ok, out)
        self.assertEqual(set(self.ran()), {"test_a", "test_unrelated"})
        self.assertIn("FAILED: tests/test_a.py imports a changed module", out)

    def test_unclosed_multiline_imports_ignore_continuations_and_keep_header_matches(
            self):
        (self.wt / "tests/test_a.py").unlink()
        for name, source in (
            ("test_00_unclosed_assign", "from pkg import (\n    b,\n\na = 42\n"),
            ("test_00_unclosed_call", "from pkg import (\n    b,\n\na = foo()\n"),
            ("test_00_unclosed_before_other",
             "from pkg import (\n    b,\nfrom other import (\n    a,\n)\n"),
        ):
            self.write(f"tests/{name}.py", source)
        self.onto_main()
        self.change_a("1  # touched")
        ok, out = self.gate()
        self.assertTrue(ok, out)
        self.assertEqual(self.ran(), ["test_unrelated"])

        for stale in ("test_00_unclosed_assign", "test_00_unclosed_call",
                      "test_00_unclosed_before_other"):
            (self.wt / f"tests/{stale}.py").unlink()
        for index, (label, source, changed_path) in enumerate((
            ("module_in_header",
             "from pkg.a import (\n    VALUE,\n\nc = 42\n", "pkg/a.py"),
            ("name_in_header",
             "from pkg import (a,\n    b,\n\nc = 42\n", "pkg/a.py"),
            ("package_in_header",
             "from pkg import (\n    b,\n\na = 42\n", "pkg/__init__.py"),
        ), 1):
            with self.subTest(case=label):
                self.write("tests/test_a.py", source)
                self.onto_main()
                self.write(changed_path, f"VALUE = {index}  # touch\n")
                self.git("commit", "-q", "-am", f"change {changed_path}")
                ok, out = self.gate()
                self.assertFalse(ok, out)
                self.assertIn(
                    "FAILED: tests/test_a.py imports a changed module", out)
                self.assertIn("SyntaxError", out)

    def test_a_combining_mark_multiline_importer_fails_the_gate(self):
        self.write("क़/__init__.py", "")
        self.write("क़/a.py", "VALUE = 1\n")
        self.write("pkg/क़/__init__.py", "")
        self.write("pkg/क़/a.py", "VALUE = 1\n")
        self.add_test("test_00_quoted_combining", "pkg.b", label="quoted_combining",
                      preamble='DOC = """\nfrom क़ import (\n    a,\n)\n"""\n')
        cases = (
            ("combining_mark", "tests", "test_a", "क़/a.py",
             "from क़ import (\n    a,\n)"),
            ("nfkc_equivalent", "tests", "test_a", "क़/a.py",
             "from \u0958 import (\n    a,\n)"),
            ("relative_combining_mark", "pkg", "test_rel", "pkg/क़/a.py",
             "from .क़ import (\n    a,\n)"),
        )
        for index, (label, directory, name, changed_path, import_stmt) in enumerate(
                cases, 2):
            with self.subTest(case=label):
                self.log.write_text("")
                (self.wt / "tests/test_a.py").unlink(missing_ok=True)
                (self.wt / "pkg/test_rel.py").unlink(missing_ok=True)
                self.add_test(name, "a", directory=directory, import_stmt=import_stmt)
                self.onto_main()
                self.write(changed_path, f"VALUE = {index}\n")
                self.git("commit", "-q", "-am", f"change {changed_path} {index}")
                ok, out = self.gate()
                self.assertFalse(ok, out)
                self.assertEqual(set(self.ran()), {name, "test_unrelated"})
                self.assertIn(
                    f"FAILED: {directory}/{name}.py imports a changed module", out)

    def test_many_unfinished_multiline_headers_scan_lines_linearly(self):
        from collections.abc import Sequence

        from holophyte.review import blast_radius

        class CountingLines(Sequence):
            def __init__(self, items):
                self._items = list(items)
                self.reads = 0

            def __len__(self):
                return len(self._items)

            def __getitem__(self, key):
                value = self._items[key]
                self.reads += len(value) if isinstance(key, slice) else 1
                return value

        (self.wt / "tests/test_a.py").unlink()
        self.write("tests/test_unfinished.py", "from pkg import (\n    b,\n" * 400)
        self.onto_main()
        self.change_a("1  # touched")

        real_source_lines = blast_radius._source_lines
        observed = []

        def counting_source_lines(pieces):
            lines, lf_start = real_source_lines(pieces)
            counted = CountingLines(lines)
            observed.append(counted)
            return counted, lf_start

        with patch.object(blast_radius, "_source_lines",
                          side_effect=counting_source_lines):
            ok, out = self.gate()
        self.assertTrue(ok, out)
        self.assertEqual(self.ran(), ["test_unrelated"])
        self.assertEqual(len(observed), 1)
        self.assertEqual(len(observed[0]), 800)
        self.assertLess(observed[0].reads, len(observed[0]) * 10)

    def test_blob_read_failure_keeps_direct_and_header_importers(self):
        self.write("tests/test_0_header.py", (
            "import unittest\nfrom pkg.a import (\n    VALUE,\n)\n\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_value(self):\n"
            f"        with open({str(self.log)!r}, 'a') as log:\n"
            "            log.write('header\\n')\n"
            "        self.assertEqual(VALUE, 2)\n"))
        self.add_test("test_multi", "a", import_stmt="from pkg import (\n    a,\n)")
        self.onto_main()
        self.change_a(2)
        real_run = subprocess.run

        def fail_cat_file(*args, **kwargs):
            if args and args[0][:2] == ["git", "cat-file"]:
                raise subprocess.CalledProcessError(128, args[0], b"", b"bad object")
            return real_run(*args, **kwargs)

        with patch.object(subprocess, "run", side_effect=fail_cat_file):
            ok, out = self.gate()
        self.assertFalse(ok, out)
        self.assertEqual(set(self.ran()), {"header", "test_a", "test_unrelated"})
        self.assertIn("FAIL: test_value (test_a.T.test_value)", out)

    def test_malformed_multiline_imports_ignore_continuations_and_keep_header_matches(
            self):
        (self.wt / "tests/test_a.py").unlink()
        for name, source in (
            ("test_00_backslash_close", "from pkg import (\n    a,\n    \\)\n"),
            ("test_00_extra_close", "from pkg import (\n    a,\n))\n"),
            ("test_00_missing_comma", "from pkg import (\n    a b,\n)\n"),
            ("test_00_dangling_as", "from pkg import (\n    a as,\n)\n"),
            ("test_00_trailing_backslash", "from pkg import (\n    a,\n) \\\nx = 1\n"),
        ):
            self.write(f"tests/{name}.py", source)
        self.add_test("test_valid_cont", "a", label="valid_cont", import_stmt=(
            "from pkg import (\n    b, \\\n    a as a,\n); X = 1"))
        self.onto_main()
        self.change_a("1  # touched")
        ok, out = self.gate()
        self.assertTrue(ok, out)
        self.assertEqual(self.ran(), ["test_unrelated", "valid_cont"])

        (self.wt / "tests/test_valid_cont.py").unlink()
        for stale in ("test_00_backslash_close", "test_00_extra_close",
                      "test_00_missing_comma", "test_00_dangling_as",
                      "test_00_trailing_backslash"):
            (self.wt / f"tests/{stale}.py").unlink()
        self.write("tests/test_a.py", "from pkg import (a,\n    b,\n    \\)\n")
        self.onto_main()
        self.change_a("1  # header kept")
        ok, out = self.gate()
        self.assertFalse(ok, out)
        self.assertIn("FAILED: tests/test_a.py imports a changed module", out)
        self.assertIn("SyntaxError", out)

    def test_unicode_alias_rules_accept_combining_marks_and_skip_invalid_identifiers(
            self):
        self.write("pkg/__init__.py", "from\u0301 = 1\n")
        self.write("tests/test_00_invalid_alias.py", (
            "from pkg import (\n    a as b\u00b2,\n)\n"))
        self.add_test("test_a", "a\u0301", import_stmt=(
            "from pkg import (\n    from\u0301,\n    a as a\u0301,\n)"))
        self.onto_main()
        self.change_a(2)

        real_generate_tokens = tokenize.generate_tokens

        def py311_combining_split(readline):
            for tok in real_generate_tokens(readline):
                if tok.type == tokenize.NAME and "\u0301" in tok.string:
                    head, _, tail = tok.string.partition("\u0301")
                    line, col = tok.start
                    yield tokenize.TokenInfo(
                        tokenize.NAME, head, (line, col),
                        (line, col + len(head)), tok.line)
                    yield tokenize.TokenInfo(
                        tokenize.ERRORTOKEN, "\u0301" + tail,
                        (line, col + len(head)), tok.end, tok.line)
                else:
                    yield tok

        with patch.object(tokenize, "generate_tokens",
                          side_effect=py311_combining_split):
            ok, out = self.gate()
        self.assertFalse(ok, out)
        self.assertEqual(set(self.ran()), {"test_a", "test_unrelated"})
        self.assertIn("FAILED: tests/test_a.py imports a changed module", out)
        self.assertIn("FAIL: test_value (test_a.T.test_value)", out)
        self.assertNotIn("test_00_invalid_alias", out)


class MergeLockTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "repo").mkdir()
        home = patch.dict(os.environ, {"HOLOPHYTE_HOME": str(root / "home")})
        home.start()
        self.addCleanup(home.stop)
        holophyte.config.project.state_dir(root / "repo").mkdir(parents=True)
        self.project = holophyte.config.project.Project.locate(root / "repo")

    def test_the_second_gate_waits_for_the_first_to_release(self):
        """Two runs reach the gate together: one holds the lock while the
        other polls, and the second enters only after the first has left."""
        first_in = threading.Event()
        spans = {}

        def gate(run_id, hold):
            with holophyte.loop.gates.merge_lock(self.project, run_id, wait=10,
                                            poll=0.01):
                entered = time.monotonic()
                if run_id == 1:
                    first_in.set()
                time.sleep(hold)
                spans[run_id] = (entered, time.monotonic())

        one = threading.Thread(target=gate, args=(1, 0.3))
        two = threading.Thread(target=gate, args=(2, 0.0))
        one.start()
        self.assertTrue(first_in.wait(5))
        two.start()
        one.join(5)
        two.join(5)

        self.assertEqual(sorted(spans), [1, 2])
        self.assertGreaterEqual(spans[2][0], spans[1][1])
        self.assertFalse(holophyte.loop.gates.merge_lock_path(self.project).exists())

    def test_a_lock_held_past_the_bound_names_its_holder(self):
        path = holophyte.loop.gates.merge_lock_path(self.project)
        path.write_text(f"7 {time.time():.3f}\n")

        with self.assertRaises(holophyte.loop.gates.MergeLockHeld) as caught:
            with holophyte.loop.gates.merge_lock(self.project, 8, wait=0.05, poll=0.01):
                self.fail("the gate entered under another run's lock")

        self.assertIn("run 7", str(caught.exception))
        self.assertIsInstance(caught.exception, holophyte.loop.gates.InfraFailure)
        self.assertEqual(holophyte.loop.gates.read_merge_lock(path)[0], 7)


class BaselineTests(LoopFixture):
    def test_failed_baseline_records_both_sources_before_review(self):
        self.configure('[verify]\nalways = ["echo baseline-broke; exit 7"]\n')
        output = self.main_output(Commit("candidate"), APPROVE, Commit("fix"),
                                  Commit("self-check fix"), APPROVE,
                                  Commit("last fix"), Commit("last self-check fix"))
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("failed",)])
        self.assertIn("baseline-broke", output)
        rows = json.loads(self.read(
            "SELECT verificationResults FROM reviewRounds ORDER BY id LIMIT 1")[0][0])
        self.assertEqual([(r["source"], r["exitCode"]) for r in rows],
                         [("ticket", 0), ("baseline", 1)])
        self.assertEqual(rows[1]["tier"], "always")

    def test_verify_config_document_rejects_bad_shapes(self):
        from holophyte.config.checks import check_document
        for setting in ('always = "true"', 'before_merge = [1]',
                        'always = [" "]', 'timeout_sec = 0',
                        'timeout_sec = true', 'timeout_sec = inf',
                        'timeot_sec = 30'):
            with self.subTest(setting=setting):
                self.configure('[verify]\n' + setting + '\n')
                with self.assertRaisesRegex(SystemExit, r"\[verify\]"):
                    check_document(self.project)
        self.configure('[verify]\nalways = ["missing-program"]\n'
                       'before_merge = ["exit 1"]\ntimeout_sec = 12\n')
        check_document(self.project)


class BaselineBriefTests(unittest.TestCase):
    def test_baseline_only_success_and_failure_are_visible_to_reviewer(self):
        from holophyte.loop.review_round import _verify_brief
        with tempfile.TemporaryDirectory() as wt:
            target = type("Project", (), {"config": lambda self: {
                "verify": {"always": ["echo baseline-detail"]}}})()
            for command, ok_expected in (("echo baseline-detail", True),
                                         ("echo baseline-detail; exit 1", False)):
                with self.subTest(command=command):
                    with patch.object(target, "config", return_value={
                            "verify": {"always": [command]}}):
                        ok, out = holophyte.loop.gates.with_baseline(
                            target, wt, "", True, "")
                    self.assertEqual(ok, ok_expected)
                    brief = _verify_brief("", ok, out)
                    self.assertIn("(1 commands)", brief)
                    self.assertIn("PASSED" if ok else "FAILED", brief)
                    self.assertIn("baseline-detail", brief)
            self.assertEqual(_verify_brief("", True, ""), "")


class IsolatedVerifyTests(unittest.TestCase):
    def setUp(self):
        from types import SimpleNamespace

        from holophyte.isolation.isolation_git import git

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.dict(os.environ,
                                     HOLOPHYTE_HOME=str(self.root / 'state')))
        main = self.root / 'main'
        main.mkdir()
        git(main, 'init', '-q', '-b', 'main')
        git(main, 'config', 'user.name', 'Configured Author')
        git(main, 'config', 'user.email', 'author@example.test')
        git(main, 'commit', '--allow-empty', '-qm', 'base')
        self.wt = self.root / 'worktree'
        git(main, 'worktree', 'add', '-qb', 'task', str(self.wt))
        self.outside = self.root / 'host-only'
        self.outside.write_text('host secret')
        self.config = {'agents': {'implementer_isolation': 'container'}}
        self.target = SimpleNamespace(path=main, config=lambda: self.config)

    def test_verify_and_baseline_cannot_read_host_file(self):
        from holophyte.isolation import launcher
        from holophyte.loop import gates
        command = f'cat {self.outside}'
        self.config['verify'] = {'always': [command]}

        def filesystem_runner(argv, cwd, timeout, *, env):
            mounts = [argv[i + 1] for i, v in enumerate(argv) if v == '--volume']
            self.assertEqual(len(mounts), 2)
            cache, cache_destination, _ = mounts[1].split(':')
            self.assertEqual(cache_destination, launcher.CACHE)
            self.assertTrue(Path(cache).is_relative_to(
                holophyte.config.project.state_dir(self.target.path).resolve()))
            source, destination, mode = mounts[0].split(':')
            workspace = Path(source).resolve()
            self.assertTrue(workspace.is_dir())
            self.assertTrue(workspace.is_relative_to(
                holophyte.config.project.state_dir(self.target.path).resolve()))
            self.assertNotEqual(workspace, self.wt.resolve())
            self.assertEqual(Path(cwd).resolve(), workspace)
            self.assertEqual((destination, mode), ('/workspace', 'rw'))
            self.assertFalse(workspace.is_relative_to(Path.home().resolve()))
            self.assertFalse(self.outside.resolve().is_relative_to(workspace))
            self.assertIn('--workdir=/workspace', argv)
            self.assertEqual(argv[-3:], ['/bin/sh', '-c', command])
            self.assertNotIn('HOST_SECRET', env)
            # The fake container resolves absolute paths only through its mounts.
            path = Path(argv[-1].removeprefix('cat '))
            for mount in mounts:
                source, destination, _ = mount.split(':')
                if path.is_relative_to(destination):
                    return 0, (Path(source) / path.relative_to(destination)).read_text()
            return 1, f'cat: {path}: No such file or directory\n'

        with (patch.object(launcher, 'image_ready'),
              patch.object(launcher.review_runner, '_remove_container'),
              patch.dict(os.environ, HOST_SECRET='private'),
              patch.object(launcher, 'run_capped',
                           side_effect=filesystem_runner) as run):
            ok, out = gates.run_verify(command, self.wt, project=self.target,
                                       rerun=False)
            self.assertFalse(ok)
            ok, recorded = gates.with_baseline(self.target, self.wt, command, ok, out)
            self.assertIn('No such file', recorded.results[0]['output'])
            self.assertEqual(recorded.results[0]['exitCode'], 1)
            ok, baseline = gates.run_baseline(self.target, self.wt, 'always')
            self.assertFalse(ok)
            self.assertIn('No such file', baseline.results[0]['output'])
            self.assertEqual(run.call_count, 2)

    def test_timeout_removes_named_container_and_preserves_output(self):
        import subprocess

        from holophyte.isolation import launcher
        from holophyte.loop import gates
        expired = subprocess.TimeoutExpired('docker', 3, output='started\n')
        with (patch.object(launcher, 'image_ready'),
              patch.object(launcher.review_runner, '_remove_container') as remove,
              patch.object(launcher, 'run_capped', side_effect=expired) as run):
            ok, out = gates.run_verify('sleep 20', self.wt, timeout=3,
                                       project=self.target)
        self.assertFalse(ok)
        self.assertIn('started', out)
        self.assertIn('timed out', out.lower())
        names = [call.args[0][call.args[0].index('--name') + 1]
                 for call in run.call_args_list]
        self.assertEqual(remove.call_args_list,
                         [((name,), {'env': {'PATH': os.defpath}}) for name in names])

    def test_none_preserves_runner_call(self):
        from holophyte.loop import gates
        for agents in ({}, {'implementer_isolation': 'none'}):
            self.config['agents'] = agents
            with patch.object(gates, 'run_capped', return_value=(0, 'done')) as run:
                self.assertEqual(gates.run_verify('echo done', self.wt, timeout=17,
                                                 project=self.target), (True, 'done'))
            run.assert_called_once_with('echo done', self.wt, 17)

    @unittest.skipUnless(os.environ.get('HOLOPHYTE_TEST_DOCKER') == '1',
                         'set HOLOPHYTE_TEST_DOCKER=1 for container integration')
    def test_real_container_cannot_read_host_file(self):
        import shutil
        import subprocess

        from holophyte.loop import gates
        if not shutil.which('docker') or subprocess.run(
                ['docker', 'info'], capture_output=True).returncode:
            self.skipTest('Docker unavailable')
        ok, out = gates.run_verify(f'cat {self.outside}', self.wt, project=self.target)
        self.assertFalse(ok)
        self.assertIn('No such file', out)
        self.assertNotIn('host secret', out)


class TestRemovalTests(LoopFixture):
    TWO_TESTS = "def test_a():\n    pass\n\n\ndef test_b():\n    pass\n"

    def verify_after(self, body, in_scope, moved_to=None):
        (self.target / "tests" / "test_other.py").write_text(self.TWO_TESTS)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "two tests")
        base = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "-b", "task")
        (self.target / "tests" / "test_other.py").write_text(body)
        if moved_to:
            self.git("mv", "tests/test_other.py", moved_to)
        self.git("commit", "-q", "-am", "candidate")
        ticket = f"# Change\n\n## In scope\n\n- `{in_scope}`\n"
        return holophyte.loop.review_round._verify(
            self.project, None, None, 0, self.target, base, ticket, "true", [], 1)

    def test_a_test_deleted_outside_the_in_scope_list_fails_verify(self):
        ok, out = self.verify_after("def test_a():\n    pass\n",
                                    "holophyte/thing.py")
        self.assertFalse(ok)
        self.assertIn("tests removed outside the ticket's scope: "
                      "tests/test_other.py (2 before, 1 after)", out)
        self.assertIn(1, [row["exitCode"] for row in out.results])

    def test_a_test_deleted_from_an_in_scope_file_passes(self):
        ok, out = self.verify_after("def test_a():\n    pass\n",
                                    "tests/test_other.py")
        self.assertTrue(ok, out)

    def test_a_renamed_test_outside_the_in_scope_list_passes(self):
        ok, out = self.verify_after(self.TWO_TESTS.replace("test_b", "test_c"),
                                    "holophyte/thing.py")
        self.assertTrue(ok, out)

    def test_a_test_file_moved_to_a_non_test_path_fails_verify(self):
        ok, out = self.verify_after(self.TWO_TESTS, "holophyte/thing.py",
                                    moved_to="other.py")
        self.assertFalse(ok)
        self.assertIn("tests removed outside the ticket's scope: "
                      "tests/test_other.py (2 before, 0 after)", out)


if __name__ == "__main__":
    unittest.main()
