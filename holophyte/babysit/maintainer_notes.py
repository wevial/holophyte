import re
from dataclasses import replace

from holophyte.pr.github import Thread
from holophyte.review.criterion_ids import adopted, numbered
from holophyte.review.findings import decode_findings
from holophyte.review.reply_parsing import UNPARSED_PATH
from holophyte.tickets.ticket_criteria import amendment_edits
from store import console_asks, criteria, operator_notes, steer_notes
from store.read import run_snapshot

PREFIX = "Maintainer's instruction (amends the ticket where they conflict):"
HINT_PREFIX = "Maintainer's hint for this turn (advice, not part of the contract):"
PRIVATE = ("This note is private: cite it in a commit by its id alone, as given"
           " above it, and never quote, restate or paraphrase it in a commit"
           " message, a FOLLOW_UP line, pull request text or a thread reply.")


def is_note(thread):
    return thread.author_kind == "maintainer" and thread.id.startswith("operator_note:")


def is_console_ask(thread):
    return thread.id.startswith("console_ask:")


def event_id(thread):
    return int(thread.id.partition(":")[2])


def standing_notes(conn, run_id, pending=False, pr_url=None):
    notes = operator_notes.notes(conn, run_id, pending=pending, pr_url=pr_url)
    if not notes:
        return notes
    withdrawn = steer_notes.withdrawn_events(
        conn, run_snapshot(conn, run_id).ticketId)
    return [n for n in notes if n["event_id"] not in withdrawn]


def amended_ticket(conn, run_id, ticket, url):
    amendments = [n for n in standing_notes(conn, run_id, pr_url=url)
                  if not n.get("hint")]
    if not amendments:
        return ticket
    return ticket + "".join(f"\n\n{PREFIX}\noperator_note event {n['event_id']} "
                            f"by {n['author']}:\n{n['note']}" for n in amendments)


def steer_text(note):
    prefix = HINT_PREFIX if note.kind == steer_notes.HINT else PREFIX
    return note_text(prefix, note.id, note.author, note.note)


def note_text(prefix, note_id, author, text):
    return f"{prefix}\nsteer note {note_id} by {author}:\n{text}\n{PRIVATE}"


def carry_amendments(conn, run_id, ticket):
    if conn is None or run_id is None:
        return ticket
    amendments = [n for n in steer_notes.amendments(
        conn, run_snapshot(conn, run_id).ticketId)
        if not n.live or n.consumed_by is not None or amendment_edits(n.note)[0]]
    steer_notes.consume(conn, [n.id for n in amendments], run_id)
    return render_amendments(conn, run_id, ticket, amendments)


def render_amendments(conn, run_id, ticket, amendments, revised=False):
    parsed = [(n, *amendment_edits(n.note)) for n in amendments]
    if revised or any(edits for _, edits, _ in parsed):
        ticket = re.sub(r"\n\nAmended acceptance criteria:\n.*?(?=\n\n|\Z)",
                        "", ticket, flags=re.DOTALL)
        ticket += _criteria_block(conn, run_id)
    return ticket + "".join(f"\n\n{steer_text(n._replace(note=other))}"
                            for n, _, other in parsed if other.strip()
                            and f"steer note {n.id} by {n.author}:" not in ticket)


def _criteria_block(conn, run_id):
    parsed = [(n, *amendment_edits(n.note)) for n in steer_notes.amendments(
        conn, run_snapshot(conn, run_id).ticketId)]
    reasons = {(note.id, number): text for note, edits, _ in parsed
               for verb, number, text in edits if verb == "DROP"}
    revised = adopted(conn, run_id) is not None
    lines = ([f"- **C{n}** {text}" for n, text in numbered(conn, run_id, ())]
             if revised else [])
    for row in criteria.current(conn, run_snapshot(conn, run_id).ticketId):
        number = row["criterion"]
        if row["status"] != "retired":
            if revised:
                continue
            lines.append(f"- **C{number}** {row['text']}")
        elif (row["steerNoteId"], number) in reasons:
            reason = reasons[row["steerNoteId"], number]
            lines.append(f"- C{number} dropped" + (f": {reason}" if reason else ""))
    return amended_text("\n".join(lines))


def amended_text(lines):
    return "\n\nAmended acceptance criteria:\n" + lines


def take_hints(conn, run_id):
    if conn is None or run_id is None:
        return ""
    hints = steer_notes.pending(conn, run_snapshot(conn, run_id).ticketId,
                                steer_notes.HINT)
    steer_notes.consume(conn, [n.id for n in hints], run_id)
    return "".join(f"{steer_text(n)}\n\n" for n in hints)


FINDINGS_CAP = 1500
REQUEUE_PREFIX = "human requeue: "
FACTORY_PREFIX = "factory requeue: "


def _finding_item(finding):
    message = finding.get("message") or ""
    if finding.get("target") is None:
        return f"- {message}"
    path = finding.get("path") or ""
    where = "" if path.startswith(UNPARSED_PATH) else path
    if where and finding.get("line"):
        where = f"{where}:{finding['line']}"
    tags = [f"[{finding[k]}]" for k in ("severity", "category")
            if finding.get(k)]
    body = " ".join(part for part in (where, *tags, message) if part)
    return f"- {body}"


def requeue_context(conn, run_id):
    """The note is read back from `record_intervention()`'s event, its only copy."""
    if conn is None or run_id is None:
        return ""
    prev = conn.execute(
        "SELECT p.id FROM runs p JOIN runs r ON r.ticketId = p.ticketId"
        " WHERE r.id = ? AND p.id < r.id AND p.outcome = 'failed'"
        " AND EXISTS (SELECT 1 FROM interventions i WHERE i.runId = p.id"
        " AND i.\"action\" = 'requeue')"
        " AND NOT EXISTS (SELECT 1 FROM runs q WHERE q.ticketId = r.ticketId"
        " AND q.id > p.id AND q.id < r.id)", (run_id,)).fetchone()
    if prev is None:
        return ""
    (prev,) = prev
    event = conn.execute(
        "SELECT id, summary FROM runEvents WHERE runId = ? AND kind = 'intervention'"
        " AND (summary LIKE ? OR summary LIKE ?) ORDER BY seq DESC LIMIT 1",
        (prev, REQUEUE_PREFIX + "%", FACTORY_PREFIX + "%")).fetchone()
    summary = event[1] if event else REQUEUE_PREFIX
    cited = f" (intervention event {event[0]})" if event else ""
    factory = summary.startswith(FACTORY_PREFIX)
    note = summary[len(FACTORY_PREFIX if factory else REQUEUE_PREFIX):]
    last = conn.execute(
        "SELECT round, verdict, findings FROM reviewRounds WHERE runId = ?"
        " ORDER BY round DESC LIMIT 1", (prev,)).fetchone()
    findings = ""
    if last is not None and last[1] != "pass":
        messages = "\n".join(_finding_item(f)
                              for f in decode_findings(last[2]) or ()
                              if isinstance(f, dict))
        if messages:
            findings = unresolved_text(
                last[0], messages[:FINDINGS_CAP],
                f"[findings cut to {FINDINGS_CAP:,} characters]\n"
                if len(messages) > FINDINGS_CAP else "")
    return requeue_text(prev, "The factory" if factory else "Operator", cited,
                        note, findings)


def unresolved_text(rnd, messages, cut):
    return f"Unresolved findings of its review round {rnd}:\n{messages}\n{cut}"


def requeue_text(prev, requeuer, cited, note, findings):
    return (f"Context from the previous attempt (run {prev}):\n"
            f"{requeuer}'s requeue note{cited}:\n{note}\n{PRIVATE}\n"
            + findings + "This is context from the previous attempt, not a"
            " change to the contract: the ticket below stays the contract.\n\n")


def pending_state(conn, run_id, state, url):
    threads = tuple(Thread(f"operator_note:{n['event_id']}", "", None,
                           n["author"], n["note"], "", author_kind="maintainer")
                    for n in standing_notes(
                        conn, run_id, pending=True, pr_url=url))
    posted = {event_id: (at, answer)
              for event_id, at, answer in state.console_answers}
    asks = []
    for a in console_asks.pending(conn, run_id, url):
        if a["id"] in posted:
            console_asks.answered(conn, run_id, a["id"], *posted[a["id"]])
        else:
            asks.append(Thread(f"console_ask:{a['id']}", "", None, a["author"],
                               a["question"], url, kind="conversation",
                               classification="MENTIONED", request=a["question"],
                               intent="ask"))
    return replace(state, threads=state.threads + threads + tuple(asks))


def instruction(thread):
    return (f"{PREFIX}\n{thread.body}\n"
            f"Cite operator_note event {event_id(thread)} in the fix commit"
            f" message. {PRIVATE}")


def start_fix(conn, run_id, addressed, prompt, url):
    ids = [event_id(t) for _, t, _ in addressed if is_note(t)]
    ids.extend(n["event_id"] for n in standing_notes(
        conn, run_id, pending=True, pr_url=url)
        if not n.get("hint") and n["event_id"] not in ids
        and f"operator_note event {n['event_id']} by {n['author']}:" in prompt)
    if ids:
        rnd = conn.execute("SELECT MAX(round) FROM reviewRounds WHERE runId = ?",
                           (run_id,)).fetchone()[0]
        operator_notes.consume(conn, run_id, ids, rnd)


def cite_commits(wt, sha, fixed, addressed, sh):
    refs = [f"operator_note event {event_id(t)}" for _, t, _ in addressed if is_note(t)]
    if not refs or fixed == sha:
        return fixed
    messages = sh(["git", "log", "--format=%B", f"{sha}..{fixed}"], cwd=wt)
    missing = [ref for ref in refs
               if re.search(rf"{re.escape(ref)}(?!\d)", messages,
                            re.IGNORECASE) is None]
    if missing:
        message = sh(["git", "log", "-1", "--format=%B"], cwd=wt)
        sh(["git", "commit", "--amend", "--allow-empty", "-m",
            message + "\n\n" + "\n".join(missing)], cwd=wt)
        return sh(["git", "rev-parse", "HEAD"], cwd=wt)
    return fixed
