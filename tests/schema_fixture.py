"""Expected store columns, independent of the schema DDL, and a store
moved one version ahead the way a newer build's additive migration moves it."""
import json
import sqlite3

import store

DOCUMENTED_COLUMNS = {
    "projects": {
        "id", "linearTeamId", "repoPath", "defaultBranch", "autonomyProfile",
        "highRiskPaths", "verificationDefault", "activeRunId",
        # Store-owned: when the supervisor's board fallback last asked
        # Linear for the ready listing, so `board_ask_sec` throttles
        # across passes and restarts (KO-434).
        "admission", "holdNote", "boardAskedAt",
        "launchBackoffUntil", "launchBackoffReason",
        # Store-owned: the last ticket number handed out (KO-733).
        "ticketSeq",
    },
    "tickets": {
        "id", "projectId", "linearIssueId", "linearIdentifier", "title",
        "status", "acceptanceCriteria", "verificationCommands", "timeBoxMs",
        "affinity", "dependsOn", "activeRunId", "lastRunId", "blockedQuestion",
        "splitDepth", "mirroredAt",
        # Store-owned: the Linear body the claim-time mirror last read, so
        # the daemon serves the contract the run worked from (KO-328).
        "body",
        # Claim-time Linear issue URL for console ticket links (KO-478).
        "url", "boardState", "boardStateType",
        # Board-owned fields, the current revision and a pending push (KO-733).
        "boardColumn", "priority", "labels", "filedAt", "boardUpdatedAt",
        "revision", "pushState", "pushFrom", "pushAt", "goneSince",
        "parentTicketId",
    },
    "ticketCriteria": {
        "id", "ticketId", "criterion", "position", "text", "witnessKind",
        "witnessTarget", "status", "source", "at", "steerNoteId",
    },
    "runs": {
        "id", "ticketId", "projectId", "attempt", "phase", "workerId",
        "providerSessionId", "branch", "prUrl", "parkKind", "startedAt",
        "lastHeartbeat",
        "endedAt", "reviewRoundCount", "outcome", "outcomeReason", "failureKind",
        "workingMs", "workStartedAt", "verifyMs", "verifyStartedAt",
        # Store-owned: the merge commit a merged run landed on main as, so
        # the ticket-to-commit link is a column and not a grep of git log.
        "mergeSha",
        "candidateSha",
        "approvedSha", "approvedAt", "approvedBy",
        # Store-owned: the review-round cap the loop gave the run, so the
        # console sizes the round timeline by it rather than a constant.
        "reviewRoundCap",
        "prSeenAt",
        "prSeenThreads",
        "prSeenOpenThreads",
        "prSeenOpenThreadsFloor",
        # Store-owned: the checks rollup and review decision the same read
        # saw, so `/attention`'s `pr_open` item carries them (KO-368).
        "prSeenChecks",
        "prSeenReview",
        # Store-owned: the pull request's title the same read saw (KO-622).
        "prSeenTitle", "prSeenState",
        "prSeenAdditions", "prSeenDeletions", "prSeenChangedFiles",
        "prSeenPreviewUrl", "prSeenScreenshots", "prSeenVideos",
        # Store-owned, not a documented field: §5 requires a resume to
        # "re-enter the phase it left" and leaves the mechanism to us, so
        # `resume()` reads the parked phase from this column.
        "resumePhase", "stopRequested", "workerPid",
        # Store-owned too: the ticket's estimate as it stood at the claim, so
        # a finished run's estimate-vs-actual does not move when the ticket's
        # own `timeBoxMs` is later re-mirrored.
        "timeBoxMs",
        # Store-owned as well: the ticket's contract frozen at the claim, so
        # the merge gate can tell a body edited mid-run from the one the run
        # was worked to.
        "ticketSnapshot",
        # Store-owned: whether a failure is evidence about the ticket
        # (`work`) or about the factory's own plumbing (`infra`), so the
        # escalation count can leave the second kind out.
        "outcomeClass",
        # Store-owned: the hostname that claimed the run, so a store read on
        # another machine can say where each live run is executing.
        "host",
        # Store-owned: the ticket revision the run was claimed at (KO-733).
        "revision", "storyGeneration",
        "pipelineId",
    },
    "pipelines": {
        "id", "projectId", "name", "revision", "format", "digest", "document",
        "createdAt",
    },
    "stageAttempts": {
        "id", "runId", "stageId", "attempt", "startedAt", "endedAt",
        "inputSha", "outputSha", "outcome", "edge", "openSeq", "agentSeconds",
        "inputTokens", "outputTokens", "costUsd", "detail",
    },
    "councilSeats": {
        "id", "runId", "round", "seat", "route", "status", "verdict", "score",
        "reply", "reason", "seconds", "startedAt", "endedAt",
    },
    "ledger": {
        "id", "runId", "ticketId", "at", "kind", "text", "source",
    },
    "reviewRounds": {
        "id", "runId", "round", "verificationResults", "verdict", "findings",
        "findingsFingerprint", "reviewerModel", "startedAt", "endedAt", "reply",
        "consolidatedBy",
    },
    "runEvents": {
        "id", "runId", "projectId", "seq", "level", "kind", "summary", "payload", "at",
        "scoutId",
    },
    "interventions": {
        "id", "runId", "projectId", "source", "trigger", "action", "question",
        "guidance", "at", "note", "actor", "firingId",
    },
    "linearDeliveries": {"deliveryId", "processedAt"},
    # Store-owned, not a documented table: the supervisor sweep's per-run
    # strike tally, which exists because "silent on two consecutive sweeps"
    # has to survive between two sweep invocations.
    "sweepStrikes": {"runId", "strikes", "lastSeen"},
    # Store-owned as well: one row per `--supervise` process, bumped on every
    # pass, so a reader can tell a live watcher from a dead one.
    "supervisorHeartbeats": {"pid", "startedAt", "lastBeat", "passes", "host"},
    # And one row per self-merge re-exec of the loop, so the sweep can tell a
    # restart that came back from one that died in the exec.
    "loopRestarts": {"id", "projectId", "sha", "at", "returnedAt",
                     "reportedAt"},
    # Each version of a ticket's board-owned fields (KO-733).
    "ticketRevisions": {"ticketId", "revision", "at", "author", "title",
                        "body", "priority", "labels", "boardColumn"},
    # A note on a ticket and its post to the board, deduplicated (KO-733).
    "ticketNotes": {"id", "ticketId", "runId", "at", "author", "kind",
                    "dedupKey", "text", "postedAt", "postError"},
    # Where each gap's lesson landed on the correction ladder, append-only.
    "gapLayers": {"id", "ticketId", "layer", "note", "carriedBy", "author",
                  "at", "foundBy"},
    "stories": {"ticketId", "state", "generation", "standingOrders",
                "approvedRevision", "approvedPlan", "approvedBy", "approvedAt",
                "closedSha", "closedAt", "witnessPaths"},
    "storyWitnesses": {"storyId", "key", "criterion", "file", "command",
                       "source", "sourceHash", "completedBy"},
    "storyChildren": {"ticketId", "witnessKey", "storyId", "role"},
    "witnessResults": {"id", "storyId", "witnessKey", "mainSha", "verdict",
                       "redKind", "verifier", "fileHash", "evidencePath",
                       "seconds", "at", "carriedFrom"},
    "storyDecisions": {"id", "storyId", "ticketId", "kind", "question",
                       "options", "defaultOption", "answer", "answeredBy",
                       "answeredAt", "at"},
    # A fix commit's FOLLOW_UP line, pending until its run merges.
    "followUps": {"id", "runId", "ticketId", "commitSha", "kind", "kindGiven",
                  "text", "path", "line", "fingerprint", "createdAt",
                  "settledAt", "filedAs", "duplicateOf", "error"},
    # A story child's follow-up proposed as a new child, outside the plan.
    "storyProposals": {"id", "storyId", "followUpId", "raisedBy", "title",
                       "body", "state", "childTicketId", "decidedBy",
                       "decidedAt", "at"},
    # A maintainer's steer: a ticket's amendment or hint, or a send-back.
    "steerNotes": {"id", "ticketId", "runId", "kind", "note", "author", "at",
                   "interventionId", "eventId", "consumedBy", "consumedAt",
                   "interrupt", "withdrawnBy"},
    "scouts": {"id", "projectId", "ask", "kind", "links", "leadRoute",
               "leadSession", "helperRoute", "swarm", "helperTurns", "waves",
               "budgetMin", "phase", "reason", "baseSha", "host", "pid",
               "createdAt", "startedAt", "heartbeatAt", "endedAt", "totals",
               "subjectKind", "subjectRef", "title"},
    "scoutReports": {"id", "scoutId", "pass", "report", "at"},
    "scoutTasks": {"id", "scoutId", "pass", "wave", "question", "title",
                   "paths", "mode", "route", "phase", "startedAt", "endedAt",
                   "durationMs", "tokens", "costUsd", "excerpt"},
    "scoutActions": {"id", "scoutId", "pass", "position", "item", "ticketKey",
                     "filedAt", "setAsideAt"},
    "threadMessages": {"id", "projectId", "scoutId", "author", "mode", "text",
                       "blocks", "answersId", "at", "consumedBy", "consumedAt"},
    "automationFirings": {"id", "projectId", "automation", "revision",
                          "subject", "cause", "firingKey", "mode", "state",
                          "reason", "detail", "createdAt", "settledAt",
                          "leaseUntil", "workerPid"},
    "automationPauses": {"id", "automation", "note", "actor", "createdAt",
                         "clearedAt", "clearNote"},
    "mergeHolds": {"id", "projectId", "sha", "checks", "firingId", "heldAt",
                   "endedAt", "endReason"},
}


def move_ahead_additively(path, **floor):
    """Move the store at `path` to `SCHEMA_VERSION + 1` as an additive bump.

    One nullable column added, the stamp raised and a `migrate` note written
    in one transaction; `floor` is the note's `readableFrom=`, omitted for a
    note without the key."""
    newer = store.SCHEMA_VERSION + 1
    note = json.dumps({"from": store.SCHEMA_VERSION, "to": newer, **floor,
                       "build": "newer", "at": 0})
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE runs ADD COLUMN futureNote TEXT")
        conn.execute(
            'INSERT INTO interventions (source, "trigger", action, note, at)'
            " VALUES ('factory', 'manual', 'migrate', ?, 0)", (note,))
        conn.execute(f"PRAGMA user_version = {newer}")
    conn.close()


def without_actions(path, version, *actions):
    """Stamp the store at `path` `version`, its `interventions` CHECK rebuilt
    without `actions`, as the build before them left it; rows kept."""
    with sqlite3.connect(path) as conn:
        (ddl,) = conn.execute("SELECT sql FROM sqlite_master"
                              " WHERE name = 'interventions'").fetchone()
        for action in actions:
            ddl = ddl.replace(f", '{action}'", "")
        conn.executescript(
            "PRAGMA foreign_keys = OFF;\n"
            + ddl.replace("TABLE interventions", "TABLE interventions_new", 1)
            + ";\nINSERT INTO interventions_new SELECT * FROM interventions;\n"
            "DROP TABLE interventions;\n"
            "ALTER TABLE interventions_new RENAME TO interventions;\n"
            f"PRAGMA user_version = {version:d};\n")
    conn.close()


# `interventions` exactly as schema version 4 shipped it: 'requeue' in the
# action CHECK, 'approve' not yet. Kept verbatim so the migration test is
# that a real version-4 store is carried to 5 with its rows intact.
VERSION_4_INTERVENTIONS_TABLE = """
CREATE TABLE IF NOT EXISTS interventions (
    id        INTEGER PRIMARY KEY,
    runId     INTEGER NOT NULL REFERENCES runs (id),
    source    TEXT    NOT NULL CHECK (source IN ('supervisor', 'human')),
    "trigger" TEXT    NOT NULL
        CHECK ("trigger" IN ('time_box', 'off_criteria', 'looping',
                             'review_stuck', 'linear_cancelled', 'manual')),
    "action"  TEXT    NOT NULL
        CHECK ("action" IN ('redirect', 'kill', 'extend_time_box', 'resume',
                            'close_out', 'requeue')),
    question  TEXT,
    guidance  TEXT,
    at        INTEGER NOT NULL
);
"""
