"""Follow-up settlement boundaries and duplicate-identifier link lookups.

Run: python3 -m unittest discover -s tests -p 'test_follow_up_links.py' -v
"""
from __future__ import annotations

import io
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_agent import APPROVE, Commit  # noqa: E402
from phase_fixture import advance_phase, finish_run, park_run  # noqa: E402
from test_follow_ups import NATIVE, URL, _FollowUpCliCase, events  # noqa: E402

import holophyte.board.board_sync as board_sync  # noqa: E402
import holophyte.board.linear_provider as linear_provider  # noqa: E402
import holophyte.host.reconcile as reconcile  # noqa: E402
import holophyte.host.supervisor as supervisor  # noqa: E402
import holophyte.loop.follow_ups as loop_follow_ups  # noqa: E402
import holophyte.loop.merge_gate as merge_gate  # noqa: E402
import store  # noqa: E402
import store.follow_ups  # noqa: E402
import store.tickets  # noqa: E402
from holophyte.board.projection import release_run  # noqa: E402
from holophyte.board.provider import LinearBoard  # noqa: E402
from holophyte.config.config_tables import board_config  # noqa: E402
from holophyte.loop.follow_ups import settle  # noqa: E402
from holophyte.loop.stop import Aborted, abort_requested  # noqa: E402
from holophyte.pr.pr_status import PullStatus  # noqa: E402


class FollowUpLinkBoundaryTests(_FollowUpCliCase):
    """Settlement failure boundaries and verified-id link precedence."""

    def mirror_ticket(self, issue_id, identifier, status="ready"):
        ticket_id = store.tickets.mirror_ticket(
            self.conn, self.project_id, linear_issue_id=issue_id,
            linear_identifier=identifier, title=f"ticket {identifier}",
            acceptance_criteria=["Given x, then y"],
            verification_commands=["echo ok"])
        if status != "ready":
            store.tickets.walk_ticket(self.conn, ticket_id, status)
        return ticket_id

    def test_malformed_board_config_stays_inside_guardrail_settlement_boundary(self):
        pending_id = self.add_follow_up("guardrail", "Malformed board config")
        self.project.config_path.write_text('[board]\nkind = "bogus"\n')
        self.project._config = None

        with patch.object(loop_follow_ups, "board_config",
                          wraps=board_config) as cfg:
            settle(self.project, self.conn, self.run_id)

        self.assertEqual(cfg.call_count, 1)
        row = self.follow_ups_by_id()[pending_id]
        self.assertEqual(row.state, "unfiled")
        self.assertIn("SystemExit", row.error)
        [ev] = events(self.conn, self.run_id, "follow_up_unfiled")
        self.assertNotIn("linear_project_id", ev)

    def test_valid_linear_board_config_records_project_id_on_guardrail_ledger(self):
        pending_id = self.add_follow_up("guardrail", "Valid Linear config")
        self.project.config_path.write_text(
            '[board]\nproject_id = "proj-1"\nteam = "native:NAT"\n')
        self.project._config = None

        settle(self.project, self.conn, self.run_id)

        row = self.follow_ups_by_id()[pending_id]
        self.assertEqual(row.state, "ledger")
        [ev] = events(self.conn, self.run_id, "follow_up_ledger")
        self.assertEqual(ev["linear_project_id"], "proj-1")

    def test_after_hook_settlement_failure_keeps_merged_run_parked(self):
        fix_key = self.file_ticket()
        contradiction_key = self.file_ticket()
        contradiction_ticket = store.read.ticket_by_identifier(
            self.conn, contradiction_key)
        store.tickets.transition(self.conn, contradiction_ticket.id, "in_flight")
        contradiction_run = store.claim(
            self.conn, self.project_id, contradiction_ticket.id)
        store.set_phase(self.conn, contradiction_run, "working")
        store.tickets.transition(
            self.conn, contradiction_ticket.id, "blocked_on_operator")
        store.park(self.conn, contradiction_run, "blocked_on_operator",
                   "criteria conflict", park_kind="contradiction")
        ledger_id = self.add_follow_up("guardrail", "After-hook settle error",
                                       settle_as="ledger")
        contradiction_ledger = self.add_follow_up(
            "guardrail", "Contradiction park stays linked", settle_as="ledger")
        store.follow_ups.link_follow_up(self.conn, ledger_id, fix_key)
        store.follow_ups.link_follow_up(
            self.conn, contradiction_ledger, contradiction_key)
        self.project.config_path.write_text(
            NATIVE + '[merge]\nafter = ["false"]\n')
        self.project._config = None
        before_main = self.git("rev-parse", "main")

        real_settle = store.follow_ups.settle_linked_follow_ups
        attempts = 0

        def fail_twice(conn, run_id, *args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts <= 2:
                raise sqlite3.OperationalError("database is locked")
            return real_settle(conn, run_id, *args, **kwargs)

        with patch.object(store.follow_ups, "settle_linked_follow_ups",
                          side_effect=fail_twice):
            out = self.run_loop(Commit("land before settle error"), APPROVE,
                                board=self.board)
            self.assertNotEqual(self.git("rev-parse", "main"), before_main, out)
            [(fix_run, status, phase, outcome)] = self.read(
                "SELECT r.id, t.status, r.phase, r.outcome FROM tickets t"
                " JOIN runs r ON r.id = t.lastRunId"
                f" WHERE t.linearIdentifier = '{fix_key}'")
            self.assertEqual((status, phase, outcome),
                             ("blocked_on_operator", "blocked_on_operator",
                              None))
            self.assertEqual(self.read(
                f"SELECT kind FROM runEvents WHERE runId = {fix_run}"
                " AND kind IN ('crash', 'follow_up_settle_failed')"),
                [("follow_up_settle_failed",)])
            self.assertEqual(
                self.follow_ups_by_id()[ledger_id].state, "being_fixed")

            supervisor.supervise_pass(
                self.project, 1234, 1_000, now=2_000, out=io.StringIO())
            self.assertEqual(
                self.follow_ups_by_id()[ledger_id].state, "being_fixed")

            supervisor.supervise_pass(
                self.project, 1234, 1_000, now=3_000, out=io.StringIO())
            supervisor.supervise_pass(
                self.project, 1234, 1_000, now=4_000, out=io.StringIO())

        self.assertEqual(attempts, 3)
        by_id = self.follow_ups_by_id()
        self.assertEqual((by_id[ledger_id].state,
                          by_id[ledger_id].addressed_by,
                          by_id[ledger_id].being_fixed_by),
                         ("addressed", fix_key, None))
        self.assertEqual((by_id[contradiction_ledger].state,
                          by_id[contradiction_ledger].being_fixed_by),
                         ("being_fixed", contradiction_key))
        self.assertEqual(
            len([e for e in events(self.conn, self.run_id,
                                   "follow_up_addressed")
                 if e["id"] == ledger_id]),
            1)

    def test_duplicate_identifier_prefers_verified_issue_id_row(self):
        self.mirror_ticket("lin-stale-merged", "KO-55", status="merged")
        self.mirror_ticket("lin-real-open", "OLD-55", status="ready")
        ledger_open = self.add_follow_up("guardrail", "Open verified issue",
                                         settle_as="ledger")

        store.follow_ups.link_follow_up(
            self.conn, ledger_open, "KO-55",
            verified_team="native:NAT", ticket_issue_id="lin-real-open")

        row = self.follow_ups_by_id()[ledger_open]
        self.assertEqual((row.state, row.being_fixed_by),
                         ("being_fixed", "KO-55"))
        [ev] = [e for e in events(self.conn, self.run_id, "follow_up_linked")
                if e["id"] == ledger_open]
        self.assertEqual((ev["issue_id"], ev["stale_key"]),
                         ("lin-real-open", "OLD-55"))

        self.mirror_ticket("lin-stale-open", "KO-56", status="ready")
        self.mirror_ticket("lin-real-merged", "OLD-56", status="merged")
        ledger_closed = self.add_follow_up("guardrail", "Merged verified issue",
                                           settle_as="ledger")
        before = list(self.conn.iterdump())

        with self.assertRaises(store.follow_ups.AddressRefused) as raised:
            store.follow_ups.link_follow_up(
                self.conn, ledger_closed, "KO-56",
                verified_team="native:NAT", ticket_issue_id="lin-real-merged")

        self.assertEqual(raised.exception.state, "merged")
        self.assertEqual(list(self.conn.iterdump()), before)

    def test_idle_reconcile_keeps_open_mirror_and_link_on_other_issue_cancel(self):
        self.project.config_path.write_text(
            '[board]\nproject_id = "proj-1"\nteam = "native:NAT"\n')
        self.project._config = None
        finish_run(self.conn, self.run_id, "merged")

        idle_ticket = self.mirror_ticket("lin-open-71", "KO-71")
        parked_ticket = self.mirror_ticket("lin-open-73", "KO-73")
        store.tickets.transition(self.conn, parked_ticket, "in_flight")
        parked_run = store.claim(
            self.conn, self.project_id, parked_ticket, now=10_000)
        store.set_pull_request(self.conn, parked_run, URL, "b" * 40)
        store.tickets.transition(
            self.conn, parked_ticket, "blocked_on_operator")
        store.set_question(self.conn, parked_ticket, "merge?")
        park_run(self.conn, parked_run, "awaiting_merge_approval", "merge?")

        idle_ledger = self.add_follow_up(
            "guardrail", "Idle open issue keeps link", settle_as="ledger")
        parked_ledger = self.add_follow_up(
            "guardrail", "Parked open issue keeps link", settle_as="ledger")
        store.follow_ups.link_follow_up(
            self.conn, idle_ledger, "KO-71",
            verified_team="native:NAT", ticket_issue_id="lin-open-71")
        store.follow_ups.link_follow_up(
            self.conn, parked_ledger, "KO-73",
            verified_team="native:NAT", ticket_issue_id="lin-open-73")

        by_ref = {
            "KO-71": {"id": "lin-other-canceled-71", "identifier": "KO-71",
                      "title": "other 71", "description": "", "estimate": 20,
                      "archivedAt": None,
                      "state": {"type": "canceled", "name": "Canceled"},
                      "labels": {"nodes": []},
                      "inverseRelations": {"nodes": []}},
            "KO-73": {"id": "lin-other-canceled-73", "identifier": "KO-73",
                      "title": "other 73", "description": "", "estimate": 20,
                      "archivedAt": None,
                      "state": {"type": "canceled", "name": "Canceled"},
                      "labels": {"nodes": []},
                      "inverseRelations": {"nodes": []}},
            "lin-open-71": {"id": "lin-open-71", "identifier": "NEW-71",
                            "project": {"id": "proj-1"}, "archivedAt": None,
                            "state": {"type": "started", "name": "In Progress"}},
            "lin-open-73": {"id": "lin-open-73", "identifier": "NEW-73",
                            "project": {"id": "proj-1"}, "archivedAt": None,
                            "state": {"type": "started", "name": "In Progress"}},
        }

        def fake_gql(query, variables=None):
            variables = variables or {}
            if "numbers" in variables:
                nodes = [
                    {"id": "lin-other-canceled-71", "identifier": "KO-71",
                     "archivedAt": None,
                     "state": {"type": "canceled", "name": "Canceled"},
                     "labels": {"nodes": []}},
                    {"id": "lin-other-canceled-73", "identifier": "KO-73",
                     "archivedAt": None,
                     "state": {"type": "canceled", "name": "Canceled"},
                     "labels": {"nodes": []}},
                ]
                wanted = set(variables["numbers"])
                return {"issues": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [n for n in nodes
                              if int(n["identifier"].split("-")[1]) in wanted],
                }}
            return {"issue": by_ref.get(variables.get("id"))}

        board = LinearBoard("proj-1", "native:NAT")
        open_pr = PullStatus(merged=False, closed=False)
        with (patch.object(linear_provider, "_gql", fake_gql),
              patch("holophyte.pr.pr_status.pull_status", return_value=open_pr)):
            reconcile._reconcile_mirror(
                self.conn, self.project_id, board, self.project)

        self.assertEqual(self.read(
            f"SELECT status FROM tickets WHERE id = {idle_ticket}"),
            [("ready",)])
        self.assertEqual(self.read(
            f"SELECT status FROM tickets WHERE id = {parked_ticket}"),
            [("blocked_on_operator",)])
        self.assertEqual(self.read(
            f"SELECT phase, outcome FROM runs WHERE id = {parked_run}"),
            [("awaiting_merge_approval", None)])
        by_id = self.follow_ups_by_id()
        self.assertEqual((by_id[idle_ledger].state,
                          by_id[idle_ledger].being_fixed_by),
                         ("being_fixed", "KO-71"))
        self.assertEqual((by_id[parked_ledger].state,
                          by_id[parked_ledger].being_fixed_by),
                         ("being_fixed", "KO-73"))

    def test_dispatch_settlement_error_persists_merge_and_supervisor_retries(self):
        fix_key = self.file_ticket()
        reverted_key = self.file_ticket("backlog")
        reverted_ticket = store.read.ticket_by_identifier(self.conn, reverted_key)
        store.tickets.transition(self.conn, reverted_ticket.id, "in_flight")
        reverted_run = store.claim(self.conn, self.project_id, reverted_ticket.id)
        finish_run(self.conn, reverted_run, "merged")
        store.record_event(self.conn, reverted_run, "reverted", "reverted on main")
        store.tickets.transition(self.conn, reverted_ticket.id, "merged")
        store.reopen_merged(self.conn, reverted_ticket.id)

        ledger_id = self.add_follow_up("guardrail", "Dispatch settle retry",
                                       settle_as="ledger")
        reverted_ledger = self.add_follow_up(
            "guardrail", "Reverted run stays linked", settle_as="ledger")
        store.follow_ups.link_follow_up(self.conn, ledger_id, fix_key)
        store.follow_ups.link_follow_up(self.conn, reverted_ledger, reverted_key)
        before_main = self.git("rev-parse", "main")

        real_settle = store.follow_ups.settle_linked_follow_ups
        attempts = 0

        def fail_twice(conn, run_id, *args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts <= 2:
                raise sqlite3.OperationalError("database is locked")
            return real_settle(conn, run_id, *args, **kwargs)

        with patch.object(store.follow_ups, "settle_linked_follow_ups",
                          side_effect=fail_twice):
            out = self.run_loop(Commit("land before dispatch settle error"),
                                APPROVE, board=self.board)
            main_sha = self.git("rev-parse", "main").strip()
            self.assertNotEqual(main_sha, before_main.strip(), out)
            [(fix_run, status, active, phase, outcome, merge_sha)] = self.read(
                "SELECT r.id, t.status, t.activeRunId, r.phase, r.outcome,"
                " r.mergeSha FROM tickets t JOIN runs r ON r.id = t.lastRunId"
                f" WHERE t.linearIdentifier = '{fix_key}'")
            self.assertEqual((status, active, phase, outcome, merge_sha),
                             ("merged", None, "done", "merged", main_sha))
            self.assertEqual(self.read(
                f"SELECT kind FROM runEvents WHERE runId = {fix_run}"
                " AND kind IN ('crash', 'follow_up_settle_failed')"),
                [("follow_up_settle_failed",)])
            self.assertEqual(
                self.follow_ups_by_id()[ledger_id].state, "being_fixed")

            supervisor.supervise_pass(
                self.project, 1234, 1_000, now=2_000, out=io.StringIO())
            self.assertEqual(
                self.follow_ups_by_id()[ledger_id].state, "being_fixed")

            supervisor.supervise_pass(
                self.project, 1234, 1_000, now=3_000, out=io.StringIO())
            supervisor.supervise_pass(
                self.project, 1234, 1_000, now=4_000, out=io.StringIO())

        self.assertEqual(attempts, 3)
        by_id = self.follow_ups_by_id()
        self.assertEqual((by_id[ledger_id].state,
                          by_id[ledger_id].addressed_by,
                          by_id[ledger_id].being_fixed_by),
                         ("addressed", fix_key, None))
        self.assertEqual((by_id[reverted_ledger].state,
                          by_id[reverted_ledger].being_fixed_by),
                         ("being_fixed", reverted_key))
        self.assertEqual(
            len([e for e in events(self.conn, self.run_id,
                                   "follow_up_addressed")
                 if e["id"] == ledger_id]),
            1)

    def test_unmirrored_canceled_link_ignores_stale_mirror_with_same_key(self):
        self.project.config_path.write_text(
            '[board]\nproject_id = "proj-1"\nteam = "native:NAT"\n')
        self.project._config = None
        finish_run(self.conn, self.run_id, "merged")

        stale_active = self.mirror_ticket("lin-stale-active", "KO-61")
        store.tickets.transition(self.conn, stale_active, "in_flight")
        stale_run = store.claim(
            self.conn, self.project_id, stale_active, now=10_000)

        stale_merged_pr = self.mirror_ticket("lin-stale-pr", "KO-62")
        store.tickets.transition(self.conn, stale_merged_pr, "in_flight")
        stale_pr_run = store.claim(
            self.conn, self.project_id, stale_merged_pr, now=10_000)
        store.set_pull_request(self.conn, stale_pr_run, URL, "b" * 40)

        stale_idle = self.mirror_ticket("lin-stale-idle", "KO-63")

        canceled_active = self.add_follow_up(
            "guardrail", "Unmirrored cancel vs active mirror", settle_as="ledger")
        canceled_pr = self.add_follow_up(
            "guardrail", "Unmirrored cancel vs merged-PR mirror",
            settle_as="ledger")
        canceled_idle = self.add_follow_up(
            "guardrail", "Unmirrored cancel vs idle mirror", settle_as="ledger")
        unrelated_keep = self.add_follow_up(
            "guardrail", "Stale mirror own link", settle_as="ledger")

        store.follow_ups.link_follow_up(
            self.conn, canceled_active, "KO-61",
            verified_team="native:NAT", ticket_issue_id="lin-canceled-61")
        store.follow_ups.link_follow_up(
            self.conn, canceled_pr, "KO-62",
            verified_team="native:NAT", ticket_issue_id="lin-canceled-62")
        store.follow_ups.link_follow_up(
            self.conn, canceled_idle, "KO-63",
            verified_team="native:NAT", ticket_issue_id="lin-canceled-63")
        store.follow_ups.link_follow_up(
            self.conn, unrelated_keep, "KO-61",
            verified_team="native:NAT", ticket_issue_id="lin-stale-active")

        by_uuid = {
            "lin-stale-active": {"id": "lin-stale-active", "identifier": "MOVED-61",
                                 "project": {"id": "proj-1"}, "archivedAt": None,
                                 "state": {"type": "started"}},
        }

        def fake_gql(query, variables=None):
            variables = variables or {}
            if "numbers" in variables:
                nodes = [
                    {"id": "lin-canceled-61", "identifier": "KO-61",
                     "archivedAt": None,
                     "state": {"type": "canceled", "name": "Canceled"},
                     "labels": {"nodes": []}},
                    {"id": "lin-canceled-62", "identifier": "KO-62",
                     "archivedAt": None,
                     "state": {"type": "canceled", "name": "Canceled"},
                     "labels": {"nodes": []}},
                    {"id": "lin-canceled-63", "identifier": "KO-63",
                     "archivedAt": None,
                     "state": {"type": "canceled", "name": "Canceled"},
                     "labels": {"nodes": []}},
                ]
                wanted = set(variables["numbers"])
                return {"issues": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [n for n in nodes
                              if int(n["identifier"].split("-")[1]) in wanted],
                }}
            return {"issue": by_uuid.get(variables.get("id"))}

        board = LinearBoard("proj-1", "native:NAT")
        merged_pr = PullStatus(merged=True, closed=True, merge_sha="f" * 40,
                               merged_by="octocat")
        with (patch.object(linear_provider, "_gql", fake_gql),
              patch("holophyte.pr.pr_status.pull_status",
                    return_value=merged_pr)):
            supervisor.reconcile_parked_pull_requests(
                self.project, self.conn, 11_000, provider=board,
                out=io.StringIO(), memory=supervisor.fresh_memory())

        self.assertFalse(abort_requested(self.conn, stale_run))
        self.assertFalse(abort_requested(self.conn, stale_pr_run))
        self.assertEqual(self.read(
            f"SELECT status FROM tickets WHERE id = {stale_idle}"),
            [("ready",)])
        by_id = self.follow_ups_by_id()
        for row_id in (canceled_active, canceled_pr, canceled_idle):
            self.assertEqual((by_id[row_id].state, by_id[row_id].being_fixed_by),
                             ("ledger", None))
        self.assertEqual((by_id[unrelated_keep].state,
                          by_id[unrelated_keep].being_fixed_by),
                         ("being_fixed", "KO-61"))

    def test_board_poll_checks_issue_id_when_key_resolves_to_different_issue(self):
        self.project.config_path.write_text(
            '[board]\nproject_id = "proj-1"\nteam = "native:NAT"\n')
        self.project._config = None
        finish_run(self.conn, self.run_id, "merged")

        open_moved_id = self.add_follow_up(
            "guardrail", "Open issue moved off canceled key", settle_as="ledger")
        canceled_moved_id = self.add_follow_up(
            "guardrail", "Canceled issue moved off open key", settle_as="ledger")
        store.follow_ups.link_follow_up(
            self.conn, open_moved_id, "KO-71",
            verified_team="native:NAT", ticket_issue_id="lin-open-71")
        store.follow_ups.link_follow_up(
            self.conn, canceled_moved_id, "KO-72",
            verified_team="native:NAT", ticket_issue_id="lin-canceled-72")

        gate_ticket = self.mirror_ticket("lin-open-71", "KO-71")
        store.tickets.transition(self.conn, gate_ticket, "in_flight")
        gate_run = store.claim(self.conn, self.project_id, gate_ticket, now=10_000)

        by_uuid = {
            "lin-open-71": {"id": "lin-open-71", "identifier": "NEW-71",
                            "project": {"id": "proj-1"}, "archivedAt": None,
                            "state": {"type": "started"}},
            "lin-canceled-72": {"id": "lin-canceled-72", "identifier": "NEW-72",
                                "project": {"id": "proj-1"}, "archivedAt": None,
                                "state": {"type": "canceled"}},
        }
        asked_ids = []

        def fake_gql(query, variables=None):
            variables = variables or {}
            if "numbers" in variables:
                nodes = [
                    {"id": "lin-other-canceled", "identifier": "KO-71",
                     "archivedAt": None,
                     "state": {"type": "canceled", "name": "Canceled"},
                     "labels": {"nodes": []}},
                    {"id": "lin-other-open", "identifier": "KO-72",
                     "archivedAt": None,
                     "state": {"type": "started", "name": "In Progress"},
                     "labels": {"nodes": []}},
                ]
                wanted = set(variables["numbers"])
                return {"issues": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [n for n in nodes
                              if int(n["identifier"].split("-")[1]) in wanted],
                }}
            asked_ids.append(variables.get("id"))
            return {"issue": by_uuid.get(variables.get("id"))}

        board = LinearBoard("proj-1", "native:NAT")
        with (patch.object(linear_provider, "_gql", fake_gql),
              patch("holophyte.loop.merge_gate.merge_drift",
                    return_value=((), None))):
            reconcile._reconcile_linked_cancellations(
                self.conn, self.project_id, board, self.project)
            merge_gate._check_contract_at_gate(
                self.conn, gate_run, board, "KO-71", "lin-open-71",
                "holo/ko-71", "a" * 40)

        self.assertIn("lin-open-71", asked_ids)
        self.assertIn("lin-canceled-72", asked_ids)
        self.assertFalse(abort_requested(self.conn, gate_run))
        self.assertEqual(self.read(
            f"SELECT outcome FROM runs WHERE id = {gate_run}"), [(None,)])
        by_id = self.follow_ups_by_id()
        self.assertEqual((by_id[open_moved_id].state,
                          by_id[open_moved_id].being_fixed_by),
                         ("being_fixed", "KO-71"))
        self.assertEqual((by_id[canceled_moved_id].state,
                          by_id[canceled_moved_id].being_fixed_by),
                         ("ledger", None))

    def test_store_mode_merged_pr_blocks_observer_abort_and_settles_linked_finding(
            self):
        self.project.config_path.write_text(
            '[board]\nmode = "store"\nproject_id = "proj-1"\n'
            'team = "native:NAT"\n')
        self.project._config = None
        finish_run(self.conn, self.run_id, "merged")

        fix_id = self.mirror_ticket("lin-95", "KO-95")
        ledger_id = self.add_follow_up(
            "guardrail", "Store mode PR merge beats cancel", settle_as="ledger")
        store.follow_ups.link_follow_up(
            self.conn, ledger_id, "KO-95",
            verified_team="native:NAT", ticket_issue_id="lin-95")
        store.tickets.transition(self.conn, fix_id, "in_flight")
        fix_run = store.claim(self.conn, self.project_id, fix_id, now=10_000)
        advance_phase(self.conn, fix_run, "merging")
        store.set_pull_request(self.conn, fix_run, URL, "b" * 40)

        def canceled_gql(query, variables=None):
            return {"issues": {
                "pageInfo": {"hasNextPage": False, "endCursor": None},
                "nodes": [{"id": "lin-95", "identifier": "KO-95",
                           "archivedAt": None,
                           "state": {"type": "canceled", "name": "Canceled"},
                           "labels": {"nodes": []}}],
            }}

        board = LinearBoard("proj-1", "native:NAT", store_mode=True)
        merged = PullStatus(merged=True, closed=True, merge_sha="f" * 40,
                            merged_by="octocat")
        with (patch.object(linear_provider, "_gql", canceled_gql),
              patch("holophyte.pr.pr_status.pull_status", return_value=merged)):
            supervisor.reconcile_parked_pull_requests(
                self.project, self.conn, 11_000, provider=board,
                out=io.StringIO(), memory=supervisor.fresh_memory())

        self.assertFalse(abort_requested(self.conn, fix_run))
        self.assertEqual(self.read(
            f"SELECT outcome, mergeSha FROM runs WHERE id = {fix_run}"),
            [("merged", "f" * 40)])
        self.assertEqual(self.read(
            f"SELECT status FROM tickets WHERE id = {fix_id}"),
            [("merged",)])
        row = self.follow_ups_by_id()[ledger_id]
        self.assertEqual((row.state, row.addressed_by, row.being_fixed_by),
                         ("addressed", "KO-95", None))

    def test_canceled_issue_uuid_checks_pr_and_unlinks_parked_run_with_null_board_state(
            self):
        self.project.config_path.write_text(
            '[board]\nproject_id = "proj-1"\nteam = "native:NAT"\n')
        self.project._config = None
        finish_run(self.conn, self.run_id, "merged")

        fix_id = self.mirror_ticket("lin-96", "KO-96")
        self.assertEqual(self.read(
            f"SELECT boardState FROM tickets WHERE id = {fix_id}"), [(None,)])
        ledger_id = self.add_follow_up(
            "guardrail", "Null boardState parked cancel", settle_as="ledger")
        store.follow_ups.link_follow_up(
            self.conn, ledger_id, "KO-96",
            verified_team="native:NAT", ticket_issue_id="lin-96")
        store.tickets.transition(self.conn, fix_id, "in_flight")
        fix_run = store.claim(self.conn, self.project_id, fix_id, now=10_000)
        store.set_pull_request(self.conn, fix_run, URL, "b" * 40)
        store.tickets.transition(self.conn, fix_id, "blocked_on_operator")
        store.set_question(self.conn, fix_id, "merge?")
        park_run(self.conn, fix_run, "awaiting_merge_approval", "merge?")

        def fake_gql(query, variables=None):
            variables = variables or {}
            if "numbers" in variables:
                return {"issues": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [],
                }}
            if variables.get("id") == "lin-96":
                return {"issue": {
                    "id": "lin-96", "identifier": "NEW-96",
                    "project": {"id": "proj-1"}, "archivedAt": None,
                    "state": {"type": "canceled", "name": "Duplicate"},
                }}
            return {"issue": None}

        board = LinearBoard("proj-1", "native:NAT")
        open_pr = PullStatus(merged=False, closed=False)
        with (patch.object(linear_provider, "_gql", fake_gql),
              patch("holophyte.pr.pr_status.pull_status",
                    return_value=open_pr) as pull_mock):
            reconcile._reconcile_mirror(
                self.conn, self.project_id, board, self.project)

        pull_mock.assert_called_once()
        self.assertEqual(self.read(
            f"SELECT status FROM tickets WHERE id = {fix_id}"),
            [("abandoned",)])
        self.assertEqual(self.read(
            f"SELECT outcome FROM runs WHERE id = {fix_run}"),
            [("abandoned",)])
        row = self.follow_ups_by_id()[ledger_id]
        self.assertEqual((row.state, row.being_fixed_by), ("ledger", None))

    def test_active_cancel_refused_after_merge_during_pr_read_preserves_link(
            self):
        self.project.config_path.write_text(
            '[board]\nproject_id = "proj-1"\nteam = "native:NAT"\n')
        self.project._config = None
        finish_run(self.conn, self.run_id, "merged")

        fix_id = self.mirror_ticket("lin-97", "KO-97")
        ledger_id = self.add_follow_up(
            "guardrail", "Merge during PR read keeps link", settle_as="ledger")
        store.follow_ups.link_follow_up(
            self.conn, ledger_id, "KO-97",
            verified_team="native:NAT", ticket_issue_id="lin-97")
        store.tickets.transition(self.conn, fix_id, "in_flight")
        fix_run = store.claim(self.conn, self.project_id, fix_id, now=10_000)
        advance_phase(self.conn, fix_run, "merging")
        store.set_pull_request(self.conn, fix_run, URL, "b" * 40)

        def merge_during_pr_read(*_args, **_kwargs):
            release_run(self.conn, fix_run, True, merge_sha="f" * 40)
            return PullStatus(merged=False, closed=False)

        def canceled_gql(query, variables=None):
            return {"issues": {
                "pageInfo": {"hasNextPage": False, "endCursor": None},
                "nodes": [{"id": "lin-97", "identifier": "KO-97",
                           "archivedAt": None,
                           "state": {"type": "canceled", "name": "Canceled"},
                           "labels": {"nodes": []}}],
            }}

        board = LinearBoard("proj-1", "native:NAT")
        with (patch.object(linear_provider, "_gql", canceled_gql),
              patch("holophyte.pr.pr_status.pull_status",
                    side_effect=merge_during_pr_read)):
            reconcile._reconcile_linked_cancellations(
                self.conn, self.project_id, board, self.project)

        before_settle = self.follow_ups_by_id()[ledger_id]
        self.assertEqual((before_settle.state, before_settle.being_fixed_by),
                         ("being_fixed", "KO-97"))

        store.follow_ups.settle_linked_follow_ups(self.conn, fix_run)
        after_settle = self.follow_ups_by_id()[ledger_id]
        self.assertEqual((after_settle.state,
                          after_settle.addressed_by,
                          after_settle.being_fixed_by),
                         ("addressed", "KO-97", None))

    def test_parked_cached_canceled_does_not_override_open_uuid_answer(self):
        self.project.config_path.write_text(
            '[board]\nproject_id = "proj-1"\nteam = "native:NAT"\n')
        self.project._config = None
        finish_run(self.conn, self.run_id, "merged")

        parked_ticket = self.mirror_ticket("lin-open-74", "KO-74")
        store.set_board_state(self.conn, parked_ticket, "Canceled")
        store.tickets.transition(self.conn, parked_ticket, "in_flight")
        parked_run = store.claim(
            self.conn, self.project_id, parked_ticket, now=10_000)
        store.set_pull_request(self.conn, parked_run, URL, "b" * 40)
        store.tickets.transition(
            self.conn, parked_ticket, "blocked_on_operator")
        store.set_question(self.conn, parked_ticket, "merge?")
        park_run(self.conn, parked_run, "awaiting_merge_approval", "merge?")

        ledger_id = self.add_follow_up(
            "guardrail", "Cached Canceled vs fresh open", settle_as="ledger")
        store.follow_ups.link_follow_up(
            self.conn, ledger_id, "KO-74",
            verified_team="native:NAT", ticket_issue_id="lin-open-74")

        by_ref = {
            "KO-74": {"id": "lin-other-canceled-74", "identifier": "KO-74",
                      "title": "other 74", "description": "", "estimate": 20,
                      "archivedAt": None,
                      "state": {"type": "canceled", "name": "Canceled"},
                      "labels": {"nodes": []},
                      "inverseRelations": {"nodes": []}},
            "lin-open-74": {"id": "lin-open-74", "identifier": "NEW-74",
                            "project": {"id": "proj-1"}, "archivedAt": None,
                            "state": {"type": "started", "name": "In Progress"}},
        }

        def fake_gql(query, variables=None):
            variables = variables or {}
            if "numbers" in variables:
                return {"issues": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [{"id": "lin-other-canceled-74",
                               "identifier": "KO-74", "archivedAt": None,
                               "state": {"type": "canceled",
                                         "name": "Canceled"},
                               "labels": {"nodes": []}}],
                }}
            return {"issue": by_ref.get(variables.get("id"))}

        board = LinearBoard("proj-1", "native:NAT")
        open_pr = PullStatus(merged=False, closed=False)
        with (patch.object(linear_provider, "_gql", fake_gql),
              patch("holophyte.pr.pr_status.pull_status",
                    return_value=open_pr)):
            reconcile._reconcile_mirror(
                self.conn, self.project_id, board, self.project)

        self.assertEqual(self.read(
            f"SELECT status FROM tickets WHERE id = {parked_ticket}"),
            [("blocked_on_operator",)])
        self.assertEqual(self.read(
            f"SELECT phase, outcome FROM runs WHERE id = {parked_run}"),
            [("awaiting_merge_approval", None)])
        row = self.follow_ups_by_id()[ledger_id]
        self.assertEqual((row.state, row.being_fixed_by),
                         ("being_fixed", "KO-74"))

    def test_store_mode_gone_resolves_uuid_before_retiring_or_pausing(self):
        self.project.config_path.write_text(
            '[board]\nmode = "store"\nproject_id = "proj-1"\n'
            'team = "native:NAT"\n')
        self.project._config = None
        finish_run(self.conn, self.run_id, "merged")

        idle_id = self.mirror_ticket("lin-open-81", "OLD-81")
        live_id = self.mirror_ticket("lin-open-82", "OLD-82")
        deleted_id = self.mirror_ticket("lin-deleted-83", "DEL-83")
        store.tickets.transition(self.conn, live_id, "in_flight")
        live_run = store.claim(self.conn, self.project_id, live_id, now=10_000)

        idle_ledger = self.add_follow_up(
            "guardrail", "Renamed idle stays open", settle_as="ledger")
        live_ledger = self.add_follow_up(
            "guardrail", "Renamed live stays running", settle_as="ledger")
        store.follow_ups.link_follow_up(self.conn, idle_ledger, "OLD-81")
        store.follow_ups.link_follow_up(self.conn, live_ledger, "OLD-82")

        by_uuid = {
            "lin-open-81": {"id": "lin-open-81", "identifier": "NEW-81",
                            "project": {"id": "proj-1"}, "archivedAt": None,
                            "state": {"type": "started"}},
            "lin-open-82": {"id": "lin-open-82", "identifier": "NEW-82",
                            "project": {"id": "proj-1"}, "archivedAt": None,
                            "state": {"type": "started"}},
        }

        def fake_gql(query, variables=None):
            variables = variables or {}
            if "numbers" in variables:
                return {"issues": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [],
                }}
            return {"issue": by_uuid.get(variables.get("id"))}

        board = LinearBoard("proj-1", "native:NAT", store_mode=True)
        asked = {}
        with patch.object(linear_provider, "_gql", fake_gql):
            board_sync.observe_board(
                self.project, self.conn, self.project_id, board,
                1_000, io.StringIO(), asked, 10_000)
            board_sync.observe_board(
                self.project, self.conn, self.project_id, board,
                12_000, io.StringIO(), asked, 10_000)

        self.assertEqual(self.read(
            f"SELECT status, goneSince FROM tickets WHERE id = {idle_id}"),
            [("ready", None)])
        self.assertEqual(self.read(
            f"SELECT status, goneSince FROM tickets WHERE id = {live_id}"),
            [("in_flight", None)])
        self.assertEqual(self.read(
            f"SELECT stopRequested FROM runs WHERE id = {live_run}"),
            [(None,)])
        self.assertEqual(self.read(
            f"SELECT status FROM tickets WHERE id = {deleted_id}"),
            [("abandoned",)])
        by_id = self.follow_ups_by_id()
        self.assertEqual((by_id[idle_ledger].state,
                          by_id[idle_ledger].being_fixed_by),
                         ("being_fixed", "OLD-81"))
        self.assertEqual((by_id[live_ledger].state,
                          by_id[live_ledger].being_fixed_by),
                         ("being_fixed", "OLD-82"))

    def test_native_board_reconcile_checks_mirror_by_stored_issue_id(self):
        finish_run(self.conn, self.run_id, "merged")

        open_id = self.mirror_ticket("lin-open-75", "KO-75")
        canceled_same_key = self.mirror_ticket(
            "lin-canceled-75", "KO-75", status="abandoned")
        store.set_board_state(
            self.conn, canceled_same_key, "Canceled", column="canceled")
        canceled_own = self.mirror_ticket("lin-canceled-76", "KO-76")

        keep_open = self.add_follow_up(
            "guardrail", "Native keeps open UUID mirror", settle_as="ledger")
        keep_unmirrored = self.add_follow_up(
            "guardrail", "Native keeps unmirrored UUID", settle_as="ledger")
        drop_canceled = self.add_follow_up(
            "guardrail", "Native unlinks own canceled UUID", settle_as="ledger")
        store.follow_ups.link_follow_up(
            self.conn, keep_open, "KO-75",
            verified_team="native:NAT", ticket_issue_id="lin-open-75")
        store.follow_ups.link_follow_up(
            self.conn, keep_unmirrored, "KO-75",
            verified_team="native:NAT", ticket_issue_id="lin-unmirrored-75")
        store.follow_ups.link_follow_up(
            self.conn, drop_canceled, "KO-76",
            verified_team="native:NAT", ticket_issue_id="lin-canceled-76")
        store.set_board_state(
            self.conn, canceled_own, "Canceled", column="canceled")

        reconcile._reconcile_mirror(
            self.conn, self.project_id, self.board, self.project)
        reconcile._reconcile_linked_cancellations(
            self.conn, self.project_id, self.board, self.project)

        self.assertEqual(self.read(
            f"SELECT status FROM tickets WHERE id = {open_id}"),
            [("ready",)])
        self.assertEqual(self.read(
            f"SELECT status FROM tickets WHERE id = {canceled_own}"),
            [("abandoned",)])
        by_id = self.follow_ups_by_id()
        self.assertEqual((by_id[keep_open].state,
                          by_id[keep_open].being_fixed_by),
                         ("being_fixed", "KO-75"))
        self.assertEqual((by_id[keep_unmirrored].state,
                          by_id[keep_unmirrored].being_fixed_by),
                         ("being_fixed", "KO-75"))
        self.assertEqual((by_id[drop_canceled].state,
                          by_id[drop_canceled].being_fixed_by),
                         ("ledger", None))

    def test_renamed_archived_done_issue_classified_completed_not_canceled(
            self):
        self.project.config_path.write_text(
            '[board]\nproject_id = "proj-1"\nteam = "native:NAT"\n')
        self.project._config = None
        finish_run(self.conn, self.run_id, "merged")

        self.mirror_ticket("lin-done-79", "OLD-79")
        ledger_id = self.add_follow_up(
            "guardrail", "Archived Done rename keeps link", settle_as="ledger")
        store.follow_ups.link_follow_up(
            self.conn, ledger_id, "OLD-79",
            verified_team="native:NAT", ticket_issue_id="lin-done-79")

        done_node = {
            "id": "lin-done-79",
            "identifier": "NEW-79",
            "project": {"id": "proj-1"},
            "archivedAt": "2026-12-01T00:00:00Z",
            "state": {"type": "completed", "name": "Done"},
            "labels": {"nodes": []},
        }

        def fake_gql(query, variables=None):
            variables = variables or {}
            if "numbers" in variables:
                nodes = [done_node] if variables.get("key") == "NEW" else []
                return {"issues": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": nodes,
                }}
            if variables.get("id") == "lin-done-79":
                return {"issue": done_node}
            return {"issue": None}

        board = LinearBoard("proj-1", "native:NAT")
        with patch.object(linear_provider, "_gql", fake_gql):
            self.assertEqual(board.states(["NEW-79"])["NEW-79"]["state"],
                             "completed")
            self.assertEqual(board.issue_state("lin-done-79"), "completed")
            reconcile._reconcile_linked_cancellations(
                self.conn, self.project_id, board, self.project)

        row = self.follow_ups_by_id()[ledger_id]
        self.assertEqual((row.state, row.being_fixed_by),
                         ("being_fixed", "OLD-79"))

    def test_native_merge_gate_checks_run_ticket_identity_despite_canceled_mirror(
            self):
        finish_run(self.conn, self.run_id, "merged")

        open_id = self.mirror_ticket("lin-open-75", "KO-75")
        canceled_same_key = self.mirror_ticket(
            "lin-canceled-75", "KO-75", status="abandoned")
        store.set_board_state(
            self.conn, canceled_same_key, "Canceled", column="canceled")

        ledger_id = self.add_follow_up(
            "guardrail", "Native gate keeps open mirror", settle_as="ledger")
        store.follow_ups.link_follow_up(
            self.conn, ledger_id, "KO-75",
            verified_team="native:NAT", ticket_issue_id="lin-open-75")
        store.tickets.transition(self.conn, open_id, "in_flight")
        open_run = store.claim(self.conn, self.project_id, open_id, now=10_000)

        with patch("holophyte.loop.merge_gate.merge_drift",
                   return_value=((), None)):
            merge_gate._check_contract_at_gate(
                self.conn, open_run, self.board, "KO-75", "lin-open-75",
                "holo/ko-75", "a" * 40)

        self.assertFalse(abort_requested(self.conn, open_run))
        self.assertEqual(self.read(
            f"SELECT outcome FROM runs WHERE id = {open_run}"), [(None,)])
        self.assertEqual(self.read(
            f"SELECT status FROM tickets WHERE id = {open_id}"),
            [("in_flight",)])
        row = self.follow_ups_by_id()[ledger_id]
        self.assertEqual((row.state, row.being_fixed_by),
                         ("being_fixed", "KO-75"))

        store.set_board_state(
            self.conn, open_id, "Canceled", column="canceled")
        with (patch("holophyte.loop.merge_gate.merge_drift",
                    return_value=((), None)),
              self.assertRaises(Aborted)):
            merge_gate._check_contract_at_gate(
                self.conn, open_run, self.board, "KO-75", "lin-open-75",
                "holo/ko-75", "a" * 40)

        self.assertEqual(self.read(
            f"SELECT outcome FROM runs WHERE id = {open_run}"),
            [("abandoned",)])
        self.assertEqual(self.read(
            f"SELECT status FROM tickets WHERE id = {open_id}"),
            [("abandoned",)])
        row = self.follow_ups_by_id()[ledger_id]
        self.assertEqual((row.state, row.being_fixed_by), ("ledger", None))

    def test_parked_cancel_rechecks_replacement_run_and_pr_before_abandoning(
            self):
        self.project.config_path.write_text(
            '[board]\nproject_id = "proj-1"\nteam = "native:NAT"\n')
        self.project._config = None
        finish_run(self.conn, self.run_id, "merged")

        fix_id = self.mirror_ticket("lin-98", "KO-98")
        ledger_id = self.add_follow_up(
            "guardrail", "Replacement run PR beats stale cancel",
            settle_as="ledger")
        store.follow_ups.link_follow_up(
            self.conn, ledger_id, "KO-98",
            verified_team="native:NAT", ticket_issue_id="lin-98")
        store.tickets.transition(self.conn, fix_id, "in_flight")
        run_1 = store.claim(self.conn, self.project_id, fix_id, now=10_000)
        store.set_pull_request(self.conn, run_1, URL, "a" * 40)
        store.tickets.transition(self.conn, fix_id, "blocked_on_operator")
        store.set_question(self.conn, fix_id, "merge?")
        park_run(self.conn, run_1, "awaiting_merge_approval", "merge?")

        replacement_url = "https://github.com/example/repo/pull/99"
        checked_urls = []
        replacement = []

        def fake_pull_status(_target, pull):
            checked_urls.append(pull.url)
            if pull.url == URL:
                store.release(self.conn, run_1, "failed", "replaced")
                store.tickets.walk_ticket(self.conn, fix_id, "ready")
                store.tickets.transition(self.conn, fix_id, "in_flight")
                run_2 = store.claim(
                    self.conn, self.project_id, fix_id, now=12_000)
                store.set_pull_request(
                    self.conn, run_2, replacement_url, "b" * 40)
                store.tickets.transition(
                    self.conn, fix_id, "blocked_on_operator")
                store.set_question(self.conn, fix_id, "merge?")
                park_run(
                    self.conn, run_2, "awaiting_merge_approval", "merge?")
                replacement.append(run_2)
                return PullStatus(merged=False, closed=False)
            return PullStatus(merged=True, closed=True, merge_sha="e" * 40,
                              merged_by="octocat")

        def canceled_gql(query, variables=None):
            variables = variables or {}
            if "numbers" in variables:
                return {"issues": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [{"id": "lin-98", "identifier": "KO-98",
                               "archivedAt": None,
                               "state": {"type": "canceled",
                                         "name": "Canceled"},
                               "labels": {"nodes": []}}],
                }}
            return {"issue": {"id": "lin-98", "identifier": "KO-98",
                              "title": "ticket KO-98", "description": "",
                              "estimate": 20, "archivedAt": None,
                              "project": {"id": "proj-1"},
                              "state": {"type": "canceled",
                                        "name": "Canceled"},
                              "labels": {"nodes": []},
                              "inverseRelations": {"nodes": []}}}

        board = LinearBoard("proj-1", "native:NAT")
        with (patch.object(linear_provider, "_gql", canceled_gql),
              patch("holophyte.pr.pr_status.pull_status",
                    side_effect=fake_pull_status)):
            reconcile._reconcile_mirror(
                self.conn, self.project_id, board, self.project)

        self.assertEqual(checked_urls, [URL, replacement_url])
        self.assertEqual(len(replacement), 1)
        self.assertEqual(self.read(
            f"SELECT outcome, mergeSha FROM runs WHERE id = {replacement[0]}"),
            [("merged", "e" * 40)])
        self.assertEqual(self.read(
            f"SELECT status FROM tickets WHERE id = {fix_id}"),
            [("merged",)])
        row = self.follow_ups_by_id()[ledger_id]
        self.assertEqual((row.state, row.addressed_by, row.being_fixed_by),
                         ("addressed", "KO-98", None))


if __name__ == "__main__":
    unittest.main()
