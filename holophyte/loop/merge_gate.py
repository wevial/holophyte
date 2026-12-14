import contextlib
import subprocess
from dataclasses import replace

import store
import store.follow_ups
import store.read
from holophyte.babysit.babysitter import _babysit
from holophyte.board.projection import block_ticket, ledger, merge_drift, mirror_task
from holophyte.board.provider import GONE, LinearBoard
from holophyte.commit_hygiene import strip_attribution
from holophyte.config.config_tables import merge_config, sweep_config, verify_config
from holophyte.config.pipeline_settings import pinned_checks_problem
from holophyte.environment_git import refuse_environment_history
from holophyte.isolation.launcher import SignalExit
from holophyte.loop import run as run_state
from holophyte.loop.claim import _resolve_merge_conflict, reuse_leftover
from holophyte.loop.gates import (
    HUMAN_MERGE,
    MergeLockHeld,
    MergeParked,
    RunFailure,
    run_verify,
    sh,
    with_baseline,
)
from holophyte.loop.runs import heartbeat_while, set_phase, warn_on_run
from holophyte.loop.steering import adopted_verify
from holophyte.loop.stop import end_aborted, stop_if_requested
from holophyte.loop.task_worktree import (
    retire_merged_worktree,
    run_worktree_setup,
    setup_commands,
)
from holophyte.note_privacy import private_texts, withhold_history
from holophyte.pr.capture_files import untrack_capture_files
from holophyte.pr.pullrequest import (
    _opens_draft,
    _prepare_pr,
    _push_and_open,
    _resume_on_pr,
)
from holophyte.redact import safe_print as print
from holophyte.review.findings import commit_findings
from holophyte.review.reproduce import tests_only_line
from holophyte.stages import checks, record
from holophyte.story.story_drift import advance_generation, review_refresh, shared_files
from store import pipelines


class DriftRequeued(store.RunEnded):
    pass


def _resume_at_merge_gate(run, carried, verify_cmd,
                          contracts, body, criteria=(),
                          issue_url=None):
    project, conn, run_id, provider = run.project, run.conn, run.run_id, run.provider
    task_id, issue_id, task = run.task_id, run.issue_id, run.task
    branch, wt, started, budget_min = run.branch, run.wt, run.started, run.budget_min
    from holophyte.loop.branch_sync import _candidate_drift
    store.set_branch(conn, run_id, branch)
    merge = merge_config(project)
    if merge.mode == "pr" and carried.pr_url is not None:
        return _resume_on_pr(run, carried, verify_cmd, contracts, body, criteria)
    if not carried.approved and not carried.paused:
        ledger(conn, run_id, task_id, "failure",
               f"FAILED to merge the candidate for: {task}\nrun"
               f" {carried.run_id} was released by --babysit, which is not"
               " an approval, and the candidate has no pull request to"
               " babysitter; nothing was merged, committed or deleted."
               " --approve KO-n is the release that merges it.", provider)
        raise RunFailure(f"run {carried.run_id}'s candidate on {branch} was"
                         " released by --babysit, not approved, and has no"
                         " pull request; not merging")
    why = _candidate_drift(wt, branch, carried.sha)
    if why is not None:
        ledger(conn, run_id, task_id, "failure",
               f"FAILED to merge the approved candidate"
               f" for: {task}\n{why}\nNothing was"
               " committed or deleted; a human reconciles"
               " the worktree before this ticket is run"
               " again.", provider)
        raise RunFailure(f"approved candidate on {branch} is not what was"
                         f" approved: {why}")
    # No origin sync: the approval is of the recorded sha, not of a remote ahead.
    ok, why = reuse_leftover(project, wt, branch, conn=conn, run_id=run_id,
                             provider=provider, task_id=task_id,
                             sync_origin=False)
    if not ok:
        ledger(conn, run_id, task_id, "failure",
               f"FAILED to reuse the approved candidate's"
               f" worktree for: {task}\n{why}\nNothing"
               " was deleted.", provider)
        raise RunFailure(f"cannot reuse the approved candidate's worktree:"
                         f" {why}")
    sha = sh(["git", "rev-parse", "HEAD"], cwd=wt)
    if sha == sh(["git", "rev-parse", "refs/heads/main"], project.path):
        ledger(conn, run_id, task_id, "failure",
               f"FAILED to merge the approved candidate"
               f" for: {task}\n{branch} holds nothing"
               " beyond main; nothing to merge.", provider)
        raise RunFailure(f"approved candidate on {branch} holds nothing"
                         " beyond main; nothing to merge")
    store.record_event(conn, run_id, "approved_candidate",
                       f"resuming run {carried.run_id}'s approved candidate"
                       f" {branch} at {sha[:12]} at the merge gate;"
                       " no implementer or reviewer runs")
    print(f"[holo2] {task_id}: approved candidate {branch} at {sha[:12]}"
          f" from run {carried.run_id}; skipping to the merge gate")
    beat_s = sweep_config(project).heartbeat_stale_ms / 2000
    rerun_setup_after_merge(project, conn, run_id, beat_s, wt, carried.sha, sha)
    ticket = f"{task}\n\n{body}" if body else task
    if merge.mode == "pr":
        ok, sha = _merge_gate(project, conn, run_id, provider, task_id,
                              issue_id, branch, wt, beat_s, sha, verify_cmd,
                              contracts, ticket, budget_min, sync_main=False,
                              run_checks=False)
        title, text = _prepare_pr(project, conn, run_id, task_id, task, branch,
                                  body, beat_s, wt, started, budget_min,
                                  issue_url,
                                  lead=tests_only_line(conn, carried.run_id))
        with _gate_lock(project, conn, run_id, provider, task_id, branch, sha,
                        beat_s):
            gated_sha, notes, regate = _gate_pr_under_lock(
                project, conn, run_id, provider, task_id, issue_id, branch, wt,
                beat_s, sha, verify_cmd, contracts, ticket, budget_min)
            url = _push_and_open(project, conn, run_id, branch, title, text,
                                 beat_s, _opens_draft(project, wt),
                                 notes=notes, regate=regate, sha=gated_sha)
        sha = sh(["git", "rev-parse", f"refs/heads/{branch}"], wt)
    else:
        with _gate_lock(project, conn, run_id, provider, task_id, branch, sha,
                        beat_s):
            ok, sha = _merge_gate(project, conn, run_id, provider, task_id,
                                  issue_id, branch, wt, beat_s, sha,
                                  verify_cmd, contracts, ticket, budget_min)
            if carried.paused and merge.approve == "human":
                _park_for_approval(conn, run_id, provider, task_id, branch, sha)
            return run_state.land(replace(run, sha=sha), ok)
    run = replace(run, sha=sha, pr_url=url)
    run = _babysit(run, beat_s, ticket, verify_cmd, contracts, criteria,
                   reviewed=sha, verified=sha)
    return run_state.land(run, True)


@contextlib.contextmanager
def _gate_lock(project, conn, run_id, provider, task_id, branch, sha, beat_s):
    try:
        with project.locks.merge(conn, run_id, beat_s):
            yield
    except MergeLockHeld as e:
        _park_at_gate(conn, run_id, provider, task_id, branch, sha,
                      f"merge lock: {e}", f"MERGE GATE DID NOT RUN: {e}.",
                      park_kind="merge_lock")
        raise


def _park_at_gate(conn, run_id, provider, task_id, branch, sha, question,
                  ledger_text, park_kind="question"):
    if conn is not None and run_id is not None:
        ticket_id = store.read.run_snapshot(conn, run_id).ticketId
        if not block_ticket(conn, ticket_id, provider, question, park_kind=park_kind):
            print(f"[holo2] {task_id} could not be moved to"
                  " blocked_on_operator; failing the run anyway")
    ledger(conn, run_id, task_id, "failure",
           f"{ledger_text} Branch {branch} preserved at {sha}.", provider)


def _unwind_merge(wt, sha):
    """`merge --abort` refuses a staged resolution; the reset to `sha` does not."""
    subprocess.run(["git", "merge", "--abort"], cwd=wt,
                   capture_output=True, text=True)
    if (subprocess.run(["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"],
                       cwd=wt, capture_output=True).returncode == 0
            or sh(["git", "rev-parse", "HEAD"], cwd=wt) != sha):
        sh(["git", "reset", "--hard", sha], cwd=wt)
        print(f"[holo2] merge --abort could not unwind the failed"
              f" resolution; reset to {sha[:12]}")


def _is_ancestor(cwd, a, b):
    return subprocess.run(["git", "merge-base", "--is-ancestor", a, b],
                          cwd=cwd, capture_output=True).returncode == 0


def _merge_ref(wt, ref):
    """`ancestor`, `merged`, or `conflicted` with `wt` left mid-merge."""
    head = sh(["git", "rev-parse", "HEAD"], wt)
    if _is_ancestor(wt, ref, "HEAD"):
        return "ancestor", head
    mr = subprocess.run(["git", "merge", "--no-edit", ref], cwd=wt,
                        capture_output=True, text=True)
    if mr.returncode == 0:
        return "merged", sh(["git", "rev-parse", "HEAD"], wt)
    conflicted = sorted(
        p for p in subprocess.run(
            ["git", "diff", "--name-only", "--diff-filter=U"], cwd=wt,
            capture_output=True, text=True).stdout.splitlines() if p.strip())
    return "conflicted", conflicted


def _sync_main_into_branch(project, conn, run_id, provider, task_id, branch,
                           wt, sha, beat_s, ticket, budget_min,
                           ref="refs/heads/main"):
    target = "refs/heads/main" if ref == "main" else ref
    label = target.removeprefix("refs/heads/")
    status, detail = _merge_ref(wt, target)
    if status == "ancestor":
        return sha
    print(f"[holo2] {label} moved past {branch}; merging {label} into the"
          " branch before the gate's verify")
    if status == "conflicted":
        failure_kind = "unclassified"
        if detail:
            merged, failure_kind = _resolve_merge_conflict(
                project, conn, run_id, branch, wt, sha, detail, ticket,
                beat_s, budget_min)
            if merged is not None:
                note = (f"gate conflict on {', '.join(detail)}"
                        f" resolved by the implementer at {merged[:12]}")
                if conn is not None and run_id is not None:
                    store.record_event(conn, run_id, "merge_gate", note)
                ledger(conn, run_id, task_id, "note",
                       f"MERGE GATE: {note}.", provider)
                print(f"[holo2] {note}")
                return merged
        _unwind_merge(wt, sha)
        paths = ", ".join(detail) or "(no unmerged paths reported)"
        why = (f"{store.GATE_CONFLICT_REASON}{branch} conflicted on:"
               f" {paths}; branch preserved at {sha[:12]}")
        print(f"[holo2] {why}")
        _park_at_gate(conn, run_id, provider, task_id, branch, sha,
                      f"{GATE_CONFLICT_QUESTION}{paths}; resolve it"
                      f" on {branch} and --requeue, or merge by hand",
                      f"MERGE GATE: {label} conflicts with {branch} on"
                      f" {paths}; the merge of {label} into the branch was"
                      " aborted.")
        raise RunFailure(why, failure_kind)
    merged = detail
    if conn is not None and run_id is not None:
        store.record_event(conn, run_id, "merge_gate",
                           f"merged {label} into {branch}: {sha[:12]} ->"
                           f" {merged[:12]}")
    print(f"[holo2] {label} merged into {branch}: {sha[:12]} -> {merged[:12]}")
    return merged


def rerun_setup_after_merge(project, conn, run_id, beat_s, wt, before, after):
    if before == after or not setup_commands(project):
        return
    with heartbeat_while(conn, run_id, beat_s):
        ok, report = run_worktree_setup(project, wt)
    summary = (f"worktree setup rerun after merging main: {before[:12]} ->"
               f" {after}; " + ("ok" if ok else f"FAILED\n{report}"))
    print(f"[holo2] {summary}")
    if conn is not None and run_id is not None:
        store.record_event(conn, run_id, "merge_gate", summary)


def _merged_tree(wt, synced):
    if not synced:
        return ""
    return (" on the candidate merged with main at"
            f" {sh(['git', 'rev-parse', 'refs/heads/main'], wt)[:12]}")


def merge_conflict_goal(branch, pull, conflicts):
    return (f"The worktree is mid-merge. Merging main into {branch} -- the"
            f" branch pull request {pull.url} is open on, which GitHub"
            f" reports conflicting -- stopped on conflicts in:"
            f" {', '.join(conflicts)}. Resolve each one keeping both"
            " sides' intent (the branch's work and main's new lines both"
            " stay), then commit the merge with a message naming both"
            " sides. That commit is the whole turn: no other work, no"
            " rebase, no force-push.")


def _gate_attempt(conn, run_id, sha, wt, step):
    with record.Attempt(conn, run_id, "merge_gate", sha, {}, wt=wt) as attempt:
        try:
            result, gated = step()
        except MergeParked:
            attempt.close("fail", "park")
            raise
        attempt.close("pass", "next", gated)
    return result, gated


def _merge_gate(project, conn, run_id, provider, task_id, issue_id, branch, wt,
                beat_s, sha, verify_cmd, contracts, ticket, budget_min,
                sync_main=True, run_checks=True):
    return _gate_attempt(
        conn, run_id, sha, wt,
        lambda: _gate(project, conn, run_id, provider, task_id, issue_id,
                      branch, wt, beat_s, sha, verify_cmd, contracts, ticket,
                      budget_min, sync_main, run_checks))


def _head_refs(wt, branch):
    return (sh(["git", "rev-parse", "HEAD"], wt),
            sh(["git", "rev-parse", f"refs/heads/{branch}"], wt))


def _head_mismatch(before, expected, branch, label):
    if before[1] != expected:
        return (f"{branch} is at {before[1][:12]}, not gated"
                f" {expected[:12]} before {label}")
    if before[0] != expected:
        return (f"HEAD is at {before[0][:12]}, not gated"
                f" {expected[:12]} before {label}")
    return None


def _require_gate_head(conn, run_id, provider, task_id, branch, wt, synced,
                       sha, label):
    expected = sh(["git", "rev-parse", "--verify", f"{sha}^{{commit}}"], wt)
    before = _head_refs(wt, branch)
    if mismatch := _head_mismatch(before, expected, branch, label):
        _fail_gate_verify(conn, run_id, provider, task_id, branch, wt, synced,
                          before[1], label, mismatch)
    return before


def _head_drift(before, after, branch, label):
    if after[1] != before[1]:
        return (f"{label} changed {branch} from {before[1][:12]}"
                f" to {after[1][:12]}")
    if after[0] != before[0]:
        return (f"{label} moved HEAD from {before[0][:12]}"
                f" to {after[0][:12]}")
    return None


def _verify_at_gate(project, conn, run_id, provider, task_id, branch, wt,
                    beat_s, verify_cmd, contracts, synced, sha):
    before = _require_gate_head(conn, run_id, provider, task_id, branch, wt,
                                synced, sha, "verify")
    with heartbeat_while(conn, run_id, beat_s):
        ok, out = run_verify(verify_cmd, wt, contracts,
                             verify_config(project).timeout_sec, conn=conn,
                             run_id=run_id, project=project)
        ok, out = with_baseline(project, wt, verify_cmd, ok, out,
                               conn, run_id, before_merge=True)
    stop_if_requested(conn, run_id, "merge_gate")
    after = _head_refs(wt, branch)
    if not ok:
        _fail_gate_verify(conn, run_id, provider, task_id, branch, wt,
                          synced, after[1] if after != before else sha,
                          "verify", out)
    if drift := _head_drift(before, after, branch, "verify"):
        _fail_gate_verify(conn, run_id, provider, task_id, branch, wt,
                          synced, after[1], "verify", drift)
    print("[holo2] verify ok before merge")
    return ok, out


def _has_linked_findings(conn, run_id, task_id, issue_id):
    if conn is None or run_id is None:
        return False
    row = conn.execute("SELECT projectId FROM runs WHERE id = ?",
                       (run_id,)).fetchone()
    if row is None:
        return False
    return any(
        store.follow_ups._matches_ticket(
            linked_key, linked_issue, task_id, issue_id)
        for linked_key, linked_issue
        in store.follow_ups.linked_tickets(conn, row[0]))


def _check_contract_at_gate(conn, run_id, provider, task_id, issue_id, branch,
                            sha):
    # A body edited since the claim is a contract this candidate never answered.
    store_mode = getattr(provider, "store_mode", False) is True
    if store_mode or (isinstance(provider, LinearBoard)
                      and _has_linked_findings(conn, run_id, task_id,
                                               issue_id)):
        _end_if_canceled(conn, run_id, provider, task_id, issue_id)
    drift, live = merge_drift(conn, run_id, provider, issue_id)
    if drift and store_mode:
        _requeue_drift(conn, run_id, provider, task_id, live, drift, branch,
                       sha)
    if drift:
        warn_on_run(conn, run_id,
                    f"{task_id} changed while the run was working "
                    f"({', '.join(drift)}); not merging {branch} at {sha} — "
                    "the candidate answers the ticket as it was claimed, not "
                    "as it now reads")
        ledger(conn, run_id, task_id, "failure",
               "MERGE REFUSED: the ticket drifted from the contract "
               f"this run was claimed under ({', '.join(drift)}). "
               f"Branch {branch} preserved at {sha}. Work it again "
               "against the body as it now reads, or restore the "
               "body the run was claimed under.", provider)
        raise RunFailure(f"ticket drifted from the claimed contract"
                         f" ({', '.join(drift)}); branch {branch} preserved"
                         f" at {sha[:12]}")


def _gate(project, conn, run_id, provider, task_id, issue_id, branch, wt,
          beat_s, sha, verify_cmd, contracts, ticket, budget_min, sync_main,
          run_checks):
    verify_cmd = adopted_verify(conn, run_id, verify_cmd)
    set_phase(conn, run_id, "merge_gate", "pre-merge verify, then the autonomy gate")
    _require_gate_head(conn, run_id, provider, task_id, branch, wt, False, sha,
                       "verify")
    reviewed, shared = sha, None
    if sync_main:
        shared = shared_files(conn, run_id, wt, sha)
        sha = _sync_main_into_branch(project, conn, run_id, provider, task_id,
                                     branch, wt, sha, beat_s, ticket,
                                     budget_min)
        rerun_setup_after_merge(project, conn, run_id, beat_s, wt, reviewed, sha)
    synced = sha != reviewed
    clean = sync_main and run_checks and _has_required_checks(conn, run_id)
    if clean and not shared:
        sha = _clean_local_head(project, conn, run_id, beat_s, wt, branch)
    ok, out = _verify_at_gate(project, conn, run_id, provider, task_id,
                              branch, wt, beat_s, verify_cmd, contracts,
                              synced, sha)
    if shared:
        review_refresh(project, conn, run_id, provider, task_id, branch, wt,
                       reviewed, sha, beat_s, ticket, verify_cmd, out, shared)
        if clean:
            cleaned = _clean_local_head(project, conn, run_id, beat_s, wt,
                                        branch)
            if cleaned != sha:
                sha = cleaned
                ok, out = _verify_at_gate(project, conn, run_id, provider,
                                          task_id, branch, wt, beat_s,
                                          verify_cmd, contracts, synced, sha)
    if run_checks:
        _gate_checks(project, conn, run_id, provider, task_id, branch, wt,
                     beat_s, synced, sha)
    _check_contract_at_gate(conn, run_id, provider, task_id, issue_id, branch,
                            sha)
    return ok, sha


def _pinned_has_required_checks(pinned):
    return any("after" in stage and stage.get("mode") == "required"
               for stage in pinned.get("stages", []))


def _require_checks_pin(conn, run_id, provider, task_id, branch, wt, sha):
    pinned, problem = checks.pin_for_required(conn, run_id)
    if pinned is None:
        notice = f"required checks did not complete ({problem})"
        _gate_attempt(
            conn, run_id, sha, wt,
            lambda: _fail_gate_verify(
                conn, run_id, provider, task_id, branch, wt, False, sha,
                "required checks", notice, f"; {notice}"))
    return pinned


def _has_required_checks(conn, run_id):
    if conn is None or run_id is None:
        return True
    try:
        pinned = pipelines.run_pipelines(conn, [run_id]).get(run_id)
        if (record.checks_unpinned(conn, run_id, pinned)
                or pinned_checks_problem(pinned)):
            return True
    except SignalExit:
        raise
    except (Exception, SystemExit):
        return True
    return _pinned_has_required_checks(pinned)


def _fail_gate_verify(conn, run_id, provider, task_id, branch, wt, synced,
                      sha, label, detail, extra=""):
    print(f"[holo2] {label} FAILED before merge; leaving branch {branch} "
          f"at {sha} for a human:\n{detail}")
    merged = _merged_tree(wt, synced)
    _park_at_gate(conn, run_id, provider, task_id, branch, sha,
                  f"{label} failed at the merge gate{merged}:\n"
                  f"{detail[-2000:]}",
                  f"FAILED {label} before merge.\n\n{detail}\n")
    raise RunFailure(f"{label} failed before merge{merged}{extra}; "
                     f"branch {branch} preserved at {sha[:12]}", "verify")


def _clean_local_head(project, conn, run_id, beat_s, wt, branch):
    with heartbeat_while(conn, run_id, beat_s):
        while True:
            before = sh(["git", "rev-parse", f"refs/heads/{branch}"], wt)
            strip_attribution(project, wt, branch)
            after = sh(["git", "rev-parse", f"refs/heads/{branch}"], wt)
            if after == before:
                return after


def _clean_pr_head(project, conn, run_id, beat_s, wt, branch, notes):
    with heartbeat_while(conn, run_id, beat_s):
        while True:
            before = sh(["git", "rev-parse", f"refs/heads/{branch}"], wt)
            strip_attribution(project, project.path, branch)
            untrack_capture_files(project, branch)
            withhold_history(project.path, branch, notes)
            after = sh(["git", "rev-parse", f"refs/heads/{branch}"], wt)
            if after == before:
                return after


def _gate_pr_under_lock(project, conn, run_id, provider, task_id, issue_id,
                        branch, wt, beat_s, sha, verify_cmd, contracts,
                        ticket, budget_min):
    if not _has_required_checks(conn, run_id):
        return None, None, None
    gated, notes = None, private_texts(conn, run_id)

    def stabilize(current):
        nonlocal sha, gated, notes
        notes = current
        while True:
            cleaned = _clean_pr_head(project, conn, run_id, beat_s, wt, branch,
                                     notes)
            if cleaned != sha:
                _, sha = _merge_gate(project, conn, run_id, provider, task_id,
                                     issue_id, branch, wt, beat_s, cleaned,
                                     verify_cmd, contracts, ticket, budget_min,
                                     sync_main=False)
                gated = sha
            elif gated != sha:
                def check_unchanged():
                    _gate_checks(project, conn, run_id, provider, task_id,
                                 branch, wt, beat_s, False, sha)
                    _check_contract_at_gate(conn, run_id, provider, task_id,
                                            issue_id, branch, sha)
                    return True, sha

                _gate_attempt(conn, run_id, sha, wt, check_unchanged)
                gated = sha
            fresh = tuple(dict.fromkeys((*notes, *private_texts(conn, run_id))))
            if fresh == notes:
                return notes, sha
            notes = fresh

    notes, sha = stabilize(notes)
    return sha, notes, stabilize


def _gate_check_notices(done, incomplete, moved):
    notices = []
    if done is record.REFUSED or incomplete:
        missing = f" ({', '.join(incomplete)})" if incomplete else ""
        notices.append(f"required checks did not complete{missing}")
    if moved:
        notices.append(moved)
    return notices


def _gate_checks(project, conn, run_id, provider, task_id, branch, wt,
                 beat_s, synced, sha):
    if not _has_required_checks(conn, run_id):
        return
    before = _require_gate_head(conn, run_id, provider, task_id, branch, wt,
                                synced, sha, "required checks")
    findings, incomplete = [], []
    done = record.checks_guarded(conn, run_id, lambda: findings.extend(
        checks.run_required(project, conn, run_id, beat_s, wt,
                            sh(["git", "merge-base", sha, "refs/heads/main"],
                               cwd=wt),
                            sha, incomplete=incomplete, gate=True)))
    stop_if_requested(conn, run_id, "merge_gate")
    after = _head_refs(wt, branch)
    moved = _head_drift(before, after, branch, "required checks")
    notices = _gate_check_notices(done, incomplete, moved)
    if not findings and not notices:
        return
    preserved = after[1] if moved else sha
    if findings:
        names = ", ".join(finding["path"] for finding in findings)
        parts = [finding["message"] for finding in findings] + notices
        _fail_gate_verify(conn, run_id, provider, task_id, branch, wt, synced,
                          preserved, f"required check {names}",
                          "\n\n".join(parts), f"; {findings[0]['title']}")
    summary = "; ".join(notices)
    _fail_gate_verify(conn, run_id, provider, task_id, branch, wt, synced,
                      preserved, "required checks", "\n\n".join(notices),
                      f"; {summary}")


def _native_run_state(conn, run_id):
    row = conn.execute(
        "SELECT t.status, t.boardColumn FROM runs r"
        " JOIN tickets t ON t.id = r.ticketId WHERE r.id = ?",
        (run_id,)).fetchone()
    if row is None:
        return None
    if row[0] == "merged":
        return "completed"
    return "canceled" if row[1] == "canceled" else "open"


def _end_if_canceled(conn, run_id, provider, task_id, issue_id=None):
    """A raise or any answer but canceled is no evidence; the gate goes on."""
    if conn is None or run_id is None:
        return
    try:
        if getattr(provider, "native", False) is True:
            state = _native_run_state(conn, run_id)
        else:
            answer = provider.states([task_id]).get(task_id)
            state = answer["state"] if answer else None
            if (issue_id is not None and isinstance(provider, LinearBoard)
                    and (state == GONE or (answer or {}).get("id") != issue_id)):
                state = provider.issue_state(issue_id)
    except Exception as e:  # noqa: BLE001 - no evidence, never the gate
        warn_on_run(conn, run_id, f"could not ask the board whether {task_id}"
                                  f" was canceled ({e}); the gate goes on")
        return
    if state == "canceled":
        note = f"{task_id} was canceled on the board"
        print(f"[holo2] {note}; ending the run at the merge gate")
        store.abort(conn, run_id, note, source="factory",
                    trigger="linear_cancelled")
        end_aborted(conn, run_id)


def _requeue_drift(conn, run_id, provider, task_id, live, drift, branch, sha):
    fields = ", ".join(drift)
    ticket_id = store.read.run_snapshot(conn, run_id).ticketId
    (project_id,) = conn.execute("SELECT projectId FROM tickets WHERE id = ?",
                                 (ticket_id,)).fetchone()
    mirror_task(conn, project_id, live)
    revision = store.read.ticket_revisions(conn, ticket_id)[0].revision
    note = (f"{task_id} changed while the run was working ({fields});"
            f" requeued on revision {revision}, branch {branch} preserved at"
            f" {sha[:12]}")
    with store.transaction(conn):
        store.record_intervention(conn, run_id, "requeue", note,
                                  source="factory")
        store.release(conn, run_id, "abandoned", note, candidate_sha=sha)
        store.walk_ticket(conn, ticket_id, "ready")
    print(f"[holo2] {note}")
    ledger(conn, run_id, task_id, "note",
           "MERGE REQUEUED: the ticket drifted from the contract this run"
           f" was claimed under ({fields}). Branch {branch} preserved at"
           f" {sha}; the next run works revision {revision} from it.",
           provider)
    raise DriftRequeued(run_id, "abandoned", note)


def _park_for_approval(conn, run_id, provider, task_id, branch, sha):
    ticket_id = store.read.run_snapshot(conn, run_id).ticketId
    if not block_ticket(conn, ticket_id, provider, "merge?"):
        # Parks anyway: an unmirrored ticket must not make the loop merge.
        print(f"[holo2] {task_id} could not be moved to blocked_on_operator;"
              " parking the run anyway")
    store.park(conn, run_id, "awaiting_merge_approval",
               f"approved and verified; {branch} at {sha[:12]} waits for"
               f" {HUMAN_MERGE}", candidate_sha=sha)
    record.waiting(conn, run_id, sha, lambda: "human", ready=True)
    print(f"[holo2] approved and verified; parked {branch} at {sha[:12]}"
          " awaiting merge approval")
    ledger(conn, run_id, task_id, "note",
           "AWAITING MERGE APPROVAL: review approved and "
           f"verify passed; branch {branch} preserved at "
           f"{sha} and not merged ([merge] approve = "
           "\"human\"). Answer merge? to release it.", provider)
    raise MergeParked(f"awaiting merge approval; branch {branch} preserved"
                      f" at {sha[:12]}")


def _refuse_merge_drift(conn, run_id, provider, task_id, branch, wt, expected,
                        actual):
    if expected and actual != expected:
        _fail_gate_verify(
            conn, run_id, provider, task_id, branch, wt, False, actual,
            "merge",
            f"branch {branch} changed from gated {expected[:12]} to"
            f" {actual[:12]} before merge")


def _merge(project, conn, run_id, provider, task_id, task, branch, wt, sha):
    _refuse_merge_drift(conn, run_id, provider, task_id, branch, wt, sha,
                        sh(["git", "rev-parse", f"refs/heads/{branch}"], wt))
    strip_attribution(project, wt, branch)
    target = sh(["git", "rev-parse", f"refs/heads/{branch}"], wt)
    if _has_required_checks(conn, run_id):
        _refuse_merge_drift(conn, run_id, provider, task_id, branch, wt, sha,
                            target)
    checked = refuse_environment_history(project, branch, action="merge")
    if checked != branch:
        _refuse_merge_drift(conn, run_id, provider, task_id, branch, wt, target,
                            checked)
    commit_findings(project, f"FINDINGS: {task_id} review records")

    set_phase(conn, run_id, "merging", f"--no-ff merge of {branch} into main")
    mr = subprocess.run(["git", "merge", "--no-ff", target, "-m",
                         f"Merge {branch}: {task}"], cwd=project.path,
                        capture_output=True, text=True)
    if mr.returncode != 0:
        _resolve_no_ff_conflict(project, conn, run_id, provider, task_id,
                                branch, target)
    # Merged: a cleanup refusal below must not make this a failed run.
    merge_sha = sh(["git", "rev-parse", "HEAD"], project.path)
    advance_generation(conn, run_id)
    retire_merged_worktree(project, conn, run_id, task_id, branch)
    return merge_sha


def _resolve_no_ff_conflict(project, conn, run_id, provider, task_id, branch,
                            sha):
    # The index, not the output: a grep would match a mention of the file.
    conflicted = sorted(
        p for p in subprocess.run(
            ["git", "diff", "--name-only", "--diff-filter=U"], cwd=project.path,
            capture_output=True, text=True).stdout.splitlines() if p.strip())
    if conflicted == ["FINDINGS.md"]:
        subprocess.run(["git", "checkout", "--theirs", "FINDINGS.md"],
                       cwd=project.path, capture_output=True, text=True)
        sh(["git", "add", "FINDINGS.md"], project.path)
        sh(["git", "commit", "--no-edit"], project.path)
        return
    # Abort before failing, so main is left as it was before the attempt.
    subprocess.run(["git", "merge", "--abort"], cwd=project.path,
                   capture_output=True, text=True)
    dirty = subprocess.run(["git", "status", "--porcelain"], cwd=project.path,
                           capture_output=True, text=True).stdout.strip()
    paths = ", ".join(conflicted) or "(no unmerged paths reported)"
    why = (f"merge of {branch} into main conflicted on: {paths};"
           f" branch and worktree preserved")
    if dirty:
        why += (" — main is NOT clean after the abort: "
                + " ".join(dirty.split()))
    print(f"[holo2] {why}")
    ledger(conn, run_id, task_id, "failure",
           f"MERGE ABORTED: conflict on {paths}. Branch "
           f"{branch} preserved at {sha}. Rebase it on main "
           "and re-run, or merge it by hand.", provider)
    raise RunFailure(why)


GATE_CONFLICT_QUESTION = "merge conflict with main on: "
