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
from test_follow_ups import NATIVE, _FollowUpCliCase, events  # noqa: E402

import holophyte.host.supervisor as supervisor  # noqa: E402
import holophyte.loop.follow_ups as loop_follow_ups  # noqa: E402
import store  # noqa: E402
import store.follow_ups  # noqa: E402
import store.tickets  # noqa: E402
from holophyte.config.config_tables import board_config  # noqa: E402
from holophyte.loop.follow_ups import settle  # noqa: E402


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

    def test_unmirrored_verified_issue_ignores_stale_merged_mirror_with_same_key(self):
        self.mirror_ticket("lin-stale-merged", "KO-57", status="merged")
        ledger_id = self.add_follow_up("guardrail", "Unmirrored verified open",
                                       settle_as="ledger")

        store.follow_ups.link_follow_up(
            self.conn, ledger_id, "KO-57",
            verified_team="native:NAT", ticket_issue_id="lin-real-open")

        row = self.follow_ups_by_id()[ledger_id]
        self.assertEqual((row.state, row.being_fixed_by),
                         ("being_fixed", "KO-57"))
        [ev] = [e for e in events(self.conn, self.run_id, "follow_up_linked")
                if e["id"] == ledger_id]
        self.assertEqual(ev["issue_id"], "lin-real-open")
        self.assertNotIn("stale_key", ev)


if __name__ == "__main__":
    unittest.main()
