import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

import track
import weekly_job
from tests import fixtures as f


class LaunchAgentTest(unittest.TestCase):
    def test_runs_send_daily_with_a_path_that_finds_gh(self):
        agent = weekly_job.launch_agent("skill-tracking", weekly_job.ENV_PYTHON, Path("/s/skill-tracking.pyz"), None, 10,
                                        ["/gh/bin", "/py/bin", "/usr/bin", "/gh/bin"])
        self.assertEqual(agent["Label"], "com.braze.skill-tracking")
        self.assertEqual(agent["ProgramArguments"], ["/usr/bin/env", "python3", "/s/skill-tracking.pyz", "send"])
        self.assertEqual(agent["StartCalendarInterval"], {"Hour": 10, "Minute": 0})
        self.assertEqual(agent["EnvironmentVariables"]["PATH"], "/gh/bin:/py/bin:/usr/bin")
        self.assertTrue(agent["StandardOutPath"].endswith("Library/Logs/skill-tracking.log"))

    def test_runs_weekly_when_given_a_weekday(self):
        agent = weekly_job.launch_agent("skill-tracking", weekly_job.ENV_PYTHON, Path("/s/skill-tracking.pyz"), 1, 10, [])
        self.assertEqual(agent["StartCalendarInterval"], {"Weekday": 1, "Hour": 10, "Minute": 0})


class PythonCommandTest(unittest.TestCase):
    def test_uses_env_python3_when_the_job_path_finds_a_new_enough_one(self):
        calls = []

        def run(command, **kwargs):
            calls.append((command, kwargs["env"]))
            return subprocess.CompletedProcess(command, 0)

        self.assertEqual(weekly_job.python_command(["/a", "/b"], run), ["/usr/bin/env", "python3"])
        self.assertEqual(calls[0][0][:2], ["/usr/bin/env", "python3"])
        self.assertEqual(calls[0][1], {"PATH": "/a:/b"})

    def test_falls_back_to_the_running_interpreter(self):
        run = lambda command, **kwargs: subprocess.CompletedProcess(command, 1)
        self.assertEqual(weekly_job.python_command(["/a"], run), [sys.executable])

    def test_real_check_accepts_this_interpreter(self):
        self.assertEqual(weekly_job.python_command([str(Path(sys.executable).parent)]), weekly_job.ENV_PYTHON)


class ArchiveTest(unittest.TestCase):
    def test_source_checkout_is_packed_without_tests_and_runs(self):
        with tempfile.TemporaryDirectory() as state:
            archive = weekly_job.install_archive("skill-tracking", "track:main", Path(state))
            names = zipfile.ZipFile(archive).namelist()
            self.assertIn("track.py", names)
            self.assertFalse(any(name.startswith("tests/") for name in names))
            result = subprocess.run([sys.executable, str(archive), "--help"], capture_output=True, text=True)
            self.assertIn("schedule", result.stdout)


class KeychainTest(unittest.TestCase):
    def test_key_is_read_from_the_tool_service(self):
        calls = []

        def run(command, **kwargs):
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, stdout="abc123\n")

        self.assertEqual(weekly_job.keychain_key(run), "abc123")
        self.assertIn(weekly_job.KEYCHAIN_SERVICE, calls[0])

    def test_missing_key_is_none(self):
        self.assertIsNone(weekly_job.keychain_key(lambda command, **kwargs: subprocess.CompletedProcess(command, 44, stdout="")))


class SendDryRunTest(unittest.TestCase):
    def test_collects_writes_the_export_and_sends_nothing(self):
        with tempfile.TemporaryDirectory() as root:
            plugins = f.make_plugins_cache(Path(root) / "plugins")
            f.write_jsonl(Path(root) / "projects" / "-p" / f"{f.SESSION_ID}.jsonl", f.sample_entries())
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                track.main(["send", "--dry-run", "--since-days", "100000", "--projects-dir", str(Path(root) / "projects"),
                            "--plugins-cache", str(plugins), "--cache-dir", str(Path(root) / "cache"), "--no-github",
                            "--state-dir", str(Path(root) / "state")])
            export = json.loads((Path(root) / "state" / "skill-tracking-last-export.json").read_text())
            self.assertEqual(len(export["sessions"]), 1)
            self.assertIn("nothing sent", out.getvalue())
            self.assertNotIn(f.SECRET, out.getvalue())


class SendFailureTest(unittest.TestCase):
    def test_unreachable_datadog_exits_with_a_clear_line(self):
        import urllib.error
        from unittest import mock

        with tempfile.TemporaryDirectory() as root, \
                mock.patch.dict("os.environ", {"DD_API_KEY": "k"}), \
                mock.patch("upload.api_key_is_valid", side_effect=urllib.error.URLError("no route to host")):
            with self.assertRaises(SystemExit) as raised:
                track.main(["send", "--projects-dir", root, "--no-github", "--state-dir", root])
        self.assertIn("could not reach Datadog (no route to host)", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
