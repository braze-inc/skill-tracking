import json
import os
import sys
import time
import urllib.error
import urllib.request

from schema import validate_record

MAX_LOGS = 1000
MAX_BYTES = 5_000_000
SOURCE = "skill-tracking"
SERVICE = "developing-features"
RETRY_DELAYS_SECONDS = (5, 15, 45, 120)


def is_transient(error):
    """Worth retrying: no network yet (a laptop just woke), a timeout, rate limiting or a server error."""
    if isinstance(error, urllib.error.HTTPError):
        return error.code == 429 or error.code >= 500
    return isinstance(error, (urllib.error.URLError, TimeoutError, ConnectionError))


def describe_error(error):
    if isinstance(error, urllib.error.HTTPError):
        return f"HTTP {error.code}"
    if isinstance(error, urllib.error.URLError):
        return str(error.reason)
    return str(error) or type(error).__name__


def with_retries(opener, delays=RETRY_DELAYS_SECONDS, sleep=time.sleep):
    """Wraps an opener so transient failures are retried after each delay in turn; the last failure is raised."""
    def open_with_retries(request, timeout):
        for delay in (*delays, None):
            try:
                return opener(request, timeout=timeout)
            except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
                if delay is None or not is_transient(error):
                    raise
                print(f"warning: {request.full_url} failed ({describe_error(error)}); retrying in {delay}s", file=sys.stderr)
                sleep(delay)
    return open_with_retries


def default_opener():
    return with_retries(urllib.request.urlopen)


def merge_exports(exports):
    sessions, pull_requests = {}, {}
    for export in sorted(exports, key=lambda e: e.get("generated_at", "")):
        for session in export.get("sessions", []):
            sessions[session["session_id_hash"]] = session
        for pull_request in export.get("pull_requests", []):
            pull_requests[(pull_request["engineer_id"], pull_request["pr_repo"], pull_request["pr_number"])] = pull_request
    return list(sessions.values()), list(pull_requests.values())


def tags_for(record):
    tags = [f"record_type:{record['record_type']}", f"entry_skill:{record['entry_skill']}",
            f"driver:{record['driver']}", f"client:{record['client']}", f"skill_hash:{record['skill_hash']}"]
    if record["record_type"] == "pr":
        tags.append(f"pr_repo:{record['pr_repo']}")
    return ",".join(tags)


def to_log(record, now_millis):
    validate_record(record)
    return {
        **record,
        "ddsource": SOURCE,
        "service": SERVICE,
        "ddtags": tags_for(record),
        "message": f"skill-tracking {record['record_type']}",
        "timestamp": now_millis,
    }


def batch_logs(logs, max_logs=MAX_LOGS, max_bytes=MAX_BYTES):
    batches, current, size = [], [], 2
    for log in logs:
        encoded = len(json.dumps(log).encode()) + 1
        if current and (len(current) >= max_logs or size + encoded > max_bytes):
            batches.append(current)
            current, size = [], 2
        current.append(log)
        size += encoded
    if current:
        batches.append(current)
    return batches


def intake_url(environ=os.environ):
    return f"https://http-intake.logs.{environ.get('DD_SITE', 'datadoghq.com')}/api/v2/logs"


def post_batches(batches, url, api_key, opener=None):
    opener = opener or default_opener()
    for batch in batches:
        request = urllib.request.Request(
            url, data=json.dumps(batch).encode(), method="POST",
            headers={"Content-Type": "application/json", "DD-API-KEY": api_key},
        )
        with opener(request, timeout=30) as response:
            if response.status >= 300:
                raise RuntimeError(f"intake returned HTTP {response.status}")


def api_key_is_valid(api_key, environ=os.environ, opener=None):
    opener = opener or default_opener()
    site = environ.get("DD_SITE", "datadoghq.com")
    request = urllib.request.Request(f"https://api.{site}/api/v1/validate", headers={"DD-API-KEY": api_key})
    try:
        with opener(request, timeout=30) as response:
            return json.loads(response.read() or b"{}").get("valid") is True
    except urllib.error.HTTPError as error:
        if error.code == 403:
            return False
        raise
