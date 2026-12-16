import contextlib
import json
from time import monotonic, time
from urllib.parse import quote

import store
from holophyte.config.config_tables import merge_config
from holophyte.loop.gates import InfraFailure
from holophyte.loop.stop import stop_if_requested
from holophyte.pr import github, pr_activity, pr_status
from holophyte.redact import safe_print as print

ENQUEUE_MUTATION = """
mutation($pull: ID!, $sha: GitObjectID!, $jump: Boolean!) {
  enqueuePullRequest(input: {pullRequestId: $pull, expectedHeadOid: $sha,
                             jump: $jump}) {
    mergeQueueEntry { enqueuedAt }
  }
}"""
DEQUEUE_MUTATION = """
mutation($pull: ID!) {
  dequeuePullRequest(input: {id: $pull}) { clientMutationId }
}"""
GRAPHQL_REFUSED = "GitHub GraphQL refused: "
QUEUE_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      state merged headRefOid mergeCommit { oid } isInMergeQueue
      mergeQueueEntry { enqueuedAt }
      queueEvents: timelineItems(last: 20, itemTypes: [ADDED_TO_MERGE_QUEUE_EVENT,
                                 REMOVED_FROM_MERGE_QUEUE_EVENT, MERGED_EVENT]) {
        nodes {
          __typename
          ... on AddedToMergeQueueEvent { createdAt actor { login } enqueuer { login } }
          ... on RemovedFromMergeQueueEvent { createdAt reason }
          ... on MergedEvent { createdAt actor { login } }
        }
      }
    }
  }
  viewer { login }
}"""

LEFT_PULLS = """
    pullRequests(baseRefName: $branch, first: 50, after: $after,
                 orderBy: {field: UPDATED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number title url headRefOid updatedAt author { login }
        timelineItems(last: 20, itemTypes: [ADDED_TO_MERGE_QUEUE_EVENT,
                      REMOVED_FROM_MERGE_QUEUE_EVENT, MERGED_EVENT]) {
          nodes {
            __typename
            ... on AddedToMergeQueueEvent { createdAt }
            ... on RemovedFromMergeQueueEvent { createdAt reason }
            ... on MergedEvent { createdAt }
          }
        }
      }
    }"""
QUEUE_ENTRIES = """
      entries(first: 100, after: $entriesAfter) {
        pageInfo { hasNextPage endCursor }
        nodes {
          position state enqueuedAt estimatedTimeToMerge jump solo
          pullRequest { number title url headRefOid author { login } }
        }
      }"""
QUEUE_READ_QUERY = """
query($owner: String!, $name: String!, $branch: String!, $after: String,
      $entriesAfter: String) {
  repository(owner: $owner, name: $name) {
    mergeQueue(branch: $branch) {
      configuration {
        mergeMethod mergingStrategy maximumEntriesToBuild
        minimumEntriesToMerge checkResponseTimeout
      }
""" + QUEUE_ENTRIES + """
    }""" + LEFT_PULLS + """
  }
}"""
LEFT_PAGE_QUERY = """
query($owner: String!, $name: String!, $branch: String!, $after: String) {
  repository(owner: $owner, name: $name) {""" + LEFT_PULLS + """
  }
}"""
ENTRIES_PAGE_QUERY = """
query($owner: String!, $name: String!, $branch: String!,
      $entriesAfter: String) {
  repository(owner: $owner, name: $name) {
    mergeQueue(branch: $branch) {""" + QUEUE_ENTRIES + """
    }
  }
}"""
CONFIGURATION = (("mergeMethod", "merge_method"),
                 ("mergingStrategy", "merging_strategy"),
                 ("maximumEntriesToBuild", "maximum_entries_to_build"),
                 ("minimumEntriesToMerge", "minimum_entries_to_merge"),
                 ("checkResponseTimeout", "check_response_timeout"))
QUEUED = "QUEUED"
LEFT_WINDOW_MS = 2 * 60 * 60 * 1000
MERGE_OWN_REMOVAL_MS = 60 * 1000
QUEUE_ENQUEUE_MATCH_MS = 2_000
QUEUE_REQUEST_SKEW_MS = 5_000
_DEFINITIVE_GRAPHQL_TYPES = frozenset({
    "UNPROCESSABLE", "FORBIDDEN", "NOT_FOUND", "INVALID_INPUT",
    "INSUFFICIENT_SCOPES", "PRECONDITION_FAILED", "VALIDATION_ERROR",
    "BAD_USER_INPUT", "ARGUMENT_LITERALS",
})
_UNCERTAIN_GRAPHQL_TYPES = frozenset({
    "INTERNAL", "INTERNAL_SERVER_ERROR", "SERVICE_UNAVAILABLE", "TIMEOUT",
    "RATE_LIMITED", "MAX_NODE_LIMIT_EXCEEDED", "RESOURCE_LIMITS_EXCEEDED",
    "BAD_GATEWAY", "GATEWAY_TIMEOUT",
})
ADDED, REMOVED, MERGED = ("AddedToMergeQueueEvent",
                          "RemovedFromMergeQueueEvent", "MergedEvent")

GROUP_RED = ("failure", "cancelled")
# GitHub's largest page.
RUNS_PAGE = 100


class QueueLeft(Exception):
    def __init__(self, why, since=None):
        super().__init__(why)
        self.since = since


class QueueRemoved(Exception):
    def __init__(self, failed, group):
        super().__init__(f"checks {', '.join(c.name for c in failed)} failed"
                         f" on merge group {group}")
        self.failed, self.group = failed, group


def red_merge_group(target, pull, since):
    """`mergeQueueEntry.headCommit` is not read: GitHub leaves it undefined."""
    group, runs = merge_groups(target, pull, {pull.number: since}).get(
        pull.number, (None, ()))
    red = any(r.get("conclusion") in GROUP_RED for r in runs)
    return group if red else None


def merge_groups(target, pull, entered):
    sinces = {number: ms for number, since in entered.items()
              if (ms := pr_status._iso_ms(since)) is not None}
    if not sinces:
        return {}
    earliest = min(sinces.values())
    since = next(entered[n] for n, ms in sinces.items() if ms == earliest)
    runs = group_runs(target, pull, since, earliest)
    groups = {}
    for number, since_ms in sinces.items():
        prefix = f"gh-readonly-queue/{github.BASE}/pr-{number}-"
        ours = [r for r in runs
                if str(r.get("head_branch") or "").startswith(prefix)
                and (pr_status._iso_ms(r.get("created_at")) or 0) >= since_ms]
        if not ours:
            continue
        latest = max(ours, key=lambda r: pr_status._iso_ms(r["created_at"]))
        group = latest.get("head_sha")
        if isinstance(group, str) and group:
            groups[number] = (group, [r for r in ours
                                      if r.get("head_sha") == group])
    return groups


def group_runs(target, pull, since, since_ms):
    """Other pull requests' queue runs can fill any number of pages first."""
    base = (f"repos/{pull.repo}/actions/runs?event=merge_group&created="
            f"{quote('>=' + since, safe='')}&per_page={RUNS_PAGE}")
    runs, page = [], 1
    while True:
        answer = github.rest(target, pull, "GET", f"{base}&page={page}")
        batch = answer.get("workflow_runs") if isinstance(answer, dict) else None
        if not isinstance(batch, list):
            return runs
        runs.extend(r for r in batch if isinstance(r, dict))
        if len(batch) < RUNS_PAGE or any(
                (pr_status._iso_ms(r.get("created_at")) or 0) < since_ms
                for r in batch if isinstance(r, dict)):
            return runs
        page += 1


def red_group(target, conn, run_id, pull, left):
    if left.since is None:
        return None
    try:
        group = red_merge_group(target, pull, left.since)
        runs = group and pr_status._check_runs_of(target, pull, group)
    except InfraFailure:
        return None
    failed = pr_status._failed_checks(runs)
    if not failed or any(check.job_id is None for check in failed):
        return None
    names = ", ".join(check.name for check in failed)
    if conn is not None and run_id is not None:
        store.record_event(conn, run_id, "merge_queue",
                           f"{pull.url} was removed from the merge queue:"
                           f" {names} failed on merge group {group[:12]}")
    return QueueRemoved(failed, group)


def merge_queue_required(target, pull):
    rules = pr_status.main_rules(target, pull)
    return isinstance(rules, list) and any(
        isinstance(rule, dict) and rule.get("type") == "merge_queue"
        for rule in rules)


def queue_read(target, now_ms):
    pull = github._origin_pull(target)
    if pull is None:
        raise InfraFailure(f"origin {github.origin_url(target)!r} is not a"
                           " GitHub repository")
    variables = {"owner": pull.owner, "name": pull.name,
                 "branch": github.BASE, "after": None,
                 "entriesAfter": None}
    data = github.graphql(target, pull, QUEUE_READ_QUERY, variables)
    repository = data.get("repository") or {}
    queue = repository.get("mergeQueue")
    if not isinstance(queue, dict):
        return {"configured": False, "configuration": None, "entries": [],
                "left": []}
    configuration = queue.get("configuration") or {}
    left = [row for node in _recent_pulls(target, pull, variables,
                                          repository.get("pullRequests"),
                                          now_ms - LEFT_WINDOW_MS)
            if (row := _left_row(node, now_ms)) is not None]
    return {"configured": True,
            "configuration": {key: configuration.get(field)
                              for field, key in CONFIGURATION},
            "entries": _queue_entries(target, pull, _all_entries(
                target, pull, variables, queue.get("entries"))),
            "left": sorted(left, key=lambda row: row["at_ms"], reverse=True)}


def _all_entries(target, pull, variables, page):
    entries = []
    while True:
        entries.extend(_nodes(page))
        info = (page or {}).get("pageInfo") or {}
        if not info.get("hasNextPage"):
            return entries
        data = github.graphql(target, pull, ENTRIES_PAGE_QUERY,
                              {"owner": variables["owner"],
                               "name": variables["name"],
                               "branch": variables["branch"],
                               "entriesAfter": info.get("endCursor")})
        page = ((data.get("repository") or {}).get("mergeQueue")
                or {}).get("entries")


def _recent_pulls(target, pull, variables, page, since_ms):
    pulls = []
    while True:
        nodes = _nodes(page)
        pulls.extend(nodes)
        info = (page or {}).get("pageInfo") or {}
        oldest = pr_status._iso_ms(nodes[-1].get("updatedAt")) if nodes else None
        if not info.get("hasNextPage") or oldest is None or oldest < since_ms:
            return pulls
        data = github.graphql(target, pull, LEFT_PAGE_QUERY,
                              {**variables, "after": info.get("endCursor")})
        page = (data.get("repository") or {}).get("pullRequests")


def _nodes(connection):
    nodes = connection.get("nodes") if isinstance(connection, dict) else None
    return [node for node in nodes or () if isinstance(node, dict)]


def _pull_row(node):
    return {"number": node.get("number"), "title": node.get("title"),
            "author": (node.get("author") or {}).get("login"),
            "url": node.get("url"), "head_oid": node.get("headRefOid")}


def _queue_entries(target, pull, nodes):
    nodes = sorted(nodes, key=lambda node: node.get("position") or 0)
    building = {(node.get("pullRequest") or {}).get("number"):
                node.get("enqueuedAt") for node in nodes
                if node.get("state") != QUEUED}
    groups = merge_groups(target, pull, building)
    required = set()
    if groups:
        required = set(pr_status._required_contexts(
            pr_status.main_rules(target, pull)) or ())
    return [_queue_entry(target, pull, node, required, groups.get(
        (node.get("pullRequest") or {}).get("number"))) for node in nodes]


def _queue_entry(target, pull, node, required, found):
    group, workflow_runs = found or (None, ())
    runs = pr_status._check_runs_of(target, pull, group) if group else []
    if runs is None:
        raise InfraFailure(f"GitHub answered the check runs of merge group"
                           f" {group} incompletely")
    workflows = {run.get("check_suite_id"): run.get("name")
                 for run in workflow_runs}
    started = [ms for run in workflow_runs if (ms := pr_status._iso_ms(
        run.get("run_started_at") or run.get("created_at"))) is not None]
    checks = [_check_row(run, workflows, required) for run in runs]
    return {"position": node.get("position"), "state": node.get("state"),
            "enqueued_ms": pr_status._iso_ms(node.get("enqueuedAt")),
            "estimated_s": node.get("estimatedTimeToMerge"),
            "jump": bool(node.get("jump")), "solo": bool(node.get("solo")),
            "pr": _pull_row(node.get("pullRequest") or {}),
            "group_sha": group, "building_ms": min(started, default=None),
            "checks": {"done": sum(c["status"] == "completed" for c in checks),
                       "total": len(checks),
                       "failed": sum(c["conclusion"] in pr_status.RED_CONCLUSIONS
                                     for c in checks),
                       "runs": checks}}


def _check_row(run, workflows, required):
    return {"name": run.get("name"),
            "workflow": workflows.get((run.get("check_suite") or {}).get("id")),
            "status": run.get("status"), "conclusion": run.get("conclusion"),
            "started_ms": pr_status._iso_ms(run.get("started_at")),
            "completed_ms": pr_status._iso_ms(run.get("completed_at")),
            "url": run.get("html_url"), "required": run.get("name") in required}


def _left_row(node, now_ms):
    events = sorted(((ms, event) for event in _nodes(node.get("timelineItems"))
                     if (ms := pr_status._iso_ms(event.get("createdAt")))
                     is not None), key=lambda pair: pair[0])
    stints = [[]]
    for ms, event in events:
        if event.get("__typename") == ADDED:
            stints.append([])
        stints[-1].append((ms, event))
    departure = _departure(stints[-1], queued=len(stints) > 1)
    if departure is None:
        return None
    at_ms, outcome, reason = departure
    if at_ms < now_ms - LEFT_WINDOW_MS:
        return None
    return {"pr": _pull_row(node), "at_ms": at_ms, "outcome": outcome,
            "reason": reason}


def _departure(stint, queued):
    merges = [ms for ms, event in stint if event.get("__typename") == MERGED]
    removals = [(ms, event.get("reason")) for ms, event in stint
                if event.get("__typename") == REMOVED]
    deliberate = [(ms, reason) for ms, reason in removals
                  if (reason or "").lower() not in ("", "merged") or not merges
                  or abs(ms - merges[0]) > MERGE_OWN_REMOVAL_MS]
    if queued and merges and not any(ms < merges[0]
                                     for ms, _ in deliberate):
        return merges[0], "merged", None
    if deliberate:
        return deliberate[0][0], "removed", deliberate[0][1]
    return None


def _graphql_error_type(item):
    err_type = item.get("type")
    if isinstance(err_type, str) and err_type:
        return err_type.upper()
    ext = item.get("extensions")
    code = ext.get("code") if isinstance(ext, dict) else None
    return code.upper() if isinstance(code, str) and code else None


def _error_blocks_refusal(item, field):
    if not isinstance(item, dict):
        return True
    path = item.get("path")
    if path is not None and path != [field]:
        return True
    return _graphql_error_type(item) in _UNCERTAIN_GRAPHQL_TYPES


def _definitive_graphql_refusal(err, field):
    answer = getattr(err, "graphql_answer", None)
    if answer is None:
        return str(err).startswith(GRAPHQL_REFUSED)
    errors = answer.get("errors")
    if not isinstance(errors, list) or not errors:
        return False
    data = answer.get("data")
    if isinstance(data, dict) and data.get(field) is not None:
        return False
    if any(_error_blocks_refusal(item, field) for item in errors):
        return False
    field_null = (isinstance(data, dict) and field in data
                  and data[field] is None)
    if field_null and any(item.get("path") == [field] for item in errors):
        return True
    return (any(_graphql_error_type(item) in _DEFINITIVE_GRAPHQL_TYPES
                for item in errors)
            and ("data" not in answer or data is None or field_null))


def enqueue_pull_request(target, pull, sha, jump=False):
    data = _queue_mutation(target, pull, ENQUEUE_MUTATION,
                           {"sha": sha, "jump": jump}, "enqueuePullRequest")
    entry = (data.get("enqueuePullRequest") or {}).get("mergeQueueEntry")
    return (entry or {}).get("enqueuedAt")


def dequeue_pull_request(target, pull):
    _queue_mutation(target, pull, DEQUEUE_MUTATION, {}, "dequeuePullRequest")


def _queue_mutation(target, pull, mutation, variables, field):
    node = github.rest(target, pull, "GET",
                   f"repos/{pull.repo}/pulls/{pull.number}")["node_id"]
    if (hook := github._BEFORE_MERGE.get()) is not None:
        hook()
    try:
        return github.graphql(target, pull, mutation,
                              {"pull": node, **variables})
    except InfraFailure as e:
        if _definitive_graphql_refusal(e, field):
            raise github.MergeRefused(str(e)) from None
        raise


def queue_stints(queue_events):
    ordered = sorted(
        ((ms, ev) for ev in queue_events
         if (ms := pr_status._iso_ms(ev.at)) is not None),
        key=lambda pair: pair[0])
    stints = []
    for ms, ev in ordered:
        if ev.kind == ADDED:
            stints.append([(ms, ev)])
        elif stints:
            stints[-1].append((ms, ev))
    return stints


def landing_stint(stints):
    if not stints:
        return None
    last = stints[-1]
    merges = [ms for ms, ev in last if ev.kind == MERGED]
    if not merges:
        return None
    merged_ms = merges[0]
    for ms, ev in last:
        if ev.kind != REMOVED:
            continue
        reason = (ev.reason or "").lower()
        merge_own = (reason in ("", "merged")
                     and abs(ms - merged_ms) <= MERGE_OWN_REMOVAL_MS)
        if not merge_own and ms <= merged_ms:
            return None
    return last[0]


def same_enqueue_time(expected_at, current_at):
    expected = pr_status._iso_ms(expected_at)
    current = pr_status._iso_ms(current_at)
    if expected is None or current is None:
        return None
    return abs(current - expected) <= QUEUE_ENQUEUE_MATCH_MS


def enqueued_entry_landed(enqueued_at, queue_events):
    expected_ms = pr_status._iso_ms(enqueued_at)
    if expected_ms is None:
        return False
    stints = queue_stints(queue_events)
    landing = landing_stint(stints)
    if landing is None:
        return False
    added_ms, _ = landing
    diff = abs(added_ms - expected_ms)
    if diff > QUEUE_ENQUEUE_MATCH_MS:
        return False
    return not any(
        abs(stint[0][0] - expected_ms) <= diff for stint in stints[:-1])


def _entry_replaced(enqueued_at, entry_at, events, *, merged):
    if same_enqueue_time(enqueued_at, entry_at) is False:
        return True
    expected_ms = pr_status._iso_ms(enqueued_at)
    if expected_ms is None:
        return False
    stints = queue_stints(events)
    if not stints:
        return False
    if stints[-1][0][0] > expected_ms + QUEUE_ENQUEUE_MATCH_MS:
        return True
    for stint in stints:
        if abs(stint[0][0] - expected_ms) > QUEUE_ENQUEUE_MATCH_MS:
            continue
        for _, ev in stint[1:]:
            if ev.kind == REMOVED and (
                    not merged or (ev.reason or "").lower() not in ("", "merged")):
                return True
    return False


def same_actor(actor, viewer):
    return (isinstance(actor, str) and isinstance(viewer, str)
            and bool(actor) and actor.lower() == viewer.lower())


def requested_entry_landed(window, viewer, queue_events):
    if window is None:
        return False
    start_ms, end_ms = window
    stints = queue_stints(queue_events)
    landing = landing_stint(stints)
    if landing is None:
        return False
    added_ms, added_ev = landing
    if not (start_ms <= added_ms <= end_ms):
        return False
    if not same_actor(added_ev.actor, viewer):
        return False
    return not any(stint[0][0] >= start_ms for stint in stints[:-1])


def _identify_enqueued_at(window, viewer, entry_at, events):
    if window is None:
        return None
    start_ms, end_ms = window
    stints = queue_stints(events)
    if not stints or any(stint[0][0] >= start_ms for stint in stints[:-1]):
        return None
    added_ms, added_ev = stints[-1][0]
    if (not (start_ms <= added_ms <= end_ms)
            or not same_actor(added_ev.actor, viewer)):
        return None
    if any(ev.kind == REMOVED for _, ev in stints[-1][1:]):
        return None
    if entry_at is not None and same_enqueue_time(added_ev.at, entry_at) is False:
        return None
    return entry_at or added_ev.at


def _requested_merge_disproven(window, viewer, events):
    stints = queue_stints(events)
    landing = landing_stint(stints)
    if landing is None:
        return True
    if window is None:
        return False
    start_ms, end_ms = window
    added_ms, added_ev = landing
    if not (start_ms <= added_ms <= end_ms):
        return True
    if any(stint[0][0] >= start_ms for stint in stints[:-1]):
        return True
    return bool(viewer and added_ev.actor
                and not same_actor(added_ev.actor, viewer))


def _request_replaced(window, viewer, entry_at, events):
    if window is None:
        return False
    start_ms, end_ms = window
    entry_ms = pr_status._iso_ms(entry_at)
    if entry_ms is not None and entry_ms > end_ms:
        return True
    stints = queue_stints(events)
    if not stints:
        return False
    if any(stint[0][0] >= start_ms for stint in stints[:-1]):
        return True
    added_ms, added_ev = stints[-1][0]
    if added_ms > end_ms:
        return True
    return (start_ms <= added_ms <= end_ms
            and bool(viewer and added_ev.actor
                     and not same_actor(added_ev.actor, viewer)))


def _request_removed_confirmed(node, window, events):
    if node.get("state") == "CLOSED":
        return True
    if window is None:
        return False
    start_ms = window[0]
    return any(
        ev.kind == REMOVED and (ms := pr_status._iso_ms(ev.at)) is not None
        and ms >= start_ms for ev in events)


def _poll_merged_outcome(sha, since, oid, head_oid, entry_at, events, *,
                         request_window=None, viewer=None):
    if head_oid != sha:
        found = head_oid[:12] if head_oid else "an unknown head"
        return "left", (f"merged at {found}, not enqueued sha {sha[:12]}",
                        None, True)
    has_since = pr_status._iso_ms(since) is not None
    landed = (enqueued_entry_landed(since, events) if has_since
              else requested_entry_landed(request_window, viewer, events))
    if landed:
        return ("landed", oid) if oid else (
            "wait", "merged without a named merge commit")
    if has_since:
        if (any(ev.kind == MERGED for ev in events)
                or _entry_replaced(since, entry_at, events, merged=True)):
            return "left", ("merged outside the factory's merge queue entry",
                            None, True)
    elif any(ev.kind == MERGED for ev in events):
        if _requested_merge_disproven(request_window, viewer, events):
            return "left", ("merged outside the factory's merge queue entry",
                            None, True)
        return "left", ("merged without queue confirmation", None, False)
    return "wait", ("merged without a named merge commit" if not oid
                    else "merged without queue confirmation")


def _poll_queue_outcome(node, sha, since, *, request_window=None, viewer=None):
    merged = bool(node.get("merged"))
    oid = (node.get("mergeCommit") or {}).get("oid")
    head_oid = pr_status._text(node.get("headRefOid"))
    queue_entry = node.get("mergeQueueEntry")
    entry_at = (pr_status._text(queue_entry.get("enqueuedAt"))
                if isinstance(queue_entry, dict) else None)
    events = pr_status._queue_events(node)
    if merged:
        return _poll_merged_outcome(
            sha, since, oid, head_oid, entry_at, events,
            request_window=request_window, viewer=viewer)
    has_since = pr_status._iso_ms(since) is not None
    if not node.get("isInMergeQueue"):
        clear = (has_since
                 or _request_removed_confirmed(node, request_window, events))
        return "removed", (
            f"left the merge queue unmerged (state {node.get('state')})",
            since, clear)
    if head_oid and head_oid != sha:
        return "left", (f"head moved to {head_oid[:12]} in the merge queue",
                        None, True)
    replaced = (_entry_replaced(since, entry_at, events, merged=False)
                if has_since
                else _request_replaced(request_window, viewer, entry_at, events))
    if replaced:
        return "left", ("replaced by another merge queue entry", None, True)
    return "wait", "still in the merge queue"


def _promote_enqueued_entry(node, sha, request_window, viewer, record, pr_url):
    queue_entry = node.get("mergeQueueEntry")
    entry_at = (pr_status._text(queue_entry.get("enqueuedAt"))
                if isinstance(queue_entry, dict) else None)
    found = _identify_enqueued_at(
        request_window, viewer, entry_at, pr_status._queue_events(node))
    if found is not None:
        record("merge_queue_enqueued", f"{pr_url} enqueued at {sha[:12]}",
               sha=sha, enqueued_at=found)
    return found


def _enqueue_for_landing(target, conn, run_id, pull, sha, track, record):
    from holophyte.pr.pullrequest import _before_pr_merge
    pre_call_ms = int(time() * 1000)
    with _before_pr_merge(conn, run_id, pull, sha, "queue",
                          track=track) as started:
        try:
            since = enqueue_pull_request(target, pull, sha)
        except github.MergeRefused:
            if started[0]:
                record("pr_merge_cleared", f"{pull.url} enqueue refused by GitHub")
            raise
    after_ms = int(time() * 1000)
    before_ms = started[0] if type(started[0]) is int else pre_call_ms
    window = (before_ms - QUEUE_REQUEST_SKEW_MS,
              after_ms + QUEUE_REQUEST_SKEW_MS)
    if pr_status._iso_ms(since) is None:
        since = None
    if conn is not None and run_id is not None:
        store.record_event(conn, run_id, "merge_queue",
                           f"added {pull.url} to the merge queue at {sha[:12]}")
        if since is not None:
            record("merge_queue_enqueued", f"{pull.url} enqueued at {sha[:12]}",
                   sha=sha, enqueued_at=since)
    return since, window


def land_through_queue(target, conn, run_id, pull, sha, *, track_merge=False):
    track = track_merge and conn is not None and run_id is not None

    def record(kind, summary, **extra):
        if track:
            store.record_event(
                conn, run_id, kind, summary, level="detail",
                payload=json.dumps({"pr_url": pull.url, **extra}))

    since, request_window = _enqueue_for_landing(
        target, conn, run_id, pull, sha, track, record)
    wait_s = merge_config(target).check_wait_sec
    deadline = monotonic() + wait_s
    while True:
        data = github.graphql(target, pull, QUEUE_QUERY,
                              {"owner": pull.owner, "name": pull.name,
                               "number": pull.number})
        node = data["repository"]["pullRequest"]
        viewer = pr_status._text((data.get("viewer") or {}).get("login"))
        if since is None and not node.get("merged") and node.get("isInMergeQueue"):
            since = _promote_enqueued_entry(
                node, sha, request_window, viewer, record, pull.url)
        # A merge can read before GitHub names its commit; read it again.
        action, detail = _poll_queue_outcome(
            node, sha, since, request_window=request_window, viewer=viewer)
        if action == "landed":
            return detail
        if action in ("left", "removed"):
            why, left_since, clear = detail
            if clear:
                record("merge_queue_left", f"{pull.url} {why}")
            prefix = ("the pull request was removed from the merge queue"
                      f" unmerged (state {node.get('state')})"
                      if action == "removed"
                      else f"the pull request {why}")
            raise QueueLeft(prefix, left_since)
        where = detail
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise QueueLeft(f"the pull request was {where} after"
                            f" [merge] check_wait_sec = {wait_s}s")
        print(f"[holo2] {pull.url} is {where}; waiting {github.CHECK_POLL_S}s")
        stop_if_requested(conn, run_id, "merge_gate")
        github.SLEEP(min(github.CHECK_POLL_S, remaining))


def verified_merge(project, conn, run_id, provider, task_id, issue_id, branch,
                   wt, sha, beat_s, pull, reviewed, verified, verify_cmd,
                   contracts, ticket, budget_min, retry_conflicts,
                   exempt_checks=False):
    from holophyte.loop.merge_gate import (
        _gate_lock,
        _merge_gate,
        _pinned_has_required_checks,
        _require_checks_pin,
    )
    from holophyte.pr.pullrequest import _merge_pr
    pinned = _require_checks_pin(
        conn, run_id, provider, task_id, branch, wt, sha)
    if sha != verified:
        run_checks = not exempt_checks and _pinned_has_required_checks(pinned)
        lock = (_gate_lock(project, conn, run_id, provider, task_id, branch,
                           sha, beat_s)
                if run_checks else contextlib.nullcontext())
        with lock:
            _merge_gate(project, conn, run_id, provider, task_id, issue_id,
                        branch, wt, beat_s, sha, verify_cmd, contracts, ticket,
                        budget_min, sync_main=False, run_checks=run_checks)
        if not exempt_checks:
            pr_activity.record_checks_gate(conn, run_id, "clear", sha)
    return _merge_pr(project, conn, run_id, provider, task_id, branch, wt, sha,
                     beat_s, pull, reviewed=reviewed, retry_conflicts=retry_conflicts)
