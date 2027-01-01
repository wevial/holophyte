"""The public surface of the `store` package, held to explicit allow-lists.

Every public function is porting work for the Rust replacement. Additions
and removals must be deliberate: these lists hold the package, schema,
read and working-clock surfaces. Operator names are also read from
the runbook so the protocol and module cannot drift.

Run: python3 -m unittest discover -s tests -p 'test_store*' -v
"""
from __future__ import annotations

import inspect
import re
import unittest
from pathlib import Path
from unittest.mock import patch

import store
import store.automations
import store.board
import store.console_asks
import store.council
import store.criteria
import store.follow_ups
import store.gap_layers
import store.operate
import store.pipelines
import store.read
import store.run_reads
import store.schema
import store.scout_thread
import store.scouts
import store.stages
import store.steer_notes
import store.stories
import store.story_proposals
import store.tickets
import store.working

# Alphabetical. Edit this list in the same change that adds or removes a
# public function, and say why in the commit.
EXPECTED = [
    # KO-592: `--abort`, an emergency stop recorded before the run is marked.
    "abort",
    # KO-258: the operator's `--approve`, the release of a run parked in
    # `awaiting_merge_approval`, one transaction like `requeue`.
    "approve",
    # `--approve` of a run swept as review_stuck or
    # criterion_stuck, released at the commit its last review judged.
    "approve_swept",
    # KO-262: `--babysit`, the release of a run parked on its pull request
    # back to the babysitter; `approve`'s transaction with its own action
    # (`shepherd` until KO-374 renamed it with the rows).
    "babysit",
    "claim",
    "clear_merge_sha",  # KO-582: named writers replace loop SQL.
    "clear_push",  # KO-740: a store-mode push landed or dropped.
    "contract_drift",
    "contract_snapshot",
    "ensure_project",
    "register_project",  # KO-586: explicit project registration and admission.
    "list_projects",
    "set_admission",
    "findings_fingerprint",
    "findings_overlap",
    "heartbeat",
    "hold",  # KO-578: project admission operator verbs.
    "init",
    "latest_supervisor_heartbeat",
    # KO-747: a store-mode note's post, accepted or failed, by the host sweep.
    "mark_note_failed",
    "mark_note_posted",
    "mirror_ticket",
    "open",
    # KO-256: `[merge] approve = "human"` parks a live run in
    # `awaiting_merge_approval` and frees its lease without ending it.
    "park",
    "pickable",
    # KO-343: the scheduler's one-read count of the claimable queue.
    "pickable_tickets",
    # KO-736: the mirror's revision of a ticket's board-owned fields.
    "record_board_fields",
    "record_agent_session",  # KO-569: latest session and ordered event history.
    "record_event",
    "record_intervention",
    # KO-250: the run's narrative lives in the store; `projection.ledger()` writes
    # the row here before it posts the board comment that projects it.
    "record_ledger",
    "record_loop_restart",
    "record_loop_return",
    # HOLO-939: record a landed direct merge's sha before post-merge cleanup
    # and after-merge commands run.
    "record_merge_landed",
    # KO-742: a ticket's board note, written with its ledger entry in store
    # mode for the host sweep to post.
    "record_note",
    # KO-368: what one read of a parked run's pull request saw, the four
    # `runs.prSeen*` columns in one statement, for `park()` and the loop's
    # reconcile alike.
    "record_pr_seen",
    # KO-740: a store-mode status push, queued for the host sweep.
    "record_push",
    # KO-665: a project-level decision, recorded with no run.
    "record_project_intervention",
    "record_review_round",
    "record_strike",
    "record_supervisor_heartbeat",
    # The note of the pause holding a parked run, for the operator's commands.
    "parked_pause",
    "pause",
    "release",
    "release_hold",
    # KO-665: a foreign key naming a dropped table, rewritten by API with a
    # dry run and a recorded decision instead of by hand in `sqlite_master`.
    "repair_references",
    # KO-297: the operator's `--repoint`, a parked candidate moved to a
    # rebuilt branch tip as a recorded intervention instead of raw SQL.
    "repoint",
    # KO-223: the operator's requeue-after-failure, one transaction behind
    # `--requeue`, so the ladder's rung-3 pair is a rung-1 command.
    "requeue",
    # KO-365: the merge gate's conflict reason, recognised by `requeue()`
    # and the loop's `--requeue` candidate read alike.
    "is_gate_conflict",
    "render_state_graph",
    "render_state_graph_section",
    # a merged revert reopens its original, off the §3 walk graph.
    "reopen_merged",
    "resume",
    "run_contract",
    "run_phase",
    "set_board_state",
    "set_branch",
    "set_gone_since",  # KO-739: the store-mode sweep's gone stamp.
    "set_outcome_reason",
    "set_phase",
    # HOLO-464: the console's mark-ready records the pull request ready.
    "set_pr_seen_state",
    "set_pull_request",
    "set_question",
    # KO-321: the review-round cap the loop gave a run, written where the
    # loop computes it so `/runs/N` serves the cap this run had.
    "set_review_round_cap",
    "stamp_board_ask",
    "transaction",
    "transition",
    "unreturned_loop_restarts",
    "walk_ticket",
]

# Alphabetical, same rule, for the classes the `store` package exposes:
# the exceptions a caller matches on are surface too, each an error
# variant the Rust port carries — two re-exported from `store/tickets.py`.
EXPECTED_CLASSES = [
    "ApproveRefused",
    "ClaimConflict",
    "GuidanceNotAccepted",
    "IllegalTransition",  # Shared ticket-status and run-phase refusal.
    "Pickability",
    "RepointRefused",
    "RequeueRefused",
    "ResumeRefused",
    # Phase 3 stage 3: a store-mode claim's revision moved since admission.
    "RevisionMoved",
    "RunEnded", "SchemaNewer", "SchemaOlder",  # Schema compatibility refusals.
]

# Alphabetical, same rule, for `store/schema.py`: KO-391 moved the schema,
# the migration ladder and the connection there; the package re-exports
# them so `store.open()` still answers.
EXPECTED_SCHEMA = [
    "init",
    # KO-661: the newest migrate note, read by the report header and by
    # open() for the floor an older build may open a newer store from.
    "latest_migration_note",
    "open",
    "transaction",
]

# Alphabetical, same rule. One read per SELECT the factory used to embed;
# a read that fetches the same row with a different column subset is not a
# new function but a wider row type.
EXPECTED_READ = [
    # KO-245: the `serve` daemon's `/attention` reads.
    "blocked_tickets",
    # Phase 3 stage 3: the store's ready queue.
    "claimable",
    # HOLO-439: the host sweep's read of a run's last refusal, so a kept
    # worktree's unchanged reason is not recorded again.
    "latest_event_summary",
    # KO-250: a run's ledger entries, oldest first.
    "ledger",
    # HOLO-145: `holo follow`'s ledger entries across runs after an id.
    "ledger_after",
    # KO-278: the `serve` daemon's `/ledger` window across runs.
    "ledger_since",
    # Consolidation stage 1: the host daemon's bound on one store's lock
    # wait, so a locked store is its project's error inside a client's
    # request limit. Not a read; the context `open_readonly()` reads in.
    "lock_wait",
    # KO-269: the `serve` daemon's `/runs/N` reads.
    "narrative_events",
    # HOLO-145: `holo follow`'s narrative events across runs after an id.
    "narrative_events_after",
    "newest_ended_rounds",
    # KO-280: the `serve` daemon's `/board` read of the open tickets.
    "open_tickets",
    "open_readonly",
    # The `/board` read of the open stories and their children.
    "open_stories",
    # KO-747: the store-mode notes the host sweep has yet to post.
    "pending_notes",
    # Whether a parked ticket waits on its pull request, which
    # `/attention` serves as `pr_open` and a stuck wait does not count.
    "parked_on_pull_request",
    # HOLO-614: the runs of one ticket on one pull request, so a successor
    # run reads the full-suite label and reproduction its parked run left.
    "pull_request_runs",
    # HOLO-250: the `serve` daemon's Floor read of the ready tickets whose
    # last run ended, waiting for the next claim.
    "queued_tickets",
    # KO-409: the supervisor's read of the ready tickets owed a loop,
    # however they became ready.
    "ready_tickets",
    # HOLO-443: a pull request question's ticket's dependencies and
    # dependents, for the ask prompt.
    "related_tickets",
    "review_rounds",
    "rounds_of",
    "run_detail",
    # HOLO-720: the `serve` daemon's `/search` read of the tickets, runs,
    # scouts and review findings that hold the text.
    "search",
    # The `serve` daemon's `/tickets?q=` read of the tickets whose
    # identifier, title, labels or body hold the text.
    "search_tickets",
    "strike",
    # The `/attention` and `--status` read of the waits only a
    # person can end.
    "stuck_waits",
    # KO-218: the `serve` daemon's supervisor read, so it needs nothing from
    # `store` itself.
    "supervisor_beat",
    "ticket_by_id",
    # KO-328: the `serve` daemon's `/tickets/KO-n` read of one mirrored
    # ticket, body included.
    "ticket_by_identifier",
    # KO-737: a ticket's revisions, newest first, for `/tickets/KO-n`.
    "ticket_revisions",
    # KO-747: a ticket's notes, oldest first, for `/tickets/KO-n`.
    "ticket_notes",
    # HOLO-350: a ticket's runs with their round counts, newest first, for
    # `/tickets/KO-n`.
    "ticket_runs",
]

ROOT = Path(__file__).resolve().parent.parent
RUNBOOK = ROOT / "docs" / "operating" / "runbook.md"

def public_functions(module=store):
    """Public function names of `module` without a leading `_`.

    The `store` package is checked by namespace — a name bound on `store`
    counts, so the `open`/`init`/`transaction` re-exports from
    `store.schema` stay surface. Any other module is checked by
    `__module__`, so names it merely imports (`dataclass`, `Path`) do not.
    """
    return sorted(
        name
        for name, obj in inspect.getmembers(module, inspect.isfunction)
        if not name.startswith("_")
        and (module is store or obj.__module__ == module.__name__)
    )


def public_classes(module=store):
    """Names of the classes `module` exposes without a leading `_`."""
    return sorted(
        name for name, obj in inspect.getmembers(module, inspect.isclass)
        if not name.startswith("_")
        and (module is store or obj.__module__ == module.__name__)
    )


def operator_api_names():
    """The backticked names in the runbook's "Operator store API" rung."""
    text = RUNBOOK.read_text()
    match = re.search(
        r"\*\*Operator store API, by name\.\*\*(.*?)even when", text, re.S
    )
    assert match, "the runbook no longer has the operator store API rung"
    return re.findall(r"`([a-z_]+)`", match.group(1))


class StoreSurfaceTests(unittest.TestCase):
    def test_loop_has_no_raw_state_updates(self):
        pattern = re.compile(r"\bUPDATE\s+(?:runs|tickets|projects)\b", re.I)
        matches = [
            f"{path.relative_to(ROOT)}:{source.count(chr(10), 0, match.start()) + 1}"
            for path in sorted((ROOT / "holophyte").rglob("*.py"))
            for source in [path.read_text()]
            for match in pattern.finditer(source)
        ]
        self.assertEqual(matches, [], "raw store writes: " + ", ".join(matches))

    def test_enum_refactor_preserves_exported_names_and_values(self):
        from tests.store_enums_fixture import BASELINE

        for name, expected in BASELINE.items():
            with self.subTest(name=name):
                self.assertEqual(getattr(store, name), expected)

    def test_public_functions_match_the_allow_list(self):
        for module, expected in ((store, EXPECTED),
                                 (store.schema, EXPECTED_SCHEMA),
                                 (store.criteria, ["amend", "backfill", "current",
                                                   "numbers",
                                                   "record_criteria"]),
                                 # KO-750: the native board's writers;
                                 # KO-753: moves/cancels; HOLO-404: check reader;
                                 # a merged revert reopens its ticket.
                                 (store.board, ["cancel_ticket", "check_ticket",
                                                "edit_ticket",
                                                "file_ticket", "move_ticket",
                                                "reopen_reverted",
                                                "resolve_dependencies",
                                                "ticket_problems"]),
                                 # KO-457: persisted work boundaries and live read;
                                 # HOLO-109: `chain_work`, a clock summed over a chain.
                                 (store.working, ["agent_work", "chain_work",
                                                  "effective_work",
                                                  "settle_work", "verify_work",
                                                  "working"]),
                                 # The run reads `store.read` re-exports.
                                 (store.run_reads, ["admission_changes",  # HOLO-402
                                                    "approved_candidate",
                                                    "babysit_note",
                                                    # HOLO-326: `/runs/N`'s
                                                    # criteria over a chain.
                                                    "criteria_events",
                                                    "ended_runs",
                                                    "failed_attempts_since",
                                                    "finished_runs",
                                                    # HOLO-603: `/history`'s
                                                    # filter labels and counts.
                                                    "implementer_labels",
                                                    # HOLO-595: `holo patrol`.
                                                    "last_ended_runs",
                                                    "last_event_at",
                                                    "last_independent_verdict",
                                                    "latest_human_intervention_at",
                                                    # HOLO-396: config last save.
                                                    "latest_intervention",
                                                    "live_runs", "merged_runs",
                                                    "newest_run_id",
                                                    # HOLO-155: the merge
                                                    # route's park facts.
                                                    "park_facts",
                                                    "recent_failed_runs",
                                                    # HOLO-331: `/history`'s
                                                    # open and recent runs.
                                                    "recent_runs",
                                                    # HOLO-834: the revert a
                                                    # run and a ticket carry.
                                                    "reverted_runs",
                                                    "reverted_tickets",
                                                    # HOLO-466: the review cap
                                                    # a ticket's runs recorded.
                                                    "round_caps",
                                                    # HOLO-109: a run's chain
                                                    # of its ticket's runs.
                                                    "run_chains",
                                                    # HOLO-603: the same.
                                                    "run_counts",
                                                    "run_snapshot",
                                                    # HOLO-625: `/merge-queue`'s
                                                    # run per pull request.
                                                    "runs_for_prs",
                                                    "stranded_runs",
                                                    "stranded_tickets",
                                                    "toil_since",
                                                    # HOLO-495: `/runs/N`'s
                                                    # witness pre-check.
                                                    "witness_prechecks"]),
                                 # A run's pipeline, pinned from its document
                                 # or inherited by a continuation, read, and
                                 # a document's revision.
                                 (store.pipelines, ["inherit_pipeline",
                                                    "pin_pipeline",
                                                    "pipeline_revision",
                                                    "run_pipelines"]),
                                 # Each stage attempt of a run, opened and
                                 # closed or recorded skipped, read, and each
                                 # stage's window numbers.
                                 (store.stages, ["close_stage", "open_stage",
                                                 "skip_stage",
                                                 "stage_attempts",
                                                 "stage_numbers"]),
                                 # HOLO-870: each reviewer seat's row in a
                                 # council review round.
                                 # The consolidator's route on a
                                 # consolidated council round.
                                 (store.council, ["record_consolidator",
                                                  "record_seat"]),
                                 # The gap layer record's writer and count;
                                 # HOLO-66: `gap_finder_counts`, by finder.
                                 (store.gap_layers, ["gap_finder_counts",
                                                     "gap_layer_counts",
                                                     "record_gap_layer"]),
                                 # HOLO-201: a console ask recorded with its
                                 # park's release, read back and answered.
                                 (store.console_asks, ["answered", "ask", "asks",
                                                       "pending"]),
                                 # HOLO-174: a merged run's FOLLOW_UP rows,
                                 # captured pending and settled at the merge.
                                 # HOLO-252: `settle_superseded`, a row a later
                                 # fix turn's ADDRESS(follow-up N) line fixed.
                                 # HOLO-344: `follow_ups_since`, the
                                 # findings window's follow-up rows.
                                 # HOLO-939: `link_follow_up`,
                                 # `unlink_follow_up`,
                                 # `settle_linked_follow_ups`,
                                 # `unlink_ticket_follow_ups`.
                                 (store.follow_ups, ["address_follow_up",
                                                     "filed_drafts",
                                                     "follow_ups_since",
                                                     "link_follow_up",
                                                     "pending_follow_ups",
                                                     "record_follow_up",
                                                     "settle_duplicate",
                                                     "settle_filed",
                                                     "settle_ledger",
                                                     "settle_linked_follow_ups",
                                                     "settle_superseded",
                                                     "settle_unfiled",
                                                     "unlink_follow_up",
                                                     "unlink_ticket_follow_ups"]),
                                 # HOLO-225: `holo steer`'s notes, routed by
                                 # the ticket's state, read and consumed.
                                 # HOLO-226: `close` ends a live run's steer
                                 # admission once no implementer turn remains.
                                 # HOLO-228: `interrupting` is the heartbeat's
                                 # ask for a `--now` note to stop the turn;
                                 # `babysat_interrupts` the babysit fix
                                 # turn's `--now` notes its resume carries.
                                 # HOLO-229: `withdraw` and its readers,
                                 # `standing` and `withdrawn_events`.
                                 # HOLO-324: `chain_notes`, a run chain's
                                 # notes as `/runs/N` serves them.
                                 # HOLO-471: `adopted_revision`, the later
                                 # revision a live run's amendment adopts.
                                 # HOLO-485: `console_notes`, every console
                                 # note's text on a ticket, kept off GitHub.
                                 (store.steer_notes, ["adopted_revision",
                                                      "amendments",
                                                      "babysat_interrupts",
                                                      "chain_notes",
                                                      "close", "console_notes",
                                                      "consume",
                                                      "interrupting",
                                                      "pending", "standing",
                                                      "steer", "steers",
                                                      "withdraw",
                                                      "withdrawn_events"]),
                                 # The scout process, its swarm, its reads and
                                 # its filing write and read a scout's record
                                 # through these.
                                 # HOLO-525: `holding_scout`, a pass process's
                                 # writes refused once it no longer holds the
                                 # scout's pid.
                                 # HOLO-585: `record_scout_title`, the
                                 # title a cheap model gave a scout at start.
                                 # HOLO-654: `set_scout_action_aside` and
                                 # `clear_scout_action_aside`, an action item
                                 # set aside with Not now and brought back.
                                 (store.scouts, ["beat_scout", "claim_scout",
                                                 "clear_scout_action_aside",
                                                 "create_scout",
                                                 "end_scout", "end_scout_task",
                                                 "file_scout_action",
                                                 "holding_scout",
                                                 "move_scout",
                                                 "record_scout_actions",
                                                 "record_scout_event",
                                                 "record_scout_report",
                                                 "record_scout_tasks",
                                                 "record_scout_title",
                                                 "scout", "scouts",
                                                 "set_scout_action_aside",
                                                 "set_scout_session",
                                                 "start_scout_task"]),
                                 # HOLO-522: a scout's thread, its messages
                                 # posted, taken and read.
                                 # HOLO-524: `release_message`, an ask
                                 # whose answer could not start, waiting again.
                                 # HOLO-552: `take_steer`, a running scout's
                                 # steer taken at its next synthesis turn.
                                 (store.scout_thread, ["messages",
                                                       "post_message",
                                                       "release_message",
                                                       "take_message",
                                                       "take_steer",
                                                       "waiting_messages"]),
                                 # HOLO-615: the host sweep's automation
                                 # firings, reserved once per key and read.
                                 # HOLO-616: an automation's pause, set
                                 # and cleared by the operator, and read.
                                 # HOLO-617: an act firing's worker reads
                                 # its firing, takes it and settles it.
                                 # HOLO-620: the main watch's merge hold,
                                 # placed on its firing, ended and read by
                                 # the merge gate, its runs read by patrol.
                                 # The release reads the runs a hold parked
                                 # through `held_runs`.
                                 # HOLO-618: the sweep replays or settles
                                 # an expired lease, and records a
                                 # confirmed rerun's result.
                                 # HOLO-619: an automation's act counts,
                                 # read inside a firing's reservation.
                                 # HOLO-622: `holo automation show`'s
                                 # holds and interventions, `holo report`'s
                                 # counts, and settling an unknown firing.
                                 (store.automations, ["act_counts",
                                                      "automation_pause",
                                                      "end_merge_hold",
                                                      "firing",
                                                      "firing_counts",
                                                      "firing_holds",
                                                      "firing_interventions",
                                                      "firings",
                                                      "held_runs",
                                                      "keyed_firing",
                                                      "open_merge_hold",
                                                      "pause_automation",
                                                      "place_merge_hold",
                                                      "record_result",
                                                      "replay_firing",
                                                      "reserve_firing",
                                                      "resume_automation",
                                                      "settle_firing",
                                                      "settle_unknown",
                                                      "take_firing"]),
                                 # HOLO-175: a story child's follow-up proposed
                                 # as a new child, outside the plan.
                                 # HOLO-176: `--decide` accepts or rejects it.
                                 (store.story_proposals, ["accept_proposal",
                                                          "open_proposals",
                                                          "record_proposal",
                                                          "reject_proposal",
                                                          "story_duplicate"]),
                                 # A story's filing, approval, ledger,
                                 # decisions, closing and abandonment;
                                 # HOLO-60: a landed merge's generation.
                                 # HOLO-54: `replan_story`, its plan's update.
                                 # HOLO-58: `story_frontier`, claimable children.
                                 # HOLO-64: `accept_witness`, `reapprove_edges`,
                                 # two answers of a decision.
                                 # HOLO-352: `story_children`,
                                 # `story_decisions`, `/stories/KEY`'s reads.
                                 (store.stories, ["abandon_story",
                                                  "accept_witness",
                                                  "advance_story",
                                                  "answer_decision",
                                                  "approve_story",
                                                  "close_story", "file_story",
                                                  "park_story",
                                                  "reapprove_edges",
                                                  "record_witness_result",
                                                  "replan_story",
                                                  "story", "story_children",
                                                  "story_decisions",
                                                  "story_frontier",
                                                  "witness_ledger"])):
            actual = public_functions(module)
            unexpected = sorted(set(actual) - set(expected))
            missing = sorted(set(expected) - set(actual))
            self.assertEqual(
                (unexpected, missing), ([], []),
                f"{module.__name__} public surface drifted: not in"
                f" allow-list {unexpected}, in allow-list but gone"
                f" {missing}; update the allow-list in"
                f" tests/test_store_surface.py deliberately",
            )

    def test_public_classes_match_the_allow_list(self):
        actual = public_classes()
        unexpected = sorted(set(actual) - set(EXPECTED_CLASSES))
        missing = sorted(set(EXPECTED_CLASSES) - set(actual))
        self.assertEqual(
            (unexpected, missing), ([], []),
            f"store public classes drifted: not in allow-list {unexpected},"
            f" in allow-list but gone {missing}; update EXPECTED_CLASSES in"
            f" tests/test_store_surface.py deliberately",
        )

    def test_read_functions_match_the_allow_list(self):
        actual = public_functions(store.read)
        unexpected = sorted(set(actual) - set(EXPECTED_READ))
        missing = sorted(set(EXPECTED_READ) - set(actual))
        self.assertEqual(
            (unexpected, missing), ([], []),
            f"store.read public surface drifted: not in allow-list"
            f" {unexpected}, in allow-list but gone {missing}; update"
            f" EXPECTED_READ in tests/test_store_surface.py deliberately",
        )

    def test_a_read_added_without_the_allow_list_is_named(self):
        """A new public function in `store.read` shows up as `unexpected`.

        Guards the helper's `__module__` filter from both sides: a function
        the module defines is counted, and the names it merely imports
        (`dataclass`, `Path`) are not -- otherwise the allow-list would
        either miss additions or fill up with the standard library.
        """
        def newest_thing(conn):
            return None
        newest_thing.__module__ = store.read.__name__

        with patch.object(store.read, "newest_thing", newest_thing, create=True):
            actual = public_functions(store.read)
        self.assertIn("newest_thing", actual)
        self.assertNotIn("newest_thing", EXPECTED_READ)
        self.assertNotIn("dataclass", public_functions(store.read))

    def test_operator_api_named_in_runbook_is_present(self):
        names = operator_api_names()
        self.assertEqual(len(names), 8, names)
        for name in names:
            with self.subTest(name=name):
                self.assertIn(name, public_functions())
                self.assertIn(name, EXPECTED)


if __name__ == "__main__":
    unittest.main()
