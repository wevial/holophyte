"""Standalone and host daemon secret-scoping and replacement-order regressions."""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from serve_fixture import ServeTestCase  # noqa: E402

import holophyte.redact  # noqa: E402
import holophyte.serve.serve_pipeline  # noqa: E402
import store  # noqa: E402
import store.scouts  # noqa: E402
import store.stages  # noqa: E402
from holophyte.config.project import Project  # noqa: E402
from tests.test_serve_host import HostServeCase  # noqa: E402


class StandaloneRunDetailSecretsTests(ServeTestCase):
    def test_standalone_run_detail_pattern_masks_later_stages(self):
        pat = "standalone-private-pattern-0123456789"
        self.enterContext(patch.object(
            holophyte.redact, "_environment_values",
            holophyte.redact._environment_values))
        self.seed()
        Project.locate(self.target).config_path.write_text(
            f'[merge]\nprivate_patterns = ["{pat}"]\n')
        with store.open(str(self.db)) as conn:
            store.stages.open_stage(conn, self.run, "implement",
                                    detail={"error": f"saw {pat}"})
        self.start()
        self.assertEqual(self.request("GET", f"/runs/{self.run}")[0], 200)
        code, _headers, body = self.request("GET", f"/runs/{self.run}/stages")
        self.assertEqual((code, body["attempts"][0]["detail"]["error"]),
                         (200, "saw [redacted]"))
        self.assertNotIn(pat, json.dumps(body))

    def test_standalone_scout_ask_pattern_masks_second_ask(self):
        pat = "standalone-scout-pattern-0123456789"
        token = "standalone-action-token"
        token_path = self.root / "token"
        token_path.write_text(token)
        token_path.chmod(0o600)
        self.enterContext(patch.object(
            holophyte.redact, "_environment_values",
            holophyte.redact._environment_values))
        self.seed()
        home_dir = Path(os.environ["HOLOPHYTE_HOME"])
        home_dir.mkdir(parents=True, exist_ok=True)
        (home_dir / "host.toml").write_text(
            f'[[project]]\npath = "{self.target}"\n')
        Project.locate(self.target).config_path.write_text(
            f'[board]\nmode = "native"\nprefix = "KO"\n'
            f'[serve]\nname = "alpha"\nactions = true\n'
            f'token_file = "{token_path}"\n'
            f'[merge]\nprivate_patterns = ["{pat}"]\n')
        with store.open(str(self.db)) as conn:
            s1 = store.scouts.create_scout(conn, 1, "check one", "research", 10)
            store.scouts.end_scout(conn, s1, "done", "finished")
            s2 = store.scouts.create_scout(conn, 1, "check two", "research", 10)
            store.scouts.end_scout(conn, s2, "done", "finished")
        self.start()
        headers = {"Authorization": f"Bearer {token}"}
        with patch("holophyte.scout.scout_sweep.start_scout",
                   return_value="pid 0"):
            code1, _, body1 = self.request(
                "POST", "/actions/scout-message", headers,
                {"scout": s1, "mode": "ask", "text": "first ask"})
            self.assertEqual((code1, body1["ok"], body1["queued"]),
                             (200, True, False), body1)
            code2, _, body2 = self.request(
                "POST", "/actions/scout-message", headers,
                {"scout": s2, "mode": "ask", "text": f"saw {pat}"})
            self.assertEqual((code2, body2["ok"]), (200, True), body2)
        code, _, detail = self.request("GET", f"/scouts/{s2}")
        self.assertEqual((code, detail["thread"][0]["text"]),
                         (200, "saw [redacted]"))
        self.assertNotIn(pat, json.dumps(detail))


class HostSecretsScopeTests(HostServeCase):
    def setUp(self):
        self.enterContext(patch.dict(
            os.environ, {name: "" for name in holophyte.redact.ENV_SECRETS}))
        super().setUp()
        self.projects = {n: Project.locate(p) for n, p in self.paths.items()}
        self.base_configs = {n: self.projects[n].config_path.read_text()
                             for n in self.projects}

    def get(self, path):
        code, body = self.request("GET", path)
        self.assertEqual(code, 200, body)
        return body

    def set_config(self, name, extra=""):
        self.projects[name].config_path.write_text(self.base_configs[name] + extra)

    def codex_binary(self, name):
        body = self.get(f"/projects/{name}/harnesses")
        return next(h["binary"] for h in body["harnesses"] if h["name"] == "codex")

    @contextlib.contextmanager
    def paused_pipeline(self, name="alpha"):
        entered, release = threading.Event(), threading.Event()
        real = holophyte.serve.serve_pipeline.answered
        results = []

        def pause(*args, **kwargs):
            result = real(*args, **kwargs)
            entered.set()
            release.wait(timeout=5)
            return result

        with patch.object(holophyte.serve.serve_pipeline, "answered", pause):
            worker = threading.Thread(
                target=lambda: results.append(
                    self.request("GET", f"/projects/{name}/pipeline")[0]))
            worker.start()
            try:
                self.assertTrue(entered.wait(timeout=5))
                yield
            finally:
                release.set()
                worker.join(timeout=5)
        self.assertEqual((worker.is_alive(), results), (False, [200]))

    def test_harnesses_masks_removed_pattern_still_held_by_pipeline(self):
        pat = "held-harness-pattern-0123456789"
        harness = f'\n[harnesses]\ncodex = "/tmp/{pat}"\n'
        self.set_config("alpha", f'{harness}\n[merge]\nprivate_patterns = ["{pat}"]\n')
        self.set_config("beta", harness)
        self.start()
        with self.paused_pipeline("alpha"):
            self.set_config("alpha", harness)
            body = self.get("/projects/alpha/harnesses")
            codex = next(h for h in body["harnesses"] if h["name"] == "codex")
            self.assertEqual(codex["binary"], "/tmp/[redacted]")
            self.assertNotIn(pat, json.dumps(body))
            self.assertEqual(self.codex_binary("beta"), f"/tmp/{pat}")
        self.assertEqual(self.codex_binary("alpha"), f"/tmp/{pat}")

    def _reexec_with_seed(self):
        if os.environ.get("PYTHONHASHSEED") == "27":
            self.enterContext(patch.object(
                holophyte.redact, "_environment_values", frozenset()))
            return False
        env = {key: value for key, value in os.environ.items()
               if key not in holophyte.redact.ENV_SECRETS}
        env["PYTHONHASHSEED"] = "27"
        subprocess.run(
            [sys.executable, "-m", "unittest",
             f"tests.test_serve_secrets.HostSecretsScopeTests.{self._testMethodName}"],
            check=True, cwd=Path(__file__).resolve().parent.parent, env=env)
        return True

    def test_overlapping_secrets_keep_order_after_run_detail(self):
        if self._reexec_with_seed():
            return
        vals = ("dhif", "hifd", "june", "omega", "beta")
        extra = ('\n[merge]\nprivate_patterns = ["dhif", "hifd"]\n[extra]\n'
                 + "".join(f'k{i}_token = "{v}"\n' for i, v in enumerate(vals)))
        self.set_config("alpha", extra)
        with store.open(str(self.projects["alpha"].store_path)) as conn:
            store.stages.open_stage(conn, 1, "implement", detail={"error": "dhifd"})
        self.start()
        self.get("/projects/alpha/runs/1")
        body = self.get("/projects/alpha/runs/1/stages")
        self.assertEqual(body["attempts"][0]["detail"]["error"], "[redacted]d")

    def test_overlapping_secrets_keep_order_in_pipeline(self):
        if self._reexec_with_seed():
            return
        extra = ('\n[verify]\nalways = ["echo dhifd"]\n'
                 '[merge]\nprivate_patterns = ["hifd", "june"]\n'
                 '[extra]\na_token = "dhif"\nb_token = "hifd"\n')
        self.set_config("alpha", extra)
        self.start()
        body = self.get("/projects/alpha/pipeline")
        verify, = [stage for stage in body["pipeline"]["stages"]
                   if stage["id"] == "verify"]
        self.assertEqual(verify["commands"]["always"], ["echo [redacted]d"])


if __name__ == "__main__":
    unittest.main()
