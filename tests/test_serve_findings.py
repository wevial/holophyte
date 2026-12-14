"""`/findings?since=MS`: review rounds, round ledger rows, advisories and
follow-ups across runs, served over the socket by a real daemon.

Run: python3 -m unittest discover -s tests -p 'test_serve_findings*' -v
"""
from __future__ import annotations

import io
import sys
import unittest
from pathlib import Path
from time import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from serve_fixture import MIN, ServeTestCase  # noqa: E402 - after the insert

import store  # noqa: E402 - after the sys.path insert above
import store.follow_ups  # noqa: E402 - after the sys.path insert above
import store.tickets  # noqa: E402 - after the sys.path insert above
from holophyte.board import linear_provider  # noqa: E402
from holophyte.holo import cli as holo_cli  # noqa: E402
from tests.phase_fixture import finish_run  # noqa: E402

DAY = 24 * 60 * MIN
FINDINGS = [{"severity": "p1", "message": "the limit is not echoed",
             "path": "holophyte/serve/serve_findings.py", "line": 40},
            {"severity": "nit", "message": "rename the helper",
             "path": "holophyte/serve/serve_findings.py", "line": 12}]
ROUND_TEXT = ("Round 1: changes_requested · reviewer reviewer-model\n"
              "Implementer response:\n"
              "ADDRESS: the limit is now echoed\n"
              "DECLINE: the helper's name matches its siblings")


class FindingsCase(ServeTestCase):
    """A seeded store; each test writes its runs with `ended_run`."""

    def setUp(self):
        super().setUp()
        self.now = int(time() * 1000)
        self.conn = store.open(str(self.db))
        self.addCleanup(self.conn.close)
        store.init(self.conn)
        self.project_id = store.tickets.ensure_project(self.conn, "team-1",
                                                       self.target)

    def ended_run(self, n, rounds, started, write=None):
        """One run on ticket KO-n with `rounds` as `(verdict, findings,
        ended_at)`, `write(run)` called before it merges."""
        ticket = store.tickets.mirror_ticket(
            self.conn, self.project_id, linear_issue_id=f"issue-{n}",
            linear_identifier=f"KO-{n}", title=f"ticket {n}",
            acceptance_criteria=[f"Given ticket {n}, then it is worked"],
            verification_commands=["echo ok"], time_box_ms=25 * MIN)
        store.tickets.transition(self.conn, ticket, "in_flight")
        run = store.claim(self.conn, self.project_id, ticket, now=started)
        for number, (verdict, findings, ended_at) in enumerate(rounds, 1):
            store.record_review_round(
                self.conn, run, number, verdict, "reviewer-model",
                findings=findings, started_at=ended_at - MIN,
                ended_at=ended_at)
        if write is not None:
            write(run)
        last = rounds[-1][2] if rounds else started + MIN
        finish_run(self.conn, run, "merged", now=last + MIN)
        return run


class FindingsWindowTests(FindingsCase):

    def test_the_window_lists_runs_with_a_round_since_and_their_rounds_as_runs_n(self):
        a = self.ended_run(1, [("changes_requested", FINDINGS,
                                self.now - DAY),
                               ("pass", [], self.now - DAY + 10 * MIN)],
                           started=self.now - DAY - 30 * MIN)
        self.ended_run(2, [("pass", [], self.now - 10 * DAY)],
                       started=self.now - 10 * DAY - 30 * MIN)
        self.start()

        code, _, body = self.request(
            "GET", f"/findings?since={self.now - 7 * DAY}")

        self.assertEqual(code, 200)
        self.assertIsNone(body["until"])
        self.assertEqual([r["run"] for r in body["runs"]], [a])
        [run] = body["runs"]
        self.assertEqual(run["ticket"], "KO-1")
        self.assertEqual([r["verdict"] for r in run["rounds"]],
                         ["changes_requested", "pass"])
        self.assertEqual([f["message"] for f in run["rounds"][0]["findings"]],
                         [f["message"] for f in FINDINGS])
        code, _, detail = self.request("GET", f"/runs/{a}")
        self.assertEqual(code, 200)
        self.assertEqual(run["rounds"], detail["rounds"])

    def test_a_runs_ledger_holds_its_round_rows_whole_and_its_advisories(self):
        def write(run):
            at = self.now - DAY
            store.record_ledger(self.conn, run, "round", ROUND_TEXT, now=at)
            store.record_ledger(self.conn, run, "intervention",
                                "answered: keep the flag name",
                                source="operator", now=at + MIN)
            store.record_ledger(self.conn, run, "merge", "MERGED to main",
                                now=at + 2 * MIN)
            store.record_event(self.conn, run, "bot_finding",
                               "https://example.test/pull/1#r1: nit",
                               now=at)

        self.ended_run(1, [("changes_requested", FINDINGS, self.now - DAY)],
                       started=self.now - DAY - 30 * MIN, write=write)
        self.start()

        code, _, body = self.request(
            "GET", f"/findings?since={self.now - 7 * DAY}")

        self.assertEqual(code, 200)
        [run] = body["runs"]
        self.assertEqual(run["ledger"],
                         [{"at": self.now - DAY, "kind": "round",
                           "text": ROUND_TEXT, "source": "loop"}])
        self.assertEqual(run["advisories"],
                         [{"tone": "advisory",
                           "message": "https://example.test/pull/1#r1: nit"}])

    def test_follow_ups_since_or_pending_come_newest_first_with_their_state(self):
        rows = {}

        def write(run):
            def follow_up(name, kind, created):
                rows[name] = store.follow_ups.record_follow_up(
                    self.conn, run, "f" * 40, kind, True, f"{name} text",
                    fingerprint=name, now=created)

            yesterday = self.now - DAY
            follow_up("pending", "feature", yesterday)
            follow_up("filed", "feature", yesterday + MIN)
            follow_up("ledger", "guardrail", yesterday + 2 * MIN)
            follow_up("superseded", "feature", yesterday + 3 * MIN)
            follow_up("old settled", "feature", self.now - 30 * DAY)
            follow_up("old pending", "guardrail", self.now - 31 * DAY)
            settled = yesterday + 10 * MIN
            store.follow_ups.settle_filed(self.conn, rows["filed"], "KO-90",
                                          now=settled)
            store.follow_ups.settle_ledger(self.conn, rows["ledger"],
                                           now=settled)
            store.follow_ups.settle_superseded(self.conn, rows["superseded"],
                                               "a" * 40, now=settled)
            store.follow_ups.settle_filed(self.conn, rows["old settled"],
                                          "KO-91", now=settled)

        self.ended_run(1, [("pass", [], self.now - DAY)],
                       started=self.now - DAY - 30 * MIN, write=write)
        self.start()

        code, _, body = self.request(
            "GET", f"/findings?since={self.now - 7 * DAY}")

        self.assertEqual(code, 200)
        self.assertEqual(
            [(f["id"], f["state"], f["filed_as"]) for f in body["follow_ups"]],
            [(rows["superseded"], "superseded", None),
             (rows["ledger"], "ledger", None),
             (rows["filed"], "filed", "KO-90"),
             (rows["pending"], "pending", None),
             (rows["old pending"], "pending", None)])
        pending = body["follow_ups"][3]
        self.assertEqual((pending["ticket"], pending["text"],
                          pending["created_ms"], pending["settled_ms"]),
                         ("KO-1", "pending text", self.now - DAY, None))


class FindingsUntilTests(FindingsCase):

    def contradicted_and_revised(self, n, at):
        """Writes a contradiction stop on KO-n's run at `at`, then a revision
        of KO-n a minute later."""
        def write(run):
            store.record_event(self.conn, run, "contradiction",
                               "implementer: criterion C1 cannot be met",
                               now=at)
            store.tickets.mirror_ticket(
                self.conn, self.project_id, linear_issue_id=f"issue-{n}",
                linear_identifier=f"KO-{n}", title=f"ticket {n}",
                acceptance_criteria=[f"Given ticket {n}, then it is worked"],
                verification_commands=["echo ok"], time_box_ms=25 * MIN,
                body="revised", now=at + MIN)
        return write

    def follow_up_at(self, name, at):
        def write(run):
            store.follow_ups.record_follow_up(
                self.conn, run, "f" * 40, "feature", True, f"{name} text",
                fingerprint=name, now=at)
        return write

    def test_until_bounds_runs_follow_ups_and_ticket_defects_before_it(self):
        since, until = self.now - 11 * DAY, self.now - 3 * DAY
        old = self.ended_run(1, [("pass", [], self.now - 10 * DAY)],
                             started=self.now - 10 * DAY - 30 * MIN,
                             write=self.follow_up_at("before",
                                                     self.now - 20 * DAY))
        mid = self.ended_run(2, [("pass", [], self.now - 5 * DAY)],
                             started=self.now - 5 * DAY - 30 * MIN,
                             write=self.follow_up_at("inside",
                                                     self.now - 5 * DAY))
        self.ended_run(3, [("pass", [], until)],
                       started=until - 30 * MIN,
                       write=self.follow_up_at("at until", until))
        self.ended_run(4, [], started=until - 30 * MIN,
                       write=self.contradicted_and_revised(4, until))
        self.start()

        code, _, bounded = self.request(
            "GET", f"/findings?since={since}&until={until}")
        _, _, unbounded = self.request("GET", f"/findings?since={since}")

        self.assertEqual(code, 200)
        self.assertEqual(bounded["until"], until)
        self.assertEqual([r["run"] for r in bounded["runs"]], [mid, old])
        self.assertEqual([f["text"] for f in bounded["follow_ups"]],
                         ["inside text"])
        self.assertEqual(bounded["ticket_defects"], [])
        self.assertEqual([f["text"] for f in unbounded["follow_ups"]],
                         ["at until text", "inside text", "before text"])
        self.assertEqual([d["ticket"] for d in unbounded["ticket_defects"]],
                         ["KO-4"])


class FindingsWindowParameterTests(FindingsCase):

    def test_a_missing_or_bad_parameter_is_400_naming_it(self):
        self.start()
        for query, name in (("", "since"), ("since=abc", "since"),
                            (f"since={self.now}&limit=0", "limit"),
                            (f"since={self.now}&until=abc", "until")):
            with self.subTest(query=query):
                code, _, body = self.request("GET", f"/findings?{query}")
                self.assertEqual(code, 400)
                self.assertIn(name, body["error"])

    def test_an_until_at_or_before_since_is_400(self):
        self.start()
        for until in (self.now, self.now - 1):
            with self.subTest(until=until):
                code, _, body = self.request(
                    "GET", f"/findings?since={self.now}&until={until}")
                self.assertEqual(code, 400)
                self.assertEqual(body["error"], "until must be after since")

    def test_no_store_is_503(self):
        self.conn.close()
        self.db.unlink()
        self.start()

        code, _, body = self.request("GET", f"/findings?since={self.now}")

        self.assertEqual(code, 503)
        self.assertEqual(body["error"], "no store")

    def test_limit_keeps_the_runs_with_the_newest_rounds(self):
        ended = {1: self.now - 3 * DAY, 2: self.now - DAY,
                 3: self.now - 2 * DAY}
        runs = {n: self.ended_run(n, [("pass", [], at)],
                                  started=at - 30 * MIN)
                for n, at in ended.items()}
        self.start()

        code, _, body = self.request(
            "GET", f"/findings?since={self.now - 7 * DAY}&limit=2")

        self.assertEqual(code, 200)
        self.assertEqual(body["limit"], 2)
        self.assertEqual([r["run"] for r in body["runs"]], [runs[2], runs[3]])


class _FindingsActionCase(FindingsCase):
    TOKEN = "findings-action-token"
    BEARER = {"Authorization": f"Bearer {TOKEN}"}

    def start_with_actions(self, extra=""):
        token = self.root / "serve.token"
        token.write_text(self.TOKEN + "\n")
        token.chmod(0o600)
        self.start(config=f'[serve]\ntoken_file = "{token}"\nactions = true\n{extra}')

    def linear_gql(self, issues, queried=None):
        def fake_gql(query, variables=None):
            ident = (variables or {}).get("id")
            if queried is not None:
                queried.append(ident)
            if ident in issues:
                return {"issue": issues[ident]}
            raise linear_provider.GraphQLError([{
                "message": "Entity not found: Issue",
                "extensions": {"code": "INPUT_ERROR"},
            }])
        return fake_gql

    def seed_ticket(self, n):
        key = f"KO-{n}"
        store.tickets.mirror_ticket(
            self.conn, self.project_id, linear_issue_id=f"issue-{n}",
            linear_identifier=key, title=f"ticket {n}",
            acceptance_criteria=[f"Given ticket {n}, then it is worked"],
            verification_commands=["echo ok"], time_box_ms=25 * MIN)
        return key

    def seed_follow_ups(self):
        rows = {}

        def write(run):
            yesterday = self.now - DAY
            for offset, (name, kind) in enumerate((
                    ("pending", "guardrail"),
                    ("ledger", "guardrail"),
                    ("filed", "feature"),
                    ("unfiled", "feature"))):
                rows[name] = store.follow_ups.record_follow_up(
                    self.conn, run, "f" * 40, kind, True, f"{name} text",
                    fingerprint=name, now=yesterday + offset * MIN)
            settled = yesterday + 10 * MIN
            store.follow_ups.settle_ledger(self.conn, rows["ledger"],
                                           now=settled)
            store.follow_ups.settle_filed(self.conn, rows["filed"], "KO-90",
                                          now=settled)
            store.follow_ups.settle_unfiled(self.conn, rows["unfiled"],
                                            "board refused", now=settled)

        self.ended_run(1, [("pass", [], self.now - DAY)],
                       started=self.now - DAY - 30 * MIN, write=write)
        return rows


class FindingsAddressActionTests(_FindingsActionCase):
    def post_address(self, body, headers=_FindingsActionCase.BEARER):
        return self.request("POST", "/actions/finding-address",
                            headers=headers, body=body)

    def test_post_addresses_ledger_and_unfiled_and_updates_findings_response(self):
        rows = self.seed_follow_ups()
        fix_key = self.seed_ticket(42)
        self.start_with_actions()

        code, _, _ = self.post_address({"id": rows["ledger"], "by": fix_key},
                                       headers=None)
        self.assertEqual(code, 401)

        code, _, body = self.post_address(
            {"id": rows["ledger"], "by": fix_key, "note": "fixed in lint"})
        self.assertEqual(code, 200)
        self.assertEqual(body["id"], rows["ledger"])
        self.assertEqual(body["state"], "addressed")
        self.assertEqual(body["addressed_by"], fix_key)
        self.assertEqual(body["ticket"], "KO-1")
        self.assertEqual(body["kind"], "guardrail")

        sha = "abcdef1234567"
        code, _, unfiled = self.post_address({"id": rows["unfiled"], "by": sha})
        self.assertEqual(code, 200)
        self.assertEqual((unfiled["state"], unfiled["addressed_by"]),
                         ("addressed", sha))

        code, _, listed = self.request(
            "GET", f"/findings?since={self.now - 7 * DAY}")
        self.assertEqual(code, 200)
        by_id = {row["id"]: row for row in listed["follow_ups"]}
        self.assertEqual((by_id[rows["ledger"]]["state"],
                          by_id[rows["ledger"]]["addressed_by"]),
                         ("addressed", fix_key))
        self.assertEqual((by_id[rows["unfiled"]]["state"],
                          by_id[rows["unfiled"]]["addressed_by"]),
                         ("addressed", sha))

    def test_post_returns_409_with_state_for_filed_or_already_addressed(self):
        rows = self.seed_follow_ups()
        fix_key = self.seed_ticket(42)
        second_key = self.seed_ticket(43)
        self.start_with_actions()
        before = list(self.conn.iterdump())

        code, _, body = self.post_address({"id": rows["filed"], "by": fix_key})
        self.assertEqual(code, 409)
        self.assertEqual(body["state"], "filed")
        self.assertIn("filed", body["error"])
        self.assertEqual(list(self.conn.iterdump()), before)

        code, _, _ = self.post_address({"id": rows["ledger"], "by": fix_key})
        self.assertEqual(code, 200)
        code, _, again = self.post_address(
            {"id": rows["ledger"], "by": second_key})
        self.assertEqual(code, 409)
        self.assertEqual(again["state"], "addressed")
        self.assertIn("addressed", again["error"])

        code, _, missing = self.post_address({"id": 9999, "by": fix_key})
        self.assertEqual(code, 404)
        self.assertEqual(missing["error"], "no such follow-up")
        self.assertEqual(missing["id"], 9999)
        self.assertIn("9999", missing["detail"])

        code, _, bad = self.post_address({"id": rows["unfiled"], "by": "bad-ref"})
        self.assertEqual(code, 400)
        self.assertIn("bad-ref", bad["error"])

        code, _, unknown_key = self.post_address(
            {"id": rows["unfiled"], "by": "KO-999999"})
        self.assertEqual(code, 400)
        self.assertIn("KO-999999", unknown_key["error"])

    def test_refusals_do_not_migrate_a_prior_schema_store(self):
        rows = self.seed_follow_ups()
        fix_key = self.seed_ticket(42)
        self.conn.execute("PRAGMA user_version = 74")
        self.conn.commit()
        (migrates_before,) = self.conn.execute(
            "SELECT COUNT(*) FROM interventions WHERE action = 'migrate'"
        ).fetchone()
        before = list(self.conn.iterdump())
        self.start_with_actions()

        for payload, expected_code in (
                ({"id": rows["ledger"], "by": "bad-ref"}, 400),
                ({"id": rows["ledger"], "by": "KO-999999"}, 400),
                ({"id": 9999, "by": fix_key}, 404),
                ({"id": rows["pending"], "by": fix_key}, 409),
                ({"id": rows["filed"], "by": fix_key}, 409)):
            with self.subTest(payload=payload):
                code, _, _ = self.post_address(payload)
                self.assertEqual(code, expected_code)

        for argv, expected_exit in (
                (["finding", "address", str(rows["ledger"]),
                  "--by", "bad-ref"], 2),
                (["finding", "address", "9999", "--by", fix_key], 1),
                (["finding", "address", str(rows["filed"]),
                  "--by", fix_key], 1)):
            with self.subTest(argv=argv):
                out, err = io.StringIO(), io.StringIO()
                with (patch.object(sys, "stdout", out),
                      patch.object(sys, "stderr", err)):
                    code = holo_cli.main([*argv, "-p", str(self.target)])
                self.assertEqual(code, expected_exit)

        self.assertEqual(
            self.conn.execute("PRAGMA user_version").fetchone(), (74,))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM interventions WHERE action = 'migrate'"
        ).fetchone(), (migrates_before,))
        self.assertEqual(list(self.conn.iterdump()), before)

    def test_holo_finding_address_is_served_in_findings_response(self):
        rows = self.seed_follow_ups()
        fix_key = self.seed_ticket(55)
        self.start()
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "stdout", out), patch.object(sys, "stderr", err):
            code = holo_cli.main(["finding", "address", str(rows["ledger"]),
                                  "--by", fix_key, "-p", str(self.target)])
        self.assertEqual(code, 0, err.getvalue())

        code, _, listed = self.request(
            "GET", f"/findings?since={self.now - 7 * DAY}")
        self.assertEqual(code, 200)
        by_id = {row["id"]: row for row in listed["follow_ups"]}
        self.assertEqual((by_id[rows["ledger"]]["state"],
                          by_id[rows["ledger"]]["addressed_by"]),
                         ("addressed", fix_key))

    def test_post_validates_mirrored_and_unmirrored_linear_tickets_live(self):
        rows = self.seed_follow_ups()
        moved_key = self.seed_ticket(50)
        self.start_with_actions('[board]\nproject_id = "proj-1"\nteam = "KO"\n')
        before = list(self.conn.iterdump())
        issues = {
            moved_key: {"identifier": moved_key, "project": {"id": "proj-other"}},
            "KO-77": {"identifier": "KO-77", "project": {"id": "proj-1"}},
            "KO-88": {"identifier": "KO-88", "project": {"id": "proj-other"}},
        }
        queried = []
        fake_gql = self.linear_gql(issues, queried)

        with patch.object(linear_provider, "_gql", fake_gql):
            for bad_key in (moved_key, "KO-88", "KO-99"):
                with self.subTest(ref=bad_key):
                    code, _, body = self.post_address(
                        {"id": rows["ledger"], "by": bad_key})
                    self.assertEqual(code, 400)
                    self.assertIn(bad_key, body["error"])
            self.assertIn(moved_key, queried)
            self.assertEqual(list(self.conn.iterdump()), before)

        def unreachable(query, variables=None):
            raise RuntimeError("Linear timed out")

        with patch.object(linear_provider, "_gql", unreachable):
            code, _, body = self.post_address(
                {"id": rows["ledger"], "by": "KO-77"})
            self.assertEqual(code, 503)
            self.assertIn("KO-77", body["error"])
            self.assertEqual(list(self.conn.iterdump()), before)

        with patch.object(linear_provider, "_gql", fake_gql):
            code, _, body = self.post_address(
                {"id": rows["ledger"], "by": "KO-77"})
        self.assertEqual(code, 200)
        self.assertEqual((body["state"], body["addressed_by"]),
                         ("addressed", "KO-77"))

        code, _, listed = self.request(
            "GET", f"/findings?since={self.now - 7 * DAY}")
        self.assertEqual(code, 200)
        by_id = {row["id"]: row for row in listed["follow_ups"]}
        self.assertEqual((by_id[rows["ledger"]]["state"],
                          by_id[rows["ledger"]]["addressed_by"]),
                         ("addressed", "KO-77"))


class FindingsLinkActionTests(_FindingsActionCase):
    def post_link(self, body, headers=_FindingsActionCase.BEARER):
        return self.request("POST", "/actions/finding-link",
                            headers=headers, body=body)

    def post_unlink(self, body, headers=_FindingsActionCase.BEARER):
        return self.request("POST", "/actions/finding-unlink",
                            headers=headers, body=body)

    def test_post_links_relinks_and_unlinks_and_updates_findings_response(self):
        rows = self.seed_follow_ups()
        first_key = self.seed_ticket(42)
        second_key = self.seed_ticket(43)
        self.start_with_actions()

        code, _, _ = self.post_link({"id": rows["ledger"], "key": first_key},
                                    headers=None)
        self.assertEqual(code, 401)

        code, _, linked = self.post_link(
            {"id": rows["ledger"], "key": first_key, "note": "on it"})
        self.assertEqual(code, 200)
        self.assertEqual((linked["state"], linked["being_fixed_by"],
                          linked["addressed_by"]),
                         ("being_fixed", first_key, None))

        code, _, relinked = self.post_link(
            {"id": rows["ledger"], "key": second_key})
        self.assertEqual(code, 200)
        self.assertEqual((relinked["state"], relinked["being_fixed_by"]),
                         ("being_fixed", second_key))

        code, _, unfiled_linked = self.post_link(
            {"id": rows["unfiled"], "key": first_key})
        self.assertEqual(code, 200)
        self.assertEqual((unfiled_linked["state"],
                          unfiled_linked["being_fixed_by"]),
                         ("being_fixed", first_key))

        code, _, listed = self.request(
            "GET", f"/findings?since={self.now - 7 * DAY}")
        self.assertEqual(code, 200)
        by_id = {row["id"]: row for row in listed["follow_ups"]}
        self.assertEqual((by_id[rows["ledger"]]["state"],
                          by_id[rows["ledger"]]["being_fixed_by"]),
                         ("being_fixed", second_key))
        self.assertEqual((by_id[rows["unfiled"]]["state"],
                          by_id[rows["unfiled"]]["being_fixed_by"]),
                         ("being_fixed", first_key))

        code, _, unlinked = self.post_unlink({"id": rows["unfiled"]})
        self.assertEqual(code, 200)
        self.assertEqual((unlinked["state"], unlinked["being_fixed_by"]),
                         ("unfiled", None))

        code, _, listed = self.request(
            "GET", f"/findings?since={self.now - 7 * DAY}")
        by_id = {row["id"]: row for row in listed["follow_ups"]}
        self.assertEqual((by_id[rows["unfiled"]]["state"],
                          by_id[rows["unfiled"]]["being_fixed_by"]),
                         ("unfiled", None))

    def test_post_link_and_unlink_refuse_invalid_inputs_and_states_without_writes(self):
        rows = self.seed_follow_ups()
        open_key = self.seed_ticket(42)
        merged_key = self.seed_ticket(44)
        merged = store.read.ticket_by_identifier(self.conn, merged_key)
        store.tickets.transition(self.conn, merged.id, "in_flight")
        store.tickets.transition(self.conn, merged.id, "merged")
        canceled_key = self.seed_ticket(43)
        canceled = store.read.ticket_by_identifier(self.conn, canceled_key)
        store.set_board_state(self.conn, canceled.id, "Canceled", "canceled")
        self.start_with_actions()
        before = list(self.conn.iterdump())

        for payload, expected in (
                ({"id": rows["ledger"], "key": merged_key}, 409),
                ({"id": rows["ledger"], "key": canceled_key}, 409),
                ({"id": rows["filed"], "key": open_key}, 409),
                ({"id": rows["pending"], "key": open_key}, 409),
                ({"id": 9999, "key": open_key}, 404),
                ({"id": rows["ledger"], "key": "KO-999999"}, 400),
                ({"id": rows["ledger"], "key": "a1b2c3d"}, 400)):
            with self.subTest(payload=payload):
                code, _, _ = self.post_link(payload)
                self.assertEqual(code, expected)

        for payload, expected in (({"id": rows["ledger"]}, 409),
                                  ({"id": 9999}, 404),
                                  ({"id": 0}, 400)):
            with self.subTest(unlink=payload):
                code, _, _ = self.post_unlink(payload)
                self.assertEqual(code, expected)

        self.assertEqual(list(self.conn.iterdump()), before)

    def test_post_link_validates_open_linear_tickets_live(self):
        rows = self.seed_follow_ups()
        self.start_with_actions('[board]\nproject_id = "proj-1"\nteam = "team-1"\n')
        before = list(self.conn.iterdump())
        issues = {
            "issue-1": {"id": "issue-1", "identifier": "KO-1",
                        "project": {"id": "proj-1"}},
            "KO-77": {"id": "lin-77", "identifier": "KO-77",
                      "project": {"id": "proj-1"}, "archivedAt": None,
                      "state": {"type": "started"}},
            "KO-78": {"id": "lin-78", "identifier": "KO-78",
                      "project": {"id": "proj-1"}, "archivedAt": None,
                      "state": {"type": "completed"}},
            "KO-79": {"id": "lin-79", "identifier": "KO-79",
                      "project": {"id": "proj-1"}, "archivedAt": None,
                      "state": {"type": "canceled"}},
            "KO-88": {"id": "lin-88", "identifier": "KO-88",
                      "project": {"id": "proj-other"}, "archivedAt": None,
                      "state": {"type": "started"}},
        }

        with patch.object(linear_provider, "_gql", self.linear_gql(issues)):
            for key, expected in (("KO-78", 409), ("KO-79", 409),
                                  ("KO-88", 400), ("KO-99", 400)):
                with self.subTest(key=key):
                    code, _, _ = self.post_link(
                        {"id": rows["ledger"], "key": key})
                    self.assertEqual(code, expected)
            self.assertEqual(list(self.conn.iterdump()), before)

            code, _, body = self.post_link(
                {"id": rows["ledger"], "key": "KO-77"})
        self.assertEqual(code, 200)
        self.assertEqual((body["state"], body["being_fixed_by"]),
                         ("being_fixed", "KO-77"))

        renamed = store.tickets.mirror_ticket(
            self.conn, self.project_id, linear_issue_id="lin-77",
            linear_identifier="MOVED-77", title="moved ticket",
            acceptance_criteria=["Given x, then y"],
            verification_commands=["echo ok"], time_box_ms=25 * MIN)
        store.tickets.transition(self.conn, renamed, "in_flight")
        fix_run = store.claim(self.conn, self.project_id, renamed, now=self.now)
        store.follow_ups.settle_linked_follow_ups(self.conn, fix_run)
        by_id = {row.id: row
                 for row in store.follow_ups.follow_ups_since(self.conn, 0)}
        self.assertEqual((by_id[rows["ledger"]].state,
                          by_id[rows["ledger"]].addressed_by),
                         ("addressed", "MOVED-77"))

    def test_post_link_refuses_same_team_retargeted_linear_project(self):
        from holophyte.loop.follow_ups import settle as settle_follow_ups

        old_ticket = store.tickets.mirror_ticket(
            self.conn, self.project_id, linear_issue_id="issue-1",
            linear_identifier="KO-1", title="old project ticket",
            acceptance_criteria=["Given x, then y"],
            verification_commands=["echo ok"], time_box_ms=25 * MIN)
        store.tickets.transition(self.conn, old_ticket, "in_flight")
        old_run = store.claim(self.conn, self.project_id, old_ticket,
                              now=self.now - 2 * DAY)
        old_ledger = store.follow_ups.record_follow_up(
            self.conn, old_run, "f" * 40, "guardrail", True, "proj-1 ledger",
            fingerprint="proj-1-ledger", now=self.now - 2 * DAY + MIN)
        self.start_with_actions(
            '[board]\nproject_id = "proj-1"\nteam = "team-1"\n')
        settle_follow_ups(self.project, self.conn, old_run)
        finish_run(self.conn, old_run, "merged",
                   now=self.now - 2 * DAY + 3 * MIN)

        detached = {
            "issue-1": {"id": "issue-1", "identifier": "KO-1", "project": None},
            "KO-77": {"id": "lin-77", "identifier": "KO-77",
                      "project": {"id": "proj-1"}, "archivedAt": None,
                      "state": {"type": "started"}},
        }
        with patch.object(linear_provider, "_gql", self.linear_gql(detached)):
            code, _, linked_detached = self.post_link(
                {"id": old_ledger, "key": "KO-77"})
        self.assertEqual(code, 200)
        self.assertEqual(linked_detached["being_fixed_by"], "KO-77")
        code, _, _ = self.post_unlink({"id": old_ledger})
        self.assertEqual(code, 200)

        new_ticket = store.tickets.mirror_ticket(
            self.conn, self.project_id, linear_issue_id="issue-2",
            linear_identifier="KO-2", title="new project same team",
            acceptance_criteria=["Given x, then y"],
            verification_commands=["echo ok"], time_box_ms=25 * MIN)
        store.tickets.transition(self.conn, new_ticket, "in_flight")
        new_run = store.claim(self.conn, self.project_id, new_ticket,
                              now=self.now - DAY)
        new_ledger = store.follow_ups.record_follow_up(
            self.conn, new_run, "f" * 40, "guardrail", True, "proj-2 ledger",
            fingerprint="proj-2-ledger", now=self.now - DAY + MIN)
        self.start_with_actions(
            '[board]\nproject_id = "proj-2"\nteam = "team-1"\n')
        settle_follow_ups(self.project, self.conn, new_run)
        finish_run(self.conn, new_run, "merged", now=self.now - DAY + 3 * MIN)

        before = list(self.conn.iterdump())
        moved_issues = {
            "issue-1": {"id": "issue-1", "identifier": "KO-1",
                        "project": {"id": "proj-2"}},
            "issue-2": {"id": "issue-2", "identifier": "KO-2",
                        "project": {"id": "proj-2"}},
            "KO-88": {"id": "lin-88", "identifier": "KO-88",
                      "project": {"id": "proj-2"}, "archivedAt": None,
                      "state": {"type": "started"}},
        }

        with patch.object(linear_provider, "_gql",
                          self.linear_gql(moved_issues)):
            code, _, body = self.post_link(
                {"id": old_ledger, "key": "KO-88"})
            self.assertEqual(code, 400)
            self.assertIn("KO-88", body["error"])
            self.assertEqual(list(self.conn.iterdump()), before)

            code, _, linked = self.post_link(
                {"id": new_ledger, "key": "KO-88"})
        self.assertEqual(code, 200)
        self.assertEqual((linked["state"], linked["being_fixed_by"]),
                         ("being_fixed", "KO-88"))

    def test_post_link_refuses_pre_upgrade_finding_after_same_team_retarget(self):
        rows = self.seed_follow_ups()
        self.start_with_actions(
            '[board]\nproject_id = "proj-2"\nteam = "team-1"\n')
        before = list(self.conn.iterdump())
        issues = {
            "issue-1": {"id": "issue-1", "identifier": "KO-1",
                        "project": {"id": "proj-1"}},
            "KO-88": {"id": "lin-88", "identifier": "KO-88",
                      "project": {"id": "proj-2"}, "archivedAt": None,
                      "state": {"type": "started"}},
            "KO-77": {"id": "lin-77", "identifier": "KO-77",
                      "project": {"id": "proj-1"}, "archivedAt": None,
                      "state": {"type": "started"}},
        }
        with patch.object(linear_provider, "_gql", self.linear_gql(issues)):
            code, _, body = self.post_link(
                {"id": rows["ledger"], "key": "KO-88"})
            self.assertEqual(code, 400)
            self.assertIn("KO-88", body["error"])
            self.assertEqual(list(self.conn.iterdump()), before)

            self.start_with_actions(
                '[board]\nproject_id = "proj-1"\nteam = "team-1"\n')
            code, _, linked = self.post_link(
                {"id": rows["ledger"], "key": "KO-77"})
        self.assertEqual(code, 200)
        self.assertEqual((linked["state"], linked["being_fixed_by"]),
                         ("being_fixed", "KO-77"))

    def test_post_link_keeps_live_verified_key_when_mirror_holds_stale_key(self):
        rows = self.seed_follow_ups()
        store.tickets.mirror_ticket(
            self.conn, self.project_id, linear_issue_id="lin-77",
            linear_identifier="KO-77", title="backlog ticket",
            acceptance_criteria=["Given x, then y"],
            verification_commands=["echo ok"], time_box_ms=25 * MIN,
            board_column="backlog")
        self.start_with_actions('[board]\nproject_id = "proj-1"\nteam = "team-1"\n')
        issues = {
            "issue-1": {"id": "issue-1", "identifier": "KO-1",
                        "project": {"id": "proj-1"}},
            "MOVED-77": {"id": "lin-77", "identifier": "MOVED-77",
                         "project": {"id": "proj-1"}, "archivedAt": None,
                         "state": {"type": "backlog"}},
        }

        with patch.object(linear_provider, "_gql", self.linear_gql(issues)):
            code, _, body = self.post_link(
                {"id": rows["ledger"], "key": "MOVED-77"})
        self.assertEqual(code, 200)
        self.assertEqual((body["state"], body["being_fixed_by"]),
                         ("being_fixed", "MOVED-77"))

        code, _, listed = self.request(
            "GET", f"/findings?since={self.now - 7 * DAY}")
        self.assertEqual(code, 200)
        by_id = {row["id"]: row for row in listed["follow_ups"]}
        self.assertEqual((by_id[rows["ledger"]]["state"],
                          by_id[rows["ledger"]]["being_fixed_by"]),
                         ("being_fixed", "MOVED-77"))

        store.tickets.mirror_ticket(
            self.conn, self.project_id, linear_issue_id="lin-77",
            linear_identifier="FINAL-77", title="backlog ticket",
            acceptance_criteria=["Given x, then y"],
            verification_commands=["echo ok"], time_box_ms=25 * MIN,
            board_column="backlog")
        code, _, listed = self.request(
            "GET", f"/findings?since={self.now - 7 * DAY}")
        self.assertEqual(code, 200)
        by_id = {row["id"]: row for row in listed["follow_ups"]}
        self.assertEqual(by_id[rows["ledger"]]["being_fixed_by"], "FINAL-77")

    def test_post_link_allows_unmirrored_linear_issue_despite_stale_merged_mirror(self):
        rows = self.seed_follow_ups()
        stale_id = store.tickets.mirror_ticket(
            self.conn, self.project_id, linear_issue_id="lin-stale-merged",
            linear_identifier="KO-77", title="old merged issue",
            acceptance_criteria=["Given x, then y"],
            verification_commands=["echo ok"], time_box_ms=25 * MIN)
        store.tickets.transition(self.conn, stale_id, "in_flight")
        store.tickets.transition(self.conn, stale_id, "merged")
        self.start_with_actions('[board]\nproject_id = "proj-1"\nteam = "team-1"\n')
        issues = {
            "issue-1": {"id": "issue-1", "identifier": "KO-1",
                        "project": {"id": "proj-1"}},
            "KO-77": {"id": "lin-real-open", "identifier": "KO-77",
                      "project": {"id": "proj-1"}, "archivedAt": None,
                      "state": {"type": "started"}},
        }

        with patch.object(linear_provider, "_gql", self.linear_gql(issues)):
            code, _, body = self.post_link(
                {"id": rows["ledger"], "key": "KO-77"})

        self.assertEqual(code, 200, body)
        self.assertEqual((body["state"], body["being_fixed_by"]),
                         ("being_fixed", "KO-77"))

    def test_post_link_refuses_locally_merged_linear_issue_without_migrating(self):
        rows = self.seed_follow_ups()
        merged_id = store.tickets.mirror_ticket(
            self.conn, self.project_id, linear_issue_id="lin-77",
            linear_identifier="KO-77", title="locally merged issue",
            acceptance_criteria=["Given x, then y"],
            verification_commands=["echo ok"], time_box_ms=25 * MIN)
        store.tickets.transition(self.conn, merged_id, "in_flight")
        store.tickets.transition(self.conn, merged_id, "merged")
        self.conn.execute("PRAGMA user_version = 74")
        self.conn.commit()
        (migrates_before,) = self.conn.execute(
            "SELECT COUNT(*) FROM interventions WHERE action = 'migrate'"
        ).fetchone()
        before = list(self.conn.iterdump())
        self.start_with_actions('[board]\nproject_id = "proj-1"\nteam = "team-1"\n')
        issues = {
            "issue-1": {"id": "issue-1", "identifier": "KO-1",
                        "project": {"id": "proj-1"}},
            "KO-77": {"id": "lin-77", "identifier": "KO-77",
                      "project": {"id": "proj-1"}, "archivedAt": None,
                      "state": {"type": "started"}},
        }

        with patch.object(linear_provider, "_gql", self.linear_gql(issues)):
            code, _, body = self.post_link(
                {"id": rows["ledger"], "key": "KO-77"})

        self.assertEqual(code, 409)
        self.assertEqual(body["state"], "merged")
        self.assertEqual(
            self.conn.execute("PRAGMA user_version").fetchone(), (74,))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM interventions WHERE action = 'migrate'"
        ).fetchone(), (migrates_before,))
        self.assertEqual(list(self.conn.iterdump()), before)


if __name__ == "__main__":
    unittest.main()
