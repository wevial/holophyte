"""A native project's board: the store itself, with no second copy and no Linear."""
from __future__ import annotations

import hashlib
import json
from contextlib import closing
from pathlib import Path

import store
import store.board
import store.tickets
from holophyte.board.provider import GONE, parse_body, refuse_parent
from store.read import claimable, open_readonly

STATE_COLUMNS = {"Todo": "ready", "Backlog": "backlog"}
_COLUMNS = ("id, linearIssueId, linearIdentifier, title, body, timeBoxMs,"
            " priority, labels, url, boardState, boardUpdatedAt, filedAt,"
            " boardColumn, status, revision")


class NativeBoard:

    store_mode = True
    native = True

    def __init__(self, project, key, team):
        self.project = project
        self.key = key
        self.team = team
        self.last_listing = None

    def _write(self):
        from holophyte.loop.runs import open_store
        conn = open_store(self.project)
        project_id = store.tickets.ensure_project(conn, self.team,
                                                  self.project.path)
        return conn, project_id

    def _rows(self, where, params):
        if not Path(self.project.store_path).exists():
            return []
        with closing(open_readonly(self.project.store_path)) as conn:
            return conn.execute(
                f"SELECT {_COLUMNS} FROM tickets WHERE projectId = (SELECT id"
                f" FROM projects WHERE linearTeamId = ?) AND ({where})",
                (self.team, *params)).fetchall()

    def _row(self, issue_id):
        rows = self._rows("linearIssueId = ? OR linearIdentifier = ?",
                          (issue_id, issue_id))
        return rows[0] if rows else None

    def _claimable_ids(self):
        if not Path(self.project.store_path).exists():
            return []
        with closing(open_readonly(self.project.store_path)) as conn:
            row = conn.execute("SELECT id FROM projects WHERE linearTeamId = ?",
                               (self.team,)).fetchone()
            return [] if row is None else [t.id for t in claimable(conn, row[0])]

    def fetch_task(self, issue_id):
        row = self._row(issue_id)
        return None if row is None else _task(row)

    def states(self, identifiers):
        rows = {row[2]: row for row in self._rows(
            "linearIdentifier IN (SELECT value FROM json_each(?))",
            (_json(identifiers),))}
        answer = {}
        for identifier in identifiers:
            row = rows.get(identifier)
            if row is None:
                answer[identifier] = {"state": GONE, "name": None,
                                      "column": None}
                continue
            state_name, column, status = row[9], row[12], row[13]
            if status == "merged":
                answer[identifier] = {"state": "completed", "name": state_name,
                                      "column": None}
            elif column == "canceled":
                answer[identifier] = {"state": "canceled", "name": state_name,
                                      "column": "canceled"}
            else:
                answer[identifier] = {"state": "open", "name": state_name,
                                      "column": column}
        return answer

    def closed_identifiers(self, identifiers):
        return {identifier: state["state"]
                for identifier, state in self.states(identifiers).items()
                if state["state"] in ("completed", "canceled")}

    def ready_issues(self):
        ids = self._claimable_ids()
        rows = {row[0]: row for row in self._rows(
            "id IN (SELECT value FROM json_each(?))", (_json(ids),))}
        return [dict(_task(rows[i]), blocked_by=[]) for i in ids if i in rows]

    def listing(self):
        return self.ready_issues()

    def claim_next(self, skip=(), order="identifier"):
        raise RuntimeError("a native board's queue is the store's: claim from"
                           " the store, not the board")

    # State and lease writes have no second copy to reach; a lease read-back stands.
    def set_state(self, issue_id, state_name):
        pass

    def label_issue(self, issue_id, name):
        pass

    def unlabel_issue(self, issue_id, name):
        pass

    def issue_labels(self, issue_id):
        return []

    def comment(self, task_id, body):
        row = self._row(task_id)
        if row is None:
            raise RuntimeError(f"no ticket {task_id!r} on native board {self.key}")
        digest = hashlib.sha256(body.encode()).hexdigest()
        conn, _ = self._write()
        with closing(conn):
            store.record_note(conn, row[0], "comment", body, f"comment:{digest}")

    def file(self, title, body, estimate, state, priority=None, blockers=(),
             parent=None):
        # The store reads the title, estimate and blockers from the body itself.
        refuse_parent(title, parent)
        if state not in STATE_COLUMNS:
            raise RuntimeError(f"a native board files into Todo or Backlog,"
                               f" not {state!r}")
        conn, project_id = self._write()
        with closing(conn):
            return store.board.file_ticket(
                conn, project_id, self.key, body, column=STATE_COLUMNS[state],
                priority=priority, author="cli")

    def update(self, identifier, title, body, estimate, blockers=(), *,
               revision=None, priority=None, labels=None):
        if revision is None:
            raise RuntimeError(f"updating {identifier} on a native board needs"
                               " --revision, the revision the edit was read at")
        conn, project_id = self._write()
        with closing(conn):
            store.board.edit_ticket(conn, project_id, identifier, body,
                                    revision, author="cli", priority=priority,
                                    labels=labels)
        return [], []

    def move(self, identifier, column, revision, note=None):
        from holophyte.review.freshness import recheck_move, stale_parked
        conn, project_id = self._write()
        with closing(conn):
            parked = column == "ready" and stale_parked(
                conn, project_id, identifier, columns=("ready", "backlog"),
                critic=True)
            if parked:
                return recheck_move(self.project, conn, project_id, self,
                                    parked[0], revision, note)
            return store.board.move_ticket(conn, project_id, identifier,
                                           column, revision, author="cli",
                                           note=note), True, None

    def cancel(self, identifier, revision, note):
        conn, project_id = self._write()
        with closing(conn):
            cleared = check_cancel_queue(
                self.project, conn, project_id, identifier, revision)
            revision = store.board.cancel_ticket(
                conn, project_id, identifier, revision, note, author="cli",
                cleared_queue=cleared)
            row = conn.execute(
                "SELECT r.id FROM tickets t JOIN runs r ON r.id = t.activeRunId"
                " WHERE t.projectId = ? AND t.linearIdentifier = ?"
                " AND r.endedAt IS NULL", (project_id, identifier)).fetchone()
            closed = conn.execute(
                "SELECT r.id, r.prUrl FROM tickets t"
                " JOIN runs r ON r.id = t.lastRunId"
                " JOIN interventions i ON i.runId = r.id"
                " WHERE t.projectId = ? AND t.linearIdentifier = ?"
                " AND i.action = 'close_out' AND i.\"trigger\" = 'board_cancelled'",
                (project_id, identifier)).fetchone()
            rewired = _rewired(conn, project_id, identifier)
        return revision, None if row is None else row[0], closed, rewired

    def stored_body(self, identifier):
        row = self._row(identifier)
        if row is None:
            raise RuntimeError(f"no ticket {identifier!r} on native board {self.key}")
        return row[4]


def _queued_pr_event(conn, project_id, identifier, expected_revision):
    ticket = conn.execute(
        "SELECT id, revision, boardColumn, status FROM tickets"
        " WHERE projectId = ? AND linearIdentifier = ?",
        (project_id, identifier)).fetchone()
    if (ticket is None or ticket[1] != expected_revision
            or ticket[2] == "canceled"
            or ticket[3] in ("merged", "abandoned")):
        return None
    ticket_id = ticket[0]
    blocked = conn.execute(
        "SELECT 1 FROM tickets t"
        " JOIN runs r ON r.id IN (t.activeRunId, t.lastRunId)"
        " WHERE t.id = ? AND r.endedAt IS NULL"
        " AND ((r.phase = 'blocked_on_operator'"
        "       AND r.parkKind IS NOT 'contradiction')"
        "      OR r.mergeSha IS NOT NULL"
        "      OR r.phase = 'merging')",
        (ticket_id,)).fetchone()
    if blocked is not None:
        return None
    row = conn.execute(
        "SELECT e.id, e.kind, e.payload, r.prUrl FROM runEvents e"
        " JOIN runs r ON r.id = e.runId"
        " WHERE r.ticketId = ?"
        " AND e.kind IN ('merge_queue_enqueued', 'merge_queue_left')"
        " AND COALESCE(r.outcome, '') != 'merged'"
        " ORDER BY e.id DESC LIMIT 1",
        (ticket_id,)).fetchone()
    if row is None or row[1] != "merge_queue_enqueued":
        return None
    return row[0], _queued_pr_url(row[2], row[3])


def _queued_pr_url(payload, fallback):
    if payload:
        try:
            data = json.loads(payload)
            if isinstance(data, dict) and data.get("pr_url"):
                return data["pr_url"]
        except ValueError:
            pass
    return fallback


def check_cancel_queue(project, conn, project_id, identifier,
                       expected_revision):
    queued = _queued_pr_event(conn, project_id, identifier, expected_revision)
    if queued is None:
        return None
    event_id, pr_url = queued
    from holophyte.pr import pr_status
    pull = pr_status.parse_pr_url(pr_url)
    if pull is None:
        return None
    try:
        status = pr_status.pull_status(project, pull)
    except Exception:
        return None
    if status.merged:
        raise store.board.FilingRefused([
            f"{identifier}'s pull request {pull.url} already merged on GitHub"
            " and cannot be canceled; nothing changed"])
    if status.closed or status.in_merge_queue is False:
        why = ("closed unmerged" if status.closed
               else "no longer in the merge queue")
        return event_id, pull.url, why
    return None


def _rewired(conn, project_id, identifier):
    names = dict(conn.execute("SELECT linearIssueId, linearIdentifier"
                              " FROM tickets WHERE projectId = ?",
                              (project_id,)))
    return [(dependent, [names.get(dep, dep) for dep in json.loads(depends)])
            for dependent, depends in conn.execute(
                "SELECT t.linearIdentifier, t.dependsOn FROM ticketNotes n"
                " JOIN tickets t ON t.id = n.ticketId WHERE t.projectId = ?"
                " AND n.kind = 'rewire' AND n.dedupKey = ? ORDER BY t.id",
                (project_id, f"rewire:{identifier}"))]


def _json(values):
    return json.dumps(list(values))


def _task(row):
    (_, issue_id, identifier, title, body, time_box_ms, priority, labels, url,
     state_name, updated_at, filed_at, column, status, revision) = row
    task = parse_body(identifier, body)
    task.update(issue_id=issue_id, title=title, priority=priority,
                labels=json.loads(labels), url=url, board_state=state_name,
                updatedAt=updated_at, filed_at=filed_at,
                column=None if status == "merged" else column,
                store_revision=revision)  # so its mirror never reverts a later edit
    if time_box_ms is not None:
        task["budget_min"] = time_box_ms // 60000
    return task
