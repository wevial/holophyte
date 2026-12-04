import os
import shlex
import subprocess
import tempfile
import time
from dataclasses import dataclass, replace
from pathlib import Path

from holophyte.agents.agent_output import claude_result, streamed
from holophyte.agents.agent_routes import route_prose, routes, safe_command
from holophyte.agents.claude_sdk import run_turn
from holophyte.agents.harness import ClaudeSdk, critic_seat
from holophyte.agents.harness import seat as harness_seat
from holophyte.agents.probe_log import record_probe
from holophyte.agents.review_workspace import (
    critic_workspace,
    publish_review_refs,
    review_refs,
    review_scratch,
    table_review,
)
from holophyte.config.agent_settings import (
    agent_command,
    fallback_entries,
    review_route,
    review_tier,
    runs_implementer_route,
)
from holophyte.config.reader import (
    ADVERSARY_CLAUDE,
    AGENT_CONFIG_KEYS,
    DEFAULT_IMPLEMENTER,
    IMPL_EFFORT,
    IMPL_MODEL,
    SHA_ROLES,
    adversary_credential,
    critic_fallback,
    review_profile,
)
from holophyte.isolation import launcher
from holophyte.loop.gates import run_capped, sh
from holophyte.redact import safe_print as print
from holophyte.review import review_runner

# A prompt any healthy harness answers well inside `PROBE_TIMEOUT` seconds.
PROBE_GOAL = "Reply with the single word: ready"
REVIEW_PROBE_GOAL = (
    "Run the read-only command `git rev-parse HEAD` in the current checkout. "
    "Reply with ready followed by the full commit id from the command output."
)
PROBE_WORD = "ready"
PROBE_TIMEOUT = 90
PROBE_TAIL_LINES = 5


@dataclass(frozen=True)
class ProbeResult:

    command: list
    returncode: object
    output: str
    timeout: int
    launch_error: str = None
    seat: str = "implementer"
    expected_commit: str = None
    entry: int = 0
    answer: str = None
    launch_diagnostic: str = None
    exit_only: bool = False

    @property
    def timed_out(self):
        return self.returncode is None and self.launch_error is None

    @property
    def ok(self):
        if self.exit_only:
            return self.returncode == 0
        witness = self.expected_commit or PROBE_WORD
        said = self.output if self.answer is None else self.answer
        return self.returncode == 0 and witness in said.lower()

    def reason(self):
        if self.ok:
            return None
        if self.launch_error:
            why = f"could not start: {self.launch_error}"
        elif self.timed_out:
            why = f"no answer within {self.timeout}s"
        elif self.returncode:
            why = f"exit {self.returncode}"
        elif self.expected_commit:
            why = "route answered without reporting the commit; cannot run commands"
        else:
            why = f"exit 0 but no {PROBE_WORD!r} in the output"
        return why

    def describe(self):
        shown = " ".join(shlex.quote(part) for part in self.command)
        if self.ok:
            return f"[holo2] {self.seat} probe passed: {shown}"
        why = (f"could not start: {self.launch_diagnostic}"
               if self.launch_diagnostic else self.reason())
        tail = self.tail()
        lines = [f"[holo2] {self.seat} probe failed ({why}): {shown}"]
        lines += [f"[holo2]   | {line}" for line in tail] or [
            "[holo2]   | (no output)"]
        return "\n".join(lines)

    def tail(self):
        return self.output.strip().splitlines()[-PROBE_TAIL_LINES:]

    def to_json(self):
        return {"ok": self.ok, "command": list(self.command),
                "returncode": self.returncode, "timed_out": self.timed_out,
                "launch_error": self.launch_error,
                "timeout": self.timeout, "output": self.tail()}


def probe_diagnostic(project, probe):
    safe = replace(probe, command=[safe_command(project, shlex.join(probe.command))])
    return route_prose(project, safe.describe())


def probe_implementer(project, timeout=None):
    return probe_seat(project, "implement", timeout=timeout)


def probe_seat(project, role, *, fallback=False, timeout=None):
    probe = None
    for entry in range(max(len(fallback_entries(project, role)), 1)
                       if fallback else 1):
        if probe is not None:
            print(probe_diagnostic(project, probe))
        started = time.time()
        probe = probe_route(project, role, fallback, timeout, entry)
        ended = time.time()
        if probe is not None:
            record_probe(project, probe, fallback, started, ended)
        if probe is None or probe.ok:
            break
    return probe


def launch_failure_reason(error):
    if isinstance(error, OSError) and error.errno is not None:
        return os.strerror(error.errno)
    message = str(error)
    for reason in ("Codex CLI is not installed", "review preflight did not complete",
                   "command failed (1)"):
        if message == reason or message.startswith(reason + ": "):
            return reason
    if message.startswith("`") and "` failed:" in message:
        return "command failed"
    return "launch failed"


def probe_route(project, role, fallback, timeout, entry):
    if runs_implementer_route(project, role, fallback=fallback):
        return None
    goal = REVIEW_PROBE_GOAL if role in SHA_ROLES else PROBE_GOAL
    cmd = agent_command(project, role, goal, fallback=fallback, entry=entry)
    default = cmd is None
    pair = None
    if default and role == "implement":
        if fallback or (agent_command(project, role, "", fallback=True) is None
                        and launcher.route_for(project).backend != "container"):
            return None
        cmd = [DEFAULT_IMPLEMENTER, "-p", PROBE_GOAL, "--model", IMPL_MODEL,
               "--effort", IMPL_EFFORT]
    elif default:
        pair = review_route(project, fallback=fallback)
        if pair is None or not (fallback or container_fallback_profile(project, role)
                                or agent_command(project, role, "", fallback=True)):
            return None
        cmd = ["default-review", review_profile(*pair)]
    cap = PROBE_TIMEOUT if timeout is None else timeout
    if role in ("implement", "trim"):
        seat = harness_seat(project, role, fallback=fallback)
        return probe_launch(project, cmd, cap, AGENT_CONFIG_KEYS[role], entry,
                            claude=seat is not None and seat.name == "claude")
    seat, cmd = (None, cmd) if default else review_probe(project, role,
                                                         fallback, goal, cmd)
    sha = None
    with tempfile.TemporaryDirectory(prefix="holophyte-probe-") as scratch:
        try:
            if role in SHA_ROLES:
                sh(["git", "clone", "--shared", "--quiet",
                    str(project.path), scratch])
                sha = sh(["git", "rev-parse", "HEAD"], cwd=scratch).strip()
                publish_review_refs(Path(scratch), sha, sha)
            if default:
                out = review_runner.run_review(
                    repo=Path(scratch), base_sha=sha, candidate_sha=sha,
                    prompt=goal, model=pair[0], effort=pair[1],
                    profile=review_profile(*pair),
                    timeout=cap, verdicts=None,
                    service_tier=review_tier(project, fallback=fallback))
                code = 0
            else:
                code, out = probe_configured_review(seat, role, goal, cmd,
                                                    scratch, cap)
        except subprocess.TimeoutExpired as expired:
            partial = expired.output or ""
            if isinstance(partial, bytes):
                partial = partial.decode(errors="replace")
            return ProbeResult(cmd, None, partial, cap, seat=AGENT_CONFIG_KEYS[role],
                               expected_commit=sha, entry=entry)
        # The config write has already landed: a route that cannot start fails.
        except (OSError, RuntimeError, UnicodeError,
                review_runner.ReviewBoundaryError) as failed:
            return ProbeResult(cmd, None, "", cap,
                               launch_error=launch_failure_reason(failed),
                               launch_diagnostic=str(failed),
                               seat=AGENT_CONFIG_KEYS[role], expected_commit=sha,
                               entry=entry)
    return ProbeResult(cmd, code, out or "", cap, seat=AGENT_CONFIG_KEYS[role],
                       expected_commit=sha, entry=entry)


def probe_launch(project, cmd, cap, seat, entry=0, *, claude=False):
    with tempfile.TemporaryDirectory(prefix="holophyte-probe-") as scratch:
        try:
            code, out = launcher.launch(
                replace(launcher.turn_route(project, cmd), writable=False), scratch,
                launcher.environment(project), cmd, timeout=cap,
                runner=run_capped)
        except subprocess.TimeoutExpired as expired:
            partial = expired.output or ""
            if isinstance(partial, bytes):
                partial = partial.decode(errors="replace")
            return ProbeResult(cmd, None, partial, cap, seat=seat, entry=entry)
        except (OSError, RuntimeError, UnicodeError,
                review_runner.ReviewBoundaryError) as failed:
            return ProbeResult(cmd, None, "", cap,
                               launch_error=launch_failure_reason(failed),
                               launch_diagnostic=str(failed),
                               seat=seat, entry=entry)
    probe = ProbeResult(cmd, code, out or "", cap, seat=seat, entry=entry)
    if claude:
        decoded = claude_result(probe.output)
        probe = replace(probe, answer=decoded[0] if decoded else
                        "" if streamed(probe.output) else probe.output)
    return probe


def probe_adversary_claude(project, timeout=None):
    credential = adversary_credential(project)
    if credential is None or agent_command(project, "adversary", "") is not None:
        return None
    model, effort = ADVERSARY_CLAUDE
    return container_probe(project, "adversary", {
        "harness": "claude", "model": model, "effort": effort,
        "credential": credential}, timeout)


def probe_council_seat(project, number, route, timeout=None):
    started = time.time()
    probe = container_probe(project, f"council seat {number}", route, timeout)
    record_probe(project, probe, False, started, time.time())
    return probe


def probe_council_consolidator(project, route, timeout=None):
    if route is None:
        return probe_seat(project, "consolidate", timeout=timeout)
    started = time.time()
    probe = container_probe(project, "council consolidator", route, timeout,
                            review_tier(project))
    record_probe(project, probe, False, started, time.time())
    return probe


def container_probe(project, seat, route, timeout=None, service_tier=None):
    cmd, cap = [route["harness"], "--model", route["model"]], timeout or PROBE_TIMEOUT
    with tempfile.TemporaryDirectory(prefix="holophyte-probe-") as scratch:
        sh(["git", "clone", "--shared", "--quiet", str(project.path), scratch])
        sha = sh(["git", "rev-parse", "HEAD"], cwd=scratch).strip()
        publish_review_refs(Path(scratch), sha, sha)
        try:
            out = review_runner.run_review(
                repo=Path(scratch), base_sha=sha, candidate_sha=sha,
                prompt=REVIEW_PROBE_GOAL, timeout=cap, verdicts=None, **route,
                **({"service_tier": service_tier} if service_tier else {}))
        except subprocess.TimeoutExpired:
            return ProbeResult(cmd, None, "", cap, seat=seat,
                               expected_commit=sha)
        except (review_runner.ReviewBoundaryError, OSError) as failed:
            return ProbeResult(cmd, None, getattr(failed, "output", ""), cap,
                               launch_error=str(failed), seat=seat,
                               expected_commit=sha)
    return ProbeResult(cmd, 0, out, cap, seat=seat, expected_commit=sha)


def container_fallback_profile(project, role):
    if (role not in SHA_ROLES or role == "consolidate"
            or AGENT_CONFIG_KEYS[role] in (project.config().get("agents") or {})):
        return None
    pair = review_route(project, fallback=True)
    return review_profile(*pair) if pair else None


def review_probe(project, role, fallback, goal, cmd):
    seat = harness_seat(project, role, fallback=fallback)
    if seat is None:
        return None, cmd
    seat = replace(seat, reply_schema=False)
    return seat, seat.turn(goal)


def probe_configured_review(seat, role, goal, cmd, clone, cap):
    if role not in SHA_ROLES:
        return run_capped(cmd, clone, cap)
    env = {key: value for key, value in os.environ.items()
           if key != "HOLOPHYTE_REVIEW_RESUME"}
    env["HOLOPHYTE_REVIEW_CANDIDATE"] = review_refs(None)[1]
    with review_scratch(clone) as scratch:
        env["HOLOPHYTE_REVIEW_SCRATCH"] = str(scratch)
        if seat is None:
            return run_capped(cmd, clone, cap, env=env)
        output = table_review(seat, goal, clone, scratch, cap, env, role)
    if output.timed_out:
        raise subprocess.TimeoutExpired(cmd, cap, output="")
    return output.exit_code, output


def probe_writer(project, *, activate):
    probe = probe_seat(project, "write")
    if probe is None:
        return
    print(probe_diagnostic(project, probe))
    if not probe.ok:
        print("[holo2] writer route down; using implementer for PR text")
    if activate:
        state = routes(project)
        state.writer_failed = not probe.ok
        state.publish()


def probe_critic(project, provider, *, activate, timeout=None):
    seat = critic_seat(project)
    if seat is None:
        return None
    listing = seat.probe()
    if listing is not None:
        probe = replace(critic_probe(project, listing, timeout), exit_only=True)
    else:
        probe = critic_probe(project, seat.turn(PROBE_GOAL), timeout,
                             sdk_probe(seat) if seat.name == ClaudeSdk.name
                             else run_capped)
    print(probe_diagnostic(project, probe))
    if not probe.ok and critic_fallback(project) is not None:
        from holophyte.agents.fallback import startup_fallback
        probe = startup_fallback(project, provider, "critic", probe, activate)
    if not probe.ok:
        print("[holo2] critic route down; claims skip the relevance check")
    if activate:
        routes(project).critic_failed = not probe.ok
    return probe


def sdk_probe(seat):
    def run(cmd, checkout, cap):
        code, reply, _ = run_turn(seat, PROBE_GOAL, checkout, cap)
        return code, reply
    return run


def critic_probe(project, cmd, timeout, run=run_capped):
    cap = PROBE_TIMEOUT if timeout is None else timeout
    try:
        with critic_workspace(project) as checkout:
            code, out = run(cmd, checkout, cap)
        return ProbeResult(cmd, code, out or "", cap, seat="critic")
    except subprocess.TimeoutExpired as expired:
        partial = expired.output or ""
        if isinstance(partial, bytes):
            partial = partial.decode(errors="replace")
        return ProbeResult(cmd, None, partial, cap, seat="critic")
    except (OSError, RuntimeError) as failed:
        return ProbeResult(cmd, None, "", cap, launch_error=str(failed),
                           seat="critic")
