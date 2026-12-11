"""A `holo` write verb's one result: a JSON object, or a line for a person."""
import dataclasses
import json
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

from holophyte.admission import project_of
from holophyte.config.project import Project, legacy_state_layouts
from holophyte.holo.grammar import (
    ALIASES,
    COMMANDS,
    FINDING_ADDRESS,
    FINDING_LINK,
    FINDING_UNLINK,
    KIND,
    LAUNCH,
    QUEUE_JUMP,
    QUEUE_REMOVE,
    SCOUT_ASK,
    SCOUT_FILE,
    SCOUT_KINDS,
    SCOUT_STEER,
    SCOUT_STOP,
    arguments,
    canonical,
    factory_argv,
)
from holophyte.holo.render import colour_on, symbol
from store.read import open_readonly

PREFIX = "[holo2] "
STDIN = "-"
RUN_DIGITS = len(str(2**63 - 1))


class Tee(StringIO):
    def __init__(self, through):
        super().__init__()
        self.through = through

    def write(self, text):
        self.through.write(text)
        return super().write(text)


def run_write(args, resolve):
    out, err = StringIO(), Tee(sys.stderr)
    target, before = [], None
    try:
        with redirect_stdout(out), redirect_stderr(err):
            target = resolve()
            before = newest_intervention(target) if args.command.records else None
            code, message = exit_parts(call(args, target))
    except SystemExit as stop:
        code, message = exit_parts(stop.code)
    lines = [line.removeprefix(PREFIX) for line in out.getvalue().splitlines()
             if line.strip()]
    lines += [message.removeprefix(PREFIX)] if message else []
    from_stderr = not lines and code != 0
    if from_stderr:
        lines = err.getvalue().strip().splitlines()[-1:]
    row = result_row(args, target, before, code)
    result = build_result(args, code, lines, row)
    if args.json:
        print(json.dumps(result))
    elif result["ok"]:
        print(human_text(result, lines, colour_on(sys.stdout)))
    elif not from_stderr:
        print(human_line(result, lines, colour_on(sys.stderr)), file=sys.stderr)
    return code


def usage_result(argv, line):
    options = argv[:argv.index("--")] if "--" in argv else argv
    rows = [(command.words, command) for command in COMMANDS]
    rows += [(alias, canonical(words)) for alias, words in ALIASES]
    command = next((command for prefix, command in rows
                    if tuple(argv[:len(prefix)]) == prefix), None)
    if command is not None and command.records is not None and "--json" in options:
        args = parsed(argv)
        if getattr(args, "command", None) is not command:
            args = SimpleNamespace(command=command)
        print(json.dumps(build_result(args, 2, [line.removeprefix(PREFIX)],
                                      (None, None))))


def parsed(argv):
    from holophyte.holo.cli import UsageError, build_parser
    try:
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            return build_parser().parse_known_args(argv)[0]
    except UsageError as usage:
        return usage.partial
    except SystemExit:
        return None


def exit_parts(code):
    if code is None or isinstance(code, int):
        return code or 0, None
    return 1, str(code)


def call(args, target):
    if args.command.mode is not None:
        from holophyte.cli.entry import _legacy_cli
        with tempfile.TemporaryDirectory() as scratch:
            if args.command.words == ("file",) and args.arg0 == STDIN:
                args.arg0 = str(Path(scratch) / "stdin.md")
                Path(args.arg0).write_bytes(sys.stdin.buffer.read())
            return _legacy_cli(target + factory_argv(args))
    if args.command.words == ("send-back",):
        return send_back(args, target)
    if args.command.words == ("steer",):
        return steer(args, target)
    if args.command.words in (("scout", LAUNCH), *SCOUT_KINDS):
        return scout(args, target)
    if args.command.words == SCOUT_FILE:
        return scout_file(args, target)
    if args.command.words == SCOUT_STOP:
        return scout_stop(args, target)
    if args.command.words in (SCOUT_ASK, SCOUT_STEER):
        return scout_message(args, target)
    if args.command.words in (QUEUE_JUMP, QUEUE_REMOVE):
        return queue(args, target)
    finding = {FINDING_ADDRESS: finding_address, FINDING_LINK: finding_link,
               FINDING_UNLINK: finding_unlink}.get(args.command.words)
    if finding is not None:
        return finding(args, target)
    from holophyte.holo.units import VERBS
    return VERBS[args.command.words](args, target)


def send_back(args, target):
    values, note = arguments(args, args.command)
    if not target:
        args.leaf.error("send-back needs its project: -p NAME|PATH")
    if note is None:
        args.leaf.error("send-back records the instruction the run goes back with")
    run_id = parse_run(values[0])
    if run_id is None:
        args.leaf.error("RUN must be a positive 64-bit run id")
    from holophyte.cli.operator import send_back_run
    project = located(target)
    author = getattr(args, "author", None)
    return send_back_run(project, run_id, note, author[-1] if author else None)


def steer(args, target):
    values, note = arguments(args, args.command)
    if not target:
        args.leaf.error("steer needs its project: -p NAME|PATH")
    if note is None or not note.strip():
        args.leaf.error("steer records a note: give it non-blank text")
    project = located(target)
    if args.withdraw:
        if args.hint or args.now:
            args.leaf.error("--withdraw drops amendments: it takes no --hint"
                            " or --now")
        from holophyte.cli.operator import withdraw_steers
        author = getattr(args, "author", None)
        return withdraw_steers(project, values[0], note,
                               author=author[-1] if author else None)
    from holophyte.cli.operator import steer_ticket
    author = getattr(args, "author", None)
    return steer_ticket(project, values[0], note, hint=args.hint,
                        author=author[-1] if author else None, now=args.now)


def last(args, dest):
    given = getattr(args, dest, None)
    return given[-1] if given else None


def counted(value):
    return int(value) if value and value.isascii() and value.isdigit() else value


def scout_body(args):
    _, note = arguments(args, args.command)
    kind = SCOUT_KINDS.get(args.command.words) or last(args, "kind")
    if kind is None:
        args.leaf.error(f"holo scout needs --kind {KIND.metavar}")
    body = {"ask": note, "kind": kind, "lead": last(args, "lead"),
            "helper": last(args, "helper"),
            "swarm": counted(last(args, "swarm")),
            "minutes": counted(last(args, "minutes")),
            "subject": last(args, "about"), "author": last(args, "author")}
    return {key: value for key, value in body.items() if value is not None}


def scout(args, target):
    from holophyte.scout.launch import launch
    return scout_action(args, target, scout_body(args), launch, "holo scout")


def scout_action(args, target, body, action, name):
    from holophyte.holo.mcp_tools import VIA
    if not target:
        args.leaf.error(f"{name} needs its project: -p NAME|PATH")
    signed = body.get("author", "").endswith(f" {VIA}")
    code, reply = action(located(target), body,
                         "holo mcp" if signed else name)
    if code == 400:
        args.leaf.error(reply["error"])
    if code != 200 or not reply["ok"]:
        return PREFIX + (reply.get("detail") or reply.get("error", ""))
    print(PREFIX + reply["detail"])
    return 0


def scout_file_body(args):
    values, note = arguments(args, args.command)
    body = {"scout": counted(values[0]), "item": counted(values[1]),
            "note": note, "author": last(args, "author")}
    return {key: value for key, value in body.items() if value is not None}


def scout_file(args, target):
    from holophyte.scout.filing import file_action
    body = scout_file_body(args)
    if not target:
        args.leaf.error("holo scout file needs its project: -p NAME|PATH")
    code, reply = file_action(located(target), body)
    if code == 400:
        args.leaf.error(reply["error"])
    if code == 200 and reply["ok"]:
        args.answered = {key: reply[key]
                         for key in ("detail", "ticket", "problems")}
        for line in [reply["detail"], *reply["problems"]]:
            print(PREFIX + line)
        return 0
    said = reply.get("problems") or [reply.get("detail") or reply["error"]]
    for line in said[:-1]:
        print(PREFIX + line)
    return PREFIX + said[-1]


def scout_stop_body(args):
    values, note = arguments(args, args.command)
    task = counted(last(args, "task"))
    if task is None and (note is None or not note.strip()):
        args.leaf.error("holo scout stop's note must say why (non-blank text)")
    body = {"scout": counted(values[0]), "task": task, "note": note,
            "author": last(args, "author")}
    return {key: value for key, value in body.items() if value is not None}


def scout_stop(args, target):
    from holophyte.scout.stop import stop
    return scout_action(args, target, scout_stop_body(args), stop,
                        "holo scout stop")


def scout_message_body(args):
    values, note = arguments(args, args.command)
    mode = args.command.words[1]
    if note is None or not note.strip():
        args.leaf.error(f"holo scout {mode} needs the {mode}'s text"
                        " (non-blank)")
    body = {"scout": counted(values[0]), "mode": mode, "text": note,
            "answers": counted(last(args, "answers")),
            "author": last(args, "author")}
    return {key: value for key, value in body.items() if value is not None}


def scout_message(args, target):
    from holophyte.scout.thread_action import message_action
    return scout_action(args, target, scout_message_body(args),
                        lambda project, body, _: message_action(project, body),
                        f"holo scout {args.command.words[1]}")


def queue_body(args):
    values, note = arguments(args, args.command)
    number = parse_run(values[0])
    if number is None:
        args.leaf.error(f"PR must be a pull request number, not {values[0]!r}")
    body = {"pr": number, "note": note, "author": last(args, "author")}
    return {key: value for key, value in body.items() if value is not None}


def queue(args, target):
    from holophyte.serve.serve_queue_actions import QUEUE_ACTIONS
    action = QUEUE_ACTIONS[f"queue-{args.command.words[1]}"]

    def answered(project, body, _):
        code, reply = action(project, body)
        args.recorded = reply.get("recorded")
        return code, reply
    return scout_action(args, target, queue_body(args), answered,
                        f"holo {' '.join(args.command.words)}")


def finding_address_body(args):
    values, note = arguments(args, args.command)
    follow_up_id = parse_run(values[0])
    if follow_up_id is None:
        args.leaf.error(
            f"ID must be a positive follow-up id, not {values[0]!r}")
    by = last(args, "by")
    if by is None or not by.strip():
        args.leaf.error("holo finding address needs --by REF")
    body = {"id": follow_up_id, "by": by.strip(), "note": note}
    return {key: value for key, value in body.items() if value is not None}


def _finding_action(args, target, body, action, name):
    if not target:
        args.leaf.error(f"{name} needs its project: -p NAME|PATH")
    code, reply = action(
        unadopted(target), body, prepare=lambda: located(target))
    if code == 400:
        args.leaf.error(reply["error"])
    if code != 200 or not reply.get("ok"):
        return PREFIX + (reply.get("detail") or reply.get("error", ""))
    print(PREFIX + reply["detail"])
    return 0


def finding_address(args, target):
    from holophyte.serve.serve_findings import address_finding_action
    return _finding_action(args, target, finding_address_body(args),
                           address_finding_action, "holo finding address")


def finding_link_body(args):
    values, note = arguments(args, args.command)
    follow_up_id = parse_run(values[0])
    if follow_up_id is None:
        args.leaf.error(
            f"ID must be a positive follow-up id, not {values[0]!r}")
    key = values[1].strip()
    if not key:
        args.leaf.error("KEY must name an open ticket of this project")
    body = {"id": follow_up_id, "key": key, "note": note}
    return {k: value for k, value in body.items() if value is not None}


def finding_link(args, target):
    from holophyte.serve.serve_findings import link_finding_action
    return _finding_action(args, target, finding_link_body(args),
                           link_finding_action, "holo finding link")


def finding_unlink_body(args):
    values, _ = arguments(args, args.command)
    follow_up_id = parse_run(values[0])
    if follow_up_id is None:
        args.leaf.error(
            f"ID must be a positive follow-up id, not {values[0]!r}")
    return {"id": follow_up_id}


def finding_unlink(args, target):
    from holophyte.serve.serve_findings import unlink_finding_action
    return _finding_action(args, target, finding_unlink_body(args),
                           unlink_finding_action, "holo finding unlink")


def unadopted(target):
    from holophyte.config.checks import check_config
    project = Project.locate(target[0], adopt=False)
    layouts = legacy_state_layouts(target[0])
    stores = [source for _, moves in layouts for source, name in moves
              if name == "store.db"]
    if len(stores) > 1 or (stores and project.store_path.exists()):
        Project.locate(target[0])
    if not project.store_path.exists() and len(layouts) == 1:
        by_name = {name: source for source, name in layouts[0][1]}
        project = dataclasses.replace(
            project,
            store_path=by_name.get("store.db", project.store_path),
            config_path=by_name.get("config.toml", project.config_path),
            _config=None)
    project.config()
    check_config(project)
    return project


def located(target):
    from holophyte.config.checks import check_config
    project = Project.locate(target[0])
    project.config()
    check_config(project)
    return project


def parse_run(value):
    if not (value.isascii() and value.isdigit() and len(value) <= RUN_DIGITS):
        return None
    run_id = int(value)
    return run_id if 0 < run_id < 2**63 else None


def store_path(target):
    if not target:
        return None
    path = Project.locate(target[0], adopt=False).store_path
    return path if path.exists() else None


def newest_intervention(target):
    if not target:
        return 0
    paths = [Project.locate(target[0], adopt=False).store_path]
    paths += [source for _, moves in legacy_state_layouts(target[0])
              for source, name in moves if name == "store.db"]
    return max((newest_in(path) for path in paths if path.exists()), default=0)


def newest_in(path):
    conn = open_readonly(path)
    try:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table'"
                        " AND name = 'interventions'").fetchone() is None:
            return 0
        return conn.execute("SELECT COALESCE(MAX(id), 0)"
                            " FROM interventions").fetchone()[0]
    finally:
        conn.close()


def named(args):
    value = getattr(args, "arg0", None)
    first = args.command.takes[:1]
    if first == ("RUN",):
        return None, None if value is None else parse_run(value)
    if first == ("KEY",):
        return value, None
    update = getattr(args, "update", None)
    return (update[-1] if update else None), None


def result_row(args, target, before, code):
    if hasattr(args, "recorded"):
        return intervention_row(target, args.recorded)
    return recorded_row(args, target, before) if code == 0 else (None, None)


def intervention_row(target, recorded):
    path = store_path(target)
    if recorded is None or path is None:
        return None, None
    conn = open_readonly(path)
    try:
        return conn.execute("SELECT id, runId FROM interventions WHERE id = ?",
                            (recorded,)).fetchone() or (None, None)
    finally:
        conn.close()


def recorded_row(args, target, before):
    path = store_path(target)
    if before is None or path is None or not args.command.records:
        return None, None
    ticket, run = named(args)
    actions = args.command.records
    on_run = " OR r.projectId = ?" if ticket is None and run is None else ""
    conn = open_readonly(path)
    try:
        project = project_of(conn, Project.locate(target[0], adopt=False))
        row = conn.execute(
            "SELECT i.id, i.runId FROM interventions i"
            " LEFT JOIN runs r ON r.id = i.runId"
            " LEFT JOIN tickets t ON t.id = r.ticketId"
            f" WHERE i.id > ? AND i.action IN ({','.join('?' * len(actions))})"
            " AND (t.linearIdentifier = ? OR i.runId = ?"
            f" OR (i.runId IS NULL AND i.projectId = ?){on_run})"
            " ORDER BY i.id DESC LIMIT 1",
            (before, *actions, ticket, run, project,
             *[project] * bool(on_run))).fetchone()
    finally:
        conn.close()
    return row or (None, None)


def build_result(args, code, lines, row):
    recorded, recorded_run = row
    ticket, run = named(args)
    result = {"action": " ".join(args.command.words), "ok": code == 0,
              "detail": "\n".join(lines), "recorded": recorded}
    if ticket is not None:
        result["ticket"] = ticket
    if run is not None or recorded_run is not None:
        result["run"] = recorded_run if run is None else run
    return {**result, **getattr(args, "answered", {})}


def human_text(result, lines, colour=False):
    problems = (result.get("problems") or []) if result["ok"] else []
    head = lines[:len(lines) - len(problems)] if problems else lines
    return "\n".join([human_line(result, head, colour), *problems])


def human_line(result, lines, colour=False):
    if not result["ok"]:
        return symbol("✗", colour) + " " + " · ".join(lines)
    parts = lines or [result["action"]]
    if result["recorded"] is not None:
        parts = [*parts, f"intervention {result['recorded']} recorded"]
    return symbol("✓", colour) + " " + " · ".join(parts)
