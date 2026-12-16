import time

from .schema import _transaction


def set_board_state(conn, ticket_id, state, column=None):
    with _transaction(conn):
        conn.execute("UPDATE tickets SET boardState = ?,"
                     " boardColumn = COALESCE(?, boardColumn) WHERE id = ?",
                     (state, column, ticket_id))


def set_gone_since(conn, ticket_id, at):
    """Stamp when the board was first seen without the ticket."""
    with _transaction(conn):
        conn.execute("UPDATE tickets SET goneSince = ? WHERE id = ?",
                     (at, ticket_id))


def record_push(conn, ticket_id, state, now=None):
    if now is None:
        now = int(time.time() * 1000)
    with _transaction(conn):
        row = conn.execute("SELECT boardState FROM tickets WHERE id = ?",
                           (ticket_id,)).fetchone()
        if row is None or row[0] == state:
            return False
        conn.execute("UPDATE tickets SET pushState = ?, pushFrom = ?,"
                     " pushAt = ? WHERE id = ?",
                     (state, row[0], now, ticket_id))
        return True


def clear_push(conn, ticket_id):
    with _transaction(conn):
        conn.execute("UPDATE tickets SET pushState = NULL, pushFrom = NULL,"
                     " pushAt = NULL WHERE id = ?", (ticket_id,))


def set_question(conn, ticket_id, question, *, park_kind=None):
    with _transaction(conn):
        conn.execute("UPDATE tickets SET blockedQuestion = ? WHERE id = ?",
                     (question, ticket_id))
        if park_kind is not None:
            conn.execute("UPDATE runs SET parkKind = ? WHERE id ="
                         " (SELECT COALESCE(activeRunId, lastRunId)"
                         " FROM tickets WHERE id = ?)",
                         (park_kind, ticket_id))


def set_pr_seen_state(conn, run_id, state):
    with _transaction(conn):
        conn.execute("UPDATE runs SET prSeenState = ? WHERE id = ?"
                     " AND phase = 'awaiting_merge_approval'", (state, run_id))


def clear_merge_sha(conn, run_id):
    with _transaction(conn):
        conn.execute("UPDATE runs SET mergeSha = NULL WHERE id = ?", (run_id,))


def record_merge_landed(conn, run_id, merge_sha, now=None):
    if not isinstance(merge_sha, str) or not merge_sha:
        raise ValueError(f"merge_sha must be a non-empty string, got {merge_sha!r}")
    from . import RunEnded, follow_ups

    with _transaction(conn):
        row = conn.execute(
            "SELECT endedAt, outcome, outcomeReason FROM runs WHERE id = ?",
            (run_id,)).fetchone()
        if row is None:
            raise ValueError(f"no run {run_id}")
        if row[0] is not None:
            raise RunEnded(run_id, row[1], row[2])
        conn.execute("UPDATE runs SET mergeSha = ? WHERE id = ?",
                     (merge_sha, run_id))
        return follow_ups.settle_linked_follow_ups(conn, run_id, now=now)


def set_pull_request(conn, run_id, url, candidate_sha=None):
    with _transaction(conn):
        if candidate_sha is None:
            conn.execute("UPDATE runs SET prUrl = ? WHERE id = ?", (url, run_id))
        else:
            conn.execute("UPDATE runs SET prUrl = ?, candidateSha = ? WHERE id = ?",
                         (url, candidate_sha, run_id))


REASON_HEAD = 1000
REASON_TAIL = 900


def _bounded_reason(conn, run_id, reason, now):
    if reason is None or len(reason) <= REASON_HEAD + REASON_TAIL + 100:
        return reason
    from . import _append_event

    _append_event(conn, run_id, "detail", "outcome_reason",
                  "the run's whole outcome reason", now, payload=reason)
    cut = len(reason) - REASON_HEAD - REASON_TAIL
    return (f"{reason[:REASON_HEAD]}\n[... {cut} characters cut; the run's"
            f" outcome_reason event keeps them ...]\n{reason[-REASON_TAIL:]}")


def set_outcome_reason(conn, run_id, reason):
    """Set the reason on a live run; `release()` sets it as it ends one."""
    with _transaction(conn):
        reason = _bounded_reason(conn, run_id, reason, int(time.time() * 1000))
        conn.execute("UPDATE runs SET outcomeReason = ? WHERE id = ?",
                     (reason, run_id))


def stamp_board_ask(conn, project_id, at):
    with _transaction(conn):
        conn.execute("UPDATE projects SET boardAskedAt = ? WHERE id = ?",
                     (at, project_id))
