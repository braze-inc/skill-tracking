import hashlib
import json
import subprocess
from pathlib import Path

BOT_LOGINS = {"cursor"}
OK_CONCLUSIONS = {"success", "neutral", "skipped"}
FAILED_CONCLUSIONS = {"failure", "timed_out", "action_required", "startup_failure"}


class GithubError(Exception):
    def __init__(self, kind):
        super().__init__(kind)
        self.kind = kind


class GithubClient:
    """Reads GitHub through `gh api`; immutable responses are cached on disk."""

    def __init__(self, cache_dir, runner=None):
        self.cache_dir = Path(cache_dir)
        self.runner = runner or self._run_gh
        self.error_counts = {}

    @staticmethod
    def _run_gh(path, paginate):
        command = ["gh", "api", path] + (["--paginate", "--slurp"] if paginate else [])
        result = subprocess.run(command, capture_output=True, text=True, timeout=120)
        if result.returncode != 0:
            raise GithubError("not_found" if "404" in result.stderr else "other")
        return json.loads(result.stdout)

    def get(self, path, paginate=False, cacheable=True):
        cache_file = self.cache_dir / (hashlib.sha256(f"{path}|{paginate}".encode()).hexdigest() + ".json")
        if cacheable and cache_file.is_file():
            return json.loads(cache_file.read_text())
        try:
            data = self.runner(path, paginate)
        except (GithubError, OSError, ValueError, subprocess.SubprocessError) as error:
            kind = error.kind if isinstance(error, GithubError) else "other"
            self.error_counts[kind] = self.error_counts.get(kind, 0) + 1
            raise GithubError(kind) from None
        if paginate:
            data = flatten_pages(data)
        if cacheable:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps(data))
        return data


def flatten_pages(pages):
    items = []
    for page in pages:
        if isinstance(page, list):
            items.extend(page)
        elif isinstance(page, dict):
            items.extend(page.get("check_runs", []))
    return items


def is_bot(user):
    login = (user or {}).get("login") or ""
    return (user or {}).get("type") == "Bot" or login.endswith("[bot]") or login in BOT_LOGINS


def commit_date(commit):
    detail = commit["commit"]
    return (detail.get("committer") or {}).get("date") or (detail.get("author") or {}).get("date")


def churn(client, repo, sha):
    stats = client.get(f"repos/{repo}/commits/{sha}").get("stats") or {}
    return int(stats.get("additions", 0)) + int(stats.get("deletions", 0))


def split_commits_at_open(commits, opened_at):
    """Non-merge commits dated at/before vs after the PR was opened (ISO-8601 Z strings sort lexically)."""
    before, after = [], []
    for commit in commits:
        (before if commit_date(commit) <= opened_at else after).append(commit)
    return before, after


def split_rebased_commits_at_open(commits, opened_at):
    """Like split_commits_at_open, but when no committer date is at/before the opening (the branch was rebased or
    force-pushed after it, which rewrites committer dates) split by author date, which a rebase keeps."""
    before, after = split_commits_at_open(commits, opened_at)
    if before:
        return before, after
    authored_before = {c["sha"] for c in commits if ((c["commit"].get("author") or {}).get("date") or "~") <= opened_at}
    return ([c for c in commits if c["sha"] in authored_before],
            [c for c in commits if c["sha"] not in authored_before])


def head_at_open(commits, opened_at):
    before, _ = split_commits_at_open(commits, opened_at)
    return before[-1]["sha"] if before else None


def rework_ratio(client, repo, commits, opened_at):
    non_merge = [c for c in commits if len(c.get("parents") or []) < 2]
    before, after = split_rebased_commits_at_open(non_merge, opened_at)
    baseline = sum(churn(client, repo, c["sha"]) for c in before)
    if baseline == 0:
        return None
    return round(sum(churn(client, repo, c["sha"]) for c in after) / baseline, 4)


def green_status(status, check_runs):
    """True only if everything reported succeeded; False on any failure; None if nothing reported or still running."""
    states = [status.get("state")] if status.get("total_count") else []
    conclusions = [run.get("conclusion") for run in check_runs]
    if any(s in ("failure", "error") for s in states) or any(c in FAILED_CONCLUSIONS for c in conclusions):
        return False
    if not states and not conclusions:
        return None
    if all(s == "success" for s in states) and all(c in OK_CONCLUSIONS for c in conclusions):
        return True
    return None


def fetch_pull_request(client, repo, number):
    """Metadata for any PR; quality fields only for merged PRs. Raises GithubError if the PR itself is unreadable."""
    pull = client.get(f"repos/{repo}/pulls/{number}", cacheable=False)
    state = "merged" if pull.get("merged_at") else pull.get("state")
    result = {
        "pr_repo": repo, "pr_number": number, "state": state if state in ("open", "closed", "merged") else None,
        "opened_at": pull.get("created_at"), "merged_at": pull.get("merged_at"),
        "rework_ratio": None, "reviews_human": None, "reviews_bot": None, "review_changes_requested": None,
        "review_threads_human": None, "review_threads_bot": None, "green_on_open": None,
        "_head_ref": (pull.get("head") or {}).get("ref"),
    }
    if state != "merged":
        return result
    quality_steps = (
        ("rework_ratio", lambda: rework_for_pull(client, repo, number, pull["created_at"])),
        ("reviews", lambda: count_reviews(
            client.get(f"repos/{repo}/pulls/{number}/reviews", paginate=True), (pull.get("user") or {}).get("login"))),
        ("review_threads", lambda: count_threads(client, repo, number)),
        ("green_on_open", lambda: green_for_pull(client, repo, number, pull["created_at"])),
    )
    for field, compute in quality_steps:
        try:
            value = compute()
        except GithubError:
            continue
        if field == "review_threads":
            result["review_threads_human"], result["review_threads_bot"] = value
        elif field == "reviews":
            result["reviews_human"], result["reviews_bot"], result["review_changes_requested"] = value
        else:
            result[field] = value
    return result


def rework_for_pull(client, repo, number, opened_at):
    return rework_ratio(client, repo, client.get(f"repos/{repo}/pulls/{number}/commits", paginate=True), opened_at)


def count_reviews(reviews, author):
    """(human, bot, changes requested) over submitted reviews; the author's own thread replies, which GitHub stores as reviews, are skipped."""
    submitted = [r for r in reviews if r.get("state") != "PENDING" and (r.get("user") or {}).get("login") != author]
    bots = sum(is_bot(r.get("user")) for r in submitted)
    return len(submitted) - bots, bots, sum(r.get("state") == "CHANGES_REQUESTED" for r in submitted)


def count_threads(client, repo, number):
    comments = client.get(f"repos/{repo}/pulls/{number}/comments", paginate=True)
    top_level = [c for c in comments if not c.get("in_reply_to_id")]
    bots = sum(is_bot(c.get("user")) for c in top_level)
    return len(top_level) - bots, bots


def green_for_pull(client, repo, number, opened_at):
    sha = head_at_open(client.get(f"repos/{repo}/pulls/{number}/commits", paginate=True), opened_at)
    if sha is None:
        return None
    status = client.get(f"repos/{repo}/commits/{sha}/status")
    checks = client.get(f"repos/{repo}/commits/{sha}/check-runs", paginate=True)
    return green_status(status, checks)
