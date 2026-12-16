from __future__ import annotations

import io
import json
import os
import sys
import threading
import time
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_agent import FakeAgent, no_agent_processes  # noqa: E402
from loop_fixture import VALID_BODY, LoopFixture  # noqa: E402

import holophyte.cli.entry  # noqa: E402
import holophyte.cli.operator  # noqa: E402
import holophyte.loop.adjudicate  # noqa: E402
import holophyte.loop.implement  # noqa: E402
import holophyte.loop.review_round  # noqa: E402
import store  # noqa: E402
import store.board  # noqa: E402
import store.follow_ups  # noqa: E402
import store.tickets  # noqa: E402
from holophyte.board.provider import LinearBoard, board_for  # noqa: E402
from holophyte.holo import cli as holo_cli  # noqa: E402
from holophyte.loop import dispatch  # noqa: E402
from holophyte.loop.runs import open_store  # noqa: E402
from tests.phase_fixture import advance_phase, finish_run  # noqa: E402

NATIVE = '[board]\nkind = "native"\nkey = "NAT"\n'
URL = "https://github.com/example/repo/pull/12"


def events(conn, run_id, kind):
    return [json.loads(payload) for (payload,) in conn.execute(
        "SELECT payload FROM runEvents WHERE runId = ? AND kind = ?"
        " ORDER BY seq", (run_id, kind))]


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


def event_at_under_lock(store_path, conn, kind, row_id, fn, args):
    locker = store.open(str(store_path))
    try:
        locker.execute("BEGIN IMMEDIATE")
        started, called, err = threading.Event(), [], []

        def run_action():
            called.append(int(time.time() * 1000))
            started.set()
            try:
                fn(conn, *args)
            except BaseException as exc:
                err.append(exc)

        worker = threading.Thread(target=run_action)
        worker.start()
        assert started.wait(5)
        time.sleep(0.15)
        released = int(time.time() * 1000)
        locker.commit()
        worker.join(5)
        assert not err, err
        [(at,)] = conn.execute(
            "SELECT at FROM runEvents WHERE kind = ?"
            " AND json_extract(payload, '$.id') = ? ORDER BY id DESC LIMIT 1",
            (kind, row_id)).fetchall()
        return called[0], at, released
    finally:
        locker.close()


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

    def _seed_legacy_store(self):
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
        return legacy_target, legacy_dir, legacy_db, conn, fix_key, ledger_id, filed_id

    def _run_holo_project(self, *argv, target=None):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "stdout", out), patch.object(sys, "stderr", err):
            try:
                code = holo_cli.main(
                    [*argv, "-p", str(self.target if target is None else target)])
            except SystemExit as stop:
                code = stop.code if isinstance(stop.code, int) else 1
        return code, out.getvalue(), err.getvalue()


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


class FollowUpCliCase(NativeProject):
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

    def _run_cancel(self, key, rev, note):
        out = io.StringIO()
        with patch.object(sys, "stdout", out):
            status = holophyte.cli.entry.cli(
                [str(self.target), "--cancel", key,
                 "--revision", str(rev), "--note", note])
        return status, out.getvalue()

    def cancel_ticket(self, key, note="not needed"):
        (rev,) = self.read(
            "SELECT revision FROM tickets"
            f" WHERE linearIdentifier = '{key}'")[0]
        status, out = self._run_cancel(key, rev, note)
        self.assertEqual(status, 0, out)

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

    def _link_ledger(self, label):
        fix_key = self.file_ticket()
        ledger_id = self.add_follow_up("guardrail", label, settle_as="ledger")
        code, _, err = self.run_holo(
            "finding", "link", str(ledger_id), fix_key)
        self.assertEqual(code, 0, err)
        return fix_key, ledger_id

    def _linked_pair(self, label):
        fix_key, ledger_id = self._link_ledger(label)
        late_id = self.add_follow_up("guardrail", f"Late {label}",
                                     settle_as="ledger")
        (rev,) = self.read(
            "SELECT revision FROM tickets"
            f" WHERE linearIdentifier = '{fix_key}'")[0]
        return fix_key, ledger_id, late_id, rev

    def _assert_state(self, row_id, state, *, addressed_by=None,
                      being_fixed_by=None):
        row = self.follow_ups_by_id()[row_id]
        self.assertEqual((row.state, row.addressed_by, row.being_fixed_by),
                         (state, addressed_by, being_fixed_by))

    def _assert_settled_pair(self, ledger_id, late_id, fix_key):
        self._assert_state(ledger_id, "addressed", addressed_by=fix_key)
        self._assert_state(late_id, "ledger")

    def _probe_cancel_and_link(self, fix_key, rev, late_id, note):
        return self._run_cancel(fix_key, rev, note), self.run_holo(
            "finding", "link", str(late_id), fix_key)

    def _assert_probe_refused(self, cancel, link, cancel_word, link_word):
        self.assertEqual(cancel[0], 1, cancel[1])
        self.assertIn(cancel_word, cancel[1])
        self.assertNotEqual(link[0], 0)
        self.assertIn(link_word, link[2])

    def _ticket_run(self, key, cols):
        [row] = self.read(
            f"SELECT {cols} FROM runs r JOIN tickets t"
            f" ON t.id = r.ticketId WHERE t.linearIdentifier = '{key}'")
        return row

    def _start_pr_run(self, fix_key, suffix):
        from holophyte.config.project import worktree_path
        self.project.config_path.write_text(
            NATIVE + '[merge]\nmode = "pr"\nrequire_up_to_date = false\n')
        self.project._config = None
        ticket = store.read.ticket_by_identifier(self.conn, fix_key)
        store.tickets.transition(self.conn, ticket.id, "in_flight")
        pr_run = store.claim(self.conn, self.project_id, ticket.id)
        advance_phase(self.conn, pr_run, "merge_gate")
        store.set_pull_request(self.conn, pr_run, URL)
        branch = f"task/{fix_key.lower()}-{suffix}"
        wt = worktree_path(self.project, branch)
        wt.parent.mkdir(parents=True, exist_ok=True)
        self.git("worktree", "add", "-qb", branch, str(wt), "main")
        (wt / "pr.txt").write_text("ok\n")
        self.git("add", "pr.txt", cwd=wt)
        self.git("commit", "-qm", "pr change", cwd=wt)
        return pr_run, branch, wt, self.git("rev-parse", "HEAD", cwd=wt).strip()

    def _finish_origin(self):
        origin = store.read.ticket_by_identifier(self.conn, self.key)
        finish_run(self.conn, self.run_id, "merged")
        store.tickets.transition(self.conn, origin.id, "in_flight")
        store.tickets.transition(self.conn, origin.id, "merged")

    def _reconcile_pr(self, key, merge_sha):
        from holophyte.host import reconcile
        from holophyte.pr import pr_status
        [blocked] = [t for t in store.read.blocked_tickets(self.conn)
                     if t.linearIdentifier == key]
        status = pr_status.PullStatus(
            merged=True, closed=True, merge_sha=merge_sha, merged_by="octocat")
        with patch("holophyte.babysit.queue_eject.unlabel_ended_run"), \
                patch("sys.stdout", io.StringIO()):
            reconcile._land_github_merge(
                self.project, self.conn, self.board, blocked,
                pr_status.parse_pr_url(URL), status)

    def _reconcile_pulls(self, status):
        from holophyte.host import reconcile
        from holophyte.pr import pr_status
        with patch.object(pr_status, "pull_status", return_value=status), \
                patch("holophyte.babysit.queue_eject.unlabel_ended_run"), \
                patch("sys.stdout", io.StringIO()):
            reconcile._reconcile_pull_requests(
                self.project, self.conn, self.project_id, self.board,
                failed_asked={})

    def _q_resp(self, merged=False, queued=False, oid=None):
        return {"repository": {"pullRequest": {
            "state": "MERGED" if merged else "OPEN", "merged": merged,
            "mergeCommit": {"oid": oid} if oid else None,
            "isInMergeQueue": queued}}}

    def _merge_queued(self, key, suffix, *, graphql, sleep=None, ticks=None,
                      expect_park=False):
        from holophyte.loop.gates import MergeParked
        from holophyte.pr import github, merge_queue, pr_status, pullrequest
        pr_run, branch, wt, sha = self._start_pr_run(key, suffix)
        pull = pr_status.parse_pr_url(URL)
        with patch.object(merge_queue, "merge_queue_required", return_value=True), \
                patch.object(merge_queue, "enqueue_pull_request",
                             return_value="2026-12-16T00:00:00Z"), \
                patch.object(merge_queue, "red_group", return_value=None), \
                patch("holophyte.pr.pullrequest._pr_seen", return_value=None), \
                patch.object(github, "graphql", side_effect=graphql), \
                patch("sys.stdout", io.StringIO()):
            ctx = (patch.object(github, "SLEEP", side_effect=sleep)
                   if sleep else patch.object(
                       merge_queue, "monotonic", side_effect=ticks)
                   if ticks else patch.object(github, "SLEEP"))
            with ctx:
                if expect_park:
                    with self.assertRaises(MergeParked):
                        pullrequest._merge_pr(
                            self.project, self.conn, pr_run, self.board, key,
                            branch, wt, sha, 0.01, pull)
                    return pr_run
                return pullrequest._merge_pr(
                    self.project, self.conn, pr_run, self.board, key, branch,
                    wt, sha, 0.01, pull)

    def _fail_pr_merge_on_502(self, key, suffix, *, queued=False,
                              fail_enqueue=False):
        from holophyte.loop.gates import InfraFailure
        from holophyte.pr import github, merge_queue, pr_status, pullrequest
        pr_run, branch, wt, sha = self._start_pr_run(key, suffix)
        ticket = store.read.ticket_by_identifier(self.conn, key)
        pull = pr_status.parse_pr_url(URL)

        def run_502(*_a, **_k):
            return pullrequest._merge_pr(
                self.project, self.conn, pr_run, self.board, key, branch, wt,
                sha, 0.01, pull)

        enqueue_patch = (
            patch.object(merge_queue, "enqueue_pull_request",
                         side_effect=InfraFailure("GitHub 502"))
            if fail_enqueue else
            patch.object(merge_queue, "enqueue_pull_request",
                         return_value="2026-12-16T00:00:00Z"))
        with patch.object(merge_queue, "merge_queue_required",
                          return_value=queued), \
                enqueue_patch, \
                patch.object(github, "merge_pull_request",
                             side_effect=InfraFailure("GitHub 502")), \
                patch.object(github, "graphql",
                             side_effect=InfraFailure("GitHub 502")), \
                patch("holophyte.loop.pipeline.run_task", side_effect=run_502), \
                patch("sys.stdout", io.StringIO()):
            dispatch._dispatch(self.project, self.conn, pr_run, self.board,
                               {"id": key}, ticket.id, refresh=False)

    def _fail_queued_on_502(self, key, suffix):
        self._fail_pr_merge_on_502(key, suffix, queued=True)
