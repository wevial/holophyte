import store.follow_ups
from holophyte import deadline
from holophyte.board.provider import GONE

RECONCILED_STATUS = {"completed": "merged", "canceled": "abandoned"}

_MERGED_RUN_SQL = (
    "(r.outcome = 'merged'"
    " AND NOT EXISTS (SELECT 1 FROM runEvents e"
    "                 WHERE e.runId = r.id AND e.kind = 'reverted'))"
    " OR (r.id = t.lastRunId AND r.endedAt IS NULL"
    "     AND r.phase = 'blocked_on_operator'"
    "     AND r.parkKind IS NOT 'contradiction')"
)


def _settle_merged_links(conn, project):
    links = store.follow_ups.linked_tickets(conn, project)
    if not links:
        return []
    merged = conn.execute(
        "SELECT MAX(r.id), t.linearIdentifier, t.linearIssueId"
        " FROM tickets t JOIN runs r ON r.ticketId = t.id"
        f" WHERE t.projectId = ? AND ({_MERGED_RUN_SQL})"
        " GROUP BY t.id ORDER BY MAX(r.id)",
        (project,)).fetchall()
    settled = []
    for run_id, key, issue_id in merged:
        if not any(store.follow_ups._matches_ticket(
                linked_key, linked_issue_id, key, issue_id)
                for linked_key, linked_issue_id in links):
            continue
        done = store.follow_ups.settle_linked_follow_ups(conn, run_id)
        if done:
            print(f"[holo2] settled {len(done)} linked follow-up(s) for"
                  f" merged {key} (run {run_id})")
            settled.extend(done)
    return settled


def _ask_linear_states(provider, identifiers):
    deadline.check("the board's closed identifiers")
    try:
        return provider.states(identifiers)
    except Exception as e:
        print(f"[holo2] reconcile skipped: the board could not be asked which"
              f" mirrored tickets it has closed ({e})")
        return None


def _issue_state_cached(provider, issue_id, key, cache):
    if issue_id not in cache:
        try:
            cache[issue_id] = provider.issue_state(issue_id)
        except Exception as e:
            print(f"[holo2] linked finding reconcile skipped {key}: {e}")
            return None
    return cache[issue_id]


def _linear_ticket_state(provider, answers, ticket, cache):
    answer = answers.get(ticket.linearIdentifier) or {}
    state = answer.get("state")
    if state not in RECONCILED_STATUS:
        return None
    if ticket.linearIssueId is None or answer.get("id") == ticket.linearIssueId:
        return state
    resolved = _issue_state_cached(
        provider, ticket.linearIssueId, ticket.linearIdentifier, cache)
    return resolved if resolved in RECONCILED_STATUS else None


def _linear_reconcile_states(provider, open_tickets, parked, tickets, links):
    ask = list(dict.fromkeys([
        *(t.linearIdentifier for t in parked),
        *(t.linearIdentifier for t in tickets),
        *(key for key, _ in links),
    ]))
    if not ask:
        return {}, []
    answers = _ask_linear_states(provider, ask)
    if answers is None:
        return None, []
    cache = {}
    closed = {}
    for ticket in (*parked, *tickets):
        state = _linear_ticket_state(provider, answers, ticket, cache)
        if state is not None:
            closed[ticket.id] = (state, ticket.linearIssueId)
    canceled_links = _linear_canceled_from_answers(
        provider, links, answers, cache)
    if canceled_links:
        _mark_canceled_mirrors(open_tickets, canceled_links, closed)
    return closed, canceled_links


def _canceled_links(links, closed):
    if not links or closed is None:
        return []
    return [(key, issue_id) for key, issue_id in links
            if closed.get(key) == "canceled"]


def _native_ticket_state(conn, ticket_id):
    row = conn.execute(
        "SELECT status, boardColumn FROM tickets WHERE id = ?",
        (ticket_id,)).fetchone()
    if row is None:
        return None
    if row[0] == "merged":
        return "completed"
    return "canceled" if row[1] == "canceled" else None


def _native_canceled_links(conn, project, links):
    canceled = []
    for key, issue_id in links:
        row = conn.execute(
            "SELECT status, boardColumn FROM tickets WHERE projectId = ?"
            " AND ((? IS NOT NULL AND linearIssueId = ?)"
            "      OR (? IS NULL AND linearIdentifier = ?))",
            (project, issue_id, issue_id, issue_id, key)).fetchone()
        if row is not None and row[0] != "merged" and row[1] == "canceled":
            canceled.append((key, issue_id))
    return canceled


def _native_reconcile_states(conn, project, open_tickets, parked, tickets,
                             links):
    closed = {}
    for ticket in (*parked, *tickets):
        state = _native_ticket_state(conn, ticket.id)
        if state is not None:
            closed[ticket.id] = (state, ticket.linearIssueId)
    canceled_links = _native_canceled_links(conn, project, links)
    if canceled_links:
        _mark_canceled_mirrors(open_tickets, canceled_links, closed)
    return closed, canceled_links


def _linear_canceled_from_answers(provider, links, answers, cache):
    canceled = []
    for key, issue_id in links:
        answer = answers.get(key) or {}
        state = answer.get("state")
        if issue_id is not None and (
                state == GONE or answer.get("id") != issue_id):
            state = _issue_state_cached(provider, issue_id, key, cache)
        if state == "canceled":
            canceled.append((key, issue_id))
    return canceled


def _linear_canceled_links(provider, links):
    deadline.check("the board's linked ticket states")
    try:
        answers = provider.states([key for key, _ in links])
    except Exception as e:
        print(f"[holo2] linked finding reconcile skipped: the board could not"
              f" be asked linked ticket states ({e})")
        return []
    return _linear_canceled_from_answers(provider, links, answers, {})


def _mark_canceled_mirrors(open_tickets, canceled_links, closed):
    by_key = {key for key, issue_id in canceled_links if issue_id is None}
    by_issue = {issue_id for _, issue_id in canceled_links
                if issue_id is not None}
    for ticket in open_tickets:
        if ticket.activeRunId is not None:
            continue
        if (ticket.linearIssueId in by_issue
                or ticket.linearIdentifier in by_key):
            closed[ticket.id] = ("canceled", ticket.linearIssueId)


def _ticket_merged_or_active(conn, ticket_id):
    return conn.execute(
        "SELECT 1 FROM tickets t WHERE t.id = ?"
        " AND (t.status = 'merged' OR t.activeRunId IS NOT NULL"
        f"      OR EXISTS (SELECT 1 FROM runs r WHERE r.ticketId = t.id"
        f"                 AND ({_MERGED_RUN_SQL})))",
        (ticket_id,)).fetchone() is not None
