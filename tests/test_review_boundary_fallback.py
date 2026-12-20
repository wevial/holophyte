"""A review turn hitting ReviewBoundaryError falls back once without switching."""
import contextlib
import io
import json
import os
import sys
from unittest.mock import patch

from holophyte.agents import probes, roles
from holophyte.agents.agent_routes import reset, routes
from holophyte.loop.gates import InfraFailure, sh
from holophyte.review import review_runner
from tests.sweep_fixture import SweepTestCase

DOCKER = """#!/bin/sh
case "$1" in
  run)
    n=$(( $(cat "$REVIEW_TURNS/count" 2>/dev/null || echo 0) + 1 ))
    echo "$n" > "$REVIEW_TURNS/count"
    if [ -e "$REVIEW_TURNS/$n.exit1" ]; then
      [ -s "$REVIEW_TURNS/$n.exit1" ] && cat "$REVIEW_TURNS/$n.exit1" >&2
      [ -e "$REVIEW_TURNS/$n" ] && cat "$REVIEW_TURNS/$n"
      exit 1
    fi
    cat "$REVIEW_TURNS/$n"
    echo "PREFLIGHT_OK candidate=stand-in" >&2 ;;
  inspect) exit 1 ;;
esac
"""


def codex_jsonl(text="VERDICT: APPROVE", *, with_command=True):
    events = [{"type": "thread.started"}]
    if with_command:
        events.append({"type": "item.completed", "item": {
            "type": "command_execution", "exit_code": 0}})
    events.append({"type": "item.completed", "item": {
        "type": "agent_message", "text": text}})
    return "\n".join(json.dumps(event) for event in events) + "\n"


NO_COMMAND = codex_jsonl(with_command=False)
FALLBACK_REPLY = "VERDICT: APPROVE (fallback)"


class ReviewBoundaryFallbackTests(SweepTestCase):
    def setUp(self):
        super().setUp()
        sh(["git", "init", "-q", str(self.target)])
        sh(["git", "-c", "user.name=Test", "-c", "user.email=test@example.test",
            "commit", "--allow-empty", "-qm", "base"], cwd=self.target)
        self.sha = sh(["git", "rev-parse", "HEAD"], cwd=self.target)
        bin_dir, self.turns = self.root / "bin", self.root / "turns"
        for directory in (bin_dir, self.turns):
            directory.mkdir()
        self.calls = self.root / "fallback-calls"
        for name in ("docker", "codex", "codex-code-mode-host"):
            (bin_dir / name).write_text(
                DOCKER if name == "docker" else "#!/bin/sh\nexit 0\n")
            (bin_dir / name).chmod(0o755)
        (self.root / "auth.json").write_text("{}")
        self.enterContext(patch.dict(os.environ, {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "REVIEW_TURNS": str(self.turns)}))
        self.enterContext(patch.multiple(
            review_runner, SCRATCH_ROOT=self.root / "reviews",
            CODEX_AUTH=self.root / "auth.json"))
        self.addCleanup(reset, self.project)

    def fallback_reviewer(self, name, *, down=False):
        path = self.root / name
        path.write_text(
            f"#!{sys.executable}\nimport subprocess, sys\n"
            f"with open({str(self.calls)!r}, 'a') as f:\n"
            f" f.write({name!r} + ' ' + sys.argv[-1] + '\\n')\n"
            + ("sys.exit('unavailable')\n" if down else
               f"if sys.argv[-1] == {probes.REVIEW_PROBE_GOAL!r}:\n"
               " print('ready', subprocess.check_output("
               "['git', 'rev-parse', 'HEAD'], text=True).strip())\n"
               f"else: print({FALLBACK_REPLY!r})\n"))
        path.chmod(0o755)
        return str(path)

    def set_fallbacks(self, *commands):
        body = (f"reviewer_fallback = {json.dumps(list(commands))}\n"
                if commands else "")
        self.configure(f"[agents]\n{body}")

    def scripted_run(self, *turns):
        self.calls.unlink(missing_ok=True)
        for path in self.turns.iterdir():
            path.unlink()
        for n, turn in enumerate(turns, 1):
            if turn == "EXIT1":
                (self.turns / f"{n}.exit1").touch()
            elif isinstance(turn, tuple):
                stdout, stderr = turn
                (self.turns / f"{n}.exit1").write_text(stderr)
                if stdout:
                    (self.turns / str(n)).write_text(stdout)
            else:
                (self.turns / str(n)).write_text(turn)
        return self.a_run()

    def primary_count(self):
        count = self.turns / "count"
        return int(count.read_text().strip()) if count.exists() else 0

    def fallback_calls(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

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
        passing = self.fallback_reviewer("passing-review")
        self.set_fallbacks(
            self.fallback_reviewer("broken-review", down=True), passing)
        run = self.scripted_run(NO_COMMAND, NO_COMMAND)

        self.assertEqual(self.review(run), FALLBACK_REPLY)
        self.assertEqual(self.primary_count(), 2)
        self.assertEqual(self.fallback_calls(), [
            f"broken-review {probes.REVIEW_PROBE_GOAL}",
            f"passing-review {probes.REVIEW_PROBE_GOAL}",
            "passing-review judge",
        ])
        self.assertEqual(self.review_routes(run),
                         [("primary", None), ("primary", None), ("fallback", 0)])
        (recorded,) = self.events(run, "route_fallback")
        self.assertEqual((recorded["seat"], recorded["command"]),
                         ("reviewer", passing))
        self.assertIn("reviewer produced no successful command event",
                      recorded["reason"])
        self.assertEqual(routes(self.project).commands, {})

    def test_no_command_error_recovers_on_same_route_retry_without_fallback(self):
        self.set_fallbacks(self.fallback_reviewer("passing-review"))
        run = self.scripted_run(NO_COMMAND, codex_jsonl("VERDICT: APPROVE (retry)"))

        self.assertEqual(self.review(run), "VERDICT: APPROVE (retry)")
        self.assertEqual(self.primary_count(), 2)
        self.assertEqual(self.fallback_calls(), [])
        self.assertEqual(self.review_routes(run),
                         [("primary", None), ("primary", 0)])
        self.assertEqual(self.events(run, "route_fallback"), [])

    def test_primary_exit_one_before_any_event_runs_single_fallback_turn(self):
        passing = self.fallback_reviewer("passing-review")
        self.set_fallbacks(passing)
        run = self.scripted_run("EXIT1")

        self.assertEqual(self.review(run), FALLBACK_REPLY)
        self.assertEqual(self.primary_count(), 1)
        self.assertEqual(self.fallback_calls(), [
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
        for label, fallbacks, expected_calls in (
                ("no fallback", (), []),
                ("failing probe", (failing,),
                 [f"failing-probe {probes.REVIEW_PROBE_GOAL}"])):
            with self.subTest(label):
                self.set_fallbacks(*fallbacks)
                run = self.scripted_run(NO_COMMAND, NO_COMMAND)
                with self.assertRaises(InfraFailure) as raised:
                    self.review(run)
                self.assertEqual(raised.exception.failure_kind, "review_route")
                self.assertIn("reviewer route failed for review",
                              str(raised.exception))
                self.assertEqual(self.primary_count(), 2)
                self.assertEqual(self.fallback_calls(), expected_calls)
                self.assertEqual(self.events(run, "route_fallback"), [])
                self.assertEqual(self.review_routes(run),
                                 [("primary", None), ("primary", None)])

    def test_fallback_boundary_error_fails_naming_primary_and_fallback(self):
        passing = self.fallback_reviewer("fallback-review")
        self.set_fallbacks(passing)
        run = self.scripted_run(NO_COMMAND, NO_COMMAND)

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
        self.set_fallbacks(self.fallback_reviewer("passing-review"))
        run = self.scripted_run(NO_COMMAND, NO_COMMAND,
                                codex_jsonl("VERDICT: APPROVE (primary)"))

        self.assertEqual(self.review(run, "judge first"), FALLBACK_REPLY)
        self.assertEqual(routes(self.project).commands, {})
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM interventions WHERE action='route_fallback'"
        ).fetchone()[0], 0)

        self.assertEqual(self.review(run, "judge second"),
                         "VERDICT: APPROVE (primary)")
        self.assertEqual(self.primary_count(), 3)
        self.assertEqual(self.fallback_calls(), [
            f"passing-review {probes.REVIEW_PROBE_GOAL}",
            "passing-review judge first",
        ])
        self.assertEqual(self.review_routes(run), [
            ("primary", None), ("primary", None), ("fallback", 0),
            ("primary", 0),
        ])

    def test_usage_limit_startup_exit_falls_back_once_and_keeps_primary_route(self):
        passing = self.fallback_reviewer("passing-review")
        self.set_fallbacks(passing)
        diagnostic = "ERROR: You've hit your usage limit\n"
        for stream, turn in (
                ("stderr", ("", diagnostic)),
                ("stdout", (diagnostic, ""))):
            with self.subTest(stream=stream):
                reset(self.project)
                run = self.scripted_run(
                    turn, codex_jsonl("VERDICT: APPROVE (primary)"))

                self.assertEqual(self.review(run, "judge first"), FALLBACK_REPLY)
                self.assertEqual(routes(self.project).commands, {})
                self.assertEqual(self.conn.execute(
                    "SELECT count(*) FROM interventions "
                    "WHERE action='route_fallback'"
                ).fetchone()[0], 0)

                self.assertEqual(self.review(run, "judge second"),
                                 "VERDICT: APPROVE (primary)")
                self.assertEqual(self.primary_count(), 2)
                self.assertEqual(self.fallback_calls(), [
                    f"passing-review {probes.REVIEW_PROBE_GOAL}",
                    "passing-review judge first",
                ])
                self.assertEqual(self.review_routes(run), [
                    ("primary", 1), ("fallback", 0), ("primary", 0),
                ])
                (recorded,) = self.events(run, "route_fallback")
                self.assertEqual((recorded["seat"], recorded["command"]),
                                 ("reviewer", passing))
                self.assertIn("You've hit your usage limit", recorded["reason"])

    def test_eventful_capacity_outage_still_switches_project_review_route(self):
        passing = self.fallback_reviewer("passing-review")
        self.set_fallbacks(passing)
        eventful = "\n".join(json.dumps(event) for event in (
            {"type": "thread.started", "thread_id": "t-1"},
            {"type": "turn.started"},
            {"type": "error", "message": "Selected model is at capacity."},
            {"type": "turn.failed", "error": {"message": "at capacity"}},
        )) + "\n"
        run = self.scripted_run(
            (eventful, "PREFLIGHT_OK candidate=stand-in\n"),
            codex_jsonl("VERDICT: APPROVE (primary)"))

        self.assertEqual(self.review(run, "judge first"), FALLBACK_REPLY)
        self.assertEqual(routes(self.project).commands, {"review": passing})
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM interventions WHERE action='route_fallback'"
        ).fetchone()[0], 1)
        self.assertEqual(self.review(run, "judge second"), FALLBACK_REPLY)
        self.assertEqual(self.primary_count(), 1)
        self.assertEqual(self.review_routes(run), [
            ("primary", 1), ("fallback", 0), ("fallback", 0),
        ])


if __name__ == "__main__":
    import unittest
    unittest.main()
