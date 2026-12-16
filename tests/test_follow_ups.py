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
    ENQUEUED_AT,
    NATIVE,
    URL,
    FollowUpCliCase,
    LoopRuns,
    NativeProject,
    Recording,
    event_at_under_lock,
    events,
    gh_put_result,
    iso_utc,
    linear_shipped_gql,
    pull_gql,
    queue_nodes,
    replaced_queue_nodes,
)
from loop_fixture import VALID_BODY, LoopFixture  # noqa: E402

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

    def test_linear_local_merge_settles_linked_finding_and_skips_native_guard(self):
        board = Recording(key="KO-901")
        with closing(open_store(self.project)) as conn:
            project_id = store.tickets.ensure_project(
                conn, "team-under-test", self.target)
            prior = store.tickets.mirror_ticket(
                conn, project_id, linear_issue_id="issue-100",
                linear_identifier="KO-100", title="prior",
                acceptance_criteria=["ok"], verification_commands=["true"],
                time_box_ms=20 * 60_000)
            store.tickets.transition(conn, prior, "in_flight")
            prior_run = store.claim(conn, project_id, prior)
            ledger_id = store.follow_ups.record_follow_up(
                conn, prior_run, "f" * 40, "guardrail", True,
                "Settle on Linear merge", fingerprint="fp-lin", now=1000)
            store.follow_ups.settle_ledger(conn, ledger_id, now=2000)
            finish_run(conn, prior_run, "merged")
            store.tickets.transition(conn, prior, "merged")
            store.tickets.mirror_ticket(
                conn, project_id, linear_issue_id="iss-131",
                linear_identifier="KO-131", title="add a thing",
                acceptance_criteria=[
                    "Given the thing, when it runs, then it works"],
                verification_commands=["echo ok"],
                time_box_ms=5 * 60_000)
            store.follow_ups.link_follow_up(conn, ledger_id, "KO-131")

        with patch("holophyte.loop.merge_gate._begin_native_merge",
                   side_effect=AssertionError("native stop guard ran")):
            out = self.merge(board, Commit("linear work"), APPROVE)

        self.assertEqual(self.read(
            "SELECT r.outcome FROM runs r JOIN tickets t ON t.id = r.ticketId"
            " WHERE t.linearIdentifier = 'KO-131'"), [("merged",)], out)
        with closing(store.read.open_readonly(self.project.store_path)) as ro:
            by_id = {row.id: row
                     for row in store.follow_ups.follow_ups_since(ro, 0)}
        self.assertEqual((by_id[ledger_id].state, by_id[ledger_id].addressed_by),
                         ("addressed", "KO-131"))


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
                code, _, _ = self.run_holo(*argv, target=legacy_target)
                self.assertEqual(code, expected)
                self.assertTrue(legacy_db.exists())
                self.assertTrue((legacy_dir / "store.db-wal").exists())
                self.assertTrue((legacy_dir / "config.toml").exists())
                self.assertFalse(current_dir.exists())

        self.assertEqual(list(conn.iterdump()), before)
        conn.close()

        code, out, err = self.run_holo(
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
        fix_key, ledger_id, late_id, rev = self._linked_pair("PR merge cleanup")
        merge_sha, probed = "c" * 40, []

        def probe():
            before = list(self.conn.iterdump())
            cancel, link = self._probe_cancel_and_link(
                fix_key, rev, late_id, "pr cleanup cancel")
            probed.append((cancel, link, before, list(self.conn.iterdump())))

        landed, order = self._run_pr_merge_ordered(
            fix_key, "pr-cleanup", merge_sha, probe)
        self.assertEqual(landed, merge_sha)
        self.assertEqual(order[order.index("merge"):],
                         ["merge", "record_merge_landed", "heartbeat", "retire"])
        [(cancel, link, before_dump, after_dump)] = probed
        self._assert_probe_refused(cancel, link, "already landed", "merged")
        self.assertEqual(after_dump, before_dump)
        self.assertEqual(self._ticket_run(fix_key, "r.mergeSha, t.boardColumn"),
                         (merge_sha, "ready"))
        self._assert_settled_pair(ledger_id, late_id, fix_key)

    def test_cancel_refused_after_pr_merge_run_release_before_ticket_close_out(self):
        fix_key, ledger_id, _, rev = self._linked_pair("Cancel after release")
        merge_sha, probed = "8" * 40, []
        real_settle = store.follow_ups.settle_linked_follow_ups

        def settle_with_cancel_probe(conn, run_id, *args, **kwargs):
            ended, outcome, status = self._ticket_run(
                fix_key, "r.endedAt, r.outcome, t.status")
            if ended is None:
                raise sqlite3.OperationalError("database is locked")
            before = list(self.conn.iterdump())
            cancel = self._run_cancel(fix_key, rev, "cancel after release")
            probed.append((outcome, status, cancel, before,
                           list(self.conn.iterdump())))
            return real_settle(conn, run_id, *args, **kwargs)

        landed = self._dispatch_pr_merge_with_settle_probe(
            fix_key, "pr-post-rel", merge_sha, settle_with_cancel_probe)
        self.assertEqual(landed, merge_sha)
        [(outcome, status, cancel, before_dump, after_dump)] = probed
        self.assertEqual((outcome, status), ("merged", "in_flight"))
        self.assertEqual(cancel[0], 1, cancel[1])
        self.assertIn("already landed", cancel[1])
        self.assertEqual(after_dump, before_dump)
        self.assertEqual(
            self._ticket_run(
                fix_key, "r.outcome, r.mergeSha, t.status, t.boardColumn"),
            ("merged", merge_sha, "merged", "ready"))
        self._assert_state(ledger_id, "addressed", addressed_by=fix_key)

    def test_cancel_before_git_merge_aborts_without_advancing_main(self):
        fix_key, ledger_id = self._link_ledger("Cancel before merge")
        rev = self._revision(fix_key)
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

    def test_settlement_lock_does_not_crash_merged_run(self):
        fix_key, ledger_id = self._link_ledger("Locked settlement direct")
        before_main = self.git("rev-parse", "main").strip()
        with patch.object(
                store.follow_ups, "settle_linked_follow_ups",
                side_effect=sqlite3.OperationalError("database is locked")):
            out = self.run_loop(Commit("land under settlement lock"), APPROVE,
                                board=self.board)
        after_main = self.git("rev-parse", "main").strip()
        self.assertNotEqual(after_main, before_main, out)
        self.assertEqual(self._ticket_run(fix_key, "r.outcome, r.mergeSha, t.status"),
                         ("merged", after_main, "merged"), out)
        self._assert_state(ledger_id, "being_fixed", being_fixed_by=fix_key)
        (run_id,) = self._ticket_run(fix_key, "r.id")
        self.assertTrue(self.read(
            f"SELECT 1 FROM runEvents WHERE runId = {run_id}"
            " AND kind = 'linked_follow_up_settle_failed'"))

    def test_pr_reconciliation_settles_only_confirmed_factory_merges(self):
        from holophyte.loop.gates import InfraFailure
        from holophyte.pr import pr_status
        self._finish_origin()
        pr_key, ledger_id = self._link_ledger("Parked PR external merge")
        late_parked = self.add_follow_up("guardrail", "Late parked PR",
                                         settle_as="ledger")
        pr_run = self._park_pr_ticket(pr_key)
        before_link, reads = list(self.conn.iterdump()), []
        merged_pr = pr_status.PullStatus(
            merged=True, closed=True, merge_sha="b" * 40, merged_by="octocat")
        with patch.object(pr_status, "pull_status",
                          side_effect=lambda _t, p: (reads.append(p.url),
                                                     merged_pr)[1]):
            code, _, err = self.run_holo(
                "finding", "link", str(late_parked), pr_key)
        self.assertEqual((reads, code), ([URL], 1), err)
        self.assertIn("merged", err)
        self.assertEqual(list(self.conn.iterdump()), before_link)
        self._reconcile_pr(pr_key, "b" * 40)
        self.assertEqual(self.read(
            f"SELECT outcome, mergeSha FROM runs WHERE id = {pr_run}"),
            [("merged", "b" * 40)])
        self._assert_state(ledger_id, "being_fixed", being_fixed_by=pr_key)
        self._assert_state(late_parked, "ledger")

        q_key, q_ledger, q_run, q_sha, q_own = self._park_timed_out_queue(
            "Queue timeout factory merge", "pr-timeout-reconcile")
        self._poll_reconcile(pull_gql(q_sha, "e" * 40, queue_events=queue_nodes()))
        self.assertEqual(self.read(
            f"SELECT outcome, mergeSha FROM runs WHERE id = {q_run}"),
            [("merged", "e" * 40)])
        self._assert_state(q_ledger, "addressed", addressed_by=q_key)
        self._assert_state(q_own, "ledger")

        rq_key, rq_ledger, rq_run, rq_sha, rq_own = self._park_timed_out_queue(
            "Requeued same-head entry", "pr-requeued-head")
        self._poll_reconcile(pull_gql(
            rq_sha, "c" * 40, queue_events=replaced_queue_nodes()))
        self.assertEqual(self.read(
            f"SELECT outcome FROM runs WHERE id = {rq_run}"), [("merged",)])
        self._assert_state(rq_ledger, "being_fixed", being_fixed_by=rq_key)
        self._assert_state(rq_own, "pending")

        bb_key, bb_ledger, _, bb_sha, bb_own = self._park_timed_out_queue(
            "Babysit successor queue merge", "pr-babysit-queue")
        bb_run2 = self._babysit_enqueue_refused(bb_key, "pr-babysit-queue", bb_sha)
        self.assertTrue(self._has_event(bb_run2, "pr_merge_cleared"))
        self._poll_reconcile(pull_gql(bb_sha, "d" * 40, queue_events=queue_nodes()))
        self.assertEqual(self.read(
            f"SELECT outcome, mergeSha FROM runs WHERE id = {bb_run2}"),
            [("merged", "d" * 40)])
        self._assert_state(bb_ledger, "addressed", addressed_by=bb_key)
        self._assert_state(bb_own, "ledger")

        fail_key, fail_ledger, fail_run, fail_sha, fail_at = (
            self._fail_direct_pr_request(
                "Failed PR external merge", "pr-failed-reconcile"))
        self._poll_reconcile(pull_gql(
            fail_sha, "9" * 40, merged_by="coworker", viewer="factory-bot",
            merged_at=iso_utc(fail_at)))
        self.assertEqual(self._ticket_run(fail_key, "t.status, r.outcome"),
                         ("merged", "failed"))
        self._assert_state(fail_ledger, "being_fixed", being_fixed_by=fail_key)
        self.assertIn("no factory merge occurred", self.read(
            f"SELECT note FROM interventions WHERE runId = {fail_run}"
            " AND action = 'close_out'")[0][0])

        qf_key, qf_ledger, _, qf_sha, qf_own = self._fail_pr_merge(
            "Queue 502 factory merge", "pr-queue-502", queue=True,
            enqueue=ENQUEUED_AT, graphql=InfraFailure("HTTP 502"))
        self._poll_reconcile(pull_gql(qf_sha, "f" * 40, queue_events=queue_nodes()))
        self.assertEqual(self._ticket_run(qf_key, "t.status, r.outcome"),
                         ("merged", "failed"))
        self._assert_state(qf_ledger, "addressed", addressed_by=qf_key)
        self._assert_state(qf_own, "ledger")

    def test_lost_ack_direct_and_queue_merges_settle_on_reconciliation(self):
        from holophyte.loop.gates import InfraFailure, MergeParked
        from holophyte.pr import github, pr_status
        self._finish_origin()

        pr405 = "https://github.com/example/repo/pull/405"
        d_key, d_ledger, d_run, d_sha, d_own = self._fail_pr_merge(
            "Lost ack direct PUT", "pr-put-drop", queue=False,
            pr_url=pr405, subprocess_run=gh_put_result())
        self.assertFalse(self._has_event(d_run, "pr_merge_cleared"))
        d_at = self._request_at(d_run)
        self._poll_reconcile(pull_gql(
            d_sha, "8" * 40, merged_by="factory-bot", viewer="factory-bot",
            merged_at=iso_utc(d_at)))
        self.assertEqual(self._ticket_run(d_key, "t.status, r.outcome"),
                         ("merged", "failed"))
        self._assert_state(d_ledger, "addressed", addressed_by=d_key)
        self._assert_state(d_own, "ledger")
        [(note,)] = self.read(
            f"SELECT note FROM interventions WHERE runId = {d_run}"
            " AND action = 'close_out'")
        [(led,)] = self.read(
            f"SELECT text FROM ledger WHERE runId = {d_run} ORDER BY id DESC LIMIT 1")
        for text in (note, led):
            self.assertNotIn("no factory merge occurred", text)
            self.assertNotIn("after the run ended", text)
            self.assertIn("factory's merge request", text)
        for num in (409, 422):
            pull = pr_status.parse_pr_url(
                f"https://github.com/example/repo/pull/{num}")
            with patch.object(github.shutil, "which", return_value="/usr/bin/gh"), \
                    patch.object(github.subprocess, "run",
                                 side_effect=gh_put_result()):
                with self.assertRaises(InfraFailure):
                    github.merge_pull_request(self.project, pull, d_sha)

        ref_key, _ = self._link_ledger("HTTP 405 refusal clears marker")
        with self.assertRaises(MergeParked):
            self._run_pr_merge(
                ref_key, "pr-405-refused", pr_url=pr405,
                subprocess_run=gh_put_result(
                    "gh: Pull Request is not mergeable (HTTP 405)"))
        (ref_run,) = self._ticket_run(ref_key, "r.id")
        self.assertTrue(self._has_event(ref_run, "pr_merge_cleared"))

        q_key, q_ledger, q_run, q_sha, _ = self._fail_pr_merge(
            "Lost ack enqueue mutation", "pr-enq-drop", queue=True,
            rest={"node_id": "PR_1"}, graphql=InfraFailure("timed out"))
        self._reconcile_queue_request(q_run, q_sha, "7" * 40, delay_ms=600_000)
        self.assertEqual(self._ticket_run(q_key, "t.status, r.outcome"),
                         ("merged", "failed"))
        self._assert_state(q_ledger, "addressed", addressed_by=q_key)

    def test_graphql_result_error_and_null_entry_preserve_enqueue_request(self):
        from holophyte.loop.gates import InfraFailure, MergeParked
        self._finish_origin()

        key, ledger = self._link_ledger("GraphQL result field error")
        field_err = {
            "data": {"enqueuePullRequest": {"mergeQueueEntry": None}},
            "errors": [{"message": "Could not load mergeQueueEntry",
                        "path": ["enqueuePullRequest", "mergeQueueEntry"]}],
        }
        run_id, sha, _, exc = self._run_queue_gql_call(
            key, "pr-gql-field-err", field_err)
        self.assertIsInstance(exc, InfraFailure)
        self.assertFalse(self._has_event(run_id, "pr_merge_cleared"))
        store.record_ledger(self.conn, run_id, "failure", str(exc))
        store.release(self.conn, run_id, "failed", str(exc))
        self._reconcile_queue_request(run_id, sha, "6" * 40, delay_ms=60_000)
        self.assertEqual(self._ticket_run(key, "t.status, r.outcome"),
                         ("merged", "failed"))
        self._assert_state(ledger, "addressed", addressed_by=key)

        ref_key, _ = self._link_ledger("Definitive GraphQL enqueue refusal")
        refusal = {
            "data": {"enqueuePullRequest": None},
            "errors": [{"type": "UNPROCESSABLE", "path": ["enqueuePullRequest"],
                        "message": "Pull request is not mergeable"}],
        }
        ref_run, _, _, ref_exc = self._run_queue_gql_call(
            ref_key, "pr-gql-refused", refusal)
        self.assertIsInstance(ref_exc, MergeParked)
        self.assertTrue(self._has_event(ref_run, "pr_merge_cleared"))

        n_key, _ = self._link_ledger("Null entry immediate land")
        n_run, _, landed, n_exc = self._run_queue_null_entry(
            n_key, "pr-null-land", poll_viewer="factory-bot", oid="5" * 40)
        self.assertIsNone(n_exc)
        self.assertEqual(landed, "5" * 40)
        self.assertFalse(self._has_event(n_run, "merge_queue_enqueued"))
        self.assertFalse(self._has_event(n_run, "merge_queue_left"))

        r_key, r_ledger = self._link_ledger("Null entry reconcile")
        r_run, r_sha, _, r_exc = self._run_queue_null_entry(
            r_key, "pr-null-rec", poll_viewer=None, oid="4" * 40)
        self.assertIsInstance(r_exc, MergeParked)
        self.assertFalse(self._has_event(r_run, "merge_queue_enqueued"))
        self.assertFalse(self._has_event(r_run, "merge_queue_left"))
        self._reconcile_queue_request(r_run, r_sha, "4" * 40)
        self.assertEqual(self._ticket_run(r_key, "t.status, r.outcome"),
                         ("merged", "merged"))
        self._assert_state(r_ledger, "addressed", addressed_by=r_key)

        e_key, e_ledger = self._link_ledger("Null entry external actor")
        e_run, e_sha, _, e_exc = self._run_queue_null_entry(
            e_key, "pr-null-ext", poll_viewer="factory-bot",
            actor="coworker", oid="3" * 40)
        self.assertIsInstance(e_exc, MergeParked)
        self.assertTrue(self._has_event(e_run, "merge_queue_left"))
        self._reconcile_queue_request(e_run, e_sha, "3" * 40, actor="coworker")
        self._assert_state(e_ledger, "being_fixed", being_fixed_by=e_key)

    def test_link_verifies_latest_pr_with_older_unresolved_merge_request(self):
        from holophyte.pr import pr_status
        self._finish_origin()
        pr1 = "https://github.com/example/repo/pull/101"
        pr2 = "https://github.com/example/repo/pull/102"
        fix_key, _, _, _, _ = self._fail_pr_merge(
            "Timed out PR1", "pr-stale-1", queue=False, pr_url=pr1,
            subprocess_run=gh_put_result())
        ticket = store.read.ticket_by_identifier(self.conn, fix_key)
        store.requeue(self.conn, ticket.id, "closed PR1 unmerged")
        self._park_pr_ticket(fix_key, pr_url=pr2)
        late = self.add_follow_up("guardrail", "Link after replacement merged",
                                  settle_as="ledger")
        before = list(self.conn.iterdump())
        unmerged = pr_status.PullStatus(merged=False, closed=True)
        merged = pr_status.PullStatus(merged=True, closed=True,
                                      merge_sha="b" * 40, merged_by="octocat")
        for by_url in ({pr1: unmerged, pr2: merged},
                       {pr1: merged, pr2: pr_status.PullStatus(False, False)}):
            reads = []
            with patch.object(pr_status, "pull_status",
                              side_effect=lambda _t, p, m=by_url, r=reads: (
                                  r.append(p.url), m[p.url])[1]):
                code, _, err = self.run_holo(
                    "finding", "link", str(late), fix_key)
            self.assertNotEqual(code, 0)
            self.assertIn("merged", err)
            self.assertIn(pr2, reads)
            if by_url[pr1].merged:
                self.assertIn(pr1, reads)
            self.assertEqual(list(self.conn.iterdump()), before)

    def test_linear_custom_completed_state_refuses_link_without_writes(self):
        from holophyte.board import linear_provider
        from holophyte.board.board_sync import observe_board
        from holophyte.board.provider import board_for
        shipped_key = self.file_ticket()
        ledger_id = self.add_follow_up("guardrail", "Linear shipped refusal",
                                       settle_as="ledger")
        self.project.config_path.write_text(
            '[board]\nmode = "store"\nproject_id = "proj-1"\nteam = "NAT"\n')
        self.project._config = None
        with patch.object(linear_provider, "_gql", linear_shipped_gql(shipped_key)):
            observe_board(self.project, self.conn, self.project_id,
                          board_for(self.project), 1_700_000_000_000,
                          io.StringIO(), {}, 1)
            self.assertEqual(
                self.read("SELECT boardState, boardColumn FROM tickets"
                          f" WHERE linearIdentifier = '{shipped_key}'"),
                [("Shipped", "ready")])
            before = list(self.conn.iterdump())
            code, _, err = self.run_holo(
                "finding", "link", str(ledger_id), shipped_key)
        self.assertEqual(code, 1)
        self.assertIn("merged", err)
        self.assertEqual(list(self.conn.iterdump()), before)

    def test_cancel_during_pr_pre_merge_reads_stops_before_merge_mutation(self):
        from holophyte.loop.stop import Aborted
        from holophyte.pr import pr_status
        fix_key, ledger_id = self._link_ledger("Cancel during PR details GET")
        rev, cancel_results, methods = self._revision(fix_key), [], []

        def fake_rest(_target, _pull, method, path, payload=None):
            methods.append((method, path))
            if method == "GET":
                cancel_results.append(
                    self._run_cancel(fix_key, rev, "cancel during details GET"))
                return {"title": "Fix", "body": "## Summary\nDone"}
            raise AssertionError(f"unexpected {method} {path}")

        with self.assertRaises(Aborted):
            self._run_pr_merge(fix_key, "pr-get-cancel", rest=fake_rest)
        self.assertEqual((len(cancel_results), cancel_results[0][0]),
                         (1, 0), cancel_results[0][1])
        self.assertEqual([m for m, _ in methods], ["GET"])
        self.assertEqual(
            self._ticket_run(fix_key, "r.outcome, t.status, t.boardColumn"),
            ("abandoned", "abandoned", "canceled"))
        self._assert_state(ledger_id, "ledger")

        q_key, q_ledger = self._link_ledger("Cancel during queue node GET")
        q_rev, q_cancels = self._revision(q_key), []

        def fake_q_rest(_target, _pull, method, path, payload=None):
            q_cancels.append(self._run_cancel(q_key, q_rev, "cancel during node GET"))
            return {"node_id": "PR_node_1"}

        with self.assertRaises(Aborted):
            self._run_pr_merge(
                q_key, "pr-qget", queue=True, rest=fake_q_rest,
                graphql=AssertionError("enqueue called"))
        self.assertEqual(q_cancels[0][0], 0, q_cancels[0][1])
        self._assert_state(q_ledger, "ledger")

        live_key, live_ledger, live_late, live_rev = self._linked_pair(
            "Cancel during PR merge PUT")
        probed, open_pr = [], pr_status.PullStatus(merged=False, closed=False)

        def rest_with_put_probe(_target, _pull, method, path, payload=None):
            if method == "GET":
                return {"title": "Fix", "body": "## Summary\nDone"}
            with patch.object(pr_status, "pull_status", return_value=open_pr):
                probed.append(self._probe_cancel_and_link(
                    live_key, live_rev, live_late, "in-flight merge PUT"))
            return {"merged": True, "sha": "9" * 40}

        _, landed = self._run_pr_merge(
            live_key, "pr-api-cancel", rest=rest_with_put_probe)
        self.assertEqual(landed, "9" * 40)
        [(cancel, link)] = probed
        self.assertEqual((cancel[0], link[0]), (1, 0), (cancel, link))
        self.assertIn("merging", cancel[1])
        self._assert_state(live_ledger, "addressed", addressed_by=live_key)
        self._assert_state(live_late, "addressed", addressed_by=live_key)

    def test_pr_merge_queue_poll_refuses_cancel_and_allows_link(self):
        from holophyte.pr import pr_status
        fix_key, ledger_id, late_id, rev = self._linked_pair("PR merge queue")
        merge_sha, probed = "d" * 40, []
        polls = iter([self._q_resp(queued=True),
                      self._q_resp(merged=True, oid=merge_sha)])
        still_queued = pr_status.PullStatus(
            merged=False, closed=False, in_merge_queue=True)

        def probe(_seconds):
            before = self._snap_cancel_state()
            with patch.object(pr_status, "pull_status", return_value=still_queued):
                cancel, link = self._probe_cancel_and_link(
                    fix_key, rev, late_id, "queue cancel")
            probed.append((cancel, link, before, self._snap_cancel_state()))

        landed = self._merge_queued(
            fix_key, "pr-queue", graphql=lambda *a, **k: next(polls), sleep=probe)
        self.assertEqual(landed, merge_sha)
        [(cancel, link, before, after)] = probed
        self.assertEqual((cancel[0], link[0]), (1, 0), (cancel, link))
        self.assertIn("merging", cancel[1])
        self.assertEqual(after, before)
        self._assert_state(ledger_id, "addressed", addressed_by=fix_key)
        self._assert_state(late_id, "addressed", addressed_by=fix_key)

        park_key, park_ledger = self._link_ledger("Queue ejected")
        self._merge_queued(park_key, "pr-ejected",
                           graphql=lambda *a, **k: self._q_resp(), expect_park=True)
        self.cancel_ticket(park_key, "dequeued")
        self._assert_state(park_ledger, "ledger")

        rep_key, rep_ledger = self._link_ledger("Queue replaced while polling")
        rep_polls = iter([
            self._q_resp(queued=True),
            self._q_resp(queued=True, enqueued_at="2026-12-16T00:02:00Z"),
        ])
        rep_run = self._merge_queued(
            rep_key, "pr-replaced-live",
            graphql=lambda *a, **k: next(rep_polls), expect_park=True)
        self._finish_origin()
        self._poll_reconcile(pull_gql(
            self._run_sha(rep_run), "e" * 40,
            queue_events=replaced_queue_nodes("MANUAL")))
        self._assert_state(rep_ledger, "being_fixed", being_fixed_by=rep_key)

        rep2_key, rep2_ledger = self._link_ledger("Queue replaced and merged")
        rep2_polls = iter([
            self._q_resp(queued=True),
            self._q_resp(merged=True, oid="f" * 40,
                         queue_events=replaced_queue_nodes("MANUAL")),
        ])
        self._merge_queued(
            rep2_key, "pr-replaced-merged",
            graphql=lambda *a, **k: next(rep2_polls), expect_park=True)
        self._assert_state(rep2_ledger, "being_fixed", being_fixed_by=rep2_key)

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
            refused, link = self._probe_cancel_and_link(
                fix_key, rev, late_id, "already merged")
        self._assert_probe_refused(refused, link, "already merged", "merged")
        self.assertEqual(list(self.conn.iterdump()), before)
        self._assert_state(ledger_id, "being_fixed", being_fixed_by=fix_key)
        self._assert_state(late_id, "ledger")
        reads = []
        ejected = pr_status.PullStatus(
            merged=False, closed=False, in_merge_queue=False)
        with patch.object(pr_status, "pull_status",
                          side_effect=lambda _t, p: (reads.append(p.url),
                                                     ejected)[1]):
            self.cancel_ticket(fix_key, "ejected from queue")
        self.assertEqual(reads, [URL])
        self._assert_state(ledger_id, "ledger")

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


if __name__ == "__main__":
    unittest.main()
