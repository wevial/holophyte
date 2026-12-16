from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
import time
from contextlib import closing
from datetime import datetime, timezone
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
from holophyte.loop.runs import open_store  # noqa: E402
from tests.phase_fixture import advance_phase, finish_run  # noqa: E402

NATIVE = '[board]\nkind = "native"\nkey = "NAT"\n'
URL = "https://github.com/example/repo/pull/12"
ENQUEUED_AT = "2026-12-16T00:00:00Z"


def iso_utc(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def pull_gql(head_sha, merge_sha, *, merged_by="factory-bot",
             viewer="factory-bot", merged_at="2026-12-16T00:05:00Z",
             queue_events=()):
    return {
        "repository": {"pullRequest": {
            "state": "MERGED", "merged": True, "mergedAt": merged_at,
            "headRefOid": head_sha, "mergeCommit": {"oid": merge_sha},
            "mergedBy": {"login": merged_by}, "isInMergeQueue": False,
            "queueEvents": {"nodes": list(queue_events)},
        }},
        "viewer": {"login": viewer},
        "rateLimit": {"remaining": 4000, "resetAt": "2026-12-16T01:00:00Z"},
    }


def queue_nodes(enqueued_at=ENQUEUED_AT, merged_at="2026-12-16T00:05:00Z", *,
                actor="factory-bot", prior=()):
    return [
        *prior,
        {"__typename": "AddedToMergeQueueEvent", "createdAt": enqueued_at,
         "actor": {"login": actor}, "enqueuer": {"login": actor}},
        {"__typename": "MergedEvent", "createdAt": merged_at,
         "actor": {"login": actor}},
    ]


def replaced_queue_nodes(reason="CHECKS_FAILED", actor="operator"):
    prior = (
        {"__typename": "AddedToMergeQueueEvent", "createdAt": ENQUEUED_AT,
         "actor": {"login": "factory-bot"}},
        {"__typename": "RemovedFromMergeQueueEvent",
         "createdAt": "2026-12-16T00:01:00Z", "reason": reason},
    )
    return queue_nodes("2026-12-16T00:02:00Z", "2026-12-16T00:06:00Z",
                       actor=actor, prior=prior)


def gh_put_result(err=None):
    def run(argv, **_kwargs):
        if "--method" in argv and argv[argv.index("--method") + 1] == "GET":
            return subprocess.CompletedProcess(
                argv, 0, json.dumps({"title": "Fix",
                                     "body": "## Summary\nDone"}), "")
        if err is None:
            raise subprocess.TimeoutExpired(argv, 120)
        return subprocess.CompletedProcess(argv, 1, "", err)
    return run


def linear_shipped_gql(shipped_key):
    node = {"identifier": shipped_key, "archivedAt": None,
            "state": {"name": "Shipped", "type": "completed"},
            "labels": {"nodes": []}}

    def gql(query, variables=None):
        if "issue(id:" in query:
            found = (variables or {}).get("id") == shipped_key
            return {"issue": {"identifier": shipped_key,
                              "project": {"id": "proj-1"}} if found else None}
        asked = set((variables or {}).get("numbers") or ())
        matched = [node] if int(shipped_key.split("-")[1]) in asked else []
        return {"issues": {"nodes": matched, "pageInfo": {
            "hasNextPage": False, "endCursor": None}}}
    return gql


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

    def run_holo(self, *argv, target=None):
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
        self.key = self.file_ticket()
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

    def add_follow_up(self, kind, text, settle_as=None, *, run_id=None):
        self.seq += 1
        row_id = store.follow_ups.record_follow_up(
            self.conn, self.run_id if run_id is None else run_id,
            "f" * 40, kind, True, text,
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

    def _revision(self, key):
        return self.read(
            "SELECT revision FROM tickets"
            f" WHERE linearIdentifier = '{key}'")[0][0]

    def cancel_ticket(self, key, note="not needed"):
        status, out = self._run_cancel(key, self._revision(key), note)
        self.assertEqual(status, 0, out)

    def follow_ups_by_id(self):
        return {row.id: row
                for row in store.follow_ups.follow_ups_since(self.conn, 0)}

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
        return fix_key, ledger_id, late_id, self._revision(fix_key)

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

    def _snap_cancel_state(self):
        return tuple(self.read(sql) for sql in (
            "SELECT id, status, boardColumn, revision FROM tickets",
            "SELECT id, phase, outcome, stopRequested, endedAt FROM runs",
            "SELECT * FROM interventions"))

    def _park_pr_ticket(self, key, sha="a" * 40, *, pr_url=URL):
        ticket = store.read.ticket_by_identifier(self.conn, key)
        store.tickets.transition(self.conn, ticket.id, "in_flight")
        pr_run = store.claim(self.conn, self.project_id, ticket.id)
        advance_phase(self.conn, pr_run, "merge_gate")
        store.park(self.conn, pr_run, "awaiting_merge_approval",
                   "waiting on PR", pr_url=pr_url, candidate_sha=sha)
        store.tickets.transition(self.conn, ticket.id, "blocked_on_operator")
        return pr_run

    def _run_queue_gql_call(self, key, suffix, call_fn, *, pr_url=URL):
        from holophyte.pr import github, merge_queue, pr_status, pullrequest
        pr_run, branch, wt, sha = self._start_pr_run(key, suffix, pr_url=pr_url)
        pull = pr_status.parse_pr_url(pr_url)
        handler = (call_fn if callable(call_fn)
                   else lambda _t, _h, _m, p, *_a, **_k: (
                       call_fn if p == "graphql" else {"node_id": "PR_1"}))
        with patch.object(merge_queue, "merge_queue_required", return_value=True), \
                patch.object(merge_queue, "red_group", return_value=None), \
                patch.object(github, "_call", side_effect=handler), \
                patch("holophyte.pr.pullrequest._pr_seen", return_value=None), \
                patch.object(github, "SLEEP"), \
                patch("sys.stdout", io.StringIO()):
            try:
                landed = pullrequest._merge_pr(
                    self.project, self.conn, pr_run, self.board, key, branch,
                    wt, sha, 0.01, pull)
            except Exception as exc:
                return pr_run, sha, None, exc
        return pr_run, sha, landed, None

    def _run_queue_null_entry(self, key, suffix, *, poll_viewer="factory-bot",
                              actor="factory-bot", oid="5" * 40):
        holder = [None, None]

        def call_fn(_target, _host, _method, path, payload, *_args, **_kw):
            if path != "graphql":
                return {"node_id": "PR_1"}
            if "enqueuePullRequest" in payload["query"]:
                return {"data": {"enqueuePullRequest": {"mergeQueueEntry": None}}}
            [(at,)] = self.read(
                f"SELECT at FROM runEvents WHERE runId = {holder[0]}"
                " AND kind = 'pr_merge_requested'")
            data = self._q_resp(
                merged=True, oid=oid, head_sha=holder[1],
                queue_events=queue_nodes(iso_utc(at), iso_utc(at + 1000),
                                         actor=actor))
            if poll_viewer is not None:
                data["viewer"] = {"login": poll_viewer}
            return {"data": data}

        from holophyte.pr import github, merge_queue, pr_status, pullrequest
        pr_run, branch, wt, sha = self._start_pr_run(key, suffix)
        holder[0], holder[1] = pr_run, sha
        pull = pr_status.parse_pr_url(URL)
        with patch.object(merge_queue, "merge_queue_required", return_value=True), \
                patch.object(merge_queue, "red_group", return_value=None), \
                patch.object(github, "_call", side_effect=call_fn), \
                patch("holophyte.pr.pullrequest._pr_seen", return_value=None), \
                patch.object(github, "SLEEP"), \
                patch("sys.stdout", io.StringIO()):
            try:
                landed = pullrequest._merge_pr(
                    self.project, self.conn, pr_run, self.board, key, branch,
                    wt, sha, 0.01, pull)
            except Exception as exc:
                return pr_run, sha, None, exc
        return pr_run, sha, landed, None

    def _request_at(self, run_id):
        [(at,)] = self.read(
            f"SELECT at FROM runEvents WHERE runId = {run_id}"
            " AND kind = 'pr_merge_requested'")
        return at

    def _has_event(self, run_id, kind):
        return bool(self.read(
            f"SELECT 1 FROM runEvents WHERE runId = {run_id}"
            f" AND kind = '{kind}'"))

    def _reconcile_queue_request(self, run_id, sha, oid, *,
                                 actor="factory-bot", delay_ms=1000):
        at = self._request_at(run_id)
        self._poll_reconcile(pull_gql(
            sha, oid, viewer="factory-bot",
            queue_events=queue_nodes(iso_utc(at), iso_utc(at + delay_ms),
                                     actor=actor)))

    def _run_pr_merge_ordered(self, fix_key, suffix, merge_sha, probe_fn):
        from holophyte.pr import github, merge_queue, pr_status, pullrequest
        pr_run, branch, wt, sha = self._start_pr_run(fix_key, suffix)
        order = []
        real_retire = pullrequest.retire_merged_worktree
        real_record = store.record_merge_landed
        real_heartbeat = store.heartbeat

        def log(tag, fn):
            def wrapped(*args, **kwargs):
                order.append(tag)
                return fn(*args, **kwargs)
            return wrapped

        def retire(*args, **kwargs):
            order.append("retire")
            probe_fn()
            return real_retire(*args, **kwargs)

        with patch.object(merge_queue, "merge_queue_required", return_value=False), \
                patch.object(github, "merge_pull_request",
                             side_effect=log("merge", lambda *a, **k: merge_sha)), \
                patch.object(store, "record_merge_landed",
                             side_effect=log("record_merge_landed", real_record)), \
                patch.object(store, "heartbeat",
                             side_effect=log("heartbeat", real_heartbeat)), \
                patch.object(pullrequest, "retire_merged_worktree",
                             side_effect=retire), \
                patch("sys.stdout", io.StringIO()):
            landed = pullrequest._merge_pr(
                self.project, self.conn, pr_run, self.board, fix_key, branch,
                wt, sha, 60, pr_status.parse_pr_url(URL))
        return landed, order

    def _dispatch_pr_merge_with_settle_probe(self, fix_key, suffix, merge_sha,
                                             settle_probe):
        from holophyte.loop import dispatch
        from holophyte.pr import github, merge_queue, pr_status, pullrequest
        pr_run, branch, wt, sha = self._start_pr_run(fix_key, suffix)
        ticket = store.read.ticket_by_identifier(self.conn, fix_key)
        pull = pr_status.parse_pr_url(URL)
        with patch.object(merge_queue, "merge_queue_required",
                          return_value=False), \
                patch.object(github, "merge_pull_request",
                             return_value=merge_sha), \
                patch.object(store.follow_ups, "settle_linked_follow_ups",
                             side_effect=settle_probe), \
                patch("holophyte.loop.pipeline.run_task",
                      side_effect=lambda *_a, **_k: pullrequest._merge_pr(
                          self.project, self.conn, pr_run, self.board,
                          fix_key, branch, wt, sha, 60, pull)), \
                patch("sys.stdout", io.StringIO()):
            return dispatch._dispatch(
                self.project, self.conn, pr_run, self.board,
                {"id": fix_key}, ticket.id, refresh=False)

    def _fail_direct_pr_request(self, label, suffix):
        key, ledger = self._link_ledger(label)
        run_id, _, _, sha = self._start_pr_run(key, suffix)
        store.record_event(
            self.conn, run_id, "pr_merge_requested", "requested",
            level="detail", payload=json.dumps({
                "pr_url": URL, "sha": sha, "mode": "direct"}))
        at = self._request_at(run_id)
        store.record_ledger(self.conn, run_id, "failure", "failed")
        store.release(self.conn, run_id, "failed", "502")
        return key, ledger, run_id, sha, at

    def _start_pr_run(self, fix_key, suffix, *, pr_url=URL):
        from holophyte.config.project import worktree_path
        self.project.config_path.write_text(
            NATIVE + '[merge]\nmode = "pr"\nrequire_up_to_date = false\n')
        self.project._config = None
        ticket = store.read.ticket_by_identifier(self.conn, fix_key)
        store.tickets.transition(self.conn, ticket.id, "in_flight")
        pr_run = store.claim(self.conn, self.project_id, ticket.id)
        advance_phase(self.conn, pr_run, "merge_gate")
        store.set_pull_request(self.conn, pr_run, pr_url)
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

    def _poll_reconcile(self, gql_data):
        from holophyte.host import reconcile
        from holophyte.pr import pr_status
        with patch.object(pr_status, "graphql", return_value=gql_data), \
                patch("holophyte.babysit.queue_eject.unlabel_ended_run"), \
                patch("sys.stdout", io.StringIO()):
            reconcile._reconcile_pull_requests(
                self.project, self.conn, self.project_id, self.board,
                failed_asked={})

    def _reconcile_pr(self, key, merge_sha, status=None):
        from holophyte.host import reconcile
        from holophyte.pr import pr_status
        [blocked] = [t for t in store.read.blocked_tickets(self.conn)
                     if t.linearIdentifier == key]
        if status is None:
            status = pr_status.PullStatus(
                merged=True, closed=True, merge_sha=merge_sha,
                merged_by="octocat")
        with patch("holophyte.babysit.queue_eject.unlabel_ended_run"), \
                patch("sys.stdout", io.StringIO()):
            reconcile._land_github_merge(
                self.project, self.conn, self.board, blocked,
                pr_status.parse_pr_url(URL), status)

    def _run_sha(self, run_id):
        return self.read(
            f"SELECT candidateSha FROM runs WHERE id = {run_id}")[0][0]

    def _q_resp(self, merged=False, queued=False, oid=None, *, head_sha=None,
                enqueued_at=ENQUEUED_AT, queue_events=None):
        if queue_events is None:
            queue_events = (queue_nodes(enqueued_at) if merged else [])
        return {"repository": {"pullRequest": {
            "state": "MERGED" if merged else "OPEN", "merged": merged,
            "headRefOid": head_sha,
            "mergeCommit": {"oid": oid} if oid else None,
            "isInMergeQueue": queued,
            "mergeQueueEntry": {"enqueuedAt": enqueued_at} if queued else None,
            "queueEvents": {"nodes": list(queue_events)}}}}

    def _merge_queued(self, key, suffix, *, graphql, sleep=None, ticks=None,
                      expect_park=False):
        from holophyte.loop.gates import MergeParked
        from holophyte.pr import github, merge_queue, pr_status, pullrequest
        pr_run, branch, wt, sha = self._start_pr_run(key, suffix)
        pull = pr_status.parse_pr_url(URL)

        def answer(*args, **kwargs):
            resp = graphql(*args, **kwargs)
            pr = resp["repository"]["pullRequest"]
            if pr.get("headRefOid") is None:
                pr["headRefOid"] = sha
            return resp

        with patch.object(merge_queue, "merge_queue_required", return_value=True), \
                patch.object(merge_queue, "enqueue_pull_request",
                             return_value=ENQUEUED_AT), \
                patch.object(merge_queue, "red_group", return_value=None), \
                patch("holophyte.pr.pullrequest._pr_seen", return_value=None), \
                patch.object(github, "graphql", side_effect=answer), \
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

    def _park_timed_out_queue(self, label, suffix):
        key, ledger = self._link_ledger(label)
        ticks = iter([0.0, 9999.0])
        run_id = self._merge_queued(
            key, suffix, graphql=lambda *a, **k: self._q_resp(queued=True),
            ticks=lambda: next(ticks), expect_park=True)
        own = self.add_follow_up("guardrail", f"{label} own", run_id=run_id)
        return key, ledger, run_id, self._run_sha(run_id), own

    def _fail_pr_merge(self, label, suffix, *, queue, rest=None, graphql=None,
                       enqueue=None, pr_url=URL, subprocess_run=None):
        from holophyte.loop.gates import InfraFailure
        from holophyte.pr import github, merge_queue, pr_status, pullrequest
        key, ledger = self._link_ledger(label)
        run_id, branch, wt, sha = self._start_pr_run(key, suffix, pr_url=pr_url)
        own = self.add_follow_up("guardrail", f"{label} own", run_id=run_id)
        pull = pr_status.parse_pr_url(pr_url)
        with patch.object(merge_queue, "merge_queue_required",
                          return_value=queue), \
                patch.object(merge_queue, "enqueue_pull_request",
                             return_value=enqueue) if enqueue else (
                    patch("sys.stdout", io.StringIO())), \
                patch.object(github.shutil, "which", return_value="/usr/bin/gh") \
                if subprocess_run else patch("sys.stdout", io.StringIO()), \
                patch.object(github.subprocess, "run", side_effect=subprocess_run) \
                if subprocess_run else patch("sys.stdout", io.StringIO()), \
                patch.object(github, "rest", side_effect=rest) if callable(
                    rest) else (
                    patch.object(github, "rest", return_value=rest)
                    if rest is not None else patch("sys.stdout", io.StringIO())), \
                patch.object(github, "graphql", side_effect=graphql) if graphql \
                else patch("sys.stdout", io.StringIO()), \
                patch("sys.stdout", io.StringIO()):
            with self.assertRaises(InfraFailure):
                pullrequest._merge_pr(
                    self.project, self.conn, run_id, self.board, key,
                    branch, wt, sha, 0.01, pull)
        store.record_ledger(self.conn, run_id, "failure", "infra failure")
        store.release(self.conn, run_id, "failed", "infra failure")
        return key, ledger, run_id, sha, own

    def _run_pr_merge(self, key, suffix, *, queue=False, rest=None,
                      graphql=None, pr_url=URL, subprocess_run=None):
        from holophyte.pr import github, merge_queue, pr_status, pullrequest
        pr_run, branch, wt, sha = self._start_pr_run(key, suffix, pr_url=pr_url)
        pull = pr_status.parse_pr_url(pr_url)
        with patch.object(merge_queue, "merge_queue_required",
                          return_value=queue), \
                patch.object(github.shutil, "which", return_value="/usr/bin/gh") \
                if subprocess_run else patch("sys.stdout", io.StringIO()), \
                patch.object(github.subprocess, "run", side_effect=subprocess_run) \
                if subprocess_run else patch("sys.stdout", io.StringIO()), \
                patch.object(github, "rest", side_effect=rest) \
                if rest is not None else patch("sys.stdout", io.StringIO()), \
                patch.object(github, "graphql", side_effect=graphql) \
                if graphql is not None else patch("sys.stdout", io.StringIO()), \
                patch("holophyte.pr.pullrequest._pr_seen", return_value=None), \
                patch("sys.stdout", io.StringIO()):
            return pr_run, pullrequest._merge_pr(
                self.project, self.conn, pr_run, self.board, key,
                branch, wt, sha, 60, pull)

    def _babysit_enqueue_refused(self, key, suffix, sha):
        from holophyte.config.project import worktree_path
        from holophyte.loop.gates import InfraFailure, MergeParked
        from holophyte.pr import github, merge_queue, pr_status, pullrequest
        ticket = store.read.ticket_by_identifier(self.conn, key)
        store.babysit(self.conn, ticket.id, "check review comment")
        store.tickets.transition(self.conn, ticket.id, "in_flight")
        run2 = store.claim(self.conn, self.project_id, ticket.id)
        advance_phase(self.conn, run2, "merge_gate")
        store.set_pull_request(self.conn, run2, URL)
        branch = f"task/{key.lower()}-{suffix}"
        wt = worktree_path(self.project, branch)
        pull = pr_status.parse_pr_url(URL)
        refused = InfraFailure(
            "GitHub GraphQL refused: Pull request is already in the merge queue")
        with patch.object(merge_queue, "merge_queue_required", return_value=True), \
                patch.object(github, "rest", return_value={"node_id": "PR_1"}), \
                patch.object(github, "graphql", side_effect=refused), \
                patch("holophyte.pr.pullrequest._pr_seen", return_value=None), \
                patch("sys.stdout", io.StringIO()):
            with self.assertRaises(MergeParked):
                pullrequest._merge_pr(
                    self.project, self.conn, run2, self.board, key,
                    branch, wt, sha, 0.01, pull)
        return run2
