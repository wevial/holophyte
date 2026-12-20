"""A review turn hitting ReviewBoundaryError falls back once without switching."""
import contextlib
import io
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from sweep_fixture import SweepTestCase  # noqa: E402

from holophyte.agents import probes, roles  # noqa: E402
from holophyte.agents.agent_routes import reset, routes  # noqa: E402
from holophyte.loop.gates import InfraFailure, sh  # noqa: E402
from holophyte.review import review_runner  # noqa: E402

DOCKER = """#!/bin/sh
case "$1" in
  run)
    n=$(( $(cat "$REVIEW_TURNS/count" 2>/dev/null || echo 0) + 1 ))
    echo "$n" > "$REVIEW_TURNS/count"
    if [ -e "$REVIEW_TURNS/$n.exit1" ]; then
      exit 1
    fi
    cat "$REVIEW_TURNS/$n"
    echo "PREFLIGHT_OK candidate=stand-in" >&2 ;;
  inspect) exit 1 ;;
esac
exit 0
"""


def codex_jsonl(text="VERDICT: APPROVE", *, with_command=True):
    events = [{"type": "thread.started"}]
    if with_command:
        events.append({"type": "item.completed", "item": {
            "type": "command_execution", "exit_code": 0}})
    events.append({"type": "item.completed", "item": {
        "type": "agent_message", "text": text}})
    return "\n".join(json.dumps(event) for event in events) + "\n"


class ReviewBoundaryFallbackTests(SweepTestCase):
    def setUp(self):
        super().setUp()
        sh(["git", "init", "-q", str(self.target)])
        sh(["git", "-c", "user.name=Test", "-c", "user.email=test@example.test",
            "commit", "--allow-empty", "-qm", "base"], cwd=self.target)
        self.sha = sh(["git", "rev-parse", "HEAD"], cwd=self.target)
        bin_dir, self.turns = self.root / "bin", self.root / "turns"
        bin_dir.mkdir()
        self.turns.mkdir()
        self.calls = self.root / "fallback-calls"
        for name in ("docker", "codex", "codex-code-mode-host"):
            (bin_dir / name).write_text(
                DOCKER if name == "docker" else "#!/bin/sh\nexit 0\n")
            (bin_dir / name).chmod(0o755)
        (self.root / "auth.json").write_text("{}")
        for patcher in (
                patch.dict(os.environ, {
                    "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                    "REVIEW_TURNS": str(self.turns)}),
                patch.object(review_runner, "SCRATCH_ROOT",
                             self.root / "reviews"),
                patch.object(review_runner, "CODEX_AUTH",
                             self.root / "auth.json")):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(reset, self.project)

    def fallback_reviewer(self, name, *, down=False, reply="VERDICT: PASS"):
        path = self.root / name
        path.write_text(
            f"#!{sys.executable}\nimport subprocess, sys\n"
            f"with open({str(self.calls)!r}, 'a') as f:\n"
            f" f.write({name!r} + ' ' + sys.argv[-1] + '\\n')\n"
            f"if {down!r}:\n sys.exit('unavailable')\n"
            f"if sys.argv[-1] == {probes.REVIEW_PROBE_GOAL!r}:\n"
            " print('ready', subprocess.check_output(\n"
            "     ['git', 'rev-parse', 'HEAD'], text=True).strip())\n"
            f"else:\n print({reply!r})\n")
        path.chmod(0o755)
        return str(path)

    def script_primary(self, *turns):
        for n, turn in enumerate(turns, 1):
            if turn == "EXIT1":
                (self.turns / f"{n}.exit1").touch()
            else:
                (self.turns / str(n)).write_text(turn)

    def primary_count(self):
        count = self.turns / "count"
        return int(count.read_text().strip()) if count.exists() else 0

    def review(self, run, goal="judge"):
        with contextlib.redirect_stdout(io.StringIO()):
            return roles.agent(self.project, "review", goal, self.target,
                               base_sha=self.sha, candidate_sha=self.sha,
                               conn=self.conn, run_id=run)

    def events(self, run, kind):
        column = "payload" if kind == "agent_turn" else "summary"
        return [json.loads(row) for row, in self.conn.execute(
            f"SELECT {column} FROM runEvents WHERE runId=? AND kind=? "
            "ORDER BY seq", (run, kind))]

    def review_routes(self, run):
        return [(turn["route"], turn["exit_status"])
                for turn in self.events(run, "agent_turn")
                if turn["role"] == "review"]

    def test_two_no_command_boundary_errors_run_once_on_first_passing_fallback(self):
        broken = self.fallback_reviewer("broken-review", down=True)
        passing = self.fallback_reviewer("passing-review",
                                         reply="VERDICT: APPROVE (fallback)")
        self.configure(f'[agents]\nreviewer_fallback = ["{broken}", "{passing}"]\n')
        no_command = codex_jsonl(with_command=False)
        self.script_primary(no_command, no_command)
        run = self.a_run()

        output = self.review(run)

        self.assertEqual(output, "VERDICT: APPROVE (fallback)")
        self.assertEqual(self.primary_count(), 2)
        self.assertEqual(self.calls.read_text().splitlines(), [
            f"broken-review {probes.REVIEW_PROBE_GOAL}",
            f"passing-review {probes.REVIEW_PROBE_GOAL}",
            "passing-review judge",
        ])
        self.assertEqual(self.review_routes(run),
                         [("primary", None), ("primary", None), ("fallback", 0)])
        (recorded,) = self.events(run, "route_fallback")
        self.assertEqual(recorded["seat"], "reviewer")
        self.assertEqual(recorded["command"], passing)
        self.assertIn("reviewer produced no successful command event",
                      recorded["reason"])
        self.assertEqual(routes(self.project).commands, {})

    def test_no_command_error_recovers_on_same_route_retry_without_fallback(self):
        passing = self.fallback_reviewer("passing-review")
        self.configure(f'[agents]\nreviewer_fallback = "{passing}"\n')
        self.script_primary(codex_jsonl(with_command=False),
                            codex_jsonl("VERDICT: APPROVE (retry)"))
        run = self.a_run()

        output = self.review(run)

        self.assertEqual(output, "VERDICT: APPROVE (retry)")
        self.assertEqual(self.primary_count(), 2)
        self.assertFalse(self.calls.exists())
        self.assertEqual(self.review_routes(run),
                         [("primary", None), ("primary", 0)])
        self.assertEqual(self.events(run, "route_fallback"), [])

    def test_primary_exit_one_before_any_event_runs_single_fallback_turn(self):
        passing = self.fallback_reviewer("passing-review",
                                         reply="VERDICT: APPROVE (fallback)")
        self.configure(f'[agents]\nreviewer_fallback = ["{passing}"]\n')
        self.script_primary("EXIT1")
        run = self.a_run()

        output = self.review(run)

        self.assertEqual(output, "VERDICT: APPROVE (fallback)")
        self.assertEqual(self.primary_count(), 1)
        self.assertEqual(self.calls.read_text().splitlines(), [
            f"passing-review {probes.REVIEW_PROBE_GOAL}",
            "passing-review judge",
        ])
        self.assertEqual(self.review_routes(run),
                         [("primary", 1), ("fallback", 0)])
        (recorded,) = self.events(run, "route_fallback")
        self.assertEqual((recorded["seat"], recorded["command"]),
                         ("reviewer", passing))

    def test_missing_or_failing_fallback_fails_as_reviewer_route_failed(self):
        failing = self.fallback_reviewer("failing-probe", down=True)
        no_command = codex_jsonl(with_command=False)
        for label, config, expected_calls in (
                ("no fallback", "[agents]\n", []),
                ("failing probe",
                 f'[agents]\nreviewer_fallback = ["{failing}"]\n',
                 [f"failing-probe {probes.REVIEW_PROBE_GOAL}"])):
            with self.subTest(label):
                self.calls.unlink(missing_ok=True)
                (self.turns / "count").unlink(missing_ok=True)
                self.configure(config)
                self.script_primary(no_command, no_command)
                run = self.a_run()
                with self.assertRaises(InfraFailure) as raised:
                    self.review(run)
                self.assertEqual(raised.exception.failure_kind, "review_route")
                self.assertIn("reviewer route failed for review",
                              str(raised.exception))
                self.assertEqual(self.primary_count(), 2)
                self.assertEqual(self.calls.read_text().splitlines()
                                 if self.calls.exists() else [], expected_calls)
                self.assertEqual(self.events(run, "route_fallback"), [])
                self.assertEqual(self.review_routes(run),
                                 [("primary", None), ("primary", None)])

    def test_fallback_boundary_error_fails_naming_primary_and_fallback(self):
        passing = self.fallback_reviewer("fallback-review")
        self.configure(f'[agents]\nreviewer_fallback = ["{passing}"]\n')
        no_command = codex_jsonl(with_command=False)
        self.script_primary(no_command, no_command)
        run = self.a_run()

        with patch.object(
                roles, "configured_review",
                side_effect=review_runner.ReviewBoundaryError(
                    "reviewer produced no successful command event")), \
                self.assertRaises(InfraFailure) as raised:
            self.review(run)

        message = str(raised.exception)
        self.assertEqual(raised.exception.failure_kind, "review_route")
        self.assertIn("codex-astra-high", message)
        self.assertIn(passing, message)
        self.assertEqual(self.primary_count(), 2)
        self.assertEqual(self.review_routes(run),
                         [("primary", None), ("primary", None),
                          ("fallback", None)])
        self.assertEqual(routes(self.project).commands, {})

    def test_next_review_turn_after_fallback_starts_on_primary_route(self):
        passing = self.fallback_reviewer("passing-review",
                                         reply="VERDICT: APPROVE (fallback)")
        self.configure(f'[agents]\nreviewer_fallback = ["{passing}"]\n')
        no_command = codex_jsonl(with_command=False)
        self.script_primary(no_command, no_command,
                            codex_jsonl("VERDICT: APPROVE (primary)"))
        run = self.a_run()

        first = self.review(run, "judge first")
        self.assertEqual(first, "VERDICT: APPROVE (fallback)")
        self.assertEqual(routes(self.project).commands, {})
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM interventions WHERE action='route_fallback'"
        ).fetchone()[0], 0)

        second = self.review(run, "judge second")
        self.assertEqual(second, "VERDICT: APPROVE (primary)")
        self.assertEqual(self.primary_count(), 3)
        self.assertEqual(self.calls.read_text().splitlines(), [
            f"passing-review {probes.REVIEW_PROBE_GOAL}",
            "passing-review judge first",
        ])
        self.assertEqual(self.review_routes(run), [
            ("primary", None), ("primary", None), ("fallback", 0),
            ("primary", 0),
        ])


if __name__ == "__main__":
    import unittest
    unittest.main()
