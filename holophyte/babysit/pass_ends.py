"""Where a babysit pass ends besides its loop: a merge, a person's merge, a cap."""
from dataclasses import dataclass, replace

from holophyte.babysit import queue_eject
from holophyte.babysit.check_fix import fix_checks_or_park
from holophyte.config.config_tables import merge_config
from holophyte.loop.runs import heartbeat_while, set_phase
from holophyte.pr import merge_queue, pr_activity, pr_status
from holophyte.pr.missing_checks import Retrigger
from holophyte.pr.pr_head import _pr_terminal


@dataclass
class GateTrack:
    verified: str | None = None
    exempt_fix: str | None = None
    needs_checks: bool = False
    conn: object = None
    run_id: int | None = None

    def is_exempt(self, sha):
        return not self.needs_checks and sha == self.exempt_fix

    def record_fix(self, before, after):
        if after != before and not self.needs_checks:
            self.exempt_fix = after
        return after

    def record_gated(self, sha):
        self.verified = sha
        self.needs_checks = False
        pr_activity.record_checks_gate(self.conn, self.run_id, "clear", sha)

    def record_refresh(self, before, after):
        if after != before:
            self.verified = None
            self.exempt_fix = None
            self.needs_checks = True
            pr_activity.record_checks_gate(self.conn, self.run_id, "pending",
                                           after)


def _refresh_branch(run, sha, beat_s, pull, reviewed, gate, refreshes, **kw):
    from holophyte.babysit.babysitter import _merge_origin_main
    merged, pushed_state, reviewed = _merge_origin_main(
        run.project, run.conn, run.run_id, run.provider, run.task_id, run.branch,
        run.wt, sha, beat_s, pull, run.budget_min, reviewed=reviewed, **kw)
    gate.record_refresh(sha, merged)
    return merged, pushed_state, reviewed, refreshes + 1


def _resettle(run, sha, beat_s, pull, state, reviewed, gate, refreshes, **kw):
    if state.mergeable != "CONFLICTING":
        return sha, None, reviewed, refreshes
    return _refresh_branch(run, sha, beat_s, pull, reviewed, gate,
                           refreshes, **kw)


def _at_the_cap(run, beat_s, pull, pushed_state, reviewed, refresh, refreshed):
    from holophyte.babysit.babysitter import _settled_or_park
    from holophyte.pr.pullrequest import _park_on_pr
    project, conn, run_id, provider = run.project, run.conn, run.run_id, run.provider
    task_id, branch, merge = run.task_id, run.branch, merge_config(run.project)
    retrigger = Retrigger(run, beat_s, pull, run.sha, reviewed)
    state = _settled_or_park(
        project, conn, run_id, beat_s, pull, pushed_state, provider,
        task_id, branch, run.sha, reviewed, refresh, retrigger)
    sha, reviewed = retrigger.sha, retrigger.reviewed
    done = _pr_terminal(project, conn, run_id, provider, task_id, branch, sha,
                        pull, state, reviewed)
    if done is not None:
        return replace(run, sha=sha, merge_sha=done)
    cap = (f"pr_main_refreshes = {merge.pr_main_refreshes} main refreshes made"
           if refreshed else f"pr_rounds = {merge.pr_rounds} passes made")
    _park_on_pr(project, conn, run_id, provider, task_id, branch, sha, pull,
                f"[merge] {cap}; the babysitter stops here", state.threads,
                reviewed=reviewed)


def _merge_or_fix_checks(run, beat_s, pull, state, reviewed, gate, ticket,
                         verify_cmd, contracts, pass_no, check_fix):
    requeued, group = (), None
    why = "the full run on the head commit failed"
    failed = queue_eject.labelled_full_run(run, beat_s, pull, reviewed)
    while failed is None:
        try:
            merge_sha = merge_queue.verified_merge(
                run.project, run.conn, run.run_id, run.provider, run.task_id,
                run.issue_id, run.branch, run.wt, run.sha, beat_s, pull,
                reviewed, gate.verified, verify_cmd, contracts, ticket,
                run.budget_min, merge_config(run.project).approve == "auto",
                exempt_checks=gate.is_exempt(run.sha))
            gate.record_gated(run.sha)
            return merge_sha, run.sha, None
        except merge_queue.QueueRemoved as removed:
            gate.record_gated(run.sha)
            failed, group = removed.failed, removed.group
            why = "the merge queue removed the pull request"
            if merge_config(run.project).queue_full_label:
                requeued, failed = queue_eject.requeue_or_park(
                    run, beat_s, pull, removed, requeued, reviewed)
                group = None
    check_fix.reran = check_fix.reran or group is None
    set_phase(run.conn, run.run_id, "merge_gate", f"{why}; fixing its checks")
    fixed, pushed_state = fix_checks_or_park(
        run, beat_s, pull, replace(
            state, checks="failure", failed_checks=failed),
        ticket, verify_cmd, contracts, pass_no, reviewed, check_fix, group)
    return None, gate.record_fix(run.sha, fixed), pushed_state


def _merged_meanwhile(run, beat_s, pull, reviewed):
    with heartbeat_while(run.conn, run.run_id, beat_s):
        state = pr_status.pr_state(run.project, pull)
    return _pr_terminal(run.project, run.conn, run.run_id, run.provider,
                        run.task_id, run.branch, run.sha, pull, state, reviewed)
