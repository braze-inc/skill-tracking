import tempfile
import unittest
from pathlib import Path

from tests import fixtures as f
from transcripts import session_id_hash, is_typed_prompt, parse_session, PR_URL_PATTERN, build_ticket_ranges, parse_timestamp


class ParseSessionTest(unittest.TestCase):
    def setUp(self):
        self.cache = tempfile.TemporaryDirectory()
        f.make_plugins_cache(self.cache.name)
        self.session = parse_session(f.sample_entries(), self.cache.name, user="alice")

    def tearDown(self):
        self.cache.cleanup()

    def test_tokens_dedupe_repeated_message_ids(self):
        tokens = self.session["tokens_by_model"]["claude-opus-5-5"]
        self.assertEqual(tokens, {"input": 60, "output": 120, "cache_read": 600, "cache_write": 300})
        self.assertEqual(self.session["_cache_write_1h_by_model"]["claude-opus-5-5"], 120)

    def test_subagent_tokens_are_added_once(self):
        sub = [f.assistant("2026-12-01T10:02:00.000Z", "sub1", [], model="claude-sonnet-5-5"),
               f.assistant("2026-12-01T10:02:00.000Z", "sub1", [], model="claude-sonnet-5-5")]
        session = parse_session(f.sample_entries(), self.cache.name, [sub], user="alice")
        self.assertEqual(session["tokens_by_model"]["claude-sonnet-5-5"]["output"], 20)

    def test_skills_in_order_with_other_bucket(self):
        self.assertEqual(self.session["skill_invocations"], [
            "braze-swe-bot:working-sprint", f.CORE, "other", "braze-currents:reviewing-currents-changes", "simplify"])
        self.assertTrue(self.session["simplify_ran"])

    def test_entry_skill_and_driver(self):
        self.assertEqual((self.session["entry_skill"], self.session["driver"]), ("working-sprint", "agent"))
        human_entries = [e for e in f.sample_entries() if "s0" not in str(e)]
        session = parse_session(human_entries, self.cache.name)
        self.assertEqual((session["entry_skill"], session["driver"]), ("developing-features", "human"))
        wrapper = [f.assistant("2026-12-01T10:01:00.000Z", "w", [f.skill_call("w1", f.WRAPPER)])]
        self.assertEqual(parse_session(wrapper, self.cache.name)["entry_skill"], "developing-currents-features")

    def test_typed_prompts_exclude_tool_results_meta_and_injected(self):
        self.assertEqual(self.session["typed_prompts"], 1)

    def test_prompts_before_first_invocation_not_counted(self):
        entries = [e for e in f.sample_entries() if "s1" not in str(e) and "m1" not in str(e)]
        self.assertIsNone(parse_session(entries, self.cache.name))

    def test_interrupts_counted_after_invocation(self):
        self.assertEqual(self.session["interrupts"], 1)

    def test_ticket_ranges_split_on_branch_change(self):
        keys = [(t["ticket_key"], t["from"], t["to"]) for t in self.session["tickets"]]
        self.assertEqual(keys, [("DI-123", "2026-12-01T10:02:00.000Z", "2026-12-01T10:08:00.000Z"),
                                ("DI-456", "2026-12-01T10:08:00.000Z", "2026-12-01T10:11:00.000Z")])

    def test_ticket_from_skill_args_without_branch_key(self):
        entries = [f.assistant("2026-12-01T10:02:00.000Z", "m1", [f.skill_call("s1", f.CORE, "see DI-9 please")])]
        self.assertEqual(parse_session(entries, self.cache.name)["tickets"][0]["ticket_key"], "DI-9")

    def test_prs_only_from_pr_creating_bash_results(self):
        self.assertEqual(self.session["prs"], [{"pr_repo": "acme/widgets", "pr_number": 77}])

    def test_skill_hash_and_plugin_versions(self):
        self.assertEqual(self.session["plugin_versions"], {"braze-pde": "1.2.3"})
        import hashlib
        self.assertEqual(self.session["skill_hash"], hashlib.sha256(b"core skill bytes").hexdigest()[:16])

    def test_skill_hash_unknown_when_file_missing(self):
        with tempfile.TemporaryDirectory() as empty:
            self.assertEqual(parse_session(f.sample_entries(), empty)["skill_hash"], "unknown")

    def test_engineer_id_is_stable_pseudonym(self):
        again = parse_session(f.sample_entries(), self.cache.name, user="alice")
        other = parse_session(f.sample_entries(), self.cache.name, user="bob")
        self.assertEqual(self.session["engineer_id"], again["engineer_id"])
        self.assertNotEqual(self.session["engineer_id"], other["engineer_id"])
        self.assertNotIn("alice", self.session["engineer_id"])

    def test_out_of_scope_session_is_skipped(self):
        entries = [f.assistant("2026-12-01T10:02:00.000Z", "m", [f.skill_call("s", "braze-github:opening-pull-requests")])]
        self.assertIsNone(parse_session(entries, self.cache.name))


class ForkedFileTest(unittest.TestCase):
    def test_continued_session_is_in_scope_but_counts_only_its_own_lines(self):
        parent_copy = [dict(e, sessionId="parent-id") for e in f.sample_entries()]
        own = [dict(f.assistant("2026-12-02T10:00:00.000Z", "own", [{"type": "text", "text": "x"}]), sessionId=f.SESSION_ID),
               dict(f.human("2026-12-02T10:01:00.000Z", "keep going"), sessionId=f.SESSION_ID)]
        with tempfile.TemporaryDirectory() as cache:
            session = parse_session(parent_copy + own, cache, own_session_id=f.SESSION_ID)
            self.assertEqual(session["session_id_hash"], session_id_hash(f.SESSION_ID))
            self.assertEqual(session["tokens_by_model"]["claude-opus-5-5"]["output"], 20)
            self.assertEqual((session["typed_prompts"], session["skill_invocations"], session["prs"]), (1, [], []))
            self.assertEqual(session["started_at"], "2026-12-02T10:00:00.000Z")
            self.assertEqual(session["tickets"][0]["ticket_key"], "DI-456")


class TicketSplitTest(unittest.TestCase):
    def setUp(self):
        self.cache = tempfile.TemporaryDirectory()
        f.make_plugins_cache(self.cache.name)
        self.session = parse_session(f.sample_entries(), self.cache.name, user="u")

    def tearDown(self):
        self.cache.cleanup()

    def test_range_tokens_and_prompts_split_by_timestamp(self):
        first, second = self.session["tickets"]
        self.assertEqual(first["tokens_by_model"]["claude-opus-5-5"]["input"], 40)
        self.assertEqual(second["tokens_by_model"]["claude-opus-5-5"]["input"], 20)
        self.assertEqual((first["typed_prompts"], first["interrupts"]), (1, 1))
        self.assertEqual((second["typed_prompts"], second["interrupts"]), (0, 0))

    def test_ranges_sum_to_session_totals(self):
        for model, tokens in self.session["tokens_by_model"].items():
            for field, count in tokens.items():
                self.assertEqual(sum(t["tokens_by_model"].get(model, {}).get(field, 0) for t in self.session["tickets"]), count)
        for field in ("typed_prompts", "interrupts"):
            self.assertEqual(sum(t[field] for t in self.session["tickets"]), self.session[field])

    def test_only_work_in_the_location_that_opened_the_pr_goes_to_it(self):
        from pull_requests import build_pull_requests
        (record,) = build_pull_requests([self.session], lambda r, n: None)
        pr_creating_line_output = 20
        self.assertEqual(record["tokens_by_model"]["claude-opus-5-5"]["output"], pr_creating_line_output)
        self.assertEqual(record["interventions"], 0)

    def test_fork_counts_only_its_own_lines(self):
        copied = [dict(e, forkedFrom={"sessionId": "parent-id"}) for e in f.sample_entries()]
        own = [f.human("2026-12-02T10:00:00.000Z", "go on", branch="vadym/DI-123-thing"),
               f.assistant("2026-12-02T10:01:00.000Z", "own", [{"type": "text", "text": "x"}], branch="vadym/DI-123-thing")]
        fork = parse_session(copied + own, self.cache.name, own_session_id=f.SESSION_ID)
        self.assertEqual(fork["tokens_by_model"]["claude-opus-5-5"]["output"], 20)
        self.assertEqual(fork["typed_prompts"], 1)
        self.assertEqual(fork["started_at"], "2026-12-02T10:00:00.000Z")
        self.assertEqual(fork["prs"], [])
        self.assertEqual([t["ticket_key"] for t in fork["tickets"]], ["DI-123"])

    def test_worktree_folder_beats_stale_checkout_branch(self):
        entries = [dict(e, gitBranch="DI-999-old") for e in f.sample_entries()]
        for e in entries[3:]:
            e["cwd"] = "/home/u/platform/.worktrees/DI-123-thing"
        session = parse_session(entries, self.cache.name)
        self.assertEqual([t["ticket_key"] for t in session["tickets"]], ["DI-123"])


class DriverTest(unittest.TestCase):
    def drive(self, prompt_entries, entry_name=f.CORE):
        entries = [f.assistant("2026-12-01T10:00:00.000Z", "a", [f.skill_call("s", entry_name)])] + prompt_entries
        with tempfile.TemporaryDirectory() as cache:
            return parse_session(entries, cache)

    def sdk_prompt(self, moment, **extra):
        return f.line("user", moment, turnOrigin="sdk", promptSource="sdk", message={"role": "user", "content": "go"}, **extra)

    def test_sdk_only_prompts_make_agent(self):
        session = self.drive([self.sdk_prompt("2026-12-01T10:01:00.000Z")])
        self.assertEqual((session["driver"], session["typed_prompts"]), ("agent", 0))

    def test_orca_entrypoint_without_origin_fields_is_sdk(self):
        plain = f.line("user", "2026-12-01T10:01:00.000Z", entrypoint="orca", message={"role": "user", "content": "go"})
        self.assertEqual(self.drive([plain])["driver"], "agent")

    def test_any_human_prompt_keeps_human(self):
        session = self.drive([self.sdk_prompt("2026-12-01T10:01:00.000Z"), f.human("2026-12-01T10:02:00.000Z", "hi")])
        self.assertEqual((session["driver"], session["typed_prompts"]), ("human", 1))

    def test_no_prompts_is_human(self):
        self.assertEqual(self.drive([])["driver"], "human")

    def test_unmarked_desktop_line_counts_as_typed_only_if_it_looks_like_a_prompt(self):
        plain = f.line("user", "2026-12-01T10:01:00.000Z", entrypoint="claude-desktop", message={"role": "user", "content": "hello"})
        command = f.line("user", "2026-12-01T10:02:00.000Z", entrypoint="claude-desktop", message={"role": "user", "content": "<command-name>/x</command-name>"})
        self.assertEqual(self.drive([plain, command])["typed_prompts"], 1)

    def test_sdk_prompts_before_invocation_are_ignored(self):
        entries = [self.sdk_prompt("2026-12-01T09:00:00.000Z"), f.assistant("2026-12-01T10:00:00.000Z", "a", [f.skill_call("s", f.CORE)])]
        with tempfile.TemporaryDirectory() as cache:
            self.assertEqual(parse_session(entries, cache)["driver"], "human")


class SkillSourcesTest(unittest.TestCase):
    def setUp(self):
        self.cache = tempfile.TemporaryDirectory()
        f.make_plugins_cache(self.cache.name)

    def tearDown(self):
        self.cache.cleanup()

    def test_slash_command_starts_scope_and_reads_ticket(self):
        command = (f"<command-message>{f.WRAPPER}</command-message>\n<command-name>/{f.WRAPPER}</command-name>\n"
                   f"<command-args>DI-777 {f.SECRET}</command-args>")
        session = parse_session([
            f.line("user", "2026-12-01T10:00:00.000Z", message={"role": "user", "content": command}),
            f.human("2026-12-01T10:01:00.000Z", "go on"),
            f.line("user", "2026-12-01T10:02:00.000Z", message={"role": "user", "content": "<command-name>/clear</command-name>"}),
        ], self.cache.name, user="u")
        self.assertEqual(session["skill_invocations"], [f.WRAPPER])
        self.assertEqual(session["entry_skill"], "developing-currents-features")
        self.assertEqual(session["typed_prompts"], 1)
        self.assertEqual(session["tickets"][0]["ticket_key"], "DI-777")

    def test_pr_opened_by_a_subagent_is_found(self):
        subagent = [
            dict(f.assistant("2026-12-01T10:08:30.000Z", "sp", [{"type": "tool_use", "id": "sb", "name": "Bash",
                                                                 "input": {"command": "gh pr create --draft"}}]), isSidechain=True),
            dict(f.tool_result("2026-12-01T10:08:40.000Z", "sb", "https://github.com/acme/gadgets/pull/12"), isSidechain=True),
        ]
        session = parse_session(f.sample_entries(), self.cache.name, [subagent], user="u")
        self.assertIn({"pr_repo": "acme/gadgets", "pr_number": 12}, session["prs"])
        self.assertIn("acme/gadgets#12", session["_pr_moments"])

    def test_skills_run_in_subagents_are_listed_in_time_order(self):
        subagent = [dict(f.assistant("2026-12-01T10:02:30.000Z", "sub", [f.skill_call("x", "braze-currents:reviewing-currents-changes")]),
                         isSidechain=True)]
        session = parse_session(f.sample_entries(), self.cache.name, [subagent], user="u")
        names = session["skill_invocations"]
        self.assertEqual(names.count("braze-currents:reviewing-currents-changes"), 2)
        self.assertEqual(names.index("braze-currents:reviewing-currents-changes"), 2)


class CopiedSubagentsTest(unittest.TestCase):
    def test_subagent_file_copied_into_a_continued_session_counts_once(self):
        from transcripts import collect_sessions
        with tempfile.TemporaryDirectory() as root:
            plugins = f.make_plugins_cache(Path(root) / "plugins")
            project = Path(root) / "projects" / "p"
            child_id = "99999999-0000-0000-0000-000000000002"
            subagent = [dict(f.assistant("2026-12-01T10:03:00.000Z", "sub", []), isSidechain=True)]
            f.write_jsonl(project / f"{f.SESSION_ID}.jsonl", f.sample_entries())
            f.write_jsonl(project / f"{child_id}.jsonl", f.sample_entries() + [
                dict(f.assistant("2026-12-02T10:00:00.000Z", "own", [{"type": "text", "text": "x"}]), sessionId=child_id)])
            for session_id in (f.SESSION_ID, child_id):
                f.write_jsonl(project / session_id / "subagents" / "agent-1.jsonl", subagent)
            sessions = collect_sessions(Path(root) / "projects", plugins, parse_timestamp("2026-01-01T00:00:00Z"), user="u")
        outputs = sorted(s["tokens_by_model"]["claude-opus-5-5"]["output"] for s in sessions)
        parent_output = sum(20 for _ in ("m0", "m1", "m2", "m3", "m4", "m5")) + 20
        self.assertEqual(outputs, [20, parent_output])


class HelpersTest(unittest.TestCase):
    def test_pr_url_pattern(self):
        self.assertEqual(PR_URL_PATTERN.findall("x https://github.com/a-b/c.d/pull/12 y"), [("a-b", "c.d", "12")])

    def test_is_typed_prompt_rejects_system_reminder_only(self):
        entry = f.human("2026-12-01T10:00:00.000Z", "<system-reminder>hi</system-reminder>")
        self.assertFalse(is_typed_prompt(entry))
        self.assertTrue(is_typed_prompt(f.human("2026-12-01T10:00:00.000Z", "<system-reminder>hi</system-reminder>real")))

    def test_ticket_range_closes_at_session_end(self):
        t = parse_timestamp
        ranges = build_ticket_ranges([(t("2026-12-01T10:00:00Z"), "AB-1")], t("2026-12-01T11:00:00Z"))
        self.assertEqual(ranges, [("AB-1", t("2026-12-01T10:00:00Z"), t("2026-12-01T11:00:00Z"))])

    def test_keyless_flip_and_back_stays_one_range(self):
        t = parse_timestamp
        events = [(t("2026-12-01T10:00:00Z"), "AB-1"), (t("2026-12-01T10:10:00Z"), None),
                  (t("2026-12-01T10:20:00Z"), "AB-1"), (t("2026-12-01T10:30:00Z"), "CD-2"), (t("2026-12-01T10:40:00Z"), "AB-1")]
        keys = [r[0] for r in build_ticket_ranges(events, t("2026-12-01T11:00:00Z"))]
        self.assertEqual(keys, ["AB-1", "CD-2", "AB-1"])


if __name__ == "__main__":
    unittest.main()
