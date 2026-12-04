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


class HostSecretsScopeTests(HostServeCase):
    def setUp(self):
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

    def test_overlapping_secrets_keep_order_after_run_detail(self):
        if os.environ.get("PYTHONHASHSEED") != "27":
            subprocess.run(
                [sys.executable, "-m", "unittest",
                 "tests.test_serve_secrets.HostSecretsScopeTests."
                 "test_overlapping_secrets_keep_order_after_run_detail"],
                check=True, cwd=Path(__file__).resolve().parent.parent,
                env={**os.environ, "PYTHONHASHSEED": "27"})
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


if __name__ == "__main__":
    unittest.main()
