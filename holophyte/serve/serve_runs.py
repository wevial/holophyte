from __future__ import annotations

import json
import re
import subprocess
from datetime import datetime, timezone
from time import time
from urllib.parse import parse_qs

import store.read
from holophyte.babysit.thread_findings import normalize_thread
from holophyte.babysit.thread_mentions import bot_author
from holophyte.cli.report import ended_rows, host_label
from holophyte.config.agent_settings import budget_scale
from holophyte.config.config_tables import MERGE_KEYS, loop_config, merge_config
from holophyte.config.project import worktree_path
from holophyte.files import GIT_TIMEOUT, RangeError, git, touched_files
from holophyte.loop.pool_handoff import workers_on_previous_build  # noqa: F401
from holophyte.review.round_account import round_account
from holophyte.serve import day_log
from store.operator_notes import round_notes
from store.pipelines import run_pipelines
from store.stages import stage_attempts
from store.steer_notes import chain_notes
from store.working import agent_work, chain_work, effective_work, verify_work

# A `?`, `#`, `@`, `:` or space would ride into the link as a query,
# fragment or credential.
SEGMENT = r"[^/?#@:\s]+"
REMOTE_SHAPES = (
    re.compile(rf"^https://(?P<host>{SEGMENT})/(?P<owner>{SEGMENT})/"
               rf"(?P<repo>{SEGMENT}?)(?:\.git)?/?$"),
    re.compile(rf"^git@(?P<host>{SEGMENT}):(?P<owner>{SEGMENT})/"
               rf"(?P<repo>{SEGMENT}?)(?:\.git)?/?$"),
)
# Captured as typed, so a non-integer id is 400, not the static-file 404.
RUN_PATH = re.compile(r"^/runs/([^/]+)$")
RUN_FILES_PATH = re.compile(r"^/runs/([^/]+)/files$")
RUN_LEDGER_PATH = re.compile(r"^/runs/([^/]+)/ledger$")
RUN_STAGES_PATH = re.compile(r"^/runs/([^/]+)/stages$")
# What `int()` accepts, less its leniencies: whitespace and underscores.
RUN_ID = re.compile(r"^([+-]?)0*(\d+)$")
SQLITE_MAX_INT = 2**63 - 1
# Checked before `int()`, which refuses a string past Python's digit limit.
SQLITE_MAX_DIGITS = len(str(SQLITE_MAX_INT))


def parse_run_id(text):
    match = RUN_ID.match(text)
    if match is None:
        raise ValueError(f"run id must be an integer, got {text!r}")
    sign, digits = match.groups()
    if len(digits) > SQLITE_MAX_DIGITS:
        return None
    run_id = int(sign + digits)
    return run_id if 0 <= run_id <= SQLITE_MAX_INT else None


def no_store(project):
    return {"error": "no store",
            "detail": f"{project.path} has no store yet; nothing has run"
                      " against it on this host",
            "project": str(project.path)}


INTEGER = re.compile(r"-?[0-9]+")


def parse_limit(query, default=None, cap=None):
    values = parse_qs(query, keep_blank_values=True).get("limit")
    if values is None:
        return default
    text = values[-1]
    if not text.isdigit() or int(text) < 1:
        raise ValueError(f"limit must be a positive integer, got {text!r}")
    limit = int(text)
    return limit if cap is None else min(limit, cap)


def parse_since(query):
    values = parse_qs(query, keep_blank_values=True).get("since")
    if values is None:
        raise ValueError("since is required (epoch milliseconds)")
    text = values[-1]
    if not INTEGER.fullmatch(text):
        raise ValueError(f"since must be an integer of epoch milliseconds,"
                         f" got {text!r}")
    return int(text)


def parse_until(query):
    text = parse_filter(query, "until")
    if text is None:
        return None
    if not INTEGER.fullmatch(text):
        raise ValueError(f"until must be an integer of epoch milliseconds,"
                         f" got {text!r}")
    return int(text)


def parse_filter(query, name, allowed=None):
    values = parse_qs(query, keep_blank_values=True).get(name)
    if values is None:
        return None
    text = values[-1]
    if allowed is not None and text not in allowed:
        raise ValueError(f"{name} must be one of {', '.join(allowed)},"
                         f" got {text!r}")
    return text


def parse_before(query):
    values = parse_qs(query, keep_blank_values=True).get("before")
    if values is None:
        return None
    text = values[-1]
    if not INTEGER.fullmatch(text):
        raise ValueError(f"before must be an integer run id, got {text!r}")
    return int(text)


def json_host(project, host):
    return None if host is None else host_label(project, host)


def origin_web_url(project):
    try:
        code, out = git(project.path, "remote", "get-url", "origin")
    except (subprocess.TimeoutExpired, OSError):
        return None
    if code != 0:
        return None
    for shape in REMOTE_SHAPES:
        found = shape.match(out.strip())
        if found:
            return "https://{host}/{owner}/{repo}".format(**found.groupdict())
    return None


def _git_stdin(repo, args, text):
    try:
        return subprocess.run(
            ["git", *args], cwd=repo, input=text,
            capture_output=True, text=True, timeout=GIT_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError):
        return None


def commit_urls(project, shas, origin):
    if not origin:
        return {}
    candidates = list(dict.fromkeys(
        sha for sha in shas
        if sha and not sha.startswith("-") and not any(ch.isspace() for ch in sha)))
    if not candidates:
        return {}
    queries = ["origin/main^{commit}", *(f"{sha}^{{commit}}" for sha in candidates)]
    checked = _git_stdin(
        project.path, ("cat-file", "--batch-check=%(objectname) %(objecttype)"),
        "\n".join(queries) + "\n")
    if checked is None or checked.returncode != 0:
        return {}
    lines = checked.stdout.splitlines()
    if len(lines) != len(queries):
        return {}
    origin_parts = lines[0].split()
    if len(origin_parts) != 2 or origin_parts[1] != "commit":
        return {}
    valid = {
        sha: parts[0] for sha, line in zip(candidates, lines[1:])
        if len(parts := line.split()) == 2 and parts[1] == "commit"}
    if not valid:
        return {}
    walked = _git_stdin(
        project.path, ("rev-list", "--stdin"),
        "\n".join(["^" + origin_parts[0], *dict.fromkeys(valid.values())]) + "\n")
    if walked is None or walked.returncode != 0:
        return {}
    outside = set(walked.stdout.splitlines())
    return {sha: f"{origin}/commit/{sha}"
            for sha, oid in valid.items() if oid not in outside}


def commit_url(project, sha, origin):
    """A sha not on `origin/main` would link to a page that does not exist."""
    if not sha or not origin:
        return None
    try:
        code, _ = git(project.path, "merge-base", "--is-ancestor", sha,
                      "origin/main")
    except (subprocess.TimeoutExpired, OSError):
        return None
    return f"{origin}/commit/{sha}" if code == 0 else None


def runs(project, query=""):
    try:
        limit = parse_limit(query)
    except ValueError as bad:
        return 400, {"error": str(bad)}
    if not project.store_path.exists():
        return 503, no_store(project)
    conn = store.read.open_readonly(project.store_path)
    try:
        rows = ended_rows(conn)
        ticket_urls = dict(conn.execute(
            "SELECT linearIdentifier, url FROM tickets"))
    finally:
        conn.close()
    if limit is not None:
        rows = rows[:limit]
    return 200, {
        "rows": [{"run": run_id, "ticket": ticket,
                  "ticket_url": ticket_urls.get(ticket),
                  "actual_min": actual, "agent_min": agent,
                  "verify_min": verify,
                  "estimate_min": estimate, "ratio": ratio,
                  "rounds": rounds, "outcome": outcome,
                  "host": json_host(project, host), "ended_ms": ended_at,
                  "merge_sha": merge_sha, "wall_min": wall_min}
                 for ticket, actual, agent, verify, estimate, ratio, rounds,
                 outcome, host, ended_at, merge_sha, wall_min, run_id in rows],
        "limit": limit,
    }


SHIPPED_LIMIT = 50
SHIPPED_CAP = 200


def shipped(project, query=""):
    try:
        limit = parse_limit(query, default=SHIPPED_LIMIT, cap=SHIPPED_CAP)
        before = parse_before(query)
        outcome = parse_filter(query, "outcome", ("merged", "all"))
    except ValueError as bad:
        return 400, {"error": str(bad)}
    if not project.store_path.exists():
        return 503, no_store(project)
    conn = store.read.open_readonly(project.store_path)
    try:
        # One past the page tells whether there is a next one.
        runs = store.read.finished_runs(
            conn, limit + 1, before,
            outcomes=None if outcome == "all" else ("merged",))
        more = len(runs) > limit
        runs = runs[:limit]
        chains = store.read.run_chains(conn, [run.id for run in runs])
        turn_counts = chains_turn_counts(conn, chains)
        reverted = store.read.reverted_runs(conn, [run.id for run in runs])
    finally:
        conn.close()
    origin = origin_web_url(project)
    urls = commit_urls(project, (run.mergeSha for run in runs), origin)
    return 200, {
        "rows": [{"id": run.id, "ticket": run.linearIdentifier,
                  "ticket_url": run.ticketUrl, "title": run.title,
                  **chain_figures(chains[run.id]),
                  "ended_ms": run.endedAt,
                  "wall_min": (run.endedAt - chains[run.id][0].startedAt) / 60000,
                  "turn_count": turn_counts[run.id],
                  "estimate_min": (run.timeBoxMs / 60000
                                   if run.timeBoxMs else None),
                  "merge_sha": run.mergeSha,
                  "commit_url": urls.get(run.mergeSha),
                  "outcome": run.outcome,
                  "outcome_reason": (run.outcomeReason[:400]
                                     if run.outcomeReason is not None else None),
                  "pr_url": run.prUrl,
                  "host": json_host(project, run.host),
                  "reverted": reverted[run.id]}
                 for run in runs],
        "next_before": runs[-1].id if more else None,
        "limit": limit,
    }


def chain_figures(chain, now=None):
    working = chain_work(effective_work, chain, now)
    return {"rounds": sum(run.reviewRoundCount for run in chain),
            "findings": sum(run.findingCount for run in chain),
            "started_ms": chain[0].startedAt,
            "actual_min": working / 60000 if working is not None else None,
            "working_ms": working,
            "agent_ms": chain_work(agent_work, chain, now),
            "verify_ms": chain_work(verify_work, chain, now),
            "run_count": len(chain)}


def chains_turn_counts(conn, chains):
    from holophyte.agents.transcripts import TURN_ROLES
    run_ids = tuple({link.id for chain in chains.values() for link in chain})
    if not run_ids:
        return {run_id: 0 for run_id in chains}
    roles = ", ".join("?" * len(TURN_ROLES))
    per_run = {}
    for start in range(0, len(run_ids), 500):
        chunk = run_ids[start:start + 500]
        ids = ", ".join("?" * len(chunk))
        rows = conn.execute(
            "SELECT runId, COUNT(*) FROM runEvents"
            f" WHERE runId IN ({ids}) AND kind = 'agent_turn'"
            " AND json_valid(payload)"
            f" AND json_extract(payload, '$.role') IN ({roles})"
            " GROUP BY runId", (*chunk, *TURN_ROLES)).fetchall()
        per_run.update(rows)
    return {run_id: sum(per_run.get(link.id, 0) for link in chain)
            for run_id, chain in chains.items()}


def chain_turns(conn, chain):
    from holophyte.agents.transcripts import turns
    return sum(len(turns(turn_events(conn, run.id))) for run in chain)


def turn_events(conn, run_id):
    return conn.execute(
        "SELECT seq, kind, payload, at FROM runEvents WHERE runId=? "
        "AND kind IN ('agent_turn', 'agent_session') ORDER BY seq", (run_id,))


def locate_run(project, text):
    try:
        run_id = parse_run_id(text)
    except ValueError as error:
        return (400, {"error": str(error)}), None
    if not project.store_path.exists():
        return (503, no_store(project)), None
    # Binding an id past SQLite's INTEGER would raise OverflowError.
    if run_id is None:
        return (404, {"error": "no such run", "run": text}), None
    conn = store.read.open_readonly(project.store_path)
    try:
        run = store.read.run_detail(conn, run_id)
    finally:
        conn.close()
    if run is None:
        return (404, {"error": "no such run", "run": run_id}), None
    return None, run


def run_detail(project, run_id, now=None):
    now = int(time() * 1000) if now is None else now
    failed, run = locate_run(project, run_id)
    if failed is not None:
        return failed
    conn = store.read.open_readonly(project.store_path)
    try:
        chain = chain_detail(conn, project, run.id, now)
        judgements = store.read.criteria_events(
            conn, [link["id"] for link in chain["runs"]])
        rounds = run_rounds(conn, project, run.id, judgements)
        events = store.read.narrative_events(
            conn, run.id,
            detail_kinds=("implementer_output", "operator_note_consumed",
                          "crash", "review_boundary"))
        steered = chain_notes(conn, run.ticketId, chain["started_ms"])
        criteria = chain_criteria(judgements)
        precheck = served_precheck(store.read.witness_prechecks(conn, run.id))
        reverted = store.read.reverted_runs(conn, [run.id])[run.id]
    finally:
        conn.close()
    live = run.endedAt is None
    scale = budget_scale(project)
    return 200, {
        "run": {"id": run.id, "ticket": run.linearIdentifier,
                "ticket_url": run.ticketUrl,
                "title": run.title, "phase": run.phase,
                "attempt": run.attempt, "started_ms": run.startedAt,
                "ended_ms": run.endedAt, "outcome": run.outcome,
                "outcome_reason": (run.outcomeReason[:400]
                                   if run.outcomeReason is not None else None),
                "failure_kind": run.failureKind, "park_kind": run.parkKind,
                **run_clocks(run, now),
                "time_box_ms": (int(run.timeBoxMs * scale)
                                if run.timeBoxMs else run.timeBoxMs),
                "branch": run.branch, "host": json_host(project, run.host),
                "heartbeat_age_ms": now - run.lastHeartbeat if live else None,
                "merge_sha": run.mergeSha,
                "commit_url": commit_url(project, run.mergeSha,
                                         origin_web_url(project)),
                "pr_url": run.prUrl, "work_started_ms": run.workStartedAt,
                "verify_started_ms": run.verifyStartedAt,
                "approved_at": run.approvedAt, "approved_by": run.approvedBy,
                "max_rounds": chain["runs"][-1]["max_rounds"],
                "reverted": reverted},
        "rounds": rounds,
        "findings": advisories(events),
        "events": [{"at": e.at, "kind": e.kind, "summary": e.summary}
                   for e in events],
        "chain": chain,
        "steer_notes": [{"id": n.id, "kind": n.kind, "note": n.note,
                         "author": n.author, "at": n.at, "run": n.run_id,
                         "consumed_by": n.consumed_by,
                         "consumed_ms": n.consumed_at,
                         "interrupt": n.interrupt, "withdrawn": n.withdrawn}
                        for n in steered],
        "criteria": criteria,
        "precheck": precheck,
    }


def chain_criteria(judgements):
    newest = next(iter(judgements), None)
    if newest is None:
        return []
    return [{"n": c["n"], "id": c.get("id", f"C{c['n']}"),
             "text": c["text"], "status": c["status"],
             "note": c["note"], "run": newest.runId,
             "round": newest.payload["round"]}
            for c in sorted(newest.payload["criteria"], key=lambda c: c["n"])]


def run_rounds(conn, project, run_id, judgements=None):
    merge = merge_config(project)
    bot_logins = merge.bot_authors + merge.bot_logins
    if judgements is None:
        judgements = store.read.criteria_events(conn, [run_id])
    judged = {}
    for event in judgements:
        if event.runId == run_id:
            judged.setdefault(event.payload["round"], event.payload["criteria"])
    cap = served_round_caps(conn, project, [run_id])[run_id]
    return [{"round": r.round, "started_ms": r.startedAt,
             "ended_ms": r.endedAt, "verdict": r.verdict,
             "reviewer_model": r.reviewerModel,
             **split_instructions(json.loads(r.findings), bot_logins),
             "operator_notes": round_notes(conn, run_id, r.round),
             "criteria": (reply_criteria(r, judged) if r.reply is not None
                          else final_criteria(r, judged) if r.round > cap
                          else round_criteria(judged.get(r.round, [])))}
            for r in store.read.rounds_of(conn, run_id)]


def round_criteria(entries):
    return [{"id": c.get("id", f"C{c['n']}"), "n": c["n"],
             "status": c["status"], "note": c["note"]}
            for c in sorted(entries, key=lambda c: c["n"])]


def final_criteria(final, judged):
    if final.verdict == "error":
        return []
    newest = next(iter(judged.values()), [])
    verdicts = {c["n"]: dict(c, status="met", note="")
                for c in round_criteria(newest)}
    verdicts.update((c["n"], c) for c in round_account(final).criteria)
    return [verdicts[n] for n in sorted(verdicts)]


def reply_criteria(recorded, judged):
    own = {c["n"]: c for c in round_criteria(judged.get(recorded.round, []))}
    served = {}
    for c in round_account(recorded).criteria:
        if own and c["n"] not in own:
            continue
        checked = own.get(c["n"], c)
        downgraded = c["status"] == "met" and checked["status"] != "met"
        served[c["n"]] = checked if downgraded else c
    for n, c in own.items():
        served.setdefault(n, c)
    return [served[n] for n in sorted(served)]


def served_precheck(prechecks):
    if not prechecks:
        return None
    first = prechecks[0]
    return {"sha": first["sha"], "criteria": [
        {"id": c["id"], "n": c["criterion"],
         "witnessed": bool(c["files"]) and not c["gaps"],
         "note": ("; ".join(c["gaps"]) if c["gaps"]
                  else "" if c["files"] else "names no test file")}
        for c in first["criteria"]]}


def advisories(events):
    return [{"tone": "advisory", "message": e.summary}
            for e in events if e.kind == "bot_finding"]


def run_clocks(run, now):
    clock = now if run.endedAt is None else run.endedAt
    return {"elapsed_ms": clock - run.startedAt,
            "working_ms": effective_work(run, clock),
            "agent_ms": agent_work(run, clock),
            "verify_ms": verify_work(run, clock)}


def served_round_caps(conn, project, run_ids):
    caps = store.read.round_caps(conn, run_ids)
    configured = loop_config(project).review_rounds
    return {run_id: caps.get(run_id) or configured for run_id in run_ids}


def chain_detail(conn, project, run_id, now):
    from holophyte.agents.transcripts import turns
    runs = [store.read.run_detail(conn, link.id)
            for link in store.read.run_chains(conn, [run_id])[run_id]]
    caps = served_round_caps(conn, project, [run.id for run in runs])
    end = now if runs[-1].endedAt is None else runs[-1].endedAt
    return {"started_ms": runs[0].startedAt,
            "elapsed_ms": end - runs[0].startedAt,
            "working_ms": chain_work(effective_work, runs, now),
            "agent_ms": chain_work(agent_work, runs, now),
            "verify_ms": chain_work(verify_work, runs, now),
            "runs": [{"id": run.id, "attempt": run.attempt,
                      "outcome": run.outcome, "phase": run.phase,
                      "started_ms": run.startedAt, "ended_ms": run.endedAt,
                      **run_clocks(run, now),
                      "max_rounds": caps[run.id],
                      "turn_count": len(turns(turn_events(conn, run.id))),
                      "rounds": [{"round": r.round, "verdict": r.verdict,
                                  "reviewer_model": r.reviewerModel}
                                 for r in store.read.rounds_of(conn, run.id)]}
                     for run in runs]}


def split_instructions(findings, bot_logins=MERGE_KEYS["bot_authors"]):
    result = {"findings": [], "instructions": []}
    marker = " -- MENTIONED: ADDRESS: "
    for finding in findings:
        if finding.get("kind") == "instruction":
            if bot_author(finding.get("author", ""), bot_logins):
                finding = dict(finding)
                finding["kind"] = "finding"
                finding.setdefault("message", finding.get("request", ""))
                finding.setdefault("severity", "nit")
                result["findings"].append(finding)
            else:
                result["instructions"].append(finding)
        elif "kind" not in finding and marker in finding.get("message", ""):
            head, request = finding["message"].split(marker, 1)
            location = re.match(r"^- (.*?) @([^:]+):", head)
            path, line = finding.get("path", "(no file)"), finding.get("line")
            author = ""
            if location:
                path, author = location.groups()
                file_line = re.match(r"^(.*):(\d+)$", path)
                if file_line:
                    path, line = file_line[1], int(file_line[2])
            if bot_author(author, bot_logins):
                result["findings"].append(finding)
                continue
            result["instructions"].append(dict(
                kind="instruction", path=path, line=line, author=author,
                request=re.split(r"\nVERDICT:", request, maxsplit=1)[0].strip(),
                url=finding.get("url", "")))
        else:
            result["findings"].append(finding)
    result["findings"] = [normalize_thread(f, bot_logins) for f in result["findings"]]
    return result


def run_ledger(project, run_id):
    failed, run = locate_run(project, run_id)
    if failed is not None:
        return failed
    conn = store.read.open_readonly(project.store_path)
    try:
        entries = store.read.ledger(conn, run.id)
    finally:
        conn.close()
    return 200, {
        "run_id": run.id, "ticket": run.linearIdentifier, "ticket_url": run.ticketUrl,
        "entries": [ledger_entry(e, {}) for e in entries],
    }


def ledger_entry(entry, head):
    body = {**head, "at": entry.at, "kind": entry.kind,
            "source": entry.source, "text": entry.text}
    if entry.kind == "intervention":
        body["cleared"] = entry.cleared
        body["waited_ms"] = entry.waitedMs
    return body


LEDGER_LIMIT = 200
LEDGER_CAP = 1000


def ledger(project, query):
    try:
        since = parse_since(query)
        kind = parse_filter(query, "kind", allowed=store.LEDGER_KINDS)
        ticket = parse_filter(query, "ticket")
        limit = parse_limit(query, default=LEDGER_LIMIT, cap=LEDGER_CAP)
    except ValueError as bad:
        return 400, {"error": str(bad)}
    if not project.store_path.exists():
        return 503, no_store(project)
    conn = store.read.open_readonly(project.store_path)
    try:
        entries = store.read.ledger_since(conn, since, kind=kind,
                                          ticket=ticket, limit=limit,
                                          hide_launch_backoff=True)
        route_rows = (route_down_rows(conn)
                      if ticket is None and kind in (None, "intervention") else [])
        feed = [ledger_entry(e, {"run": e.runId, "ticket": e.ticket,
                                 "pr_url": e.prUrl})
                for e in entries]
        if ticket is None and kind in (None, "intervention"):
            feed.extend(migration_rows(conn, since, limit, str(project.path)))
        if ticket is None and kind is None:
            feed.extend(day_log.park_rows(conn, since, limit))
            feed.extend(day_log.failure_rows(conn, since, limit))
        feed.sort(key=lambda row: row["at"], reverse=True)
    finally:
        conn.close()
    return 200, {
        "entries": feed[:limit],
        "active_outages": route_rows, "since": since, "limit": limit,
    }


def migration_rows(conn, since, limit, project_path):
    from holophyte.cli.report import migration_line

    if "note" not in {r[1] for r in conn.execute("PRAGMA table_info(interventions)")}:
        return []
    rows = conn.execute(
        "SELECT note, at FROM interventions WHERE action = 'migrate'"
        " AND note IS NOT NULL"
        " AND at >= ? ORDER BY at DESC, id DESC LIMIT ?", (since, limit)).fetchall()
    return [{"at": at, "run": None, "ticket": None, "kind": "intervention",
             "source": "factory", "action": "migrate", "tone": "neutral",
             "text": migration_line(note, detail["to"]),
             "schema_to": detail["to"], "schema_from": detail["from"],
             "project": project_path, "pr_url": None,
             "cleared": None, "waited_ms": None} for note, at in rows
            for detail in [json.loads(note)]]


def route_down_rows(conn):
    from store import launch_backoff

    rows = []
    for (project_id,) in conn.execute(
            "SELECT id FROM projects WHERE launchBackoffReason IS NOT NULL"):
        state = launch_backoff.current(conn, project_id)
        started = datetime.fromtimestamp(
            state["since"] / 1000, timezone.utc).strftime("%H:%M")
        rows.append({
            "project": project_id, "run": None, "ticket": None,
            "kind": "route_down", "source": "loop", "at": state["since"],
            "reason": state["reason"],
            "text": f"implementer route down since {started} UTC: {state['reason']}",
        })
    return rows


def run_files(project, run_id):
    failed, run = locate_run(project, run_id)
    if failed is not None:
        return failed
    worktree = worktree_path(project, run.branch) if run.branch else None
    try:
        touched = touched_files(project.path, run.branch, run.mergeSha,
                                worktree=worktree)
    except RangeError as error:
        missing_branch = f"branch {run.branch} no longer exists in the repository"
        if (run.endedAt is None and worktree is not None
                and not worktree.is_dir() and str(error) == missing_branch):
            return 409, {"error": f"branch {run.branch} not cut yet",
                         "run": run.id, "pending": True}
        return 409, {"error": str(error), "run": run.id}
    except subprocess.TimeoutExpired:
        return 504, {"error": f"git did not answer within {GIT_TIMEOUT}s",
                     "run": run.id}
    return 200, {
        "run": run.id, "base": touched.base, "head": touched.head,
        "files": [{"path": f.path, "status": f.status,
                   "added": f.added, "deleted": f.deleted}
                  for f in touched.files],
        "total_added": touched.total_added,
        "total_deleted": touched.total_deleted,
        "truncated": touched.truncated,
    }


def active_routes(project):
    from holophyte.agents.agent_routes import active_fallbacks, safe_command
    from holophyte.agents.harness import PROFILES_KEY, implementer_profiles
    from holophyte.config.reader import AGENT_CONFIG_KEYS

    fallback = active_fallbacks(project)
    table = {key: safe_command(project, value)
             for key, value in (project.config().get("agents") or {}).items()
             if key in AGENT_CONFIG_KEYS.values() and isinstance(value, (str, dict))}
    seats = {seat: seat_route(fallback, table, seat)
             for seat in AGENT_CONFIG_KEYS.values()
             if seat not in ("critic", "adversary", "consolidator")}
    profiles = {f"{PROFILES_KEY}.{name}": safe_command(project, seat.options)
                for name, seat in implementer_profiles(project).items()}
    return seats | {key: seat_route(fallback, profiles, key)
                    for key in profiles}


def seat_route(fallback, table, seat):
    if seat in fallback and fallback[seat] is None:
        return {"command": None, "down": True}
    return {"command": fallback.get(seat, table.get(seat)),
            **({"fallback": fallback[seat]} if seat in fallback else {})}


TRANSCRIPT_ENTRY_CHARS = 20_000
RUN_TURNS_PATH = re.compile(r"^/runs/([^/]+)/turns$")
RUN_TRANSCRIPT_PATH = re.compile(r"^/runs/([^/]+/turns/[^/]+)/transcript$")


def _load_turns(project, text):
    from holophyte.agents.transcripts import turns
    failed, run = locate_run(project, text)
    if failed is not None:
        return failed, None, None
    conn = store.read.open_readonly(project.store_path)
    try:
        return None, run, turns(turn_events(conn, run.id))
    finally:
        conn.close()


def run_turns(project, text):
    failed, run, loaded = _load_turns(project, text)
    if failed is not None:
        return failed
    return scrubbed_answer(project, run.id, {"turns": loaded})


def _render_transcript(path, turn, secrets):
    from holophyte.agents.transcripts import render
    from holophyte.redact import outbound
    entries = transcript_window(render(path), turn)
    for entry in entries:
        text = outbound(entry['text'], secrets)
        entry['text'] = text[:TRANSCRIPT_ENTRY_CHARS]
        entry['cut'] = len(text) > TRANSCRIPT_ENTRY_CHARS
        if entry['summary'] is not None:
            entry['summary'] = outbound(entry['summary'], secrets)
    return entries


def run_transcript(project, segment):
    from holophyte.agents.transcripts import locate
    from holophyte.config.serve_settings import serve_config
    roots = serve_config(project).transcripts
    missing = (404, {"error": "transcript unavailable"})
    if not roots:
        return missing
    run_id, _, turn_id = segment.split('/')
    failed, run, loaded = _load_turns(project, run_id)
    if failed is not None:
        return failed
    secrets = current_secrets(project)
    if secrets is None:
        return 503, {"error": "the project config cannot be read, so its"
                              " secrets cannot be redacted", "run": run.id}
    turn = next((t for t in loaded if str(t['id']) == turn_id), None)
    if turn is None:
        return missing
    for root in roots:
        for kind in ('codex', 'devin', 'claude'):
            try:
                path = locate(kind, turn['session_id'], root)
                if path is not None:
                    return 200, {"entries": _render_transcript(path, turn, secrets)}
            except (OSError, UnicodeError, RuntimeError):
                continue
    return missing


def transcript_window(entries, turn):
    seconds, ended = turn['seconds'], turn['ended_ms']
    if seconds is None or ended is None:
        return entries
    started = ended - seconds * 1000
    return [entry for entry in entries if entry['at_ms'] is None
            or started - 2000 <= entry['at_ms'] <= ended + 2000]


def run_stages(project, text):
    failed, run = locate_run(project, text)
    if failed is not None:
        return failed
    conn = store.read.open_readonly(project.store_path)
    try:
        lanes = [store.read.run_detail(conn, link.id)
                 for link in store.read.run_chains(conn, [run.id])[run.id]
                 if link.id != run.id]
        ids = [lane.id for lane in lanes] + [run.id]
        pinned = run_pipelines(conn, ids)
        attempts = stage_attempts(conn, ids)
    finally:
        conn.close()
    body = {"run": run.id, "pipeline": served_pipeline(pinned.get(run.id)),
            "attempts": [attempt._asdict() for attempt in attempts[run.id]],
            "lanes": [{"run": lane.id, "attempt": lane.attempt,
                       "outcome": lane.outcome,
                       "pipeline_revision": pinned.get(lane.id, {}).get(
                           "revision"),
                       "attempts": [attempt._asdict()
                                    for attempt in attempts[lane.id]]}
                      for lane in lanes]}
    return scrubbed_answer(project, run.id, body)


def scrubbed_answer(project, run_id, body):
    from holophyte.stages.standard import scrubbed
    secrets = current_secrets(project)
    if secrets is None:
        return 503, {"error": "the project config cannot be read, so its"
                              " secrets cannot be redacted", "run": run_id}
    return 200, scrubbed(body, secrets)


READ_FILE = object()


def current_secrets(project, *snapshots, on_disk=READ_FILE):
    from holophyte.config.reader import load_config
    from holophyte.redact import known_secrets, remember_secrets, seen_secrets
    found = frozenset().union(*map(known_secrets, snapshots))
    if on_disk is READ_FILE:
        try:
            on_disk = load_config(project.config_path)
        except (SystemExit, ValueError, OSError):
            on_disk = None
    if on_disk is not None:
        found |= known_secrets(project.config()) | known_secrets(on_disk)
    remember_secrets(project.config_path, found)
    return None if on_disk is None else seen_secrets(project.config_path)


def served_pipeline(pinned):
    if pinned is None:
        return None
    return {key: pinned[key] for key in ("id", "name", "revision", "format",
                                         "merge", "stages")}
