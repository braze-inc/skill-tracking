import unittest

from pull_requests import build_pull_requests, refresh_github_fields
from github import GithubClient, GithubError, fetch_pull_request, green_status, is_bot
from tests import fixtures as f
import tempfile

OPENED = "2026-12-01T12:00:00Z"


def commit(sha, date, parents=1):
    return {"sha": sha, "parents": [{}] * parents, "commit": {"committer": {"date": date}, "author": {"date": date}}}


def fake_runner(routes, calls=None):
    def run(path, paginate):
        if calls is not None:
            calls.append(path)
        if path not in routes:
            raise GithubError("not_found")
        return routes[path]
    return run


def merged_pr_routes(repo="o/r", number=1):
    base = f"repos/{repo}"
    return {
        f"{base}/pulls/{number}": {"state": "closed", "created_at": OPENED, "merged_at": "2026-12-03T00:00:00Z",
                                   "user": {"login": "author"}, "head": {"ref": "DI-123-thing"}},
        f"{base}/pulls/{number}/commits": [[commit("a", "2026-12-01T10:00:00Z"), commit("b", "2026-12-01T11:00:00Z"),
                                            commit("m", "2026-12-01T13:00:00Z", parents=2), commit("c", "2026-12-02T00:00:00Z")]],
        f"{base}/commits/a": {"stats": {"additions": 30, "deletions": 10}},
        f"{base}/commits/b": {"stats": {"additions": 5, "deletions": 5}},
        f"{base}/commits/c": {"stats": {"additions": 20, "deletions": 5}},
        f"{base}/commits/m": {"stats": {"additions": 999, "deletions": 999}},
        f"{base}/pulls/{number}/reviews": [[{"state": "CHANGES_REQUESTED", "user": {"login": "h1"}}, {"state": "APPROVED", "user": {"login": "h2"}},
                                            {"state": "CHANGES_REQUESTED", "user": {"login": "h1"}},
                                            {"state": "COMMENTED", "user": {"login": "cursor"}},
                                            {"state": "COMMENTED", "user": {"login": "author"}}, {"state": "PENDING", "user": {"login": "h3"}}]],
        f"{base}/pulls/{number}/comments": [[
            {"user": {"login": "human1", "type": "User"}}, {"user": {"login": "x[bot]", "type": "User"}},
            {"user": {"login": "cursor", "type": "User"}}, {"user": {"login": "r", "type": "Bot"}},
            {"user": {"login": "human2", "type": "User"}, "in_reply_to_id": 5}, {"user": {"login": "human3", "type": "User"}}]],
        f"{base}/commits/b/status": {"state": "success", "total_count": 1},
        f"{base}/commits/b/check-runs": [{"check_runs": [{"conclusion": "success"}, {"conclusion": "skipped"}]}],
    }


class MergedPullRequestTest(unittest.TestCase):
    def setUp(self):
        self.cache = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.cache.cleanup()

    def test_metrics(self):
        client = GithubClient(self.cache.name, fake_runner(merged_pr_routes()))
        result = fetch_pull_request(client, "o/r", 1)
        self.assertEqual(result["state"], "merged")
        self.assertEqual(result["rework_ratio"], 0.5)
        self.assertEqual(result["review_changes_requested"], 2)
        self.assertEqual((result["reviews_human"], result["reviews_bot"]), (3, 1))
        self.assertEqual(result["_head_ref"], "DI-123-thing")
        self.assertEqual((result["review_threads_human"], result["review_threads_bot"]), (2, 3))
        self.assertIs(result["green_on_open"], True)

    def test_zero_baseline_gives_null_rework(self):
        routes = merged_pr_routes()
        routes["repos/o/r/commits/a"] = {"stats": {"additions": 0, "deletions": 0}}
        routes["repos/o/r/commits/b"] = {"stats": {"additions": 0, "deletions": 0}}
        result = fetch_pull_request(GithubClient(self.cache.name, fake_runner(routes)), "o/r", 1)
        self.assertIsNone(result["rework_ratio"])

    def test_open_pr_has_no_quality_fields(self):
        routes = {"repos/o/r/pulls/2": {"state": "open", "created_at": OPENED, "merged_at": None}}
        result = fetch_pull_request(GithubClient(self.cache.name, fake_runner(routes)), "o/r", 2)
        self.assertEqual(result["state"], "open")
        self.assertTrue(all(result[k] is None for k in ("rework_ratio", "review_threads_human", "green_on_open")))

    def test_missing_pr_counts_error_without_names(self):
        client = GithubClient(self.cache.name, fake_runner({}))
        with self.assertRaises(GithubError):
            fetch_pull_request(client, "o/r", 3)
        self.assertEqual(client.error_counts, {"not_found": 1})

    def test_commit_responses_are_cached_on_disk(self):
        calls = []
        client = GithubClient(self.cache.name, fake_runner(merged_pr_routes(), calls))
        fetch_pull_request(client, "o/r", 1)
        fetch_pull_request(GithubClient(self.cache.name, fake_runner(merged_pr_routes(), calls)), "o/r", 1)
        self.assertEqual(calls.count("repos/o/r/commits/a"), 1)

    def test_rebased_pr_splits_rework_by_author_date(self):
        routes = merged_pr_routes()
        rebased = "2026-12-02T09:00:00Z"
        routes["repos/o/r/pulls/1/commits"] = [[
            dict(commit(sha, rebased, parents), commit={"committer": {"date": rebased}, "author": {"date": authored}})
            for sha, authored, parents in (("a", "2026-12-01T10:00:00Z", 1), ("b", "2026-12-01T11:00:00Z", 1),
                                           ("m", "2026-12-01T13:00:00Z", 2), ("c", "2026-12-02T00:00:00Z", 1))]]
        result = fetch_pull_request(GithubClient(self.cache.name, fake_runner(routes)), "o/r", 1)
        self.assertEqual(result["rework_ratio"], 0.5)
        self.assertIsNone(result["green_on_open"])


class RefreshGithubFieldsTest(unittest.TestCase):
    def exported(self, number, **fields):
        record = {"pr_repo": "o/r", "pr_number": number, "state": "open", "rework_ratio": 0.9, "green_on_open": True}
        record.update(fields)
        return record

    def test_fresh_values_replace_exported_ones_and_gaps_keep_them(self):
        fresh = {field: None for field in ("state", "opened_at", "merged_at", "rework_ratio", "reviews_human", "reviews_bot",
                                           "review_changes_requested", "review_threads_human", "review_threads_bot", "green_on_open")}
        fresh.update(state="merged", rework_ratio=0.25)
        pull_requests = [self.exported(1), self.exported(2)]
        refreshed = refresh_github_fields(pull_requests, lambda repo, number: fresh if number == 1 else None)
        self.assertEqual(refreshed, 1)
        self.assertEqual((pull_requests[0]["state"], pull_requests[0]["rework_ratio"], pull_requests[0]["green_on_open"]),
                         ("merged", 0.25, True))
        self.assertEqual(pull_requests[1], self.exported(2))


class SmallRulesTest(unittest.TestCase):
    def test_green_status(self):
        self.assertIs(green_status({"state": "success", "total_count": 1}, [{"conclusion": "neutral"}]), True)
        self.assertIs(green_status({"state": "pending", "total_count": 0}, [{"conclusion": "success"}]), True)
        self.assertIs(green_status({"state": "success", "total_count": 1}, [{"conclusion": "failure"}]), False)
        self.assertIs(green_status({"state": "failure", "total_count": 1}, []), False)
        self.assertIsNone(green_status({"state": "pending", "total_count": 0}, []))
        self.assertIsNone(green_status({"state": "success", "total_count": 1}, [{"conclusion": None}]))

    def test_bot_detection(self):
        self.assertTrue(is_bot({"login": "cursor", "type": "User"}))
        self.assertFalse(is_bot({"login": "person", "type": "User"}))


class BuildPullRequestsTest(unittest.TestCase):
    def setUp(self):
        self.plugins = tempfile.TemporaryDirectory()
        f.make_plugins_cache(self.plugins.name)

    def tearDown(self):
        self.plugins.cleanup()

    def parse(self, entries, session_id=f.SESSION_ID):
        from transcripts import parse_session
        return parse_session([dict(e, sessionId=session_id) for e in entries], self.plugins.name, user="u")

    def test_without_branch_match_only_the_stretch_that_opened_the_pr_counts(self):
        seen = []

        def fetch(repo, number):
            seen.append((repo, number))
            return {"state": "merged", "opened_at": "2026-12-01T10:09:00Z", "rework_ratio": 0.5, "_head_ref": "elsewhere"}

        (record,) = build_pull_requests([self.parse(f.sample_entries())], fetch)
        self.assertEqual((record["pr_repo"], record["pr_number"], record["ticket_key"]), ("acme/widgets", 77, "DI-456"))
        self.assertEqual(record["interventions"], 0)
        self.assertEqual(record["tokens_by_model"]["claude-opus-5-5"]["output"], 20)
        self.assertEqual(record["time_to_pr_hours"], 0.017)
        self.assertEqual(record["session_count"], 1)
        self.assertEqual(record["rework_ratio"], 0.5)
        self.assertEqual(seen, [("acme/widgets", 77)])

    def test_branch_match_splits_work_and_includes_review_sessions(self):
        creator = self.parse(f.sample_entries())
        follow_up = self.parse([
            f.assistant("2026-12-03T09:00:00.000Z", "f1", [f.skill_call("f1", f.CORE)], branch="vadym/DI-456-other"),
            f.human("2026-12-03T09:05:00.000Z", "address review", branch="vadym/DI-456-other"),
            f.assistant("2026-12-03T09:06:00.000Z", "f2", [{"type": "text", "text": "x"}], branch="vadym/DI-456-other"),
        ], session_id="99999999-2222-3333-4444-555555555555")

        def fetch(repo, number):
            return {"state": "open", "opened_at": "2026-12-01T10:09:00Z", "_head_ref": "vadym/DI-456-other"}

        (record,) = build_pull_requests([creator, follow_up], fetch)
        creator_lines_on_pr_branch, follow_up_lines = 2, 2
        self.assertEqual(record["session_count"], 2)
        self.assertEqual(record["typed_prompts"], 1)
        self.assertEqual(record["tokens_by_model"]["claude-opus-5-5"]["output"],
                         (creator_lines_on_pr_branch + follow_up_lines) * 20)
        self.assertEqual(record["first_activity_at"], "2026-12-01T10:08:00.000Z")

class AttributionRulesTest(unittest.TestCase):
    """Branch first, worktree folder second, unmatched lines unattributed (feedback from a run with reused worktrees)."""

    def session(self, changes, created=None, usage_moments=()):
        moment = f.datetime_at
        return {
            "started_at": "2026-12-01T00:00:00.000Z", "_first_invocation_at": "2026-12-01T00:00:00.000Z",
            "_location_changes": [(moment(text), location) for text, location in changes],
            "_created_prs": created or {},
            "_usage": [(moment(text), "claude-opus-5-5", {"input_tokens": 0, "output_tokens": 1}) for text in usage_moments],
            "_prompt_moments": {"typed": [], "interrupt": []},
        }

    def owners(self, session, head_refs):
        from pull_requests import attribute_session
        return {key: fields["tokens_by_model"]["claude-opus-5-5"]["output"]
                for key, (fields, _) in attribute_session(session, head_refs).items()}

    def test_branch_beats_a_reused_worktree_folder(self):
        session = self.session([("2026-12-01T01:00:00Z", ("DI-2-second", "DI-1-first"))], usage_moments=["2026-12-01T01:30:00Z"])
        self.assertEqual(self.owners(session, {"r#1": "DI-1-first", "r#2": "DI-2-second"}), {"r#2": 1})

    def test_folder_used_when_the_branch_matches_no_pr(self):
        session = self.session([("2026-12-01T01:00:00Z", ("stale-main-branch", "DI-1-first"))], usage_moments=["2026-12-01T01:30:00Z"])
        self.assertEqual(self.owners(session, {"r#1": "DI-1-first"}), {"r#1": 1})

    def test_unmatched_lines_stay_unattributed(self):
        session = self.session([("2026-12-01T01:00:00Z", ("DI-1-first", None)), ("2026-12-01T02:00:00Z", ("main", None))],
                               usage_moments=["2026-12-01T01:30:00Z", "2026-12-01T02:30:00Z"])
        self.assertEqual(self.owners(session, {"r#1": "DI-1-first"}), {"r#1": 1})

    def test_pre_pr_work_is_capped_at_the_window(self):
        session = self.session([("2026-12-01T00:00:00Z", ("main", None))], created={"r#9": "2026-12-01T10:00:00.000Z"},
                               usage_moments=["2026-12-01T01:00:00Z", "2026-12-01T07:00:00Z"])
        self.assertEqual(self.owners(session, {"r#9": "deploy-branch"}), {"r#9": 1})

    def test_pre_pr_work_must_be_in_the_same_location_stretch(self):
        session = self.session([("2026-12-01T00:00:00Z", ("design-branch", None)), ("2026-12-01T01:00:00Z", ("main", None))],
                               created={"r#9": "2026-12-01T02:00:00.000Z"},
                               usage_moments=["2026-12-01T00:30:00Z", "2026-12-01T01:30:00Z"])
        self.assertEqual(self.owners(session, {"r#9": "deploy-branch"}), {"r#9": 1})

    def test_pr_without_work_has_null_cost_and_time_to_pr(self):
        from transcripts import parse_session
        plugins = tempfile.TemporaryDirectory()
        self.addCleanup(plugins.cleanup)
        f.make_plugins_cache(plugins.name)
        creator = parse_session(f.sample_entries(), plugins.name, user="u")
        creator["_usage"], creator["_prompt_moments"] = [], {"typed": [], "interrupt": []}
        (record,) = build_pull_requests([creator], lambda r, n: {"_head_ref": "elsewhere"})
        self.assertIsNone(record["cost_usd_total"])
        self.assertIsNone(record["time_to_pr_hours"])


class PriceTest(unittest.TestCase):
    def test_haiku_tier_is_chosen_per_message(self):
        from prices import message_cost
        small = {"input": 1000, "output": 1000, "cache_read": 0, "cache_write": 0}
        large = {"input": 150_000, "output": 1000, "cache_read": 0, "cache_write": 0}
        self.assertAlmostEqual(message_cost("claude-haiku-5-5", small), (1000 * 0.10 + 1000 * 0.50) / 1e6)
        self.assertAlmostEqual(message_cost("claude-haiku-5-5", large), (150_000 * 0.50 + 1000 * 2.50) / 1e6)
        boundary = {"input": 60_000, "output": 0, "cache_read": 40_000, "cache_write": 0}
        self.assertAlmostEqual(message_cost("claude-haiku-5-5", boundary), (60_000 * 0.10 + 40_000 * 0.01) / 1e6)

    def test_unpriced_model_gives_null_cost(self):
        from prices import cost_usd
        self.assertIsNone(cost_usd("claude-future-9", {"input": 1, "output": 1, "cache_read": 0, "cache_write": 0}))


if __name__ == "__main__":
    unittest.main()
