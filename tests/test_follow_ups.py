"""A fix commit's FOLLOW_UP lines: captured pending, settled when the run merges.

Run: python3 -m unittest discover -s tests -p 'test_follow_ups.py' -v
"""
from __future__ import annotations

import io
import sqlite3
import sys
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_agent import (  # noqa: E402
    APPROVE,
    REQUEST_CHANGES,
    Commit,
    Idle,
)
from follow_up_fixture import (  # noqa: E402
    NATIVE,
    URL,
    FollowUpCliCase,
    LoopRuns,
    NativeProject,
    Recording,
    WithdrawnLinear,
    event_at_under_lock,
    events,
)
from loop_fixture import VALID_BODY, LoopFixture  # noqa: E402

import holophyte.cli.entry  # noqa: E402
import holophyte.loop.implement  # noqa: E402
import store  # noqa: E402
import store.board  # noqa: E402
import store.follow_ups  # noqa: E402
import store.tickets  # noqa: E402
from holophyte.agents.fix_session import fix_turn  # noqa: E402
from holophyte.board.native_board import NativeBoard  # noqa: E402
from holophyte.board.projection import release_run  # noqa: E402
from holophyte.config.project import state_dir  # noqa: E402
from holophyte.loop import dispatch  # noqa: E402
from holophyte.loop.follow_ups import capture, settle  # noqa: E402
from holophyte.loop.runs import open_store  # noqa: E402
from holophyte.tickets import ticket_template  # noqa: E402
from tests.phase_fixture import (  # noqa: E402
    advance_phase,
    finish_run,
)

FEATURE = "FOLLOW_UP(feature): Cache the board read @ provider.py:185"
GUARDRAIL = "- FOLLOW_UP(guardrail): Lint ticket checks for slash patterns"
LEGACY = "FOLLOW_UP: legacy wording"
FIX = f"address the review\n\nADDRESS: fixed the blocker\n{FEATURE}\n{GUARDRAIL}\n"
RETRY = "FOLLOW_UP(feature): Retry the label write @ provider.py:90"
SECOND_FIX = f"address the review again\n\nADDRESS: fixed it\n{RETRY}\n"


class CaptureTests(LoopFixture):
    """`fix_turn()` over a real repository and store, its turn committing."""

    def setUp(self):
        super().setUp()
        self.conn = open_store(self.project)
        self.addCleanup(self.conn.close)
        project = store.tickets.ensure_project(self.conn, "team", str(self.target))
        ticket = store.tickets.mirror_ticket(
            self.conn, project, linear_issue_id="issue-1",
            linear_identifier="KO-1", title="ticket 1")
        self.run_id = store.claim(self.conn, project, ticket)
        self.prompts = []

    def fix(self, *messages):
        sha = self.git("rev-parse", "HEAD").strip()

        def timed(*args, argv=None):
            self.prompts.append(args[-1])
            for turn, message in enumerate(messages):
                Commit(message).play(self.target, f"{sha[:8]}-{turn}")
            return "done", False

        fix_turn(self.project, self.conn, self.run_id, 0, self.target, 10,
                 "TICKET", "VERDICT: REQUEST_CHANGES", sha, timed=timed,
                 check_cap=None)

    def rows(self):
        return self.conn.execute(
            "SELECT id, kind, kindGiven, text, path, line, settledAt"
            " FROM followUps WHERE runId = ? ORDER BY id",
            (self.run_id,)).fetchall()

    def test_each_follow_up_form_is_stored_pending_with_its_kind(self):
        self.fix(f"{FIX}{LEGACY}\n")

        rows = self.rows()
        self.assertEqual([row[1:] for row in rows], [
            ("feature", 1, "Cache the board read", "provider.py", 185, None),
            ("guardrail", 1, "Lint ticket checks for slash patterns", None,
             None, None),
            ("feature", 0, "legacy wording", None, None, None)])
        missing = events(self.conn, self.run_id, "follow_up_kind_missing")
        self.assertEqual([event["id"] for event in missing], [rows[2][0]])

    def test_other_verdicts_and_mid_sentence_mentions_store_nothing(self):
        line = "FOLLOW_UP(feature): Retry the label write @ provider.py:90"
        self.fix("fix one\n\nADDRESS: fixed\nDECLINE: out of scope\n"
                 "The reviewer's FOLLOW_UP about logging is declined.\n"
                 f"{line}\n", f"fix two\n\n{line}\n")
        self.fix(f"fix three\n\n- {line}\n")

        self.assertEqual([row[1:6] for row in self.rows()], [
            ("feature", 1, "Retry the label write", "provider.py", 90)])

    def test_a_verdict_word_wrapped_to_a_line_start_stores_nothing(self):
        self.fix("fix one\n\n"
                 "[P1] Required container witness is missing"
                 " @ tests/test_image.py:59 --\n"
                 "FOLLOW_UP. The finding is valid: the test has never\n"
                 "run, so criterion 2 is still unwitnessed.\n\n"
                 "FOLLOW_UP(guardrail): run a Docker verify command on a"
                 " Docker-capable host @ tests/test_image.py:59\n",
                 "fix two\n\nFOLLOW_UP, still valid: the witness needs Docker\n"
                 "FOLLOW_UP; out of scope here\n")

        self.assertEqual([row[1:6] for row in self.rows()], [
            ("guardrail", 1, "run a Docker verify command on a Docker-capable"
             " host", "tests/test_image.py", 59)])
        self.assertEqual(events(self.conn, self.run_id,
                                "follow_up_kind_missing"), [])

    def test_any_other_line_starting_with_the_marker_is_a_flagged_feature(self):
        self.fix("fix\n\nFOLLOW_UP_extra: Cache the board read\n"
                 "FOLLOW_UP [P2] Retry the label write\n"
                 "FOLLOW_UP(bogus): Lint the verify block\n")

        self.assertEqual([row[1:4] for row in self.rows()], [
            ("feature", 0, "_extra: Cache the board read"),
            ("feature", 0, "[P2] Retry the label write"),
            ("feature", 0, "(bogus): Lint the verify block")])
        self.assertEqual(len(events(self.conn, self.run_id,
                                    "follow_up_kind_missing")), 3)

    def test_a_fix_turn_is_shown_its_pending_feature_follow_ups(self):
        self.fix(f"{FIX}")
        self.fix("fix again\n\nADDRESS: fixed it\n")

        [(feature,), (guardrail,)] = self.conn.execute(
            "SELECT id FROM followUps ORDER BY id").fetchall()
        first, second = self.prompts
        self.assertNotIn("ADDRESS(follow-up", first)
        self.assertIn(f"follow-up {feature}: Cache the board read"
                      " @ provider.py:185", second)
        self.assertIn("ADDRESS(follow-up N)", second)
        self.assertNotIn(f"follow-up {guardrail}:", second)

    def test_an_address_line_settles_only_this_run_s_pending_features(self):
        project = store.tickets.ensure_project(self.conn, "team",
                                               str(self.target))
        other_ticket = store.tickets.mirror_ticket(
            self.conn, project, linear_issue_id="issue-2",
            linear_identifier="KO-2", title="ticket 2")
        other_run = store.claim(self.conn, project, other_ticket)
        other = store.follow_ups.record_follow_up(
            self.conn, other_run, "0" * 40, "feature", True, "Elsewhere",
            "other-fingerprint")
        self.fix(FIX)
        [(feature,), (guardrail,)] = self.conn.execute(
            "SELECT id FROM followUps WHERE runId = ? ORDER BY id",
            (self.run_id,)).fetchall()

        self.fix(f"fix again\n\nADDRESS(follow-up {other}): Elsewhere\n"
                 f"ADDRESS(follow-up {guardrail}): Lint ticket checks\n"
                 f"ADDRESS(follow-up {feature}): Cache the board read\n")

        settled = dict(self.conn.execute(
            "SELECT id, settledAt IS NOT NULL FROM followUps").fetchall())
        self.assertEqual(settled, {other: 0, guardrail: 0, feature: 1})
        self.assertEqual([event["id"] for event in events(
            self.conn, self.run_id, "follow_up_superseded")], [feature])

    def test_an_address_line_cannot_settle_its_own_commit_s_follow_up(self):
        (next_id,) = self.conn.execute(
            "SELECT coalesce(max(id), 0) + 1 FROM followUps").fetchone()

        self.fix(f"fix\n\n{FEATURE}\n"
                 f"ADDRESS(follow-up {next_id}): Cache the board read\n")

        self.assertEqual([row[0::6] for row in self.rows()], [(next_id, None)])
        self.assertEqual(events(self.conn, self.run_id,
                                "follow_up_superseded"), [])


class NativeMergeTests(NativeProject):
    def test_a_merged_run_files_its_feature_draft_and_keeps_its_guardrail(self):
        store.board.file_ticket(self.conn, self.project_id, "NAT", VALID_BODY)

        out = self.run_loop(Commit("the work"), REQUEST_CHANGES, Commit(FIX),
                            APPROVE, board=self.board)

        [(merge_sha, outcome)] = self.read("SELECT mergeSha, outcome FROM runs")
        self.assertEqual(outcome, "merged", out)
        [(draft_id, key, title, body, column)] = self.read(
            "SELECT id, linearIdentifier, title, body, boardColumn FROM tickets"
            " WHERE linearIdentifier != 'NAT-1'")
        self.assertEqual(column, "backlog")
        self.assertFalse(store.tickets.pickable(self.conn, draft_id))
        self.assertTrue(title.startswith("Draft follow-up: "), title)
        for fact in ("Cache the board read", "provider.py:185", merge_sha,
                     "NAT-1"):
            self.assertIn(fact, body)
        self.assertEqual(self.read(
            "SELECT kind, filedAs, settledAt IS NOT NULL FROM followUps"
            " ORDER BY id"), [("feature", key, 1), ("guardrail", None, 1)])
        self.assertEqual([e["key"] for e in self.store_events("follow_up_filed")],
                         [key])
        self.assertEqual(len(self.store_events("follow_up_ledger")), 1)


    def test_an_approved_resume_settles_the_parked_run_s_follow_ups(self):
        self.configure(NATIVE + '[merge]\napprove = "human"\n')
        store.board.file_ticket(self.conn, self.project_id, "NAT", VALID_BODY)
        out = self.run_loop(Commit("the work"), REQUEST_CHANGES, Commit(FIX),
                            APPROVE, board=self.board)
        self.assertEqual(self.read("SELECT phase FROM runs"),
                         [("awaiting_merge_approval",)], out)
        (ticket_id,) = self.read("SELECT id FROM tickets")[0]
        store.approve(self.conn, ticket_id, "merge it")

        out = self.run_loop(board=self.board)

        self.assertEqual(self.read("SELECT outcome FROM runs ORDER BY id"),
                         [("abandoned",), ("merged",)], out)
        [(key,)] = self.read("SELECT linearIdentifier FROM tickets"
                             " WHERE title LIKE 'Draft follow-up: %'")
        self.assertEqual(self.read(
            "SELECT runId, kind, filedAs, settledAt IS NOT NULL FROM followUps"
            " ORDER BY id"), [(1, "feature", key, 1), (1, "guardrail", None, 1)])

    def test_a_later_merge_settles_the_rows_of_the_ticket_s_failed_run(self):
        store.board.file_ticket(self.conn, self.project_id, "NAT", VALID_BODY)
        out = self.run_loop(Commit("the work"), REQUEST_CHANGES, Commit(FIX),
                            REQUEST_CHANGES, Idle(), board=self.board)
        self.assertEqual(self.read("SELECT outcome FROM runs"), [("failed",)],
                         out)
        (ticket_id,) = self.read("SELECT id FROM tickets")[0]
        store.requeue(self.conn, ticket_id, "run it again")

        out = self.run_loop(Commit("more work"), APPROVE, board=self.board)

        self.assertEqual(self.read("SELECT outcome FROM runs ORDER BY id"),
                         [("failed",), ("merged",)], out)
        [(merge_sha,)] = self.read("SELECT mergeSha FROM runs WHERE id = 2")
        for (sha,) in self.read("SELECT commitSha FROM followUps"):
            self.git("merge-base", "--is-ancestor", sha, "main")
        rows = self.read("SELECT runId, kind, filedAs, settledAt IS NOT NULL"
                         " FROM followUps ORDER BY id")
        drafts = self.read("SELECT linearIdentifier, body FROM tickets"
                           " WHERE title LIKE 'Draft follow-up: %'")
        self.assertEqual(len(drafts), 1, rows)
        [(key, body)] = drafts
        self.assertIn(merge_sha, body)
        self.assertEqual(rows, [(1, "feature", key, 1),
                                (1, "guardrail", None, 1)])
        self.assertEqual([e["key"] for e in self.store_events("follow_up_filed")],
                         [key])
        self.assertEqual(len(self.store_events("follow_up_ledger")), 1)

    def test_a_merge_settles_rows_past_a_parked_run_and_a_bare_failure(self):
        self.configure(NATIVE + '[merge]\napprove = "human"\n')
        store.board.file_ticket(self.conn, self.project_id, "NAT", VALID_BODY)
        self.run_loop(Commit("the work"), REQUEST_CHANGES, Commit(FIX),
                      REQUEST_CHANGES, Idle(), board=self.board)
        (ticket_id,) = self.read("SELECT id FROM tickets")[0]
        store.requeue(self.conn, ticket_id, "run it again")
        self.run_loop(Commit("more work"), REQUEST_CHANGES, Commit(SECOND_FIX),
                      APPROVE, board=self.board)
        store.approve(self.conn, ticket_id, "merge it")
        [worktree] = self.worktrees.iterdir()
        (worktree / "stray.txt").write_text("left behind\n")
        self.run_loop(board=self.board)
        store.requeue(self.conn, ticket_id, "run it once more")
        (worktree / "stray.txt").unlink()
        self.configure(NATIVE)

        out = self.run_loop(Commit("final work"), APPROVE,
                            board=self.board)

        self.assertEqual(self.read(
            "SELECT outcome, resumePhase FROM runs ORDER BY id"),
            [("failed", "addressing"), ("abandoned", "merge_gate"),
             ("failed", None), ("merged", None)], out)
        rows = self.read("SELECT runId, kind, filedAs, settledAt IS NOT NULL"
                         " FROM followUps ORDER BY id")
        drafts = self.read("SELECT title, linearIdentifier FROM tickets"
                           " WHERE title LIKE 'Draft follow-up: %' ORDER BY id")
        self.assertEqual([title for title, _ in drafts],
                         ["Draft follow-up: Cache the board read",
                          "Draft follow-up: Retry the label write"], rows)
        [(_, cache), (_, retry)] = drafts
        self.assertEqual(rows, [(1, "feature", cache, 1),
                                (1, "guardrail", None, 1),
                                (2, "feature", retry, 1)])

    def test_a_merge_leaves_another_ticket_s_failed_rows_pending(self):
        store.board.file_ticket(self.conn, self.project_id, "NAT", VALID_BODY)
        self.run_loop(Commit("the work"), REQUEST_CHANGES, Commit(FIX),
                      REQUEST_CHANGES, Idle(), board=self.board)
        store.board.file_ticket(self.conn, self.project_id, "NAT", VALID_BODY)

        out = self.run_loop(Commit("other work"), REQUEST_CHANGES,
                            Commit(SECOND_FIX), APPROVE, board=self.board)

        self.assertEqual(self.read("SELECT outcome FROM runs ORDER BY id"),
                         [("failed",), ("merged",)], out)
        [(key,)] = self.read("SELECT linearIdentifier FROM tickets"
                             " WHERE title LIKE 'Draft follow-up: %'")
        self.assertEqual(self.read(
            "SELECT runId, kind, filedAs, settledAt IS NOT NULL FROM followUps"
            " ORDER BY id"), [(1, "feature", None, 0), (1, "guardrail", None, 0),
                              (2, "feature", key, 1)])

class NativeSettleTests(NativeProject):
    """Settled over the store with real git commits; the merge is recorded."""

    def merged_run(self, *messages, pr_url=None):
        run_id = self.merged_unsettled(*messages, pr_url=pr_url)
        settle(self.project, self.conn, run_id)
        return run_id

    def merged_unsettled(self, *messages, pr_url=None):
        key = store.board.file_ticket(self.conn, self.project_id, "NAT",
                                      VALID_BODY)
        ticket = store.read.ticket_by_identifier(self.conn, key)
        run_id = store.claim(self.conn, self.project_id, ticket.id)
        base = self.git("rev-parse", "HEAD").strip()
        for message in messages:
            self.git("commit", "-q", "--allow-empty", "-m", message)
        capture(self.conn, run_id, self.target, base)
        for phase in ("working", "verifying", "reviewing", "merge_gate",
                      "merging"):
            store.set_phase(self.conn, run_id, phase)
        if pr_url:
            store.set_pull_request(self.conn, run_id, pr_url)
        release_run(self.conn, run_id, True,
                    merge_sha=self.git("rev-parse", "HEAD").strip())
        return run_id

    def drafts(self):
        return self.read("SELECT linearIdentifier, body FROM tickets"
                         " WHERE title LIKE 'Draft follow-up: %' ORDER BY id")

    def test_a_draft_names_the_pull_request_and_is_refused_ready(self):
        self.merged_run(f"fix\n\n{FEATURE}", pr_url=URL)

        [(_, body)] = self.drafts()
        self.assertIn(URL, body)
        parsed = ticket_template.parse(body)
        self.assertEqual(parsed.title, "Draft follow-up: Cache the board read")
        self.assertTrue(parsed.summary.startswith(
            "DRAFT: the operator completes this before it leaves Backlog."))
        self.assertEqual(parsed.estimate_min, 30)
        with self.assertRaises(store.board.FilingRefused):
            store.board.file_ticket(self.conn, self.project_id, "NAT", body,
                                    column="ready")

    def test_an_open_draft_absorbs_a_repeat_until_it_is_canceled(self):
        self.merged_run(f"fix\n\n{FEATURE}")
        [(first, _)] = self.drafts()

        repeat = self.merged_run(
            "fix\n\nFOLLOW_UP(feature):   cache  the `Board` READ."
            " @ provider.py:240")

        self.assertEqual([key for key, _ in self.drafts()], [first])
        self.assertEqual(self.read(
            f"SELECT filedAs, duplicateOf FROM followUps WHERE runId = {repeat}"),
            [(None, first)])
        self.assertEqual([e["key"] for e in events(
            self.conn, repeat, "follow_up_duplicate")], [first])

        (revision,) = self.read(
            f"SELECT revision FROM tickets WHERE linearIdentifier = '{first}'")[0]
        store.board.cancel_ticket(self.conn, self.project_id, first, revision,
                                  "not wanted")
        self.merged_run(f"fix\n\n{FEATURE}")

        self.assertEqual(len(self.drafts()), 2)


    def test_two_workers_settling_one_finding_file_one_draft(self):
        first = self.merged_unsettled(f"fix\n\n{FEATURE}")
        second = self.merged_unsettled(f"fix\n\n{FEATURE}")
        filing, release = threading.Event(), threading.Event()

        class Gated(NativeBoard):
            def file(board, *args, **kwargs):
                if not filing.is_set():
                    filing.set()
                    release.wait(10)
                return super().file(*args, **kwargs)

        def worker(run_id):
            with closing(open_store(self.project)) as conn:
                settle(self.project, conn, run_id)

        gated = Gated(self.project, "NAT", self.board.team)
        with patch("holophyte.board.provider.board_for", return_value=gated):
            workers = [threading.Thread(target=worker, args=(run_id,))
                       for run_id in (second, first)]
            workers[0].start()
            self.assertTrue(filing.wait(10))
            workers[1].start()
            workers[1].join(1)
            release.set()
            for thread in workers:
                thread.join(10)

        [(key, _)] = self.drafts()
        self.assertEqual(self.read(
            "SELECT runId, filedAs, duplicateOf FROM followUps ORDER BY runId"),
            [(first, None, key), (second, key, None)])

    def test_a_follow_up_a_later_fix_turn_addressed_files_no_draft(self):
        key = store.board.file_ticket(self.conn, self.project_id, "NAT",
                                      VALID_BODY)
        ticket = store.read.ticket_by_identifier(self.conn, key)
        run_id = store.claim(self.conn, self.project_id, ticket.id)
        base = self.git("rev-parse", "HEAD").strip()
        self.git("commit", "-q", "--allow-empty", "-m", f"fix\n\n{FEATURE}")
        capture(self.conn, run_id, self.target, base)
        [(row_id,)] = self.read("SELECT id FROM followUps")
        base = self.git("rev-parse", "HEAD").strip()
        self.git("commit", "-q", "--allow-empty", "-m",
                 f"fix again\n\nADDRESS(follow-up {row_id}): Cache the board read")
        fixing = self.git("rev-parse", "HEAD").strip()
        capture(self.conn, run_id, self.target, base)
        for phase in ("working", "verifying", "reviewing", "merge_gate",
                      "merging"):
            store.set_phase(self.conn, run_id, phase)
        release_run(self.conn, run_id, True, merge_sha=fixing)
        settle(self.project, self.conn, run_id)

        self.assertEqual(self.drafts(), [])
        self.assertEqual(self.read("SELECT settledAt IS NOT NULL, filedAs"
                                   " FROM followUps"), [(1, None)])
        superseded = self.conn.execute(
            "SELECT summary || coalesce(payload, '') FROM runEvents"
            " WHERE runId = ? AND kind = ?",
            (run_id, "follow_up_superseded")).fetchall()
        self.assertEqual(len(superseded), 1)
        self.assertIn(fixing, superseded[0][0])

    def test_two_wordings_of_one_line_file_one_draft_with_both_texts(self):
        run_id = self.merged_run(
            f"fix\n\n{FEATURE}",
            "fix again\n\nFOLLOW_UP(feature): Reuse the cached board"
            " @ provider.py:185")

        drafts = self.drafts()
        self.assertEqual(len(drafts), 1, drafts)
        [(key, body)] = drafts
        self.assertIn("Cache the board read", body)
        self.assertIn("Reuse the cached board", body)
        self.assertEqual(sorted(self.read(
            f"SELECT filedAs, duplicateOf FROM followUps WHERE runId = {run_id}"),
            key=str), sorted([(key, None), (None, key)], key=str))

    def test_a_later_repeat_of_a_joined_wording_joins_the_open_draft(self):
        self.merged_run(
            f"fix\n\n{FEATURE}",
            "fix again\n\nFOLLOW_UP(feature): Reuse the cached board"
            " @ provider.py:185")
        [(key, _)] = self.drafts()

        repeat = self.merged_run(f"fix\n\n{FEATURE}")

        self.assertEqual([draft for draft, _ in self.drafts()], [key])
        self.assertEqual(self.read(
            f"SELECT filedAs, duplicateOf FROM followUps WHERE runId = {repeat}"),
            [(None, key)])

    def test_a_wording_joined_to_an_older_draft_files_its_own(self):
        self.merged_run(f"fix\n\n{FEATURE}")
        [(first, _)] = self.drafts()

        repeat = self.merged_run(
            "fix\n\nFOLLOW_UP(feature): Add board read metrics"
            " @ provider.py:185", f"fix again\n\n{FEATURE}")

        [_, (second, body)] = self.drafts()
        self.assertIn("Add board read metrics", body)
        self.assertEqual(self.read(
            f"SELECT filedAs, duplicateOf FROM followUps WHERE runId = {repeat}"
            " ORDER BY id"), [(second, None), (None, first)])

    def test_adjacent_lines_and_line_less_paths_file_a_draft_each(self):
        run_id = self.merged_run(
            f"fix\n\n{FEATURE}\n"
            "FOLLOW_UP(feature): Reuse the cached board @ provider.py:186\n"
            "FOLLOW_UP(feature): Retry the label write @ provider.py\n"
            "FOLLOW_UP(feature): Log the board latency @ provider.py\n")

        self.assertEqual(len(self.drafts()), 4)
        self.assertEqual(self.read(
            f"SELECT count(*) FROM followUps WHERE runId = {run_id}"
            " AND filedAs IS NOT NULL AND duplicateOf IS NULL"), [(4,)])

class LinearMergeTests(LoopRuns):
    """The default Linear-mode project, its board a recording stand-in."""

    def merge(self, board, *script, provider=None):
        with patch("holophyte.board.provider.board_for", return_value=board):
            return self.main_output(*script, provider=provider)

    def test_a_feature_is_filed_once_into_backlog_with_estimate_30(self):
        board = Recording(key="KO-901")

        out = self.merge(board, Commit("the work"), REQUEST_CHANGES,
                         Commit(FIX), APPROVE)

        self.assertEqual(self.read("SELECT outcome FROM runs"), [("merged",)],
                         out)
        self.assertEqual([(estimate, state) for _, _, estimate, state
                          in board.filed], [(30, "Backlog")])
        self.assertEqual(self.read(
            "SELECT filedAs FROM followUps WHERE kind = 'feature'"),
            [("KO-901",)])

    def test_a_refused_filing_is_recorded_and_the_run_stays_merged(self):
        board = Recording(refusal=RuntimeError("no Backlog state"))

        out = self.merge(board, Commit("the work"), REQUEST_CHANGES,
                         Commit(FIX), APPROVE)

        [(outcome, merge_sha)] = self.read("SELECT outcome, mergeSha FROM runs")
        self.assertEqual(outcome, "merged", out)
        self.assertEqual(merge_sha, self.git("rev-parse", "main").strip())
        [(error, settled)] = self.read(
            "SELECT error, settledAt IS NOT NULL FROM followUps"
            " WHERE kind = 'feature'")
        self.assertIn("no Backlog state", error)
        self.assertEqual(settled, 1)
        self.assertEqual(len(self.store_events("follow_up_unfiled")), 1)

    def test_a_run_failing_after_its_fix_turn_files_nothing(self):
        board = Recording()

        out = self.merge(board, Commit("the work"), REQUEST_CHANGES,
                         Commit(FIX), REQUEST_CHANGES, Idle())

        self.assertEqual(self.read("SELECT outcome FROM runs"), [("failed",)],
                         out)
        self.assertEqual(board.filed, [])
        self.assertEqual(self.read(
            "SELECT kind, settledAt FROM followUps ORDER BY id"),
            [("feature", None), ("guardrail", None)])

    def test_linear_mirrored_ticket_links_and_settles_on_loop_merge(self):
        from loop_fixture import StubProvider, a_task
        task = a_task(2)
        board, _, ledger_id = self._seed_linear_link(
            task["id"], task["issue_id"], FIX)
        row = self._linear_follow_up(ledger_id)
        self.assertEqual((row.state, row.being_fixed_by),
                         ("being_fixed", task["id"]))
        with patch("holophyte.loop.merge_gate._begin_native_merge",
                   side_effect=AssertionError("native stop guard ran")):
            out = self.merge(board, Commit("linear fix"), APPROVE,
                             provider=StubProvider(task))
        row = self._linear_follow_up(ledger_id)
        self.assertEqual((row.state, row.addressed_by, row.being_fixed_by),
                         ("addressed", task["id"], None), out)

    def test_linear_key_rename_still_settles_linked_finding_on_merge(self):
        from loop_fixture import StubProvider, a_task
        board, project_id, ledger_id = self._seed_linear_link(
            "KO-132", "issue-rename", FIX)
        renamed = dict(a_task(7), id="NEW-7", issue_id="issue-rename")
        with closing(open_store(self.project)) as conn:
            store.tickets.mirror_ticket(
                conn, project_id, linear_issue_id="issue-rename",
                linear_identifier="NEW-7", title=renamed["title"])
        row = self._linear_follow_up(ledger_id)
        self.assertEqual((row.state, row.being_fixed_by),
                         ("being_fixed", "NEW-7"))
        out = self.merge(board, Commit("renamed fix"), APPROVE,
                         provider=StubProvider(renamed))
        row = self._linear_follow_up(ledger_id)
        self.assertEqual((row.state, row.addressed_by, row.being_fixed_by),
                         ("addressed", "NEW-7", None), out)

    def test_linear_reconcile_cancellation_unlinks_linked_finding(self):
        from holophyte.host import reconcile
        _, project_id, ledger_id = self._seed_linear_link(
            "KO-132", "issue-cancel", FIX)

        class CanceledLinear:
            def fetch_task(self, identifier):
                return {"id": identifier, "board_state": "Canceled",
                        "board_state_type": "canceled", "column": "canceled"}

            def closed_identifiers(self, identifiers):
                return {"KO-132": "canceled"}

        with closing(open_store(self.project)) as conn, \
                patch("sys.stdout", io.StringIO()):
            reconcile._reconcile_mirror(
                conn, project_id, CanceledLinear(), self.project)
        self.assertEqual(
            self.read("SELECT status, boardState FROM tickets"
                      " WHERE linearIdentifier = 'KO-132'"),
            [("abandoned", "Canceled")])
        row = self._linear_follow_up(ledger_id)
        self.assertEqual((row.state, row.addressed_by, row.being_fixed_by),
                         ("ledger", None, None))

    def test_linear_parked_pr_custom_canceled_state_checks_github_and_unlinks(self):
        from holophyte.host import reconcile
        from holophyte.pr import pr_status
        _, project_id, ledger_id = self._seed_linear_link(
            "KO-132", "issue-park-cancel", FIX)
        self._park_linear_pr(project_id, "KO-132", "issue-park-cancel", "a" * 40)
        board, reads = WithdrawnLinear(), []
        def fake_status(target, pull):
            reads.append(pull.url)
            return pr_status.PullStatus(
                merged=False, closed=False, in_merge_queue=False)
        with closing(open_store(self.project)) as conn, \
                patch.object(pr_status, "pull_status", side_effect=fake_status), \
                patch("sys.stdout", io.StringIO()):
            reconcile._reconcile_mirror(conn, project_id, board, self.project)
        self.assertEqual(reads, [URL])
        self.assertEqual(
            self.read("SELECT status, boardState, boardStateType FROM tickets"
                      " WHERE linearIdentifier = 'KO-132'"),
            [("abandoned", "Withdrawn", "canceled")])
        self.assertEqual(self._linear_follow_up(ledger_id).state, "ledger")

        self._park_linear_pr(project_id, "KO-133", "issue-park-merged",
                             "b" * 40, ledger_id=ledger_id)
        merged = pr_status.PullStatus(
            merged=True, closed=True, merge_sha="c" * 40, merged_by="octocat")
        with closing(open_store(self.project)) as conn, \
                patch.object(pr_status, "pull_status", return_value=merged), \
                patch("holophyte.babysit.queue_eject.unlabel_ended_run"), \
                patch("sys.stdout", io.StringIO()):
            reconcile._reconcile_mirror(conn, project_id, board, self.project)
        self.assertEqual(
            self.read("SELECT status FROM tickets"
                      " WHERE linearIdentifier = 'KO-133'"),
            [("merged",)])
        row = self._linear_follow_up(ledger_id)
        self.assertEqual((row.state, row.being_fixed_by),
                         ("being_fixed", "KO-133"))

    def test_linear_cancel_keeps_queued_pr_and_link_until_github_lands(self):
        from holophyte.host import reconcile
        from holophyte.pr import pr_status
        _, project_id, ledger_id = self._seed_linear_link(
            "KO-134", "issue-queued-cancel", FIX)
        self._park_linear_pr(project_id, "KO-134", "issue-queued-cancel",
                             "a" * 40, queued=True)
        board, reads = WithdrawnLinear(), []
        queued = pr_status.PullStatus(
            merged=False, closed=False, in_merge_queue=True)
        with closing(open_store(self.project)) as conn, \
                patch.object(pr_status, "pull_status",
                             side_effect=lambda _t, p: (reads.append(p.url),
                                                        queued)[1]), \
                patch("sys.stdout", io.StringIO()):
            reconcile._reconcile_mirror(conn, project_id, board, self.project)
        self.assertEqual(reads, [URL])
        self.assertEqual(
            self.read("SELECT status, boardStateType FROM tickets"
                      " WHERE linearIdentifier = 'KO-134'"),
            [("blocked_on_operator", "canceled")])
        self.assertEqual(self._linear_follow_up(ledger_id).state, "being_fixed")

        merged = pr_status.PullStatus(
            merged=True, closed=True, merge_sha="d" * 40, merged_by="octocat")
        with closing(open_store(self.project)) as conn, \
                patch.object(pr_status, "pull_status",
                             side_effect=lambda _t, p: (reads.append(p.url),
                                                        merged)[1]), \
                patch("holophyte.babysit.queue_eject.unlabel_ended_run"), \
                patch("sys.stdout", io.StringIO()):
            reconcile._reconcile_at_startup(
                self.project, conn, project_id, board)
        self.assertEqual(len(reads), 2)
        self.assertEqual(
            self.read("SELECT status FROM tickets"
                      " WHERE linearIdentifier = 'KO-134'"),
            [("merged",)])
        row = self._linear_follow_up(ledger_id)
        self.assertEqual((row.state, row.addressed_by, row.being_fixed_by),
                         ("addressed", "KO-134", None))


class AddressFollowUpTests(FollowUpCliCase):
    """`holo finding address` and `address_follow_up()` over a real store."""

    def test_holo_finding_address_on_ledger_with_ticket_key_records_addressed(self):
        fix_key = store.board.file_ticket(self.conn, self.project_id, "NAT",
                                          VALID_BODY)
        row_id = self.add_follow_up("guardrail", "Lint verify commands",
                                    settle_as="ledger")

        code, out, err = self.run_holo(
            "finding", "address", str(row_id), "--by", fix_key,
            "-n", "covered by the new lint")

        self.assertEqual(code, 0, err)
        self.assertIn(fix_key, out)
        [event] = events(self.conn, self.run_id, "follow_up_addressed")
        self.assertEqual(event["id"], row_id)
        self.assertEqual(event["by"], fix_key)
        self.assertEqual(event["note"], "covered by the new lint")
        [listed] = store.follow_ups.follow_ups_since(self.conn, 0)
        self.assertEqual((listed.id, listed.state, listed.addressed_by),
                         (row_id, "addressed", fix_key))

    def test_holo_finding_address_on_unfiled_with_commit_sha_records_addressed(self):
        row_id = self.add_follow_up("feature", "Retry the board read",
                                    settle_as="unfiled")

        code, out, err = self.run_holo(
            "finding", "address", str(row_id), "--by", "a1b2c3d")

        self.assertEqual(code, 0, err)
        self.assertIn("a1b2c3d", out)
        [event] = events(self.conn, self.run_id, "follow_up_addressed")
        self.assertEqual((event["id"], event["by"], event["note"]),
                         (row_id, "a1b2c3d", None))
        [listed] = store.follow_ups.follow_ups_since(self.conn, 0)
        self.assertEqual((listed.id, listed.state, listed.addressed_by),
                         (row_id, "addressed", "a1b2c3d"))

    def test_malformed_references_and_unknown_id_are_refused_without_writes(self):
        other_project = store.tickets.ensure_project(
            self.conn, "native:OTHER", self.target.parent / "other")
        other_key = store.board.file_ticket(self.conn, other_project, "OTHER",
                                            VALID_BODY)
        row_id = self.add_follow_up("guardrail", "Lint verify commands",
                                    settle_as="ledger")
        before = list(self.conn.iterdump())

        for bad_ref in ("not-a-ref", "abc123", "a" * 41, "123456g", other_key,
                        "NAT-0", "NAT-999999"):
            with self.subTest(ref=bad_ref):
                code, _, err = self.run_holo(
                    "finding", "address", str(row_id), "--by", bad_ref)
                self.assertEqual(code, 2)
                self.assertTrue(err.strip())

        code, _, err = self.run_holo(
            "finding", "address", "9999", "--by", self.key)
        self.assertEqual(code, 1)
        self.assertIn("9999", err)
        self.assertEqual(list(self.conn.iterdump()), before)

    def test_non_addressable_states_are_refused_naming_their_state(self):
        fix_key = store.board.file_ticket(self.conn, self.project_id, "NAT",
                                          VALID_BODY)
        pending = self.add_follow_up("guardrail", "pending row", settle_as=None)
        filed = self.add_follow_up("feature", "filed row", settle_as="filed")
        duplicate = self.add_follow_up("feature", "dup row",
                                       settle_as="duplicate")
        superseded = self.add_follow_up("feature", "sup row",
                                        settle_as="superseded")
        addressed = self.add_follow_up("guardrail", "done row",
                                       settle_as="ledger")
        store.follow_ups.address_follow_up(self.conn, addressed, fix_key)
        before = list(self.conn.iterdump())

        for row_id, expected_state in ((pending, "pending"),
                                       (filed, "filed"),
                                       (duplicate, "duplicate"),
                                       (superseded, "superseded"),
                                       (addressed, "addressed")):
            with self.subTest(state=expected_state):
                code, _, err = self.run_holo(
                    "finding", "address", str(row_id), "--by", fix_key)
                self.assertEqual(code, 1)
                self.assertIn(expected_state, err)

        self.assertEqual(list(self.conn.iterdump()), before)

    def test_refusals_on_cleanly_closed_store_leave_no_wal_sidecars(self):
        ledger_id = self.add_follow_up("guardrail", "Keep sidecars clean",
                                       settle_as="ledger")
        filed_id = self.add_follow_up("feature", "Already filed",
                                      settle_as="filed")
        self.conn.close()
        store_dir = self.project.store_path.parent
        before_files = sorted(p.name for p in store_dir.iterdir())
        before_bytes = self.project.store_path.read_bytes()
        self.assertNotIn("store.db-wal", before_files)
        self.assertNotIn("store.db-shm", before_files)

        for argv, expected in (
                (("finding", "address", "9999", "--by", self.key), 1),
                (("finding", "address", str(filed_id), "--by", self.key), 1),
                (("finding", "address", str(ledger_id), "--by", "NAT-999999"), 2)):
            with self.subTest(argv=argv):
                code, _, _ = self.run_holo(*argv)
                self.assertEqual(code, expected)
                self.assertEqual(sorted(p.name for p in store_dir.iterdir()),
                                 before_files)
                self.assertEqual(self.project.store_path.read_bytes(),
                                 before_bytes)

    def test_refusals_do_not_adopt_legacy_state_layout(self):
        (legacy_target, legacy_dir, legacy_db, conn,
         fix_key, ledger_id, filed_id) = self._seed_legacy_store()
        before = list(conn.iterdump())
        current_dir = state_dir(legacy_target)
        self.assertFalse(current_dir.exists())
        self.assertTrue((legacy_dir / "store.db-wal").exists())

        for argv, expected in (
                (("finding", "address", str(ledger_id), "--by", "bad-ref"), 2),
                (("finding", "address", str(ledger_id), "--by", "NAT-999999"), 2),
                (("finding", "address", "9999", "--by", fix_key), 1),
                (("finding", "address", str(filed_id), "--by", fix_key), 1)):
            with self.subTest(argv=argv):
                code, _, _ = self._run_holo_project(*argv, target=legacy_target)
                self.assertEqual(code, expected)
                self.assertTrue(legacy_db.exists())
                self.assertTrue((legacy_dir / "store.db-wal").exists())
                self.assertTrue((legacy_dir / "config.toml").exists())
                self.assertFalse(current_dir.exists())

        self.assertEqual(list(conn.iterdump()), before)
        conn.close()

        code, out, err = self._run_holo_project(
            "finding", "address", str(ledger_id), "--by", fix_key,
            target=legacy_target)
        self.assertEqual(code, 0, err)
        self.assertIn(fix_key, out)
        self.assertFalse(legacy_db.exists())
        self.assertTrue((current_dir / "store.db").exists())
        with closing(store.read.open_readonly(current_dir / "store.db")) as ro:
            by_id = {row.id: row
                     for row in store.follow_ups.follow_ups_since(ro, 0)}
        self.assertEqual((by_id[ledger_id].state, by_id[ledger_id].addressed_by),
                         ("addressed", fix_key))


class LinkFollowUpTests(FollowUpCliCase):
    """`holo finding link` / `unlink`, merge settlement and cancel cleanup."""

    def test_link_shows_being_fixed_relink_replaces_and_merge_marks_addressed(self):
        first_fix = self.file_ticket("backlog")
        second_fix = self.file_ticket()
        other_fix = self.file_ticket("backlog")
        ledger_id = self.add_follow_up("guardrail", "Lint verify commands",
                                       settle_as="ledger")
        unfiled_id = self.add_follow_up("feature", "Retry board sync",
                                        settle_as="unfiled")
        unrelated_id = self.add_follow_up("guardrail", "Keep separate link",
                                          settle_as="ledger")

        code, out, err = self.run_holo(
            "finding", "link", str(ledger_id), first_fix, "-n", "first try")
        self.assertEqual(code, 0, err)
        self.assertIn(first_fix, out)
        self._assert_state(ledger_id, "being_fixed", being_fixed_by=first_fix)

        code, _, err = self.run_holo(
            "finding", "link", str(ledger_id), second_fix, "-n", "moved")
        self.assertEqual(code, 0, err)
        code, _, err = self.run_holo(
            "finding", "link", str(unfiled_id), second_fix)
        self.assertEqual(code, 0, err)
        code, _, err = self.run_holo(
            "finding", "link", str(unrelated_id), other_fix)
        self.assertEqual(code, 0, err)
        self._assert_state(ledger_id, "being_fixed", being_fixed_by=second_fix)

        out = self.run_loop(Commit("fix both findings"), APPROVE,
                            board=self.board)
        [(outcome,)] = self.read(
            "SELECT r.outcome FROM runs r JOIN tickets t ON t.id = r.ticketId"
            f" WHERE t.linearIdentifier = '{second_fix}'")
        self.assertEqual(outcome, "merged", out)

        self._assert_state(ledger_id, "addressed", addressed_by=second_fix)
        self._assert_state(unfiled_id, "addressed", addressed_by=second_fix)
        self._assert_state(unrelated_id, "being_fixed",
                           being_fixed_by=other_fix)

    def test_refuses_closed_unknown_tickets_and_non_addressable_follow_ups(self):
        open_key = self.file_ticket()
        merged_key = self.file_ticket()
        merged_ticket = store.read.ticket_by_identifier(self.conn, merged_key)
        store.tickets.transition(self.conn, merged_ticket.id, "in_flight")
        store.tickets.transition(self.conn, merged_ticket.id, "merged")

        canceled_key = self.file_ticket()
        self.cancel_ticket(canceled_key)

        other_project = store.tickets.ensure_project(
            self.conn, "native:OTHER", self.target.parent / "other")
        other_key = store.board.file_ticket(self.conn, other_project, "OTHER",
                                            VALID_BODY)

        ledger_id = self.add_follow_up("guardrail", "Ledger row",
                                       settle_as="ledger")
        pending = self.add_follow_up("guardrail", "Pending row",
                                     settle_as=None)
        filed = self.add_follow_up("feature", "Filed row", settle_as="filed")
        duplicate = self.add_follow_up("feature", "Dup row",
                                       settle_as="duplicate")
        superseded = self.add_follow_up("feature", "Sup row",
                                        settle_as="superseded")
        addressed = self.add_follow_up("guardrail", "Done row",
                                       settle_as="ledger")
        store.follow_ups.address_follow_up(self.conn, addressed, open_key)
        before = list(self.conn.iterdump())

        for bad_key, expected_code in ((merged_key, 1), (canceled_key, 1),
                                       ("NAT-999999", 2), (other_key, 2),
                                       ("a1b2c3d", 2), ("not-a-key", 2)):
            with self.subTest(key=bad_key):
                code, _, err = self.run_holo(
                    "finding", "link", str(ledger_id), bad_key)
                self.assertEqual(code, expected_code)
                self.assertTrue(err.strip())

        for row_id, expected_state in ((pending, "pending"),
                                       (filed, "filed"),
                                       (duplicate, "duplicate"),
                                       (superseded, "superseded"),
                                       (addressed, "addressed")):
            with self.subTest(state=expected_state):
                code, _, err = self.run_holo(
                    "finding", "link", str(row_id), open_key)
                self.assertEqual(code, 1)
                self.assertIn(expected_state, err)

        code, _, err = self.run_holo("finding", "link", "9999", open_key)
        self.assertEqual(code, 1)
        self.assertIn("9999", err)
        self.assertEqual(list(self.conn.iterdump()), before)

    def test_cancel_and_holo_finding_unlink_restore_prior_follow_up_states(self):
        cancel_key = self.file_ticket()
        unlink_key = self.file_ticket()
        ledger_cancel = self.add_follow_up("guardrail", "Cancel ledger",
                                           settle_as="ledger")
        unfiled_cancel = self.add_follow_up("feature", "Cancel unfiled",
                                            settle_as="unfiled")
        ledger_unlink = self.add_follow_up("guardrail", "Manual unlink",
                                           settle_as="ledger")

        for row_id, key in ((ledger_cancel, cancel_key),
                            (unfiled_cancel, cancel_key),
                            (ledger_unlink, unlink_key)):
            code, _, err = self.run_holo("finding", "link", str(row_id), key)
            self.assertEqual(code, 0, err)

        self.cancel_ticket(cancel_key, "superseded")
        self._assert_state(ledger_cancel, "ledger")
        self._assert_state(unfiled_cancel, "unfiled")
        self._assert_state(ledger_unlink, "being_fixed",
                           being_fixed_by=unlink_key)

        code, out, err = self.run_holo("finding", "unlink", str(ledger_unlink))
        self.assertEqual(code, 0, err)
        self.assertIn(str(ledger_unlink), out)
        self._assert_state(ledger_unlink, "ledger")

        before = list(self.conn.iterdump())
        code, _, err = self.run_holo("finding", "unlink", str(ledger_unlink))
        self.assertEqual(code, 1)
        self.assertIn("ledger", err)
        self.assertEqual(list(self.conn.iterdump()), before)

    def test_dispatch_commits_linked_settlement_before_filing_own_follow_ups(self):
        finish_run(self.conn, self.run_id, "merged")
        fix_key = self.file_ticket()
        fix_ticket = store.read.ticket_by_identifier(self.conn, fix_key)
        ledger_id = self.add_follow_up("guardrail", "Durable closeout link",
                                       settle_as="ledger")
        store.follow_ups.link_follow_up(self.conn, ledger_id, fix_key)
        store.tickets.transition(self.conn, fix_ticket.id, "in_flight")
        fix_run = store.claim(self.conn, self.project_id, fix_ticket.id)
        advance_phase(self.conn, fix_run, "merging")

        with (patch("holophyte.loop.pipeline.run_task", return_value="d" * 40),
              patch("holophyte.loop.dispatch.settle_follow_ups",
                    side_effect=KeyboardInterrupt("stopped mid-filing"))):
            with self.assertRaises(KeyboardInterrupt):
                dispatch._dispatch(
                    self.project, self.conn, fix_run, self.board,
                    {"id": fix_key}, fix_ticket.id, refresh=False)

        self.assertEqual(self.read(
            f"SELECT outcome FROM runs WHERE id = {fix_run}"), [("merged",)])
        self._assert_state(ledger_id, "addressed", addressed_by=fix_key)

    def test_cli_refuses_link_once_fixing_run_is_recorded_merged(self):
        finish_run(self.conn, self.run_id, "merged")
        fix_key = self.file_ticket()
        fix_ticket = store.read.ticket_by_identifier(self.conn, fix_key)
        ledger_id = self.add_follow_up("guardrail", "Late link attempt",
                                       settle_as="ledger")
        store.tickets.transition(self.conn, fix_ticket.id, "in_flight")
        fix_run = store.claim(self.conn, self.project_id, fix_ticket.id)
        advance_phase(self.conn, fix_run, "merging")
        release_run(self.conn, fix_run, True, merge_sha="e" * 40)
        before = list(self.conn.iterdump())

        code, _, err = self.run_holo("finding", "link", str(ledger_id), fix_key)
        self.assertNotEqual(code, 0)
        self.assertIn("merged", err)
        self.assertEqual(list(self.conn.iterdump()), before)

    def test_direct_merge_failed_after_hook_settles_existing_and_refuses_new_link(self):
        fix_key, ledger_before = self._link_ledger("Before after-hook")
        ledger_after = self.add_follow_up("guardrail", "After after-hook",
                                          settle_as="ledger")
        self.project.config_path.write_text(NATIVE + '[merge]\nafter = ["false"]\n')
        self.project._config = None
        before_main = self.git("rev-parse", "main")
        out = self.run_loop(Commit("land before after hook"), APPROVE,
                            board=self.board)
        self.assertNotEqual(self.git("rev-parse", "main"), before_main, out)
        self.assertEqual(self._ticket_run(fix_key, "t.status, r.phase, r.outcome"),
                         ("blocked_on_operator", "blocked_on_operator", None))
        self._assert_state(ledger_before, "addressed", addressed_by=fix_key)
        before_dump = list(self.conn.iterdump())
        code, _, err = self.run_holo("finding", "link", str(ledger_after), fix_key)
        self.assertNotEqual(code, 0)
        self.assertIn("merged", err)
        self.assertEqual(list(self.conn.iterdump()), before_dump)

    def test_transient_sqlite_lock_in_settlement_retries_and_addresses_finding(self):
        fix_key, ledger_id = self._link_ledger("Transient lock on merge")
        from holophyte.loop import merge_gate
        real_settle = store.follow_ups.settle_linked_follow_ups
        real_retire = merge_gate.retire_merged_worktree
        calls, before_dispatch = 0, []

        def flaky_settle(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise sqlite3.OperationalError("database is locked")
            return real_settle(*args, **kwargs)

        def observe(*args, **kwargs):
            before_dispatch.append((calls, self.follow_ups_by_id()[ledger_id]))
            return real_retire(*args, **kwargs)

        with patch.object(store.follow_ups, "settle_linked_follow_ups",
                          side_effect=flaky_settle), \
                patch.object(merge_gate, "retire_merged_worktree",
                             side_effect=observe):
            out = self.run_loop(Commit("fix under lock"), APPROVE,
                                board=self.board)
        self.assertEqual(len(before_dispatch), 1, out)
        self.assertEqual(before_dispatch[0][0], 2)
        early = before_dispatch[0][1]
        self.assertEqual((early.state, early.addressed_by, early.being_fixed_by),
                         ("addressed", fix_key, None))
        self.assertEqual(self._ticket_run(fix_key, "r.outcome"), ("merged",), out)
        self._assert_state(ledger_id, "addressed", addressed_by=fix_key)

    def test_cancel_and_link_during_post_merge_cleanup_are_refused(self):
        fix_key, ledger_id, late_id, rev = self._linked_pair("Cancel cleanup")
        from holophyte.loop import merge_gate
        real_retire, probed = merge_gate.retire_merged_worktree, []

        def probe(*args, **kwargs):
            probed.append(self._probe_cancel_and_link(
                fix_key, rev, late_id, "cleanup cancel"))
            return real_retire(*args, **kwargs)

        with patch.object(merge_gate, "retire_merged_worktree", side_effect=probe):
            out = self.run_loop(Commit("land before cleanup"), APPROVE,
                                board=self.board)
        self.assertEqual(len(probed), 1, out)
        self._assert_probe_refused(*probed[0], "already landed", "merged")
        self.assertEqual(self._ticket_run(fix_key, "r.outcome, t.boardColumn"),
                         ("merged", "ready"), out)
        self._assert_settled_pair(ledger_id, late_id, fix_key)

    def test_pr_merge_cleanup_refuses_cancel_and_link_without_writes(self):
        from holophyte.pr import github, merge_queue, pr_status, pullrequest
        fix_key, ledger_id, late_id, rev = self._linked_pair("PR merge cleanup")
        pr_run, branch, wt, sha = self._start_pr_run(fix_key, "pr-cleanup")
        merge_sha, probed = "c" * 40, []
        real_retire = pullrequest.retire_merged_worktree

        def probe(*args, **kwargs):
            before = list(self.conn.iterdump())
            cancel, link = self._probe_cancel_and_link(
                fix_key, rev, late_id, "pr cleanup cancel")
            probed.append((cancel, link, before, list(self.conn.iterdump())))
            return real_retire(*args, **kwargs)

        with patch.object(merge_queue, "merge_queue_required", return_value=False), \
                patch.object(github, "merge_pull_request", return_value=merge_sha), \
                patch.object(pullrequest, "retire_merged_worktree",
                             side_effect=probe), \
                patch("sys.stdout", io.StringIO()):
            landed = pullrequest._merge_pr(
                self.project, self.conn, pr_run, self.board, fix_key, branch,
                wt, sha, 1, pr_status.parse_pr_url(URL))
        self.assertEqual(landed, merge_sha)
        [(cancel, link, before_dump, after_dump)] = probed
        self._assert_probe_refused(cancel, link, "already landed", "merged")
        self.assertEqual(after_dump, before_dump)
        self.assertEqual(self._ticket_run(fix_key, "r.mergeSha, t.boardColumn"),
                         (merge_sha, "ready"))
        self._assert_settled_pair(ledger_id, late_id, fix_key)

    def test_persistent_record_merge_landed_lock_still_merges_and_addresses(self):
        fix_key, ledger_id = self._link_ledger("Locked mergeSha write")
        before_main, calls = self.git("rev-parse", "main").strip(), 0

        def always_locked(*args, **kwargs):
            nonlocal calls
            calls += 1
            raise sqlite3.OperationalError("database is locked")

        with patch.object(store, "record_merge_landed", side_effect=always_locked):
            out = self.run_loop(Commit("land under merge-sha lock"), APPROVE,
                                board=self.board)
        after_main = self.git("rev-parse", "main").strip()
        self.assertGreaterEqual(calls, 3)
        self.assertNotEqual(after_main, before_main, out)
        self.assertEqual(self._ticket_run(fix_key, "r.outcome, r.mergeSha, t.status"),
                         ("merged", after_main, "merged"), out)
        self._assert_state(ledger_id, "addressed", addressed_by=fix_key)

    def test_cancel_before_git_merge_aborts_without_advancing_main(self):
        fix_key, ledger_id = self._link_ledger("Cancel before merge")
        (rev,) = self.read(
            f"SELECT revision FROM tickets WHERE linearIdentifier = '{fix_key}'")[0]
        before_main = self.git("rev-parse", "main")
        from holophyte.loop import merge_gate
        real_commit_findings, cancel_results = merge_gate.commit_findings, []

        def cancel_before_merge(*args, **kwargs):
            cancel_results.append(
                self._run_cancel(fix_key, rev, "cancel before merge"))
            return real_commit_findings(*args, **kwargs)

        with patch.object(merge_gate, "commit_findings",
                          side_effect=cancel_before_merge):
            out = self.run_loop(Commit("should not land"), APPROVE,
                                board=self.board)
        self.assertEqual(len(cancel_results), 1, out)
        self.assertEqual(cancel_results[0][0], 0, cancel_results[0][1])
        self.assertEqual(self.git("rev-parse", "main"), before_main, out)
        self.assertEqual(
            self._ticket_run(fix_key, "r.outcome, t.status, t.boardColumn"),
            ("abandoned", "abandoned", "canceled"), out)
        self._assert_state(ledger_id, "ledger")

    def test_cancel_refused_and_link_allowed_during_git_merge(self):
        fix_key, ledger_id, late_id, rev = self._linked_pair("During git merge")
        from holophyte.loop import merge_gate
        real_run, probed = merge_gate.subprocess.run, []

        def probe(cmd, *args, **kwargs):
            if isinstance(cmd, list) and cmd[:3] == ["git", "merge", "--no-ff"]:
                probed.append(self._probe_cancel_and_link(
                    fix_key, rev, late_id, "mid-merge cancel"))
            return real_run(cmd, *args, **kwargs)

        with patch.object(merge_gate.subprocess, "run", side_effect=probe):
            out = self.run_loop(Commit("land through git merge"), APPROVE,
                                board=self.board)
        self.assertEqual(len(probed), 1, out)
        cancel, link = probed[0]
        self.assertEqual((cancel[0], link[0]), (1, 0), (cancel, link))
        self.assertIn("merging", cancel[1])
        self.assertEqual(self._ticket_run(fix_key, "r.outcome, t.boardColumn"),
                         ("merged", "ready"), out)
        self._assert_state(ledger_id, "addressed", addressed_by=fix_key)
        self._assert_state(late_id, "addressed", addressed_by=fix_key)

    def test_persistent_settlement_lock_keeps_landed_merge_and_retries_later(self):
        fix_key, ledger_id = self._link_ledger("Persistent lock recovery")
        before_main = self.git("rev-parse", "main").strip()
        with patch.object(
                store.follow_ups, "settle_linked_follow_ups",
                side_effect=sqlite3.OperationalError("database is locked")):
            out = self.run_loop(Commit("land under persistent lock"), APPROVE,
                                board=self.board)
        after_main = self.git("rev-parse", "main").strip()
        self.assertNotEqual(after_main, before_main, out)
        self.assertEqual(self._ticket_run(fix_key, "r.outcome, r.mergeSha, t.status"),
                         ("merged", after_main, "merged"), out)
        self._assert_state(ledger_id, "being_fixed", being_fixed_by=fix_key)
        self.run_loop(board=self.board)
        self._assert_state(ledger_id, "addressed", addressed_by=fix_key)

    def test_parked_pr_reconciliation_does_not_settle_linked_finding(self):
        self._finish_origin()
        pr_key, ledger_id = self._link_ledger("Parked PR out of scope")
        pr_ticket = store.read.ticket_by_identifier(self.conn, pr_key)
        store.tickets.transition(self.conn, pr_ticket.id, "in_flight")
        pr_run = store.claim(self.conn, self.project_id, pr_ticket.id)
        advance_phase(self.conn, pr_run, "merge_gate")
        store.park(self.conn, pr_run, "awaiting_merge_approval",
                   "waiting on PR", pr_url=URL, candidate_sha="a" * 40)
        store.tickets.transition(self.conn, pr_ticket.id, "blocked_on_operator")
        self._reconcile_pr(pr_key, "b" * 40)
        self.assertEqual(self.read(
            f"SELECT outcome, mergeSha FROM runs WHERE id = {pr_run}"),
            [("merged", "b" * 40)])
        self._assert_state(ledger_id, "being_fixed", being_fixed_by=pr_key)
        self.run_loop(board=self.board)
        self._assert_state(ledger_id, "being_fixed", being_fixed_by=pr_key)

    def test_pr_merge_queue_poll_refuses_cancel_and_allows_link(self):
        from holophyte.pr import pr_status
        fix_key, ledger_id, late_id, rev = self._linked_pair("PR merge queue")
        merge_sha, probed = "d" * 40, []
        polls = iter([self._q_resp(queued=True),
                      self._q_resp(merged=True, oid=merge_sha)])
        still_queued = pr_status.PullStatus(
            merged=False, closed=False, in_merge_queue=True)
        def snap():
            return tuple(self.read(sql) for sql in (
                "SELECT id, status, boardColumn, revision FROM tickets",
                "SELECT id, phase, outcome, stopRequested, endedAt FROM runs",
                "SELECT * FROM interventions"))

        def probe(_seconds):
            before = snap()
            with patch.object(pr_status, "pull_status",
                              return_value=still_queued):
                cancel, link = self._probe_cancel_and_link(
                    fix_key, rev, late_id, "queue cancel")
            probed.append((cancel, link, before, snap()))

        landed = self._merge_queued(
            fix_key, "pr-queue", graphql=lambda *a, **k: next(polls),
            sleep=probe)
        self.assertEqual(landed, merge_sha)
        [(cancel, link, before, after)] = probed
        self.assertEqual((cancel[0], link[0]), (1, 0), (cancel, link))
        self.assertIn("merging", cancel[1])
        self.assertEqual(after, before)
        self._assert_state(ledger_id, "addressed", addressed_by=fix_key)
        self._assert_state(late_id, "addressed", addressed_by=fix_key)

        park_key, park_ledger = self._link_ledger("Queue ejected")
        self._merge_queued(park_key, "pr-ejected",
                           graphql=lambda *a, **k: self._q_resp(),
                           expect_park=True)
        self.cancel_ticket(park_key, "dequeued")
        self._assert_state(park_ledger, "ledger")

    def test_pr_merge_queue_timeout_refuses_cancel_and_settles_on_reconcile(self):
        from holophyte.pr import pr_status
        self._finish_origin()
        fix_key, ledger_id, late_id, rev = self._linked_pair("Queue timeout")
        ticks = iter([0.0, 9999.0])
        self._merge_queued(
            fix_key, "pr-timeout",
            graphql=lambda *a, **k: self._q_resp(queued=True),
            ticks=lambda: next(ticks), expect_park=True)

        before = list(self.conn.iterdump())
        still_queued = pr_status.PullStatus(
            merged=False, closed=False, in_merge_queue=True)
        with patch.object(pr_status, "pull_status", return_value=still_queued):
            cancel = self._run_cancel(fix_key, rev, "cancel while queued")
            self.assertEqual(cancel[0], 1, cancel[1])
            self.assertIn("merge queue", cancel[1])
            self.assertEqual(list(self.conn.iterdump()), before)
            self.assertEqual(
                self.run_holo("finding", "link", str(late_id), fix_key)[0], 0)
        self._reconcile_pr(fix_key, "e" * 40)
        self._assert_state(ledger_id, "addressed", addressed_by=fix_key)
        self._assert_state(late_id, "addressed", addressed_by=fix_key)

        retry_key, retry_ledger = self._link_ledger("Queue timeout retry")
        ticks2 = iter([0.0, 9999.0])
        self._merge_queued(
            retry_key, "pr-timeout-retry",
            graphql=lambda *a, **k: self._q_resp(queued=True),
            ticks=lambda: next(ticks2), expect_park=True)
        with patch.object(
                store.follow_ups, "settle_linked_follow_ups",
                side_effect=sqlite3.OperationalError("database is locked")):
            self._reconcile_pr(retry_key, "f" * 40)
        self._assert_state(retry_ledger, "being_fixed",
                           being_fixed_by=retry_key)
        self.run_loop(board=self.board)
        self._assert_state(retry_ledger, "addressed", addressed_by=retry_key)

    def test_queue_timeout_ejection_allows_immediate_cancel_without_reconcile(self):
        from holophyte.pr import pr_status
        self._finish_origin()
        fix_key, ledger_id, late_id, rev = self._linked_pair("Queue timeout ejected")
        ticks = iter([0.0, 9999.0])
        self._merge_queued(
            fix_key, "pr-timeout-eject",
            graphql=lambda *a, **k: self._q_resp(queued=True),
            ticks=lambda: next(ticks), expect_park=True)
        before = list(self.conn.iterdump())
        merged = pr_status.PullStatus(
            merged=True, closed=True, merge_sha="4" * 40, merged_by="octocat")
        with patch.object(pr_status, "pull_status", return_value=merged):
            refused = self._run_cancel(fix_key, rev, "already merged")
            link = self.run_holo("finding", "link", str(late_id), fix_key)
        self.assertEqual(refused[0], 1, refused[1])
        self.assertIn("already merged", refused[1])
        self.assertNotEqual(link[0], 0)
        self.assertIn("merged", link[2])
        self.assertEqual(list(self.conn.iterdump()), before)
        self._assert_state(ledger_id, "being_fixed", being_fixed_by=fix_key)
        self._assert_state(late_id, "ledger")
        reads = []
        def ejected(target, pull):
            reads.append(pull.url)
            return pr_status.PullStatus(
                merged=False, closed=False, in_merge_queue=False)
        with patch.object(pr_status, "pull_status", side_effect=ejected):
            self.cancel_ticket(fix_key, "ejected from queue")
        self.assertEqual(reads, [URL])
        self._assert_state(ledger_id, "ledger")

    def test_queue_timeout_keeps_cancel_guard_across_babysit_wake_until_merge(self):
        from holophyte.pr import pr_status
        self._finish_origin()
        fix_key, ledger_id, _, rev = self._linked_pair("Queue babysit wake")
        ticks = iter([0.0, 9999.0])
        self._merge_queued(
            fix_key, "pr-babysit",
            graphql=lambda *a, **k: self._q_resp(queued=True),
            ticks=lambda: next(ticks), expect_park=True)
        out = io.StringIO()
        with patch.object(sys, "stdout", out):
            code = holophyte.cli.entry.cli(
                [str(self.target), "--babysit", fix_key, "--note", "wake"])
        self.assertIn(code, (0, None), out.getvalue())
        self.assertEqual(self._ticket_run(fix_key, "t.status, r.outcome"),
                         ("ready", "abandoned"))
        before = list(self.conn.iterdump())
        still_queued = pr_status.PullStatus(
            merged=False, closed=False, in_merge_queue=True)
        with patch.object(pr_status, "pull_status", return_value=still_queued):
            cancel = self._run_cancel(fix_key, rev, "cancel after babysit")
        self.assertEqual(cancel[0], 1, cancel[1])
        self.assertIn("merge queue", cancel[1])
        self.assertEqual(list(self.conn.iterdump()), before)
        self._assert_state(ledger_id, "being_fixed", being_fixed_by=fix_key)
        self._reconcile_pulls(pr_status.PullStatus(
            merged=True, closed=True, merge_sha="1" * 40, merged_by="octocat"))
        self.assertEqual(self._ticket_run(fix_key, "t.status, r.outcome"),
                         ("merged", "abandoned"))
        self._assert_state(ledger_id, "addressed", addressed_by=fix_key)

    def test_queue_poll_502_failure_reconciles_merge_and_settles_linked_finding(self):
        from holophyte.pr import pr_status
        self._finish_origin()
        fix_key, ledger_id, _, rev = self._linked_pair("Queue 502 merge")
        self._fail_queued_on_502(fix_key, "pr-502")
        self.assertEqual(self._ticket_run(fix_key, "r.outcome"), ("failed",))
        still_queued = pr_status.PullStatus(
            merged=False, closed=False, in_merge_queue=True)
        with patch.object(pr_status, "pull_status", return_value=still_queued):
            cancel = self._run_cancel(fix_key, rev, "cancel after 502")
        self.assertEqual(cancel[0], 1, cancel[1])
        self.assertIn("merge queue", cancel[1])
        self._reconcile_pulls(pr_status.PullStatus(
            merged=True, closed=True, merge_sha="2" * 40, merged_by="octocat"))
        self.assertEqual(self._ticket_run(fix_key, "t.status, r.outcome"),
                         ("merged", "failed"))
        self._assert_state(ledger_id, "addressed", addressed_by=fix_key)

        retry_key, retry_ledger = self._link_ledger("Queue 502 retry")
        self._fail_queued_on_502(retry_key, "pr-502-retry")
        with patch.object(
                store.follow_ups, "settle_linked_follow_ups",
                side_effect=sqlite3.OperationalError("database is locked")):
            self._reconcile_pulls(pr_status.PullStatus(
                merged=True, closed=True, merge_sha="3" * 40,
                merged_by="octocat"))
        self.assertEqual(self._ticket_run(retry_key, "t.status, r.outcome"),
                         ("merged", "failed"))
        self._assert_state(retry_ledger, "being_fixed",
                           being_fixed_by=retry_key)
        self.run_loop(board=self.board)
        self._assert_state(retry_ledger, "addressed", addressed_by=retry_key)

    def test_lost_direct_merge_and_enqueue_502_preserve_guard_and_settle(self):
        from holophyte.pr import pr_status
        self._finish_origin()
        dir_key, dir_ledger, late_id, dir_rev = self._linked_pair("Direct 502")
        self._fail_pr_merge_on_502(dir_key, "pr-direct-502", queued=False)
        before = list(self.conn.iterdump())
        merged = pr_status.PullStatus(
            merged=True, closed=True, merge_sha="5" * 40, merged_by="octocat")
        with patch.object(pr_status, "pull_status", return_value=merged):
            cancel, link = self._probe_cancel_and_link(
                dir_key, dir_rev, late_id, "cancel direct 502")
        self._assert_probe_refused(cancel, link, "already merged", "merged")
        self.assertEqual(list(self.conn.iterdump()), before)
        self._reconcile_pulls(merged)
        self.assertEqual(self._ticket_run(dir_key, "t.status, r.outcome"),
                         ("merged", "failed"))
        self._assert_settled_pair(dir_ledger, late_id, dir_key)

        enq_key, enq_ledger, _, enq_rev = self._linked_pair("Enqueue 502")
        self._fail_pr_merge_on_502(
            enq_key, "pr-enqueue-502", queued=True, fail_enqueue=True)
        before = list(self.conn.iterdump())
        still_queued = pr_status.PullStatus(
            merged=False, closed=False, in_merge_queue=True)
        with patch.object(pr_status, "pull_status", return_value=still_queued):
            cancel = self._run_cancel(enq_key, enq_rev, "cancel enqueue 502")
        self.assertEqual(cancel[0], 1, cancel[1])
        self.assertIn("merge queue", cancel[1])
        self.assertEqual(list(self.conn.iterdump()), before)
        self._assert_state(enq_ledger, "being_fixed", being_fixed_by=enq_key)
        self._reconcile_pulls(pr_status.PullStatus(
            merged=True, closed=True, merge_sha="6" * 40, merged_by="octocat"))
        self._assert_state(enq_ledger, "addressed", addressed_by=enq_key)

        retry_key, retry_ledger = self._link_ledger("Direct 502 retry")
        self._fail_pr_merge_on_502(retry_key, "pr-direct-502-retry", queued=False)
        with patch.object(
                store.follow_ups, "settle_linked_follow_ups",
                side_effect=sqlite3.OperationalError("database is locked")):
            self._reconcile_pulls(pr_status.PullStatus(
                merged=True, closed=True, merge_sha="7" * 40,
                merged_by="octocat"))
        self._assert_state(retry_ledger, "being_fixed",
                           being_fixed_by=retry_key)
        self.run_loop(board=self.board)
        self._assert_state(retry_ledger, "addressed", addressed_by=retry_key)

    def test_follow_up_events_capture_default_timestamp_before_writer_lock(self):
        fu = store.follow_ups
        fix_key, cancel_key = self.file_ticket(), self.file_ticket()
        fix_run = store.claim(
            self.conn, self.project_id,
            store.read.ticket_by_identifier(self.conn, fix_key).id)
        f1 = self.add_follow_up("guardrail", "Lock manual", settle_as="ledger")
        f2 = self.add_follow_up("guardrail", "Lock settle", settle_as="ledger")
        f3 = self.add_follow_up("guardrail", "Lock cancel", settle_as="ledger")
        fu.link_follow_up(self.conn, f2, fix_key)
        fu.link_follow_up(self.conn, f3, cancel_key)
        for kind, row_id, fn, args in (
                ("follow_up_linked", f1, fu.link_follow_up, (f1, fix_key)),
                ("follow_up_unlinked", f1, fu.unlink_follow_up, (f1,)),
                ("follow_up_addressed", f1, fu.address_follow_up, (f1, fix_key)),
                ("follow_up_addressed", f2, fu.settle_linked_follow_ups, (fix_run,)),
                ("follow_up_unlinked", f3, fu.unlink_ticket_follow_ups,
                 (self.project_id, cancel_key))):
            with self.subTest(kind=kind, row_id=row_id):
                called, at, released = event_at_under_lock(
                    self.project.store_path, self.conn, kind, row_id, fn, args)
                self.assertTrue(called <= at < released)

    def test_link_on_v75_store_refuses_unknown_untouched_and_migrates_valid(self):
        fix_key = self.file_ticket()
        ledger_id = self.add_follow_up("guardrail", "v75 link", settle_as="ledger")
        before = self._downgrade_store_v75()
        code, _, err = self.run_holo("finding", "link", str(ledger_id), "NAT-999")
        self.assertNotEqual(code, 0)
        self.assertIn("not a ticket of this project", err)
        with closing(sqlite3.connect(str(self.project.store_path))) as raw:
            self.assertEqual(raw.execute("PRAGMA user_version").fetchone()[0], 75)
            self.assertEqual(list(raw.iterdump()), before)
        code, _, err = self.run_holo("finding", "link", str(ledger_id), fix_key)
        self.assertEqual(code, 0, err)
        self.conn = open_store(self.project)
        self.assertEqual(
            self.conn.execute("PRAGMA user_version").fetchone()[0],
            store.schema.SCHEMA_VERSION)
        self._assert_state(ledger_id, "being_fixed", being_fixed_by=fix_key)


if __name__ == "__main__":
    unittest.main()
