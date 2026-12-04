"""`run_task()`: a claimed run through implement, review, adjudicate and merge."""
from dataclasses import replace
from time import monotonic

import store
import store.read
from holophyte.agents.fix_session import steer_turn
from holophyte.agents.review_workspace import cut_base
from holophyte.babysit import maintainer_notes
from holophyte.babysit.babysitter import _babysit
from holophyte.board import projection
from holophyte.config.config_tables import merge_config, sweep_config
from holophyte.loop import escalation
from holophyte.loop import run as run_state
from holophyte.loop.adjudicate import _terminal_adjudication
from holophyte.loop.branch_sync import _candidate_drift
from holophyte.loop.claim import (
    _cut_worktree,
    _setup_worktree,
    claimed_run,
    merge_conflicts,
)
from holophyte.loop.dispatch import HANDED_OFF, REEXEC, SWEPT
from holophyte.loop.gate_build import (
    GateHandoff,
    GateReexec,
    before_gate,
    hand_off,
)
from holophyte.loop.gates import InfraFailure, sh
from holophyte.loop.gates import (
    MergeParked as MergeParked,
)
from holophyte.loop.implement import _check_run_cap, _implement, _timed
from holophyte.loop.implementer_profile import profiled_run
from holophyte.loop.merge_gate import (
    DriftRequeued,
    _clean_pr_head,
    _gate_lock,
    _merge_gate,
    _park_for_approval,
    _resume_at_merge_gate,
)
from holophyte.loop.retire import retire
from holophyte.loop.review_round import _review_cap, _review_rounds
from holophyte.loop.runs import RunSwept
from holophyte.loop.shadow_spawn import shadow_starter
from holophyte.loop.steering import close as close_steering
from holophyte.loop.steering import reviewed_ticket
from holophyte.loop.stop import Aborted, continuation
from holophyte.loop.trim import trim
from holophyte.pr import mockup
from holophyte.pr.pullrequest import _opens_draft, _prepare_pr, _push_and_open
from holophyte.redact import safe_print as print
from holophyte.review import moved_landmarks, reproduce
from holophyte.review.criterion_ids import numbered
from holophyte.stages import checks, record
from holophyte.story.story_claim import story_brief

UNREPRODUCED = "the bug was not reproduced"


def run_task(project, task, conn=None, run_id=None, provider=None):
    """Run the claimed stages; a run the store or sweep ended stops with its verdict."""
    try:
        run = project if isinstance(project, run_state.Run) else task.get("_run")
        run = run or claimed_run(
            project, task, conn, run_id, provider, clock=monotonic)
        if not task.get("_gate"):
            record.release(run)
        run = profiled_run(run, task)
        if not task.get("_gate"):
            record.pin(run)
        return _run_stages(run, task)
    except store.IllegalTransition as refused:
        raise InfraFailure(str(refused)) from refused
    except store.RunEnded as ended:
        if ended.outcome == "paused" or isinstance(ended, (Aborted,
                                                           DriftRequeued)):
            ticket_id = store.read.run_snapshot(run.conn, run.run_id).ticketId
            projection.mirror_push(run.conn, ticket_id, run.provider)
            projection.release_lease_label(run.project, run.conn, ticket_id,
                                      run.provider, run.run_id)
            return HANDED_OFF if isinstance(ended, GateHandoff) else SWEPT
        print(f"[holo2] run {ended.run_id} was ended by the supervisor"
              f" ({ended.outcome}: {ended.reason}); stopping")
        return ended.outcome == "merged"
    except RunSwept as swept:
        print(f"[holo2] run {swept.run_id} was ended by the supervisor"
              f" ({swept.reason}); stopping this turn")
        return SWEPT
    except GateReexec:
        return REEXEC


def _ticket_text(project, conn, run_id, title, body):
    ticket = f"{title}\n\n{body}" if body else title
    if conn is not None:
        ticket_id = store.read.run_snapshot(conn, run_id).ticketId
        ticket += story_brief(project, conn, ticket_id)
        ticket += moved_landmarks.renamed_brief(conn, ticket_id)
        ticket = maintainer_notes.carry_amendments(conn, run_id, ticket)
    return ticket


def _resume_into_gate(run, task):
    gate, wt = task["_gate"], run.wt
    drift = (_candidate_drift(wt, run.branch, gate["sha"]) if wt.exists()
             else f"the worktree {wt} is gone")
    if drift is not None:
        hand_off(run.conn, run.run_id, gate["sha"], "the approved candidate"
                 f" drifted before the merge gate: {drift}")
    body = (task.get("body") or "").strip()
    ticket = _ticket_text(run.project, run.conn, run.run_id, task["title"], body)
    ticket = reviewed_ticket(run.conn, run.run_id, ticket)
    beat_s = sweep_config(run.project).heartbeat_stale_ms / 2000
    return _merge_stage(run, beat_s, gate["sha"], gate["rnd"], ticket,
                        task.get("verify"), task.get("contracts"), body,
                        list(task.get("criteria") or ()), task.get("url"))


def _run_stages(run, task):
    if task.get("_gate"):
        return _resume_into_gate(run, task)
    project, conn, run_id, provider = run.project, run.conn, run.run_id, run.provider
    task_id = run.task_id
    verify_cmd, budget_min = task.get("verify"), task["budget_min"]
    contracts = task.get("contracts")
    body = (task.get("body") or "").strip()
    criteria = list(task.get("criteria") or ())
    issue_url = task.get("url")
    task = task["title"]
    branch, wt = run.branch, run.wt
    carried = _approved_candidate(conn, run_id)
    if carried is not None and wt.exists():
        return _resume_at_merge_gate(
            run, carried, verify_cmd, contracts, body,
            criteria, issue_url=issue_url)
    cut = not wt.exists()
    fresh = _cut_worktree(project, conn, run_id, provider, task_id, task,
                          branch, wt)

    # Half the stale threshold, so one late beat is still inside it.
    beat_s = sweep_config(project).heartbeat_stale_ms / 2000
    _setup_worktree(project, conn, run_id, provider, task_id, task, branch, wt,
                    fresh, beat_s)
    mockup.fetch(project, conn, run_id, wt, body)

    # Preserved commits were never approved, so the base is where the branch left main.
    base_sha = cut_base(wt)
    start_sha = sh(["git", "rev-parse", "HEAD"], cwd=wt)

    ticket = _ticket_text(project, conn, run_id, task, body)
    conflicts = merge_conflicts(wt)
    resume = continuation(conn, run_id)
    test = None if resume or conflicts else reproduce.first_turn(
        project, conn, run_id, provider, task_id, wt, beat_s, start_sha, ticket,
        body, verify_cmd, budget_min)
    if resume and resume["phase"] != "working":
        sha, unreproduced = start_sha, reproduce.routed(resume)
    elif test and not test.failing:
        sha, unreproduced = test.sha, True
        record.skip(conn, run_id, "trim", UNREPRODUCED, sha)
    else:
        before = test.sha if test else start_sha
        with record.Attempt(conn, run_id, "implement", before,
                            {"kind": "first"},
                            wt=wt) as attempt:
            sha, unreproduced = _implement(
                project, conn, run_id, task_id, task, branch, wt,
                fresh and not test, beat_s, before, ticket, verify_cmd,
                budget_min, conflicts=conflicts, criteria=criteria,
                opening=maintainer_notes.requeue_context(conn, run_id)
                + escalation.brief(conn, run_id, branch, before)
                + maintainer_notes.take_hints(conn, run_id)
                + (test.opening() if test else ""),
                shadow=None if resume or not cut else shadow_starter(
                    project, conn, run_id, ticket=ticket,
                    criteria=numbered(conn, run_id, criteria),
                    task_id=task_id, verify=verify_cmd, contracts=contracts,
                    branch=branch), provider=provider)
            attempt.close("pass", "next", sha)
        sha = steer_turn(project, conn, run_id, beat_s, wt, budget_min, ticket,
                         sha, timed=_timed, check_cap=_check_run_cap) or sha
        if not unreproduced:
            sha = trim(project, conn, run_id, beat_s, wt, base_sha, sha,
                       verify_cmd, contracts, criteria)
            record.checks_guarded(conn, run_id, lambda: checks.run(
                project, conn, run_id, beat_s, wt, base_sha, sha, "trim"))
        else:
            record.skip(conn, run_id, "trim", UNREPRODUCED, sha)

    cap = _review_cap(project, conn, run_id, provider, task_id, wt)
    sha, rnd, approved = (reproduce.review_rounds if unreproduced else _review_rounds)(
        project, conn, run_id, provider, task_id, branch, wt, beat_s, base_sha,
        sha, ticket, verify_cmd, contracts, criteria, budget_min, cap, resume=resume)
    spent = max(cap, rnd)
    if resume and resume.get("terminal"):
        if rnd < resume["rnd"]:
            rnd = resume.get("review_round", rnd)
        else:
            resume = None
    while not approved or not close_steering(conn, run_id):
        steered = steer_turn(project, conn, run_id, beat_s, wt, budget_min,
                             ticket, sha, timed=_timed, check_cap=_check_run_cap)
        sha, resume = (sha, resume) if steered is None else (steered, None)
        _terminal_adjudication(project, conn, run_id, provider, task_id, task,
                               branch, wt, beat_s, base_sha, sha, ticket,
                               verify_cmd, contracts, spent, criteria,
                               resume=resume, review_round=rnd)
        approved, resume, spent = True, None, spent + 1

    ticket = reviewed_ticket(conn, run_id, ticket)
    sha = retire(project, conn, run_id, beat_s, wt, base_sha, sha, ticket,
                 verify_cmd, contracts, criteria, unreproduced=unreproduced)
    before_gate(project, conn, run_id, sha, rnd)
    return _merge_stage(run, beat_s, sha, rnd, ticket, verify_cmd, contracts,
                        body, criteria, issue_url)


def _merge_stage(run, beat_s, sha, rnd, ticket, verify_cmd, contracts, body,
                 criteria, issue_url):
    project, conn, run_id, provider = run.project, run.conn, run.run_id, run.provider
    task_id, issue_id, started = run.task_id, run.issue_id, run.started
    task, branch, wt, budget_min = run.task, run.branch, run.wt, run.budget_min
    merge = merge_config(project)
    # Under `mode = "pr"` the merge lock covers the push-and-open alone.
    if merge.mode == "pr":
        sha, _ = _clean_pr_head(project, conn, run_id, beat_s, wt, branch)
        ok, sha = _merge_gate(project, conn, run_id, provider, task_id,
                              issue_id, branch, wt, beat_s, sha, verify_cmd,
                              contracts, ticket, budget_min,
                              sync_main=False)
        title, text = _prepare_pr(project, conn, run_id, task_id, task, branch,
                                  body, beat_s, wt, started, budget_min,
                                  issue_url)
        with _gate_lock(project, conn, run_id, provider, task_id, branch, sha,
                        beat_s):
            cleaned, notes = _clean_pr_head(project, conn, run_id, beat_s, wt,
                                            branch)
            if cleaned != sha:
                ok, sha = _merge_gate(project, conn, run_id, provider, task_id,
                                      issue_id, branch, wt, beat_s, cleaned,
                                      verify_cmd, contracts, ticket,
                                      budget_min, sync_main=False)
            url = _push_and_open(project, conn, run_id, branch, title, text,
                                 beat_s, _opens_draft(project, wt),
                                 notes=notes)
        sha = sh(["git", "rev-parse", branch], wt)
    else:
        with _gate_lock(project, conn, run_id, provider, task_id, branch, sha,
                        beat_s):
            ok, sha = _merge_gate(project, conn, run_id, provider, task_id,
                                  issue_id, branch, wt, beat_s, sha,
                                  verify_cmd, contracts, ticket,
                                  budget_min)
            if merge.approve == "human":
                _park_for_approval(conn, run_id, provider, task_id, branch,
                                   sha)
            return run_state.land(replace(run, sha=sha, rnd=rnd), ok)
    run = replace(run, sha=sha, rnd=rnd, pr_url=url)
    run = _babysit(run, beat_s, ticket, verify_cmd, contracts, criteria,
                   reviewed=sha, verified=sha, just_pushed=True)
    return run_state.land(run, True)


def _approved_candidate(conn, run_id):
    if conn is None:
        return None
    ticket_id = store.read.run_snapshot(conn, run_id).ticketId
    return store.read.approved_candidate(conn, ticket_id, run_id)
