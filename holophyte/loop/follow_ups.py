"""FOLLOW_UP lines read from a fix turn's commits, filed or kept once the run merges."""
from __future__ import annotations

import contextlib
import fcntl
import functools
import hashlib
import os
import re
import subprocess
from dataclasses import dataclass

import store
import store.follow_ups
import store.stories
import store.story_proposals
from holophyte.board import provider
from holophyte.redact import safe_print as print
from holophyte.story import story_scope

FALLBACK_KIND = "feature"
_LINE = re.compile(r"(?:- )?FOLLOW_UP\((feature|guardrail)\): (.+?)"
                   r"(?: @ ([^\s:]+)(?::(\d+))?)?")
_LEGACY = re.compile(r"(?:- )?FOLLOW_UP(?![.,;])(.*)")
_ADDRESSED = re.compile(r"(?:- )?ADDRESS\(follow-up (\d+)\)(?::.*)?")
_QUOTES = str.maketrans("", "", "`'\"‘’“”")
TITLE_PREFIX = "Draft follow-up: "
TITLE_CHARS = 70
ESTIMATE_MIN = 30
BACKLOG = "Backlog"


@dataclass(frozen=True)
class Finding:
    kind: str
    kind_given: bool
    text: str
    path: str | None = None
    line: int | None = None


def parse(message):
    found = []
    for raw in message.splitlines():
        text = raw.strip()
        strict = _LINE.fullmatch(text)
        if strict:
            kind, body, path, line = strict.groups()
            found.append(Finding(kind, True, body.strip(), path,
                                 int(line) if line else None))
            continue
        legacy = _LEGACY.fullmatch(text)
        rest = legacy and legacy.group(1).strip().removeprefix(":").strip()
        if rest:
            found.append(Finding(FALLBACK_KIND, False, rest))
    return found


def addressed(message):
    return [int(match.group(1)) for match in map(
        _ADDRESSED.fullmatch, map(str.strip, message.splitlines())) if match]


def normalised(text):
    return " ".join(text.lower().translate(_QUOTES).split()).rstrip(".")


def fingerprint(text, path):
    return hashlib.sha256(
        f"{normalised(text)}\n{path or ''}".encode()).hexdigest()


def _commits(wt, sha):
    log = subprocess.run(
        ["git", "log", "--reverse", "--format=%H%x00%B%x1e", f"{sha}..HEAD"],
        cwd=wt, capture_output=True, text=True, check=True).stdout
    for record in log.split("\x1e"):
        commit, _, message = record.strip("\n").partition("\x00")
        if commit:
            yield commit, message


def _pending_features(conn, run_id):
    return [row for row in store.follow_ups.pending_follow_ups(conn, run_id)
            if row.kind == "feature"]


def _supersede(conn, commit, ids, pending):
    for row_id in ids:
        if row_id in pending:
            store.follow_ups.settle_superseded(conn, row_id, commit)


def capture(conn, run_id, wt, sha):
    """Each FOLLOW_UP line of the commits after `sha`, stored pending."""
    try:
        for commit, message in _commits(wt, sha):
            pending = {row.id for row in _pending_features(conn, run_id)}
            for finding in parse(message):
                store.follow_ups.record_follow_up(
                    conn, run_id, commit, finding.kind, finding.kind_given,
                    finding.text, fingerprint(finding.text, finding.path),
                    path=finding.path, line=finding.line)
            _supersede(conn, commit, addressed(message), pending)
    except Exception as e:
        print(f"[holo2] follow-ups not captured: {e}")


def capture_review(conn, run_id, sha, lines):
    for finding in parse("\n".join(lines)):
        store.follow_ups.record_follow_up(
            conn, run_id, sha, finding.kind, finding.kind_given, finding.text,
            fingerprint(finding.text, finding.path), path=finding.path,
            line=finding.line)


def pending_prompt(conn, run_id):
    rows = _pending_features(conn, run_id)
    if not rows:
        return ""
    listed = "\n".join(
        f"follow-up {row.id}: {row.text}"
        + (f" @ {_where(row)}" if row.path else "") for row in rows)
    return ("Follow-ups still pending for this ticket:\n"
            f"{listed}\n"
            "For each listed follow-up your commit fixes, write one unwrapped"
            " line of the commit message, ADDRESS(follow-up N): TEXT, with"
            " that follow-up's N and text.\n\n")


def draft_title(text):
    head = text[:TITLE_CHARS]
    if len(text) > TITLE_CHARS and text[TITLE_CHARS] != " " and " " in head:
        head = head.rsplit(" ", 1)[0]
    return TITLE_PREFIX + head.rstrip()


@dataclass(frozen=True)
class Origin:
    key: str
    pr_url: str | None
    merge_sha: str | None


def _where(row):
    return f"{row.path}:{row.line}" if row.line is not None else row.path


def draft_body(row, origin, note=None, depends_on="none"):
    where = f"`{_where(row)}`" if row.path else None
    landed = (f"Pull request: {origin.pr_url}" if origin.pr_url
              else f"Merge sha: `{origin.merge_sha}`")
    facts = [f"Found at: {where}" if where else None, landed,
             f"Originating ticket: {origin.key}",
             None if row.kindGiven else "Kind not given; filed as feature."]
    summary = "\n".join(f"- {fact}" for fact in facts if fact)
    return (
        f"# {draft_title(row.text)}\n\n"
        "## Summary\n\n"
        "DRAFT: the operator completes this before it leaves Backlog.\n\n"
        f"{row.text}\n\n{summary}\n\n"
        + (f"{note}\n\n" if note else "") +
        "## What / Why / How\n\n"
        "**What:** <What observable behavior or capability are we delivering?>"
        "\n\n**Why:** <What problem does this solve, for whom?>\n\n"
        "**How:** <Intended technical direction and constraints.>\n\n"
        "## In scope\n\n- <Behavior, surface, route, data, or integration.>\n\n"
        "## Out of scope\n\n- <Adjacent work that is explicitly excluded.>\n\n"
        "## Acceptance criteria\n\n"
        "- [ ] Given <starting condition>, when <action>, then <observable"
        " result>.\n\n"
        "## Verify command(s)\n\n```\n<Exact runnable command(s).>\n```\n\n"
        "## Implementation notes\n\n"
        f"- Follow-up fingerprint: {row.fingerprint}\n\n"
        "## Estimate & dependencies\n\n"
        f"Estimate: {ESTIMATE_MIN} min · Depends on: {depends_on}\n\n"
        "## Open questions\n\n"
        "- Complete this draft: scope, criteria with witnesses, verify"
        " commands and estimate.\n")


def _origin(conn, run_id):
    return Origin(*conn.execute(
        "SELECT t.linearIdentifier, r.prUrl, r.mergeSha FROM runs r"
        " JOIN tickets t ON t.id = r.ticketId WHERE r.id = ?",
        (run_id,)).fetchone())


def _board(target):
    board = provider.board_for(target)
    if board is None:
        raise RuntimeError("the project has no board to file on")
    return board


def _open_draft(conn, row, board_of):
    filed = store.follow_ups.filed_drafts(conn, row.id)
    closed = board_of().closed_identifiers(filed) if filed else {}
    still_open = [key for key in filed if key not in closed]
    if still_open:
        store.follow_ups.settle_duplicate(conn, row.id, still_open[0])
    return bool(still_open)


def _file(conn, row, board_of, body):
    key = board_of().file(draft_title(row.text), body, ESTIMATE_MIN, BACKLOG)
    store.follow_ups.settle_filed(conn, row.id, key)


def _notes(*notes):
    return "\n\n".join(note for note in notes if note) or None


def settle_row(target, conn, row, origin, board_of, note):
    if row.kind == "guardrail":
        store.follow_ups.settle_ledger(conn, row.id)
        return
    found = store.stories.story(conn, row.ticketId)
    if (found is not None and found.ticketId != row.ticketId
            and found.state in store.story_proposals.PROPOSABLE_STATES):
        _settle_story_row(target, conn, row, origin, board_of, found.ticketId,
                          note)
    elif not _open_draft(conn, row, board_of):
        _file(conn, row, board_of, draft_body(row, origin, note=note))


def _settle_story_row(target, conn, row, origin, board_of, story_id,
                      same_line):
    (story_key,) = conn.execute("SELECT linearIdentifier FROM tickets"
                                " WHERE id = ?", (story_id,)).fetchone()
    duplicate = store.story_proposals.story_duplicate(
        conn, story_id, row.fingerprint, row.text, normalised)
    if duplicate is not None:
        what, key = duplicate
        store.follow_ups.settle_duplicate(conn, row.id, key,
                                          of=f"story {story_key}'s {what}")
        return
    if _open_draft(conn, row, board_of):
        return
    goal = story_scope.scope_goal(conn, story_id, origin.key, row.text,
                                  _where(row))
    scope = story_scope.judge(target, conn, row.runId, row.id, goal,
                              origin.merge_sha)
    if scope.verdict == story_scope.IN_STORY:
        store.story_proposals.record_proposal(
            conn, story_id, row.id, row.ticketId, draft_title(row.text),
            draft_body(row, origin, note=_notes(
                f"Proposed child of story {story_key}, raised by"
                f" {origin.key}; not in the plan until --decide accepts it.",
                same_line), depends_on=origin.key))
        return
    _file(conn, row, board_of, draft_body(row, origin, note=_notes(
        f"Related: story {story_key}, raised by its child {origin.key};"
        " not a child of the story.", same_line)))


@contextlib.contextmanager
def _filing_turn(target):
    # One settle per project at a time, its duplicate check through its filing:
    # a file lock, not the store's, because it is held across a board call.
    path = target.holo_dir / "follow-ups.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def settle(target, conn, run_id):
    """A merged run's pending rows; a failure is recorded, never raised."""
    try:
        with _filing_turn(target):
            _settle_rows(target, conn, run_id)
    except Exception as e:
        print(f"[holo2] follow-ups of run {run_id} not settled: {e}")
        with contextlib.suppress(Exception):
            store.record_event(conn, run_id, "follow_up_settle_failed",
                               f"follow-ups not settled: {e}", level="detail")


LINKED_SETTLE_FAILED = "linked_follow_up_settle_failed"


def settle_linked(conn, run_id):
    if conn is None or run_id is None:
        return True
    from holophyte.loop.run import retry_locked
    try:
        retry_locked(
            lambda: store.follow_ups.settle_linked_follow_ups(conn, run_id))
        return True
    except Exception as e:
        print(f"[holo2] linked follow-ups of run {run_id} not settled: {e}")
        with contextlib.suppress(Exception):
            store.record_event(
                conn, run_id, LINKED_SETTLE_FAILED,
                f"linked follow-ups not settled: {e}", level="detail")
        return False


_LATEST_QUEUE_EVENT = (
    "SELECT e.kind FROM runEvents e"
    " JOIN runs er ON er.id = e.runId"
    " WHERE er.ticketId = t.id"
    " AND e.kind IN ('pr_merge_requested', 'merge_queue_enqueued',"
    "                'merge_queue_left', 'pr_merge_cleared')"
    " AND NOT EXISTS (SELECT 1 FROM runEvents rv"
    "                 WHERE rv.runId = er.id AND rv.kind = 'reverted')"
    " ORDER BY e.id DESC LIMIT 1")


def retry_unsettled_linked(conn, project_id):
    linked_keys = {
        row.being_fixed_by
        for row in store.follow_ups.follow_ups_since(conn, 0)
        if row.being_fixed_by is not None
    }
    if not linked_keys:
        return []
    placeholders = ", ".join("?" * len(linked_keys))
    runs = [run_id for (run_id,) in conn.execute(
        "SELECT r.id FROM runs r"
        " JOIN tickets t ON t.id = r.ticketId"
        f" WHERE r.projectId = ? AND t.linearIdentifier IN ({placeholders})"
        " AND NOT EXISTS (SELECT 1 FROM runEvents e"
        "                 WHERE e.runId = r.id AND e.kind = 'reverted')"
        " AND (((r.outcome = 'merged'"
        "        OR (r.outcome IS NULL AND r.mergeSha IS NOT NULL))"
        "       AND (r.prUrl IS NULL"
        "            OR EXISTS (SELECT 1 FROM runEvents e"
        "                       WHERE e.runId = r.id AND e.kind = ?)"
        f"           OR ({_LATEST_QUEUE_EVENT}) IN ('pr_merge_requested',"
        "                                           'merge_queue_enqueued')))"
        "      OR (t.status = 'merged' AND r.id = t.lastRunId"
        f"         AND ({_LATEST_QUEUE_EVENT}) IN ('pr_merge_requested',"
        "                                          'merge_queue_enqueued')))"
        " ORDER BY r.id",
        (project_id, *sorted(linked_keys), LINKED_SETTLE_FAILED))]
    return [run_id for run_id in runs if settle_linked(conn, run_id)]


def _same_line_groups(rows):
    groups = {}
    for row in rows:
        same_line = (row.kind == "feature" and row.path
                     and row.line is not None)
        groups.setdefault((row.path, row.line) if same_line else row.id,
                          []).append(row)
    return groups.values()


def _settled_key(conn, row_id):
    return conn.execute(
        "SELECT coalesce(f.filedAs, 'p' || p.id) FROM followUps f"
        " LEFT JOIN storyProposals p ON p.followUpId = f.id WHERE f.id = ?",
        (row_id,)).fetchone()[0]


def _settle_one(target, conn, row, origin, board_of, note=None):
    try:
        settle_row(target, conn, row, origin, board_of, note)
    except Exception as e:
        print(f"[holo2] follow-up {row.id} not filed: {e}")
        store.follow_ups.settle_unfiled(conn, row.id,
                                        f"{type(e).__name__}: {e}")


def _settle_rows(target, conn, run_id):
    origin = _origin(conn, run_id)
    board_of = functools.cache(lambda: _board(target))
    rows = store.follow_ups.pending_follow_ups(conn, run_id)
    for *others, newest in _same_line_groups(rows):
        note = ("Also raised at this line:\n" + "\n".join(
            f"- {row.text}" for row in others)) if others else None
        _settle_one(target, conn, newest, origin, board_of, note)
        key = _settled_key(conn, newest.id) if others else None
        for row in others:
            if key:
                store.follow_ups.settle_duplicate(conn, row.id, key,
                                                  of="same-line follow-up")
            else:
                _settle_one(target, conn, row, origin, board_of)
