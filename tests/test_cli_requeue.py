"""`factory.py TARGET --requeue KO-n --note TEXT`: the failed ticket goes back
in the queue with its intervention row, through the command line.

The mode is the store's `requeue()` behind argparse, so what is tested here
is the wiring: the identifier resolves in the target's store, the requeued
line is printed, a refusal is a non-zero exit naming the reason with nothing
written, a target with no `[board]` table exits naming the key before the
store is touched, and a `--requeue` with no `--note` never reaches the store
at all. The claim that follows a requeue opens its implement prompt with
the note and the failed run's last unresolved findings (KO-718).

Run: python3 -m unittest discover -s tests -p 'test_cli_*' -v
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import holophyte.board.projection
import holophyte.cli.entry
import holophyte.config.project
import holophyte.loop.merge_gate
import holophyte.loop.stop
import store
import store.read
import store.steer_notes
import store.tickets
from holophyte.babysit import maintainer_notes
from holophyte.board import linear_provider
from holophyte.config.config_tables import board_config
from holophyte.holo import cli as holo_cli
from holophyte.loop.runs import open_store, record_round
from holophyte.review.json_reply import read_reply
from tests.fake_agent import APPROVE, Commit
from tests.loop_fixture import LoopFixture, StubProvider, a_task
from tests.phase_fixture import park_run

MINUTE = 60 * 1000
T0 = 1_700_000_000_000


class StubBoard:
    """The board `cli()` asks `board_for()` for, recording the label calls."""

    instance = None

    def __init__(self, team):
        self.team = team
        self.unlabelled = []
        StubBoard.instance = self

    def unlabel_issue(self, issue_id, name):
        self.unlabelled.append((issue_id, name))


def stub_board_for(target):
    """`board_for()` with the stub: no `[board]` table is no board."""
    settings = board_config(target)
    return StubBoard(settings.team) if settings is not None else None


class RequeueTarget(unittest.TestCase):
    """A target with a store holding one ticket and its ended (or live) run."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        patcher = patch.dict(os.environ,
                             {"HOLOPHYTE_HOME": str(self.root / "home")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.target = holophyte.config.project.Project.locate(self.repo)
        self.with_board()
        conn = open_store(self.target)
        self.addCleanup(conn.close)
        self.conn = conn
        self.project_id = store.tickets.ensure_project(conn, "team-1", self.repo)
        self.ticket = store.tickets.mirror_ticket(
            conn, self.project_id, linear_issue_id="issue-1",
            linear_identifier="KO-1", title="a ticket",
            acceptance_criteria=["Given a ticket, then it is worked"],
            verification_commands=["echo ok"], time_box_ms=25 * MINUTE)
        store.tickets.transition(conn, self.ticket, "in_flight")
        self.run = store.claim(conn, self.project_id, self.ticket, now=T0)

    def with_board(self):
        self.target.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.target.config_path.write_text(
            '[board]\nproject_id = "p-1"\nteam = "T"\n')

    def fail_the_run(self):
        store.release(self.conn, self.run, "failed", "verify failed",
                      now=T0 + MINUTE)

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        # The board `cli()` builds stands in for Linear: `--requeue` takes
        # the requeued ticket's lease label off it (KO-351), and the stub
        # records the call instead of reaching for the network.
        self.board = StubBoard.instance = None
        self.err = err
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                patch.object(holophyte.cli.entry, "board_for", stub_board_for):
            holophyte.cli.entry.cli([str(self.repo), *args])
        self.board = StubBoard.instance
        return out.getvalue(), err.getvalue()

    def holo(self, *words):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIn(holo_cli.main([*words, "-p", str(self.repo)]),
                          (0, None))

    def interventions(self):
        return self.conn.execute(
            'SELECT runId, "action" FROM interventions'
            " WHERE action != 'migrate'").fetchall()

    def status(self):
        return self.conn.execute(
            "SELECT status FROM tickets WHERE id = ?",
            (self.ticket,)).fetchone()[0]


class RequeueCliTests(RequeueTarget):
    def test_shelved_board_state_refuses_requeue_without_writes(self):
        self.fail_the_run()
        for state in ("Backlog", "Canceled", "Done"):
            with self.subTest(state=state):
                task = linear_provider.parse_task({
                    "identifier": "KO-1", "id": "issue-1", "title": "a ticket",
                    "description": "", "state": {"name": state}})
                holophyte.board.projection.mirror_task(self.conn, self.project_id, task)
                before = list(self.conn.iterdump())
                with self.assertRaisesRegex(SystemExit, state):
                    self.cli("--requeue", "KO-1", "--note", "retry")
                self.assertEqual(list(self.conn.iterdump()), before)
                self.assertEqual(StubBoard.instance.unlabelled, [])

    def test_requeue_walks_the_failed_ticket_to_ready_with_its_row(self):
        self.fail_the_run()

        out, _ = self.cli("--requeue", "KO-1", "--note", "contract fixed")

        self.assertEqual(out.strip(), f"[holo2] KO-1 requeued after run {self.run}")
        self.assertEqual(self.status(), "ready")
        # The board lease goes with the store's: the requeued issue's
        # `holo:` label for this writer is taken off (KO-351).
        self.assertEqual([name.startswith("holo:") for _, name in
                          self.board.unlabelled], [True])
        self.assertEqual(self.board.unlabelled[0][0], "issue-1")
        self.assertEqual(self.interventions(), [(self.run, "requeue")])
        (summary,) = self.conn.execute(
            "SELECT summary FROM runEvents WHERE runId = ? AND kind ="
            " 'intervention'", (self.run,)).fetchone()
        self.assertIn("contract fixed", summary)
        # The narrative's copy, beside the interventions row: the note is the
        # ledger entry's text and the row names the same run.
        entries = store.read.ledger(self.conn, self.run)
        self.assertEqual([(e.kind, e.source) for e in entries],
                         [("intervention", "operator")])
        self.assertIn("contract fixed", entries[0].text)
        self.assertIn("requeue", entries[0].text)
        (intervention_at,) = self.conn.execute(
            "SELECT at FROM interventions WHERE runId = ?",
            (self.run,)).fetchone()
        self.assertEqual(entries[0].at, intervention_at)

    def test_a_command_line_requeue_records_the_operator_as_its_actor(self):
        self.fail_the_run()

        self.cli("--requeue", "KO-1", "--note", "contract fixed")

        cursor = self.conn.execute(
            "SELECT * FROM interventions WHERE \"action\" = 'requeue'")
        columns = [d[0] for d in cursor.description]
        (row,) = [dict(zip(columns, r)) for r in cursor.fetchall()]
        self.assertEqual(row.get("actor"), "operator")

    def test_a_babysit_signed_by_the_maintainer_records_the_maintainer(self):
        park_run(self.conn, self.run, "awaiting_merge_approval",
                 "parked on its pull request",
                 pr_url="https://github.com/example/repo/pull/3")
        store.tickets.transition(self.conn, self.ticket, "blocked_on_operator")

        self.cli("--babysit", "KO-1", "--note", "answer thread 2",
                 "--author", "maintainer")

        self.assertEqual(self.conn.execute(
            "SELECT action, actor FROM interventions"
            " WHERE action != 'migrate'").fetchall(),
            [("operator_note", "maintainer")])

    def test_a_withdrawal_signed_by_the_maintainer_records_the_maintainer(self):
        self.fail_the_run()
        self.holo("steer", "KO-1", "-n", "also cover the empty case")

        self.holo("steer", "KO-1", "--withdraw", "-n", "split it out",
                  "--author", "maintainer")

        self.assertEqual(self.conn.execute(
            "SELECT note, actor FROM interventions WHERE action = 'steer'"
            " ORDER BY id").fetchall(),
            [("amendment for KO-1: also cover the empty case", "operator"),
             ("withdraw 1 amendment(s) for KO-1: split it out", "maintainer")])

    def test_a_requeue_of_a_run_with_a_pull_request_names_it_in_the_note(self):
        """KO-407: a failed run that left its branch open as a pull request
        (one that adopted the PR, or parked on it, before it failed) keeps
        the link while the ticket waits: the requeue's intervention note
        names the PR URL."""
        url = "https://github.com/example/repo/pull/2177"
        park_run(self.conn, self.run, "awaiting_merge_approval",
                   "parked on its pull request", pr_url=url)
        store.release(self.conn, self.run, "failed",
                      "the babysit pass died", now=T0 + MINUTE)

        out, _ = self.cli("--requeue", "KO-1", "--note", "github went down")

        self.assertEqual(out.strip(),
                         f"[holo2] KO-1 requeued after run {self.run}")
        self.assertEqual(self.status(), "ready")
        (summary,) = self.conn.execute(
            "SELECT summary FROM runEvents WHERE runId = ? AND kind ="
            " 'intervention'", (self.run,)).fetchone()
        self.assertIn("github went down", summary)
        self.assertIn(url, summary)
        entries = store.read.ledger(self.conn, self.run)
        self.assertEqual(entries[-1].kind, "intervention")
        self.assertIn(url, entries[-1].text)

    def test_requeue_clears_a_question_after_a_failed_merge_gate(self):
        store.set_phase(self.conn, self.run, "merge_gate", now=T0)
        store.release(self.conn, self.run, "failed", "merge lock timed out",
                      now=T0 + MINUTE)
        store.tickets.transition(self.conn, self.ticket, "blocked_on_operator")
        self.conn.execute("UPDATE tickets SET blockedQuestion = ? WHERE id = ?",
                          ("Retry the merge lock wait?", self.ticket))
        # Also cover the contract's failed row retaining its work phase.
        self.conn.execute("UPDATE runs SET phase = 'merge_gate' WHERE id = ?",
                          (self.run,))
        self.conn.commit()

        self.cli("--requeue", "KO-1", "--note", "lock released")

        self.assertEqual(self.conn.execute(
            "SELECT status, blockedQuestion FROM tickets WHERE id = ?",
            (self.ticket,)).fetchone(), ("ready", None))
        self.assertEqual(self.interventions(), [(self.run, "requeue")])
        self.assertEqual(self.board.unlabelled[0][0], "issue-1")
        self.assertIn("lock released", store.read.ledger(self.conn, self.run)[-1].text)

    def test_requeue_walks_an_aborted_ticket_to_ready_and_clears_its_question(self):
        """KO-719: `--abort` ends the run `abandoned` and parks the ticket
        with the note as its question; `--requeue` is the way back."""
        store.abort(self.conn, self.run, "claimed before the body was fixed",
                    now=T0 + MINUTE)
        with self.assertRaises(holophyte.loop.stop.Aborted):
            holophyte.loop.stop.end_aborted(self.conn, self.run)
        self.assertEqual(self.conn.execute(
            "SELECT status, blockedQuestion FROM tickets WHERE id = ?",
            (self.ticket,)).fetchone(),
            ("blocked_on_operator", "claimed before the body was fixed"))

        out, _ = self.cli("--requeue", "KO-1", "--note", "body corrected")

        self.assertEqual(out.strip(), f"[holo2] KO-1 requeued after run {self.run}")
        self.assertEqual(self.conn.execute(
            "SELECT status, blockedQuestion FROM tickets WHERE id = ?",
            (self.ticket,)).fetchone(), ("ready", None))
        self.assertEqual(self.interventions(),
                         [(self.run, "abort"), (self.run, "requeue")])
        self.assertIn("body corrected",
                      store.read.ledger(self.conn, self.run)[-1].text)

    def test_requeue_refuses_an_abandoned_run_that_was_not_aborted(self):
        store.release(self.conn, self.run, "abandoned", "canceled on the board",
                      now=T0 + MINUTE)
        store.tickets.transition(self.conn, self.ticket, "blocked_on_operator")
        self.conn.commit()
        before = list(self.conn.iterdump())

        with self.assertRaises(SystemExit) as raised:
            self.cli("--requeue", "KO-1", "--note", "retry")

        self.assertIn("not aborted", str(raised.exception))
        self.assertNotEqual(raised.exception.code, 0)
        self.assertEqual(list(self.conn.iterdump()), before)
        self.assertEqual(StubBoard.instance.unlabelled, [])

    def test_requeue_refuses_parked_candidates_and_pull_requests_without_writes(self):
        # Only a `not_reproduced` park is admitted (KO-658); a merge question
        # still names the command that answers it.
        park_run(self.conn, self.run, "awaiting_merge_approval",
                   "merge?", candidate_sha="a" * 40, now=T0,
                   park_kind="question")
        store.tickets.transition(self.conn, self.ticket, "blocked_on_operator")
        self.conn.execute("UPDATE tickets SET blockedQuestion = 'merge?' WHERE id = ?",
                          (self.ticket,))
        for pr_url, guidance in (
                (None, "--approve or --babysit"),
                ("https://github.com/example/repo/pull/1", "--babysit")):
            with self.subTest(pr_url=pr_url):
                self.conn.execute("UPDATE runs SET prUrl = ? WHERE id = ?",
                                  (pr_url, self.run))
                self.conn.commit()
                before = list(self.conn.iterdump())
                with self.assertRaises(SystemExit) as raised:
                    self.cli("--requeue", "KO-1", "--note", "retry")
                self.assertIn(
                    f"KO-1 is parked awaiting merge approval; use {guidance}",
                    str(raised.exception))
                self.assertEqual(list(self.conn.iterdump()), before)
                self.assertEqual(StubBoard.instance.unlabelled, [])

    def test_a_target_with_no_board_exits_naming_the_key_and_writes_nothing(self):
        self.fail_the_run()
        self.target.config_path.unlink()
        before = self.status()

        with patch.dict(os.environ, {"HOLO2_PROJECT_ID": "p-env",
                                     "HOLO2_TEAM": "T"}), \
                self.assertRaises(SystemExit) as raised:
            self.cli("--requeue", "KO-1", "--note", "contract fixed")

        self.assertNotEqual(raised.exception.code, 0)
        self.assertIn("[board] project_id", str(raised.exception))
        self.assertEqual(self.status(), before)
        self.assertEqual(self.interventions(), [])

    def test_each_refusal_exits_non_zero_naming_it_and_writes_nothing(self):
        # A live run first, then the same ticket once it is ready, then an
        # identifier the store never mirrored: three refusals, no row.
        with self.assertRaises(SystemExit) as live:
            self.cli("--requeue", "KO-1", "--note", "too soon")
        self.assertIn("still live", str(live.exception))
        self.assertEqual(self.status(), "in_flight")

        self.fail_the_run()
        self.cli("--requeue", "KO-1", "--note", "contract fixed")
        before = self.interventions()
        with self.assertRaises(SystemExit) as ready:
            self.cli("--requeue", "KO-1", "--note", "again")
        self.assertIn("is ready", str(ready.exception))

        with self.assertRaises(SystemExit) as unknown:
            self.cli("--requeue", "KO-404", "--note", "who?")
        self.assertIn("KO-404", str(unknown.exception))
        for raised in (live, ready, unknown):
            self.assertNotEqual(raised.exception.code, 0)
        self.assertEqual(self.interventions(), before)

    def test_requeue_without_a_note_is_an_argparse_error(self):
        self.fail_the_run()
        with patch.object(store, "requeue") as requeue:
            with self.assertRaises(SystemExit) as raised:
                _, err = self.cli("--requeue", "KO-1")
        # argparse's usage exit, before any store is opened.
        self.assertEqual(raised.exception.code, 2)
        requeue.assert_not_called()
        self.assertEqual(self.status(), "in_flight")

    def test_a_note_without_requeue_is_an_argparse_error(self):
        with self.assertRaises(SystemExit) as raised:
            self.cli("--report", "--note", "stray")
        self.assertEqual(raised.exception.code, 2)


class RequeueAmendTests(RequeueTarget):
    def amendments(self):
        return [(note.note, note.author)
                for note in store.steer_notes.amendments(self.conn, self.ticket)]

    def requeue_notes(self):
        return [row[0] for row in self.conn.execute(
            "SELECT note FROM interventions WHERE action = 'requeue'")]

    def test_holo_requeue_amend_requeues_with_the_note_and_amends_with_the_text(self):
        self.fail_the_run()

        out = io.StringIO()
        with patch.object(holophyte.cli.entry, "board_for", stub_board_for), \
                patch("getpass.getuser", return_value="caller"), \
                contextlib.redirect_stdout(out):
            holo_cli.main(["requeue", "KO-1", "contract fixed", "--amend",
                           "ADD: Given an empty list, then nothing is worked",
                           "-p", str(self.repo)])

        self.assertEqual(self.status(), "ready")
        self.assertEqual(self.requeue_notes(), ["contract fixed"])
        self.assertEqual(self.amendments(), [
            ("ADD: Given an empty list, then nothing is worked", "caller")])
        (note_id,) = [note.id for note in
                      store.steer_notes.amendments(self.conn, self.ticket)]
        self.assertIn(f"KO-1 requeued after run {self.run}", out.getvalue())
        self.assertIn(f"steer note {note_id}", out.getvalue())

    def test_an_amended_requeue_keeps_the_open_branch_line_out_of_the_amendment(self):
        url = "https://github.com/example/repo/pull/2177"
        park_run(self.conn, self.run, "awaiting_merge_approval",
                 "parked on its pull request", pr_url=url)
        store.release(self.conn, self.run, "failed",
                      "the babysit pass died", now=T0 + MINUTE)

        with patch("getpass.getuser", return_value="caller"):
            self.cli("--requeue", "KO-1", "--note", "contract fixed",
                     "--amend", "DROP C1")

        self.assertEqual(self.status(), "ready")
        self.assertEqual(self.requeue_notes(), [
            "contract fixed\n\nThe failed run's branch is still open"
            f" as {url}"])
        self.assertEqual(self.amendments(), [("DROP C1", "caller")])

    @unittest.skipIf(os.geteuid() == 0, "root writes a read-only file")
    def test_a_lease_cleanup_failure_writes_nothing_so_a_retry_lands(self):
        self.fail_the_run()
        self.conn.commit()
        lock = holophyte.board.projection.lease_turn_path(self.target)
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.touch()
        lock.chmod(0o444)

        with self.assertRaises(PermissionError):
            self.cli("--requeue", "KO-1", "--note", "retry", "--amend",
                     "DROP C1")
        self.assertEqual(self.status(), "in_flight")
        self.assertEqual(self.amendments(), [])

        lock.chmod(0o644)
        self.cli("--requeue", "KO-1", "--note", "retry", "--amend", "DROP C1")
        self.assertEqual(self.status(), "ready")
        self.assertEqual([text for text, _ in self.amendments()], ["DROP C1"])

    def test_an_amended_requeue_walks_an_aborted_ticket_to_ready(self):
        store.abort(self.conn, self.run, "claimed before the body was fixed",
                    now=T0 + MINUTE)
        with self.assertRaises(holophyte.loop.stop.Aborted):
            holophyte.loop.stop.end_aborted(self.conn, self.run)

        with patch("getpass.getuser", return_value="caller"):
            self.cli("--requeue", "KO-1", "--note", "body corrected",
                     "--amend", "DROP C1")

        self.assertEqual(self.status(), "ready")
        self.assertEqual(self.requeue_notes(), ["body corrected"])
        self.assertEqual(self.amendments(), [("DROP C1", "caller")])

    def test_a_prose_amendment_on_a_released_park_reaches_the_next_run(self):
        park_run(self.conn, self.run, "blocked_on_operator",
                 "C1 cannot be met", park_kind="contradiction")
        store.tickets.transition(self.conn, self.ticket, "blocked_on_operator")
        self.conn.commit()

        with patch("time.time", return_value=T0 / 1000 + 600):
            self.cli("--requeue", "KO-1", "--note", "ruled",
                     "--amend", "an empty list counts as worked")
        self.assertEqual(self.status(), "ready")
        store.tickets.transition(self.conn, self.ticket, "in_flight")
        next_run = store.claim(self.conn, self.project_id, self.ticket, now=T0)

        self.assertIn("an empty list counts as worked",
                      maintainer_notes.carry_amendments(self.conn, next_run,
                                                        "the ticket"))

    def test_a_refused_amendment_exits_one_naming_it_and_writes_nothing(self):
        self.fail_the_run()
        self.conn.commit()
        before = list(self.conn.iterdump())

        with self.assertRaises(SystemExit) as raised:
            self.cli("--requeue", "KO-1", "--note", "retry", "--amend",
                     "DROP C9")

        self.assertEqual(raised.exception.code,
                         "[holo2] DROP C9 names no current criterion")
        self.assertEqual(list(self.conn.iterdump()), before)
        self.assertEqual(self.status(), "in_flight")
        self.assertEqual(self.amendments(), [])
        self.assertEqual(StubBoard.instance.unlabelled, [])

    def test_a_refused_requeue_writes_no_amendment(self):
        with self.assertRaises(SystemExit) as raised:
            self.cli("--requeue", "KO-1", "--note", "too soon", "--amend",
                     "ADD: Given an empty list, then nothing is worked")

        self.assertIn("still live", str(raised.exception))
        self.assertEqual(self.amendments(), [])
        self.assertEqual(self.interventions(), [])

    def test_a_requeue_without_amend_writes_no_amendment(self):
        self.fail_the_run()

        out, _ = self.cli("--requeue", "KO-1", "--note", "contract fixed")

        self.assertEqual(out.strip(), f"[holo2] KO-1 requeued after run {self.run}")
        self.assertEqual(self.status(), "ready")
        self.assertEqual(self.amendments(), [])


class RelaunchLimitTests(RequeueTarget):
    """Two relaunches against one failure, then a written diagnosis."""

    def relaunch(self, source="human", outcome="failed"):
        store.release(self.conn, self.run, outcome, "verify failed",
                      now=T0 + MINUTE)
        store.requeue(self.conn, self.ticket, "try again", source=source)
        self.claim_again()

    def claim_again(self):
        store.tickets.transition(self.conn, self.ticket, "in_flight")
        self.run = store.claim(self.conn, self.project_id, self.ticket, now=T0)
        self.conn.commit()

    def relaunched_twice(self):
        first = self.run
        self.relaunch()
        second = self.run
        self.relaunch()
        self.fail_the_run()
        return first, second

    def requeue_notes(self):
        return [note for (note,) in self.conn.execute(
            "SELECT note FROM interventions WHERE \"action\" = 'requeue'"
            " ORDER BY id")]

    def test_a_third_relaunch_is_refused_naming_both_runs_and_force(self):
        first, second = self.relaunched_twice()
        before = self.interventions()

        with self.assertRaises(SystemExit) as raised:
            self.cli("--requeue", "KO-1", "--note", "once more")

        self.assertNotEqual(raised.exception.code, 0)
        message = str(raised.exception)
        for named in (f"runs {first} and {second}", "--force"):
            self.assertIn(named, message)
        self.assertEqual(self.interventions(), before)
        self.assertEqual(self.status(), "in_flight")

    def test_force_requeues_past_the_limit_recording_the_diagnosis(self):
        self.relaunched_twice()

        self.cli("--requeue", "KO-1", "--force", "--note", "the lock is stale")

        self.assertEqual(self.status(), "ready")
        self.assertEqual(self.requeue_notes()[-1],
                         "forced past 2 relaunches: the lock is stale")

    def test_a_forced_requeue_with_a_blank_diagnosis_is_refused(self):
        self.relaunched_twice()
        before = self.interventions()

        with self.assertRaisesRegex(store.RequeueRefused, "diagnosis"):
            store.requeue(self.conn, self.ticket, "  ", force=True)

        self.assertEqual(self.interventions(), before)
        self.assertEqual(self.status(), "in_flight")

    def park_the_failed_ticket(self):
        store.tickets.transition(self.conn, self.ticket, "blocked_on_operator")
        self.conn.commit()

    def amended_past_the_limit_then_counted_as_one(self, park):
        self.relaunched_twice()
        park()

        self.cli("--requeue", "KO-1", "--note", "contract fixed", "--amend",
                 "DROP C1")
        self.assertEqual(self.status(), "ready")
        self.assertEqual(self.requeue_notes()[-1], "contract fixed")

        self.claim_again()
        self.relaunch()
        self.fail_the_run()
        park()
        with self.assertRaises(SystemExit) as raised:
            self.cli("--requeue", "KO-1", "--note", "once more")
        self.assertIn("--force", str(raised.exception))

    def test_an_amended_requeue_past_the_limit_needs_no_force_and_counts_as_one(self):
        self.amended_past_the_limit_then_counted_as_one(lambda: None)

    def test_a_blocked_failed_ticket_amended_past_the_limit_counts_as_one(self):
        self.amended_past_the_limit_then_counted_as_one(
            self.park_the_failed_ticket)

    def test_force_without_approve_or_requeue_is_a_usage_error(self):
        with self.assertRaises(SystemExit) as raised:
            self.cli("--report", "--force")
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("--force belongs to --approve or --requeue",
                      self.err.getvalue())

    def test_a_second_relaunch_needs_no_force(self):
        self.relaunch()
        self.fail_the_run()

        self.cli("--requeue", "KO-1", "--note", "again")

        self.assertEqual(self.status(), "ready")
        self.assertEqual(self.requeue_notes(), ["try again", "again"])

    def test_a_human_redirect_starts_the_count_again(self):
        self.relaunched_twice()
        store.record_intervention(self.conn, self.run, "redirect",
                                  "looked at it", question="which lock?")

        self.cli("--requeue", "KO-1", "--note", "after the redirect")

        self.assertEqual(self.status(), "ready")

    def test_a_drift_requeue_is_not_a_relaunch(self):
        live = {"id": "KO-1", "issue_id": "issue-1", "title": "a ticket",
                "verify": "echo ok", "budget_min": 25, "contracts": [],
                "criteria": ["Given a ticket, then it is worked, reworded"]}
        with contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaises(holophyte.loop.merge_gate.DriftRequeued):
            holophyte.loop.merge_gate._requeue_drift(
                self.conn, self.run, None, "KO-1", live, ["criteria"],
                "task/ko-1", "a" * 40)
        self.claim_again()
        self.relaunch()
        self.fail_the_run()

        self.cli("--requeue", "KO-1", "--note", "after drift")

        self.assertEqual(self.status(), "ready")

    def test_a_triage_requeue_counts_toward_the_limit(self):
        self.relaunch(source="factory")
        self.relaunch()
        self.fail_the_run()

        with self.assertRaises(SystemExit) as raised:
            self.cli("--requeue", "KO-1", "--note", "once more")

        self.assertIn("--force", str(raised.exception))
        self.assertEqual(self.status(), "in_flight")


class RequeuedClaimTests(LoopFixture):
    """KO-718: the claim after a requeue opens the implement prompt with the
    operator's note and the failed run's last unresolved findings; the fake
    implementer records the prompt the loop hands it."""

    def fail_a_run(self, *rounds, note=None):
        """KO-131's first run, failed after `rounds` of (verdict, messages),
        then requeued with `note` when one is given; return the run id."""
        conn = open_store(self.project)
        self.addCleanup(conn.close)
        project_id = store.tickets.ensure_project(
            conn, StubProvider.TEAM, self.target)
        ticket = holophyte.board.projection.mirror_task(conn, project_id, a_task())
        run = store.claim(conn, project_id, ticket, now=T0)
        store.tickets.transition(conn, ticket, "in_flight")
        for n, (verdict, messages) in enumerate(rounds, 1):
            store.record_review_round(
                conn, run, n, verdict, "reviewer-model",
                findings=[{"path": f"app{i}.py", "severity": "p1",
                           "message": m} for i, m in enumerate(messages)],
                started_at=T0, ended_at=T0 + MINUTE)
        store.release(conn, run, "failed", "review rejected", now=T0 + MINUTE)
        if note is not None:
            store.requeue(conn, ticket, note, now=T0 + 2 * MINUTE)
        conn.commit()
        return run

    def implement_prompt(self):
        fake, _ = self.loop(Commit("the thing", path="app.txt"), APPROVE)
        self.assertEqual(fake.roles[0], "implement")
        return fake.turns[0].goal

    def test_the_note_and_last_findings_open_the_prompt_before_the_ticket(self):
        run = self.fail_a_run(
            ("changes_requested", ["an earlier round's finding"]),
            ("changes_requested", ["the parser crashes on empty input",
                                   "the test mirrors the implementation"]),
            note="fix the parser crash")

        prompt = self.implement_prompt()

        ticket_at = prompt.index("Implement this task in this repo:")
        for text in (f"(run {run})", "fix the parser crash",
                     "the parser crashes on empty input",
                     "the test mirrors the implementation", "round 2"):
            self.assertIn(text, prompt[:ticket_at])
        self.assertNotIn("an earlier round's finding", prompt)

    def test_a_first_claim_gets_no_block(self):
        self.assertNotIn("previous attempt", self.implement_prompt())

    def test_a_requeue_with_no_review_rounds_gets_the_note_alone(self):
        run = self.fail_a_run(note="fix the parser crash")

        prompt = self.implement_prompt()

        opening = prompt[:prompt.index("Implement this task in this repo:")]
        self.assertIn(f"Context from the previous attempt (run {run})", opening)
        self.assertIn("fix the parser crash", opening)
        self.assertNotIn("findings", opening)

    def test_unreadable_stored_findings_still_let_the_note_through(self):
        run = self.fail_a_run(("changes_requested", ["lost"]),
                              note="fix the parser crash")
        conn = open_store(self.project)
        self.addCleanup(conn.close)
        conn.execute("UPDATE reviewRounds SET findings = '{not json'"
                     " WHERE runId = ?", (run,))
        conn.commit()

        opening = self.implement_prompt().split(
            "Implement this task in this repo:")[0]

        self.assertIn(f"Context from the previous attempt (run {run})", opening)
        self.assertIn("fix the parser crash", opening)

    def test_findings_past_the_cap_are_cut_and_say_so(self):
        long = ["x" * 1000, "y" * 1000]
        self.fail_a_run(("changes_requested", long), note="retry")

        prompt = self.implement_prompt()

        self.assertIn("findings cut to 1,500 characters", prompt)
        self.assertIn("x" * 1000, prompt)
        self.assertIn("y" * 490, prompt)
        self.assertNotIn("y" * 500, prompt)

    def test_structured_json_findings_keep_path_and_line_in_requeue_context(
            self):
        conn = open_store(self.project)
        self.addCleanup(conn.close)
        project_id = store.tickets.ensure_project(
            conn, StubProvider.TEAM, self.target)
        ticket = holophyte.board.projection.mirror_task(conn, project_id, a_task())
        run = store.claim(conn, project_id, ticket, now=T0)
        store.tickets.transition(conn, ticket, "in_flight")
        reply, _ = read_reply(json.dumps({
            "verdict": "REQUEST_CHANGES",
            "criteria": [],
            "findings": [
                {"path": "parser.py", "line": 2, "severity": "p1",
                 "category": "correctness", "target": "code",
                 "message": "crashes on empty input"},
                {"path": "Dockerfile", "line": None, "severity": "p2",
                 "category": "maintainability", "target": "code",
                 "message": "pin the base image"},
            ],
            "follow_ups": [],
            "scope": [],
            "refuted": [],
        }))
        record_round(None, conn, run, 1, "review", reply, None, True, "",
                     route="reviewer-model")
        store.release(conn, run, "failed", "review rejected", now=T0 + MINUTE)
        store.requeue(conn, ticket, "retry parser", now=T0 + 2 * MINUTE)
        conn.commit()

        prompt = self.implement_prompt()

        opening = prompt[:prompt.index("Implement this task in this repo:")]
        self.assertIn("parser.py:2 [p1] [correctness] crashes on empty input",
                      opening)
        self.assertIn("Dockerfile [p2] [maintainability] pin the base image",
                      opening)


if __name__ == "__main__":
    unittest.main()
