"""Custom metrics stamped with each record's real time, so Datadog can chart weeks.

Logs (and metrics generated from them) are stamped with the upload time, because the log intake rejects anything older
than 18 h. Custom metrics sent to /api/v2/series keep their own timestamps once Historical Metrics Ingestion is enabled
for them (Metrics Catalog > Actions > Manage Historical Metrics, prefix `skill_tracking.weekly.v2`). v2 dropped
the PR `state` tag: series sent with it (`skill_tracking.weekly.*` without v2) are left behind.

Every value is a gauge summed with `.rollup(sum, weekly, monday)` on the dashboard. A mean is the value's weekly sum
divided by `pr.measured{measure:<field>}`, which counts the records that had a value. Points with the same metric, tags
and timestamp are summed here before sending, and Datadog keeps the latest value for a point, so re-sending the same
exports replaces values instead of doubling them.
"""
import gzip
import json
import os
import urllib.request
from collections import defaultdict
from datetime import datetime

from upload import default_opener, tags_for

PREFIX = "skill_tracking.weekly.v2"
PR_OPENED_VALUES = ["cost_usd_total", "time_to_pr_hours", "interventions", "session_count"]
PR_MERGED_VALUES = ["rework_ratio", "reviews_human", "reviews_bot", "review_threads_human", "review_threads_bot",
                    "review_changes_requested"]
SESSION_VALUES = ["typed_prompts", "interrupts"]
GAUGE = 3
MAX_SERIES_PER_REQUEST = 500


def epoch_seconds(timestamp):
    return int(datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp())


def metric_tags(record):
    """No tag may change once a record is sent (a PR's state does): a changed tag starts a new series, and the old one
    would still be counted."""
    return tuple(tag for tag in tags_for(record).split(",") if not tag.startswith("record_type:"))


def record_points(record, pr_work_since=None):
    tags = metric_tags(record)

    def values(event, timestamp, fields):
        points = [(f"{PREFIX}.{event}", tags, timestamp, 1)]
        for field in fields:
            value = record[field]
            if value is None:
                continue
            points.append((f"{PREFIX}.{record['record_type']}.{field}", tags, timestamp, float(value)))
            points.append((f"{PREFIX}.{record['record_type']}.measured", tags + (f"measure:{field}",), timestamp, 1))
        return points

    if record["record_type"] == "session":
        return values("session.started", epoch_seconds(record["started_at"]), SESSION_VALUES)
    points = []
    opened = epoch_seconds(record["opened_at"])
    if pr_work_since is None or epoch_seconds(record["first_activity_at"]) >= pr_work_since:
        points += values("pr.opened", opened, PR_OPENED_VALUES)
        if record["green_on_open"] is not None:
            points.append((f"{PREFIX}.pr.green_on_open", tags, opened, 1 if record["green_on_open"] else 0))
            points.append((f"{PREFIX}.pr.measured", tags + ("measure:green_on_open",), opened, 1))
    if record["merged_at"]:
        points += values("pr.merged", epoch_seconds(record["merged_at"]), PR_MERGED_VALUES)
    return points


def metric_names():
    names = [f"{PREFIX}.session.started", f"{PREFIX}.session.measured", f"{PREFIX}.pr.opened", f"{PREFIX}.pr.merged",
             f"{PREFIX}.pr.measured", f"{PREFIX}.pr.green_on_open"]
    names += [f"{PREFIX}.session.{field}" for field in SESSION_VALUES]
    names += [f"{PREFIX}.pr.{field}" for field in PR_OPENED_VALUES + PR_MERGED_VALUES]
    return names


def build_series(records, now_seconds, pr_work_since=None):
    """One gauge series per metric and tag set.

    `pr_work_since` (epoch seconds), when given, leaves out the opened-time values (cost, time to PR, interventions,
    sessions, green on open) of PRs whose first activity is earlier. A collection window drops sessions that ended before
    it, so a PR with work just inside the window may be missing older sessions and its cost would be understated, and a
    later send would overwrite the full value. The caller sets it some weeks into the window; the values sent while the
    PR was well inside the window stay in Datadog.

    Each metric name also gets an untagged 0 at `now_seconds`: it is recent enough to be accepted without historical
    ingestion, so the name shows up in the Metrics Catalog (where historical ingestion is switched on), and a 0 changes
    no weekly sum."""
    sums = defaultdict(float)
    for record in records:
        for metric, tags, timestamp, value in record_points(record, pr_work_since):
            sums[(metric, tags, timestamp)] += value
    for metric in metric_names():
        sums[(metric, (), now_seconds)] += 0
    points_by_series = defaultdict(list)
    for (metric, tags, timestamp), value in sums.items():
        points_by_series[(metric, tags)].append({"timestamp": timestamp, "value": value})
    return [{"metric": metric, "type": GAUGE, "tags": list(tags), "points": sorted(points, key=lambda p: p["timestamp"])}
            for (metric, tags), points in sorted(points_by_series.items())]


def series_url(environ=os.environ):
    return f"https://api.{environ.get('DD_SITE', 'datadoghq.com')}/api/v2/series"


def post_series(series, url, api_key, opener=None):
    opener = opener or default_opener()
    for start in range(0, len(series), MAX_SERIES_PER_REQUEST):
        request = urllib.request.Request(
            url, data=gzip.compress(json.dumps({"series": series[start:start + MAX_SERIES_PER_REQUEST]}).encode()),
            method="POST", headers={"Content-Type": "application/json", "Content-Encoding": "gzip", "DD-API-KEY": api_key},
        )
        with opener(request, timeout=30) as response:
            body = json.loads(response.read() or b"{}")
            if response.status >= 300 or body.get("errors"):
                raise RuntimeError(f"series endpoint returned HTTP {response.status}: {body.get('errors')}")
