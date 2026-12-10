import gzip
import json
import unittest

import weekly_metrics as weekly

COMMON = {"entry_skill": "developing-features", "driver": "human", "client": "claude-code", "skill_hash": "abc"}
NOW = 2_000_000_000


def pull_request(**fields):
    record = {**COMMON, "record_type": "pr", "pr_repo": "o/r", "state": "merged",
              "first_activity_at": "2026-11-30T09:00:00Z", "opened_at": "2026-12-01T12:00:00Z", "merged_at": "2026-12-03T00:00:00.500Z", "green_on_open": True,
              **{field: 1 for field in weekly.PR_OPENED_VALUES + weekly.PR_MERGED_VALUES}}
    record.update(fields)
    return record


def session(**fields):
    return {**COMMON, "record_type": "session", "started_at": "2026-11-30T08:00:00.123Z",
            "typed_prompts": 4, "interrupts": 1, **fields}


def points_of(series):
    return {(s["metric"].removeprefix(weekly.PREFIX + "."), tuple(s["tags"]), p["timestamp"]): p["value"]
            for s in series for p in s["points"]}


class BuildSeriesTest(unittest.TestCase):
    def test_pr_values_are_stamped_with_open_and_merge_times(self):
        points = points_of(weekly.build_series([pull_request(cost_usd_total=2.5, rework_ratio=0.4)], NOW))
        tags = ("entry_skill:developing-features", "driver:human", "client:claude-code", "skill_hash:abc", "pr_repo:o/r")
        opened, merged = weekly.epoch_seconds("2026-12-01T12:00:00Z"), weekly.epoch_seconds("2026-12-03T00:00:00Z")
        self.assertEqual(points[("pr.opened", tags, opened)], 1)
        self.assertEqual(points[("pr.cost_usd_total", tags, opened)], 2.5)
        self.assertEqual(points[("pr.measured", tags + ("measure:cost_usd_total",), opened)], 1)
        self.assertEqual(points[("pr.merged", tags, merged)], 1)
        self.assertEqual(points[("pr.rework_ratio", tags, merged)], 0.4)
        self.assertEqual(points[("pr.green_on_open", tags, opened)], 1)

    def test_missing_values_are_neither_sent_nor_counted(self):
        points = points_of(weekly.build_series([pull_request(state="open", merged_at=None, rework_ratio=None,
                                                             cost_usd_total=None, green_on_open=None)], NOW))
        metrics = {metric for metric, tags, _ in points if tags}
        self.assertNotIn("pr.merged", metrics)
        self.assertNotIn("pr.cost_usd_total", metrics)
        self.assertNotIn("pr.green_on_open", metrics)
        self.assertFalse(any("measure:cost_usd_total" in tags for _, tags, _ in points))

    def test_records_sharing_metric_tags_and_second_are_summed(self):
        points = points_of(weekly.build_series([session(), session(typed_prompts=6)], NOW))
        started = [value for (metric, tags, _), value in points.items() if metric == "session.started" and tags]
        prompts = [value for (metric, tags, _), value in points.items() if metric == "session.typed_prompts" and tags]
        self.assertEqual((started, prompts), ([2], [10]))

    def test_state_is_not_a_tag_so_a_merge_keeps_the_series(self):
        open_series = {(s["metric"], tuple(s["tags"])) for s in weekly.build_series([pull_request(state="open", merged_at=None)], NOW)}
        merged_series = {(s["metric"], tuple(s["tags"])) for s in weekly.build_series([pull_request()], NOW)}
        self.assertLessEqual(open_series, merged_series)

    def test_pr_whose_work_began_before_the_cutoff_sends_only_merge_points(self):
        record = pull_request(first_activity_at="2026-11-01T00:00:00Z")
        inside = weekly.epoch_seconds("2026-11-15T00:00:00Z")
        metrics = {metric for metric, tags, _ in points_of(weekly.build_series([record], NOW, inside)) if tags}
        self.assertEqual({m for m in metrics if not m.startswith("pr.measured")},
                         {"pr.merged"} | {f"pr.{field}" for field in weekly.PR_MERGED_VALUES})
        earlier = weekly.epoch_seconds("2026-10-15T00:00:00Z")
        self.assertIn("pr.opened", {metric for metric, _, _ in points_of(weekly.build_series([record], NOW, earlier))})

    def test_every_metric_name_gets_an_untagged_zero_now(self):
        points = points_of(weekly.build_series([], NOW))
        self.assertEqual(set(points), {(name.removeprefix(weekly.PREFIX + "."), (), NOW) for name in weekly.metric_names()})
        self.assertTrue(all(value == 0 for value in points.values()))

    def test_series_are_gauges(self):
        self.assertTrue(all(s["type"] == weekly.GAUGE for s in weekly.build_series([session()], NOW)))


class PostSeriesTest(unittest.TestCase):
    def test_posts_in_chunks_with_api_key(self):
        calls = []

        class Response:
            status = 202
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b'{"errors": []}'

        series = [{"metric": f"m{i}", "type": 3, "tags": [], "points": []} for i in range(weekly.MAX_SERIES_PER_REQUEST + 1)]
        weekly.post_series(series, "https://example.invalid/api/v2/series", "k",
                           lambda request, timeout: calls.append(request) or Response())
        self.assertEqual([len(json.loads(gzip.decompress(c.data))["series"]) for c in calls], [weekly.MAX_SERIES_PER_REQUEST, 1])
        self.assertEqual(calls[0].get_header("Dd-api-key"), "k")

    def test_series_url_honours_site(self):
        self.assertEqual(weekly.series_url({"DD_SITE": "datadoghq.eu"}), "https://api.datadoghq.eu/api/v2/series")


if __name__ == "__main__":
    unittest.main()
