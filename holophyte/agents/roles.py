import json
import os
import re
import shlex
import subprocess
from dataclasses import replace
from pathlib import Path

from holophyte.agents.agent_output import (
    AgentOutput,
    ImplementerOutput,
    claude_json_turn,
    claude_marked_error,
    claude_result,
)
from holophyte.agents.agent_routes import route_prose, routes, safe_command
from holophyte.agents.agent_turns import (
    argv_label,
    family_label,
    record_crash,
    record_turn,
    recorded_turn,
    timed_turn,
)
from holophyte.agents.claude_sdk import critic_turn as sdk_critic_turn
from holophyte.agents.fallback import (
    activate_fallback,
    failed_turn,
    failure_line,
    outage_reason,
    record_pending_switch,
    refusal_fallback,
)
from holophyte.agents.harness import (
    ClaudeSdk,
    Codex,
    agent_session,
    critic_seat,
    route_text,
)
from holophyte.agents.harness import seat as harness_seat
from holophyte.agents.probes import PROBE_TIMEOUT, container_fallback_profile
from holophyte.agents.review_workspace import (
    check_review_refs,
    configured_review,
    publish_review_refs,
    review_refs,
    review_scratch,
    table_review,
)
from holophyte.agents.turn_progress import TurnProgress
from holophyte.agents.turn_tools import report_asked
from holophyte.config.agent_settings import (
    agent_command,
    fallback_entries,
    review_memory,
    review_route,
    review_tier,
    turn_cap,
    turn_quiet_sec,
)
from holophyte.config.config_tables import sweep_config
from holophyte.config.reader import (
    AGENT_CONFIG_KEYS,
    DEFAULT_IMPLEMENTER,
    IMPL_EFFORT,
    IMPL_MODEL,
    SHA_ROLES,
    review_profile,
)
from holophyte.config.worktree_settings import carry_directories
from holophyte.isolation import launcher
from holophyte.loop.gates import GroupKill, InfraFailure, run_capped
from holophyte.pr.mockup import review_carry
from holophyte.redact import REDACTED, known_secrets, outbound
from holophyte.review import review_runner
from holophyte.review.json_reply import (
    CONSOLIDATED_SCHEMA_FILE,
    COUNCIL_SCHEMA_FILE,
    SchemaBrief,
    route_brief,
)

REVIEW_TIMEOUT = 1800
WRITING_ROLES = ("implement", "trim")


def agent_route(project, role):
    role = effective_role(project, role)
    command = (routes(project).commands.get(role)
            or route_text((project.config().get("agents") or {}).get(
                AGENT_CONFIG_KEYS[role]))
            or (DEFAULT_IMPLEMENTER if role == "implement" else
                review_profile(*review_route(project))))
    return safe_command(project, command)


def effective_role(project, role):
    down = {"write": "writer_failed", "trim": "trimmer_failed"}.get(role)
    if down and (getattr(routes(project), down)
                 or agent_command(project, role, "") is None):
        return "implement"
    return role


def record_session(project, conn, run_id, role, output, cwd=None,
                   on_start=None):
    import store
    from holophyte.config.agent_settings import implementer_session

    if role != "implement" or conn is None or run_id is None:
        return
    if launcher.route_for(project).backend == "container":
        return
    fallback = role in routes(project).commands
    seat = None if fallback else harness_seat(project, role)
    if seat is not None:
        session = seat.reported_session(output, None if cwd is None else (
            lambda argv, timeout: run_capped(argv, cwd, timeout,
                                             on_start=on_start,
                                             stderr=subprocess.DEVNULL)))
    else:
        pattern = implementer_session(project)
        match = pattern.search(output) if pattern is not None else None
        session = match.group(1) if match else None
    if session:
        store.record_agent_session(conn, run_id, session, role,
                                   "fallback" if fallback else "primary")
    return session or None


def writer_turn(project, goal, cwd, timeout, on_start):
    """The configured wrapper supplies its own read-only sandbox."""
    goal = outbound(goal, known_secrets(project.config()))
    cmd = agent_command(project, "write", goal)
    cap = min(timeout, 1800) if timeout is not None else 1800
    with review_scratch(cwd) as scratch:
        env = dict(os.environ, HOLOPHYTE_REVIEW_SCRATCH=str(scratch))
        hook = {"on_start": on_start} if on_start is not None else {}
        code, output = run_capped(cmd, cwd, cap, env=env, **hook)
    return AgentOutput(output.strip(), shlex.join(cmd[:-1]), exit_code=code)


def critic_turn(project, goal, cwd, timeout, task=None):
    """Advice only: a claim goes ahead when the turn fails, with no mid-turn switch."""
    secrets = known_secrets(project.config())
    goal = outbound(goal, secrets)
    cap = PROBE_TIMEOUT if timeout is None else timeout
    fallback = routes(project).commands.get("critic")
    if fallback is not None:
        argv = shlex.split(fallback) + [goal]
        code, output = run_capped(argv, cwd, cap)
        return AgentOutput(output.strip(), shlex.join(argv[:-1]), exit_code=code)
    seat = critic_seat(project)
    if seat.name == ClaudeSdk.name:
        return sdk_critic_turn(seat, goal if task is None else report_asked(goal),
                               cwd, cap, task, secrets)
    argv = seat.turn(goal)
    code, output = run_capped(argv, cwd, cap)
    return AgentOutput(output.strip(), seat.named(argv), exit_code=code)


def agent(project, role, goal, cwd, *, base_sha=None, candidate_sha=None,
          timeout=None, on_start=None, conn=None, run_id=None, argv=None,
          review_round=None, family_route=None, task=None):
    from store.working import working

    requested_role = role
    role = effective_role(project, role)
    with working(conn, run_id):
        if role in ("write", "critic"):
            return recorded_turn(project, requested_role, role, conn, run_id,
                                 lambda: writer_turn(
                                     project, goal, cwd, timeout, on_start)
                                 if role == "write" else critic_turn(
                                     project, goal, cwd, timeout, task))
        if role in ("review", "consolidate") and family_route is not None:
            return seat_review(project, role, goal, cwd, base_sha,
                               candidate_sha, conn, run_id, family_route,
                               timeout)
        record_pending_switch(project, role, conn, run_id)
        kwargs = dict(base_sha=base_sha, candidate_sha=candidate_sha,
                      timeout=timeout, on_start=on_start, conn=conn,
                      run_id=run_id, argv=argv, review_round=review_round,
                      session=requested_role == "implement",
                      family_route=family_route)

        def launch():
            try:
                return recorded_turn(
                    project, requested_role, role, conn, run_id,
                    lambda: _agent(project, role, goal, cwd, **kwargs),
                    family_route)
            except InfraFailure as failure:
                record_review_boundary(conn, run_id, role, failure)
                raise

        def attempt():
            return refusal_guarded(project, role, goal, cwd, kwargs, launch)
        try:
            output = attempt()
        except RefusedReview:
            raise
        except InfraFailure as failure:
            reason = argv is None and route_down(project, role, failure)
            if reason and activate_fallback(project, role, reason, conn, run_id):
                return second_attempt(attempt, failure)
            if timed_out(failure):
                output = second_attempt(attempt, failure)
            elif reason:
                raise
            else:
                output = boundary_recover(
                    project, role, goal, cwd, kwargs, attempt, failure)
        if argv is not None:
            return output
        return outage_checked(project, role, output, attempt, conn, run_id)


def seat_review(project, role, goal, cwd, base_sha, candidate_sha, conn,
                run_id, family_route, timeout):
    secrets = known_secrets(project.config())
    goal = outbound(str(goal), secrets)
    schema = (COUNCIL_SCHEMA_FILE if role == "review"
              else CONSOLIDATED_SCHEMA_FILE)

    def launch():
        return container_review(project, role, goal, cwd, base_sha,
                                candidate_sha, conn, run_id, False,
                                timeout=timeout, family_route=family_route,
                                reply_schema=schema)
    if conn is None or run_id is None:
        return launch()

    def ended(payload, crashed):
        payload.update(route="primary",
                       label=outbound(family_label(family_route), secrets))
        record_turn(conn, run_id, payload)
        if crashed is not None:
            record_crash(project, conn, run_id, role,
                         payload["exit_status"], crashed)
    return timed_turn(project, role, role, launch, ended, family_route)


def outage_checked(project, role, output, launch, conn, run_id):
    command = getattr(output, "command", agent_route(project, role))
    reason = failed_turn(output) and outage_reason(command, output)
    if reason:
        if activate_fallback(project, role, reason, conn, run_id):
            return launch()
        if role == "implement" and not getattr(output, "timed_out", False):
            raise InfraFailure(reason, "infra")
    return output


class RefusedReview(InfraFailure):
    failure_kind = "review_route"


def refusal_guarded(project, role, goal, cwd, kwargs, launch):
    try:
        return launch()
    except InfraFailure as failure:
        refusal = kwargs["argv"] is None and refused_review(role, failure)
        if not refusal:
            raise
        output = run_fallback_once(
            project, role, goal, cwd, kwargs, refusal,
            lambda _cmd, detail, err=failure: refusal_failure(
                err, refusal, detail))
        if output is None:
            raise refusal_failure(failure, refusal) from failure.__cause__
        return output


def refused_review(role, failure):
    from holophyte.review.adversary import REFUSAL, refused
    cause = failure.__cause__
    if (role != "review"
            or not isinstance(cause, review_runner.ReviewBoundaryError)
            or not refused(cause.provider_error)):
        return None
    return next(line for line in cause.provider_error.splitlines()
                if REFUSAL in line)


def run_fallback_once(project, role, goal, cwd, kwargs, reason, on_error, *,
                      cause="refused the turn"):
    conn, run_id = kwargs["conn"], kwargs["run_id"]
    command = refusal_fallback(project, role, reason, conn, run_id, cause=cause)
    if command is None:
        return None
    argv = shlex.split(command)
    try:
        output = fallback_turn(
            project, role, argv, conn, run_id,
            lambda: _agent(project, role, goal, cwd, **kwargs,
                           fallback_command=command))
    except (InfraFailure, OSError, RuntimeError, UnicodeError) as again:
        raise on_error(command, fallback_prose(project, argv, again)) from again
    if failed_turn(output):
        raise on_error(command, fallback_prose(project, argv, failure_line(output)))
    return output


def boundary_recover(project, role, goal, cwd, kwargs, attempt, failure):
    if unreadable_output(role, failure) is not None:
        try:
            return attempt()
        except RefusedReview:
            raise
        except InfraFailure as again:
            failure = again
    if (kwargs["argv"] is not None or role != "review"
            or not isinstance(failure.__cause__, review_runner.ReviewBoundaryError)):
        raise failure
    primary = getattr(failure, "command", None) or agent_route(project, role)
    if primary.startswith("claude "):
        raise failure
    reason = (outage_reason(primary, getattr(failure, "output", ""))
              or boundary_headline(failure.__cause__))
    output = run_fallback_once(
        project, role, goal, cwd, kwargs,
        reason,
        lambda cmd, detail: boundary_failure(
            project, primary, failure, cmd, detail),
        cause="hit the review boundary")
    if output is None:
        raise failure
    return output


def boundary_headline(error):
    return (f"command failed ({error.returncode})"
            if getattr(error, "returncode", None) is not None
            else str(error).partition("\n")[0])


def boundary_failure(project, primary, failure, command, detail):
    raised = InfraFailure(
        f"{failure}\nfallback reviewer {safe_command(project, command)} "
        f"failed after {safe_command(project, primary)}: {detail}",
        "review_route")
    raised.output = getattr(failure, "output", "")
    raised.command = getattr(failure, "command", None)
    return raised


def fallback_turn(project, role, argv, conn, run_id, launch):
    if conn is None or run_id is None:
        return launch()

    def ended(payload, crashed):
        payload.update(route="fallback", label=outbound(
            argv_label(argv), known_secrets(project.config())))
        record_turn(conn, run_id, payload)
        if crashed is not None:
            record_crash(project, conn, run_id, role, payload["exit_status"],
                         fallback_prose(project, argv, crashed))
    return timed_turn(project, role, role, launch, ended)


def fallback_prose(project, argv, text):
    arguments = {part for arg in argv[1:] if not arg.startswith("-")
                 for part in (arg, arg.split("=", 1)[-1]) if part}
    arguments |= {arg.split("=", 1)[1] for arg in argv[1:]
                  if arg.startswith("-") and "=" in arg[1:]
                  and arg.split("=", 1)[1]}
    text = str(text)
    if arguments:
        pattern = r"(?<!\w)(?:" + "|".join(
            re.escape(value) for value in sorted(arguments, key=len, reverse=True)
        ) + r")(?!\w)"
        text = re.sub(pattern, REDACTED, text)
    return route_prose(project, text)


def refusal_failure(failure, refusal, fallback=None):
    message = str(failure) if refusal in str(failure) else f"{failure}\n{refusal}"
    if fallback is not None:
        message += f"\nfallback reviewer failed: {fallback}"
    raised = RefusedReview(message)
    raised.output = getattr(failure, "output", "")
    raised.command = getattr(failure, "command", None)
    return raised


def route_down(project, role, failure):
    command = getattr(failure, "command", None) or agent_route(project, role)
    if event_free_review_startup(project, role, command, failure):
        return None
    reason = outage_reason(command, getattr(failure, "output", ""))
    if reason:
        return reason
    if (isinstance(failure.__cause__, review_runner.ReviewBoundaryError)
            and not command.startswith("claude ")
            and (container_fallback_profile(project, role)
                 or unreadable_adversary(project, role, failure))):
        return str(failure)
    return None


def event_free_review_startup(project, role, command, failure):
    cause = failure.__cause__
    if (role != "review" or command.startswith("claude ")
            or container_fallback_profile(project, role)
            or not isinstance(cause, review_runner.ReviewBoundaryError)
            or getattr(cause, "returncode", None) is None):
        return False
    stream = getattr(cause, "stdout", None)
    if stream is None:
        stream = getattr(cause, "output", "")
    return not has_codex_event(stream)


def has_codex_event(stream):
    for line in (stream or "").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and isinstance(event.get("type"), str):
            return True
    return False


def unreadable_adversary(project, role, failure):
    return (role == "adversary" and boundary_evidence(role, failure) is not None
            and fallback_entries(project, "adversary"))


def timed_out(failure):
    return isinstance(failure.__cause__, subprocess.TimeoutExpired)


def second_attempt(launch, failure):
    try:
        output = launch()
    except InfraFailure as again:
        if not (timed_out(failure) and timed_out(again)):
            raise
        raise InfraFailure(f"{failure} (twice)", "review_route") from again
    if timed_out(failure) and getattr(output, "timed_out", False):
        raise InfraFailure(f"{failure} (twice)", "review_route")
    return output


def unreadable_output(role, failure):
    cause = boundary_evidence(role, failure)
    if (role == "review" and cause is not None and cause.exit_status == 0
            and getattr(cause, "returncode", None) is None):
        return cause
    return None


def boundary_evidence(role, failure):
    cause = failure.__cause__
    if (role in ("review", "adversary")
            and isinstance(cause, review_runner.ReviewBoundaryError)
            and cause.exit_status is not None):
        return cause
    return None


def record_review_boundary(conn, run_id, role, failure):
    error = boundary_evidence(role, failure)
    if error is None or conn is None or run_id is None:
        return
    import store
    summary = (f"{role} turn output unreadable (exit {error.exit_status}): "
               f"{boundary_headline(error)}")
    if error.line is not None:
        summary += f"; line: {error.line}"
    store.record_event(conn, run_id, "review_boundary", summary, level="detail",
                       payload=json.dumps({"role": role, "line": error.line,
                                           "tail": error.tail,
                                           "exit_status": error.exit_status}))


def kept_session(project, role, conn, run_id, review_round, sessions):
    if role != "review" or None in (conn, run_id, review_round):
        return {}
    return {"transcripts": project.holo_dir / "transcripts",
            "on_session": sessions.append}


def refused_exit(role, error):
    from holophyte.review.adversary import refused
    return role == "adversary" and refused(error.provider_error)


def container_review(project, role, goal, cwd, base_sha, candidate_sha, conn,
                     run_id, switched, review_round=None, timeout=None,
                     family_route=None, reply_schema=False):
    from holophyte.loop.runs import heartbeat_while
    from holophyte.review.review_session import record_review_session
    model, effort = review_route(project, fallback=switched)
    tier = review_tier(project, fallback=switched)
    profile = review_profile(model, effort)
    turn = {"model": model, "effort": effort, "profile": profile}
    if family_route is not None and not switched:
        turn, profile = family_route, family_label(family_route)
        tier = None if role == "review" else tier
    cap = REVIEW_TIMEOUT if timeout is None else timeout
    configured = carry_directories(project)
    options = {} if tier is None else {"service_tier": tier}
    if (memory := review_memory(project)) != review_runner.MEMORY:
        options["memory"] = memory
    if role == "adversary":
        options["multi_agent"] = True
    if reply_schema:
        options["reply_schema"] = reply_schema
    sessions = []
    kept = kept_session(project, role, conn, run_id, review_round, sessions)
    # A kill ends the container's client; the runner removes the container.
    kill = GroupKill()
    beat_s = sweep_config(project).heartbeat_stale_ms / 2000
    try:
        with heartbeat_while(conn, run_id, beat_s, on_swept=kill):
            reviewed = review_runner.run_review(
                repo=Path(cwd),
                run_id=run_id,
                base_sha=base_sha,
                candidate_sha=candidate_sha,
                prompt=goal,
                timeout=cap,
                verdicts=None,
                carry=configured + review_carry(cwd, configured),
                on_start=kill.arm,
                **turn,
                **options,
                **kept,
            )
            output = AgentOutput(reviewed, profile)
        if getattr(reviewed, "usage", None) is not None:
            output.usage = reviewed.usage
        output.service_tier = tier
        for session in sessions:
            record_review_session(conn, run_id, session, role,
                                  "fallback" if switched else "primary",
                                  review_round)
        return output
    except review_runner.ReviewBoundaryError as e:
        if refused_exit(role, e):
            output = AgentOutput(e.provider_error, profile,
                                 exit_code=e.returncode)
            output.service_tier = tier
            return output
        # The candidate was never judged: the failure is the factory's.
        failure = InfraFailure(f"reviewer route failed for {role}:"
                               f" {e}", "review_route")
        failure.output = getattr(e, "output", "")
        failure.command = profile
        failure.service_tier = tier
        if getattr(e, "usage", None) is not None:
            failure.usage = e.usage
        raise failure from e
    except subprocess.TimeoutExpired as e:
        e.service_tier = tier
        if role not in ("review", "adversary"):
            raise
        failure = InfraFailure(
            f"{role} timed out after {cap}s", "review_route")
        failure.output = AgentOutput(str(failure), profile, timed_out=True)
        failure.service_tier = tier
        failure.tail = f"{e.output or ''}{e.stderr or ''}"[
            -review_runner.EVIDENCE_TAIL:]
        raise failure from e


def routed_seat(project, role, command, schemed):
    seat = harness_seat(project, role) if command is None else None
    return None if seat is None else replace(seat, reply_schema=schemed)


def review_argv(schemed, cmd):
    return Codex.schemed_command(cmd) if schemed else cmd


def stream_watch(project, streamed, role, cwd, conn, run_id):
    if not streamed:
        return {}
    if conn is None or run_id is None:
        return {"quiet": turn_quiet_sec(project)}
    progress = TurnProgress(conn, run_id, role, cwd,
                            known_secrets(project.config()))
    return {"quiet": turn_quiet_sec(project), "on_event": progress.seen}


def _agent(project, role, goal, cwd, *, base_sha=None, candidate_sha=None,
          timeout=None, on_start=None, conn=None, run_id=None, argv=None,
          review_round=None, session=False, family_route=None,
          fallback_command=None):
    if role not in AGENT_CONFIG_KEYS:
        raise ValueError(role)
    if role in SHA_ROLES and not (base_sha and candidate_sha):
        raise ValueError(f"{role} requires exact base_sha and candidate_sha")
    switched = (role in routes(project).commands
                and container_fallback_profile(project, role) is not None)
    command = fallback_command or (None if switched
                                   else routes(project).commands.get(role))
    goal = route_brief(project, goal, fallback_command)
    schemed = isinstance(goal, SchemaBrief)
    goal = outbound(goal, known_secrets(project.config()))
    cmd = (shlex.split(command) + [goal] if command else
           agent_command(project, role, goal))
    session_id = (agent_session(project, role, cmd)
                  if session and command is None and argv is None else None)
    if argv is not None:
        cmd = [outbound(arg, known_secrets(project.config())) for arg in argv] + [goal]
    seat = routed_seat(project, role, command, schemed)
    dispatched_route = (seat.named(cmd) if seat is not None else
                        shlex.join(cmd[:-1]) if cmd is not None else
                        DEFAULT_IMPLEMENTER)
    if cmd is None:
        if role not in WRITING_ROLES:
            return container_review(project, role, goal, cwd, base_sha,
                                    candidate_sha, conn, run_id, switched,
                                    review_round, timeout, family_route,
                                    reply_schema=schemed)
        cmd = [DEFAULT_IMPLEMENTER, "-p", goal, "--model", IMPL_MODEL,
               "--effort", IMPL_EFFORT]
    elif role not in WRITING_ROLES:
        publish_review_refs(Path(cwd), base_sha, candidate_sha, run_id=run_id)
    if role not in WRITING_ROLES:
        # runs imports agent_route: importing it at load would be a cycle.
        from holophyte.loop.runs import heartbeat_while
        from holophyte.review.review_session import prepare_environment, record_session

        beat_s = sweep_config(project).heartbeat_stale_ms / 2000
        cap = REVIEW_TIMEOUT if timeout is None else min(timeout, REVIEW_TIMEOUT)
        kill = GroupKill()
        try:
            with review_scratch(cwd) as scratch:
                with heartbeat_while(conn, run_id, beat_s, on_swept=kill):
                    env = dict(
                        os.environ,
                        HOLOPHYTE_REVIEW_CANDIDATE=review_refs(run_id)[1],
                        HOLOPHYTE_REVIEW_SCRATCH=str(scratch))
                    route = ('fallback' if fallback_command
                             or role in routes(project).commands else 'primary')
                    prepare_environment(project, env, conn, run_id, role, route,
                                        review_round)
                    if seat is not None:
                        output = table_review(seat, goal, cwd, scratch, cap, env,
                                              role, run_id=run_id, conn=conn,
                                              kill=kill)
                    else:
                        output = configured_review(review_argv(schemed, cmd), cwd,
                                                   cap, env, role,
                                                   dispatched_route,
                                                   on_start=kill.arm)
                # Past the heartbeat, which raises for a swept run: no session.
                record_session(scratch, conn, run_id, role, route, review_round)
                return output
        finally:
            check_review_refs(cwd, run_id, base_sha, candidate_sha)
    # A caller's timeout already carries budget_scale; the ceiling stretches too.
    cap = turn_cap(project)
    if timeout is not None:
        cap = min(timeout, cap)
    hook = {"on_start": on_start} if on_start is not None else {}
    if session_id is not None and conn is not None and run_id is not None:
        # Recorded before launch, so a turn the budget kills still leaves it.
        import store
        store.record_agent_session(conn, run_id, session_id, role, "primary")
    streamed = seat is not None and seat.name == "claude"
    hook.update(stream_watch(project, streamed, role, cwd, conn, run_id))
    code, out = launcher.launch(launcher.turn_route(project, cmd), cwd,
                                 launcher.environment(project), cmd,
                                 timeout=cap, runner=run_capped, project=project,
                                 keep_session=True, **hook)
    decoded = claude_result(out) if streamed else None
    if decoded is None:
        output = ImplementerOutput(out.strip(), code, dispatched_route)
    else:
        output = ImplementerOutput(decoded[0].strip(), code, dispatched_route)
        output.usage = decoded[1]
    output.is_error = claude_json_turn(
        cmd, seat.name if seat is not None else None) and claude_marked_error(out)
    return output
