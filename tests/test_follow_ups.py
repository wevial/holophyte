"""A fix commit's FOLLOW_UP lines: captured pending, settled when the run merges.

Run: python3 -m unittest discover -s tests -p 'test_follow_ups.py' -v
"""
from __future__ import annotations

import io
import json
import os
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
    FakeAgent,
    Idle,
    no_agent_processes,
)
from loop_fixture import VALID_BODY, LoopFixture, StubProvider  # noqa: E402

import holophyte.cli.operator  # noqa: E402
import holophyte.loop.adjudicate  # noqa: E402
import holophyte.loop.implement  # noqa: E402
import holophyte.loop.review_round  # noqa: E402
import store  # noqa: E402
import store.board  # noqa: E402
import store.follow_ups  # noqa: E402
import store.tickets  # noqa: E402
from holophyte.agents.fix_session import fix_turn  # noqa: E402
from holophyte.board import linear_provider  # noqa: E402
from holophyte.board.native_board import NativeBoard  # noqa: E402
from holophyte.board.projection import release_run  # noqa: E402
from holophyte.board.provider import LinearBoard, board_for  # noqa: E402
from holophyte.config.project import state_dir  # noqa: E402
from holophyte.holo import cli as holo_cli  # noqa: E402
from holophyte.host import reconcile, supervisor  # noqa: E402
from holophyte.loop import dispatch, merge_gate  # noqa: E402
from holophyte.loop.follow_ups import capture, settle  # noqa: E402
from holophyte.loop.runs import open_store  # noqa: E402
from holophyte.loop.stop import (  # noqa: E402
    Aborted,
    abort_requested,
    stop_if_requested,
)
from holophyte.pr.pr_status import PullStatus  # noqa: E402
from holophyte.tickets import ticket_template  # noqa: E402
from tests.phase_fixture import (  # noqa: E402
    advance_phase,
    finish_run,
    park_run,
)

NATIVE = '[board]\nkind = "native"\nkey = "NAT"\n'
FEATURE = "FOLLOW_UP(feature): Cache the board read @ provider.py:185"
GUARDRAIL = "- FOLLOW_UP(guardrail): Lint ticket checks for slash patterns"
LEGACY = "FOLLOW_UP: legacy wording"
FIX = f"address the review\n\nADDRESS: fixed the blocker\n{FEATURE}\n{GUARDRAIL}\n"
RETRY = "FOLLOW_UP(feature): Retry the label write @ provider.py:90"
SECOND_FIX = f"address the review again\n\nADDRESS: fixed it\n{RETRY}\n"
URL = "https://github.com/example/repo/pull/12"


def events(conn, run_id, kind):
    return [json.loads(payload) for (payload,) in conn.execute(
        "SELECT payload FROM runEvents WHERE runId = ? AND kind = ?"
        " ORDER BY seq", (run_id, kind))]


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

class Recording(LinearBoard):
    """A Linear board that records each filing instead of calling Linear."""

    def __init__(self, key="KO-900", refusal=None):
        super().__init__("project-under-test", "team-under-test")
        self.key, self.refusal, self.filed = key, refusal, []

    def closed_identifiers(self, identifiers):
        return {}

    def file(self, title, body, estimate, state, priority=None, blockers=(),
             parent=None):
        self.filed.append((title, body, estimate, state))
        if self.refusal is not None:
            raise self.refusal
        return self.key


class LoopRuns(LoopFixture):
    def run_loop(self, *script, board=None):
        fake = FakeAgent(*script)
        out = io.StringIO()
        with no_agent_processes(), patch.object(sys, "stdout", out), \
                patch.object(holophyte.loop.implement, "agent", fake), \
                patch.object(holophyte.loop.review_round, "agent", fake), \
                patch.object(holophyte.loop.adjudicate, "agent", fake), \
                patch("holophyte.review.freshness.critic_admits",
                      return_value=True):
            self.rc = holophyte.cli.operator.main(self.project, board)
        return out.getvalue()

    def store_events(self, kind):
        with closing(open_store(self.project)) as conn:
            return events(conn, 1, kind)


class NativeProject(LoopRuns):
    def setUp(self):
        super().setUp()
        env = {k: v for k, v in os.environ.items() if k != "LINEAR_API_KEY"}
        environ = patch.dict(os.environ, env, clear=True)
        environ.start()
        self.addCleanup(environ.stop)
        self.configure(NATIVE)
        self.board = board_for(self.project)
        self.conn = open_store(self.project)
        self.addCleanup(self.conn.close)
        self.project_id = store.tickets.ensure_project(
            self.conn, self.board.team, self.project.path)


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

    def merge(self, board, *script):
        with patch("holophyte.board.provider.board_for", return_value=board):
            return self.main_output(*script)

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


class _FollowUpCliCase(NativeProject):
    def setUp(self):
        super().setUp()
        self.key = store.board.file_ticket(self.conn, self.project_id, "NAT",
                                           VALID_BODY)
        ticket = store.read.ticket_by_identifier(self.conn, self.key)
        self.run_id = store.claim(self.conn, self.project_id, ticket.id)
        self.seq = 0

    _SETTLERS = {
        "ledger": (store.follow_ups.settle_ledger, ()),
        "filed": (store.follow_ups.settle_filed, ("NAT-90",)),
        "duplicate": (store.follow_ups.settle_duplicate, ("NAT-90",)),
        "superseded": (store.follow_ups.settle_superseded, ("a" * 40,)),
        "unfiled": (store.follow_ups.settle_unfiled, ("board refused",)),
    }

    def add_follow_up(self, kind, text, settle_as=None):
        self.seq += 1
        row_id = store.follow_ups.record_follow_up(
            self.conn, self.run_id, "f" * 40, kind, True, text,
            fingerprint=f"fp-{self.seq}", now=1000 + self.seq)
        if settle_as is not None:
            fn, extra = self._SETTLERS[settle_as]
            fn(self.conn, row_id, *extra, now=2000 + self.seq)
        return row_id

    def file_ticket(self, column="ready"):
        return store.board.file_ticket(
            self.conn, self.project_id, "NAT", VALID_BODY, column=column)

    def cancel_ticket(self, key, note="not needed"):
        (rev,) = self.read(
            "SELECT revision FROM tickets"
            f" WHERE linearIdentifier = '{key}'")[0]
        store.board.cancel_ticket(self.conn, self.project_id, key, rev, note)

    def follow_ups_by_id(self):
        return {row.id: row
                for row in store.follow_ups.follow_ups_since(self.conn, 0)}

    def run_holo(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "stdout", out), patch.object(sys, "stderr", err):
            try:
                code = holo_cli.main([*argv, "-p", str(self.target)])
            except SystemExit as stop:
                code = stop.code if isinstance(stop.code, int) else 1
        return code, out.getvalue(), err.getvalue()


class AddressFollowUpTests(_FollowUpCliCase):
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
        legacy_target = self.target.parent / "legacy-repo"
        legacy_target.mkdir()
        legacy_dir = self.target.parent / "legacy-repo.holophyte"
        legacy_dir.mkdir()
        (legacy_dir / "config.toml").write_text(NATIVE)
        legacy_db = legacy_dir / "store.db"
        conn = store.open(str(legacy_db))
        self.addCleanup(conn.close)
        store.init(conn)
        project_id = store.tickets.ensure_project(
            conn, "native:NAT", legacy_target)
        key = store.board.file_ticket(conn, project_id, "NAT", VALID_BODY)
        fix_key = store.board.file_ticket(conn, project_id, "NAT", VALID_BODY)
        ticket = store.read.ticket_by_identifier(conn, key)
        run_id = store.claim(conn, project_id, ticket.id)
        ledger_id = store.follow_ups.record_follow_up(
            conn, run_id, "f" * 40, "guardrail", True, "Keep legacy untouched",
            fingerprint="legacy-ledger", now=1001)
        store.follow_ups.settle_ledger(conn, ledger_id, now=2001)
        filed_id = store.follow_ups.record_follow_up(
            conn, run_id, "f" * 40, "feature", True, "Already filed",
            fingerprint="legacy-filed", now=1002)
        store.follow_ups.settle_filed(conn, filed_id, "NAT-90", now=2002)
        before = list(conn.iterdump())
        current_dir = state_dir(legacy_target)
        self.assertFalse(current_dir.exists())
        self.assertTrue((legacy_dir / "store.db-wal").exists())

        def run_legacy(*argv):
            out, err = io.StringIO(), io.StringIO()
            with patch.object(sys, "stdout", out), patch.object(sys, "stderr", err):
                try:
                    code = holo_cli.main([*argv, "-p", str(legacy_target)])
                except SystemExit as stop:
                    code = stop.code if isinstance(stop.code, int) else 1
            return code, out.getvalue(), err.getvalue()

        for argv, expected in (
                (("finding", "address", str(ledger_id), "--by", "bad-ref"), 2),
                (("finding", "address", str(ledger_id), "--by", "NAT-999999"), 2),
                (("finding", "address", "9999", "--by", fix_key), 1),
                (("finding", "address", str(filed_id), "--by", fix_key), 1)):
            with self.subTest(argv=argv):
                code, _, _ = run_legacy(*argv)
                self.assertEqual(code, expected)
                self.assertTrue(legacy_db.exists())
                self.assertTrue((legacy_dir / "store.db-wal").exists())
                self.assertTrue((legacy_dir / "config.toml").exists())
                self.assertFalse(current_dir.exists())

        self.assertEqual(list(conn.iterdump()), before)
        conn.close()

        code, out, err = run_legacy(
            "finding", "address", str(ledger_id), "--by", fix_key)
        self.assertEqual(code, 0, err)
        self.assertIn(fix_key, out)
        self.assertFalse(legacy_db.exists())
        self.assertTrue((current_dir / "store.db").exists())
        with closing(store.read.open_readonly(current_dir / "store.db")) as ro:
            by_id = {row.id: row
                     for row in store.follow_ups.follow_ups_since(ro, 0)}
        self.assertEqual((by_id[ledger_id].state, by_id[ledger_id].addressed_by),
                         ("addressed", fix_key))


class LinkFollowUpTests(_FollowUpCliCase):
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
        by_id = self.follow_ups_by_id()
        self.assertEqual((by_id[ledger_id].state,
                          by_id[ledger_id].being_fixed_by,
                          by_id[ledger_id].addressed_by),
                         ("being_fixed", first_fix, None))

        code, _, err = self.run_holo(
            "finding", "link", str(ledger_id), second_fix, "-n", "moved")
        self.assertEqual(code, 0, err)
        code, _, err = self.run_holo(
            "finding", "link", str(unfiled_id), second_fix)
        self.assertEqual(code, 0, err)
        code, _, err = self.run_holo(
            "finding", "link", str(unrelated_id), other_fix)
        self.assertEqual(code, 0, err)
        by_id = self.follow_ups_by_id()
        self.assertEqual((by_id[ledger_id].state,
                          by_id[ledger_id].being_fixed_by),
                         ("being_fixed", second_fix))

        out = self.run_loop(Commit("fix both findings"), APPROVE,
                            board=self.board)
        [(outcome,)] = self.read(
            "SELECT r.outcome FROM runs r JOIN tickets t ON t.id = r.ticketId"
            f" WHERE t.linearIdentifier = '{second_fix}'")
        self.assertEqual(outcome, "merged", out)

        by_id = self.follow_ups_by_id()
        self.assertEqual((by_id[ledger_id].state,
                          by_id[ledger_id].addressed_by,
                          by_id[ledger_id].being_fixed_by),
                         ("addressed", second_fix, None))
        self.assertEqual((by_id[unfiled_id].state,
                          by_id[unfiled_id].addressed_by,
                          by_id[unfiled_id].being_fixed_by),
                         ("addressed", second_fix, None))
        self.assertEqual((by_id[unrelated_id].state,
                          by_id[unrelated_id].being_fixed_by,
                          by_id[unrelated_id].addressed_by),
                         ("being_fixed", other_fix, None))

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

        by_id = self.follow_ups_by_id()
        self.assertEqual((by_id[ledger_cancel].state,
                          by_id[ledger_cancel].being_fixed_by),
                         ("ledger", None))
        self.assertEqual((by_id[unfiled_cancel].state,
                          by_id[unfiled_cancel].being_fixed_by),
                         ("unfiled", None))
        self.assertEqual((by_id[ledger_unlink].state,
                          by_id[ledger_unlink].being_fixed_by),
                         ("being_fixed", unlink_key))

        code, out, err = self.run_holo("finding", "unlink", str(ledger_unlink))
        self.assertEqual(code, 0, err)
        self.assertIn(str(ledger_unlink), out)
        by_id = self.follow_ups_by_id()
        self.assertEqual((by_id[ledger_unlink].state,
                          by_id[ledger_unlink].being_fixed_by),
                         ("ledger", None))

        before = list(self.conn.iterdump())
        code, _, err = self.run_holo("finding", "unlink", str(ledger_unlink))
        self.assertEqual(code, 1)
        self.assertIn("ledger", err)
        self.assertEqual(list(self.conn.iterdump()), before)

    def mirror_open(self, issue_id, key, title="ticket", **extra):
        return store.tickets.mirror_ticket(
            self.conn, self.project_id, linear_issue_id=issue_id,
            linear_identifier=key, title=title,
            acceptance_criteria=["Given x, then y"],
            verification_commands=["echo ok"], **extra)

    @staticmethod
    def canceled_gql(ident, issue_id, name="Canceled"):
        return lambda query, variables=None: {"issues": {
            "pageInfo": {"hasNextPage": False, "endCursor": None},
            "nodes": [{"id": issue_id, "identifier": ident, "archivedAt": None,
                       "state": {"type": "canceled", "name": name},
                       "labels": {"nodes": []}}],
        }}

    def test_renamed_linear_ticket_still_settles_and_unlinks_by_issue_id(self):
        ledger_merge = self.add_follow_up("guardrail", "Survives key rename",
                                          settle_as="ledger")
        ledger_cancel = self.add_follow_up("guardrail", "Cancels after rename",
                                           settle_as="ledger")
        merge_ticket = self.mirror_open("lin-uuid-merge", "OLD-2", "fix")
        self.mirror_open("lin-uuid-cancel", "OLD-3", "drop")
        store.follow_ups.link_follow_up(self.conn, ledger_merge, "OLD-2")
        store.follow_ups.link_follow_up(self.conn, ledger_cancel, "OLD-3")

        self.mirror_open("lin-uuid-merge", "NEW-2", "fix")
        self.mirror_open("lin-uuid-cancel", "NEW-3", "drop")
        by_id = self.follow_ups_by_id()
        self.assertEqual(by_id[ledger_merge].being_fixed_by, "NEW-2")

        finish_run(self.conn, self.run_id, "merged")
        store.tickets.transition(self.conn, merge_ticket, "in_flight")
        fix_run = store.claim(self.conn, self.project_id, merge_ticket)
        store.follow_ups.settle_linked_follow_ups(self.conn, fix_run)

        provider = StubProvider()
        provider.closed = {"NEW-3": "canceled"}
        reconcile._reconcile_mirror(self.conn, self.project_id, provider)

        by_id = self.follow_ups_by_id()
        self.assertEqual((by_id[ledger_merge].state,
                          by_id[ledger_merge].addressed_by,
                          by_id[ledger_merge].being_fixed_by),
                         ("addressed", "NEW-2", None))
        self.assertEqual((by_id[ledger_cancel].state,
                          by_id[ledger_cancel].being_fixed_by),
                         ("ledger", None))
        self.assertEqual(self.read(
            "SELECT status FROM tickets WHERE linearIssueId = 'lin-uuid-cancel'"
        ), [("abandoned",)])

    def test_reconcile_unlinks_canceled_unmirrored_linear_ticket(self):
        finish_run(self.conn, self.run_id, "merged")
        origin = store.read.ticket_by_identifier(self.conn, self.key)
        store.tickets.transition(self.conn, origin.id, "in_flight")
        store.tickets.transition(self.conn, origin.id, "merged")
        self.assertEqual(store.read.open_tickets(self.conn, self.project_id), [])

        cancel_id = self.add_follow_up("guardrail", "Canceled in backlog",
                                       settle_as="ledger")
        moved_cancel_id = self.add_follow_up("guardrail", "Renamed then canceled",
                                             settle_as="ledger")
        moved_open_id = self.add_follow_up("guardrail", "Renamed still open",
                                           settle_as="ledger")
        store.follow_ups.link_follow_up(
            self.conn, cancel_id, "KO-77",
            verified_team="native:NAT", ticket_issue_id="lin-77")
        store.follow_ups.link_follow_up(
            self.conn, moved_cancel_id, "KO-78",
            verified_team="native:NAT", ticket_issue_id="lin-78")
        store.follow_ups.link_follow_up(
            self.conn, moved_open_id, "KO-79",
            verified_team="native:NAT", ticket_issue_id="lin-79")

        by_uuid = {
            "lin-78": {"id": "lin-78", "identifier": "MOVED-78",
                       "project": {"id": "proj-1"}, "archivedAt": None,
                       "state": {"type": "canceled"}},
            "lin-79": {"id": "lin-79", "identifier": "MOVED-79",
                       "project": {"id": "proj-1"}, "archivedAt": None,
                       "state": {"type": "backlog"}},
        }

        def fake_gql(query, variables=None):
            variables = variables or {}
            if "numbers" in variables:
                return {"issues": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [{
                        "id": "lin-77",
                        "identifier": "KO-77",
                        "archivedAt": None,
                        "state": {"type": "canceled", "name": "Duplicate"},
                        "labels": {"nodes": []},
                    }],
                }}
            return {"issue": by_uuid.get(variables.get("id"))}

        board = LinearBoard("proj-1", "native:NAT")
        with patch.object(linear_provider, "_gql", fake_gql):
            supervisor.reconcile_board_closes(
                self.conn, self.project_id, board, self.project,
                10_000, io.StringIO(), 0, {})

        by_id = self.follow_ups_by_id()
        self.assertEqual((by_id[cancel_id].state,
                          by_id[cancel_id].being_fixed_by),
                         ("ledger", None))
        self.assertEqual((by_id[moved_cancel_id].state,
                          by_id[moved_cancel_id].being_fixed_by),
                         ("ledger", None))
        self.assertEqual((by_id[moved_open_id].state,
                          by_id[moved_open_id].being_fixed_by),
                         ("being_fixed", "KO-79"))

    def test_reconcile_parked_pr_canceled_as_duplicate_unlinks_finding(self):
        finish_run(self.conn, self.run_id, "merged")
        fix_ticket_id = self.mirror_open(
            "lin-5", "KO-5", "parked fix", board_state="In Progress")
        ledger_id = self.add_follow_up("guardrail", "Parked duplicate cancel",
                                       settle_as="ledger")
        store.follow_ups.link_follow_up(self.conn, ledger_id, "KO-5")
        store.tickets.transition(self.conn, fix_ticket_id, "in_flight")
        fix_run = store.claim(self.conn, self.project_id, fix_ticket_id)
        store.set_pull_request(self.conn, fix_run, URL, "b" * 40)
        store.tickets.transition(self.conn, fix_ticket_id,
                                 "blocked_on_operator")
        store.set_question(self.conn, fix_ticket_id, "merge?")
        park_run(self.conn, fix_run, "awaiting_merge_approval",
                 "awaiting merge approval")

        duplicate_issue = {
            "id": "lin-5", "identifier": "KO-5", "url": None,
            "title": "parked fix", "description": VALID_BODY, "estimate": 20,
            "priority": 0, "createdAt": None, "updatedAt": None,
            "archivedAt": None,
            "state": {"name": "Duplicate", "type": "canceled"},
            "labels": {"nodes": []},
            "inverseRelations": {"nodes": []},
        }

        def fake_gql(query, variables=None):
            variables = variables or {}
            if "numbers" in variables:
                return {"issues": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [{
                        "id": "lin-5", "identifier": "KO-5", "archivedAt": None,
                        "state": {"type": "canceled", "name": "Duplicate"},
                        "labels": {"nodes": []},
                    }],
                }}
            if variables.get("id") in ("KO-5", "lin-5"):
                return {"issue": duplicate_issue}
            return {"issue": None}

        open_pr = PullStatus(merged=False, closed=False)
        board = LinearBoard("proj-1", "native:NAT")
        with (patch.object(linear_provider, "_gql", fake_gql),
              patch("holophyte.pr.pr_status.pull_status",
                    return_value=open_pr)):
            reconcile._reconcile_mirror(
                self.conn, self.project_id, board, self.project)

        self.assertEqual(self.read(
            f"SELECT status FROM tickets WHERE id = {fix_ticket_id}"
        ), [("abandoned",)])
        self.assertEqual(self.read(
            f"SELECT outcome FROM runs WHERE id = {fix_run}"
        ), [("abandoned",)])
        by_id = self.follow_ups_by_id()
        self.assertEqual((by_id[ledger_id].state,
                          by_id[ledger_id].being_fixed_by),
                         ("ledger", None))

    def test_held_store_mode_key_move_preserves_finding_link(self):
        self.project.config_path.write_text(
            '[board]\nproject_id = "proj-1"\nteam = "native:NAT"\n'
            'mode = "store"\n')
        self.project._config = None
        finish_run(self.conn, self.run_id, "merged")
        store.hold(self.conn, self.project_id, "operator hold")
        moved_id = self.mirror_open("lin-77", "OLD-77", "moved issue")
        ledger_id = self.add_follow_up("guardrail", "Survives held key move",
                                       settle_as="ledger")
        store.follow_ups.link_follow_up(self.conn, ledger_id, "OLD-77")
        looked_up = []

        def fake_gql(query, variables=None):
            variables = variables or {}
            if "numbers" in variables:
                return {"issues": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [],
                }}
            if variables.get("id") == "lin-77":
                looked_up.append("lin-77")
                return {"issue": {
                    "id": "lin-77", "identifier": "NEW-77",
                    "project": {"id": "proj-1"}, "archivedAt": None,
                    "state": {"type": "started"},
                }}
            return {"issue": None}

        board = LinearBoard("proj-1", "native:NAT", store_mode=True)
        memory = supervisor.fresh_memory()
        with patch.object(linear_provider, "_gql", fake_gql):
            supervisor.reconcile_parked_pull_requests(
                self.project, self.conn, 1_000, provider=board,
                out=io.StringIO(), memory=memory)
            supervisor.reconcile_parked_pull_requests(
                self.project, self.conn, 601_000, provider=board,
                out=io.StringIO(), memory=memory)

        self.assertGreaterEqual(len(looked_up), 2)
        self.assertEqual(self.read(
            f"SELECT status, goneSince FROM tickets WHERE id = {moved_id}"
        ), [("ready", None)])
        by_id = self.follow_ups_by_id()
        self.assertEqual((by_id[ledger_id].state,
                          by_id[ledger_id].being_fixed_by),
                         ("being_fixed", "OLD-77"))

    def test_parked_merge_preserves_verified_key_over_stale_mirror(self):
        finish_run(self.conn, self.run_id, "merged")
        fix_ticket_id = self.mirror_open("lin-77", "OLD-77", "parked fix")
        ledger_id = self.add_follow_up("guardrail", "Preserve verified key",
                                       settle_as="ledger")
        store.tickets.transition(self.conn, fix_ticket_id, "in_flight")
        fix_run = store.claim(self.conn, self.project_id, fix_ticket_id)
        store.set_pull_request(self.conn, fix_run, URL, "b" * 40)
        store.tickets.transition(self.conn, fix_ticket_id,
                                 "blocked_on_operator")
        store.set_question(self.conn, fix_ticket_id, "merge?")
        park_run(self.conn, fix_run, "awaiting_merge_approval", "merge?")
        store.follow_ups.link_follow_up(
            self.conn, ledger_id, "NEW-77",
            verified_team="native:NAT", ticket_issue_id="lin-77")
        self.assertEqual(
            self.follow_ups_by_id()[ledger_id].being_fixed_by, "NEW-77")

        merged = PullStatus(merged=True, closed=True, merge_sha="c" * 40,
                            merged_by="octocat")
        with (patch("holophyte.pr.pr_status.pull_status", return_value=merged),
              patch("holophyte.host.reconcile.refresh_findings")):
            reconcile._reconcile_pull_requests(
                self.project, self.conn, self.project_id, StubProvider())

        row = self.follow_ups_by_id()[ledger_id]
        self.assertEqual((row.state, row.addressed_by, row.being_fixed_by),
                         ("addressed", "NEW-77", None))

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
                    self.project, self.conn, fix_run, StubProvider(),
                    {"id": fix_key}, fix_ticket.id, refresh=False)

        self.assertEqual(self.read(
            f"SELECT outcome FROM runs WHERE id = {fix_run}"), [("merged",)])
        row = self.follow_ups_by_id()[ledger_id]
        self.assertEqual((row.state, row.addressed_by, row.being_fixed_by),
                         ("addressed", fix_key, None))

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

    def test_reconcile_unlinks_renamed_canceled_open_mirror_by_issue_id(self):
        finish_run(self.conn, self.run_id, "merged")
        moved_id = self.mirror_open("lin-88", "OLD-88", "moved mirror")
        ledger_id = self.add_follow_up("guardrail", "Moved open mirror cancel",
                                       settle_as="ledger")
        store.follow_ups.link_follow_up(self.conn, ledger_id, "OLD-88")

        def fake_gql(query, variables=None):
            variables = variables or {}
            if "numbers" in variables:
                return {"issues": {"pageInfo": {"hasNextPage": False,
                                                "endCursor": None},
                                   "nodes": []}}
            if variables.get("id") == "lin-88":
                return {"issue": {"id": "lin-88", "identifier": "NEW-88",
                                  "project": {"id": "proj-1"}, "archivedAt": None,
                                  "state": {"type": "canceled"}}}
            return {"issue": None}

        board = LinearBoard("proj-1", "native:NAT")
        with patch.object(linear_provider, "_gql", fake_gql):
            reconcile._reconcile_mirror(
                self.conn, self.project_id, board, self.project)

        self.assertEqual(self.read(
            f"SELECT status FROM tickets WHERE id = {moved_id}"), [("abandoned",)])
        row = self.follow_ups_by_id()[ledger_id]
        self.assertEqual((row.state, row.being_fixed_by), ("ledger", None))

    def test_supervisor_unlinks_canceled_unmirrored_ticket_during_hold(self):
        finish_run(self.conn, self.run_id, "merged")
        store.hold(self.conn, self.project_id, "operator hold")
        ledger_id = self.add_follow_up("guardrail", "Held unmirrored cancel",
                                       settle_as="ledger")
        store.follow_ups.link_follow_up(
            self.conn, ledger_id, "KO-77",
            verified_team="native:NAT", ticket_issue_id="lin-77")

        board = LinearBoard("proj-1", "native:NAT")
        with patch.object(linear_provider, "_gql",
                          self.canceled_gql("KO-77", "lin-77")):
            supervisor.reconcile_parked_pull_requests(
                self.project, self.conn, 10_000, provider=board,
                out=io.StringIO(), memory=supervisor.fresh_memory())

        row = self.follow_ups_by_id()[ledger_id]
        self.assertEqual((row.state, row.being_fixed_by), ("ledger", None))

    def test_direct_merge_failed_after_hook_settles_existing_and_refuses_new_link(self):
        fix_key = self.file_ticket()
        ledger_before = self.add_follow_up("guardrail", "Before after-hook",
                                           settle_as="ledger")
        ledger_after = self.add_follow_up("guardrail", "After after-hook",
                                          settle_as="ledger")
        code, _, err = self.run_holo(
            "finding", "link", str(ledger_before), fix_key)
        self.assertEqual(code, 0, err)
        self.project.config_path.write_text(
            NATIVE + '[merge]\nafter = ["false"]\n')
        self.project._config = None
        before_main = self.git("rev-parse", "main")

        out = self.run_loop(Commit("land before after hook"), APPROVE,
                            board=self.board)
        self.assertNotEqual(self.git("rev-parse", "main"), before_main, out)
        [(status, phase, outcome)] = self.read(
            "SELECT t.status, r.phase, r.outcome FROM tickets t"
            " JOIN runs r ON r.id = t.lastRunId"
            f" WHERE t.linearIdentifier = '{fix_key}'")
        self.assertEqual((status, phase, outcome),
                         ("blocked_on_operator", "blocked_on_operator", None))
        row = self.follow_ups_by_id()[ledger_before]
        self.assertEqual((row.state, row.addressed_by, row.being_fixed_by),
                         ("addressed", fix_key, None))

        before_dump = list(self.conn.iterdump())
        code, _, err = self.run_holo(
            "finding", "link", str(ledger_after), fix_key)
        self.assertNotEqual(code, 0)
        self.assertIn("merged", err)
        self.assertEqual(list(self.conn.iterdump()), before_dump)

    def test_active_pr_merged_on_github_blocks_linear_cancel_abort_and_unlink(self):
        self.project.config_path.write_text(
            '[board]\nproject_id = "proj-1"\nteam = "native:NAT"\n')
        self.project._config = None
        finish_run(self.conn, self.run_id, "merged")
        fix_id = self.mirror_open("lin-94", "KO-94", "active pr fix")
        ledger_id = self.add_follow_up("guardrail", "Active PR merge race",
                                       settle_as="ledger")
        store.follow_ups.link_follow_up(self.conn, ledger_id, "KO-94")
        store.tickets.transition(self.conn, fix_id, "in_flight")
        fix_run = store.claim(self.conn, self.project_id, fix_id, now=10_000)
        store.set_pull_request(self.conn, fix_run, URL, "b" * 40)
        board = LinearBoard("proj-1", "native:NAT")
        merged = PullStatus(merged=True, closed=True, merge_sha="f" * 40,
                            merged_by="octocat")
        with (patch.object(linear_provider, "_gql",
                           self.canceled_gql("KO-94", "lin-94")),
              patch("holophyte.pr.pr_status.pull_status", return_value=merged)):
            supervisor.reconcile_parked_pull_requests(
                self.project, self.conn, 11_000, provider=board,
                out=io.StringIO(), memory=supervisor.fresh_memory())
        self.assertFalse(abort_requested(self.conn, fix_run))
        self.assertEqual(self.read(
            f"SELECT outcome, mergeSha FROM runs WHERE id = {fix_run}"),
            [("merged", "f" * 40)])
        row = self.follow_ups_by_id()[ledger_id]
        self.assertEqual((row.state, row.addressed_by, row.being_fixed_by),
                         ("addressed", "KO-94", None))

        open_id = self.mirror_open("lin-940", "KO-940", "open active pr")
        open_ledger = self.add_follow_up("guardrail", "Open PR cancels",
                                         settle_as="ledger")
        store.follow_ups.link_follow_up(self.conn, open_ledger, "KO-940")
        store.tickets.transition(self.conn, open_id, "in_flight")
        open_run = store.claim(self.conn, self.project_id, open_id, now=11_500)
        store.set_pull_request(self.conn, open_run, URL, "c" * 40)
        still_open = PullStatus(merged=False, closed=False)
        with (patch.object(linear_provider, "_gql",
                           self.canceled_gql("KO-940", "lin-940")),
              patch("holophyte.pr.pr_status.pull_status",
                    return_value=still_open)):
            supervisor.reconcile_parked_pull_requests(
                self.project, self.conn, 12_000, provider=board,
                out=io.StringIO(), memory=supervisor.fresh_memory())
        self.assertTrue(abort_requested(self.conn, open_run))
        with self.assertRaises(Aborted):
            stop_if_requested(self.conn, open_run, "working")
        row = self.follow_ups_by_id()[open_ledger]
        self.assertEqual((row.state, row.being_fixed_by), ("ledger", None))

    def test_active_mirror_mode_run_canceled_aborts_and_unlinks_finding(self):
        self.project.config_path.write_text(
            '[board]\nproject_id = "proj-1"\nteam = "native:NAT"\n')
        self.project._config = None
        finish_run(self.conn, self.run_id, "merged")
        fix_id = self.mirror_open("lin-91", "KO-91", "active fix")
        ledger_id = self.add_follow_up("guardrail", "Active mirror cancel",
                                       settle_as="ledger")
        store.follow_ups.link_follow_up(self.conn, ledger_id, "KO-91")
        store.tickets.transition(self.conn, fix_id, "in_flight")
        fix_run = store.claim(self.conn, self.project_id, fix_id, now=10_000)

        board = LinearBoard("proj-1", "native:NAT")
        with patch.object(linear_provider, "_gql",
                          self.canceled_gql("KO-91", "lin-91")):
            supervisor.reconcile_parked_pull_requests(
                self.project, self.conn, 11_000, provider=board,
                out=io.StringIO(), memory=supervisor.fresh_memory())
        self.assertTrue(abort_requested(self.conn, fix_run))
        with self.assertRaises(Aborted):
            stop_if_requested(self.conn, fix_run, "working")
        row = self.follow_ups_by_id()[ledger_id]
        self.assertEqual((row.state, row.being_fixed_by), ("ledger", None))

        fix_id_2 = self.mirror_open("lin-92", "KO-92", "gate fix")
        ledger_2 = self.add_follow_up("guardrail", "Gate mirror cancel",
                                      settle_as="ledger")
        store.follow_ups.link_follow_up(self.conn, ledger_2, "KO-92")
        store.tickets.transition(self.conn, fix_id_2, "in_flight")
        gate_run = store.claim(self.conn, self.project_id, fix_id_2, now=12_000)
        with patch.object(linear_provider, "_gql",
                          self.canceled_gql("KO-92", "lin-92")):
            with self.assertRaises(Aborted):
                merge_gate._check_contract_at_gate(
                    self.conn, gate_run, board, "KO-92", "lin-92",
                    "holo/ko-92", "a" * 40)

        self.assertEqual(self.read(
            f"SELECT outcome FROM runs WHERE id = {gate_run}"), [("abandoned",)])
        self.assertEqual(self.read(
            f"SELECT status FROM tickets WHERE id = {fix_id_2}"), [("abandoned",)])
        row2 = self.follow_ups_by_id()[ledger_2]
        self.assertEqual((row2.state, row2.being_fixed_by), ("ledger", None))

        unlinked_id = self.mirror_open("lin-93", "KO-93", "unlinked gate")
        store.tickets.transition(self.conn, unlinked_id, "in_flight")
        unlinked_run = store.claim(
            self.conn, self.project_id, unlinked_id, now=13_000)
        with (patch.object(board, "states") as states,
              patch("holophyte.loop.merge_gate.merge_drift",
                    return_value=((), None))):
            merge_gate._check_contract_at_gate(
                self.conn, unlinked_run, board, "KO-93", "lin-93",
                "holo/ko-93", "a" * 40)
        states.assert_not_called()
        self.assertEqual(self.read(
            f"SELECT outcome FROM runs WHERE id = {unlinked_run}"), [(None,)])


if __name__ == "__main__":
    unittest.main()
