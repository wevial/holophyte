from __future__ import annotations

import collections
import hmac
import json
import os
import re
import signal
import socket
import stat
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import time
from urllib.parse import parse_qs, unquote, urlsplit

import store.read
from holophyte.config.config_tables import split_address
from holophyte.config.serve_settings import console_config, serve_config
from holophyte.holo.report_page import DEFAULT_SINCE, FORMS, report, window_ms
from holophyte.host.supervisor import factory_revision
from holophyte.loop.reexec import reexec_self
from holophyte.redact import project_scope
from holophyte.scout.filing import SCOUT_ITEM_ACTIONS
from holophyte.scout.launch import SCOUT_ACTION, launch
from holophyte.scout.stop import SCOUT_STOP_ACTION, stop
from holophyte.scout.thread_action import SCOUT_MESSAGE_ACTION, message_action
from holophyte.scout.views import (
    SCOUT_PATH,
    SCOUT_ROUTES_PATH,
    SCOUTS_PATH,
    scout_detail,
    scout_routes,
    scouts,
)
from holophyte.serve.serve_actions import (
    ACTIONS,
    ACTIONS_PREFIX,
    MAX_BODY,
    REQUEUE_ACTION,
    action_failure,
    mark_ready_action,
    parse_action_body,
    requeue_action,
    send_back_action,
    steer_action,
    unit_action,
)
from holophyte.serve.serve_ask import (
    ASK_ACTION,
    RUN_ASKS_PATH,
    ask_action,
    run_asks,
)
from holophyte.serve.serve_config import (
    CONFIG_PATH,
    PATH_MATCHES_PATH,
    TRACKED_TREE_PATH,
    config_path_matches,
    config_tracked_tree,
    read_config,
    require_tomlkit,
    write_config,
)
from holophyte.serve.serve_findings import FINDING_ACTIONS, findings
from holophyte.serve.serve_harnesses import HARNESSES_PATH, harnesses
from holophyte.serve.serve_history import flow, history
from holophyte.serve.serve_levers import LEVERS, holds
from holophyte.serve.serve_merge import (
    MERGE_ACTION,
    RUN_MERGE_PATH,
    merge_action,
    run_merge,
)
from holophyte.serve.serve_merge_queue import MERGE_QUEUE_PATH, merge_queue
from holophyte.serve.serve_pipeline import (
    PIPELINE_PATH,
    PROMPT_PATH,
    pipeline,
    pipeline_prompt,
)
from holophyte.serve.serve_queue_actions import QUEUE_ACTIONS
from holophyte.serve.serve_revert import REVERT_ACTION, revert_action
from holophyte.serve.serve_runs import (
    RUN_FILES_PATH,
    RUN_LEDGER_PATH,
    RUN_PATH,
    RUN_STAGES_PATH,
    RUN_TRANSCRIPT_PATH,
    RUN_TURNS_PATH,
    ledger,
    no_store,
    run_detail,
    run_files,
    run_ledger,
    run_stages,
    run_transcript,
    run_turns,
    runs,
    shipped,
)
from holophyte.serve.serve_stories import STORY_PATH, story_detail
from holophyte.serve.serve_watch import (
    CODE_CHECK_SEC,
    DRAIN_SEC,
    CodeWatch,
    InFlight,
    Moved,
    adopted_socket,
)
from holophyte.serve.views import (  # noqa: F401
    BOARD_STATES,
    attention,
    board,
    parked_item,
    search,
    status,
    supervisor_view,
    ticket_detail,
    ticket_search,
)
from store.operate import acting_as, author_actor

ADDRESS_SHAPE = "PORT|HOST:PORT"
LOOPBACK = "127.0.0.1"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "127.1"})
TOKEN_KEY = "[serve] token_file"
MACHINE_TOKEN_KEY = "[serve] machine_token_file"
TOKEN_FORBIDDEN_MODE = stat.S_IRWXG | stat.S_IRWXO
# `/peers` and the console's files carry no store data.
OPEN_PATHS = frozenset({"/peers"})
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM)
EXEC = os.execv
CONSOLE_DIR = Path(__file__).resolve().parents[2] / "console" / "dist"
CONTENT_TYPES = {".html": "text/html; charset=utf-8",
                 ".js": "text/javascript",
                 ".css": "text/css",
                 ".svg": "image/svg+xml",
                 ".woff2": "font/woff2",
                 ".png": "image/png",
                 ".json": "application/json",
                 ".webmanifest": "application/manifest+json",
                 ".map": "application/json"}
OCTET_STREAM = "application/octet-stream"
TICKET_PATH = re.compile(r"^/tickets/([^/]+)$")
JSON_PATHS = frozenset({"/status", "/runs", "/shipped", "/ledger", "/history", "/holds",
                        "/flow", "/attention", "/board", "/report", "/findings",
                        "/tickets", "/search", SCOUTS_PATH, MERGE_QUEUE_PATH,
                        PIPELINE_PATH, HARNESSES_PATH})
CONFIG_READS = frozenset({CONFIG_PATH, PATH_MATCHES_PATH, TRACKED_TREE_PATH})
# A None `token` or `action_token` is open; a None `prefix` is a project daemon.
Scope = collections.namedtuple(
    "Scope", ("project", "token", "action_token", "actions", "config_edit",
              "unit_name", "prefix", "beat_stale_ms", "machine_token"),
    defaults=(None,))


def parse_address(text):
    """A bare port binds loopback: there the bind is the only boundary."""
    text = str(text)
    if text.isdecimal():
        return LOOPBACK, int(text)
    try:
        return split_address(text)
    except ValueError:
        raise ValueError(f"--serve takes {ADDRESS_SHAPE} (a non-negative"
                         f" integer port, loopback when no host is given),"
                         f" got {text!r}") from None


def is_loopback(host):
    """A name is judged as typed, never resolved."""
    if host in LOOPBACK_HOSTS:
        return True
    try:
        packed = socket.inet_pton(socket.AF_INET, host)
    except OSError:
        return False
    return packed[0] == 127


def load_token(path, key=TOKEN_KEY):
    path = Path(path)
    try:
        info = path.stat()
    except OSError as error:
        raise SystemExit(f"[holo2] {key}: {path}: {error.strerror}")
    if not stat.S_ISREG(info.st_mode):
        raise SystemExit(f"[holo2] {key}: {path} is not a regular file")
    if info.st_mode & TOKEN_FORBIDDEN_MODE:
        raise SystemExit(
            f"[holo2] {key}: {path} is mode {stat.S_IMODE(info.st_mode):04o};"
            " it must not be group- or world-readable (chmod 600)")
    token = path.read_text().strip()
    if not token:
        raise SystemExit(f"[holo2] {key}: {path} is empty")
    return token


def load_tokens(knobs):
    tokens = (load_token(knobs.token_file),)
    if knobs.machine_token_file is not None:
        tokens += (load_token(knobs.machine_token_file, MACHINE_TOKEN_KEY),)
    return tokens


def resolve_token(project, host):
    if is_loopback(host):
        return None
    knobs = serve_config(project)
    if knobs.token_file is None:
        raise SystemExit(
            f"[holo2] {project.config_path}: --serve {host} binds beyond"
            f" loopback, which needs {TOKEN_KEY} = \"PATH\" naming a"
            " file whose contents every request presents as"
            " `Authorization: Bearer ...`")
    return load_tokens(knobs)


def resolve_action_token(project, knobs, token):
    on = [key for key, flag in (("actions", knobs.actions),
                                ("config_edit", knobs.config_edit)) if flag]
    if not on:
        return None
    if token is not None:
        return token
    if knobs.token_file is None:
        raise SystemExit(
            f"[holo2] {project.config_path}: [serve] {' and '.join(on)} = true"
            f" needs {TOKEN_KEY} = \"PATH\" on every bind, loopback"
            " included: the routes it opens answer only to"
            " `Authorization: Bearer ...`")
    return load_tokens(knobs)


def authorized(header, tokens):
    scheme, _, value = (header or "").partition(" ")
    if scheme != "Bearer":
        return False
    presented = value.strip().encode()
    # Every token is compared, so the time taken names none of them.
    matches = [hmac.compare_digest(presented, token.encode())
               for token in tokens]
    return any(matches)


MOVED_PAGES = {"/next.html": "/", "/classic.html": "/"}


def static_file(console_dir, path):
    if not console_dir.is_dir():
        return 404, {"error": "not found", "path": path,
                     "detail": "the console is not built: "
                               f"{console_dir} does not exist"}
    relative = unquote(path).lstrip("/") or "index.html"
    root = console_dir.resolve()
    try:
        file = (root / relative).resolve()
    except OSError:
        file = None
    if file is None or not file.is_relative_to(root) or not file.is_file():
        return 404, {"error": "not found", "path": path}
    return file.read_bytes(), CONTENT_TYPES.get(file.suffix, OCTET_STREAM)


# Tried in this order, after the fixed paths.
SHAPED_ROUTES = (
    (RUN_PATH, run_detail),
    (RUN_FILES_PATH, run_files),
    (RUN_TURNS_PATH, run_turns),
    (RUN_TRANSCRIPT_PATH, run_transcript),
    (RUN_LEDGER_PATH, run_ledger),
    (RUN_STAGES_PATH, run_stages),
    (RUN_MERGE_PATH, run_merge),
    (RUN_ASKS_PATH, run_asks),
    (TICKET_PATH, ticket_detail),
    (STORY_PATH, story_detail),
    (SCOUT_ROUTES_PATH, scout_routes),
    (SCOUT_PATH, scout_detail),
    (PROMPT_PATH, pipeline_prompt),
)


def window_report(project, query):
    since = parse_qs(query, keep_blank_values=True).get("since",
                                                        [DEFAULT_SINCE])[-1]
    try:
        window_ms(since)
    except ValueError:
        return 400, {"error": f"since takes {FORMS}, not {since!r}"}
    if not project.store_path.exists():
        return 503, no_store(project)
    conn = store.read.open_readonly(project.store_path)
    try:
        return 200, report(conn, project, since, int(time() * 1000))
    finally:
        conn.close()


QUERY_ROUTES = {"/runs": runs, "/shipped": shipped, "/ledger": ledger,
                "/history": history, "/holds": holds, "/report": window_report,
                "/flow": flow,
                "/findings": findings, "/tickets": ticket_search,
                "/search": search,
                SCOUTS_PATH: scouts, MERGE_QUEUE_PATH: merge_queue,
                PIPELINE_PATH: pipeline, HARNESSES_PATH: harnesses}


def shaped_route(path):
    for shape, handler in SHAPED_ROUTES:
        match = shape.match(path)
        if match is not None:
            return handler, match.group(1)
    return None


def is_json_route(path):
    return (path in JSON_PATHS or path in CONFIG_READS
            or path.startswith(ACTIONS_PREFIX)
            or shaped_route(path) is not None)


class StatusHandler(BaseHTTPRequestHandler):
    def handle_one_request(self):
        self.counted = False
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
            print(f"[holo2] client disconnected: {getattr(self, 'path', '?')!r}",
                  file=sys.stderr)
        finally:
            if self.counted:
                self.server.done()

    def parse_request(self):
        if not super().parse_request():
            return False
        # Once draining, a request is refused rather than cut off by the exec.
        self.counted = self.server.begin()
        if not self.counted:
            self.close_connection = True
            self.answer(503, {"error": "daemon restarting"})
        return self.counted

    def do_GET(self):
        parts = urlsplit(self.path)
        with project_scope(self.server.scope.project.config_path):
            self.get(self.server.scope, parts.path, parts.query)

    def get(self, scope, path, query):
        token = (scope.action_token if path in CONFIG_READS
                 and scope.config_edit else scope.token)
        if token is not None and not self.open_route(path) \
                and not authorized(self.headers.get("Authorization"), token):
            return self.answer(401, {})
        self.dispatch(scope, path, query)

    def dispatch(self, scope, path, query):
        project = scope.project
        beat = ({} if scope.beat_stale_ms is None
                else {"beat_stale_ms": scope.beat_stale_ms})
        if path == "/status":
            code, body = status(project, started_ms=self.server.started_ms,
                                **beat)
            if scope.prefix is not None and code == 200:
                body.update(actions=scope.actions,
                            config_edit=scope.config_edit)
        elif path in QUERY_ROUTES:
            code, body = QUERY_ROUTES[path](project, query)
        elif path == "/attention":
            code, body = attention(project, **beat)
        elif path == "/board":
            # Only a host daemon serves the Board's write routes.
            code, body = board(project, editable=scope.prefix is not None
                               and scope.actions)
        elif path == "/peers":
            code, body = 200, {"self": self.server.self_address,
                               "peers": list(self.server.peers)}
        elif path in CONFIG_READS and not scope.config_edit:
            code, body = 404, {"error": "not found", "path": path}
        elif path == CONFIG_PATH:
            code, body = read_config(project)
        elif path == PATH_MATCHES_PATH:
            code, body = config_path_matches(project, query)
        elif path == TRACKED_TREE_PATH:
            code, body = config_tracked_tree(project)
        elif (shaped := shaped_route(path)) is not None:
            handler, segment = shaped
            code, body = handler(project, segment)
        else:
            return self.answer_static(path, query)
        self.answer(code, body)

    def answer_static(self, path, query):
        if path in MOVED_PAGES:
            target = MOVED_PAGES[path] + (f"?{query}" if query else "")
            return self.answer_bytes(b"", "text/plain", code=301,
                                     extra=[("Location", target)])
        found = static_file(self.server.console_dir, path)
        if isinstance(found[0], bytes):
            return self.answer_bytes(*found)
        self.answer(*found)

    def do_POST(self):
        with project_scope(self.server.scope.project.config_path):
            self.post(self.server.scope, urlsplit(self.path).path)

    def post(self, scope, path):
        if not path.startswith(ACTIONS_PREFIX):
            return self.refuse()
        token = scope.action_token if scope.actions else scope.token
        if token is not None and not authorized(
                self.headers.get("Authorization"), token):
            return self.answer(401, {})
        action = path[len(ACTIONS_PREFIX):]
        if not scope.actions or action not in self.server.action_names:
            return self.answer(404, {"error": "not found", "path": path})
        try:
            body = self.read_body()
        except ValueError as bad:
            return self.answer(400, {"error": str(bad)})
        with acting_as(self.actor(scope, body)):
            self.answer(*self.act(scope, action, body))

    def actor(self, scope, body):
        machine = scope.machine_token
        if machine is not None and authorized(
                self.headers.get("Authorization"), machine):
            return author_actor(body.get("author")) or "operator"
        return "maintainer"

    def act(self, scope, action, body):
        try:
            code, reply = self.run_action(scope, action, body)
            if code != 200:
                return code, reply
            return code, {"action": action, "recorded": None, **reply}
        except (Exception, SystemExit) as failure:
            return self.act_failed(scope, action, failure)

    def run_action(self, scope, action, body):
        project = scope.project
        if action == "send-back":
            return send_back_action(
                project, body.get("run"), body.get("note"),
                body.get("author", "maintainer"))
        if action == "steer":
            return steer_action(project, body)
        if action == REVERT_ACTION:
            return revert_action(project, body)
        if action == "mark-ready":
            return mark_ready_action(project, body)
        if action == REQUEUE_ACTION:
            return requeue_action(project, body)
        if action == MERGE_ACTION:
            return merge_action(project, body)
        if action == ASK_ACTION:
            return ask_action(project, body)
        if action == SCOUT_ACTION:
            return launch(project, body)
        if action == SCOUT_STOP_ACTION:
            return stop(project, body)
        if action == SCOUT_MESSAGE_ACTION:
            return message_action(project, body)
        handler = (LEVERS.get(action) or QUEUE_ACTIONS.get(action)
                   or SCOUT_ITEM_ACTIONS.get(action)
                   or FINDING_ACTIONS.get(action))
        if handler is not None:
            return handler(project, body)
        return unit_action(project, action, scope.unit_name)

    def act_failed(self, scope, action, failure):
        return action_failure(scope.project, action, failure)

    def do_PUT(self):
        with project_scope(self.server.scope.project.config_path):
            self.put(self.server.scope, urlsplit(self.path).path)

    def put(self, scope, path):
        if path != CONFIG_PATH:
            return self.refuse()
        token = scope.action_token if scope.config_edit else scope.token
        if token is not None and not authorized(
                self.headers.get("Authorization"), token):
            return self.answer(401, {})
        if not scope.config_edit:
            return self.answer(404, {"error": "not found", "path": path})
        try:
            body = self.read_body()
        except ValueError as bad:
            return self.answer(400, {"ok": False, "error": str(bad)})
        with acting_as(self.actor(scope, {})):
            self.answer(*self.edit_config(scope, body))

    def edit_config(self, scope, body):
        return write_config(scope.project, body, if_match=self.headers.get("If-Match"))

    def read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 <= length <= MAX_BODY:
            raise ValueError(f"body must be under {MAX_BODY} bytes")
        return parse_action_body(self.rfile.read(length))

    def open_route(self, path):
        if path in OPEN_PATHS:
            return True
        return not is_json_route(path)

    def refuse(self):
        self.answer(405, {"error": "method not allowed",
                          "method": self.command,
                          "path": self.path.split("?")[0]},
                    allow="GET")

    def do_OPTIONS(self):
        """Open: a preflight reads and discloses nothing, the request is gated."""
        self.answer_bytes(b"", "application/json", code=204, extra=[
            ("Access-Control-Allow-Methods", "GET, POST, PUT"),
            ("Access-Control-Allow-Headers",
             "authorization, accept, content-type, if-match"),
            ("Access-Control-Max-Age", "600"),
        ])

    def __getattr__(self, name):
        """Any other method is 405 JSON, not the base class's 501 HTML."""
        if name.startswith("do_"):
            return self.refuse
        raise AttributeError(name)

    def answer(self, code, body, allow=None):
        self.answer_bytes(json.dumps(body).encode(), "application/json",
                          code=code, allow=allow)

    def answer_bytes(self, payload, content_type, code=200, allow=None,
                     extra=()):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        # So a page served by one daemon can read another's.
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(payload)))
        if allow is not None:
            self.send_header("Allow", allow)
        for name, value in extra:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format, *args):
        pass


class StatusServer(InFlight, ThreadingHTTPServer):
    daemon_threads = True
    code_check = None
    restart_reason = None
    action_names = ACTIONS

    def __init__(self, project, address, console_dir=CONSOLE_DIR, token=None,
                 sock=None):
        self.project = project
        self.console_dir = Path(console_dir)
        self.peers = console_config(project).daemons
        knobs = serve_config(project)
        # Resolved at bind: actions without a key fail here, never serve open.
        action_token = resolve_action_token(project, knobs, token)
        _serve_token, *machine_token = action_token or (None,)
        self.scope = Scope(project, token, action_token, knobs.actions,
                           knobs.config_edit, knobs.name, None, None,
                           tuple(machine_token) or None)
        self.started_ms = int(time() * 1000)
        self.listen(address, StatusHandler, sock)

    def listen(self, address, handler, sock):
        if sock is None:
            super().__init__(address, handler)
        else:
            super().__init__(sock.getsockname()[:2], handler,
                             bind_and_activate=False)
            self.socket.close()
            self.socket = sock
        host, port = self.server_address[:2]
        self.self_address = f"{host}:{port}"

    def service_actions(self):
        if self.restart_reason is not None:
            raise Moved(self.restart_reason)
        if self.code_check is not None:
            self.code_check()

    def request_restart(self):
        with self.settled:
            self.restart_reason = "restart requested over HTTP"
            self.draining = True


def make_server(project, host, port, console_dir=CONSOLE_DIR, token=None,
                sock=None):
    return StatusServer(project, (host, port), console_dir, token, sock)


class _Stopped(BaseException):
    pass


def listen_address(address, sock, out, source="--serve"):
    if sock is None:
        return parse_address(address)
    bound = sock.getsockname()[:2]
    if address and parse_address(address) != bound:
        print(f"[holo2] {source} {address} is ignored: serving on"
              f" {bound[0]}:{bound[1]}, the socket the service manager"
              " handed over", file=out)
    return bound


def serve(project, address, out=None, interval=CODE_CHECK_SEC):
    out = out or sys.stdout
    require_tomlkit()
    sock = adopted_socket()
    host, port = listen_address(address, sock, out)
    token = resolve_token(project, host)
    server = make_server(project, host, port, token=token, sock=sock)
    guard = "open" if token is None else "behind a bearer token"
    opened = [name for name, on in (("actions", server.scope.actions),
                                    ("config edit", server.scope.config_edit))
              if on]
    mode = f"with {' and '.join(opened)}" if opened else "read-only"
    return run(server, f"{mode} for {project.path}, {guard}", out, interval,
               adopted=sock is not None)


def run(server, description, out, interval, adopted=False, watch=None):
    if watch is None:
        watch = CodeWatch(interval, out, factory_revision)
    server.code_check = watch

    # Raise, not `shutdown()`: that waits on the thread the signal interrupted.
    def on_signal(signum, _frame):
        raise _Stopped(signum)

    previous = {signum: signal.signal(signum, on_signal)
                for signum in STOP_SIGNALS}
    try:
        bound_host, bound_port = server.server_address[:2]
        print(f"[holo2] serving {bound_host}:{bound_port} {description}",
              file=out)
        try:
            server.serve_forever(poll_interval=min(0.5, interval))
        except _Stopped:
            print("[holo2] serve stopping on signal", file=out)
        except Moved:
            pass
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
        server.server_close()
    if watch.moved_to is None and server.restart_reason is None:
        return 0
    if not server.drain(DRAIN_SEC):
        print(f"[holo2] requests still in flight after {DRAIN_SEC}s;"
              " leaving them", file=out)
    reason = server.restart_reason or (
        f"factory code moved from {watch.started_from} to {watch.moved_to}")
    if adopted:
        print(f"[holo2] {reason}; serve exiting for the service manager to"
              " start the new code", file=out, flush=True)
        return 0
    reexec_self(f"{reason}; serve re-executing", EXEC, out)
    return 0
