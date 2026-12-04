"""HTTP run, shipped and startup-outage read regressions."""
from __future__ import annotations

import contextlib
import io
import json
import socket
import sqlite3
import sys
import threading
from pathlib import Path
from time import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_serve  # noqa: E402 - after the insert; the SLACK tolerance
from babysit_fixture import OperatorNotePass  # noqa: E402
from bot_thread_fixture import BotFindingCases  # noqa: E402
from fake_agent import APPROVE, Commit, Idle  # noqa: E402
from loop_fixture import MergeModeFixture  # noqa: E402
from pool_restart_cases import PreviousBuildCases  # noqa: E402
from serve_fixture import MERGE_SHA, MIN, SEC, ServeTestCase  # noqa: E402

import holophyte.cli.report  # noqa: E402 - after the sys.path insert above
import holophyte.config.project  # noqa: E402 - after the sys.path insert above
import holophyte.loop.pipeline  # noqa: E402 - after the sys.path insert above
import holophyte.pr.pullrequest  # noqa: E402 - after the sys.path insert above
import holophyte.serve.serve_pipeline  # noqa: E402 - after the sys.path insert above
import holophyte.serve.serve_runs  # noqa: E402 - after the sys.path insert above
import store  # noqa: E402 - after the sys.path insert above
import store.stages  # noqa: E402 - after the sys.path insert above
import store.tickets  # noqa: E402 - after the sys.path insert above
from holophyte.config.config_tables import LOOP_KEYS  # noqa: E402
from holophyte.config.project import Project  # noqa: E402
from holophyte.host.registry import Host  # noqa: E402
from tests.phase_fixture import finish_run
from tests.test_serve_host import MACHINE, HostServeCase, bearer
from tests.ticket_url_fixture import assert_api_url
from tests.transcript_fixture import TranscriptCase

SLACK = test_serve.SLACK


class LivePullRequestTests(MergeModeFixture):
    def test_a_fresh_pull_request_is_visible_on_the_live_run(self):
        self.configure('[merge]\nmode = "pr"\napprove = "human"\n')
        self.fake_route()
        observed = []

        def open_and_observe(target, conn, run_id, *args, **kwargs):
            url = holophyte.pr.pullrequest._push_and_open(
                target, conn, run_id, *args, **kwargs)
            observed.append(holophyte.serve.serve_runs.run_detail(
                target, str(run_id)))
            return url

        with patch.object(holophyte.loop.pipeline, "_push_and_open", open_and_observe):
            self.loop(Commit("the scripted work"), APPROVE, Idle(""),
                      provider=self.provider())

        self.assertEqual(len(observed), 1)
        code, body = observed[0]
        self.assertEqual(code, 200)
        run = body["run"]
        self.assertIsNone(run["ended_ms"])
        self.assertEqual(run["phase"], "merge_gate")
        self.assertEqual(run["pr_url"], self.URL)

    def test_a_resumed_pull_request_is_visible_on_the_live_run(self):
        self.configure('[merge]\nmode = "pr"\napprove = "human"\n')
        self.fake_route()
        self.loop(Commit("candidate"), APPROVE, Idle(""),
                  provider=self.provider())
        holophyte.cli.operator.babysit_ticket(
            self.project, "KO-131", "sent back to the babysitter", out=io.StringIO())
        observed = []
        babysit = holophyte.pr.pullrequest.babysitter._babysit

        def observe_resume(run, *args, **kwargs):
            observed.append(holophyte.serve.serve_runs.run_detail(
                run.project, str(run.run_id)))
            return babysit(run, *args, **kwargs)

        with patch.object(holophyte.pr.pullrequest.babysitter, "_babysit",
                          observe_resume):
            self.loop(provider=self.provider())

        self.assertEqual(len(observed), 1)
        code, body = observed[0]
        self.assertEqual(code, 200)
        run = body["run"]
        self.assertEqual(run["id"], 2)
        self.assertIsNone(run["ended_ms"])
        self.assertEqual(run["phase"], "merge_gate")
        self.assertEqual(run["pr_url"], self.URL)


class OperatorNoteDetailTests(OperatorNotePass, MergeModeFixture):
    def test_consuming_round_lists_private_note_and_report_cites_event(self):
        run_id, event_id = self.operator_note_pass(False)
        code, body = holophyte.serve.serve_runs.run_detail(self.project, str(run_id))
        self.assertEqual(code, 200)
        notes = [n for r in body["rounds"] for n in r["operator_notes"]]
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["kind"], "operator_note")
        self.assertEqual(notes[0]["note"], "remove the subheader")
        self.assertEqual(notes[0]["event_id"], event_id)
        with store.open(str(self.project.store_path)) as conn:
            report = "\n".join(holophyte.cli.report.report_lines(conn))
        self.assertIn(f"Run {run_id} round 1: operator_note event {event_id}", report)
        self.assertIn("remove the subheader", report)


class RunsTests(PreviousBuildCases, ServeTestCase):
    def test_url_on_live_attention_board_detail_and_shipped(self):
        assert_api_url(self)

    def expected_rows(self):
        conn = store.open(str(self.db))
        try:
            rows = holophyte.cli.report.report_rows(conn)
        finally:
            conn.close()
        keys = ("ticket", "actual_min", "agent_min", "verify_min",
                "estimate_min", "ratio", "rounds", "outcome", "host",
                "ended_ms", "merge_sha", "wall_min")
        return [dict(zip(keys, row + (ended, sha, (ended - started) / MIN)),
                     ticket_url=None, run=run_id)
                for row, ended, sha, started, run_id in zip(
                    rows, self.ended_at(), self.merge_shas(),
                    self.column("startedAt"), self.column("id"))]

    def ended_at(self):
        return self.column("endedAt")

    def merge_shas(self):
        return self.column("mergeSha")

    def column(self, name):
        conn = store.open(str(self.db))
        try:
            return [value for (value,) in conn.execute(
                f"SELECT {name} FROM runs WHERE endedAt IS NOT NULL"
                " ORDER BY endedAt, id")]
        finally:
            conn.close()

    def test_a_merged_run_carries_its_full_merge_sha(self):
        self.seed_ended()
        self.start()

        code, _headers, body = self.request("GET", "/runs")

        self.assertEqual(code, 200)
        self.assertEqual([r["merge_sha"] for r in body["rows"]],
                         [None, None, MERGE_SHA])
        self.assertEqual(len(MERGE_SHA), 40)

    def test_runs_is_the_report_table_as_json(self):
        self.seed_ended()
        self.start()

        code, headers, body = self.request("GET", "/runs")

        self.assertEqual(code, 200)
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIsNone(body["limit"])
        expected = self.expected_rows()
        self.assertEqual(len(expected), 3)
        self.assertEqual(body["rows"], expected)
        self.assertEqual([r["ticket"] for r in body["rows"]],
                         ["KO-1", "KO-2", "KO-3"])
        self.assertEqual([r["outcome"] for r in body["rows"]],
                         ["merged", "failed", "merged"])
        self.assertEqual([r["rounds"] for r in body["rows"]], [1, 0, 2])
        self.assertIsNone(body["rows"][2]["estimate_min"])
        self.assertIsNone(body["rows"][2]["ratio"])
        self.assertAlmostEqual(body["rows"][0]["ratio"], 0.5)

    def test_runs_split_actual_into_agent_and_verify(self):
        self.seed_ended()
        conn = store.open(str(self.db))
        try:
            # KO-2 was recorded before the store split out verify time.
            for ident, working, verify in (("KO-1", 5 * MIN, 3 * MIN),
                                           ("KO-2", 4 * MIN, None)):
                conn.execute(
                    "UPDATE runs SET workingMs = ?, verifyMs = ? WHERE ticketId ="
                    " (SELECT id FROM tickets WHERE linearIdentifier = ?)",
                    (working, verify, ident))
            conn.commit()
        finally:
            conn.close()
        self.start()

        code, _headers, body = self.request("GET", "/runs")

        self.assertEqual(code, 200)
        self.assertEqual(
            [(r["actual_min"], r["agent_min"], r["verify_min"])
             for r in body["rows"][:2]],
            [(5, 2, 3), (4, 4, None)])

    def test_each_run_carries_its_end_as_ended_ms(self):
        self.seed_ended()
        self.start()
        code, _headers, body = self.request("GET", "/runs")
        self.assertEqual(code, 200)
        ended = [r["ended_ms"] for r in body["rows"]]
        self.assertEqual(ended, self.ended_at())
        self.assertTrue(all(isinstance(ms, int) for ms in ended), ended)
        expected = [self.now - (10 - n) * 60 * MIN + took
                    for n, took in enumerate((10 * MIN, 45 * MIN, 15 * MIN))]
        self.assertEqual(ended, expected)

    def test_limit_keeps_the_first_rows_and_a_bad_limit_is_400(self):
        self.seed_ended()
        self.start()
        code, _headers, body = self.request("GET", "/runs?limit=2")
        self.assertEqual(code, 200)
        self.assertEqual(body["limit"], 2)
        self.assertEqual(body["rows"], self.expected_rows()[:2])
        for query in ("limit=0", "limit=abc", "limit=-1", "limit="):
            with self.subTest(query=query):
                code, headers, body = self.request("GET", f"/runs?{query}")
                self.assertEqual(code, 400)
                self.assertEqual(headers["Content-Type"], "application/json")
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertIn("error", body)
                self.assertNotIn("rows", body)

    def test_a_configured_host_label_is_every_host_in_the_rows(self):
        self.seed_ended()
        self.start('[report]\nhost_label = "writer-1"\n')
        code, _headers, body = self.request("GET", "/runs")
        self.assertEqual(code, 200)
        self.assertEqual(len(body["rows"]), 3)
        self.assertEqual({r["host"] for r in body["rows"]}, {"writer-1"})
        self.assertNotIn(socket.gethostname(), json.dumps(body))

    def test_a_row_without_a_recorded_host_is_null_under_a_label(self):
        self.seed_ended()
        self.null_host(2)
        self.start('[report]\nhost_label = "writer-1"\n')
        code, _headers, body = self.request("GET", "/runs")
        self.assertEqual(code, 200)
        self.assertEqual([r["host"] for r in body["rows"]],
                         ["writer-1", None, "writer-1"])
        self.assertNotIn("?", json.dumps(body))

    def test_runs_without_a_store_is_503_and_creates_none(self):
        self.start()
        code, _headers, body = self.request("GET", "/runs")
        self.assertEqual(code, 503)
        self.assertIn("no store", body["error"])
        self.assertFalse(self.db.exists())


class ShippedTests(ServeTestCase):

    FINDING = {"path": "holophyte/serve/server.py", "line": 1, "severity": "p2",
               "criterion": None, "message": "a finding"}

    def seed_shipped(self):
        """Seed out-of-id-order merges and a failure with measured work and findings."""
        self.now = int(time() * 1000)
        H = 60 * MIN
        conn = store.open(str(self.db))
        try:
            store.init(conn)
            project = store.tickets.ensure_project(conn, "team-1", self.target)
            plan = (("KO-1", 10 * H, 9 * H, "merged", (2,), MERGE_SHA),
                    ("KO-2", 8 * H, 7 * H, "failed", (), None),
                    ("KO-3", 6 * H, 1 * H, "merged", (1, 3), "b" * 40),
                    ("KO-4", 5 * H, 4 * H, "merged", (), "c" * 40))
            self.runs = {}
            for ident, started_ago, ended_ago, outcome, findings, sha in plan:
                ticket = store.tickets.mirror_ticket(
                    conn, project, linear_issue_id=f"issue-{ident}",
                    linear_identifier=ident, title=f"ticket {ident}",
                    acceptance_criteria=[f"Given {ident}, then it is worked"],
                    verification_commands=["echo ok"], time_box_ms=30 * MIN)
                store.tickets.transition(conn, ticket, "in_flight")
                started = self.now - started_ago
                run = store.claim(conn, project, ticket, now=started)
                for number, count in enumerate(findings, start=1):
                    store.record_review_round(
                        conn, run, number, "changes_requested",
                        "reviewer-model", findings=[self.FINDING] * count,
                        started_at=started + number * MIN)
                conn.execute("UPDATE runs SET workingMs = ? WHERE id = ?",
                             (started_ago - ended_ago, run))
                conn.commit()
                finish_run(conn, run, outcome, now=self.now - ended_ago,
                              merge_sha=sha,
                              reason="verification failed" if outcome == "failed"
                              else None)
                self.runs[ident] = run
        finally:
            conn.close()

    def test_merged_runs_newest_end_first_with_findings_counted(self):
        self.seed_shipped()
        self.start()
        code, headers, body = self.request("GET", "/shipped")
        self.assertEqual(code, 200)
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(body["limit"], 50)
        self.assertIsNone(body["next_before"])
        self.assertEqual([r["ticket"] for r in body["rows"]],
                         ["KO-3", "KO-4", "KO-1"])
        self.assertEqual([r["id"] for r in body["rows"]],
                         [self.runs["KO-3"], self.runs["KO-4"],
                          self.runs["KO-1"]])
        self.assertEqual([r["findings"] for r in body["rows"]], [4, 0, 2])
        self.assertEqual([r["rounds"] for r in body["rows"]], [2, 0, 1])
        self.assertEqual([r["merge_sha"] for r in body["rows"]],
                         ["b" * 40, "c" * 40, MERGE_SHA])
        self.assertNotIn("KO-2", json.dumps(body))
        newest = body["rows"][0]
        self.assertEqual(newest["title"], "ticket KO-3")
        self.assertEqual(newest["started_ms"], self.now - 6 * 60 * MIN)
        self.assertEqual(newest["ended_ms"], self.now - 60 * MIN)
        self.assertEqual(newest["actual_min"], 300.0)
        self.assertEqual(newest["estimate_min"], 30.0)
        self.assertEqual(newest["host"], socket.gethostname())

    def test_all_outcomes_preserve_finished_runs_and_bound_the_reason(self):
        self.seed_shipped()
        self.start()
        code, _headers, body = self.request("GET", "/shipped?outcome=all")
        self.assertEqual(code, 200)
        self.assertEqual([r["ticket"] for r in body["rows"]],
                         ["KO-3", "KO-4", "KO-2", "KO-1"])
        self.assertEqual([r["outcome"] for r in body["rows"]],
                         ["merged", "merged", "failed", "merged"])
        self.assertEqual([r["outcome_reason"] for r in body["rows"]],
                         [None, None, "verification failed", None])
        code, _headers, default = self.request("GET", "/shipped")
        self.assertEqual(code, 200)
        self.assertEqual(default["rows"],
                         [body["rows"][0], body["rows"][1], body["rows"][3]])
        code, _headers, explicit = self.request("GET", "/shipped?outcome=merged")
        self.assertEqual(code, 200)
        self.assertEqual(explicit, default)
        conn = store.open(str(self.db))
        try:
            conn.execute("UPDATE runs SET outcomeReason = ? WHERE id = ?",
                         ("x" * 401, self.runs["KO-2"]))
            conn.commit()
        finally:
            conn.close()
        code, _headers, body = self.request("GET", "/shipped?outcome=all")
        self.assertEqual(code, 200)
        self.assertEqual(body["rows"][2]["outcome_reason"], "x" * 400)

    def test_a_client_pages_to_the_end_with_next_before(self):
        self.seed_shipped()
        self.start()
        code, _headers, first = self.request("GET", "/shipped?limit=2")
        self.assertEqual(code, 200)
        self.assertEqual(first["limit"], 2)
        self.assertEqual([r["ticket"] for r in first["rows"]],
                         ["KO-3", "KO-4"])
        self.assertEqual(first["next_before"], self.runs["KO-4"])
        code, _headers, second = self.request(
            "GET", f"/shipped?limit=2&before={first['next_before']}")
        self.assertEqual(code, 200)
        self.assertEqual([r["ticket"] for r in second["rows"]], ["KO-1"])
        self.assertIsNone(second["next_before"])

    def test_bad_parameters_are_400_and_an_unknown_before_is_empty(self):
        self.seed_shipped()
        self.start()
        for query, name in (("limit=0", "limit"), ("limit=x", "limit"),
                            ("before=x", "before"),
                            ("outcome=bogus", "outcome")):
            with self.subTest(query=query):
                code, headers, body = self.request("GET", f"/shipped?{query}")
                self.assertEqual(code, 400)
                self.assertEqual(headers["Content-Type"], "application/json")
                self.assertIn(name, body["error"])
                if name == "outcome":
                    self.assertIn("bogus", body["error"])
                self.assertNotIn("rows", body)
        for cursor in ("99999", "-1", "0", str(2 ** 63), str(-(2 ** 63) - 1)):
            with self.subTest(before=cursor):
                code, _headers, body = self.request(
                    "GET", f"/shipped?before={cursor}")
                self.assertEqual(code, 200)
                self.assertEqual(body["rows"], [])
                self.assertIsNone(body["next_before"])
        code, _headers, body = self.request("GET", "/shipped?limit=500")
        self.assertEqual(code, 200)
        self.assertEqual(body["limit"], 200)

    def test_shipped_without_a_store_is_503_and_creates_none(self):
        self.start()
        code, _headers, body = self.request("GET", "/shipped")
        self.assertEqual(code, 503)
        self.assertIn("no store", body["error"])
        self.assertFalse(self.db.exists())


class RunDetailTests(BotFindingCases, ServeTestCase):
    FINDINGS = [
        {"path": "holophyte/serve/server.py", "line": 12, "severity": "p1",
         "criterion": "AC1", "message": "the route is unmatched"},
        {"path": "docs/reference/http.md", "line": None, "severity": "nit",
         "criterion": None, "message": "no example"},
    ]

    def seed_reviewed(self, cap=None):
        """Seed a merged run with two review rounds and optional round cap."""
        self.now = int(time() * 1000)
        conn = store.open(str(self.db))
        try:
            store.init(conn)
            project = store.tickets.ensure_project(conn, "team-1", self.target)
            ticket = store.tickets.mirror_ticket(
                conn, project, linear_issue_id="issue-9",
                linear_identifier="KO-9", title="ticket 9",
                acceptance_criteria=["Given ticket 9, then it is worked"],
                verification_commands=["echo ok"], time_box_ms=25 * MIN)
            store.tickets.transition(conn, ticket, "in_flight")
            started = self.now - 30 * MIN
            self.run = store.claim(conn, project, ticket, now=started)
            # Append the seed's events after claim's narrative rows.
            self.seeded_events = [
                ("verify", "verify passed", "narrative"),
                ("tool_use", "ran ruff", "detail"),
                ("review", "round 1 asked for changes", "narrative"),
                ("review", "round 2 passed", "narrative"),
            ]
            for n, (kind, summary, level) in enumerate(self.seeded_events):
                store.record_event(conn, self.run, kind, summary, level=level,
                                   now=started + (n + 1) * MIN)
            store.record_review_round(
                conn, self.run, 1, "changes_requested", "reviewer-a",
                findings=self.FINDINGS, started_at=started + 5 * MIN,
                ended_at=started + 8 * MIN)
            store.record_review_round(
                conn, self.run, 2, "pass", "reviewer-b",
                started_at=started + 10 * MIN, ended_at=started + 12 * MIN)
            if cap is not None:
                store.set_review_round_cap(conn, self.run, cap)
            finish_run(conn, self.run, "merged", now=started + 20 * MIN,
                          merge_sha=MERGE_SHA)
        finally:
            conn.close()

    def stored_events(self, level):
        """Read stored events of the requested level in sequence order."""
        conn = sqlite3.connect(str(self.db))
        try:
            return conn.execute(
                "SELECT at, kind, summary FROM runEvents"
                " WHERE runId = ? AND level = ? ORDER BY seq",
                (self.run, level)).fetchall()
        finally:
            conn.close()

    def test_mentioned_thread_is_an_instruction_separate_from_findings(self):
        from holophyte.babysit import babysitter, thread_mentions
        from holophyte.pr import github
        from holophyte.review.reply_parsing import parse_findings

        self.seed_reviewed()
        mentioned = thread_mentions.classify(github.Thread(
            "T1", "app.py", 1, "operator", "@holophyte use the path tokenId\n"
            "- Drop guestTokenId\n- Preserve token validation",
            "https://github.com/example/repo/pull/1#discussion_r1"), "holophyte")
        finding = github.Thread("T2", "app.py", 2, "reviewer", "Handle empty tokens",
                            "https://github.com/example/repo/pull/1#discussion_r2")
        reply = babysitter.round_reply(
            github.PullRequest("github.com", "example", "repo", 1,
                           "https://github.com/example/repo/pull/1"),
            1, (finding, mentioned),
            {1: ("ADDRESS", "handle empty tokens"), 2: ("ADDRESS", mentioned.request)},
            "success", "abc123")
        conn = store.open(str(self.db))
        try:
            store.record_review_round(conn, self.run, 3, "changes_requested",
                                      "github:reviewer",
                                      findings=parse_findings(reply) + [dict(
                                          kind="instruction", path="other.py", line=9,
                                          severity="nit", author="maintainer",
                                          request="Keep validation", url="https://example.com/thread")])
        finally:
            conn.close()
        self.start()
        code, _, body = self.request("GET", f"/runs/{self.run}")
        self.assertEqual(code, 200)
        rnd = body["rounds"][-1]
        self.assertEqual(len(rnd["instructions"]), 2)
        self.assertEqual("use the path tokenId - Drop guestTokenId "
                      "- Preserve token validation", rnd["instructions"][0]["request"])
        self.assertEqual(rnd["instructions"][0]["path"], "app.py")
        self.assertEqual(rnd["instructions"][0]["author"], "operator")
        self.assertEqual(rnd["instructions"][1]["path"], "other.py")
        self.assertEqual(rnd["instructions"][1]["author"], "maintainer")
        self.assertEqual(rnd["instructions"][1]["request"], "Keep validation")
        self.assertEqual(len(rnd["findings"]), 1)
        self.assertEqual("handle empty tokens", rnd["findings"][0]["summary"])

    def test_legacy_thread_summary_is_read_without_rewriting_the_row(self):
        self.seed_reviewed()
        raw = "- app.py:7 @review-bot[bot]: <details> -- ADDRESS: analysis</details>"
        finding = dict(path="original.py", line=3, severity="nit", url="https://example.test/thread",
                       message=raw + " -- ADDRESS: the index keeps a forced file")
        conn = store.open(str(self.db))
        try:
            store.record_review_round(conn, self.run, 3, "changes_requested",
                                      "github:review-bot[bot]", findings=[finding])
            before = conn.execute("SELECT * FROM reviewRounds").fetchall()
            self.start()
            code, _, body = self.request("GET", f"/runs/{self.run}")
            self.assertEqual(code, 200)
            self.assertEqual(body["rounds"][-1]["findings"], [dict(
                finding, kind="thread", author="review-bot[bot]", author_kind="bot",
                verdict="ADDRESS", summary="the index keeps a forced file",
                message="the index keeps a forced file", raw=raw, path="app.py", line=7,
                fingerprint=dict(path="original.py", line=3, severity="nit"))])
            self.assertEqual(conn.execute("SELECT * FROM reviewRounds").fetchall(),
                             before)
        finally:
            conn.close()

    def assert_old_bot_headline(self, comment, expected):
        self.seed_reviewed()
        finding = dict(kind="instruction", path="app.py", line=1, severity="nit",
                       author="coderabbitai", request=comment, message=comment)
        with store.open(str(self.db)) as conn:
            store.record_review_round(conn, self.run, 3, "changes_requested",
                                      "github:coderabbitai", findings=[finding])
        self.start()
        code, _, body = self.request("GET", f"/runs/{self.run}")
        self.assertEqual(code, 200)
        (shown,) = body["rounds"][-1]["findings"]
        self.assertEqual(shown["summary"], expected)
        self.assertLessEqual(len(shown["summary"]), 200)
        self.assertEqual(shown["raw"], comment)
        self.assertNotIn("verdict", shown)

    def test_old_bot_comment_uses_bold_headline_outside_collapsed_blocks(self):
        self.assert_old_bot_headline(
            "_Potential issue_ | _Major_\n\n"
            "<details><summary>Analysis</summary>\n"
            "**Internal analysis**\n```sh\n" + "inspect && check; " * 150 +
            "\n```\n</details>\n<!-- **Hidden metadata** -->\n"
            "Context before the headline.\n\n**Handle empty tokens safely.**\n"
            "The lookup currently assumes a token exists.",
            "Handle empty tokens safely.")

    def test_old_bot_comment_unclosed_blocks_preserve_prose(self):
        self.assert_old_bot_headline(
            "*Potential issue*\n<details open>\n<!--\n"
            "Handle empty tokens safely.\nThe lookup assumes a token exists.",
            "Handle empty tokens safely.")

    def test_old_bot_comment_headline_is_capped_on_a_word_boundary(self):
        self.assert_old_bot_headline(
            "__" + "Token validation needs attention. " * 8 + "__",
            "Token validation needs attention. " * 5 +
            "Token validation needs")

    def test_bot_instructions_read_as_findings_without_changing_stored_rows(self):
        self.seed_reviewed()
        bot = dict(kind="instruction", path="app.py", line=1, severity="nit",
                   author="coderabbitai", request="Handle empty tokens",
                   message="Handle empty tokens", outcome="changed")
        legacy = dict(path="app.py", severity="nit", message=(
            "- app.py:2 @github-actions[bot]: Check tokens"
            " -- MENTIONED: ADDRESS: Check tokens"))
        conn = store.open(str(self.db))
        try:
            store.record_review_round(conn, self.run, 3, "changes_requested",
                                      "github:coderabbitai", findings=[bot, legacy])
            before = conn.execute("SELECT * FROM reviewRounds").fetchall()
        finally:
            conn.close()
        self.start()
        code, _, body = self.request("GET", f"/runs/{self.run}")
        self.assertEqual(code, 200)
        rnd = body["rounds"][-1]
        self.assertEqual(rnd["instructions"], [])
        self.assertEqual(len(rnd["findings"]), 2)
        self.assertEqual(rnd["findings"][0]["author"], "coderabbitai")
        self.assertEqual(rnd["findings"][0]["message"], "Handle empty tokens")
        self.assertNotEqual(rnd["findings"][0].get("kind"), "instruction")
        self.assertEqual(rnd["findings"][1]["summary"], "Check tokens")
        self.assertEqual(rnd["findings"][1]["author_kind"], "bot")
        conn = store.open(str(self.db))
        try:
            after = conn.execute("SELECT * FROM reviewRounds").fetchall()
            self.assertEqual(after, before)
        finally:
            conn.close()

    def test_rounds_oldest_first_with_findings_as_objects(self):
        self.seed_reviewed()
        self.start()
        code, headers, body = self.request("GET", f"/runs/{self.run}")
        self.assertEqual(code, 200)
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual([r["round"] for r in body["rounds"]], [1, 2])
        self.assertEqual([r["verdict"] for r in body["rounds"]],
                         ["changes_requested", "pass"])
        self.assertEqual([r["reviewer_model"] for r in body["rounds"]],
                         ["reviewer-a", "reviewer-b"])
        # Objects, not the stored JSON string, and the two the seed wrote.
        self.assertEqual(body["rounds"][0]["findings"], self.FINDINGS)
        self.assertEqual(body["rounds"][1]["findings"], [])
        self.assertLess(body["rounds"][0]["started_ms"],
                        body["rounds"][0]["ended_ms"])
        self.assertLess(body["rounds"][0]["ended_ms"],
                        body["rounds"][1]["started_ms"])

    def test_events_are_the_narrative_rows_oldest_first_without_detail(self):
        self.seed_reviewed()
        self.start()
        code, _headers, body = self.request("GET", f"/runs/{self.run}")
        self.assertEqual(code, 200)
        got = [(e["at"], e["kind"], e["summary"]) for e in body["events"]]
        self.assertEqual(got, self.stored_events("narrative"))
        # Narrative seed events remain ordered among the phase changes.
        narrative = [(k, s) for k, s, level in self.seeded_events
                     if level == "narrative"]
        self.assertEqual([(k, s) for _at, k, s in got if k != "phase_change"],
                         narrative)
        self.assertEqual(len(self.stored_events("detail")), 1)
        self.assertNotIn("ran ruff", [s for _at, _k, s in got])

    def test_a_no_commit_turns_output_is_among_the_events(self):
        """KO-375: include implementer output in the narrative without its payload."""
        self.seed_reviewed()
        conn = store.open(str(self.db))
        try:
            store.record_event(
                conn, self.run, "implementer_output",
                "This contract cannot be met.", level="detail",
                payload="This contract cannot be met.\nno file is named",
                now=self.now - 25 * MIN)
        finally:
            conn.close()
        self.start()
        code, _headers, body = self.request("GET", f"/runs/{self.run}")
        self.assertEqual(code, 200)
        (shown,) = [e for e in body["events"]
                    if e["kind"] == "implementer_output"]
        self.assertEqual(shown["summary"], "This contract cannot be met.")
        self.assertNotIn("payload", shown)
        self.assertNotIn("no file is named", self.raw_body)
        # Sequence order puts the appended event last.
        self.assertEqual(body["events"][-1]["kind"], "implementer_output")
        self.assertNotIn("ran ruff", [e["summary"] for e in body["events"]])

    def test_note_consumption_timestamp_is_exposed_without_detail_payloads(self):
        self.seed_reviewed()
        consumed_at = self.now - 26 * MIN
        summary = "operator_note event 4047 drove round 1"
        with store.open(str(self.db)) as conn:
            store.record_event(
                conn, self.run, "operator_note_consumed", summary,
                level="detail", payload=json.dumps({"event_id": 4047, "round": 1}),
                now=consumed_at)
        self.start()
        code, _, body = self.request("GET", f"/runs/{self.run}")
        self.assertEqual(code, 200)
        consumed = [e for e in body["events"]
                    if e["kind"] == "operator_note_consumed"]
        self.assertEqual(consumed, [{"at": consumed_at,
                                    "kind": "operator_note_consumed",
                                    "summary": summary}])
        self.assertLess(consumed_at, body["rounds"][0]["started_ms"])
        self.assertNotIn("ran ruff", [e["summary"] for e in body["events"]])

    def test_a_crash_is_among_the_events_without_its_output(self):
        self.seed_reviewed()
        summary = ("implement turn killed by a signal (exit 132): "
                   "panic(main thread): Segmentation fault at address 0x0")
        with store.open(str(self.db)) as conn:
            store.record_event(
                conn, self.run, "crash", summary, level="detail",
                payload=json.dumps({"role": "implement", "exit_status": 132,
                                    "output": "crash report tail"}))
        self.start()
        code, _, body = self.request("GET", f"/runs/{self.run}")
        self.assertEqual(code, 200)
        self.assertEqual([e["summary"] for e in body["events"]
                          if e["kind"] == "crash"], [summary])
        self.assertNotIn("crash report tail", self.raw_body)

    def test_the_run_is_the_row_joined_to_its_ticket(self):
        self.seed_reviewed()
        self.start()
        _code, _headers, body = self.request("GET", f"/runs/{self.run}")
        run = body["run"]
        self.assertEqual(run["id"], self.run)
        self.assertEqual(run["ticket"], "KO-9")
        self.assertEqual(run["title"], "ticket 9")
        self.assertEqual(run["phase"], "done")
        self.assertEqual(run["attempt"], 1)
        self.assertEqual(run["outcome"], "merged")
        self.assertEqual(run["time_box_ms"], 25 * MIN)
        self.assertEqual(run["merge_sha"], MERGE_SHA)
        self.assertEqual(run["started_ms"], self.now - 30 * MIN)
        self.assertEqual(run["ended_ms"], self.now - 10 * MIN)
        # Older runs without a stored cap use the project's review rounds.
        self.assertEqual(run["max_rounds"], LOOP_KEYS["review_rounds"])
        self.assertIsInstance(run["max_rounds"], int)
        self.assertIn("branch", run)

    def test_max_rounds_is_the_cap_the_loop_gave_the_run(self):
        self.seed_reviewed(cap=4)
        self.start()
        _code, _headers, body = self.request("GET", f"/runs/{self.run}")
        self.assertEqual(body["run"]["max_rounds"], 4)
        self.assertNotEqual(body["run"]["max_rounds"],
                            LOOP_KEYS["review_rounds"])

    def test_a_live_run_has_a_heartbeat_age_and_an_ended_one_null(self):
        self.seed()  # KO-7, live in `working`, beating 30 s ago
        self.start()
        code, _headers, body = self.request("GET", f"/runs/{self.run}")
        self.assertEqual(code, 200)
        self.assertIsNone(body["run"]["ended_ms"])
        self.assertIsNone(body["run"]["outcome"])
        age = body["run"]["heartbeat_age_ms"]
        self.assertGreaterEqual(age, 30 * SEC)
        self.assertLess(age, 30 * SEC + SLACK)

    def test_an_ended_run_has_no_heartbeat_age(self):
        self.seed_reviewed()
        self.start()
        code, _headers, body = self.request("GET", f"/runs/{self.run}")
        self.assertEqual(code, 200)
        self.assertIsNotNone(body["run"]["ended_ms"])
        self.assertIsNone(body["run"]["heartbeat_age_ms"])

    def test_no_such_run_is_404_and_a_non_integer_is_400(self):
        self.seed()
        self.start()
        code, headers, body = self.request("GET", "/runs/999")
        self.assertEqual(code, 404)
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertIn("error", body)
        self.assertEqual(body["run"], 999)
        code, headers, body = self.request("GET", "/runs/abc")
        self.assertEqual(code, 400)
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertIn("error", body)
        # Impossible integer IDs return 404, including SQLite overflow.
        code, _headers, body = self.request("GET", "/runs/-1")
        self.assertEqual(code, 404)
        self.assertEqual(body["run"], "-1")
        code, _headers, body = self.request("GET", "/runs/9223372036854775808")
        self.assertEqual(code, 404)
        self.assertEqual(body["run"], "9223372036854775808")
        # `/runs` and `/runs?limit=N` answer as before.
        code, _headers, body = self.request("GET", "/runs")
        self.assertEqual(code, 200)
        self.assertEqual(body["rows"], [])
        code, _headers, body = self.request("GET", "/runs?limit=2")
        self.assertEqual(code, 200)
        self.assertEqual(body["limit"], 2)

    def test_a_run_id_of_thousands_of_digits_answers_not_disconnects(self):
        # Regression: `int()` refuses strings past Python's digit limit
        # (4300 by default), and the handler used to die on the ValueError
        # and drop the connection. Leading zeros are normalized away, so
        # the padded existing id is that run; an id of that many
        # significant digits is 404 like any other absent one.
        self.seed()
        self.start()
        padding = "0" * 5000
        code, _headers, body = self.request(
            "GET", f"/runs/{padding}{self.run}")
        self.assertEqual(code, 200)
        self.assertEqual(body["run"]["id"], self.run)
        code, headers, body = self.request("GET", f"/runs/1{padding}")
        self.assertEqual(code, 404)
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(body["run"], f"1{padding}")

    def test_a_target_with_no_store_answers_503(self):
        self.start()
        code, _headers, body = self.request("GET", "/runs/1")
        self.assertEqual(code, 503)
        self.assertIn("error", body)
        self.assertFalse(self.db.exists())


class ActiveRoutesTests(ServeTestCase):
    def test_status_shows_only_live_fallbacks_and_resets_to_primary(self):
        from holophyte.agents.agent_routes import reset
        from holophyte.agents.fallback import activate_fallback
        from holophyte.agents.probes import ProbeResult
        from holophyte.config.project import Project
        self.seed()
        target = Project.locate(self.target)
        target._config = {'agents': {'implementer': 'codex exec',
                                    'implementer_fallback': 'devin -p'}}
        self.addCleanup(reset, target)
        conn = store.open(str(self.db))
        try:
            run, = conn.execute('SELECT id FROM runs LIMIT 1').fetchone()
            activate_fallback(target, 'implement', 'quota exhausted', conn, run,
                              probe=ProbeResult(['devin', '-p'], 0, 'ready', 90))
        finally:
            conn.close()
        # The daemon constructs its own Project, proving the indicator is not
        # accidentally reading the loop's in-memory route map.
        self.start()
        code, _, body = self.request('GET', '/status')
        self.assertEqual(code, 200)
        self.assertEqual(body['active_routes']['implementer'],
                         {'command': 'devin', 'fallback': 'devin'})
        self.assertNotIn('fallback', body['active_routes']['reviewer'])
        reset(target)
        _, _, body = self.request('GET', '/status')
        self.assertNotIn('fallback', body['active_routes']['implementer'])


class RouteLabelsTests(ServeTestCase):
    def labels(self, agents):
        self.seed()
        self.start(f"[agents]\n{agents}")
        code, _, body = self.request('GET', '/status')
        self.assertEqual(code, 200)
        return body['route_labels']

    def test_unset_seats_show_the_routes_the_loop_dispatches(self):
        self.assertEqual(self.labels(
            'implementer = "claude-implement --model opus"\n'
            'review_model = "gpt-6-astra"\n'), {
                "implementer": "claude-implement opus",
                "implementer_fallback": None,
                "adjudicator_fallback": None,
                "trimmer_fallback": None,
                "reviewer": "codex gpt-6-astra",
                "reviewer_fallback": None,
                "adjudicator": "codex gpt-6-astra",
                "writer": "claude-implement opus",
                "trimmer": "claude-implement opus",
                "implementer_profiles": {}})

    def test_configured_seats_show_their_command_and_model(self):
        self.assertEqual(self.labels(
            'implementer_fallback = "devin --model swe-1"\n'
            'adjudicator_fallback = "codex-adjudicate --model gpt-6-sol"\n'
            'trimmer_fallback = "claude-trim --model sonnet"\n'
            'reviewer = "codex-review -m gpt-6-astra"\n'
            'reviewer_fallback = "devin --model swe-1"\n'
            'adjudicator = "codex-adjudicate --model gpt-6-astra"\n'
            'writer = "claude-write --model sonnet"\n'
            'trimmer = "claude-trim --model haiku"\n'), {
                "implementer": "claude opus",
                "implementer_fallback": "devin swe-1",
                "adjudicator_fallback": "codex-adjudicate gpt-6-sol",
                "trimmer_fallback": "claude-trim sonnet",
                "reviewer": "codex-review gpt-6-astra",
                "reviewer_fallback": "devin swe-1",
                "adjudicator": "codex-adjudicate gpt-6-astra",
                "writer": "claude-write sonnet",
                "trimmer": "claude-trim haiku",
                "implementer_profiles": {}})


class MigrationFeedTests(ServeTestCase):
    def test_now_includes_one_neutral_migration_and_respects_filters(self):
        self.seed()
        conn = store.open(str(self.db))
        try:
            store.record_intervention(conn, self.run, "migrate", "operator note")
        finally:
            conn.close()
        target = holophyte.config.project.Project.locate(self.target)
        status, body = holophyte.serve.serve_runs.ledger(target, "since=0")
        self.assertEqual(status, 200)
        rows = [r for r in body["entries"] if r.get("action") == "migrate"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["tone"], "neutral")
        self.assertIsNone(rows[0]["run"])
        self.assertIn("store schema", rows[0]["text"])
        self.assertEqual(rows[0]["schema_from"], 0)
        self.assertEqual(rows[0]["schema_to"], store.SCHEMA_VERSION)
        self.assertEqual(rows[0]["project"], str(target.path))
        _, status_body = holophyte.serve.server.status(target)
        self.assertEqual(status_body["schema_version"], store.SCHEMA_VERSION)
        for query in ("since=0&ticket=KO-7", "since=0&kind=merge",
                      f"since={rows[0]['at'] + 1}"):
            _, filtered = holophyte.serve.serve_runs.ledger(
                target, query)
            self.assertFalse(any(r.get("action") == "migrate"
                                 for r in filtered["entries"]))


class FailurePayloadTests(MergeModeFixture):
    def test_failure_event_facts_and_console_reason(self):
        from tests.fake_agent import REQUEST_CHANGES
        from tests.loop_fixture import StubProvider, a_task

        command = "sh -c 'echo boom; exit 3'"
        task = dict(a_task(), verify=f"echo first\n{command}")
        self.loop(Commit(), REQUEST_CHANGES, Commit(), Commit(),
                  REQUEST_CHANGES, Commit(), Commit(),
                  provider=StubProvider(task))
        ((reason,),) = self.read('SELECT outcomeReason FROM runs')
        ((summary, payload),) = self.read(
            "SELECT summary, payload FROM runEvents WHERE kind = 'failure'")
        self.assertEqual(summary, reason)
        facts = json.loads(payload)
        self.assertEqual(facts['kind'], 'verify')
        self.assertEqual(facts['command_index'], 2)
        self.assertEqual(facts['command'], command)
        self.assertEqual(facts['exit_status'], 3)
        self.assertEqual(facts['last_output_line'], 'boom')
        code, body = holophyte.serve.serve_runs.shipped(self.project, 'outcome=all')
        self.assertEqual(code, 200)
        self.assertEqual(body['rows'][0]['outcome_reason'], reason)
        self.assertIsInstance(body['rows'][0]['outcome_reason'], str)
        self.assertIn('command 2', reason)
        self.assertIn('exit 3; boom', reason)
        code, body = holophyte.serve.server.attention(self.project)
        self.assertEqual(code, 200)
        (card,) = [item for item in body['items'] if item['kind'] == 'failed']
        self.assertEqual(card['reason'], reason)


class ServeContractTests(ServeTestCase):
    def test_shared_console_contracts_match_seeded_daemon_answers(self):
        from tests.serve_contract_fixture import NOW, contract_answers
        fixtures = Path(__file__).parent / "fixtures" / "serve"
        self.maxDiff = None
        # Freeze clocks at their sources; normalization preserves durations.
        with patch("serve_fixture.time", return_value=NOW / 1000), \
             patch("time.time", return_value=NOW / 1000):
            answers = contract_answers(self)
        for name, body in answers.items():
            with self.subTest(endpoint=name):
                expected = json.loads((fixtures / f"{name}.json").read_text())
                self.assertEqual(body, expected)
        self.assertTrue(answers["shipped"]["rows"])
        self.assertTrue(answers["ledger"]["entries"])
        self.assertTrue(any(column["tickets"]
                            for column in answers["board"]["columns"]))
        self.assertEqual(answers["ticket"]["acceptance_criteria"],
                         ["Run without an estimate"])
        story = answers["story"]
        self.assertEqual(len(story["children"]), 2)
        self.assertEqual([edge for child in story["children"]
                          for edge in child["depends_on"]], ["KO-12"])
        self.assertIsNotNone(story["witnesses"][0]["verdict"])
        self.assertIsNotNone(story["decisions"][0]["answer"])
        runs = answers["findings"]["runs"]
        self.assertTrue(any(round_["findings"] for run in runs
                            for round_ in run["rounds"]))
        self.assertTrue(any(run["advisories"] for run in runs))
        self.assertIn("pending", [row["state"] for row
                                  in answers["findings"]["follow_ups"]])


class TurnTests(TranscriptCase):
    def test_ordered_turns_and_default_off(self):
        path = self.turns()
        self.start()
        code, _, body = self.request('GET', path)
        self.assertEqual(code, 200)
        rows = body['turns']
        self.assertEqual([(r['role'], r['route'], r['seconds'], r['session_id'])
                          for r in rows], [('implement', 'primary', 10, 'first'),
                                           ('review', 'primary', 20, 'second'),
                                           ('implement', 'fallback', 30, 'third')])
        url = f"{path}/{rows[0]['id']}/transcript"
        self.assertEqual(self.request('GET', url)[0], 404)

    def test_turn_rows_carry_recorded_end_exit_and_usage_without_transcripts(self):
        self.seed()
        self.assertEqual(self.run, 1)
        with store.open(str(self.db)) as conn:
            store.record_event(conn, self.run, 'agent_turn', 'ended',
                               level='detail', now=1760000000000,
                               payload=json.dumps(dict(
                                   role='implement', route='primary', seconds=185,
                                   exit_status=0, usage=dict(input_tokens=52100,
                                   output_tokens=9300, cost_usd=0.92))))
            store.record_event(conn, self.run, 'agent_turn', 'ended',
                               level='detail', now=1760000001000,
                               payload=json.dumps(dict(
                                   role='review', route='primary', seconds=1,
                                   exit_status=1, timed_out=True)))
        self.start()
        code, _, body = self.request('GET', '/runs/1/turns')
        self.assertEqual(code, 200)
        keys = ('ended_ms', 'exit_status', 'timed_out', 'input_tokens',
                'output_tokens', 'cost_usd')
        self.assertEqual([tuple(row[key] for key in keys) for row in body['turns']],
                         [(1760000000000, 0, False, 52100, 9300, 0.92),
                          (1760000001000, 1, True, None, None, None)])

    def test_every_role_carries_its_recorded_label(self):
        self.seed()
        recorded = [('implement', 'primary', 'claude-implement opus', 10),
                    ('review', 'primary', 'codex gpt-6-astra', 20),
                    ('adjudicate', 'primary', 'codex gpt-6-astra', 30),
                    ('write', 'fallback', 'claude-implement opus', 40),
                    ('review', 'primary', None, 50)]
        with store.open(str(self.db)) as conn:
            for role, route, label, seconds in recorded:
                payload = dict(role=role, route=route, seconds=seconds)
                if label is not None:
                    payload['label'] = label
                store.record_event(conn, self.run, 'agent_turn', 'ended',
                                   level="detail", payload=json.dumps(payload))
        self.start()
        rows = self.request('GET', f'/runs/{self.run}/turns')[2]['turns']
        self.assertEqual([r['id'] for r in rows], sorted(r['id'] for r in rows))
        self.assertEqual([(r['role'], r['route'], r['label'], r['seconds'])
                          for r in rows],
                         [(role, route, label, seconds)
                          for role, route, label, seconds in recorded])
        self.assertEqual({r['session_id'] for r in rows}, {None})

    def test_no_turns_is_an_empty_list(self):
        self.seed()
        self.start()
        self.assertEqual(self.request('GET', f'/runs/{self.run}/turns')[2],
                         {'turns': []})

    def test_transcripts_are_redacted_and_confined(self):
        path = self.turns()
        allowed = self.root / 'sessions'
        file = self.transcript(allowed, 'registered-secret-value is here')
        self.start(f'[serve]\ntranscripts = ["{allowed}"]\n'
                   '[extra]\napi_key = "registered-secret-value"\n')
        rows = self.request('GET', path)[2]['turns']
        url = f"{path}/{rows[0]['id']}/transcript"
        code, _, body = self.request('GET', url)
        self.assertEqual(code, 200)
        self.assertEqual(body, {'entries': [
            {'speaker': 'assistant', 'text': '[redacted] is here',
             'at_ms': None, 'tool': None, 'call': None, 'failed': False,
             'summary': None, 'cut': False}]})
        outside = self.root / file.name
        file.rename(outside)
        self.assertEqual(self.request('GET', url)[0], 404)
        file.symlink_to(outside)
        self.assertEqual(self.request('GET', url)[0], 404)
        self.assertEqual(self.request('GET', f'{path}/999999/transcript')[0], 404)

    def test_transcript_cuts_tool_output_after_redacting_boundary_secret(self):
        path = self.turns()
        allowed = self.root / 'sessions'
        secret = 'boundary-secret-12345678'
        output = 'a' * 19990 + secret + 'b' * (25000 - 19990 - len(secret))
        file = self.transcript(allowed, output, 'claude')
        with file.open('a') as stream:
            for text in ('x' * 20000, 'short message'):
                stream.write(json.dumps({'type': 'assistant', 'message': {
                    'content': [{'type': 'text', 'text': text}]}}) + '\n')
        self.start(f'[serve]\ntranscripts = ["{allowed}"]\n'
                   f'[extra]\napi_key = "{secret}"\n')
        turn = self.request('GET', path)[2]['turns'][0]
        code, _, body = self.request('GET', f"{path}/{turn['id']}/transcript")
        self.assertEqual(code, 200)
        entry, boundary, short = body['entries']
        self.assertEqual(entry['speaker'], 'tool')
        self.assertEqual(len(entry['text']), 20000)
        self.assertNotIn(secret[:8], entry['text'])
        self.assertTrue(entry['text'].endswith('[redacted]'))
        self.assertIs(entry['cut'], True)
        self.assertEqual(boundary['text'], 'x' * 20000)
        self.assertEqual(short['text'], 'short message')
        self.assertEqual([boundary['cut'], short['cut']], [False, False])

    def test_claude_tool_results_are_redacted_and_confined(self):
        path = self.turns()
        allowed = self.root / 'sessions'
        file = self.transcript(allowed, 'registered-secret-value is here', 'claude')
        self.start(f'[serve]\ntranscripts = ["{allowed}"]\n'
                   '[extra]\napi_key = "registered-secret-value"\n')
        turn = self.request('GET', path)[2]['turns'][0]
        url = f"{path}/{turn['id']}/transcript"
        code, _, body = self.request('GET', url)
        self.assertEqual(code, 200)
        self.assertEqual(body, {'entries': [
            {'speaker': 'tool', 'text': '[redacted] is here', 'at_ms': None,
             'tool': None, 'call': 'call-1', 'failed': True, 'summary': None,
             'cut': False}]})
        with file.open('a') as stream:
            stream.write(json.dumps({'type': 'assistant', 'message': {'content': [
                {'type': 'tool_use', 'id': 'call-2', 'name': 'Bash',
                 'input': {'command': 'echo registered-secret-value\ntrue'}}]}}))
        command = self.request('GET', url)[2]['entries'][-1]
        self.assertEqual(command['text'], 'echo [redacted]\ntrue')
        self.assertEqual(command['summary'], 'echo [redacted]')
        outside = self.root / file.name
        file.rename(outside)
        file.symlink_to(outside)
        self.assertEqual(self.request('GET', url)[0], 404)

    def test_resumed_claude_session_is_windowed_to_each_turn(self):
        self.seed()
        with store.open(str(self.db)) as conn:
            store.record_agent_session(conn, self.run, 'first', 'implement', 'primary')
            for ended in (1792231200000, 1792231500000):
                store.record_event(conn, self.run, 'agent_turn', 'ended',
                                   level='detail', now=ended,
                                   payload=json.dumps(dict(role='implement',
                                                           route='primary',
                                                           seconds=60)))
        file = self.transcript(self.root / 'sessions', '', 'claude')
        file.write_text('\n'.join(json.dumps({
            'type': 'assistant', 'timestamp': timestamp,
            'message': {'content': [{'type': 'text', 'text': text}]}})
            for timestamp, text in [('2026-10-17T09:59:30Z', 'first turn'),
                                    ('2026-10-17T10:04:30Z', 'second turn')]))
        self.start(f'[serve]\ntranscripts = ["{file.parent}"]\n')
        path = f'/runs/{self.run}/turns'
        turns = self.request('GET', path)[2]['turns']
        self.assertEqual([turn['session_id'] for turn in turns], ['first', 'first'])
        for turn, expected in zip(turns, ['first turn', 'second turn'], strict=True):
            code, _, body = self.request('GET', f"{path}/{turn['id']}/transcript")
            self.assertEqual(code, 200)
            self.assertEqual([entry['text'] for entry in body['entries']], [expected])

    def test_transcript_window_includes_slack_undated_and_untimed_turns(self):
        path = self.turns()
        file = self.transcript(self.root / 'sessions', '', 'claude')
        self.start(f'[serve]\ntranscripts = ["{file.parent}"]\n')
        turn = self.request('GET', path)[2]['turns'][0]
        end = turn['ended_ms']
        from datetime import datetime, timezone
        offsets = [-12001, -12000, 2000, 2001, None]
        file.write_text('\n'.join(json.dumps({
            'type': 'assistant',
            'timestamp': (datetime.fromtimestamp((end + offset) / 1000, timezone.utc)
                          .isoformat() if offset is not None else None),
            'message': {'content': [{'type': 'text', 'text': str(offset)}]}})
            for offset in offsets))
        url = f"{path}/{turn['id']}/transcript"
        code, _, body = self.request('GET', url)
        self.assertEqual(code, 200)
        self.assertEqual([entry['text'] for entry in body['entries']],
                         ['-12000', '2000', 'None'])
        with store.open(str(self.db)) as conn:
            store.record_event(conn, self.run, 'agent_turn', 'ended', level='detail',
                               payload=json.dumps(dict(role='implement',
                                                       route='primary')))
        untimed = self.request('GET', path)[2]['turns'][-1]
        code, _, body = self.request('GET', f"{path}/{untimed['id']}/transcript")
        self.assertEqual(code, 200)
        self.assertEqual([entry['text'] for entry in body['entries']],
                         ['-12001', '-12000', '2000', '2001', 'None'])

    def test_devin_export_under_a_single_configured_root(self):
        path = self.turns()
        folder = self.root / 'second'
        folder.mkdir()
        fixture = Path(__file__).parent / 'fixtures/transcripts/devin.json'
        (folder / 'export.json').write_text(fixture.read_text())
        self.start(f'[serve]\ntranscripts = "{self.root}"\n')
        turn = self.request('GET', path)[2]['turns'][1]
        code, _, body = self.request('GET', f"{path}/{turn['id']}/transcript")
        self.assertEqual(code, 200)
        self.assertIn('Exit code: 0', body['entries'][3]['text'])

    def test_turns_redact_secret_with_quote_and_backslash_before_encoding(self):
        self.seed()
        secret = r'turn-secret-"a\b"-0123456789'
        with store.open(str(self.db)) as conn:
            store.record_agent_session(
                conn, self.run, f'sess-{secret}', 'implement', 'primary')
            store.record_event(
                conn, self.run, 'agent_turn', 'ended', level='detail',
                payload=json.dumps(dict(role='implement', route='primary',
                                        label=f'claude {secret}')))
        self.start(f"[extra]\napi_key = '{secret}'\n")
        code, _, body = self.request('GET', f'/runs/{self.run}/turns')
        self.assertEqual(code, 200)
        (turn,) = body['turns']
        self.assertEqual(turn['label'], 'claude [redacted]')
        self.assertEqual(turn['session_id'], 'sess-[redacted]')
        self.assertNotIn(json.dumps(secret)[1:-1], self.raw_body)

    def test_turns_withhold_answer_when_config_cannot_be_read(self):
        path = self.turns()
        self.start("[extra]\napi_key = 'initial-secret'\n")
        config = self.db.parent / 'config.toml'
        for name, break_config in (
            ('malformed', lambda: config.write_bytes(b"[extra]\napi_key = 'x'\n[[")),
            ('latin-1', lambda: config.write_bytes("# caf\xe9\n".encode('latin-1'))),
            ('unreadable', lambda: (config.unlink(), config.mkdir())),
        ):
            with self.subTest(config=name):
                break_config()
                code, _, body = self.request('GET', path)
                self.assertEqual(code, 503)
                self.assertIn('secrets cannot be redacted', body['error'])
                self.assertEqual(body['run'], self.run)
                self.assertNotIn('turns', body)
                self.assertNotIn('implement', self.raw_body)


class HostSecretsTests(HostServeCase):
    def setUp(self):
        super().setUp()
        self.projects = {n: Project.locate(p) for n, p in self.paths.items()}
        self.base_configs = {n: p.config_path.read_text()
                             for n, p in self.projects.items()}

    def get(self, path):
        return self.request('GET', path)

    def set_config(self, name, extra='', *, api_key=None, pattern=None):
        if pattern is not None:
            extra += f'\n[merge]\nprivate_patterns = ["{pattern}"]\n'
        if api_key is not None:
            extra += f"\n[extra]\napi_key = '{api_key}'\n"
        self.projects[name].config_path.write_text(self.base_configs[name] + extra)

    def seed_stage(self, name, error):
        with store.open(str(self.projects[name].store_path)) as conn:
            store.stages.open_stage(conn, 1, 'implement', detail={'error': error})

    def assert_stage_error(self, name, want, *, absent=None):
        code, body = self.get(f'/projects/{name}/runs/1/stages')
        self.assertEqual((code, body['attempts'][0]['detail']['error']), (200, want))
        if absent is not None:
            self.assertNotIn(absent, json.dumps(body))

    @contextlib.contextmanager
    def paused_get(self, path, entered, release):
        results = []
        def run():
            try:
                results.append(self.get(path)[0])
            except Exception as error:
                results.append(error)
        worker = threading.Thread(target=run)
        worker.start()
        try:
            self.assertTrue(entered.wait(timeout=5))
            yield
        finally:
            release.set()
            worker.join(timeout=5)
        self.assertEqual((worker.is_alive(), results), (False, [200]))

    @contextlib.contextmanager
    def paused_pipeline(self, name='alpha'):
        entered, release = threading.Event(), threading.Event()
        real = holophyte.serve.serve_pipeline.answered
        def pause(*args, **kwargs):
            result = real(*args, **kwargs)
            entered.set()
            release.wait(timeout=5)
            return result
        with patch.object(holophyte.serve.serve_pipeline, 'answered', pause), \
             self.paused_get(f'/projects/{name}/pipeline', entered, release):
            yield

    def seed_transcript(self, name, text):
        root = self.root / f'{name}-sessions'
        root.mkdir(exist_ok=True)
        (root / f'rollout-sess-{name}.jsonl').write_text(json.dumps({
            'type': 'response_item', 'payload': {
                'type': 'message', 'role': 'assistant',
                'content': [{'type': 'output_text', 'text': text}]}}) + '\n')
        with store.open(str(self.projects[name].store_path)) as conn:
            store.record_agent_session(conn, 1, f'sess-{name}', 'implement', 'primary')
            store.record_event(conn, 1, 'agent_turn', 'ended', level='detail',
                               payload='{"role":"implement","route":"primary"}')
        return f'\n[serve]\ntranscripts = ["{root}"]\n'

    def test_one_projects_secret_is_not_redacted_in_another_projects_attempt(self):
        secret = 'alpha-only-secret-0123456789'
        self.set_config('alpha', api_key=secret)
        self.seed_stage('alpha', f'saw {secret}')
        self.seed_stage('beta', f'ordinary {secret}')
        self.start()
        self.assert_stage_error('alpha', 'saw [redacted]', absent=secret)
        self.assert_stage_error('beta', f'ordinary {secret}')

    def test_an_unreadable_project_config_adds_no_secrets_and_keeps_its_error(self):
        from holophyte.redact import seen_secrets
        secret = 'healthy-alpha-secret-0123456789'
        self.set_config('alpha', api_key=secret)
        self.set_config('beta', "\n[extra]\napi_key = 'broken-secret'\n[[\n")
        alpha, beta = Host.locate().projects()
        self.assertIsNone(alpha.error)
        self.assertIn(secret, seen_secrets(alpha.target.config_path))
        self.assertIsNotNone(beta.error)
        self.assertEqual(seen_secrets(beta.target.config_path), frozenset())

    def test_a_rotated_secret_stays_redacted_in_stages_after_another_route(self):
        secret_a = 'rotated-stage-secret-a-0123456789'
        self.set_config('alpha', api_key=secret_a)
        self.seed_stage('alpha', f'saw {secret_a}')
        self.start()
        self.set_config('alpha', api_key='rotated-stage-secret-b-9876543210-longer')
        self.assertEqual(self.get('/status')[0], 200)
        self.assert_stage_error('alpha', 'saw [redacted]', absent=secret_a)

    def test_a_rotated_secret_stays_redacted_in_transcripts_after_another_route(self):
        secret_a = 'rotated-transcript-secret-a-0123456789'
        alpha_t = self.seed_transcript('alpha', f'saw {secret_a}')
        self.set_config('alpha', alpha_t, api_key=secret_a)
        self.start()
        self.set_config('alpha', alpha_t, api_key='rotated-transcript-b-9876543210')
        self.assertEqual(self.get('/status')[0], 200)
        code, body = self.get('/projects/alpha/runs/1/turns')
        self.assertEqual(code, 200)
        (turn,) = body['turns']
        self.assertEqual(set(turn), {
            'id', 'role', 'route', 'label', 'seconds', 'ended_ms', 'exit_status',
            'timed_out', 'input_tokens', 'output_tokens', 'cost_usd', 'session_id'})
        for absent in ('saw ', secret_a):
            self.assertNotIn(absent, json.dumps(body))
        self.assert_transcript('alpha', turn['id'], 'saw [redacted]', secret_a)

    def test_a_serve_validation_error_still_remembers_parsed_secrets(self):
        secret_a = 'serve-error-secret-a-0123456789'
        self.seed_stage('alpha', f'saw {secret_a}')
        self.set_config('alpha', "\n[serve]\nactions = 'false'", api_key=secret_a)
        self.start()
        code, status = self.get('/status')
        alpha_row = next(p for p in status['projects']
                         if p['path'] == str(self.paths['alpha']))
        self.assertEqual((code, alpha_row['name']), (200, None))
        self.assertIn('[serve] actions', alpha_row['error'])
        self.set_config('alpha', '\n[serve]\nactions = false', api_key='serve-err-b-98')
        self.assert_stage_error('alpha', 'saw [redacted]', absent=secret_a)

    def test_a_reload_remembers_each_projects_secrets_before_the_next_loads(self):
        secret_a = 'concurrent-secret-a-0123456789'
        beta_config = self.projects['beta'].config_path
        self.seed_stage('alpha', f'saw {secret_a}')
        self.start()
        self.set_config('alpha', api_key=secret_a)
        entered, release = threading.Event(), threading.Event()
        real_load = holophyte.config.project.load_config
        def slow_beta_load(path):
            if Path(path) == beta_config and not entered.is_set():
                entered.set()
                release.wait(timeout=5)
            return real_load(path)
        with patch.object(holophyte.config.project, 'load_config', slow_beta_load), \
             self.paused_get('/status', entered, release):
            self.set_config('alpha', api_key='concurrent-secret-b-9876543210-longer')
            self.assert_stage_error('alpha', 'saw [redacted]', absent=secret_a)

    def test_a_reload_during_anothers_pipeline_request_does_not_leak_patterns(self):
        pattern = 'alpha-pipeline-pattern-0123456789'
        beta_secret = 'beta-reloaded-secret-0123456789'
        self.set_config('alpha', api_key=pattern, pattern=pattern)
        self.seed_stage('beta', f'{beta_secret} ordinary {pattern}')
        self.start()
        with self.paused_pipeline('alpha'):
            self.set_config('beta', api_key=beta_secret)
            self.assertEqual(self.get('/status')[0], 200)
            self.set_config('beta', '\n# rotated\n')
            self.assert_stage_error('beta', f'[redacted] ordinary {pattern}')
        self.assert_stage_error('beta', f'[redacted] ordinary {pattern}')

    def test_a_run_detail_request_keeps_literal_private_patterns_project_local(self):
        secret = 'alpha-sequential-pattern-0123456789'
        self.set_config('alpha', api_key=secret, pattern=secret)
        self.seed_stage('alpha', f'saw {secret}')
        self.seed_stage('beta', f'ordinary {secret}')
        self.start()
        self.assertEqual(self.get('/projects/alpha/runs/1')[0], 200)
        self.assert_stage_error('beta', f'ordinary {secret}')
        self.assert_stage_error('alpha', 'saw [redacted]', absent=secret)

    def test_a_run_detail_during_pipeline_does_not_leak_patterns(self):
        secret = 'alpha-run-detail-pattern-0123456789'
        self.set_config('alpha', api_key=secret, pattern=secret)
        self.seed_stage('alpha', f'saw {secret}')
        self.seed_stage('beta', f'ordinary {secret}')
        self.start()
        with self.paused_pipeline('alpha'):
            self.assertEqual(self.get('/projects/alpha/runs/1')[0], 200)
        self.assert_stage_error('beta', f'ordinary {secret}')
        self.assert_stage_error('alpha', 'saw [redacted]', absent=secret)

    def turn_id(self, name):
        return self.get(f'/projects/{name}/runs/1/turns')[1]['turns'][0]['id']

    def assert_transcript(self, name, turn, want, absent=None):
        code, body = self.get(f'/projects/{name}/runs/1/turns/{turn}/transcript')
        self.assertEqual((code, body['entries'][0]['text']), (200, want))
        if absent is not None:
            self.assertNotIn(absent, json.dumps(body))

    def test_a_same_project_transcript_masks_a_pattern_held_by_pipeline(self):
        pattern = 'alpha-transcript-pattern-0123456789'
        alpha_t = self.seed_transcript('alpha', f'saw {pattern}')
        self.set_config('alpha', alpha_t, pattern=pattern)
        self.set_config('beta', self.seed_transcript('beta', f'ordinary {pattern}'))
        self.start()
        alpha_turn, beta_turn = self.turn_id('alpha'), self.turn_id('beta')
        with self.paused_pipeline('alpha'):
            self.assert_transcript('alpha', alpha_turn, 'saw [redacted]', pattern)
            self.assert_transcript('beta', beta_turn, f'ordinary {pattern}')

    def test_a_transcript_masks_rotated_secret_and_pattern_during_pipeline(self):
        secret_a = 'alpha-rotated-transcript-a-0123456789'
        secret_b = 'alpha-rotated-transcript-b-9876543210-longer'
        alpha_t = self.seed_transcript('alpha', f'saw {secret_a}')
        self.set_config('alpha', alpha_t, api_key=secret_a, pattern=secret_a)
        self.set_config('beta', self.seed_transcript('beta', f'ordinary {secret_a}'))
        self.start()
        alpha_turn, beta_turn = self.turn_id('alpha'), self.turn_id('beta')
        with self.paused_pipeline('alpha'):
            self.set_config('alpha', alpha_t, api_key=secret_b, pattern=secret_b)
            self.assertEqual(self.get('/status')[0], 200)
            self.assert_transcript('alpha', alpha_turn, 'saw [redacted]', secret_a)
            self.assert_transcript('beta', beta_turn, f'ordinary {secret_a}')

    def test_a_removed_pipeline_pattern_stays_redacted_for_that_project_only(self):
        pattern = 'alpha-removed-pattern-0123456789'
        self.set_config('alpha', pattern=pattern)
        self.seed_stage('alpha', f'saw {pattern}')
        self.seed_stage('beta', f'ordinary {pattern}')
        self.start()
        self.assertEqual(self.get('/projects/alpha/pipeline')[0], 200)
        self.set_config('alpha', '\n# pattern removed\n')
        self.assertEqual(self.get('/status')[0], 200)
        self.assert_stage_error('alpha', 'saw [redacted]', absent=pattern)
        self.assert_stage_error('beta', f'ordinary {pattern}')

    def test_rotated_secret_keeps_pipeline_revision_and_masks_response(self):
        from holophyte.stages.standard import resolve
        secret_a = 'pipeline-revision-secret-a-0123456789'
        verify = f'\n[verify]\nalways = ["echo {secret_a}"]\n'
        self.set_config('alpha', verify, api_key=secret_a)
        self.start()
        self.set_config('alpha', verify, api_key='pipeline-revision-secret-b-9876')
        alpha = Project.locate(self.paths['alpha'])
        with store.open(str(alpha.store_path)) as conn:
            store.pipelines.pin_pipeline(conn, 1, 'Holophyte standard', resolve(alpha))
        code, body = self.get('/projects/alpha/pipeline')
        self.assertEqual((code, body['pipeline']['revision']), (200, 1))
        self.assertNotIn(secret_a, json.dumps(body))

    def test_scout_message_post_preserves_retired_secret_before_storage(self):
        secret_a, pattern_a = 'scout-secret-a-0123456789', 'scout-pattern-a-0123456789'
        beta_pattern = 'beta-scout-sweep-pattern-0123456789'
        self.set_config('alpha', api_key=secret_a, pattern=pattern_a)
        self.set_config('beta', pattern=beta_pattern)
        self.seed_stage('alpha', f'ordinary {beta_pattern}')
        self.host_config(machine_token_file=self.machine(), actions=True)
        scouts = {}
        for name in ('alpha', 'beta'):
            with store.open(str(self.projects[name].store_path)) as conn:
                sid = store.scouts.create_scout(conn, 1, 'check', 'research', 10)
                store.scouts.end_scout(conn, sid, 'done', 'finished')
                if name == 'beta':
                    store.scout_thread.post_message(
                        conn, sid, 'maintainer', 'ask', 'wait', now=1)
                scouts[name] = sid
        self.start()
        self.assertEqual(self.get('/projects/alpha/runs/1')[0], 200)
        self.set_config('alpha', api_key='scout-message-secret-b-9876543210')
        self.assertEqual(self.get('/status')[0], 200)
        text = f'ordinary {secret_a} {pattern_a}'
        with patch('holophyte.scout.scout_sweep.start_scout', return_value='pid 0'):
            code, body = self.request(
                'POST', '/projects/alpha/actions/scout-message', bearer(MACHINE),
                {'scout': scouts['alpha'], 'mode': 'ask', 'text': text})
        self.assertEqual((code, body['ok']), (200, True), body)
        with store.open(str(self.projects['alpha'].store_path)) as conn:
            (stored,) = conn.execute('SELECT text FROM threadMessages WHERE id = ?',
                                     (body['message'],)).fetchone()
        self.assertEqual(stored, text)
        self.assert_stage_error('alpha', f'ordinary {beta_pattern}')

    def test_harnesses_masks_rotated_secret_whose_prefix_was_remembered(self):
        import holophyte.serve.server as serve_server
        secret_a = 'harness-prefix-secret-0123456789'
        secret_b = secret_a + '-new-suffix'
        self.set_config('alpha', api_key=secret_a, pattern=secret_a)
        self.start()
        self.assertEqual(self.get('/projects/alpha/runs/1')[0], 200)
        real_harnesses = serve_server.harnesses
        def rotate(project, query):
            self.set_config('alpha', f'\n[harnesses]\ncodex = "/tmp/{secret_b}"\n',
                            api_key=secret_b)
            return real_harnesses(project, query)
        with patch.dict(serve_server.QUERY_ROUTES, {'/harnesses': rotate}):
            code, body = self.get('/projects/alpha/harnesses')
        codex = next(h for h in body['harnesses'] if h['name'] == 'codex')
        self.assertEqual((code, codex['binary']), (200, '/tmp/[redacted]'))
        self.assertNotIn('new-suffix', json.dumps(body))
