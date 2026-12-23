"""PR evidence against a real local bare remote."""

import base64
import contextlib
import hashlib
import json
import os
import shlex
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch

from holophyte.loop.gates import InfraFailure
from holophyte.pr import pr_media, pullrequest
from holophyte.review import review_runner
from holophyte.tickets import ticket_template
from tests.test_media_store import CREDS, receiver

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/"
    "x8AAwMCAO+jRZkAAAAASUVORK5CYII="
)


def stat_fields(pid):
    """Fields 3 onward of `pid`'s stat file, or None once it is gone."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return None
    return stat.rpartition(")")[2].split()


def start_time(pid):
    fields = stat_fields(pid)
    return fields[19] if fields else ""


def running(pid, start=None):
    """Whether `pid` is alive: a zombie, a task being reaped (X) or a pid
    reused since `start` is not."""
    fields = stat_fields(pid)
    if fields is None or fields[0] in ("Z", "X", "x"):
        return False
    return start is None or fields[19] == start


class AppendTests(unittest.TestCase):
    def test_evidence_lands_before_either_ticket_footer(self):
        for footer in ("Ticket: KO-1", "Linear: KO-1 (https://linear.app/x)"):
            with self.subTest(footer=footer):
                self.assertEqual(
                    pr_media.append(f"Desc.\n\n{footer}", "## Evidence\n\nshot"),
                    f"Desc.\n\n## Evidence\n\nshot\n\n{footer}")


class MediaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.dict(
            os.environ, HOLOPHYTE_HOME=str(self.root / "state")))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.remote = self.root / "remote.git"
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Test")
        self.git("commit", "-qm", "base", "--allow-empty")
        subprocess.run(["git", "init", "-q", "--bare", str(self.remote)], check=True)
        self.git("remote", "add", "origin", "https://github.com/example/repo.git")
        self.git(
            "config",
            "url." + str(self.remote) + ".insteadOf",
            "https://github.com/example/repo.git",
        )
        self.git("checkout", "-qb", "candidate")
        self.config = {
            "merge": {
                "ui_paths": ["console/src/**"],
                "ui_capture": "python3 capture.py",
            }
        }
        self.target = SimpleNamespace(
            path=self.repo,
            config=lambda: self.config,
            config_path=self.root / "config.toml",
        )

    def test_the_brief_says_which_page_video_to_save_only_with_video_on(self):
        ticket = "# Edit name\n\n## Evidence\n\nDialog open\n"
        for video in (True, False):
            with self.subTest(video=video):
                self.config["merge"]["ui_capture_video"] = video

                brief = pr_media.implementer_brief(self.target, ticket, "KO-9")

                self.assertIn("01: Dialog open", brief)
                self.assertEqual("video().saveAs(" in brief, video)
                self.assertEqual("never save a page opened for sign-in or a "
                                 "session warm-up" in brief, video)

    def test_the_brief_asks_for_step_captions_and_holds_only_with_video_on(self):
        ticket = "# Edit name\n\n## Evidence\n\nDialog open\nName saved\n"
        for video in (True, False):
            with self.subTest(video=video):
                self.config["merge"]["ui_capture_video"] = video

                brief = pr_media.implementer_brief(self.target, ticket, "KO-9")

                self.assertIn("02: Name saved", brief)
                for asked in ("test.step('NN state')", "showActions",
                              "showChapter('NN state')", "waitForTimeout(1500)"):
                    self.assertEqual(asked in brief, video, asked)

    def git(self, *args):
        return subprocess.check_output(
            ["git", *args], cwd=self.repo, stderr=subprocess.STDOUT, text=True
        ).strip()

    def candidate(self, path="console/src/App.tsx", script=None):
        file = self.repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("changed")
        (self.repo / "capture.py").write_text(
            script
            or "import os, sys\nfrom pathlib import Path\n"
            'assert "HOLOPHYTE_EVIDENCE_STATES" not in os.environ\n'
            'Path("captured").touch()\n'
            f'Path(sys.argv[1], "screen.png").write_bytes({PNG!r})\n'
        )
        self.git("add", ".")
        self.git("commit", "-qm", "candidate")

    def open(self, private=False, error=None, ticket=""):
        with (
            patch(
                "holophyte.loop.implement._timed",
                return_value=("TITLE: A screen\nDescription.", False),
            ),
            patch("holophyte.pr.pr_media.repo_is_private", return_value=private,
                  side_effect=error) as visibility,
            patch("holophyte.pr.pullrequest.ledger") as ledger,
            patch("holophyte.pr.github.open_pull_request", return_value=None),
            patch("holophyte.pr.github.create_pull_request",
                  return_value="url") as create,
            patch("holophyte.pr.github.origin_url",
                  return_value="https://github.com/example/repo.git"),
        ):
            title, text = pullrequest._prepare_pr(
                self.target,
                None,
                None,
                "KO-505",
                "task",
                "candidate",
                ticket,
                1,
                self.repo,
                monotonic(),
                30,
            )
            pullrequest._push_and_open(
                self.target, None, None, "candidate", title, text, 1
            )
        self.visibility = visibility
        self.ledger = ledger
        return create.call_args.args[3]

    def stub_capture_runner(self):
        runner = self.root / "factory" / "holophyte" / "capture_playwright.py"
        runner.parent.mkdir(parents=True)
        runner.write_text("")
        self.enterContext(patch.object(review_runner, "ROOT", runner.parent.parent))
        return runner.resolve()

    def test_isolated_capture_publishes_from_worktree(self):
        import shlex

        from holophyte.config.project import state_dir
        from holophyte.isolation import launcher
        self.config['agents'] = {'implementer_isolation': 'container'}
        capture_source = self.root / 'capture.env'
        capture_source.write_text('CAPTURE_KEY=sentinel-capture\nOTHER=sentinel-other\n')
        self.config['merge'].update(capture_env_source=str(capture_source),
                                    capture_env_allow=['CAPTURE_KEY'],
                                    ui_capture_dir='.holophyte-capture')
        self.candidate()
        worktree = self.root / 'task'
        self.git('worktree', 'add', '-qb', 'task', str(worktree))
        self.repo = worktree
        states = ['Dialog open', 'Saved']
        runner = self.stub_capture_runner()

        def capture(argv, cwd, timeout, *, env):
            mounts = [argv[i + 1] for i, v in enumerate(argv) if v == '--volume']
            self.assertEqual(len(mounts), 3)
            cache, cache_destination, _ = mounts[1].split(':')
            self.assertEqual(cache_destination, launcher.CACHE)
            self.assertTrue(Path(cache).is_relative_to(
                state_dir(self.target.path).resolve()))
            self.assertEqual(mounts[2], f'{runner}:{runner}:ro')
            source, destination, mode = mounts[0].split(':')
            workspace = Path(source).resolve()
            self.assertTrue(workspace.is_dir())
            self.assertTrue(workspace.is_relative_to(
                state_dir(self.target.path).resolve()))
            self.assertNotEqual(workspace, self.repo.resolve())
            self.assertEqual(Path(cwd).resolve(), workspace)
            self.assertEqual((destination, mode), ('/workspace', 'rw'))
            self.assertEqual(argv[-3:-1], ['/bin/sh', '-c'])
            script = shlex.split(argv[-1])
            self.assertEqual(script[:2], ['python3', 'capture.py'])
            relative_output = Path(script[-1]).relative_to('/workspace')
            output = workspace / relative_output
            self.assertEqual(env['HOLOPHYTE_TICKET'], 'KO-530')
            self.assertEqual(env['HOLOPHYTE_CAPTURE_DIR'], '.holophyte-capture')
            self.assertEqual(env['HOLOPHYTE_EVIDENCE_STATES'], '\n'.join(states))
            self.assertNotIn('MEDIA_SECRET', env)
            self.assertIn('--env=CAPTURE_KEY', argv)
            self.assertNotIn('sentinel-capture', ' '.join(argv))
            self.assertEqual(env['CAPTURE_KEY'], 'sentinel-capture')
            self.assertNotIn('OTHER', env)
            host_image = self.repo / relative_output / '01-dialog.png'
            self.assertEqual(self.git('check-ignore', str(host_image)),
                             str(host_image))
            (output / '01-dialog.png').write_bytes(PNG)
            self.assertFalse(host_image.exists())
            return 0, ''

        with (patch.object(launcher, 'image_ready'),
              patch.object(launcher.review_runner, '_remove_container'),
              patch.object(launcher, 'run_capped', side_effect=capture) as run,
              patch.dict(os.environ, MEDIA_SECRET='host-only'),
              patch('holophyte.pr.github.origin_url',
                    return_value='https://github.com/example/repo.git'),
              patch.object(pr_media, 'repo_is_private', return_value=False)):
            section = pr_media.prepare(self.target, self.repo, 'KO-530',
                                       evidence_states=states)
        run.assert_called_once()
        self.assertNotIn('CAPTURE_KEY', launcher.environment(self.target))
        self.assertIn('Dialog open — captured', section)
        self.assertEqual(subprocess.check_output(
            ['git', '--git-dir', str(self.remote), 'show',
             'pr-media/KO-530:01-dialog.png']), PNG)
        self.assertFalse(list(self.repo.glob('.holophyte-capture-*')))

    def test_readonly_capture_is_rejected_at_startup(self):
        from holophyte.config.checks import check_config

        self.config['agents'] = {
            'implementer_isolation': {'backend': 'container', 'writable': False}}
        with self.assertRaisesRegex(SystemExit, 'ui_capture.*writable'):
            check_config(self.target)
        self.config.pop('merge')
        check_config(self.target)
        self.config['agents']['implementer_isolation']['backend'] = 'none'
        self.config['merge'] = {'ui_paths': ['console/**'], 'ui_capture': 'capture'}
        check_config(self.target)

    def test_capture_receipt_changes_with_execution_route(self):
        self.candidate()
        agents = self.config.setdefault('agents', {})
        changes = [
            {'implementer_isolation': 'container'},
            {'implementer_image': 'capture-runtime:2'},
            {'implementer_isolation': {'backend': 'container', 'memory': '8g'}},
            {'implementer_credential': {'env': 'CAPTURE_KEY'}},
        ]
        with patch.object(pr_media, '_produce',
                          return_value=('capture failed', '')) as produce:
            pr_media.prepare(self.target, self.repo, 'KO-530')
            for number, change in enumerate(changes, 2):
                with self.subTest(change=change):
                    agents.update(change)
                    pr_media.prepare(self.target, self.repo, 'KO-530')
                    self.assertEqual(produce.call_count, number)
                    pr_media.prepare(self.target, self.repo, 'KO-530')
                    self.assertEqual(produce.call_count, number)

    def test_capture_receipt_tracks_allowed_environment_without_exposing_values(self):
        self.enterContext(patch('holophyte.redact._environment_values', frozenset()))
        self.candidate()
        source = self.root / 'capture.env'
        source.write_text('ALLOWED=first-secret\nEXCLUDED=one\n')
        self.config['agents'] = {'implementer_isolation': 'container'}
        self.config['worktree'] = {'env_source': str(source), 'env_allow': ['ALLOWED']}
        with patch.object(pr_media, '_produce',
                          return_value=('evidence', '')) as produce:
            pr_media.prepare(self.target, self.repo, 'KO-530')
            source.write_text('EXCLUDED=two\nALLOWED=first-secret\n')
            pr_media.prepare(self.target, self.repo, 'KO-530')
            self.assertEqual(produce.call_count, 1)
            source.write_text('ALLOWED=second-secret\nEXCLUDED=two\n')
            pr_media.prepare(self.target, self.repo, 'KO-530')
            self.assertEqual(produce.call_count, 2)
        git_dir = Path(self.git('rev-parse', '--absolute-git-dir'))
        receipts = list(git_dir.glob('pr-media-*.txt'))
        self.assertEqual(len(receipts), 2)
        for receipt in receipts:
            self.assertNotIn('secret', receipt.name + receipt.read_text())

    def test_host_capture_preserves_popen_call(self):
        from unittest.mock import ANY
        self.config['merge']['ui_capture_dir'] = '.holophyte-capture'
        for agents in ({}, {'implementer_isolation': 'none'}):
            self.config['agents'] = agents
            with (patch.object(pr_media.subprocess, 'Popen') as popen,
                  patch.object(pr_media.os, 'killpg',
                               side_effect=ProcessLookupError)):
                popen.return_value.wait.return_value = 0
                error = pr_media._capture('python3 capture.py', self.repo, self.root,
                                          'KO-530', ['Open'], project=self.target)
            self.assertEqual(error, '')
            popen.assert_called_once_with(
                ['python3', 'capture.py', str(self.root)], cwd=self.repo,
                env=dict(os.environ, HOLOPHYTE_TICKET='KO-530',
                         HOLOPHYTE_CAPTURE_DIR='.holophyte-capture',
                         HOLOPHYTE_EVIDENCE_STATES='Open'),
                stdin=subprocess.DEVNULL, stdout=ANY, stderr=ANY,
                start_new_session=True)
            popen.return_value.wait.assert_called_once_with(timeout=300)

    def test_host_capture_adds_only_allowed_capture_environment(self):
        from unittest.mock import ANY
        source = self.root / 'capture.env'
        source.write_text('CAPTURE_KEY=sentinel-capture\nOTHER=sentinel-other\n')
        self.config['merge'].update(capture_env_source=str(source),
                                    capture_env_allow=['CAPTURE_KEY'])
        with (patch.dict(os.environ),
              patch.object(pr_media.subprocess, 'Popen') as popen,
              patch.object(pr_media.os, 'killpg', side_effect=ProcessLookupError)):
            os.environ.pop('CAPTURE_KEY', None)
            os.environ.pop('OTHER', None)
            popen.return_value.wait.return_value = 0
            error = pr_media._capture('python3 capture.py', self.repo, self.root,
                                      'KO-530', [], project=self.target)
            self.assertNotIn('CAPTURE_KEY', os.environ)
            popen.assert_called_once_with(
                ['python3', 'capture.py', str(self.root)], cwd=self.repo,
                env=dict(os.environ, CAPTURE_KEY='sentinel-capture',
                         HOLOPHYTE_TICKET='KO-530',
                         HOLOPHYTE_CAPTURE_DIR='e2e/capture'),
                stdin=subprocess.DEVNULL, stdout=ANY, stderr=ANY,
                start_new_session=True)
        self.assertEqual(error, '')

    def test_ticket_states_reach_capture_and_review(self):
        from holophyte.review.briefs import evidence_brief

        self.config["merge"]["mode"] = "pr"
        states = ["Guest rename dialog open", "Guest renamed"]
        self.candidate(script="import os, sys\nfrom pathlib import Path\n"
                       'assert os.environ["HOLOPHYTE_TICKET"] == "KO-522"\n'
                       'assert os.environ["HOLOPHYTE_EVIDENCE_STATES"] == '
                       f'{chr(10).join(states)!r}\n'
                       f'Path(sys.argv[1], "01-first.png").write_bytes({PNG!r})\n')
        with (
            patch("holophyte.pr.pr_media.repo_is_private", return_value=False),
            patch("holophyte.pr.github.origin_url",
                  return_value="https://github.com/example/repo.git"),
        ):
            section = pr_media.prepare(self.target, self.repo, "KO-522",
                                       evidence_states=states)
            prompt = evidence_brief(self.target, self.repo, "KO-522",
                                    evidence_states=states)
        self.assertIn("![Guest rename dialog open]", section)
        for line in ("Guest rename dialog open — captured",
                     "Guest renamed — not captured"):
            self.assertIn(line, section)
            self.assertIn(line, prompt)

    def test_capture_brief_names_directory_and_flow_requirement(self):
        from holophyte.loop.implement import _capture_brief

        body = "## Evidence\n\nDialog open\nName saved\n"
        brief = _capture_brief(self.target, body, "KO-7")
        self.assertIn("e2e/capture", brief)
        self.assertIn("01: Dialog open\n02: Name saved", brief)
        self.assertIn("NN-slug.png", brief)
        self.assertIn("recording", brief)
        foreground = ("Run `python3 capture.py` in the foreground until it "
                      "exits, never in the background, and open each "
                      "NN-slug.png before ending the turn.")
        self.assertIn(foreground, brief)
        ui_only = ("Capture only UI states as images: test or terminal "
                   "output never becomes an image.")
        self.assertIn(ui_only, brief)
        self.assertNotIn("KO-7", brief)
        self.assertNotIn("commit", brief)
        self.config["merge"]["ui_capture_dir"] = "tests/screens"
        self.assertIn("tests/screens", _capture_brief(self.target, body, "KO-7"))
        self.assertEqual(
            _capture_brief(self.target, "No evidence section", "KO-7"), "")
        self.config["merge"].update(ui_capture_dir=".holophyte-capture",
                                    ui_capture_local=True)
        local = _capture_brief(self.target, body, "KO-7")
        self.assertIn("`.holophyte-capture/KO-7.capture.ts`", local)
        self.assertIn("never committed", local)
        self.assertIn(foreground, local)
        self.assertIn(ui_only, local)
        self.assertIn("01: Dialog open\n02: Name saved", local)
        self.assertIn("NN-slug.png", local)

    def test_local_capture_brief_makes_the_spec_the_only_uncommitted_copy(self):
        ticket = "# Edit name\n\n## Evidence\n\nDialog open\n"
        only_copy = ("It is the only copy: no capture spec or capture output is"
                     " committed, and no copy of the spec is kept anywhere else"
                     " in the tree.")
        self.config["merge"]["ui_capture_local"] = True
        local = pr_media.implementer_brief(self.target, ticket, "KO-7")
        self.config["merge"]["ui_capture_local"] = False
        tracked = pr_media.implementer_brief(self.target, ticket, "KO-7")

        self.assertIn("Write the capture spec `e2e/capture/KO-7.capture.ts`", local)
        self.assertIn(only_copy, local)
        self.assertTrue(tracked.startswith(
            "\n\nAdd or update a capture script under `e2e/capture` for this"
            " ticket, runnable by `python3 capture.py`. Produce one image"))
        self.assertNotIn("copy", tracked)

    def test_bucket_precedes_git_publishers_and_keeps_credentials_out_of_ledger(self):
        self.config["merge"]["media_repo"] = "example/media"
        self.candidate(script="import sys\nfrom pathlib import Path\n"
                       'for name in ("a.png", "b screen.png", "flow.webm"):\n'
                       ' Path(sys.argv[1], name).write_bytes(b"evidence")\n')
        with receiver() as (endpoint, requests), patch.dict(os.environ, CREDS):
            self.config["merge"]["media_bucket"] = {
                "endpoint": endpoint, "bucket": "evidence",
                "public_base": "https://media.example.invalid", "retention_days": 30}
            with patch("holophyte.pr.pr_media._push") as push, patch(
                    "holophyte.pr.pr_media._push_repo") as push_repo:
                body = self.open()
            push.assert_not_called()
            push_repo.assert_not_called()
        self.assertEqual(len(requests), 3)
        for _, path, _, _ in requests:
            self.assertRegex(path.rsplit("/", 1)[0],
                             r"^/evidence/repo/KO-505/[A-Za-z0-9_-]{22}$")
        for method, path, headers, data in requests:
            self.assertEqual(method, "PUT")
            self.assertEqual(data, b"evidence")
            self.assertIn("/auto/s3/aws4_request", headers["Authorization"])
            self.assertIn("https://media.example.invalid"
                          + path[len("/evidence"):], body)
            self.assertIn("image/png" if path.endswith(".png") else "video/webm",
                          headers["Content-Type"])
        self.visibility.assert_not_called()
        self.assertIn("expires after 30 days", body)
        for value in CREDS.values():
            self.assertNotIn(value, body + str(self.ledger.call_args_list))

    def test_bucket_gives_each_file_a_path_and_names_no_expiry_unset(self):
        self.candidate(script="import sys\nfrom pathlib import Path\n"
                       'for name in ("01-landing.png", "02-home.png"):\n'
                       ' Path(sys.argv[1], name).write_bytes(b"evidence")\n')
        self.config["merge"]["media_bucket"] = {
            "endpoint": "https://objects.example.invalid", "bucket": "evidence",
            "public_base": "https://media.example.invalid"}
        keys = []

        def upload(config, key, file):
            keys.append(key)
            return f"https://media.example.invalid/{key}"

        with patch("holophyte.pr.pr_media.media_store.upload", side_effect=upload):
            body = self.open()
        self.assertEqual(len(keys), 2)
        first, second = (key.rsplit("/", 1)[0] for key in keys)
        self.assertEqual(first.split("/")[:2], ["repo", "KO-505"])
        self.assertEqual(second.split("/")[:2], ["repo", "KO-505"])
        self.assertNotEqual(first.split("/")[2], second.split("/")[2])
        self.assertFalse(second.startswith(first + "/") or second == first)
        self.assertFalse(first.startswith(second + "/"))
        self.assertIn("Media lives in an object bucket.", body)
        self.assertNotIn("operator", body)
        self.assertNotIn("expires", body)

    def test_missing_bucket_credentials_reach_evidence_and_review_without_http(self):
        from holophyte.review.briefs import evidence_brief

        states = ["Rename dialog open", "Name saved"]
        ticket = "## Evidence\n\n" + "\n".join(states)
        self.candidate(script="import sys\nfrom pathlib import Path\n"
                       f'Path(sys.argv[1], "01-dialog.png").write_bytes({PNG!r})\n')
        self.config["merge"].update(mode="pr", media_bucket={
            "endpoint": "https://objects.example.invalid", "bucket": "evidence",
            "public_base": "https://media.example.invalid"})
        for index, missing in enumerate((tuple(CREDS), (tuple(CREDS)[1],))):
            with self.subTest(missing=missing), patch.dict(os.environ, CREDS), patch(
                    "holophyte.media_store.urlopen") as request:
                for name in missing:
                    os.environ.pop(name, None)
                # Each candidate needs a fresh receipt; review and PR share it.
                self.git("commit", "-qm", f"candidate {index}", "--allow-empty")
                brief = evidence_brief(self.target, self.repo, "KO-505", states)
                body = self.open(ticket=ticket)
                for state in states:
                    self.assertIn(f"{state} — not captured", body)
                    self.assertIn(f"{state} — not captured", brief)
                request.assert_not_called()
                failure = next(line for line in body.splitlines()
                               if "failed to publish evidence to media bucket" in line)
                self.assertIn(missing[0], failure)
                self.assertIn(failure, brief)
                self.assertIn("## Evidence", body)
                for value in CREDS.values():
                    self.assertNotIn(value, body + brief)

    def test_caps_drop_oversized_files_and_videos_before_images(self):
        self.config["merge"].update(media_max_file_mb=1, media_max_total_mb=2)
        self.candidate(script="import sys\nfrom pathlib import Path\n"
                       'for name, size in [("z.png", 1048576), ("y.png", 1048576),'
                       ' ("a.webm", 1048576), ("b.mp4", 524288),'
                       ' ("huge.png", 1048577)]:\n'
                       ' Path(sys.argv[1], name).write_bytes(b"x" * size)\n')
        body = self.open()
        self.assertIn("Dropped `huge.png`: exceeds media_max_file_mb (1 MB).", body)
        self.assertIn("Dropped `a.webm`: exceeds media_max_total_mb (2 MB).", body)
        self.assertIn("Dropped `b.mp4`: exceeds media_max_total_mb (2 MB).", body)
        names = subprocess.check_output(
            ["git", "--git-dir", str(self.remote), "ls-tree", "--name-only",
             "pr-media/KO-505"], text=True).splitlines()
        self.assertEqual(names, ["y.png", "z.png"])

    def test_changed_caps_invalidate_receipt_and_all_dropped_skip_publish(self):
        self.candidate()
        self.assertIn("![screen.png]", self.open())
        self.config["merge"]["media_max_total_mb"] = 0.000001
        with patch("holophyte.pr.pr_media._push") as push:
            body = self.open()
        push.assert_not_called()
        self.assertIn("Dropped `screen.png`: exceeds media_max_total_mb", body)
        self.assertIn("No media remains", body)
        self.assertNotIn("![screen.png]", body)

    def test_image_body_and_orphan_remote_branch(self):
        self.candidate()
        body = self.open()
        self.assertIn("## Evidence", body)
        self.assertIn(
            "![screen.png](https://raw.githubusercontent.com/"
            "example/repo/pr-media/KO-505/screen.png)",
            body,
        )
        self.assertLess(body.index("## Evidence"), body.index("Linear:"))
        self.visibility.assert_called_once_with(self.target)
        self.assertIn("public", self.ledger.call_args.args[4])
        self.assertIn("raw host", self.ledger.call_args.args[4])
        data = subprocess.check_output(
            ["git", "--git-dir", str(self.remote), "show", "pr-media/KO-505:screen.png"]
        )
        self.assertEqual(data, PNG)
        parents = subprocess.check_output(
            [
                "git",
                "--git-dir",
                str(self.remote),
                "rev-list",
                "--count",
                "pr-media/KO-505",
            ],
            text=True,
        )
        self.assertEqual(parents.strip(), "1")

    def media_remote(self):
        remote = self.root / "media.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "evidence",
                        str(remote)], check=True)
        self.git("push", str(remote), "main:evidence")
        config = self.root / "gitconfig"
        config.write_text(
            '[user]\n name = Test\n email = test@example.invalid\n'
            f'[url "{remote}"]\n'
            ' insteadOf = https://github.com/example/media.git\n')
        self.enterContext(patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(config)}))
        self.enterContext(
            patch("holophyte.pr.pr_media.shutil.which", return_value=None)
        )
        self.enterContext(patch("holophyte.pr.github.token_from_env",
                                return_value="test-token"))
        self.config["merge"]["media_repo"] = "example/media"
        return remote

    def test_separate_media_repository_and_visibility(self):
        remote = self.media_remote()
        self.candidate(script="import sys\nfrom pathlib import Path\n"
                       f'Path(sys.argv[1], "01-name.png").write_bytes({PNG!r})\n'
                       f'Path(sys.argv[1], "02-name.png").write_bytes({PNG!r})\n')
        for private in (False, True):
            with self.subTest(private=private):
                if private:
                    self.git("commit", "--allow-empty", "-qm", "retry")
                body = self.open(private=private)
                self.visibility.assert_called_once_with(self.target, "example/media")
                for name in ("01-name.png", "02-name.png"):
                    data = subprocess.check_output(
                        ["git", "--git-dir", str(remote), "show",
                         f"evidence:KO-505/{name}"])
                    self.assertEqual(data, PNG)
                    prefix = ("https://github.com/example/media/blob/" if private
                              else "https://raw.githubusercontent.com/example/media/")
                    suffix = "?raw=true" if private else ""
                    self.assertIn(f"{prefix}evidence/KO-505/{name}{suffix}", body)
                self.assertIn("example/media", body)
                self.assertEqual(subprocess.check_output(
                    ["git", "--git-dir", str(self.remote), "for-each-ref",
                     "--format=%(refname) %(objectname)"], text=True),
                    f"refs/heads/candidate {self.git('rev-parse', 'HEAD')}\n")

    def test_separate_media_retries_a_concurrent_push(self):
        remote = self.media_remote()
        self.candidate()
        run = subprocess.run
        pushes = []

        def race(args, **kwargs):
            if args[:3] == ["git", "push", "--porcelain"]:
                pushes.append(args)
                if len(pushes) == 1:
                    other = self.root / "other"
                    run(["git", "clone", "-q", str(remote), str(other)], check=True)
                    (other / "KO-other").write_text("concurrent evidence")
                    run(["git", "add", "."], cwd=other, check=True)
                    run(["git", "commit", "-qm", "other evidence"],
                        cwd=other, check=True)
                    run(["git", "push", "-q"], cwd=other, check=True)
            return run(args, **kwargs)

        with patch("holophyte.pr.pr_media.subprocess.run", side_effect=race):
            body = self.open()
        self.assertEqual(len(pushes), 2)
        self.assertIn("example/media/evidence/KO-505/screen.png", body)
        self.assertEqual(subprocess.check_output(
            ["git", "--git-dir", str(remote), "show", "HEAD:KO-other"]),
            b"concurrent evidence")
        self.assertEqual(subprocess.check_output(
            ["git", "--git-dir", str(remote), "show", "HEAD:KO-505/screen.png"]),
            PNG)

    def test_separate_media_push_failure_does_not_fall_back(self):
        remote = self.media_remote()
        hook = remote / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        self.candidate()
        body = self.open()
        self.assertIn("failed to publish evidence", body)
        self.assertIn("example/media", body)
        self.assertEqual(subprocess.check_output(
            ["git", "--git-dir", str(self.remote), "for-each-ref",
             "--format=%(refname) %(objectname)"], text=True),
            f"refs/heads/candidate {self.git('rev-parse', 'HEAD')}\n")
        self.assertEqual(subprocess.check_output(
            ["git", "--git-dir", str(remote), "ls-tree", "-r", "HEAD"],
            text=True), "")

    def test_private_images_and_cached_visibility_note(self):
        self.candidate(script="import sys\nfrom pathlib import Path\n"
                       'Path(sys.argv[1], "first.png").write_bytes(b"png")\n'
                       'Path(sys.argv[1], "second screen.png").write_bytes(b"png")\n')
        with patch("holophyte.pr.github.origin_url",
                   return_value="https://github.com/example/repo.git"), patch(
                       "holophyte.pr.pr_media.repo_is_private",
                       return_value=True) as visibility:
            pr_media.prepare(self.target, self.repo, "KO-505")
        body = self.open(private=True)
        visibility.assert_called_once_with(self.target)
        self.visibility.assert_not_called()
        self.assertIn("https://github.com/example/repo/blob/"
                      "pr-media/KO-505/first.png?raw=true", body)
        self.assertIn("https://github.com/example/repo/blob/"
                      "pr-media/KO-505/second%20screen.png?raw=true", body)
        self.assertNotIn("raw.githubusercontent.com", body)
        self.assertIn("private", self.ledger.call_args.args[4])

    def test_failed_visibility_uses_blob_and_records_failure(self):
        self.candidate()
        body = self.open(error=InfraFailure("unavailable"))
        self.assertIn("![screen.png](https://github.com/example/repo/blob/"
                      "pr-media/KO-505/screen.png?raw=true)", body)
        self.visibility.assert_called_once_with(self.target)
        self.ledger.assert_called_once()
        self.assertIn("visibility read failed", self.ledger.call_args.args[4])
        self.assertIn("blob", self.ledger.call_args.args[4])

    def test_legacy_receipt_is_regenerated_for_private_repository(self):
        self.candidate()
        # Freeze the pre-KO-512 cache format to reproduce an upgrade retry.
        legacy_identity = [self.git("rev-parse", "HEAD", "main"), "KO-505",
                           ["console/src/**"], "python3 capture.py",
                           "https://github.com/example/repo.git"]
        legacy_key = hashlib.sha256(json.dumps(legacy_identity).encode()).hexdigest()
        receipt = Path(self.git("rev-parse", "--absolute-git-dir")) / (
            f"pr-media-{legacy_key}.txt")
        receipt.write_text("## Evidence\n\n![screen.png](https://raw.githubusercontent.com/"
                           "example/repo/pr-media/KO-505/screen.png)")

        body = self.open(private=True)

        self.assertIn("![screen.png](https://github.com/example/repo/blob/"
                      "pr-media/KO-505/screen.png?raw=true)", body)
        self.assertNotIn("raw.githubusercontent.com", body)
        self.visibility.assert_called_once_with(self.target)
        self.assertTrue((self.repo / "captured").exists())
        self.assertIn("private", self.ledger.call_args.args[4])
        self.assertEqual(self.open(private=True), body)
        self.visibility.assert_not_called()

    def test_evidence_names_the_candidate_it_captured(self):
        self.candidate()
        body = self.open()
        section = body[body.index("## Evidence"):].split("\n\n")
        self.assertEqual(section[1],
                         f"Captured at {self.git('rev-parse', 'HEAD')[:12]}")

    def test_non_ui_and_unconfigured_do_not_capture(self):
        self.candidate("holophyte/loop/loop.py")
        self.assertNotIn("## Evidence", self.open())
        self.assertFalse((self.repo / "captured").exists())
        self.candidate()
        self.config = {}
        self.assertEqual(self.open(), "Description.\n\nLinear: KO-505")
        self.assertFalse((self.repo / "captured").exists())

    def test_ticket_declaring_no_ui_change_is_not_captured(self):
        self.candidate()
        ticket = '+++\nui_change = "none"\n+++\n# Backend route\n\nDescription.\n'
        body = self.open(ticket=ticket)
        self.assertNotIn("## Evidence", body)
        self.assertFalse((self.repo / "captured").exists())

    def test_review_round_prompt_explains_skipped_capture_for_non_ui_change(self):
        from holophyte.loop.review_round import round_prompt

        self.config["merge"]["mode"] = "pr"
        self.candidate("holophyte/loop/loop.py")
        ticket = "# Backend fix\n\n## Evidence\n\nDialog open\n"
        base = self.git("rev-parse", "main")
        head = self.git("rev-parse", "HEAD")

        prompt = round_prompt(self.target, 1, "KO-505", self.repo, base, head,
                              ticket, "echo ok", [], "standard", True, "ok")

        self.assertFalse((self.repo / "captured").exists())
        self.assertIn("no capture was taken", prompt)
        self.assertIn("the change touches no UI path", prompt)
        self.assertIn("does not count against the candidate", prompt)
        self.assertNotIn("## Evidence\n\nCaptured at", prompt)

    def test_failed_capture_counts_against_candidate_in_both_prompts(self):
        from holophyte.loop.adjudicate import adjudication_prompt
        from holophyte.loop.review_round import round_prompt

        self.config["merge"]["mode"] = "pr"
        self.candidate(script="raise SystemExit(7)")
        ticket = "# UI fix\n\n## Evidence\n\nDialog open\n"
        base = self.git("rev-parse", "main")
        head = self.git("rev-parse", "HEAD")

        review_prompt = round_prompt(
            self.target, 1, "KO-505", self.repo, base, head,
            ticket, "echo ok", [], "standard", True, "ok")
        adjudicate_prompt = adjudication_prompt(
            self.target, 1, "KO-505", self.repo, head,
            ticket, "echo ok", [], True, "ok")

        for prompt in (review_prompt, adjudicate_prompt):
            self.assertIn("The UI capture failed (exit 7).", prompt)
            self.assertIn("- Dialog open — not captured", prompt)
            self.assertIn("A state marked not captured, or a capture that "
                          "failed, counts against the candidate", prompt)
        self.assertIn("report it as a review finding", review_prompt)
        self.assertNotIn("report it as a review finding", adjudicate_prompt)

    def test_legacy_ticket_declaring_no_ui_change_is_not_refreshed_or_briefed(self):
        from holophyte.review.briefs import evidence_brief

        self.config["merge"]["mode"] = "pr"
        self.candidate()
        parsed = ticket_template.parse(
            "# Backend route\n\n## What / Why / How\n\n**What:** a route\n"
            "**UI change:** none\n")
        refreshed = pr_media.refresh(self.target, self.repo, "KO-505", "",
                                     ui_change=parsed.ui_change)
        brief = evidence_brief(self.target, self.repo, "KO-505",
                               ui_change=parsed.ui_change)
        self.assertIsNone(refreshed)
        self.assertNotIn("## Evidence", brief)
        self.assertFalse((self.repo / "captured").exists())

    def test_declared_ui_change_or_listed_evidence_is_captured(self):
        self.candidate(script="from pathlib import Path\nimport sys\n"
                       'Path("captured").touch()\n'
                       f'Path(sys.argv[1], "01-a.png").write_bytes({PNG!r})\n')
        tickets = {
            "minor": '+++\nui_change = "minor"\n+++\n# A screen\n',
            "none with evidence": '+++\nui_change = "none"\n\n[[evidence]]\n'
                                  'file = "01-a.png"\nstate = "the dialog open"\n'
                                  '+++\n# A screen\n'}
        for name, ticket in tickets.items():
            with (self.subTest(name), patch("holophyte.pr.pr_media.repo_is_private",
                                            return_value=False),
                  patch("holophyte.pr.github.origin_url",
                        return_value="https://github.com/example/repo.git")):
                (self.repo / "captured").unlink(missing_ok=True)
                parsed = ticket_template.parse(ticket)
                section = pr_media.prepare(
                    self.target, self.repo, "KO-505",
                    evidence_states=parsed.evidence_states,
                    evidence_files=parsed.evidence_files,
                    ui_change=parsed.ui_change)
                self.assertTrue(section.startswith("## Evidence"))
                self.assertTrue((self.repo / "captured").exists())

    def test_failed_or_empty_capture_still_opens(self):
        for script, expected in [
            ("raise SystemExit(7)", "failed"),
            ("pass", "produced no"),
        ]:
            with self.subTest(expected):
                self.candidate(script=script)
                body = self.open()
                self.assertIn("## Evidence", body)
                self.assertIn(expected, body)

    def test_retry_replaces_media_and_video_is_a_link(self):
        self.candidate()
        self.open()
        self.candidate(
            script="import sys\nfrom pathlib import Path\n"
            'Path(sys.argv[1], "flow.mp4").write_bytes(b"video")\n'
        )
        body = self.open()
        self.assertIn("[flow.mp4](https://github.com/example/repo/blob/"
                      "pr-media/KO-505/flow.mp4?raw=true)", body)
        self.assertNotIn("![flow.mp4]", body)
        names = subprocess.check_output(
            [
                "git",
                "--git-dir",
                str(self.remote),
                "ls-tree",
                "--name-only",
                "pr-media/KO-505",
            ],
            text=True,
        )
        self.assertEqual(names.strip(), "flow.mp4")

    def test_video_key_alone_sets_the_capture_switch_and_recaptures(self):
        self.candidate(
            script="import os, sys\nfrom pathlib import Path\n"
            'video = os.environ.get("HOLOPHYTE_CAPTURE_VIDEO")\n'
            'with open("switches", "a") as file:\n'
            ' file.write(f"{video}\\n")\n'
            f'Path(sys.argv[1], "01-a.png").write_bytes({PNG!r})\n'
            'if video == "1":\n'
            ' Path(sys.argv[1], "flow.webm").write_bytes(b"video")\n'
        )

        def evidence():
            with (patch("holophyte.pr.pr_media.repo_is_private", return_value=False),
                  patch("holophyte.pr.github.origin_url",
                        return_value="https://github.com/example/repo.git")):
                return pr_media.prepare(self.target, self.repo, "KO-505")

        self.enterContext(patch.dict(os.environ, HOLOPHYTE_CAPTURE_VIDEO="1"))
        section = evidence()
        self.assertIn("![01-a.png]", section)
        self.assertNotIn("flow.webm", section)
        self.assertEqual((self.repo / "switches").read_text(), "None\n")

        self.config["merge"]["ui_capture_video"] = True
        section = evidence()
        self.assertEqual((self.repo / "switches").read_text(), "None\n1\n")
        self.assertIn("[flow.webm](https://github.com/example/repo/blob/"
                      "pr-media/KO-505/flow.webm?raw=true)", section)
        self.assertNotIn("![flow.webm]", section)

    def test_timeout_opens_with_missing_evidence(self):
        self.candidate(script="import time; time.sleep(30)")
        with patch("holophyte.pr.pr_media.CAPTURE_TIMEOUT", 0.05):
            self.assertIn("timed out", self.open())

    def test_timed_out_capture_runs_its_term_handler(self):
        marker = self.root / "released"
        self.candidate()
        (self.repo / "capture.sh").write_text(
            f"trap 'touch {marker}; exit 0' TERM\nsleep 30 & wait\n")
        self.config["merge"]["ui_capture"] = "sh capture.sh"
        with patch("holophyte.pr.pr_media.CAPTURE_TIMEOUT", 0.5):
            body = self.open()
        self.assertTrue(marker.exists())
        self.assertIn("The UI capture timed out", body)

    def test_capture_ignoring_term_is_killed_after_the_grace(self):
        self.candidate()
        (self.repo / "capture.sh").write_text("trap '' TERM\nsleep 30\n")
        self.config["merge"]["ui_capture"] = "sh capture.sh"
        started = monotonic()
        with (patch("holophyte.pr.pr_media.CAPTURE_TIMEOUT", 0.5),
              patch("holophyte.pr.pr_media.CAPTURE_GRACE", 0.5)):
            body = self.open()
        self.assertLess(monotonic() - started, 15)
        self.assertIn("The UI capture timed out", body)

    def leave_child(self, trap):
        """A capture that starts a child running `trap`, then exits 0."""
        pidfile = self.root / "child.pid"
        (self.repo / "child.sh").write_text(
            f"{trap}\necho $$ > {pidfile}.tmp\nmv {pidfile}.tmp {pidfile}\n"
            "sleep 30 & wait\n")
        (self.repo / "capture.sh").write_text(
            f"sh child.sh &\nwhile [ ! -s {pidfile} ]; do sleep 0.01; done\n"
            "exit 0\n")
        return pidfile

    def child_pid(self, pidfile):
        pid = int(pidfile.read_text())
        start = start_time(pid)
        self.addCleanup(self.kill_child, pid, start)
        return pid, start

    def kill_child(self, pid, start):
        with contextlib.suppress(ProcessLookupError):
            if running(pid, start):
                os.killpg(os.getpgid(pid), 9)

    def test_exited_capture_stops_its_child_through_its_term_handler(self):
        marker = self.root / "released"
        pidfile = self.leave_child(f"trap 'touch {marker}; exit 0' TERM")
        error = pr_media._capture("sh capture.sh", self.repo, self.root,
                                  "KO-16", [])
        pid, start = self.child_pid(pidfile)
        self.assertEqual(error, "")
        self.assertFalse(running(pid, start))
        self.assertTrue(marker.exists())

    def test_exited_capture_kills_a_child_ignoring_term_after_the_grace(self):
        pidfile = self.leave_child("trap '' TERM")
        started = monotonic()
        with patch("holophyte.pr.pr_media.CAPTURE_GRACE", 0.5):
            error = pr_media._capture("sh capture.sh", self.repo, self.root,
                                      "KO-16", [])
        pid, start = self.child_pid(pidfile)
        while (alive := running(pid, start)) and monotonic() - started < 5:
            time.sleep(0.02)
        self.assertLess(monotonic() - started, 0.5 + 1)
        self.assertEqual(error, "")
        self.assertFalse(alive)

    def test_running_answers_false_for_a_pid_whose_start_time_changed(self):
        pid = os.getpid()
        start = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[19]
        self.assertTrue(running(pid, start))
        self.assertFalse(running(pid, str(int(start) + 1)))

    def test_capture_leaving_no_child_returns_nothing(self):
        (self.repo / "capture.sh").write_text("exit 0\n")
        self.assertEqual(pr_media._capture("sh capture.sh", self.repo,
                                           self.root, "KO-16", []), "")

    def prepare(self):
        notes = []
        with (patch("holophyte.pr.github.origin_url",
                    return_value="https://github.com/example/repo.git"),
              patch.object(pr_media, "repo_is_private", return_value=False)):
            section = pr_media.prepare(self.target, self.repo, "KO-623",
                                       record_note=notes.append)
        return section, notes

    def test_evidence_never_quotes_the_capture_command(self):
        command = "python3 capture.py --spec=/srv/host-sentinel/spec.ts"
        self.config["merge"]["ui_capture"] = command
        write = ("import sys\nfrom pathlib import Path\n"
                 f'Path(sys.argv[-1], "screen.png").write_bytes({PNG!r})\n')
        for script, timeout, expected, noted in [
            (write, 300, "Captured at ", False),
            ("raise SystemExit(3)", 300, "The UI capture failed (exit 3).", True),
            ("import time; time.sleep(30)", 0.05,
             "The UI capture timed out after 300 seconds.", True),
            ("pass", 300, "The UI capture produced no media files.", True),
        ]:
            with (self.subTest(expected),
                  patch.object(pr_media, "CAPTURE_TIMEOUT", timeout)):
                self.candidate(script=script)
                section, notes = self.prepare()
                self.assertIn(expected, section)
                self.assertNotIn("host-sentinel", section)
                self.assertNotIn("capture.py", section)
                if noted:
                    self.assertIn(command, notes[0])

    def test_failed_host_capture_ends_with_its_last_twenty_lines(self):
        self.candidate()
        (self.repo / "capture.sh").write_text(
            'for i in $(seq 1 30); do echo "line $i" >&2; echo >&2; done\nexit 2\n')
        self.config["merge"]["ui_capture"] = "sh capture.sh"
        section, notes = self.prepare()
        tail = "\n".join(f"line {i}" for i in range(11, 31))
        self.assertIn("The UI capture failed (exit 2).\n\n"
                      f"```\n{tail}\n```", section)
        self.assertNotIn("line 10\n", section)
        self.assertEqual(len(notes), 1)
        self.assertIn(tail, notes[0])

    def test_failed_capture_output_is_redacted_in_section_and_note(self):
        self.config["linear"] = {"api_key": "lin-sentinel-623"}
        self.candidate(script="print('token lin-sentinel-623 refused')\n"
                       "raise SystemExit(1)")
        section, notes = self.prepare()
        for text in (section, notes[0]):
            self.assertNotIn("lin-sentinel-623", text)
            self.assertIn("token [redacted] refused", text)

    def test_failed_container_capture_shows_what_launch_returned(self):
        from holophyte.isolation import launcher
        self.config["agents"] = {"implementer_isolation": "container"}
        self.candidate()
        worktree = self.root / "task"
        self.git("worktree", "add", "-qb", "task", str(worktree))
        self.repo = worktree
        self.stub_capture_runner()
        with (patch.object(launcher, "image_ready"),
              patch.object(launcher.review_runner, "_remove_container"),
              patch.object(launcher, "run_capped",
                           return_value=(3, "no spec at e2e/rel139.spec.ts\n"))):
            section, _ = self.prepare()
        self.assertIn("failed (exit 3).\n\n```\nno spec at e2e/rel139.spec.ts\n```",
                      section)

    @unittest.skipUnless(os.environ.get("HOLOPHYTE_TEST_DOCKER") == "1",
                         "set HOLOPHYTE_TEST_DOCKER=1 for container integration")
    def test_container_capture_reads_but_cannot_write_the_factory_runner(self):
        import shutil

        if not shutil.which("docker"):
            self.skipTest("Docker absent")
        factory = self.root / "factory"
        runner = factory / "holophyte" / "capture_playwright.py"
        runner.parent.mkdir(parents=True)
        runner.write_bytes(b"import sys\n")
        self.config["agents"] = {"implementer_isolation": "container"}
        worktree = self.root / "task"
        self.git("worktree", "add", "-qb", "task", str(worktree))
        output = worktree.resolve() / ".holophyte-capture"
        output.mkdir()
        path = shlex.quote(str(runner.resolve()))
        read = f"sh -c 'test -f \"$0\" && test -r \"$0\"' {path}"
        write = f"sh -c 'test -r \"$0\" || exit 9; echo tampered > \"$0\"' {path}"
        with patch.object(review_runner, "ROOT", factory):
            self.assertEqual(pr_media._capture(read, worktree, output, "KO-30", [],
                                               project=self.target), "")
            failed = pr_media._capture(write, worktree, output, "KO-30", [],
                                       project=self.target)
        self.assertIn("failed (exit", failed)
        self.assertNotIn("(exit 9)", failed)
        self.assertEqual(runner.read_bytes(), b"import sys\n")

    def test_successful_capture_has_no_output_block(self):
        self.candidate(script="import sys\nfrom pathlib import Path\n"
                       "print('rendering')\n"
                       f'Path(sys.argv[1], "01-screen.png").write_bytes({PNG!r})\n')
        section, _ = self.prepare()
        self.assertIn("01-screen.png", section)
        self.assertNotIn("```", section)
        self.assertNotIn("rendering", section)

    def test_visibility_transport_and_invalid_answers(self):
        with patch("holophyte.pr.github.origin_url",
                   return_value="https://github.com/example/repo.git"), patch(
                       "holophyte.pr.pr_media.shutil.which", return_value="gh"), patch(
                       "holophyte.pr.pr_media.subprocess.run") as run:
            run.return_value = SimpleNamespace(
                returncode=0, stdout='{"isPrivate":true}')
            self.assertTrue(pr_media.repo_is_private(self.target))
            self.assertEqual(run.call_args.args[0],
                             ["gh", "repo", "view", "example/repo",
                              "--json", "isPrivate"])
            run.return_value.stdout = '{"isPrivate":false}'
            self.assertFalse(pr_media.repo_is_private(self.target))
            run.return_value.stdout = '{}'
            with self.assertRaises(ValueError):
                pr_media.repo_is_private(self.target)
        with (
            patch(
                "holophyte.pr.github.origin_url",
                return_value="https://github.com/example/repo.git",
            ),
            patch("holophyte.pr.pr_media.shutil.which", return_value=None),
            patch("holophyte.pr.github.rest", return_value={"private": True}) as rest,
        ):
            self.assertTrue(pr_media.repo_is_private(self.target))
            self.assertEqual(rest.call_args.args[2:], ("GET", "repos/example/repo"))
            rest.return_value = {"private": False}
            self.assertFalse(pr_media.repo_is_private(self.target))
            rest.return_value = {"private": "false"}
            with self.assertRaises(ValueError):
                pr_media.repo_is_private(self.target)

    def test_invalid_ui_configuration(self):
        from holophyte.config.config_tables import merge_config

        for config in (
            {"ui_paths": ["console/**"]},
            {"ui_capture": "capture"},
            {"ui_paths": "../console", "ui_capture": "capture"},
            {"ui_paths": ["/console/**"], "ui_capture": "capture"},
            {"ui_paths": ["../console/**"], "ui_capture": "capture"},
            {"ui_paths": ["console/**"], "ui_capture": 3},
            {"ui_paths": ["console/**"], "ui_capture": "'"},
        ):
            with self.subTest(config), self.assertRaises(SystemExit):
                self.config = {"merge": config}
                merge_config(self.target)

    def test_local_capture_key_refuses_non_boolean_and_escaping_directory(self):
        from holophyte.config.config_tables import merge_config

        for config in (
            {"ui_capture_local": "yes"},
            {"ui_capture_local": True, "ui_capture_dir": "../specs"},
            {"ui_capture_local": True, "ui_capture_dir": "/specs"},
        ):
            with (self.subTest(config),
                  self.assertRaisesRegex(SystemExit, "ui_capture_local")):
                self.config = {"merge": config}
                merge_config(self.target)


class StateCaptionTests(unittest.TestCase):
    def test_each_image_takes_the_caption_of_the_state_naming_its_file(self):
        states = ["`01-conflict-dawn.png` and `02-conflict-night.png`: "
                  "the banner in Dawn and Night",
                  "`03-conflict-picked.png`: the page after Keep mine",
                  "`04-conflict-390.png`: the banner at 390 px"]
        names = ["01-conflict-dawn.png", "02-conflict-night.png",
                 "03-conflict-picked.png", "04-conflict-390.png",
                 "conflict-flow.webm"]
        urls = {Path(name): f"https://media.example/{name}" for name in names}
        lines, matched = pr_media._state_media(states, urls)
        self.assertEqual(lines, [
            f"- {states[0]} — captured",
            f"![{states[0]}](https://media.example/01-conflict-dawn.png)",
            f"![{states[0]}](https://media.example/02-conflict-night.png)",
            f"- {states[1]} — captured",
            f"![{states[1]}](https://media.example/03-conflict-picked.png)",
            f"- {states[2]} — captured",
            f"![{states[2]}](https://media.example/04-conflict-390.png)"])
        self.assertEqual(set(urls) - matched, {Path("conflict-flow.webm")})

    def test_states_naming_no_file_pair_with_images_by_position(self):
        urls = {Path(name): f"https://media.example/{name}"
                for name in ("01-panel.png", "02-panel.png")}
        lines, matched = pr_media._state_media(["Panel open", "Panel closed"],
                                               urls)
        self.assertEqual(lines, [
            "- Panel open — captured",
            "![Panel open](https://media.example/01-panel.png)",
            "- Panel closed — captured",
            "![Panel closed](https://media.example/02-panel.png)"])
        self.assertEqual(matched, set(urls))

    def test_a_state_naming_an_unpublished_file_is_not_captured(self):
        states = ["`01-panel.png`: the panel open",
                  "`05-missing.png`: the panel closed"]
        files = [Path("01-panel.png"), Path("02-panel.png")]
        lines, _ = pr_media._state_media(
            states, {file: f"https://media.example/{file}" for file in files})
        self.assertEqual(lines[2], f"- {states[1]} — not captured")
        self.assertEqual(pr_media._partial(files, states), [
            "The UI capture saved 1 of 2 views; not captured:"
            f" 02 {states[1]}"])

    def test_a_state_missing_one_of_its_named_files_captions_the_other(self):
        states = ["Compare `before.png` and `after.png`"]
        files = [Path("before.png")]
        lines, matched = pr_media._state_media(
            states, {file: f"https://media.example/{file}" for file in files})
        self.assertEqual(lines, [
            f"- {states[0]} — not captured",
            f"![{states[0]}](https://media.example/before.png)"])
        self.assertEqual(matched, set(files))
        self.assertEqual(pr_media._partial(files, states), [
            "The UI capture saved 0 of 1 views; not captured:"
            f" 01 {states[0]}"])

    def test_named_files_with_spaces_take_their_state_caption(self):
        states = ["`01-panel open.png` and `02-panel closed.png`: the panel"]
        files = [Path("01-panel open.png"), Path("02-panel closed.png")]
        urls = {file: f"https://media.example/{file.stem}" for file in files}
        lines, matched = pr_media._state_media(states, urls)
        self.assertEqual(lines, [
            f"- {states[0]} — captured",
            f"![{states[0]}](https://media.example/01-panel open)",
            f"![{states[0]}](https://media.example/02-panel closed)"])
        self.assertEqual(matched, set(files))

    def test_an_unnamed_state_keeps_its_position_image_named_elsewhere(self):
        states = ["Panel open", "`01-panel.png`: the panel detail"]
        files = [Path("01-panel.png")]
        lines, _ = pr_media._state_media(
            states, {file: f"https://media.example/{file}" for file in files})
        self.assertEqual(lines, [
            "- Panel open — captured",
            "![Panel open](https://media.example/01-panel.png)",
            f"- {states[1]} — captured",
            f"![{states[1]}](https://media.example/01-panel.png)"])
        self.assertEqual(pr_media._partial(files, states), [])
