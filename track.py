#!/usr/bin/env python3
import argparse
import getpass
import json
import os
import statistics
import subprocess
import sys
import time
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

MINIMUM_PYTHON = (3, 12)
if sys.version_info < MINIMUM_PYTHON:
    sys.exit(f"error: skill-tracking needs Python {'.'.join(map(str, MINIMUM_PYTHON))} or newer; "
             f"{sys.executable} is {sys.version.split()[0]}")

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import upload as uploader
import weekly_job
import weekly_metrics
from pull_requests import build_pull_requests, public_record, refresh_github_fields, unattributed_output_share
from github import GithubClient, GithubError, fetch_pull_request
from prices import PRICES
from schema import SCHEMA_VERSION, ValidationError, validate_export, validate_record
from transcripts import collect_sessions, format_timestamp

DEFAULT_PROJECTS = Path.home() / ".claude" / "projects"
DEFAULT_PLUGINS_CACHE = Path.home() / ".claude" / "plugins" / "cache" / "braze-agent-plugins"
DEFAULT_CACHE = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "skill-tracking"
DEFAULT_EXPORT = "skill-tracking-export.json"
PR_WORK_MARGIN = timedelta(days=14)
WEEKDAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]


def warn(message):
    print(f"warning: {message}", file=sys.stderr)


def github_problem():
    """Why `gh` can't be used, or None when it is installed and signed in."""
    try:
        result = subprocess.run(["gh", "auth", "status"], capture_output=True, text=True, timeout=30)
    except FileNotFoundError:
        return "the gh CLI is not installed"
    except (OSError, subprocess.SubprocessError):
        return "the gh CLI could not be run"
    return None if result.returncode == 0 else "the gh CLI is not signed in (run `gh auth login`)"


def github_lookup(client):
    def lookup(repo, number):
        try:
            return fetch_pull_request(client, repo, number)
        except GithubError:
            return None
    return lookup


def refresh_from_github(pull_requests, cache_dir):
    problem = github_problem()
    if problem:
        warn(f"{problem}; uploading the GitHub data as exported.")
        return
    client = GithubClient(cache_dir)
    refreshed = refresh_github_fields(pull_requests, github_lookup(client))
    print(f"refreshed GitHub data for {refreshed} of {len(pull_requests)} PRs", file=sys.stderr)
    if client.error_counts:
        warn(f"GitHub lookups failed: {client.error_counts}")


def build_export(args, now):
    if not args.no_github:
        problem = github_problem()
        if problem:
            warn(f"{problem}; collecting without PR data.")
            args.no_github = True
    sessions = args.read_sessions(args, now - timedelta(days=args.since_days))
    client = GithubClient(args.cache_dir)
    pull_requests = build_pull_requests(sessions, (lambda r, n: None) if args.no_github else github_lookup(client))
    export = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": format_timestamp(now),
        "sessions": [public_record(s) for s in sessions],
        "pull_requests": [public_record(pr) for pr in pull_requests],
    }
    validate_export(export)
    if client.error_counts:
        warn(f"GitHub lookups failed: {client.error_counts}")
    return export


def collect(args):
    export = build_export(args, datetime.now(timezone.utc))
    Path(args.export).write_text(json.dumps(export, indent=1))
    unpriced = sorted({m for s in export["sessions"] for m in s["tokens_by_model"] if m not in PRICES})
    if unpriced:
        warn(f"unpriced models (cost null): {', '.join(unpriced)}")
    summary(argparse.Namespace(exports=[args.export]))
    written = Path(args.export).resolve()
    print(f"\nWrote {written}. Check it, then send it to the organizer.")
    if sys.platform == "darwin":
        print(f"To show it in Finder: open -R '{written}'")


def send(args):
    """Collect the last weeks and send them as weekly metrics: what the scheduled job runs."""
    try:
        send_weekly_metrics(args)
    except (urllib.error.URLError, TimeoutError, ConnectionError, RuntimeError) as error:
        sys.exit(f"{format_timestamp(datetime.now(timezone.utc))} error: could not reach Datadog "
                 f"({uploader.describe_error(error)}); nothing more was "
                 "sent. The next run sends these weeks again.")


def send_weekly_metrics(args):
    now = datetime.now(timezone.utc)
    api_key = None
    if not args.dry_run:
        api_key = os.environ.get("DD_API_KEY") or weekly_job.keychain_key()
        if not api_key:
            sys.exit(f"error: no Datadog API key; run `{args.tool_name} schedule` first, or set DD_API_KEY")
        if not uploader.api_key_is_valid(api_key):
            sys.exit("error: Datadog rejected the API key; run `schedule --new-key` to replace it")
    export = build_export(args, now)
    state_dir = Path(args.state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / f"{args.tool_name}-last-export.json").write_text(json.dumps(export, indent=1))
    pr_work_since = now - timedelta(days=args.since_days) + PR_WORK_MARGIN
    series = weekly_metrics.build_series(export["sessions"] + export["pull_requests"], int(now.timestamp()),
                                         int(pr_work_since.timestamp()))
    print(f"{format_timestamp(now)} collected {len(export['sessions'])} sessions and {len(export['pull_requests'])} PRs "
          f"from the last {args.since_days} days")
    if args.dry_run:
        print(f"dry-run: {len(series)} weekly metric series; nothing sent")
        return
    weekly_metrics.post_series(series, weekly_metrics.series_url(), api_key)
    print(f"sent {len(series)} weekly metric series")


def schedule(args):
    if sys.platform != "darwin":
        sys.exit("error: the scheduled job is macOS-only; run `send` from your own scheduler instead")
    api_key = None if args.new_key else weekly_job.keychain_key()
    if api_key and not uploader.api_key_is_valid(api_key):
        warn("the stored Datadog API key was rejected; enter it again")
        api_key = None
    if not api_key:
        api_key = getpass.getpass("Datadog API key (Data Eng API Key; input hidden): ").strip()
        if not uploader.api_key_is_valid(api_key):
            sys.exit(f"error: Datadog rejected that key ({len(api_key)} characters; a key is 32); nothing was changed")
        weekly_job.store_key(api_key)
        print("Stored the key in your login Keychain.")
    problem = github_problem()
    if problem:
        warn(f"{problem}; the job will send sessions without PR data until you fix it.")
    archive = weekly_job.install_archive(args.tool_name, args.entry_point, Path(args.state_dir))
    path_entries = weekly_job.path_entries()
    python_command = weekly_job.python_command(path_entries)
    if python_command != weekly_job.ENV_PYTHON:
        warn(f"no python3 {'.'.join(map(str, MINIMUM_PYTHON))}+ on the job's PATH; the job runs {sys.executable}, "
             "so run `schedule` again after upgrading or moving that Python.")
    agent = weekly_job.launch_agent(args.tool_name, python_command, archive, args.weekday, args.hour, path_entries)
    weekly_job.load(args.tool_name, agent)
    day = "day" if args.weekday is None else WEEKDAYS[args.weekday]
    print(f"Scheduled: every {day} at {args.hour:02d}:00 (or at the next wake). Log: {weekly_job.log_path(args.tool_name)}")
    if not args.no_run_now:
        print("Sending now to check it works...")
        subprocess.run([sys.executable, str(archive), "send"], check=False)


def unschedule(args):
    weekly_job.remove(args.tool_name, Path(args.state_dir))
    if args.forget_key:
        weekly_job.forget_key()
    print("Removed the scheduled job" + (" and the stored key." if args.forget_key else ". The key stays in your Keychain."))


def load_exports(paths):
    exports = []
    for path in paths:
        export = json.loads(Path(path).read_text())
        for pull_request in export.get("pull_requests", []):
            pull_request.setdefault("client", "claude-code")
        validate_export(export)
        exports.append(export)
    return exports


def median(values):
    values = [v for v in values if v is not None]
    return round(statistics.median(values), 3) if values else "n/a"


def counts(values):
    tally = {}
    for value in values:
        tally[value] = tally.get(value, 0) + 1
    return ", ".join(f"{'unknown' if k is None else k}={v}" for k, v in sorted(tally.items(), key=lambda item: str(item[0]))) or "none"


def summary(args):
    sessions, pull_requests = uploader.merge_exports(load_exports(args.exports))
    merged = [pr for pr in pull_requests if pr["state"] == "merged"]
    rows = [
        ("sessions", len(sessions)),
        ("sessions by entry skill", counts(s["entry_skill"] for s in sessions)),
        ("sessions by driver", counts(s["driver"] for s in sessions)),
        ("engineers", len({s["engineer_id"] for s in sessions})),
        ("skill PRs by state", counts(pr["state"] for pr in pull_requests)),
        ("skill PRs by repo", counts(pr["pr_repo"] for pr in pull_requests)),
        ("output tokens not tied to a PR", unattributed_output_share(sessions, pull_requests)),
        ("median cost per PR, total (USD)", median(pr["cost_usd_total"] for pr in pull_requests)),
    ]
    models = sorted({m for pr in pull_requests for m in pr["cost_usd_by_model"]})
    rows += [(f"  median cost, {m}", median(pr["cost_usd_by_model"].get(m) for pr in pull_requests)) for m in models]
    rows += [
        ("median time to PR (hours)", median(pr["time_to_pr_hours"] for pr in pull_requests)),
        ("median interventions per PR", median(pr["interventions"] for pr in pull_requests)),
        ("median sessions per PR", median(pr["session_count"] for pr in pull_requests)),
        ("median rework ratio (merged)", median(pr["rework_ratio"] for pr in merged)),
        ("median human / bot reviews (merged)",
         f"{median(pr['reviews_human'] for pr in merged)} / {median(pr['reviews_bot'] for pr in merged)}"),
        ("median changes-requested reviews (merged)", median(pr["review_changes_requested"] for pr in merged)),
        ("median human / bot threads (merged)",
         f"{median(pr['review_threads_human'] for pr in merged)} / {median(pr['review_threads_bot'] for pr in merged)}"),
        ("green on open (merged)", counts(pr["green_on_open"] for pr in merged)),
    ]
    width = max(len(label) for label, _ in rows)
    for label, value in rows:
        print(f"{label:<{width}}  {value}")


def upload(args):
    sessions, pull_requests = uploader.merge_exports(load_exports(args.exports))
    if not args.no_github_refresh:
        refresh_from_github(pull_requests, args.cache_dir)
    now_millis = int(time.time() * 1000)
    logs = [] if args.no_logs else [uploader.to_log(record, now_millis) for record in sessions + pull_requests]
    batches = uploader.batch_logs(logs)
    series = [] if args.no_metrics else weekly_metrics.build_series(sessions + pull_requests, now_millis // 1000)
    if args.dry_run:
        print(f"dry-run: {len(logs)} logs in {len(batches)} batch(es), {len(series)} weekly metric series; nothing sent")
        if logs:
            print(json.dumps(logs[0], indent=1))
        if series:
            print(json.dumps(series[0], indent=1))
        return
    api_key = os.environ.get("DD_API_KEY")
    if not api_key:
        sys.exit("error: DD_API_KEY is not set")
    if not args.intake_url and not uploader.api_key_is_valid(api_key):
        sys.exit(f"error: Datadog rejected DD_API_KEY ({len(api_key)} characters); check it was pasted whole")
    if logs:
        uploader.post_batches(batches, args.intake_url or uploader.intake_url(), api_key)
        print(f"uploaded {len(logs)} logs in {len(batches)} batch(es)")
    if series:
        weekly_metrics.post_series(series, weekly_metrics.series_url(), api_key)
        print(f"sent {len(series)} weekly metric series (dropped by Datadog unless historical ingestion is enabled "
              f"for {weekly_metrics.PREFIX}.*)")


def read_claude_code_sessions(args, cutoff):
    return collect_sessions(args.projects_dir, args.plugins_cache, cutoff)


def build_parser(description="Measure Claude Code skill quality and efficiency (metadata only).",
                 read_sessions=read_claude_code_sessions, source_arguments=None, default_export=DEFAULT_EXPORT,
                 tool_name="skill-tracking", entry_point="track:main"):
    parser = argparse.ArgumentParser(description=description)
    parser.set_defaults(tool_name=tool_name, entry_point=entry_point, read_sessions=read_sessions)
    commands = parser.add_subparsers(dest="command", required=True)

    def add_source_arguments(command_parser, since_days):
        command_parser.add_argument("--since-days", type=int, default=since_days)
        if source_arguments:
            source_arguments(command_parser)
        else:
            command_parser.add_argument("--projects-dir", default=str(DEFAULT_PROJECTS))
        command_parser.add_argument("--plugins-cache", default=str(DEFAULT_PLUGINS_CACHE))
        command_parser.add_argument("--cache-dir", default=str(DEFAULT_CACHE))
        command_parser.add_argument("--no-github", action="store_true", help="skip GitHub lookups")

    collect_parser = commands.add_parser("collect", help="parse chats and GitHub into an export file")
    add_source_arguments(collect_parser, 30)
    collect_parser.add_argument("--export", default=str(default_export))
    collect_parser.set_defaults(handler=collect)
    send_parser = commands.add_parser("send", help="collect recent weeks and send them as weekly metrics (the scheduled job)")
    add_source_arguments(send_parser, 45)
    send_parser.add_argument("--state-dir", default=str(weekly_job.STATE_DIR))
    send_parser.add_argument("--dry-run", action="store_true")
    send_parser.set_defaults(handler=send)
    schedule_parser = commands.add_parser("schedule", help="store the Datadog key and run `send` daily (macOS)")
    schedule_parser.add_argument("--weekday", type=int, choices=range(7),
                                 help="run weekly on this day instead of daily (0 = Sunday)")
    schedule_parser.add_argument("--hour", type=int, default=10, choices=range(24))
    schedule_parser.add_argument("--new-key", action="store_true", help="replace the stored Datadog key")
    schedule_parser.add_argument("--no-run-now", action="store_true", help="don't send once right away")
    schedule_parser.add_argument("--state-dir", default=str(weekly_job.STATE_DIR))
    schedule_parser.set_defaults(handler=schedule)
    unschedule_parser = commands.add_parser("unschedule", help="remove the scheduled job")
    unschedule_parser.add_argument("--forget-key", action="store_true", help="also delete the stored Datadog key")
    unschedule_parser.add_argument("--state-dir", default=str(weekly_job.STATE_DIR))
    unschedule_parser.set_defaults(handler=unschedule)
    summary_parser = commands.add_parser("summary", help="print aggregates for one or more exports")
    summary_parser.add_argument("exports", nargs="+")
    summary_parser.set_defaults(handler=summary)
    upload_parser = commands.add_parser("upload", help="send exports to Datadog (logs and weekly metrics)")
    upload_parser.add_argument("exports", nargs="+")
    upload_parser.add_argument("--dry-run", action="store_true")
    upload_parser.add_argument("--intake-url", help="override the intake URL (for local fake servers)")
    upload_parser.add_argument("--no-github-refresh", action="store_true",
                               help="upload PR GitHub fields as exported instead of re-fetching them")
    upload_parser.add_argument("--cache-dir", default=str(DEFAULT_CACHE))
    upload_parser.add_argument("--no-logs", action="store_true", help="send only the weekly metrics")
    upload_parser.add_argument("--no-metrics", action="store_true", help="send only the logs")
    upload_parser.set_defaults(handler=upload)
    return parser


def main(argv=None, parser=None):
    args = (parser or build_parser()).parse_args(argv)
    try:
        args.handler(args)
    except ValidationError as error:
        sys.exit(f"error: validation failed: {error}")


if __name__ == "__main__":
    main()
