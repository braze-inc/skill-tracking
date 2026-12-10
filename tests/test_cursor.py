import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import cursor_track
from cursor_sessions import collect_cursor_sessions, skill_from_file
from pull_requests import build_pull_requests
from schema import validate_export
from tests import fixtures as f
from transcripts import parse_timestamp

CHAT_ID = "aaaaaaaa-0000-0000-0000-000000000001"
SKILL_FILE = "/home/u/.claude/plugins/cache/braze-agent-plugins/braze-pde/1.2.3/skills/developing-features/SKILL.md"
WORKTREE = f"/home/u/{f.SECRET}/.worktrees/DI-321-thing"


def user_message(moment, text, **extra):
    return {"type": 1, "createdAt": moment, "text": text, "tokenCount": {"inputTokens": 0, "outputTokens": 0}, **extra}


def tool_message(moment, name, params, result=None, status="completed"):
    return {"type": 2, "createdAt": moment, "text": "", "toolFormerData": {
        "name": name, "status": status, "params": json.dumps(params), "result": json.dumps(result or {})}}


def sample_messages():
    return [
        user_message("2026-12-01T10:00:00.000Z", f"before skill {f.SECRET}"),
        tool_message("2026-12-01T10:01:00.000Z", "read_file_v2", {"targetFile": SKILL_FILE}),
        user_message("2026-12-01T10:02:00.000Z", f"implement DI-321 {f.SECRET}"),
        tool_message("2026-12-01T10:03:00.000Z", "run_terminal_command_v2", {"command": "make test", "cwd": WORKTREE}),
        user_message("2026-12-01T10:04:00.000Z", "stop, wrong file", isSteer=True),
        tool_message("2026-12-01T10:05:00.000Z", "edit_file_v2", {}, status="cancelled"),
        user_message("2026-12-01T10:06:00.000Z", "", isSimulatedMsg=True),
        tool_message("2026-12-01T10:08:00.000Z", "run_terminal_command_v2",
                     {"command": f"gh pr create --draft --title {f.SECRET}", "cwd": WORKTREE},
                     {"output": "https://github.com/acme/widgets/pull/77\n"}),
    ]


def write_database(path, chats):
    """chats: {chat_id: (chat fields, [messages])}"""
    connection = sqlite3.connect(path)
    connection.execute("create table cursorDiskKV (key text unique on conflict replace, value blob)")
    for chat_id, (fields, messages) in chats.items():
        chat = {"composerId": chat_id, "createdAt": 1795000000000, "lastUpdatedAt": 1796000000000, "name": f.SECRET, **fields}
        connection.execute("insert into cursorDiskKV values (?, ?)", (f"composerData:{chat_id}", json.dumps(chat)))
        for index, message in enumerate(messages):
            connection.execute("insert into cursorDiskKV values (?, ?)",
                               (f"bubbleId:{chat_id}:{index}", json.dumps({"bubbleId": str(index), **message})))
    connection.commit()
    connection.close()


class CursorSessionTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.plugins = f.make_plugins_cache(Path(self.root.name) / "plugins")
        self.database = Path(self.root.name) / "state.vscdb"

    def tearDown(self):
        self.root.cleanup()

    def collect(self, chats):
        write_database(self.database, chats)
        return collect_cursor_sessions(self.database, self.plugins, parse_timestamp("2026-01-01T00:00:00Z"), user="u")

    def test_skill_read_puts_chat_in_scope_and_counts_after_it(self):
        (session,) = self.collect({CHAT_ID: ({}, sample_messages())})
        self.assertEqual(session["client"], "cursor")
        self.assertEqual(session["skill_invocations"], [f.CORE])
        self.assertEqual(session["typed_prompts"], 2)
        self.assertEqual(session["interrupts"], 2)
        self.assertEqual(session["tokens_by_model"], {})
        self.assertEqual(session["plugin_versions"], {"braze-pde": "1.2.3"})
        self.assertNotEqual(session["skill_hash"], "unknown")
        self.assertEqual([t["ticket_key"] for t in session["tickets"]], ["DI-321"])
        self.assertEqual(session["prs"], [{"pr_repo": "acme/widgets", "pr_number": 77}])

    def test_out_of_scope_and_subagent_chats_are_skipped(self):
        other = [tool_message("2026-12-01T10:01:00.000Z", "read_file_v2", {"targetFile": "/x/skills/review-buddy/SKILL.md"})]
        sessions = self.collect({
            CHAT_ID: ({"subagentComposerIds": ["sub"]}, sample_messages()),
            "sub": ({}, sample_messages()),
            "other": ({}, other),
        })
        self.assertEqual(len(sessions), 1)

    def test_slash_command_counts_as_invocation(self):
        messages = [user_message("2026-12-01T10:00:00.000Z", "/developing-features DI-555 do it")]
        (session,) = self.collect({CHAT_ID: ({}, messages)})
        self.assertEqual(session["skill_invocations"], [f.CORE])
        self.assertEqual(session["tickets"][0]["ticket_key"], "DI-555")

    def test_branch_from_tracked_repo_when_no_worktree(self):
        messages = sample_messages()[:3]
        repos = [{"repoPath": "/r", "branches": [{"branchName": "old", "lastInteractionAt": 1},
                                                  {"branchName": "vadym/DI-900-x", "lastInteractionAt": 2}]}]
        (session,) = self.collect({CHAT_ID: ({"trackedGitRepos": repos}, messages)})
        self.assertEqual(session["tickets"][0]["ticket_key"], "DI-900")
        self.assertEqual(session["_location_changes"][0][1], ("vadym/DI-900-x", None))

    def test_pull_request_has_null_cost_and_cursor_client(self):
        sessions = self.collect({CHAT_ID: ({}, sample_messages())})
        (record,) = build_pull_requests(sessions, lambda repo, number: {"_head_ref": "DI-321-thing", "state": "open"})
        self.assertEqual(record["client"], "cursor")
        self.assertIsNone(record["cost_usd_total"])
        self.assertEqual(record["ticket_key"], "DI-321")
        self.assertEqual(record["interventions"], 4)

    def test_skill_from_file(self):
        self.assertEqual(skill_from_file(SKILL_FILE), (f.CORE, ("braze-pde", "1.2.3")))
        self.assertEqual(skill_from_file("/p/.cursor/skills/developing-currents-features/SKILL.md"), (f.WRAPPER, None))
        self.assertIsNone(skill_from_file("/p/README.md"))

    def test_cli_export_is_valid_and_leaks_nothing(self):
        write_database(self.database, {CHAT_ID: ({}, sample_messages())})
        export_path = Path(self.root.name) / "out.json"
        with contextlib.redirect_stdout(io.StringIO()):
            cursor_track.main(["collect", "--since-days", "100000", "--cursor-database", str(self.database),
                               "--plugins-cache", str(self.plugins), "--cache-dir", str(Path(self.root.name) / "cache"),
                               "--no-github", "--export", str(export_path)])
        text = export_path.read_text()
        validate_export(json.loads(text))
        self.assertNotIn(f.SECRET, text)
        self.assertNotIn("worktrees", text)


if __name__ == "__main__":
    unittest.main()
