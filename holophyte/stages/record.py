"""Store writes recording what a run ran under; none of them may stop the run."""
import json
from time import time

import store
from holophyte.config.pipeline_settings import (
    STANDARD_STAGES,
    current_notes,
    pinned_checks,
)
from holophyte.isolation.isolation_git import git_environment
from holophyte.isolation.launcher import SignalExit
from holophyte.loop.gates import InfraFailure, MergeParked, sh
from holophyte.loop.implementer_profile import latest_profile
from holophyte.loop.runs import RunSwept
from holophyte.loop.stop import resumes
from holophyte.stages import notes, standard
from store import pipelines, stages

FAILED = "stage_record_failed"
REFUSED = object()
RESTORED = "restored"
PINNED_CHECKS = {}
RELEASES = {"approve": ("pass", "next"), "babysit": ("fail", "on_fail"),
            "operator_note": ("fail", "on_fail")}


def guarded(conn, run_id, write, record, **extra):
    try:
        return record()
    except SignalExit:
        raise
    except (Exception, SystemExit) as error:
        try:
            store.record_event(
                conn, run_id, FAILED, f"{write} not recorded: {error}",
                level="detail",
                payload=json.dumps({"write": write, "error": repr(error),
                                    **extra}))
        except Exception:
            pass
        return REFUSED


def checks_guarded(conn, run_id, run_checks):
    ended = []

    def kept():
        try:
            return run_checks()
        except (store.RunEnded, RunSwept) as error:
            ended.append(error)

    result = guarded(conn, run_id, "pipeline_checks", kept, phase="run")
    if ended:
        raise ended[0]
    return result


def pin(run):
    conn, run_id = run.conn, run.run_id
    if conn is None or run_id is None:
        return
    resumed = guarded(conn, run_id, "inherit_pipeline", lambda: resumes(run))
    if resumed is False:
        guarded(conn, run_id, "pin_pipeline", lambda: _resolved(run))
    elif resumed is True:
        inherited = guarded(conn, run_id, "inherit_pipeline",
                            lambda: _inherit_pipeline(conn, run_id))
        if inherited not in (None, REFUSED):
            guarded(conn, run_id, "inherit_pipeline",
                    lambda: _carried(conn, run_id))


def _inherit_pipeline(conn, run_id):
    prev = predecessor(conn, run_id)
    pinned = pipelines.run_pipelines(conn, [prev]).get(prev)
    if (pinned is not None and not pinned.get("checks_unpinned")
            and checks_unpinned(conn, prev, pinned)):
        document = {key: value for key, value in pinned.items()
                    if key not in ("id", "revision")}
        document["checks_unpinned"] = True
        return pipelines.pin_pipeline(
            conn, run_id, document.get("name", standard.NAME), document)
    return pipelines.inherit_pipeline(conn, run_id, prev)


def _carried(conn, run_id):
    pinned = pipelines.run_pipelines(conn, [run_id]).get(run_id)
    if pinned is None or pinned.get("checks_unpinned"):
        return
    held = PINNED_CHECKS.get(_store_run(conn, predecessor(conn, run_id)))
    if held is not None:
        PINNED_CHECKS[_store_run(conn, run_id)] = held


def _resolved(run):
    conn, run_id = run.conn, run.run_id
    row = latest_profile(conn, run_id)
    notes = guarded(conn, run_id, "pipeline_notes",
                    lambda: current_notes(run.project))
    checks = guarded(conn, run_id, "pipeline_checks",
                     lambda: pinned_checks(run.project), phase="pin")
    raw, shown, secrets = ((), (), frozenset()) if checks is REFUSED else checks
    document = standard.resolve(run.project, row and row[1]["profile"],
                                None if notes is REFUSED else notes, shown)
    if checks is REFUSED:
        document["checks_unpinned"] = True
    (unpinned,) = conn.execute("SELECT pipelineId IS NULL FROM runs"
                               " WHERE id = ?", (run_id,)).fetchone()
    pinned = pipelines.pin_pipeline(conn, run_id, standard.NAME, document)
    if unpinned and checks is not REFUSED:
        PINNED_CHECKS[_store_run(conn, run_id)] = (list(raw), secrets)
    return pinned


def _store_run(conn, run_id):
    (path,) = [row[2] for row in conn.execute("PRAGMA database_list")
               if row[1] == "main"]
    return path, run_id


def pinned_raw_checks(conn, run_id):
    return PINNED_CHECKS.get(_store_run(conn, run_id))


def checks_unpinned(conn, run_id, pinned):
    if not isinstance(pinned, dict):
        return True
    if "checks_unpinned" in pinned:
        return bool(pinned["checks_unpinned"])
    stages = pinned.get("stages")
    if isinstance(stages, list) and any(
            isinstance(stage, dict) and "after" in stage for stage in stages):
        return False
    return _legacy_checks_unpinned(conn, run_id, pinned.get("id"))


def _legacy_checks_unpinned(conn, run_id, pipeline_id):
    if conn is None or run_id is None or pipeline_id is None:
        return False
    row = conn.execute(
        "SELECT ticketId, pipelineId, attempt FROM runs WHERE id = ?",
        (run_id,)).fetchone()
    if row is None or row[1] != pipeline_id:
        return False
    ticket_id, _, attempt = row
    current = run_id
    while current is not None:
        if _pin_checks_failed(conn, current):
            return True
        current, attempt = _inherited_predecessor(
            conn, ticket_id, pipeline_id, attempt, current)
    return False


def _pin_checks_failed(conn, run_id):
    return conn.execute(
        "SELECT 1 FROM runEvents e WHERE e.runId = ? AND e.kind = ?"
        " AND json_extract(e.payload, '$.write') = 'pipeline_checks'"
        " AND (json_extract(e.payload, '$.phase') = 'pin'"
        " OR (json_extract(e.payload, '$.phase') IS NULL"
        " AND NOT EXISTS (SELECT 1 FROM runEvents p"
        " WHERE p.runId = e.runId AND p.kind = 'phase_change'"
        " AND p.seq < e.seq))) LIMIT 1",
        (run_id, FAILED)).fetchone() is not None


def _inherited_predecessor(conn, ticket_id, pipeline_id, attempt, current):
    prev = conn.execute(
        "SELECT id, attempt, outcome, resumePhase, pipelineId FROM runs"
        " WHERE ticketId = ? AND attempt < ? ORDER BY attempt DESC LIMIT 1",
        (ticket_id, attempt)).fetchone()
    if prev is None or prev[4] != pipeline_id:
        return None, None
    prev_id, prev_attempt, outcome, resume_phase, _ = prev
    if outcome == "paused" and resume_phase in store.RESUMABLE_WORK_PHASES:
        return prev_id, prev_attempt
    if resume_phase in ("merge_gate", "merging") and not _started_fresh(
            conn, current):
        return prev_id, prev_attempt
    return None, None


def _started_fresh(conn, run_id):
    return conn.execute(
        "SELECT 1 FROM stageAttempts WHERE runId = ? AND stageId = 'implement'"
        " LIMIT 1", (run_id,)).fetchone() is not None


def notes_block(project, conn, run_id, target):
    found = guarded(conn, run_id, "pipeline_notes",
                    lambda: notes.block(project, conn, run_id, target))
    return "" if found is REFUSED else found


def predecessor(conn, run_id):
    (previous,) = conn.execute(
        "SELECT old.id FROM runs old JOIN runs current"
        " ON old.ticketId = current.ticketId WHERE current.id = ?"
        " AND old.id != current.id ORDER BY old.attempt DESC LIMIT 1",
        (run_id,)).fetchone()
    return previous


def stage_roles(conn, run_id, stage_id):
    row = conn.execute(
        "SELECT p.document FROM runs r JOIN pipelines p ON p.id = r.pipelineId"
        " WHERE r.id = ?", (run_id,)).fetchone()
    found = [stage for stage in json.loads(row[0])["stages"]
             if stage["id"] == stage_id] if row else []
    return found[0]["roles"] if found else ()


class Attempt:
    def __init__(self, conn, run_id, stage_id, sha, detail, wt=None,
                 verbatim=()):
        self.conn, self.run_id, self.stage_id = conn, run_id, stage_id
        self.sha, self.wt, self.verbatim = sha, wt, verbatim
        self.detail, self.closed = dict(detail), False
        self.id = None
        if conn is not None and run_id is not None:
            self.id = self._open()

    def _open(self, **mark):
        conn, run_id = self.conn, self.run_id
        return guarded(conn, run_id, "open_stage", lambda: stages.open_stage(
            conn, run_id, self.stage_id, self.sha, self.detail,
            verbatim=self.verbatim, **mark))

    @property
    def recording(self):
        return self.id not in (None, REFUSED) and not self.closed

    def note(self, **detail):
        self.detail.update(detail)

    def close(self, outcome, edge, sha=None, **detail):
        self.detail.update(detail)
        if not self.recording:
            return
        self.closed = True
        conn, run_id = self.conn, self.run_id
        guarded(conn, run_id, "close_stage", lambda: stages.close_stage(
            conn, self.id, outcome, edge, sha,
            stage_roles(conn, run_id, self.stage_id), self.detail,
            verbatim=self.verbatim))

    def __enter__(self):
        return self

    def __exit__(self, kind, error, trace):
        if error is not None:
            self.close_at_head(
                "error" if isinstance(error, InfraFailure) else "fail", "end",
                error=str(error))
        return False

    def close_at_head(self, outcome, edge, **detail):
        if not self.recording:
            return
        head = guarded(self.conn, self.run_id, "stage_head", self.head)
        self.close(outcome, edge, None if head is REFUSED else head, **detail)


    def head(self):
        if self.wt is None or not self.wt.exists():
            return self.sha
        return sh(["git", "rev-parse", "HEAD"], cwd=self.wt, env=git_environment())


def fix_round(conn, run_id, stage_id, sha, detail, wt, fix):
    with Attempt(conn, run_id, stage_id, sha, detail, wt=wt) as attempt:
        try:
            fixed = fix()
        except MergeParked:
            attempt.close_at_head("fail", "park")
            raise
        attempt.close("pass", "next", fixed)
    return fixed


def head(conn, run_id, wt):
    found = guarded(conn, run_id, "stage_head", lambda: sh(
        ["git", "rev-parse", "HEAD"], cwd=wt, env=git_environment()))
    return None if found is REFUSED else found


class Deferred(Attempt):
    def __init__(self, conn, run_id, stage_id, sha, detail, wt=None):
        super().__init__(None, None, stage_id, sha, detail, wt)
        self.conn, self.run_id, self.mark = conn, run_id, None
        if conn is not None and run_id is not None:
            self.mark = guarded(conn, run_id, "stage_read", lambda: (
                int(time() * 1000), conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) FROM runEvents"
                    " WHERE runId = ?", (run_id,)).fetchone()[0]))

    def opened(self):
        if self.id is None and self.mark not in (None, REFUSED):
            started, seq = self.mark
            self.id = self._open(now=started, open_seq=seq)
        return self

    def __exit__(self, kind, error, trace):
        if error is not None:
            self.opened()
        return super().__exit__(kind, error, trace)


def verified_last(conn, run_id, sha):
    if conn is None or run_id is None or sha is None:
        return False
    rows = guarded(conn, run_id, "stage_read", lambda: conn.execute(
        "SELECT stageId, outcome, outputSha FROM stageAttempts WHERE runId = ?"
        " ORDER BY id DESC", (run_id,)).fetchall())
    if rows is REFUSED:
        return False
    for row in rows:
        stage_id, _, output = tuple(row)
        if output == sha and stage_id not in STANDARD_STAGES:
            continue
        if tuple(row)[::2] != ("implement", sha):
            return tuple(row) == ("verify", "pass", sha)
    return False


def skip(conn, run_id, stage_id, reason, sha=None, verbatim=False):
    if conn is not None and run_id is not None:
        guarded(conn, run_id, "skip_stage", lambda: stages.skip_stage(
            conn, run_id, stage_id, reason, sha, verbatim=verbatim))


def repeats(conn, run_id, stage_id, sha, outcome, edge, detail):
    row = guarded(conn, run_id, "stage_read", lambda: conn.execute(
        "SELECT inputSha, outcome, edge, detail FROM stageAttempts"
        " WHERE runId = ? AND stageId = ? ORDER BY id DESC LIMIT 1",
        (run_id, stage_id)).fetchone())
    return row not in (None, REFUSED) and (
        tuple(row[:3]) == (sha, outcome, edge) and json.loads(row[3]) == detail)


def span(conn, run_id, stage_id, sha, outcome, edge, detail, times=None):
    started, ended = times or (None, None)
    opened = guarded(conn, run_id, "open_stage", lambda: stages.open_stage(
        conn, run_id, stage_id, sha, detail, now=started))
    if opened is not REFUSED:
        guarded(conn, run_id, "close_stage", lambda: stages.close_stage(
            conn, opened, outcome, edge, sha, (), None, now=ended))


def recorded(conn, run_id, stage_id, key, value):
    return conn.execute(
        "SELECT 1 FROM stageAttempts s JOIN runs old ON old.id = s.runId"
        " JOIN runs current ON current.ticketId = old.ticketId"
        " WHERE current.id = ? AND s.stageId = ?"
        " AND json_extract(s.detail, '$.' || ?) = ?",
        (run_id, stage_id, key, value)).fetchone() is not None


def waiting(conn, run_id, sha, approve, ready=False):
    if conn is None or run_id is None:
        return
    detail = guarded(conn, run_id, "stage_read",
                     lambda: _park_detail(conn, run_id, approve(), ready))
    Attempt(conn, run_id, "waiting", sha, {} if detail is REFUSED else detail)


def _park_detail(conn, run_id, approve, ready):
    (kind,) = conn.execute("SELECT parkKind FROM runs WHERE id = ?",
                           (run_id,)).fetchone()
    (summary,) = conn.execute(
        "SELECT summary FROM runEvents WHERE runId = ? AND kind ="
        " 'phase_change' ORDER BY seq DESC LIMIT 1", (run_id,)).fetchone()
    reason = summary.partition(": ")[2]
    if ready == RESTORED:
        ready = _waited_for_approval(conn, run_id)
    if approve == "human" and ready:
        kind = "approval"
    return {"kind": kind, "reason": reason, "approve": approve}


def _waited_for_approval(conn, run_id):
    row = conn.execute(
        "SELECT json_extract(s.detail, '$.kind') FROM stageAttempts s"
        " JOIN runs old ON old.id = s.runId JOIN runs current"
        " ON current.ticketId = old.ticketId WHERE current.id = ?"
        " AND s.stageId = 'waiting' ORDER BY s.id DESC LIMIT 1",
        (run_id,)).fetchone()
    return row is not None and row[0] == "approval"


def release(run):
    conn, run_id = run.conn, run.run_id
    if conn is None or run_id is None:
        return
    parked = guarded(conn, run_id, "stage_read", lambda: conn.execute(
        "SELECT s.id, s.runId, s.inputSha FROM stageAttempts s"
        " JOIN runs old ON old.id = s.runId JOIN runs current"
        " ON current.ticketId = old.ticketId WHERE current.id = ?"
        " AND old.id != current.id AND s.stageId = 'waiting'"
        " AND s.endedAt IS NULL", (run_id,)).fetchall())
    for attempt_id, parked_run, sha in [] if parked is REFUSED else parked:
        guarded(conn, run_id, "close_stage", lambda: _released(
            conn, attempt_id, parked_run, sha))


def _released(conn, attempt_id, parked_run, sha):
    marks = ", ".join("?" * len(RELEASES))
    row = conn.execute(
        'SELECT i.id, i."action", i.source, i.actor, i.at FROM interventions i'
        " JOIN runs r ON r.id = i.runId WHERE i.runId = ?"
        " AND r.outcome = 'abandoned'"
        f' AND i."action" IN ({marks}) ORDER BY i.id DESC LIMIT 1',
        (parked_run, *RELEASES)).fetchone()
    if row is None:
        return
    intervention, action, source, actor, at = row
    stages.close_stage(conn, attempt_id, *RELEASES[action], sha, (),
                       {"release": action, "source": source, "actor": actor,
                        "intervention": intervention}, now=at)
