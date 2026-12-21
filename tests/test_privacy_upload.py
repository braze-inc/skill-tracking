import contextlib
import copy
import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import track
import upload as uploader
from schema import ValidationError, validate_export, validate_record
from tests import fixtures as f


def collect_export(root, extra_entries=()):
    plugins = f.make_plugins_cache(Path(root) / "plugins")
    projects = Path(root) / "projects" / "-home-u-secret-path"
    f.write_jsonl(projects / f"{f.SESSION_ID}.jsonl", f.sample_entries() + list(extra_entries))
    f.write_jsonl(projects / f.SESSION_ID / "subagents" / "agent-1.jsonl",
                  [dict(f.assistant("2026-12-01T10:03:00.000Z", "sub", []), isSidechain=True, message={
                      "id": "sub", "model": "claude-sonnet-5-5", "content": [{"type": "text", "text": f.SECRET}],
                      "usage": {"input_tokens": 1, "output_tokens": 2}})])
    export_path = Path(root) / "out.json"
    args = track.build_parser().parse_args([
        "collect", "--since-days", "100000", "--projects-dir", str(Path(root) / "projects"),
        "--plugins-cache", str(plugins), "--cache-dir", str(Path(root) / "cache"), "--no-github", "--export", str(export_path)])
    with contextlib.redirect_stdout(io.StringIO()):
        track.collect(args)
    return export_path


def run_cli(argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        track.main(argv)
    return out.getvalue()


class ValidatorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.export = json.loads(collect_export(self.tmp.name).read_text())

    def tearDown(self):
        self.tmp.cleanup()

    def test_real_export_is_valid(self):
        validate_export(self.export)
        self.assertEqual(len(self.export["sessions"]), 1)

    def test_unknown_key_rejected(self):
        session = copy.deepcopy(self.export["sessions"][0])
        session["prompt_text"] = "x"
        with self.assertRaises(ValidationError):
            validate_record(session)

    def test_free_text_in_known_fields_rejected(self):
        for path, value in (("entry_skill", f"fix {f.SECRET}"), ("engineer_id", "alice"), ("skill_invocations", [f.SECRET]),
                            ("tickets", [{"ticket_key": f.SECRET, "from": "x", "to": "y"}]),
                            ("tokens_by_model", {f.SECRET: {"input": 1, "output": 1, "cache_read": 1, "cache_write": 1}}),
                            ("plugin_versions", {"braze-pde": f.SECRET}), ("prs", [{"pr_repo": "/etc/passwd", "pr_number": 1}])):
            session = copy.deepcopy(self.export["sessions"][0])
            session[path] = value
            with self.assertRaises(ValidationError, msg=path):
                validate_record(session)

    def test_error_message_does_not_echo_values(self):
        session = copy.deepcopy(self.export["sessions"][0])
        session["entry_skill"] = f.SECRET
        with self.assertRaises(ValidationError) as caught:
            validate_record(session)
        self.assertNotIn(f.SECRET, str(caught.exception))

    def test_pull_request_unknown_key_rejected(self):
        pull_request = copy.deepcopy(self.export["pull_requests"][0])
        pull_request["branch"] = "x"
        with self.assertRaises(ValidationError):
            validate_record(pull_request)

    def test_bool_is_not_an_int(self):
        session = copy.deepcopy(self.export["sessions"][0])
        session["typed_prompts"] = True
        with self.assertRaises(ValidationError):
            validate_record(session)


class NoLeakTest(unittest.TestCase):
    def test_secret_appears_nowhere(self):
        with tempfile.TemporaryDirectory() as root:
            export_path = collect_export(root)
            outputs = [export_path.read_text(), run_cli(["summary", str(export_path)]), run_cli(["upload", str(export_path), "--dry-run", "--no-github-refresh"])]
            export = json.loads(outputs[0])
            logs = [uploader.to_log(r, 1) for r in export["sessions"] + export["pull_requests"]]
            outputs.append(json.dumps(logs))
            for forbidden in (f.SECRET, "secret-path", "/home/u", "feature-flip", "vadym", "implement", "please fix", "DI-123-thing"):
                for text in outputs:
                    self.assertNotIn(forbidden, text)

    def test_github_text_never_reaches_records(self):
        from github import GithubClient, fetch_pull_request
        routes = {"repos/o/r/pulls/1": {"state": "open", "created_at": "2026-12-01T12:00:00Z", "merged_at": None,
                                         "title": f.SECRET, "body": f.SECRET, "user": {"login": f.SECRET}, "head": {"ref": f.SECRET}}}
        with tempfile.TemporaryDirectory() as cache:
            result = fetch_pull_request(GithubClient(cache, lambda p, pg: routes[p]), "o/r", 1)
        from pull_requests import public_record
        self.assertNotIn(f.SECRET, json.dumps(public_record(result)))


class UploadTest(unittest.TestCase):
    def make_logs(self, count):
        with tempfile.TemporaryDirectory() as root:
            export = json.loads(collect_export(root).read_text())
        return [uploader.to_log(export["sessions"][0], 1)] * count

    def test_batches_respect_count_and_size(self):
        logs = self.make_logs(2500)
        self.assertEqual([len(b) for b in uploader.batch_logs(logs)], [1000, 1000, 500])
        one = len(json.dumps(logs[0]).encode()) + 1
        sized = uploader.batch_logs(logs[:10], max_bytes=one * 3 + 2)
        self.assertEqual([len(b) for b in sized], [3, 3, 3, 1])

    def test_merge_dedupes_sessions_and_pull_requests(self):
        with tempfile.TemporaryDirectory() as root:
            export = json.loads(collect_export(root).read_text())
        sessions, pull_requests = uploader.merge_exports([export, copy.deepcopy(export)])
        self.assertEqual((len(sessions), len(pull_requests)), (1, 1))

    def test_tags_include_pr_repo_for_pull_requests(self):
        with tempfile.TemporaryDirectory() as root:
            export = json.loads(collect_export(root).read_text())
        tags = uploader.tags_for(export["pull_requests"][0])
        self.assertIn("pr_repo:acme/widgets", tags)
        self.assertIn("record_type:pr", tags)

    def test_post_to_local_fake_server(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                received.append((self.headers.get("DD-API-KEY"), json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                self.send_response(202)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            batches = uploader.batch_logs(self.make_logs(1500))
            uploader.post_batches(batches, f"http://127.0.0.1:{server.server_port}/api/v2/logs", "fake-key")
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual([len(body) for _, body in received], [1000, 500])
        self.assertEqual({key for key, _ in received}, {"fake-key"})
        self.assertEqual(received[0][1][0]["ddsource"], "skill-tracking")

    def test_post_with_mock_opener(self):
        calls = []

        class Response:
            status = 202
            def __enter__(self): return self
            def __exit__(self, *a): return False

        uploader.post_batches([[{"a": 1}]], "https://example.invalid/x", "k", lambda req, timeout: calls.append(req) or Response())
        self.assertEqual(calls[0].get_header("Dd-api-key"), "k")

    def test_api_key_validation(self):
        import urllib.error

        class Response:
            def __init__(self, body): self.body = body
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return self.body

        def rejected(request, timeout):
            raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, None)

        self.assertTrue(uploader.api_key_is_valid("k", {}, lambda request, timeout: Response(b'{"valid": true}')))
        self.assertFalse(uploader.api_key_is_valid("k", {}, rejected))

    def test_transient_failures_are_retried_then_succeed(self):
        failures = [urllib.error.URLError("offline"), urllib.error.HTTPError("u", 503, "x", {}, None)]
        sleeps = []

        def opener(request, timeout):
            if failures:
                raise failures.pop(0)
            return "ok"

        retrying = uploader.with_retries(opener, delays=(1, 2, 3), sleep=sleeps.append)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(retrying(urllib.request.Request("https://example.invalid/x"), 30), "ok")
        self.assertEqual(sleeps, [1, 2])

    def test_client_errors_are_not_retried(self):
        sleeps = []

        def opener(request, timeout):
            raise urllib.error.HTTPError("u", 403, "Forbidden", {}, None)

        with self.assertRaises(urllib.error.HTTPError):
            uploader.with_retries(opener, delays=(1,), sleep=sleeps.append)(urllib.request.Request("https://e.invalid"), 30)
        self.assertEqual(sleeps, [])

    def test_gives_up_after_the_last_delay(self):
        sleeps = []

        def opener(request, timeout):
            raise urllib.error.URLError("offline")

        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(urllib.error.URLError):
            uploader.with_retries(opener, delays=(1, 2), sleep=sleeps.append)(urllib.request.Request("https://e.invalid"), 30)
        self.assertEqual(sleeps, [1, 2])

    def test_intake_url_honours_site(self):
        self.assertEqual(uploader.intake_url({"DD_SITE": "datadoghq.eu"}), "https://http-intake.logs.datadoghq.eu/api/v2/logs")
        self.assertEqual(uploader.intake_url({}), "https://http-intake.logs.datadoghq.com/api/v2/logs")


if __name__ == "__main__":
    unittest.main()
