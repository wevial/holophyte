import json
import re

import store
import store.read
from holophyte.babysit.description_review import (
    LEAD,
    hold_for_pr_text,
    round_description_findings,
    text_review,
    without_description,
    without_description_items,
)
from holophyte.board.projection import ledger
from holophyte.config.config_tables import merge_config, sweep_config
from holophyte.review.json_reply import kept_message
from holophyte.review.reply_parsing import UNPARSED_PATH, parse_findings
from holophyte.stages import record

ROUND_KIND = "covering_fix_round"
ALLOWANCE_KIND = "review_fix_allowance"

LEAD_RE = re.compile(LEAD, re.I)


def fix_or_park(project, conn, run_id, provider, task_id, sha, pull, ticket,
                outcome, fix_note):
    """The goal of the next fix turn, or the reason to park instead."""
    verdict, decision, unwitnessed, rnd = outcome
    asked = f"the review of the fix at {sha[:12]} asked for changes"
    findings = f"; not merged. Reviewer findings:\n{verdict}"
    if not unwitnessed and decision != "REQUEST_CHANGES":
        return None, asked + findings
    if fix_note is not None and not _allowance_spent(conn, run_id):
        if conn is not None:
            store.record_event(conn, run_id, ALLOWANCE_KIND,
                               f"operator review fix allowance after round {rnd}",
                               level="detail")
        ledger(conn, run_id, task_id, "round",
               f"Babysit review fix allowance after round {rnd}: one fix and"
               " recorded re-review, even if reviewRoundCap is spent.", provider)
        return fix_goal(pull, ticket, verdict, "Operator babysit note",
                        fix_note), None
    described = round_description_findings(conn, run_id, outcome)
    if described:
        return None, (f"{asked}; not merged. Review findings about the pull"
                      " request description, left with the PR-text writer:\n"
                      f"{text_review(conn, run_id, described)}")
    cap = merge_config(project).covering_fix_rounds
    if not cap or conn is None:
        return None, asked + findings
    covering = _covering_findings(conn, run_id, rnd)
    threshold = sweep_config(project).review_overlap_threshold
    shared, earlier = repeat_overlap(conn, run_id, rnd, covering)
    if shared >= threshold:
        return None, (f"the review of the fix at {sha[:12]} repeated its"
                      f" findings (round {rnd} shares {shared:.2f} of"
                      f" round {earlier}'s){findings}")
    made = _automatic_rounds(conn, run_id)
    if made >= cap:
        return None, (f"{asked} and the automatic fix rounds are used up"
                      f" ([merge] covering_fix_rounds = {cap}){findings}")
    store.record_event(conn, run_id, ROUND_KIND,
                       f"automatic fix round {made + 1} of {cap} after round"
                       f" {rnd}: its findings share at most"
                       f" {shared:.2f} of any earlier round's"
                       f" (threshold {threshold:.2f})")
    ledger(conn, run_id, task_id, "round",
           f"Automatic fix round {made + 1} of {cap} after round {rnd} on"
           f" {pull.url}: the review of the fix at {sha} asked for new"
           " changes", provider)
    return _code_goal(conn, run_id, pull, ticket, verdict,
                      f"Fix note from the review of the fix at {sha[:12]}",
                      fix_note_of(_code_findings(covering))), None


def fix_covering(review, contracts, budget_min, rnd, goal, notes):
    from holophyte.babysit.babysitter import _fix_threads
    (project, conn, run_id, provider, task_id, branch, wt, sha, _, beat_s, pull,
     ticket, verify_cmd) = review[:13]
    detail = record.guarded(conn, run_id, "stage_read", lambda: _round_detail(
        project, conn, run_id, rnd, sha))
    return record.fix_round(
        conn, run_id, "covering_fix", sha,
        {"review_round": rnd} if detail is record.REFUSED else detail, wt,
        lambda: _fix_threads(
            project, conn, run_id, provider, task_id, branch, wt, sha, beat_s,
            pull, (), None, ticket, verify_cmd, contracts, budget_min, rnd,
            review_follows=True, goal=goal, reviewed_by_caller=True,
            notes=notes))


def _round_detail(project, conn, run_id, rnd, sha):
    detail = {"review_round": rnd,
              "failed": f"the review of the fix at {sha[:12]} asked for changes",
              "cap": merge_config(project).covering_fix_rounds}
    if conn is None:
        return detail
    detail["findings"] = len(_covering_findings(conn, run_id, rnd))
    kinds = [event.kind for event in store.read.narrative_events(
        conn, run_id, (ALLOWANCE_KIND,)) if event.kind in (ROUND_KIND,
                                                            ALLOWANCE_KIND)]
    if kinds[-1:] == [ALLOWANCE_KIND]:
        return {**detail, "allowance": True}
    return {**detail, "round": _automatic_rounds(conn, run_id)}


def _automatic_rounds(conn, run_id):
    return sum(
        event.kind == ROUND_KIND
        for run, _ in store.read.pull_request_runs(conn, run_id)
        for event in store.read.narrative_events(conn, run))


def _code_goal(conn, run_id, pull, ticket, verdict, label, note):
    verdict, described = without_description(verdict)
    hold_for_pr_text(conn, run_id, described)
    return fix_goal(pull, ticket, verdict, label, note)


def _code_findings(findings):
    code = []
    for finding in findings:
        target = finding.get("target")
        if target == "description":
            continue
        if target is not None:
            code.append(finding)
            continue
        message = str(finding.get("message", ""))
        kept = without_description_items(message)
        if kept == message:
            code.append(finding)
        elif kept.strip():
            rest = {k: v for k, v in finding.items() if k not in ("path", "line")}
            code.extend({**rest, **parsed} for parsed in parse_findings(kept))
    return code


def fix_goal(pull, ticket, verdict, label, note):
    return (f"Fix the pre-merge review findings on {pull.url}. The ticket"
            f" is the contract:\n\n{ticket}\n\nReviewer findings:\n{verdict}"
            f"\n\n{label}:\n{note}\n\n"
            "Fix the blockers on this branch and commit; keep the ticket's"
            " verify commands passing.")


def repeat_overlap(conn, run_id, rnd, covering):
    """The most the covering round's findings share with any earlier round's."""
    best, covering = (0.0, None), _code_findings(covering)
    for earlier in store.read.rounds_of(conn, run_id):
        if earlier.round >= rnd or earlier.endedAt is None:
            continue
        findings = _code_findings(json.loads(earlier.findings))
        if store.findings_fingerprint(findings) == store.EMPTY_FINGERPRINT:
            continue
        shared = store.findings_overlap(findings, covering)
        if shared is None:
            shared = 1.0 if _unmet(covering) <= _unmet(findings) else 0.0
        if shared >= best[0]:
            best = (shared, earlier.round)
    return best


def fix_note_of(findings):
    lines = [f"- {_change(finding)}" for finding in findings
             if finding.get("evidence_only") is not True]
    return "\n".join(lines + ["Fix each point above on this branch and keep"
                              " the ticket's verify commands passing."])


def _fixed(path, line, text):
    if not path or path.startswith(UNPARSED_PATH):
        return f"Fix \u2014 {text}"
    return f"Fix {path}{f':{line}' if line else ''} \u2014 {text}"


def _change(finding):
    raw = str(finding.get("message") or "")
    path, line = finding.get("path", ""), finding.get("line")
    if finding.get("target") is not None:
        return _fixed(path, line, kept_message(raw))
    message = " ".join(raw.split())
    if path == store.CRITERIA_PATH:
        criterion = raw.partition("\n")[2]
        return (f"Meet acceptance criterion C{line} and name the test that"
                f" witnesses it: {' '.join(criterion.split()) or message}")
    if message.startswith(f"SCOPE {path}:"):
        return (f"Keep {path} to what the ticket needs, or take its change"
                " off this branch.")
    rest = LEAD_RE.sub("", message, count=1)
    if path and not path.startswith(UNPARSED_PATH):
        rest = re.sub(rf"^[`*\"']*{re.escape(path)}(?::\d+)?[`*\"']*\s*[:,\u2014-]?\s*",
                      "", rest, count=1)
    return _fixed(path, line, rest)


def _allowance_spent(conn, run_id):
    return conn is not None and store.read.latest_event_summary(
        conn, run_id, ALLOWANCE_KIND) is not None


def _covering_findings(conn, run_id, rnd):
    for recorded in store.read.rounds_of(conn, run_id):
        if recorded.round == rnd:
            return json.loads(recorded.findings)
    return []


def _unmet(findings):
    return {finding.get("line") for finding in findings
            if finding.get("target") is None
            and finding.get("path") == store.CRITERIA_PATH}
