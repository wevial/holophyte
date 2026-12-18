import re

import store
from holophyte.board.projection import ledger
from holophyte.loop.gates import sh
from holophyte.review.briefs import main_merge_base
from holophyte.review.json_reply import TARGET_FIELD, finding_line
from holophyte.review.reply_parsing import (
    FINDING_CATEGORIES,
    SCOPE_LINE_RE,
    closed_fence_flags,
    without_criteria,
    without_refuted,
)
from holophyte.review.round_account import recorded_account

LEAD = (r"^\s*(?:(?:[-*+]|\d+[.)])\s+)?(?:\*\*)?(?:[\[(]?\s*"
        r"(?:p[0-3]|nit|blocker|major|minor)\s*[\])]?\s*"
        r"[:\u2014-]?\s*)?(?:\*\*)?\s*")

DESCRIPTION_SUBJECT_RE = re.compile(
    r"(?!\s*>)" + LEAD
    + rf"(?:\[\s*(?:{'|'.join(FINDING_CATEGORIES)})\s*\]\s*(?:\*\*)?\s*)?"
    r'(?:(?:p[0-3]|nit|blocker|major|minor)\b)?[^\w(>\n]*[(\[]?[`*\s]*'
    r'path:\s*"PR description"', re.I)

PR_TEXT_REVIEW_KIND = "pr_text_review"

VERDICT_LINE_RE = re.compile(r"^\s*(?:[`*_]+\s*)?VERDICT:.*$", re.M)

BLOCKER_HEADING_WORDS = (
    r"(?:(?:review|open|remaining|description|code|blocking|other|additional)\s+)?"
    r"(?:findings?|blockers?|issues?|problems?)"
    r"|required\s+changes?|changes?\s+requested"
)

HEADING_WORDS = (
    r"(?:(?:review|open|remaining|description)\s+)?"
    r"(?:findings?|blockers?|issues?|comments?|notes?|problems?)"
    r"|summary|required\s+changes?|changes?\s+requested"
)

BLOCKER_HEADING_RE = re.compile(
    rf"^[ \t]*(?:#{{1,6}}[ \t]+)?(?:\*\*)?(?:{BLOCKER_HEADING_WORDS})"
    r"(?:\s*\(\d+\))?[ \t]*:?(?:\*\*)?:?[ \t]*$", re.M | re.I)

HEADING_RE = re.compile(
    rf"^[ \t]*(?:#{{1,6}}[ \t]+)?(?:\*\*)?(?:{HEADING_WORDS})[ \t]*:?"
    r"(?:\*\*)?:?[ \t]*$", re.M | re.I)

ATX_HEADING_RE = re.compile(r"^[ \t]*#{1,6}[ \t]+\S")

SECTION_END_RE = re.compile(
    r"^[ \t]*(?:\*\*)?(?:(?:(?:review|open|remaining|description|non-blocking)\s+)?"
    r"(?:comments?|notes?)(?:\s*\([^)\n]*\))?"
    r"|summary|what\s+i\s+checked|(?:acceptance\s+)?criteria|non-blockers?)"
    r"[ \t]*:?(?:\*\*)?:?[ \t]*$", re.I)

TAG_BRIEF = ("List each blocker as its own item, and tag one about the pull"
             " request description rather than the code with"
             ' `path: "PR description"`.\n')


def description_findings(verdict, decision, unwitnessed, account=None):
    """The blockers, when every one of them is about the PR description."""
    replied = account is not None and account.verdict is not None
    if (account.verdict if replied else decision) != "REQUEST_CHANGES" or unwitnessed:
        return []
    if replied:
        findings = account.findings
        if findings and all(f[TARGET_FIELD] == "description" for f in findings):
            return [finding_line(finding) for finding in findings]
        return []
    findings = _blocker_items(verdict)
    if findings and all(DESCRIPTION_SUBJECT_RE.match(item) for item in findings):
        return findings
    return []


def round_description_findings(conn, run_id, outcome):
    verdict, decision, unwitnessed, rnd = outcome
    return description_findings(verdict, decision, unwitnessed,
                                recorded_account(conn, run_id, rnd))


def without_description(verdict):
    described = [item for item in _blocker_items(verdict)
                 if DESCRIPTION_SUBJECT_RE.match(item)]
    dropped = {line.strip() for item in described for line in item.splitlines()
               if line.strip()}
    kept = [line for line in verdict.splitlines() if line.strip() not in dropped]
    return "\n".join(kept), described


def without_description_items(message):
    kept, described = without_description(message)
    if not described:
        return message
    return kept if _blocker_items(kept) else ""


def hold_for_pr_text(conn, run_id, described):
    if described and conn is not None:
        store.record_event(conn, run_id, PR_TEXT_REVIEW_KIND,
                           "\n".join(described), level="detail")


def pending_text_review(conn, run_id):
    if conn is None:
        return ""
    pending = []
    for kind, summary in conn.execute(
            "SELECT kind, summary FROM runEvents WHERE runId = ?"
            " AND kind IN (?, 'pr_text_sha') ORDER BY id",
            (run_id, PR_TEXT_REVIEW_KIND)):
        pending = [*pending, summary] if kind == PR_TEXT_REVIEW_KIND else []
    return "\n".join(pending)


def text_review(conn, run_id, findings):
    return "\n".join(filter(None, (pending_text_review(conn, run_id), *findings)))


def _indent(line):
    expanded = line.expandtabs(4)
    return len(expanded) - len(expanded.lstrip(" "))


def _is_heading(line):
    return bool(ATX_HEADING_RE.match(line) or SECTION_END_RE.match(line))


def _blocker_sections(reply):
    lines = reply.splitlines()
    sections, current = [], None
    for line, fenced in zip(lines, closed_fence_flags(lines)):
        if not fenced and BLOCKER_HEADING_RE.match(line):
            current = []
            sections.append(current)
            continue
        if not fenced and current is not None and _is_heading(line):
            current = None
            continue
        if current is not None:
            current.append((line, fenced))
    return sections


def _section_items(section):
    items, current, blanks, base = [], [], [], 0
    for line, fenced in section:
        if not line.strip():
            if current:
                blanks.append("")
            continue
        depth = _indent(line)
        if current and (fenced or depth > base):
            current.extend(blanks)
            blanks.clear()
            expanded = line.expandtabs(4)
            current.append(expanded[min(base, depth):].rstrip())
            continue
        if current:
            items.append("\n".join(current))
        current, blanks, base = [line.strip()], [], depth
    if current:
        items.append("\n".join(current))
    return items


def _blocker_items(verdict):
    reply = without_criteria(without_refuted(verdict))
    for pattern in (SCOPE_LINE_RE, VERDICT_LINE_RE):
        reply = pattern.sub("", reply)
    sections = _blocker_sections(reply)
    if sections:
        return [item for section in sections for item in _section_items(section)]
    reply = HEADING_RE.sub("", reply)
    return [line.strip() for line in reply.splitlines() if line.strip()]


def rewrite_description(project, conn, run_id, provider, task_id, branch, wt,
                        sha, reviewed, beat_s, pull, ticket, budget_min, answered,
                        findings):
    from holophyte.pr.pullrequest import refresh_pr_text

    answered = fix_summary(answered, wt, reviewed, sha)
    print(f"[holo2] the review of the fix at {sha[:12]} faults only the pull"
          " request description; rewriting it")
    rewrote = refresh_pr_text(
        project, conn, run_id, task_id, ticket.splitlines()[0], branch, ticket,
        beat_s, wt, budget_min, pull, answered, sha=sha,
        review=text_review(conn, run_id, findings))
    if rewrote:
        ledger(conn, run_id, task_id, "round",
               f"Rewrote the description of {pull.url} for the review of the"
               f" fix at {sha}; reviewing the same commit once more", provider)
    return rewrote


def refreshed_or_held(project, conn, run_id, provider, task_id, branch, wt, sha,
                      beat_s, pull, ticket, budget_min, answered):
    from holophyte.pr.pullrequest import _park_on_pr, refresh_pr_text

    review = pending_text_review(conn, run_id)
    if refresh_pr_text(project, conn, run_id, task_id, ticket.splitlines()[0],
                       branch, ticket, beat_s, wt, budget_min, pull, answered,
                       sha=sha, review=review) or not review:
        return
    _park_on_pr(project, conn, run_id, provider, task_id, branch, sha, pull,
                "the fix is approved, but the PR-text writer refused to rewrite"
                " the description, so these review findings about it are"
                f" undelivered:\n{review}", ())


def fix_summary(answered, wt, reviewed, sha):
    answered = without_description(answered)[0].strip()
    if answered:
        return answered
    base = reviewed or main_merge_base(wt, sha)
    return sh(["git", "log", "--format=%s", f"{base}..{sha}"], cwd=wt)


def rereviewed(covering_review, review, outcome, fix_note, budget_min, answered):
    conn, run_id = review[1:3]
    described = round_description_findings(conn, run_id, outcome)
    if not described or not rewrite_description(
            *review[:12], budget_min, answered, described):
        return outcome, fix_note
    outcome = covering_review(*review)
    return outcome, (None if round_description_findings(conn, run_id, outcome)
                     else fix_note)
