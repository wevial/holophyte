"""The main watch in act mode: the host sweep leases a firing and starts a
real `factory.py --automation-firing` worker, whose GitHub calls go through
the factory's `gh api` path to a `gh` on PATH that logs each method and path.

Run: python3 -m unittest discover -s tests -p 'test_automation_act.py' -v
"""
import base64
import contextlib
import hashlib
import http.client
import json
import os
import re
import secrets
import signal
import socket
import ssl
import stat
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from unittest.mock import patch

import holophyte.automation.step as step
import store.automations
from holophyte.config.project import Project
from holophyte.host.registry import HOST_FILE
from holophyte.isolation import launcher
from holophyte.loop.gates import InfraFailure
from holophyte.pr import github
from tests.host_fixture import git
from tests.main_watch_fixture import job, sweep_pass
from tests.test_automation_switches import SwitchFixture
from tests.test_sweep_host import MINUTE, T0

S = "5e1f0c2a9b7d4e3f8a6c1b0d2e4f6a8c0b1d3e5f"
RERUN_PATH = "repos/o/alpha/actions/runs/7/rerun-failed-jobs"
FACTORY = os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "factory.py")

GH = """#!PYTHON
import json, os, sys
from pathlib import Path
home = Path(os.environ["ACT_GH_DIR"])
args = sys.argv[1:]
method = args[args.index("--method") + 1] if "--method" in args else "GET"
path, name = args[-1].split("?")[0], Path.cwd().name
with open(home / "calls.log", "a") as log:
    log.write(f"{name} {method} {path}\\n")
answers = home / f"{name}.json"
table = json.loads(answers.read_text()) if answers.exists() else {}
for written, text in table.get(f"WRITE BEFORE {method} {path}", {}).items():
    Path(written).write_text(text)
exec(table.get(f"EXEC BEFORE {method} {path}", ""))
found = table.get(f"{method} {path}")
if found is None:
    sys.exit(print("gh: Not Found (HTTP 404)", file=sys.stderr) or 1)
print(json.dumps(found))
"""


class ActGitHub:
    """Answers `METHOD PATH` per checkout directory; logs `DIRECTORY METHOD PATH`.
    `WRITE BEFORE METHOD PATH` maps files to the text written as that call
    arrives, and `EXEC BEFORE METHOD PATH` is Python run then: a change made
    while the call is in flight."""

    def __init__(self, case, directory):
        self.dir = directory
        self.dir.mkdir()
        script = self.dir / "gh"
        script.write_text(GH.replace("PYTHON", sys.executable))
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
        environ = patch.dict(os.environ, {
            "ACT_GH_DIR": str(self.dir),
            "PATH": f"{self.dir}{os.pathsep}{os.environ['PATH']}"})
        environ.start()
        case.addCleanup(environ.stop)

    def red(self, path, repo, run=7, attempt=1):
        base = f"repos/{repo}"
        answers = {
            f"GET {base}/commits/main": {"sha": S},
            f"GET {base}/commits/{S}/check-runs": {"total_count": 2,
                                                   "check_runs": [
                job("unit", "failure", 11, run),
                job("docs", "success", 12, run)]},
            f"GET {base}/rules/branches/main": [{
                "type": "required_status_checks", "parameters": {
                    "required_status_checks": [{"context": "unit"}]}}],
            f"GET {base}/branches/main": {"name": "main"},
            f"GET {base}/actions/runs/{run}": {"id": run,
                                               "run_attempt": attempt},
            f"POST {base}/actions/runs/{run}/rerun-failed-jobs": {},
        }
        (self.dir / f"{path.name}.json").write_text(json.dumps(answers))

    def calls(self, path, method=None):
        log = self.dir / "calls.log"
        lines = log.read_text().splitlines() if log.exists() else []
        return [line.split(" ", 1)[1] for line in lines
                if line.split(" ")[0] == path.name
                and (method is None or line.split(" ")[1] == method)]

    def answer(self, path, key, value):
        answers = self.dir / f"{path.name}.json"
        table = json.loads(answers.read_text())
        if value is None:
            table.pop(key)
        else:
            table[key] = value
        answers.write_text(json.dumps(table))

    def writes(self, path):
        return [call for call in self.calls(path)
                if not call.startswith("GET ")]


class ActFixture(SwitchFixture):
    def setUp(self):
        super().setUp()
        self.act_github = ActGitHub(self, self.root / "act-gh")
        self.repos = {name: f"o/{name}" for name in self.NAMES}

    def origin(self, name, repo):
        self.repos[name] = repo
        git(self.paths[name], "remote", "set-url", "origin",
            f"https://github.com/{repo}.git")

    def act(self, name, revision=1, run=7, attempt=1):
        config = Project.locate(self.paths[name], adopt=False).config_path
        with config.open("a") as handle:
            handle.write('\n[automations.main_watch]\nmode = "act"\n'
                         f"revision = {revision}\n")
        self.act_github.red(self.paths[name], self.repos[name], run, attempt)

    def rerun_posts(self, name, run=7):
        return [call for call in self.act_github.calls(self.paths[name],
                                                       "POST")
                if call.endswith(f"/actions/runs/{run}/rerun-failed-jobs")]

    def sweep(self, spawn):
        """One pass at the wall clock, its workers started through `spawn`."""
        with patch.object(step, "SPAWN", spawn), \
                patch.object(step, "systemd_runner", lambda: None):
            return sweep_pass(int(time.time() * 1000))

    def recorded_pass(self):
        """One pass whose `SPAWN` records each worker's argv and starts none."""
        argvs = []

        def spawn(argv, **_kwargs):
            argvs.append(argv)
            return SimpleNamespace(pid=0)
        self.sweep(spawn)
        return argvs

    def started_pass(self):
        """One pass that really starts its workers; it waits for them to end."""
        children = []

        def spawn(argv, **kwargs):
            children.append(subprocess.Popen(argv, **kwargs))
            return children[-1]
        self.sweep(spawn)
        return [child.wait(timeout=120) for child in children]

    def worker(self, name, firing_id):
        return subprocess.run(
            [sys.executable, FACTORY, "--automation-firing", str(firing_id),
             str(self.paths[name])], capture_output=True, text=True,
            timeout=120)

    def only(self, name):
        [firing] = self.firings(name)
        return firing

    def leased(self, action, revision=1):
        conn = self.conn("alpha")
        project = conn.execute("SELECT id FROM projects").fetchone()[0]
        now = int(time.time() * 1000)
        return store.automations.reserve_firing(
            conn, project, "main_watch", revision, "main", f"{action} cause",
            mode="act", reason="r", detail={
                "action": action, "sha": S, "workflow_run_id": 7,
                "run_attempt": 1}, now=now, lease_until=now + 60_000)


class ActTests(ActFixture):
    def test_an_act_firing_reruns_main_once(self):
        self.act("alpha")

        self.assertEqual(self.started_pass(), [0])

        self.assertEqual(self.rerun_posts("alpha"),
                         ["POST repos/o/alpha/actions/runs/7/rerun-failed-jobs"])
        firing = self.only("alpha")
        self.assertEqual((firing.mode, firing.state), ("act", "confirmed"))
        self.assertEqual(firing.detail["rerun_attempt"], 2)

        self.assertEqual(self.recorded_pass(), [])
        self.assertEqual(self.recorded_pass(), [])

        self.assertEqual(self.firings("alpha"), [firing])
        self.assertEqual(len(self.rerun_posts("alpha")), 1)

    def test_the_sweep_spawns_and_one_worker_takes_the_firing(self):
        self.act("alpha")

        [argv] = self.recorded_pass()

        firing = self.only("alpha")
        self.assertEqual(firing.state, "leased")
        self.assertIsNotNone(firing.leaseUntil)
        self.assertIsNone(firing.workerPid)
        flag = argv.index("--automation-firing")
        self.assertEqual(argv[flag + 1], str(firing.id))
        workers = [subprocess.Popen(argv, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
                   for _ in range(2)]
        self.assertEqual([child.wait(timeout=120) for child in workers],
                         [0, 0])
        self.assertEqual(len(self.rerun_posts("alpha")), 1)
        self.assertEqual(self.only("alpha").state, "confirmed")

    def test_an_unapproved_revision_stays_in_dry_run(self):
        self.act("alpha", revision=0)

        self.assertEqual(self.recorded_pass(), [])

        firing = self.only("alpha")
        self.assertEqual((firing.state, firing.mode), ("proposed", "dry_run"))
        self.assertIn("rule revision 1 is not approved ([automations.main_watch]"
                      " revision = 0)", firing.reason)
        self.assertEqual(self.act_github.writes(self.paths["alpha"]), [])

    def test_a_stop_after_the_lease_cancels_the_dispatch(self):
        for name in self.NAMES:
            self.act(name)
        self.assertEqual(len(self.recorded_pass()), 2)

        self.assertEqual(self.holo("automations", "off", "stop")[0], 0)
        alpha = self.worker("alpha", self.only("alpha").id)
        self.assertEqual(self.holo("automations", "on", "go")[0], 0)
        self.assertEqual(self.holo("automation", "pause", "main_watch",
                                   "stop", "-p", "beta")[0], 0)
        beta = self.worker("beta", self.only("beta").id)

        for name, ran in (("alpha", alpha), ("beta", beta)):
            self.assertEqual(ran.returncode, 0, ran.stderr)
            firing = self.only(name)
            self.assertEqual(firing.state, "canceled")
            self.assertIn("stop", firing.reason)
            self.assertEqual(self.act_github.writes(self.paths[name]), [])
        self.assertIn("off on this host", self.only("alpha").reason)
        self.assertIn("paused", self.only("beta").reason)

    def test_a_stop_during_a_failed_attempt_read_cancels_the_firing(self):
        self.act("alpha")
        self.recorded_pass()
        read = "GET repos/o/alpha/actions/runs/7"
        self.act_github.answer(self.paths["alpha"], read, None)
        self.act_github.answer(
            self.paths["alpha"], f"WRITE BEFORE {read}",
            {str(self.home / "automations.json"):
             json.dumps({"off": True, "note": "stop"})})

        ran = self.worker("alpha", self.only("alpha").id)

        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertEqual(self.rerun_posts("alpha"), [])
        firing = self.only("alpha")
        self.assertEqual(firing.state, "canceled")
        self.assertIn("stop", firing.reason)

    def test_no_pause_commits_between_the_final_recheck_and_the_settle(self):
        self.act("alpha")
        self.recorded_pass()
        outcome = self.root / "pause-during-rerun"
        self.act_github.answer(
            self.paths["alpha"],
            "EXEC BEFORE POST repos/o/alpha/actions/runs/7/rerun-failed-jobs",
            "import sqlite3\n"
            f"conn = sqlite3.connect({str(self.target('alpha').store_path)!r},"
            " timeout=0.5)\n"
            "try:\n"
            "    conn.execute(\"INSERT INTO automationPauses (automation,"
            " note, actor, createdAt) VALUES ('main_watch', 'stop',"
            " 'operator', 0)\")\n"
            "    conn.commit()\n"
            f"    Path({str(outcome)!r}).write_text('committed')\n"
            "except sqlite3.OperationalError as bad:\n"
            f"    Path({str(outcome)!r}).write_text(str(bad))\n")

        ran = self.worker("alpha", self.only("alpha").id)

        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertEqual(outcome.read_text(), "database is locked")
        self.assertEqual(self.only("alpha").state, "confirmed")
        self.assertEqual(self.pauses("alpha"), [])

    def test_a_pause_sent_during_a_slow_rerun_post_waits_and_commits(self):
        self.act("alpha")
        self.recorded_pass()
        self.act_github.answer(
            self.paths["alpha"], f"EXEC BEFORE POST {RERUN_PATH}",
            "import time\ntime.sleep(90)\n")
        proc = subprocess.Popen(
            [sys.executable, FACTORY, "--automation-firing",
             str(self.only("alpha").id), str(self.paths["alpha"])],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
            start_new_session=True)
        try:
            deadline = time.monotonic() + 30
            while not self.rerun_posts("alpha"):
                if proc.poll() is not None:
                    self.fail(f"worker exited early ({proc.returncode}):"
                              f" {proc.stderr.read()}")
                if time.monotonic() >= deadline:
                    self.fail("worker never logged the rerun POST")
                time.sleep(0.05)
            self.assertIsNone(proc.poll(),
                              "worker ended before pause was sent")

            code, err = self.holo("automation", "pause", "main_watch", "stop",
                                  "-p", "alpha")
            self.assertEqual(code, 0, err)
            _, worker_err = proc.communicate(timeout=30)
            self.assertEqual(proc.returncode, 0, worker_err)
        finally:
            if proc.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)
            proc.stderr.close()

        self.assertEqual(self.pauses("alpha"),
                         [("main_watch", "stop", "operator", None, None)])
        firing = self.only("alpha")
        self.assertEqual(firing.state, "refused")
        self.assertIn("did not answer in 15s", firing.reason)
        self.assertFalse(firing.detail["github_refused"])

    def test_a_failed_later_read_still_starts_the_leased_firing(self):
        self.act("alpha")
        repo, path = "repos/o/alpha", self.paths["alpha"]
        self.act_github.answer(path, f"GET {repo}/commits/{S}/check-runs", {
            "total_count": 2, "check_runs": [
                job("unit", "failure", 11, 7), job("lint", "failure", 21, 8)]})
        self.act_github.answer(path, f"GET {repo}/rules/branches/main", [{
            "type": "required_status_checks", "parameters": {
                "required_status_checks": [{"context": "unit"},
                                           {"context": "lint"}]}}])

        [argv] = self.recorded_pass()

        [firing] = [row for row in self.firings("alpha") if row.state == "leased"]
        self.assertEqual(firing.detail["workflow_run_id"], 7)
        self.assertEqual(argv[argv.index("--automation-firing") + 1],
                         str(firing.id))

    def test_a_worker_that_fails_to_start_does_not_stop_the_next(self):
        self.act("alpha")
        repo, path = "repos/o/alpha", self.paths["alpha"]
        self.act_github.answer(path, f"GET {repo}/commits/{S}/check-runs", {
            "total_count": 2, "check_runs": [
                job("unit", "failure", 11, 7), job("lint", "failure", 21, 8)]})
        self.act_github.answer(path, f"GET {repo}/rules/branches/main", [{
            "type": "required_status_checks", "parameters": {
                "required_status_checks": [{"context": "unit"},
                                           {"context": "lint"}]}}])
        self.act_github.answer(path, f"GET {repo}/actions/runs/8",
                               {"id": 8, "run_attempt": 1})
        argvs = []

        def spawn(argv, **_kwargs):
            argvs.append(argv)
            if len(argvs) == 1:
                raise OSError("no fork")
            return SimpleNamespace(pid=0)

        out = self.sweep(spawn)

        firings = {row.id: row for row in self.firings("alpha")}
        started = [int(argv[argv.index("--automation-firing") + 1])
                   for argv in argvs]
        self.assertEqual(sorted(started), sorted(firings))
        self.assertEqual(len(started), 2)
        self.assertIn(f"firing {started[0]} leased, its worker did not start:"
                      " no fork", out)
        self.assertIn(f"firing {started[1]} leased to a worker", out)

    def test_a_rerun_a_person_made_first_is_refused_cleanly(self):
        self.act("alpha")
        self.recorded_pass()
        self.act_github.red(self.paths["alpha"], "o/alpha", attempt=2)

        ran = self.worker("alpha", self.only("alpha").id)

        self.assertEqual(ran.returncode, 0, ran.stderr)
        firing = self.only("alpha")
        self.assertEqual(firing.state, "refused")
        self.assertIn("attempt 2", firing.reason)
        self.assertEqual(self.rerun_posts("alpha"), [])

    def test_a_report_only_repository_is_matched_by_origin_not_name(self):
        with open(self.home / HOST_FILE, "a") as registry:
            registry.write('\n[automations]\nreport_only = '
                           '["Example/Report-Only"]\n')
        self.origin("alpha", "example/report-only")
        self.origin("beta", "example/repo")
        for name in self.NAMES:
            self.act(name)

        [argv] = self.recorded_pass()

        alpha = self.only("alpha")
        self.assertEqual((alpha.state, alpha.mode), ("proposed", "dry_run"))
        self.assertIn("report-only repository example/report-only",
                      alpha.reason)
        self.assertEqual(argv[-1], str(self.paths["beta"]))
        self.assertEqual(argv[argv.index("--automation-firing") + 1],
                         str(self.only("beta").id))

    def test_a_dry_run_proposal_is_leased_once_act_is_allowed(self):
        host = self.home / HOST_FILE
        listing = '\n[automations]\nreport_only = ["o/beta"]\n'
        host.write_text(host.read_text() + listing)
        self.act("alpha", revision=0)
        self.act("beta")
        self.assertEqual(self.recorded_pass(), [])
        proposed = {name: self.only(name) for name in self.NAMES}
        self.assertEqual({row.state for row in proposed.values()},
                         {"proposed"})

        config = Project.locate(self.paths["alpha"], adopt=False).config_path
        config.write_text(config.read_text().replace("revision = 0",
                                                     "revision = 1"))
        host.write_text(host.read_text().replace(listing, ""))
        argvs = self.recorded_pass()

        for name in self.NAMES:
            firing = self.only(name)
            self.assertEqual((firing.id, firing.mode, firing.state),
                             (proposed[name].id, "act", "leased"))
            self.assertEqual(firing.detail["run_attempt"], 1)
        self.assertEqual(
            sorted(argv[argv.index("--automation-firing") + 1]
                   for argv in argvs),
            sorted(str(proposed[name].id) for name in self.NAMES))
        self.assertEqual(self.recorded_pass(), [])

    def test_a_repository_listed_after_the_lease_is_not_rerun(self):
        self.act("alpha")
        self.recorded_pass()
        with open(self.home / HOST_FILE, "a") as registry:
            registry.write('\n[automations]\nreport_only = ["O/Alpha"]\n')

        ran = self.worker("alpha", self.only("alpha").id)

        self.assertEqual(ran.returncode, 0, ran.stderr)
        firing = self.only("alpha")
        self.assertEqual(firing.state, "canceled")
        self.assertIn("report-only repository o/alpha", firing.reason)
        self.assertEqual(self.act_github.writes(self.paths["alpha"]), [])


P256_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
P256_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
P256_G = (
    0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
    0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5,
)


def _ec_add(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2:
        if (y1 + y2) % P256_P == 0:
            return None
        slope = (3 * x1 * x1 - 3) * pow(2 * y1, -1, P256_P) % P256_P
    else:
        slope = (y2 - y1) * pow(x2 - x1, -1, P256_P) % P256_P
    x3 = (slope * slope - x1 - x2) % P256_P
    return x3, (slope * (x1 - x3) - y1) % P256_P


def _ec_mul(scalar, point):
    acc, cur = None, point
    while scalar:
        if scalar & 1:
            acc = _ec_add(acc, cur)
        cur = _ec_add(cur, cur)
        scalar >>= 1
    return acc


def _der(tag, body):
    size = len(body)
    if size < 128:
        length = bytes([size])
    else:
        raw = size.to_bytes((size.bit_length() + 7) // 8, "big")
        length = bytes([0x80 | len(raw)]) + raw
    return bytes([tag]) + length + body


def _der_int(value):
    raw = value.to_bytes((value.bit_length() + 8) // 8, "big") if value else b"\x00"
    return _der(0x02, raw)


def _der_bits(data, unused=0):
    return _der(0x03, bytes([unused]) + data)


def _der_oid(arcs):
    out = bytearray([40 * arcs[0] + arcs[1]])
    for arc in arcs[2:]:
        chunks = [arc & 0x7F]
        arc >>= 7
        while arc:
            chunks.append(0x80 | (arc & 0x7F))
            arc >>= 7
        out.extend(reversed(chunks))
    return _der(0x06, bytes(out))


def _der_time(moment):
    if 1950 <= moment.year <= 2049:
        return _der(0x17, moment.strftime("%y%m%d%H%M%SZ").encode("ascii"))
    return _der(0x18, moment.strftime("%Y%m%d%H%M%SZ").encode("ascii"))


def _der_ext(oid, value, critical=False):
    flag = b"\x01\x01\xff" if critical else b""
    return _der(0x30, _der_oid(oid) + flag + _der(0x04, value))


def _pem(label, der):
    raw = base64.b64encode(der).decode("ascii")
    body = "\n".join(raw[i:i + 64] for i in range(0, len(raw), 64))
    return f"-----BEGIN {label}-----\n{body}\n-----END {label}-----\n"


def _loopback_cert_and_key():
    secret = secrets.randbelow(P256_N - 1) + 1
    qx, qy = _ec_mul(secret, P256_G)
    pub = b"\x04" + qx.to_bytes(32, "big") + qy.to_bytes(32, "big")
    ec_alg = _der(0x30, _der_oid((1, 2, 840, 10045, 2, 1))
                  + _der_oid((1, 2, 840, 10045, 3, 1, 7)))
    sig_alg = _der(0x30, _der_oid((1, 2, 840, 10045, 4, 3, 2)))
    name = _der(0x30, _der(0x31, _der(
        0x30, _der_oid((2, 5, 4, 3)) + _der(0x0C, b"127.0.0.1"))))
    now = datetime.now(timezone.utc)
    validity = _der(0x30, _der_time(now - timedelta(days=1))
                    + _der_time(now + timedelta(days=1)))
    ski = hashlib.sha1(pub, usedforsecurity=False).digest()
    extensions = _der(0xA3, _der(0x30, b"".join((
        _der_ext((2, 5, 29, 19), _der(0x30, b"\x01\x01\xff"), critical=True),
        _der_ext((2, 5, 29, 15), _der_bits(b"\x84", unused=2), critical=True),
        _der_ext((2, 5, 29, 37),
                 _der(0x30, _der_oid((1, 3, 6, 1, 5, 5, 7, 3, 1)))),
        _der_ext((2, 5, 29, 14), _der(0x04, ski)),
        _der_ext((2, 5, 29, 35), _der(0x30, _der(0x80, ski))),
        _der_ext((2, 5, 29, 17), _der(0x30, _der(0x87, b"\x7f\x00\x00\x01"))),
    ))))
    tbs = _der(0x30, b"".join((
        _der(0xA0, _der_int(2)),
        _der_int(secrets.randbits(63) | 1),
        sig_alg, name, validity, name,
        _der(0x30, ec_alg + _der_bits(pub)),
        extensions,
    )))
    digest = int.from_bytes(hashlib.sha256(tbs).digest(), "big")
    while True:
        nonce = secrets.randbelow(P256_N - 1) + 1
        r = _ec_mul(nonce, P256_G)[0] % P256_N
        s = pow(nonce, -1, P256_N) * (digest + r * secret) % P256_N
        if r and s:
            break
    sig = _der(0x30, _der_int(r) + _der_int(s))
    cert_der = _der(0x30, tbs + sig_alg + _der_bits(sig))
    ec_priv = _der(0x30, _der_int(1)
                   + _der(0x04, secret.to_bytes(32, "big"))
                   + _der(0xA1, _der_bits(pub)))
    key_der = _der(0x30, _der_int(0) + ec_alg + _der(0x04, ec_priv))
    return _pem("CERTIFICATE", cert_der), _pem("PRIVATE KEY", key_der)


class RerunTimeoutTests(ActFixture):
    PULL = github.PullRequest("github.com", "o", "alpha", 0,
                              "https://github.com/o/alpha/pull/0")

    def timed_post(self, script, retries, timeout, pattern):
        self.act("alpha")
        self.act_github.answer(self.paths["alpha"],
                               f"EXEC BEFORE POST {RERUN_PATH}", script)
        started = time.monotonic()
        with patch.object(github, "GH_RETRY_S", retries), \
                self.assertRaisesRegex(InfraFailure, pattern):
            github.rest(self.target("alpha"), self.PULL, "POST", RERUN_PATH,
                        timeout=timeout)
        return time.monotonic() - started

    def test_rest_timeout_skips_retries_past_the_bound(self):
        elapsed = self.timed_post(
            "sys.exit(print('Post https://api.github.com:"
            " dial tcp 127.0.0.1:443: connection refused',"
            " file=sys.stderr) or 1)",
            (0.2, 5.0), 1.5, "connection refused")

        self.assertEqual(len(self.rerun_posts("alpha")), 2)
        self.assertLess(elapsed, 2.5)

    def test_rest_timeout_caps_a_retry_attempt_to_the_time_left(self):
        elapsed = self.timed_post(
            f"marker = Path({str(self.root / 'attempt-1')!r})\n"
            "if not marker.exists():\n"
            "    marker.write_text('1')\n"
            "    sys.exit(print('dial tcp 127.0.0.1:443: connection refused',"
            " file=sys.stderr) or 1)\n"
            "import time\n"
            "time.sleep(5)\n",
            (0.8, 5.0), 1.8, r"did not answer in 1\.8s")

        self.assertEqual(len(self.rerun_posts("alpha")), 2)
        self.assertLess(elapsed, 2.4)

    def loopback_server(self, serve, *, tls_context=None):
        release = threading.Event()
        served = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def handle_request(self):
                served.set()
                with contextlib.suppress(OSError):
                    serve(self, release)

            do_GET = handle_request
            do_POST = handle_request

            def log_message(self, *_args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        if tls_context is not None:
            server.socket = tls_context.wrap_socket(
                server.socket, server_side=True)
        threading.Thread(target=server.serve_forever,
                         kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(release.set)
        return server, served

    def loopback_tls(self):
        cert = self.root / "loopback-tls.pem"
        key = self.root / "loopback-tls.key"
        cert_pem, key_pem = _loopback_cert_and_key()
        cert.write_text(cert_pem)
        key.write_text(key_pem)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certfile=str(cert), keyfile=str(key))
        return context, cert

    def token_env(self, **extra):
        return {"GH_TOKEN": "ghp-timeout-test",
                "no_proxy": "127.0.0.1,localhost",
                "NO_PROXY": "127.0.0.1,localhost",
                **extra}

    @staticmethod
    def ok_json(handler, _release):
        handler.send_response(200)
        handler.send_header("Content-Length", "2")
        handler.end_headers()
        handler.wfile.write(b"{}")

    def token_post(self, serve, timeout, pattern):
        server, served = self.loopback_server(serve)
        started = time.monotonic()
        with patch.object(github.shutil, "which", return_value=None), \
                patch.object(github, "API",
                             f"http://127.0.0.1:{server.server_address[1]}"), \
                patch.dict(os.environ, self.token_env()), \
                self.assertRaisesRegex(InfraFailure, pattern):
            github.rest(SimpleNamespace(), self.PULL, "POST", RERUN_PATH,
                        timeout=timeout)
        elapsed = time.monotonic() - started
        self.assertTrue(served.is_set())
        return elapsed

    def test_rest_timeout_bounds_the_token_path(self):
        elapsed = self.token_post(
            lambda _handler, release: release.wait(timeout=5),
            0.3, "timed out")
        self.assertLess(elapsed, 2.0)

    def test_rest_timeout_bounds_a_slow_trickling_token_response(self):
        body = b"{" + b" " * 38 + b"}"

        def trickle(handler, release):
            handler.send_response(200)
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            for index in range(len(body)):
                handler.wfile.write(body[index:index + 1])
                handler.wfile.flush()
                if release.wait(timeout=0.05):
                    return

        elapsed = self.token_post(trickle, 0.25, r"timed out in 0\.25s")
        self.assertLess(elapsed, 1.0)

    def test_rest_timeout_turns_a_stalled_error_body_into_infra_failure(self):
        def stall_error(handler, release):
            handler.send_response(503)
            handler.send_header("Content-Length", "100")
            handler.end_headers()
            handler.wfile.write(b"upstream error: ")
            handler.wfile.flush()
            release.wait(timeout=5)

        elapsed = self.token_post(stall_error, 0.25,
                                  r"\(503\): timed out in 0\.25s")
        self.assertLess(elapsed, 1.0)

    def test_rest_timeout_completes_a_bounded_https_token_post(self):
        received = []
        response_body = b'{"status": "queued"}'

        def ok(handler, _release):
            length = int(handler.headers.get("Content-Length") or 0)
            body = handler.rfile.read(length) if length else b""
            received.append((handler.command, handler.path,
                             handler.headers.get("Authorization"), body))
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(response_body)))
            handler.end_headers()
            handler.wfile.write(response_body[:11])
            handler.wfile.flush()
            handler.wfile.write(response_body[11:])
            handler.wfile.flush()

        tls_context, cert = self.loopback_tls()
        server, served = self.loopback_server(ok, tls_context=tls_context)
        with patch.object(github.shutil, "which", return_value=None), \
                patch.object(
                    github, "API",
                    f"https://127.0.0.1:{server.server_address[1]}"), \
                patch.dict(os.environ, self.token_env(
                    SSL_CERT_FILE=str(cert))):
            answer = github.rest(SimpleNamespace(), self.PULL, "POST",
                                 RERUN_PATH, {"enable_debug_logging": True},
                                 timeout=5.0)
        self.assertTrue(served.is_set())
        self.assertEqual(answer, {"status": "queued"})
        self.assertEqual(received, [
            ("POST", f"/{RERUN_PATH}", "Bearer ghp-timeout-test",
             b'{"enable_debug_logging": true}'),
        ])

    def test_rest_timeout_bounds_a_slow_https_proxy_connect(self):
        release = threading.Event()
        received = []
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]

        def proxy():
            with contextlib.suppress(OSError):
                conn, _ = listener.accept()
                with conn:
                    conn.settimeout(2)
                    received.append(conn.recv(4096))
                    reply = b"HTTP/1.1 200 Connection Established\r\n\r\n"
                    for index in range(len(reply)):
                        conn.sendall(reply[index:index + 1])
                        if release.wait(timeout=0.05):
                            return

        thread = threading.Thread(target=proxy, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 1.0)
        self.addCleanup(listener.close)
        self.addCleanup(release.set)
        proxy_url = f"http://127.0.0.1:{port}"
        started = time.monotonic()
        with patch.object(github.shutil, "which", return_value=None), \
                patch.dict(os.environ, self.token_env(
                    https_proxy=proxy_url, HTTPS_PROXY=proxy_url,
                    no_proxy="", NO_PROXY="")), \
                self.assertRaisesRegex(InfraFailure, r"timed out in 0\.25s"):
            github.rest(SimpleNamespace(), self.PULL, "POST", RERUN_PATH,
                        timeout=0.25)
        elapsed = time.monotonic() - started
        self.assertTrue(received and received[0].startswith(
            b"CONNECT api.github.com:443"))
        self.assertLess(elapsed, 0.8)

    def test_rest_timeout_bounds_slow_dns_resolution(self):
        release = threading.Event()
        called = threading.Event()
        self.addCleanup(release.set)

        def slow_lookup(*_args, **_kwargs):
            called.set()
            release.wait(timeout=5)
            return []

        started = time.monotonic()
        with patch.object(github.shutil, "which", return_value=None), \
                patch.object(github, "API", "http://slow-dns.invalid"), \
                patch.object(socket, "getaddrinfo", side_effect=slow_lookup), \
                patch.dict(os.environ, self.token_env(
                    no_proxy="*", NO_PROXY="*")), \
                self.assertRaisesRegex(InfraFailure, r"timed out in 0\.2s"):
            github.rest(SimpleNamespace(), self.PULL, "POST", RERUN_PATH,
                        timeout=0.2)
        elapsed = time.monotonic() - started
        self.assertTrue(called.is_set())
        self.assertLess(elapsed, 0.8)

    def test_rest_timeout_shares_budget_across_multiple_addresses(self):
        release = threading.Event()
        self.addCleanup(release.set)
        attempts = []
        addresses = [
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", port))
            for port in (1, 2, 3)
        ]

        class SlowConnectSocket(socket.socket):
            def connect(self, address):
                attempts.append((address[1], self.gettimeout()))
                if address[1] == 1:
                    release.wait(timeout=0.08)
                    raise ConnectionRefusedError("refused")
                release.wait(timeout=self.gettimeout() or 5)
                raise TimeoutError("timed out")

        started = time.monotonic()
        with patch.object(github.shutil, "which", return_value=None), \
                patch.object(github, "API", "http://multi-addr.invalid"), \
                patch.object(socket, "getaddrinfo", return_value=addresses), \
                patch.object(socket, "socket", SlowConnectSocket), \
                patch.dict(os.environ, self.token_env(
                    no_proxy="*", NO_PROXY="*")), \
                self.assertRaisesRegex(InfraFailure, r"timed out in 0\.2s"):
            github.rest(SimpleNamespace(), self.PULL, "POST", RERUN_PATH,
                        timeout=0.2)
        elapsed = time.monotonic() - started
        self.assertGreaterEqual(len(attempts), 2)
        self.assertEqual([port for port, _ in attempts[:2]], [1, 2])
        self.assertLess(attempts[1][1], 0.16)
        self.assertLess(elapsed, 0.35)

    def test_omitted_timeout_preserves_inactivity_timeout_for_streaming_reads(
            self):
        chunks = [f"\x1b[32mchunk-{i}\x1b[0m\n".encode() for i in range(9)]

        def stream(handler, release):
            body = b"".join(chunks)
            handler.send_response(200)
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            for chunk in chunks:
                handler.wfile.write(chunk)
                handler.wfile.flush()
                if release.wait(timeout=0.05):
                    return

        server, served = self.loopback_server(stream)
        with patch.object(github.shutil, "which", return_value=None), \
                patch.object(github, "PR_TIMEOUT", 0.25), \
                patch.object(github, "API",
                             f"http://127.0.0.1:{server.server_address[1]}"), \
                patch.dict(os.environ, self.token_env()):
            raw = github.artifact_zip(SimpleNamespace(), self.PULL, 9)
            text = github.job_log(SimpleNamespace(), self.PULL, 41)
        self.assertTrue(served.is_set())
        self.assertEqual(raw, b"".join(chunks))
        self.assertEqual(text, "".join(f"chunk-{i}\n" for i in range(9)))

    def test_token_opener_oserror_raises_infra_failure(self):
        missing = str(self.root / "missing-dir" / "keylog")
        tls_context, cert = self.loopback_tls()
        server, served = self.loopback_server(self.ok_json,
                                              tls_context=tls_context)
        url = f"https://127.0.0.1:{server.server_address[1]}"
        pattern = (rf"GitHub did not answer POST {re.escape(RERUN_PATH)}:"
                   rf".*{re.escape(missing)}")
        for timeout in (None, 0.5):
            with self.subTest(timeout=timeout), \
                    patch.object(github.shutil, "which", return_value=None), \
                    patch.object(github, "API", url), \
                    patch.dict(os.environ, self.token_env(
                        SSL_CERT_FILE=str(cert), SSLKEYLOGFILE=missing)), \
                    self.assertRaisesRegex(InfraFailure, pattern):
                if timeout is None:
                    github.rest(SimpleNamespace(), self.PULL, "POST",
                                RERUN_PATH)
                else:
                    github.rest(SimpleNamespace(), self.PULL, "POST",
                                RERUN_PATH, timeout=timeout)
        self.assertFalse(served.is_set())

    def test_omitted_timeout_propagates_incomplete_read(self):
        def truncated(status, body):
            def serve(handler, _release):
                handler.send_response(status)
                handler.send_header("Content-Length", "100")
                handler.end_headers()
                handler.wfile.write(body)
                handler.wfile.flush()
            return serve

        cases = (
            ("rerun_503", 503, b"upstream error", lambda: github.rest(
                SimpleNamespace(), self.PULL, "POST", RERUN_PATH)),
            ("job_log_200", 200, b"partial log\n", lambda: github.job_log(
                SimpleNamespace(), self.PULL, 41)),
        )
        for name, status, body, call in cases:
            with self.subTest(case=name):
                server, served = self.loopback_server(truncated(status, body))
                with patch.object(github.shutil, "which", return_value=None), \
                        patch.object(
                            github, "API",
                            f"http://127.0.0.1:{server.server_address[1]}"), \
                        patch.dict(os.environ, self.token_env()), \
                        self.assertRaises(http.client.IncompleteRead) as err:
                    call()
                self.assertTrue(served.is_set())
                self.assertEqual(err.exception.partial, body)

    def test_rest_timeout_refuses_redirect_to_non_http_protocol(self):
        release = threading.Event()
        accepted = threading.Event()
        ftp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        ftp.bind(("127.0.0.1", 0))
        ftp.listen(1)
        ftp.settimeout(0.05)
        ftp_port = ftp.getsockname()[1]

        def trickle_ftp():
            while not release.is_set():
                try:
                    conn, _ = ftp.accept()
                except TimeoutError:
                    continue
                except OSError:
                    return
                accepted.set()
                with conn, contextlib.suppress(OSError):
                    for byte in b"220 slow ftp greeting\r\n":
                        conn.sendall(bytes([byte]))
                        if release.wait(timeout=0.08):
                            return
                return

        thread = threading.Thread(target=trickle_ftp, daemon=True)
        thread.start()
        self.addCleanup(ftp.close)
        self.addCleanup(thread.join, 1.0)
        self.addCleanup(release.set)

        def redirect(handler, _release):
            handler.send_response(302)
            handler.send_header(
                "Location", f"ftp://127.0.0.1:{ftp_port}/greeting")
            handler.send_header("Content-Length", "0")
            handler.end_headers()

        elapsed = self.token_post(redirect, 0.25, r"\(302\):.*not allowed")
        self.assertFalse(accepted.is_set())
        self.assertLess(elapsed, 0.8)

    def test_rest_timeout_follows_http_redirect_within_shared_budget(self):
        received = []

        def destination(handler, release):
            received.append((handler.command, handler.path,
                             handler.headers.get("Authorization")))
            if handler.path == "/slow" and release.wait(timeout=0.16):
                return
            body = b'{"ok": true}'
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            handler.wfile.write(body)

        dest, dest_served = self.loopback_server(destination)
        dest_port = dest.server_address[1]

        def redirect(handler, release):
            target = "/slow" if handler.path.endswith("/slow") else "/fast"
            if target == "/slow" and release.wait(timeout=0.16):
                return
            handler.send_response(302)
            handler.send_header(
                "Location", f"http://127.0.0.1:{dest_port}{target}")
            handler.send_header("Content-Length", "0")
            handler.end_headers()

        hop1, hop1_served = self.loopback_server(redirect)
        with patch.object(github.shutil, "which", return_value=None), \
                patch.object(github, "API",
                             f"http://127.0.0.1:{hop1.server_address[1]}"), \
                patch.dict(os.environ, self.token_env()):
            answer = github.rest(SimpleNamespace(), self.PULL, "POST",
                                 RERUN_PATH, timeout=5.0)
            started = time.monotonic()
            with self.assertRaisesRegex(InfraFailure, r"timed out in 0\.25s"):
                github.rest(SimpleNamespace(), self.PULL, "POST",
                            f"{RERUN_PATH}/slow", timeout=0.25)
            elapsed = time.monotonic() - started
        self.assertTrue(hop1_served.is_set())
        self.assertTrue(dest_served.is_set())
        self.assertEqual(answer, {"ok": True})
        self.assertEqual(received, [("GET", "/fast", None),
                                    ("GET", "/slow", None)])
        self.assertLess(elapsed, 0.8)

    def test_rest_timeout_bounds_blocking_tls_context_initialization(self):
        fifo = self.root / "keylog.fifo"
        os.mkfifo(fifo)
        release = threading.Event()

        def unblock_fifo():
            release.wait(timeout=1.0)
            with contextlib.suppress(OSError):
                os.close(os.open(fifo, os.O_RDONLY | os.O_NONBLOCK))

        unblock = threading.Thread(target=unblock_fifo, daemon=True)
        unblock.start()
        self.addCleanup(unblock.join, 2.0)
        self.addCleanup(release.set)

        tls_context, cert = self.loopback_tls()
        server, served = self.loopback_server(self.ok_json,
                                              tls_context=tls_context)
        started = time.monotonic()
        with patch.object(github.shutil, "which", return_value=None), \
                patch.object(
                    github, "API",
                    f"https://127.0.0.1:{server.server_address[1]}"), \
                patch.dict(os.environ, self.token_env(
                    SSL_CERT_FILE=str(cert), SSLKEYLOGFILE=str(fifo))), \
                self.assertRaisesRegex(InfraFailure, r"timed out in 0\.25s"):
            github.rest(SimpleNamespace(), self.PULL, "POST", RERUN_PATH,
                        timeout=0.25)
        elapsed = time.monotonic() - started
        self.assertFalse(served.is_set())
        self.assertLess(elapsed, 0.8)

    def test_rest_timeout_bounds_blocking_tls_handshake_keylog(self):
        fifo = self.root / "handshake-keylog.fifo"
        os.mkfifo(fifo)
        rfd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, rfd)
        wfd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, wfd)
        while True:
            try:
                os.write(wfd, b"x" * 4096)
            except BlockingIOError:
                break
        release = threading.Event()
        drained = threading.Event()

        def drain_fifo():
            release.wait(timeout=1.0)
            drained.set()
            while True:
                try:
                    if not os.read(rfd, 65536):
                        break
                except OSError:
                    break

        drain = threading.Thread(target=drain_fifo, daemon=True)
        drain.start()
        self.addCleanup(drain.join, 2.0)

        tls_context, cert = self.loopback_tls()
        server, served = self.loopback_server(self.ok_json,
                                              tls_context=tls_context)
        self.addCleanup(release.set)
        accepted = threading.Event()
        orig_get_request = server.get_request

        def get_request():
            accepted.set()
            return orig_get_request()

        server.get_request = get_request
        started = time.monotonic()
        with patch.object(github.shutil, "which", return_value=None), \
                patch.object(
                    github, "API",
                    f"https://127.0.0.1:{server.server_address[1]}"), \
                patch.dict(os.environ, self.token_env(
                    SSL_CERT_FILE=str(cert), SSLKEYLOGFILE=str(fifo))), \
                self.assertRaisesRegex(InfraFailure, r"timed out in 0\.25s"):
            github.rest(SimpleNamespace(), self.PULL, "POST", RERUN_PATH,
                        timeout=0.25)
        elapsed = time.monotonic() - started
        self.assertTrue(accepted.is_set())
        self.assertFalse(drained.is_set())
        self.assertFalse(served.is_set())
        self.assertLess(elapsed, 0.7)


class PolicyTests(ActFixture):
    def test_an_action_outside_the_policy_is_refused_before_github(self):
        self.act("alpha")
        refused = {}
        for action in ("merge", "move_ready"):
            firing_id = self.leased(action)
            ran = self.worker("alpha", firing_id)
            self.assertEqual(ran.returncode, 0, ran.stderr)
            refused[action] = store.automations.firing(self.conn("alpha"),
                                                       firing_id)

        self.assertEqual({row.state for row in refused.values()}, {"refused"})
        self.assertIn("NEVER", refused["merge"].reason)
        self.assertIn("main_watch's list", refused["move_ready"].reason)
        self.assertEqual(self.act_github.calls(self.paths["alpha"]), [])


class StaleRuleTests(ActFixture):
    def test_a_firing_from_a_past_rule_revision_is_canceled(self):
        """The maintainer still approves revision 0, the firing's, but the
        running rule is at revision 1, which no one approved."""
        self.act("alpha", revision=0)
        firing_id = self.leased("rerun_failed_jobs", revision=0)

        ran = self.worker("alpha", firing_id)

        self.assertEqual(ran.returncode, 0, ran.stderr)
        firing = store.automations.firing(self.conn("alpha"), firing_id)
        self.assertEqual(firing.state, "canceled")
        self.assertIn("rule revision 1", firing.reason)
        self.assertEqual(self.act_github.calls(self.paths["alpha"]), [])

    def test_a_config_that_no_longer_reads_cancels_the_firing(self):
        self.act("alpha")
        firing_id = self.leased("rerun_failed_jobs")
        config = Project.locate(self.paths["alpha"], adopt=False).config_path
        config.write_text(config.read_text().replace("revision = 1\n", ""))

        ran = self.worker("alpha", firing_id)

        self.assertEqual(ran.returncode, 0, ran.stderr)
        firing = store.automations.firing(self.conn("alpha"), firing_id)
        self.assertEqual(firing.state, "canceled")
        self.assertIn("needs revision", firing.reason)
        self.assertEqual(self.act_github.calls(self.paths["alpha"]), [])


HOUR = 60 * MINUTE
FAILING = "for i in $(seq 1 80); do echo smoke line $i; done; exit 3"
CREDENTIAL = "CLAUDE_CODE_OAUTH_TOKEN"
SETUP = "pip install -e ."


class SmokeTests(ActFixture):
    def smoke(self, name, mode, command, every_hours=6):
        """A native board, `[automations.smoke]`, and a local bare origin
        whose main is one commit; that commit's sha."""
        path = self.paths[name]
        self.target(name).config_path.write_text(
            f'[board]\nkind = "native"\nteam = "team-{name}"\n'
            f'prefix = "SM"\n\n[automations.smoke]\nmode = "{mode}"\n'
            f"revision = 1\ncommand = {json.dumps(command)}\n"
            f"every_hours = {every_hours}\n")
        origin = self.root / f"{name}-origin.git"
        git(self.root, "init", "-q", "--bare", str(origin))
        (path / "README").write_text("smoke\n")
        git(path, "add", "README")
        git(path, "commit", "-q", "-m", "main")
        git(path, "push", "-q", str(origin), "HEAD:main")
        git(path, "remote", "set-url", "origin", str(origin))
        return git(path, "rev-parse", "HEAD")

    def smoke_firings(self, name):
        return [firing for firing in store.automations.firings(self.conn(name))
                if firing.automation == "smoke"]

    def contained(self, name):
        """The implementer in a container that needs `CREDENTIAL`, and a
        worktree setup that runs there."""
        with self.target(name).config_path.open("a") as handle:
            handle.write('\n[agents]\nimplementer_isolation = "container"\n'
                         f'implementer_credential = {{ env = "{CREDENTIAL}" }}'
                         f"\n\n[worktree]\nsetup = [{json.dumps(SETUP)}]\n")
        git(self.paths[name], "config", "user.name", "Smoke")
        git(self.paths[name], "config", "user.email", "smoke@example.com")

    def uncredentialed(self, image=None):
        """No `CREDENTIAL` in the environment; `docker run` succeeds, and
        the image check raises `image` when one is given."""
        stack = contextlib.ExitStack()
        stack.enter_context(patch.dict(os.environ))
        os.environ.pop(CREDENTIAL, None)
        stack.enter_context(patch.object(launcher, "image_ready",
                                         side_effect=image))
        stack.enter_context(patch.object(launcher.review_runner,
                                         "_remove_container"))
        run = stack.enter_context(patch.object(launcher, "run_capped",
                                               return_value=(0, "installed")))
        return stack, run

    def filed(self, name):
        return self.conn(name).execute(
            "SELECT linearIdentifier, title, boardColumn, body FROM tickets"
            " ORDER BY id").fetchall()

    def test_a_failing_smoke_check_in_act_files_one_todo_ticket(self):
        sha = self.smoke("alpha", "act", FAILING)

        sweep_pass(T0)

        [(key, title, column, body)] = self.filed("alpha")
        self.assertEqual((title, column),
                         (f"Smoke check fails on main at {sha[:12]}", "ready"))
        lines = body.splitlines()
        self.assertIn("> smoke line 80", lines)
        self.assertIn("> smoke line 21", lines)
        self.assertNotIn("> smoke line 20", lines)
        self.assertIn("exited with status 3", body)
        [firing] = self.smoke_firings("alpha")
        self.assertEqual((firing.mode, firing.state, firing.detail["ticket"]),
                         ("act", "confirmed", key))

    def test_a_secret_in_the_command_stays_off_the_board(self):
        self.smoke("alpha", "act", "API_TOKEN=smoke-secret-value sh -c"
                   " 'echo API_TOKEN=$API_TOKEN; exit 3'")

        sweep_pass(T0)

        [(_key, _title, _column, body)] = self.filed("alpha")
        self.assertIn("API_TOKEN=", body)
        self.assertNotIn("smoke-secret-value", body)

    def test_a_failure_while_its_ticket_is_open_files_no_second(self):
        self.smoke("alpha", "act", FAILING)
        sweep_pass(T0)
        [(key, *_rest)] = self.filed("alpha")

        sweep_pass(T0 + 6 * HOUR)

        self.assertEqual(len(self.filed("alpha")), 1)
        newest = self.smoke_firings("alpha")[0]
        self.assertEqual(newest.reason, f"already filed {key}")

    def test_a_dry_run_failure_is_proposed_and_files_nothing(self):
        sha = self.smoke("alpha", "dry_run", FAILING)

        sweep_pass(T0)

        self.assertEqual(self.filed("alpha"), [])
        [firing] = self.smoke_firings("alpha")
        self.assertEqual((firing.mode, firing.state), ("dry_run", "proposed"))
        self.assertEqual(firing.reason,
                         f"would file Smoke check fails on main at {sha[:12]}")

    def test_a_kill_switch_set_during_the_run_files_nothing(self):
        self.smoke("alpha", "act", "printf '{\"off\": true, \"note\":"
                   " \"halt\"}' > \"$HOLOPHYTE_HOME/automations.json\"; exit 1")

        sweep_pass(T0)

        self.assertEqual(self.filed("alpha"), [])
        [firing] = self.smoke_firings("alpha")
        self.assertEqual((firing.mode, firing.state), ("dry_run", "proposed"))
        self.assertIn("automations are off on this host: halt", firing.reason)

    def test_a_kill_switch_set_by_one_project_stops_the_next_one(self):
        self.smoke("alpha", "act", "printf '{\"off\": true}'"
                   " > \"$HOLOPHYTE_HOME/automations.json\"")
        self.smoke("beta", "act", "touch \"$HOLOPHYTE_HOME/beta-ran\"")

        sweep_pass(T0)

        self.assertEqual(len(self.smoke_firings("alpha")), 1)
        self.assertEqual(self.smoke_firings("beta"), [])
        self.assertFalse((self.home / "beta-ran").exists())

    def test_a_pass_files_nothing_and_a_run_not_due_records_nothing(self):
        sha = self.smoke("alpha", "act", "true")
        sweep_pass(T0)
        [passed] = self.smoke_firings("alpha")
        self.assertEqual(passed.reason, f"smoke passed at {sha[:12]}")
        config = self.target("alpha").config_path
        config.write_text(config.read_text().replace(
            'command = "true"', f"command = {json.dumps(FAILING)}"))

        sweep_pass(T0 + 6 * HOUR - MINUTE)

        self.assertEqual(self.smoke_firings("alpha"), [passed])
        self.assertEqual(self.filed("alpha"), [])
        sweep_pass(T0 + 6 * HOUR)
        self.assertEqual(len(self.filed("alpha")), 1)


    def test_a_contained_setup_runs_without_the_implementer_credential(self):
        sha = self.smoke("alpha", "dry_run", "true")
        self.contained("alpha")
        stack, docker = self.uncredentialed()

        with stack:
            sweep_pass(T0)

        [call] = docker.call_args_list
        argv, host_env = call.args[0], call.kwargs["env"]
        self.assertEqual((argv[:2], argv[-3:]),
                         (["docker", "run"], ["/bin/sh", "-c", SETUP]))
        self.assertNotIn(f"--env={CREDENTIAL}", argv)
        self.assertNotIn(CREDENTIAL, host_env)
        [firing] = self.smoke_firings("alpha")
        self.assertEqual((firing.mode, firing.reason),
                         ("dry_run", f"smoke passed at {sha[:12]}"))

    def test_a_credential_the_smoke_command_prints_stays_off_the_board(self):
        self.smoke("alpha", "act", f'echo "${CREDENTIAL}"; exit 3')
        self.contained("alpha")
        stack, docker = self.uncredentialed()

        with stack:
            os.environ[CREDENTIAL] = "smoke-oauth-token-value"
            sweep_pass(T0)

        self.assertNotIn(f"--env={CREDENTIAL}", docker.call_args.args[0])
        [(_key, _title, _column, body)] = self.filed("alpha")
        self.assertIn("exited with status 3", body)
        self.assertNotIn("smoke-oauth-token-value", body)

    def test_a_smoke_run_that_raises_is_recorded_once_per_interval(self):
        sha = self.smoke("alpha", "dry_run", "true")
        self.contained("alpha")
        stack, docker = self.uncredentialed(image=RuntimeError(
            "implementer image x is not built; run: docker build\nsecond"))

        with stack:
            sweep_pass(T0)
            sweep_pass(T0 + 6 * HOUR - MINUTE)

        [firing] = self.smoke_firings("alpha")
        self.assertEqual(
            firing.reason, f"smoke could not run at {sha[:12]}: implementer"
            " image x is not built; run: docker build")
        docker.assert_not_called()

    def test_a_refused_setup_files_nothing_and_says_the_run_could_not_start(
            self):
        sha = self.smoke("alpha", "act", "true")
        with self.target("alpha").config_path.open("a") as handle:
            handle.write('\n[worktree]\nsetup = ["false"]\n')

        sweep_pass(T0)

        self.assertEqual(self.filed("alpha"), [])
        [firing] = self.smoke_firings("alpha")
        self.assertEqual(
            firing.reason, f"smoke could not run at {sha[:12]}: [holo2]"
            " worktree setup command 1 of 1 FAILED: false")

    def test_a_refused_setup_config_is_recorded_once_per_interval(self):
        sha = self.smoke("alpha", "dry_run", "true")
        with self.target("alpha").config_path.open("a") as handle:
            handle.write('\n[worktree]\nsetup = ["true"]\n'
                         "setup_timeout_sec = 0\n")

        sweep_pass(T0)
        sweep_pass(T0 + MINUTE)

        [firing] = self.smoke_firings("alpha")
        self.assertTrue(firing.reason.startswith(
            f"smoke could not run at {sha[:12]}: [holo2] "), firing.reason)
        self.assertIn("setup_timeout_sec must be a finite positive number",
                      firing.reason)

    def test_a_signal_during_the_run_records_no_firing(self):
        self.smoke("alpha", "dry_run", "true")

        with patch("holophyte.automation.smoke.run_worktree_setup",
                   side_effect=SystemExit(143)):
            sweep_pass(T0)

        self.assertEqual(self.smoke_firings("alpha"), [])

    def test_a_smoke_check_interrupted_by_sweep_stop_files_no_ticket(self):
        sha = self.smoke("alpha", "act",
                         f"kill -TERM {os.getpid()}; kill -TERM $$")
        beta_sha = self.smoke("beta", "act", f"kill -TERM {os.getpid()}; true")

        sweep_pass(T0)

        self.assertEqual(self.filed("alpha"), [])
        [firing] = self.smoke_firings("alpha")
        self.assertEqual((firing.mode, firing.state, firing.detail),
                         ("act", "confirmed", {"sha": sha}))
        self.assertEqual(
            firing.reason,
            f"smoke interrupted at {sha[:12]}: the sweep is stopping")
        self.assertEqual(self.smoke_firings("beta"), [])

        sweep_pass(T0)

        [beta] = self.smoke_firings("beta")
        self.assertEqual(
            beta.reason,
            f"smoke interrupted at {beta_sha[:12]}: the sweep is stopping")

    def test_a_signal_killed_smoke_check_without_sweep_stop_still_files(self):
        sha = self.smoke("alpha", "act", "kill -TERM $$")

        sweep_pass(T0)

        [(key, title, column, body)] = self.filed("alpha")
        self.assertEqual((title, column),
                         (f"Smoke check fails on main at {sha[:12]}", "ready"))
        self.assertIn(f"exited with status {-int(signal.SIGTERM)}", body)
        [firing] = self.smoke_firings("alpha")
        self.assertEqual((firing.mode, firing.state, firing.detail["ticket"]),
                         ("act", "confirmed", key))

    def test_a_verify_timeout_during_sweep_stop_still_files_a_ticket(self):
        sha = self.smoke("alpha", "act", f"kill -TERM {os.getpid()}; sleep 5")
        self.smoke("beta", "act", "true")
        with self.target("alpha").config_path.open("a") as handle:
            handle.write("\n[verify]\ntimeout_sec = 1\n")

        sweep_pass(T0)

        [(key, title, column, body)] = self.filed("alpha")
        self.assertEqual((title, column),
                         (f"Smoke check fails on main at {sha[:12]}", "ready"))
        self.assertIn("timed out after 1s", body)
        [firing] = self.smoke_firings("alpha")
        self.assertEqual((firing.mode, firing.state, firing.detail["ticket"]),
                         ("act", "confirmed", key))
        self.assertEqual(self.smoke_firings("beta"), [])

    def test_an_implementer_launch_after_a_smoke_check_needs_its_credential(
            self):
        self.smoke("alpha", "dry_run", "true")
        self.contained("alpha")
        target = self.target("alpha")
        stack, docker = self.uncredentialed()

        with stack:
            sweep_pass(T0)
            docker.reset_mock()
            with self.assertRaisesRegex(
                    RuntimeError,
                    f"implementer credential variable {CREDENTIAL} is not set"):
                launcher.launch(launcher.route_for(target), target.path, None,
                                ["claude", "-p", "task"], project=target)

        docker.assert_not_called()


if __name__ == "__main__":
    import unittest
    unittest.main()
