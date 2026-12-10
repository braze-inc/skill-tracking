#!/usr/bin/env python3
"""Create the log-based metrics and dashboard for skill tracking, then upload exports.

Run in your own terminal with DD_API_KEY and DD_APP_KEY exported (DD_SITE optional):

    python3 skill_tracking/datadog_setup.py export-a.json export-b.json
    python3 skill_tracking/datadog_setup.py --no-upload            # metrics and dashboard only
    python3 skill_tracking/datadog_setup.py --write-dashboard dashboard.json   # JSON for UI import, no keys needed
"""
import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import weekly_metrics

PR_FILTER = "source:skill-tracking @record_type:pr"
SESSION_FILTER = "source:skill-tracking @record_type:session"
PR_GROUPS = ["pr_repo", "entry_skill", "driver", "skill_hash", "client", "state"]
SESSION_GROUPS = ["entry_skill", "driver", "skill_hash", "client"]
PR_DISTRIBUTIONS = ["cost_usd_total", "time_to_pr_hours", "interventions", "rework_ratio", "reviews_human",
                    "reviews_bot", "review_threads_human", "review_threads_bot", "review_changes_requested",
                    "session_count"]
SESSION_DISTRIBUTIONS = ["typed_prompts", "interrupts"]
METRIC_ACTIVATION_SECONDS = 60
DASHBOARD_TITLE = "Skill tracking: developing-features"
PR_SCOPE = "{$pr_repo,$entry_skill,$driver,$skill_hash,$client}"
MERGED_SCOPE = "{state:merged,$pr_repo,$entry_skill,$driver,$skill_hash,$client}"
SESSION_SCOPE = "{$entry_skill,$driver,$skill_hash,$client}"


def log_metric(name, query, groups, path=None):
    compute = {"aggregation_type": "count"}
    if path:
        compute = {"aggregation_type": "distribution", "path": path, "include_percentiles": True}
    return {"data": {"type": "logs_metrics", "id": name, "attributes": {
        "compute": compute,
        "filter": {"query": query},
        "group_by": [{"path": f"@{group}", "tag_name": group} for group in groups],
    }}}


def log_metrics():
    metrics = [log_metric(f"skill_tracking.pr.{field}", PR_FILTER, PR_GROUPS, f"@{field}") for field in PR_DISTRIBUTIONS]
    metrics.append(log_metric("skill_tracking.pr.count", PR_FILTER, PR_GROUPS + ["green_on_open"]))
    metrics.append(log_metric("skill_tracking.session.count", SESSION_FILTER, SESSION_GROUPS))
    metrics += [log_metric(f"skill_tracking.session.{field}", SESSION_FILTER, SESSION_GROUPS, f"@{field}")
                for field in SESSION_DISTRIBUTIONS]
    return metrics


def scalar_query(query, aggregator="avg"):
    return {"data_source": "metrics", "name": "a", "query": query, "aggregator": aggregator}


def number(title, query, aggregator="avg", precision=1, unit=None):
    request = {"response_format": "scalar", "queries": [scalar_query(query, aggregator)], "formulas": [{"formula": "a"}]}
    definition = {"type": "query_value", "title": title, "precision": precision, "requests": [request]}
    if unit:
        definition["custom_unit"] = unit
    return {"definition": definition}


def green_on_open_share():
    merged = "sum:skill_tracking.pr.count" + MERGED_SCOPE + ".as_count()"
    green = merged.replace("{state:merged,", "{state:merged,green_on_open:true,")
    request = {"response_format": "scalar",
               "queries": [{**scalar_query(green, "sum"), "name": "green"}, {**scalar_query(merged, "sum"), "name": "merged"}],
               "formulas": [{"formula": "100 * green / merged"}]}
    return {"definition": {"type": "query_value", "title": "Green on open (merged PRs)", "precision": 0,
                           "custom_unit": "%", "requests": [request]}}


def ranking(title, query, aggregator="avg"):
    request = {"response_format": "scalar", "queries": [scalar_query(query, aggregator)],
               "formulas": [{"formula": "a", "limit": {"count": 15, "order": "desc"}}]}
    return {"definition": {"type": "toplist", "title": title, "requests": [request]}}


def group(title, widgets):
    return {"definition": {"type": "group", "title": title, "layout_type": "ordered", "widgets": widgets}}


def note(content):
    return {"definition": {"type": "note", "content": content, "background_color": "gray", "font_size": "14",
                           "text_align": "left", "show_tick": False, "has_padding": True}}


WEEK = ".rollup(sum, weekly, monday)"
WEEKLY_SPAN = "6mo"


def weekly_sum(metric, scope, extra_tag=None, by=None):
    if extra_tag:
        scope = "{" + extra_tag + "," + scope[1:]
    return f"sum:{weekly_metrics.PREFIX}.{metric}{scope}" + (f" by {{{by}}}" if by else "") + WEEK


def weekly_chart(title, queries, formula, display_type="bars"):
    request = {"response_format": "timeseries", "display_type": display_type,
               "queries": [{"data_source": "metrics", "name": name, "query": query} for name, query in queries.items()],
               "formulas": [{"formula": formula}]}
    return {"definition": {"type": "timeseries", "title": title, "show_legend": True, "legend_layout": "horizontal",
                           "time": {"live_span": WEEKLY_SPAN}, "requests": [request]}}


def weekly_count(title, metric, scope, by):
    return weekly_chart(title, {"a": weekly_sum(metric, scope, by=by)}, "a")


def weekly_mean(title, record_type, field, scope, by=None, factor=""):
    return weekly_chart(title, {"value": weekly_sum(f"{record_type}.{field}", scope, by=by),
                                "measured": weekly_sum(f"{record_type}.measured", scope, f"measure:{field}", by)},
                        f"{factor}value / measured", "line")


def weekly_trends():
    return group("Weekly trends (real session and PR dates; means, not medians)", [
        note("Sent as custom metrics stamped with the real date, so weeks line up with when the work happened. "
             f"Datadog only keeps them when **historical ingestion** is enabled for `{weekly_metrics.PREFIX}.*` "
             "(Metrics Catalog > Actions > Manage Historical Metrics). Historical metrics can't be distributions, so these are "
             "means. PR efficiency is by week opened, quality by week merged. Re-uploading the same exports replaces "
             "values rather than doubling them."),
        weekly_count("PRs opened per week by PR repo", "pr.opened", PR_SCOPE, "pr_repo"),
        weekly_count("Sessions per week by entry skill", "session.started", SESSION_SCOPE, "entry_skill"),
        weekly_count("PRs merged per week by PR repo", "pr.merged", PR_SCOPE, "pr_repo"),
        weekly_mean("Mean cost per PR (USD), week opened", "pr", "cost_usd_total", PR_SCOPE),
        weekly_mean("Mean time to PR (hours), week opened", "pr", "time_to_pr_hours", PR_SCOPE),
        weekly_mean("Mean interventions per PR, week opened", "pr", "interventions", PR_SCOPE),
        weekly_mean("Mean rework ratio, week merged", "pr", "rework_ratio", PR_SCOPE),
        weekly_mean("Mean human review threads per PR, week merged", "pr", "review_threads_human", PR_SCOPE),
        weekly_mean("Green on open (%), merged PRs by week opened", "pr", "green_on_open", PR_SCOPE, factor="100 * "),
        weekly_mean("Mean cost per PR by skill hash, week opened", "pr", "cost_usd_total", PR_SCOPE, "skill_hash"),
        weekly_mean("Mean rework ratio by skill hash, week merged", "pr", "rework_ratio", PR_SCOPE, "skill_hash"),
    ])


def dashboard():
    pr = lambda field, stat="p50": f"{stat}:skill_tracking.pr.{field}{PR_SCOPE}"
    merged = lambda field, stat="p50": f"{stat}:skill_tracking.pr.{field}{MERGED_SCOPE}"
    return {
        "title": DASHBOARD_TITLE,
        "description": "Quality and efficiency of braze-pde:developing-features and its wrappers. Hackathon prototype.",
        "layout_type": "ordered",
        "template_variables": [{"name": name, "prefix": name, "available_values": [], "default": "*"}
                               for name in ("pr_repo", "entry_skill", "driver", "skill_hash", "client")],
        "widgets": [
            note("Records above the weekly section are stamped with their **upload time**, because Datadog rejects logs "
                 "older than 18 hours. "
                 "Pick a time range that covers the upload; the real session and PR times are attributes on the logs "
                 "(`source:skill-tracking`). Uploading the same exports twice counts them twice. Cost is the PR total "
                 "across models. Session counts ignore the PR repo filter."),
            group("At a glance", [
                number("Skill PRs", "sum:skill_tracking.pr.count" + PR_SCOPE + ".as_count()", "sum", 0),
                number("Sessions", "sum:skill_tracking.session.count" + SESSION_SCOPE + ".as_count()", "sum", 0),
                number("Median cost per PR", pr("cost_usd_total"), unit="$", precision=2),
                number("Median time to PR", pr("time_to_pr_hours"), unit="h"),
                number("Median interventions per PR", pr("interventions")),
                number("Median rework ratio (merged)", merged("rework_ratio"), precision=2),
                green_on_open_share(),
            ]),
            group("Efficiency", [
                ranking("Median cost per PR (USD) by PR repo", pr("cost_usd_total") + " by {pr_repo}"),
                ranking("Median time to PR (hours) by PR repo", pr("time_to_pr_hours") + " by {pr_repo}"),
                ranking("Median interventions per PR by driver", pr("interventions") + " by {driver}"),
                ranking("Typed prompts per session (median) by entry skill",
                        f"p50:skill_tracking.session.typed_prompts{SESSION_SCOPE} by {{entry_skill}}"),
            ]),
            group("Quality (merged PRs)", [
                ranking("Median rework ratio by PR repo", merged("rework_ratio") + " by {pr_repo}"),
                ranking("Average human reviews by PR repo", merged("reviews_human", "avg") + " by {pr_repo}"),
                ranking("Average bot reviews by PR repo", merged("reviews_bot", "avg") + " by {pr_repo}"),
                ranking("Average human review threads by PR repo", merged("review_threads_human", "avg") + " by {pr_repo}"),
                ranking("Merged PRs by green on open",
                        "sum:skill_tracking.pr.count" + MERGED_SCOPE + ".as_count() by {green_on_open}", "sum"),
            ]),
            group("Skill versions", [
                ranking("Median cost per PR by skill hash", pr("cost_usd_total") + " by {skill_hash}"),
                ranking("Median rework ratio by skill hash", merged("rework_ratio") + " by {skill_hash}"),
                ranking("Skill PRs by skill hash", "sum:skill_tracking.pr.count" + PR_SCOPE + ".as_count() by {skill_hash}", "sum"),
            ]),
            weekly_trends(),
        ],
    }


def api(method, path, body, environ):
    site = environ.get("DD_SITE", "datadoghq.com")
    request = urllib.request.Request(
        f"https://api.{site}{path}", data=json.dumps(body).encode(), method=method,
        headers={"Content-Type": "application/json", "DD-API-KEY": environ["DD_API_KEY"],
                 "DD-APPLICATION-KEY": environ["DD_APP_KEY"]})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read() or b"{}")


def create_log_metrics(environ):
    for metric in log_metrics():
        name = metric["data"]["id"]
        try:
            api("POST", "/api/v2/logs/config/metrics", metric, environ)
            print(f"created  {name}")
        except urllib.error.HTTPError as error:
            if error.code != 409:
                raise SystemExit(f"{name}: HTTP {error.code} {error.read().decode()[:300]}")
            print(f"exists   {name}")


def create_dashboard(environ):
    result = api("POST", "/api/v1/dashboard", dashboard(), environ)
    site = environ.get("DD_SITE", "datadoghq.com")
    return f"https://app.{site}{result.get('url', '/dashboard/' + result.get('id', ''))}"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("exports", nargs="*", help="export JSON files to upload")
    parser.add_argument("--no-upload", action="store_true", help="create metrics and dashboard only")
    parser.add_argument("--no-dashboard", action="store_true", help="skip creating the dashboard")
    parser.add_argument("--write-dashboard", metavar="PATH", help="write the dashboard JSON for UI import and exit")
    args = parser.parse_args(argv)

    if args.write_dashboard:
        Path(args.write_dashboard).write_text(json.dumps(dashboard(), indent=2))
        print(f"Wrote {args.write_dashboard}. Import it in Datadog: Dashboards > New Dashboard > Import dashboard JSON.")
        return
    missing = [key for key in ("DD_API_KEY", "DD_APP_KEY") if not os.environ.get(key)]
    if missing:
        raise SystemExit(f"Export {' and '.join(missing)} first.")
    if not args.no_upload and not args.exports:
        raise SystemExit("Give the export files to upload, or pass --no-upload.")

    create_log_metrics(os.environ)
    if not args.no_upload:
        print(f"Waiting {METRIC_ACTIVATION_SECONDS}s so the new metrics count the upload...")
        time.sleep(METRIC_ACTIVATION_SECONDS)
        track = Path(__file__).with_name("track.py")
        subprocess.run([sys.executable, str(track), "upload", *args.exports], check=True)
    if not args.no_dashboard:
        print(f"Dashboard: {create_dashboard(os.environ)}")


if __name__ == "__main__":
    main()
