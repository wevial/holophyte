"""store.board: filing, editing, moving and canceling a native board's tickets."""
from __future__ import annotations

import json
import re
import time

from holophyte.revert.checks import FILED_NOTE
from holophyte.tickets import ticket_criteria, ticket_template
from holophyte.tickets.ticket_depends import rewrite_depends

from . import RevisionMoved, record_event
from .follow_ups import _active_factory_merges, unlink_ticket_follow_ups
from .notes import record_note
from .operate import abort, record_intervention, release
from .revisions import record_board_fields
from .schema import _transaction
from .stories import (
    _inherited_edges,
    _rewire_approved_edge,
    abandon_story,
    story,
)
from .tickets import mirror_ticket, reopen_merged, transition, walk_ticket
from .writes import set_board_state

_BOARD_STATES = {"backlog": "Backlog", "ready": "Ready", "canceled": "Canceled"}


class FilingRefused(ValueError):
    """A ticket was not filed or edited, and nothing was written."""

    def __init__(self, problems):
        self.problems = list(problems)
        super().__init__(self.problems[0])


def ticket_problems(text, repo):
    return _ticket_judgement(text, repo)[0]


def _ticket_findings(text, repo):
    ticket = ticket_template.parse(text)
    problems = ticket_template.validate(ticket, repo=repo)
    problems += ticket_criteria.witness_problems(ticket)
    if repo:
        # Deferred: holophyte imports this module.
        from holophyte.config.project import Project
        from holophyte.isolation.launcher import container_docker_problems
        from holophyte.loop.implementer_profile import filing_problems
        from holophyte.pr import mockup
        from holophyte.pr.pr_media import project_problems
        project = Project.locate(repo, adopt=False)
        problems += project_problems(project, ticket)
        problems += mockup.filing_problems(project, ticket)
        problems += container_docker_problems(project, ticket)
        problems += filing_problems(project, ticket)
    return problems


def _ticket_judgement(text, repo):
    from holophyte.leak_guard import ticket_problems as private_problems
    from holophyte.redact import redact_values

    findings = _ticket_findings(text, repo)
    problems = ticket_template.filing_refusals(findings)
    advisories = [finding.removeprefix(ticket_template.ADVISORY_PREFIX)
                  for finding in findings if finding not in problems]
    if repo:
        problems = private_problems(repo, text, problems)
    return problems, [redact_values(advisory) for advisory in advisories]


def check_ticket(conn, project_id, text, identifier=None, column="ready"):
    from holophyte.redact import redact_values

    problems, advisories = _ticket_judgement(text, _repo_path(conn, project_id))
    self_id = None
    if identifier is not None:
        row = conn.execute(
            "SELECT id, boardColumn FROM tickets WHERE projectId = ?"
            " AND linearIdentifier = ?", (project_id, identifier)).fetchone()
        if row is not None:
            self_id, column = row
    unknown = []
    try:
        _dependencies(conn, project_id, text, self_id)
    except FilingRefused as refused:
        unknown = [redact_values(problem) for problem in refused.problems]
    return {"problems": problems + unknown, "advisories": advisories,
            "blocks": bool(unknown) or _blocks_filing(problems, column)}


def _blocks_filing(problems, column):
    from holophyte.leak_guard import PrivateProblem
    return bool(problems) and (column != "backlog" or any(
        isinstance(problem, PrivateProblem) for problem in problems))


def file_ticket(conn, project_id, key, text, column="ready", priority=None,
                author="cli", now=None):
    """File `text` as the next `KEY-n`; a refused filing uses no number."""
    if now is None:
        now = int(time.time() * 1000)
    problems = ticket_problems(text, _repo_path(conn, project_id))
    if _blocks_filing(problems, column):
        raise FilingRefused(problems)
    with _transaction(conn):
        depends, waiting = _dependencies(conn, project_id, text)
        conn.execute("UPDATE projects SET ticketSeq = ticketSeq + 1"
                     " WHERE id = ?", (project_id,))
        (seq,) = conn.execute("SELECT ticketSeq FROM projects WHERE id = ?",
                              (project_id,)).fetchone()
        identifier = f"{key}-{seq}"
        if conn.execute("SELECT 1 FROM tickets WHERE linearIssueId = ?",
                        (identifier,)).fetchone():
            raise FilingRefused([f"ticket {identifier} already exists"])
        ticket_id = _write(
            conn, project_id, identifier, identifier, text, not problems,
            author, now, depends_on=depends, priority=priority,
            board_column=column, filed_at=now)
        _park(conn, ticket_id, waiting)
    return identifier


def edit_ticket(conn, project_id, identifier, text, expected_revision,
                author="cli", priority=None, labels=None, now=None):
    if now is None:
        now = int(time.time() * 1000)
    problems = ticket_problems(text, _repo_path(conn, project_id))
    with _transaction(conn):
        row = conn.execute(
            "SELECT id, linearIssueId, revision, boardColumn, url, boardState,"
            " affinity FROM tickets WHERE projectId = ? AND linearIdentifier = ?",
            (project_id, identifier)).fetchone()
        if row is None:
            raise FilingRefused([f"no ticket {identifier} in this project"])
        ticket_id, issue_id, revision, column, url, state, affinity = row
        if revision != expected_revision:
            raise RevisionMoved(identifier, expected_revision, revision)
        if _blocks_filing(problems, column):
            raise FilingRefused(problems)
        depends, waiting = _dependencies(conn, project_id, text, ticket_id)
        _write(conn, project_id, issue_id, identifier, text, not problems,
               author, now, depends_on=depends, priority=priority,
               labels=labels, url=url, board_state=state, affinity=affinity,
               expected_revision=expected_revision)
        _park(conn, ticket_id, waiting)
        (revision,) = conn.execute("SELECT revision FROM tickets WHERE id = ?",
                                   (ticket_id,)).fetchone()
    return revision


def move_ticket(conn, project_id, identifier, column, expected_revision,
                author="cli", note=None, now=None, reverted_by=None):
    """A live run on a ticket moved to Backlog continues."""
    if column not in ("ready", "backlog"):
        raise ValueError(f"a ticket moves to ready or backlog, not {column!r}")
    reverted = reverted_by is not None
    if reverted and column != "backlog":
        raise ValueError("a reverted ticket returns to backlog")
    if now is None:
        now = int(time.time() * 1000)
    repo = _repo_path(conn, project_id)
    with _transaction(conn):
        ticket_id, status, _run, text = _open_ticket(
            conn, project_id, identifier, expected_revision, closed=reverted)
        if reverted:
            reopen_merged(conn, ticket_id)
        (current,) = conn.execute("SELECT boardColumn FROM tickets"
                                  " WHERE id = ?", (ticket_id,)).fetchone()
        if current == column and not reverted:
            raise FilingRefused([f"{identifier} is already in {column} at"
                                 f" status {status}; nothing changed"])
        if column == "ready":
            problems = ticket_problems(text, repo)
            if problems:
                raise FilingRefused(problems)
        return _record_column(conn, ticket_id, column, "move",
                              note or f"Moved to {_BOARD_STATES[column]}.",
                              author, now,
                              reverted and f"reverted:{reverted_by}")


REVERTS = re.compile(r"Reverts: (\S+) at ([0-9a-f]{7,64})")
WHY = re.compile(r"(?:\*\*Why:\s*\*\*|Why:)\s*(.+)")
FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
TICKS = re.compile(r"`+")
INLINE_OPENER = re.compile(r"`+|<!--")
COMMENT_BLOCK = re.compile(r" {0,3}<!--")
HEADING = re.compile(r" {0,3}#{1,6}(?:[ \t]|$)")
RULE = re.compile(r" {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*")
SETEXT = re.compile(r" {0,3}(?:=+|-+)[ \t]*")


def reopen_reverted(conn, run_id, native=True):
    now = int(time.time() * 1000)
    with _transaction(conn):
        row = conn.execute(
            "SELECT r.outcome, r.mergeSha, t.projectId, t.linearIdentifier,"
            " COALESCE((SELECT v.body FROM ticketRevisions v WHERE"
            " v.ticketId = r.ticketId AND v.revision = r.revision), t.body)"
            " FROM runs r JOIN tickets t ON t.id = r.ticketId"
            " WHERE r.id = ?", (run_id,)).fetchone()
        if row is None or row[0] != "merged":
            return None
        _, merge_sha, project_id, revert_key, text = row
        sections = ticket_template.parse(text).sections
        named = next(filter(None, map(
            REVERTS.fullmatch, _live(sections.get("Summary", "")))), None)
        if named is None:
            return None
        key, sha = named.groups()
        original = conn.execute(
            "SELECT t.revision, r.id FROM tickets t"
            " JOIN runs r ON r.ticketId = t.id"
            " WHERE t.projectId = ? AND t.linearIdentifier = ?"
            " AND t.status = 'merged' AND r.outcome = 'merged'"
            " AND r.mergeSha <> ''"
            " AND (substr(?, 1, length(r.mergeSha)) = r.mergeSha"
            "      OR substr(r.mergeSha, 1, length(?)) = ?)"
            " ORDER BY r.id DESC LIMIT 1",
            (project_id, key, sha, sha, sha)).fetchone()
        if original is None:
            return None
        revision, merged_run = original
        reason = (_filed_reason(conn, merged_run, revert_key)
                  or _written_reason(key, sections))
        why = f": {reason}" if reason else ""
        note = f"Reverted by {revert_key}{why or '.'}"
        if not native:
            return key, note
        record_event(conn, merged_run, "reverted",
                     f"reverted by {revert_key} (merge sha:"
                     f" {merge_sha or 'null'}){why}", now=now)
    move_ticket(conn, project_id, key, "backlog", revision, author="factory",
                note=note, now=now, reverted_by=run_id)
    return key, note


def _live(text):
    live, paragraph = [], []
    for line in _blocks(text) + [""]:
        indent = len(line.expandtabs(4)) - len(line.lstrip(" \t"))
        underline = paragraph and SETEXT.fullmatch(line)
        if line.strip() and (paragraph or indent <= 3) and not underline \
                and not HEADING.match(line) and not RULE.fullmatch(line):
            paragraph.append(line)
            continue
        if not underline:
            live += _prose(paragraph)
        paragraph = []
    return live


def _blocks(text):
    fence, comment, kept = None, False, []
    for line in text.splitlines():
        opened = FENCE.fullmatch(line)
        if comment:
            comment = "-->" not in line
        elif fence is not None:
            if opened and opened[1][0] == fence[0] \
                    and len(opened[1]) >= len(fence) and not opened[2].strip():
                fence = None
        elif opened and not (opened[1][0] == "`" and "`" in opened[2]):
            fence = opened[1]
        elif COMMENT_BLOCK.match(line):
            comment = "-->" not in line[line.index("<!--") + 4:]
        else:
            kept.append(line)
            continue
        kept.append("")
    return kept


def _prose(lines):
    joined = "\n".join(lines)
    code, comments = _inline_spans(joined)
    live, at = [], 0
    for line in lines:
        start = at + len(line) - len(line.lstrip(" \t"))
        if not any(a <= start < b for a, b in code):
            live.append("".join(
                char for i, char in enumerate(line, at)
                if not any(a <= i < b for a, b in comments)).strip())
        at += len(line) + 1
    return live


def _inline_spans(joined):
    code, comments, at = [], [], 0
    while opener := INLINE_OPENER.search(joined, at):
        before = joined[:opener.start()]
        escaped = (len(before) - len(before.rstrip("\\"))) % 2
        if opener[0] == "<!--":
            close = joined.find("-->", opener.end())
            if escaped or close < 0:
                at = opener.end()
                continue
            comments.append((opener.start(), close + 3))
            at = close + 3
            continue
        ticks = len(opener[0]) - escaped
        close = next((run for run in TICKS.finditer(joined, opener.end())
                      if len(run[0]) == ticks), None)
        if not ticks or close is None:
            at = opener.end()
            continue
        code.append((opener.start() + escaped, close.end()))
        at = close.end()
    return code, comments


def _filed_reason(conn, merged_run, revert_key):
    for (filed,) in conn.execute(
            "SELECT note FROM interventions WHERE runId = ?"
            " AND \"action\" = 'revert' ORDER BY id DESC", (merged_run,)):
        named = FILED_NOTE.match(filed or "")
        if named and named[1] == revert_key:
            return filed[named.end():]
    return None


def _written_reason(key, sections):
    undo = re.compile(rf"Undo {re.escape(key)}'s merge: (.+)")
    for section, pattern in (("Summary", undo), ("What / Why / How", WHY)):
        for line in _live(sections.get(section, "")):
            if written := pattern.fullmatch(line):
                return written[1]
    return None


def cancel_ticket(conn, project_id, identifier, expected_revision, note,
                  author="cli", now=None, *, cleared_queue=None):
    """Cancel as a board does; a parked run with no merge ends abandoned."""
    if now is None:
        now = int(time.time() * 1000)
    with _transaction(conn):
        ticket_id, status, run_id, _text = _open_ticket(
            conn, project_id, identifier, expected_revision)
        _refuse_merged_park(conn, ticket_id, identifier, now=now,
                            cleared_queue=cleared_queue)
        revision = _record_column(conn, ticket_id, "canceled", "cancel", note,
                                  author, now)
        _rewire_dependents(conn, project_id, ticket_id, identifier, author, now)
        unlink_ticket_follow_ups(conn, project_id, identifier, now=now,
                                 ticket_id=ticket_id)
        if run_id is not None:
            abort(conn, run_id, note, source="human", now=now,
                  trigger="board_cancelled")
        elif _close_parked_run(conn, ticket_id, identifier, now):
            walk_ticket(conn, ticket_id, "abandoned")
        elif status != "blocked_on_operator" \
                or not _parked_on_pull_request(conn, ticket_id):
            walk_ticket(conn, ticket_id, "abandoned")
        found = story(conn, ticket_id)
        if found is not None and found.ticketId == ticket_id:
            abandon_story(conn, ticket_id, note, author, now=now)
    return revision


def resolve_dependencies(conn, project_id):
    """A wait with no dependencies, or a draft's, stays blocked."""
    with _transaction(conn):
        rows = conn.execute(
            "SELECT id, linearIdentifier, linearIssueId, status, dependsOn,"
            " acceptanceCriteria, verificationCommands"
            " FROM tickets WHERE projectId = ? ORDER BY id",
            (project_id,)).fetchall()
        status_of = {row[2]: row[3] for row in rows}
        resolved = []
        for (ticket_id, identifier, _, status, depends, criteria,
             commands) in rows:
            if status != "blocked_on_deps":
                continue
            depends = json.loads(depends)
            if (depends and json.loads(criteria) and json.loads(commands)
                    and all(status_of.get(dep) == "merged"
                            for dep in depends)):
                transition(conn, ticket_id, "ready")
                resolved.append(identifier)
    return resolved


def _rewire_dependents(conn, project_id, canceled_id, canceled, author, now):
    (issue_id, inherited) = conn.execute(
        "SELECT linearIssueId, dependsOn FROM tickets WHERE id = ?",
        (canceled_id,)).fetchone()
    inherited = json.loads(inherited)
    rows = conn.execute(
        "SELECT id, linearIssueId, linearIdentifier, status, dependsOn,"
        " boardColumn FROM tickets WHERE projectId = ? ORDER BY id",
        (project_id,)).fetchall()
    names = {row[1]: row[2] for row in rows}
    status_of = {row[1]: row[3] for row in rows}
    for ticket_id, _, _, status, depends, column in rows:
        depends = json.loads(depends)
        if (issue_id not in depends or status in ("merged", "abandoned")
                or column == "canceled"):
            continue
        rewired = _inherited_edges(depends, issue_id, inherited)
        named = [names.get(dep, dep) for dep in rewired]
        _rewrite_dependencies(conn, project_id, ticket_id, rewired, named,
                              author, now)
        record_note(conn, ticket_id, "rewire",
                    f"{canceled} was canceled: Depends on {canceled} is now"
                    f" {', '.join(named) or 'none'}", f"rewire:{canceled}",
                    author=author, now=now)
        _ready_if_met(conn, ticket_id, rewired, status_of)
        _rewire_approved_edge(conn, ticket_id, issue_id, inherited)


def _rewrite_dependencies(conn, project_id, ticket_id, rewired, named, author,
                          now):
    (issue_id, identifier, text, criteria, url, state, affinity,
     revision) = conn.execute(
        "SELECT linearIssueId, linearIdentifier, body, acceptanceCriteria,"
        " url, boardState, affinity, revision FROM tickets WHERE id = ?",
        (ticket_id,)).fetchone()
    text = rewrite_depends(text or "", lambda _deps: named)
    _write(conn, project_id, issue_id, identifier, text,
           bool(json.loads(criteria)), author, now, depends_on=rewired,
           url=url, board_state=state, affinity=affinity,
           expected_revision=revision)


def _ready_if_met(conn, ticket_id, depends, status_of):
    status, criteria, commands = conn.execute(
        "SELECT status, acceptanceCriteria, verificationCommands FROM tickets"
        " WHERE id = ?", (ticket_id,)).fetchone()
    if (status == "blocked_on_deps" and json.loads(criteria)
            and json.loads(commands)
            and all(status_of.get(dep) == "merged" for dep in depends)):
        transition(conn, ticket_id, "ready")


def _merged_or_merging_run(conn, ticket_id):
    row = conn.execute(
        "SELECT r.id, r.phase, r.mergeSha, r.prUrl, r.outcome FROM tickets t"
        " JOIN runs r ON r.ticketId = t.id"
        " WHERE t.id = ?"
        " AND ((r.id IN (t.activeRunId, t.lastRunId)"
        "       AND r.endedAt IS NULL"
        "       AND ((r.phase = 'blocked_on_operator'"
        "             AND r.parkKind IS NOT 'contradiction')"
        "            OR r.mergeSha IS NOT NULL"
        "            OR (r.phase = 'merging' AND r.prUrl IS NULL)))"
        "      OR (r.outcome = 'merged'"
        "          AND NOT EXISTS (SELECT 1 FROM runEvents e"
        "                          WHERE e.runId = r.id"
        "                          AND e.kind = 'reverted')))"
        " ORDER BY r.id DESC LIMIT 1",
        (ticket_id,)).fetchone()
    if row is not None:
        return row
    for active in _active_factory_merges(conn, ticket_id):
        found = conn.execute(
            "SELECT r.id, r.phase, r.mergeSha, r.prUrl, r.outcome FROM tickets t"
            " JOIN runs r ON r.id = t.activeRunId"
            " WHERE t.id = ? AND r.id = ? AND r.endedAt IS NULL"
            " AND r.phase = 'merging' AND r.prUrl IS NOT NULL",
            (ticket_id, active.run_id)).fetchone()
        if found is not None:
            return found
    return None


def _refuse_merged_park(conn, ticket_id, identifier, now=None,
                        cleared_queue=None):
    row = _merged_or_merging_run(conn, ticket_id)
    if row is not None:
        run_id, phase, merge_sha, pr_url, outcome = row
        reason = (
            "is parked blocked_on_operator after its merge landed and cannot"
            " end abandoned" if phase == "blocked_on_operator"
            else "has already landed its merge on main and cannot be canceled"
            if merge_sha is not None or outcome == "merged"
            else "is merging on main and cannot be canceled" if pr_url is None
            else "is merging its pull request and cannot be canceled")
        raise FilingRefused([f"{identifier}'s run {run_id} {reason}; nothing changed"])
    actives = _active_factory_merges(conn, ticket_id)
    if not actives:
        return
    cleared = cleared_queue if isinstance(cleared_queue, dict) else {}
    for active in actives:
        if active.event_id not in cleared:
            what = ("is in the merge queue" if active.mode == "queue"
                    else "has an unresolved merge request")
            raise FilingRefused([
                f"{identifier}'s run {active.run_id} {what} and"
                " cannot be canceled; nothing changed"])
    for active in actives:
        pr_url, why, clear_kind = cleared[active.event_id]
        record_event(
            conn, active.run_id, clear_kind,
            f"{pr_url} {why}", level="detail", now=now,
            payload=json.dumps({"pr_url": pr_url}))


def _close_parked_run(conn, ticket_id, identifier, now):
    row = conn.execute(
        "SELECT r.id, r.prUrl FROM tickets t JOIN runs r ON r.id = t.lastRunId"
        " WHERE t.id = ? AND r.endedAt IS NULL"
        " AND (r.phase = 'awaiting_merge_approval'"
        " OR r.parkKind = 'contradiction')", (ticket_id,)).fetchone()
    if row is None:
        return False
    run_id, url = row
    kept = "" if url is None else f" and {url} left open"
    record_intervention(
        conn, run_id, "close_out",
        f"{identifier} canceled on the board; run {run_id} ended"
        f" abandoned{kept}", source="human", trigger="board_cancelled",
        now=now)
    release(conn, run_id, "abandoned", f"canceled on the board{kept}",
            now=now)
    return True


def _parked_on_pull_request(conn, ticket_id):
    return conn.execute(
        "SELECT 1 FROM tickets t JOIN runs r ON r.id = t.lastRunId"
        " WHERE t.id = ? AND r.phase IN ('awaiting_merge_approval', 'rejected')"
        " AND r.prUrl IS NOT NULL", (ticket_id,)).fetchone() is not None


def _open_ticket(conn, project_id, identifier, expected_revision,
                 closed=False):
    row = conn.execute(
        "SELECT id, revision, boardColumn, status, activeRunId, body"
        " FROM tickets WHERE projectId = ? AND linearIdentifier = ?",
        (project_id, identifier)).fetchone()
    if row is None:
        raise FilingRefused([f"no ticket {identifier} in this project"])
    ticket_id, revision, column, status, run_id, text = row
    if revision != expected_revision:
        raise RevisionMoved(identifier, expected_revision, revision)
    if closed:
        return ticket_id, status, run_id, text or ""
    if column == "canceled":
        raise FilingRefused([f"{identifier} is canceled"])
    if status in ("merged", "abandoned"):
        raise FilingRefused([f"{identifier} is closed: {status}"])
    return ticket_id, status, run_id, text or ""


def _record_column(conn, ticket_id, column, kind, text, author, now,
                   dedup_key=None):
    set_board_state(conn, ticket_id, _BOARD_STATES[column], column)
    revision = record_board_fields(conn, ticket_id, author, now)
    record_note(conn, ticket_id, kind, text, dedup_key or f"{kind}:{revision}",
                author=author, now=now)
    return revision


def _repo_path(conn, project_id):
    row = conn.execute("SELECT repoPath FROM projects WHERE id = ?",
                       (project_id,)).fetchone()
    if row is None:
        raise FilingRefused([f"project {project_id} does not exist"])
    return row[0]


def _dependencies(conn, project_id, text, self_id=None):
    named = ticket_template.parse(text).depends_on or []
    rows = {identifier: (issue_id, status) for identifier, issue_id, status in
            conn.execute("SELECT linearIdentifier, linearIssueId, status"
                         " FROM tickets WHERE projectId = ? AND id IS NOT ?",
                         (project_id, self_id))}
    unknown = [dep for dep in named if dep not in rows]
    if unknown:
        raise FilingRefused([f"'Depends on' names no ticket of this project:"
                             f" {dep}" for dep in unknown])
    return ([rows[dep][0] for dep in named],
            any(rows[dep][1] != "merged" for dep in named))


def _write(conn, project_id, issue_id, identifier, text, specced, author,
           now, **fields):
    from holophyte.board.projection import task_contract
    from holophyte.board.provider import parse_body
    task = parse_body(identifier, text)
    title, criteria, commands, _states = task_contract(task)
    if not specced:
        criteria, commands = [], []
    return mirror_ticket(
        conn, project_id, linear_issue_id=issue_id,
        linear_identifier=identifier, title=title,
        acceptance_criteria=criteria, verification_commands=commands,
        time_box_ms=task["budget_min"] * 60 * 1000, body=text, now=now,
        board_updated_at=now, author=author, **fields)


def _park(conn, ticket_id, waiting):
    (status,) = conn.execute("SELECT status FROM tickets WHERE id = ?",
                             (ticket_id,)).fetchone()
    if waiting and status == "ready":
        transition(conn, ticket_id, "blocked_on_deps")
