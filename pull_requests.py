from collections import defaultdict
from datetime import timedelta

from schema import SCHEMA_VERSION
from transcripts import add_usage, bucket_fields, format_timestamp, new_bucket, parse_timestamp, ticket_in_branch

PRE_PR_WINDOW = timedelta(hours=4)
PULL_REQUEST_FIELDS = {
    "state": None, "opened_at": None, "merged_at": None, "rework_ratio": None, "reviews_human": None, "reviews_bot": None,
    "review_changes_requested": None, "review_threads_human": None, "review_threads_bot": None, "green_on_open": None,
}


def public_record(value):
    if isinstance(value, dict):
        return {key: public_record(item) for key, item in value.items() if not key.startswith("_")}
    if isinstance(value, list):
        return [public_record(item) for item in value]
    return value


def ticket_for_moment(tickets, moment):
    owner = tickets[0]["ticket_key"] if tickets else None
    for ticket in tickets:
        if ticket["from"] <= moment:
            owner = ticket["ticket_key"]
    return owner


def hours_between(start, end):
    hours = (parse_timestamp(end) - parse_timestamp(start)).total_seconds() / 3600
    return round(hours, 3) if hours >= 0 else None


def matches_branch(location, head_ref):
    return bool(head_ref) and location in (head_ref, head_ref.replace("/", "-"))


def location_owner(location, head_refs):
    """The Skill PR whose head branch matches the line's branch, else its worktree folder; None when neither matches."""
    for candidate in location or ():
        for key, head_ref in head_refs.items():
            if candidate and matches_branch(candidate, head_ref):
                return key
    return None


def owner_function(session, head_refs):
    """Returns moment -> PR key (or None) for one session, or None when nothing in it can be tied to a Skill PR.
    A line goes to the PR whose head branch matches where it ran. A line that matches no PR (main, design work, branches
    that never got a PR) stays unattributed, unless this session created a PR within PRE_PR_WINDOW after it and before the
    line's location changed: then it is the work before a PR opened from elsewhere (e.g. a deployments PR from main) and goes to that PR."""
    changes = [(moment, location_owner(location, head_refs)) for moment, location in session["_location_changes"]]
    created = sorted((parse_timestamp(moment), key) for key, moment in session["_created_prs"].items())
    if not created and not any(key for _, key in changes):
        return None

    def owner(moment):
        current, stretch_end = None, None
        for index, (start, key) in enumerate(changes):
            if start <= moment:
                current = key
                stretch_end = changes[index + 1][0] if index + 1 < len(changes) else None
        if current:
            return current
        return next((key for created_at, key in created if moment <= created_at <= moment + PRE_PR_WINDOW
                     and (stretch_end is None or created_at < stretch_end)), None)
    return owner


def attribute_session(session, head_refs):
    """{pr_key: (fields, first activity)} for the session's tokens, typed prompts and interrupts.
    First activity is the PR's first line in this session, but not before the session first invoked the skill."""
    owner = owner_function(session, head_refs)
    if owner is None:
        return {}
    started_at = parse_timestamp(session["started_at"])
    first_invocation = parse_timestamp(session["_first_invocation_at"])
    buckets, firsts = defaultdict(new_bucket), {}

    def take(moment):
        moment = moment or started_at
        key = owner(moment)
        if key is None:
            return None
        firsts[key] = min(firsts.get(key, moment), moment)
        return buckets[key]

    for moment, model, usage in session["_usage"]:
        bucket = take(moment)
        if bucket is not None:
            add_usage(bucket, model, usage)
    for field, key in (("typed", "typed_prompts"), ("interrupt", "interrupts")):
        for moment in session["_prompt_moments"][field]:
            bucket = take(moment)
            if bucket is not None:
                bucket[key] += 1
    return {key: (bucket_fields(bucket), max(firsts[key], first_invocation)) for key, bucket in buckets.items()}


def merge_buckets(fields_list):
    tokens = defaultdict(lambda: {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0})
    costs, typed, interrupts = {}, 0, 0
    for fields in fields_list:
        typed += fields["typed_prompts"]
        interrupts += fields["interrupts"]
        for model, counts in fields["tokens_by_model"].items():
            for field, count in counts.items():
                tokens[model][field] += count
            cost, previous = fields["_cost_usd_by_model"].get(model), costs.get(model, 0.0)
            costs[model] = None if cost is None or previous is None else previous + cost
    cost_by_model = {model: None if cost is None else round(cost, 6) for model, cost in sorted(costs.items())}
    total = None if not cost_by_model or None in cost_by_model.values() else round(sum(cost_by_model.values()), 6)
    return dict(sorted(tokens.items())), cost_by_model, total, typed, interrupts


def build_pull_requests(sessions, fetch_pull_request):
    """One record per Skill PR: a PR a developing-features session created, with all work on its branch, review cycle included."""
    creators = {}
    for session in sorted(sessions, key=lambda s: s["started_at"]):
        session["_created_prs"] = {f"{pr['pr_repo']}#{pr['pr_number']}": session["_pr_moments"][f"{pr['pr_repo']}#{pr['pr_number']}"]
                                   for pr in session["prs"]}
        for key in session["_created_prs"]:
            creators.setdefault(key, session)
    details = {}
    for key in creators:
        repo, number = key.rsplit("#", 1)
        details[key] = fetch_pull_request(repo, int(number)) or {}
    head_refs = {key: detail.get("_head_ref") for key, detail in details.items()}

    work = defaultdict(list)
    for session in sessions:
        for key, (fields, first_activity) in attribute_session(session, head_refs).items():
            work[key].append((session, fields, first_activity))

    records = []
    for key, creator in creators.items():
        repo, number = key.rsplit("#", 1)
        detail = details[key]
        contributions = sorted(work.get(key, []), key=lambda item: item[0]["started_at"])
        contributing_sessions = [session for session, _, _ in contributions] or [creator]
        tokens, cost_by_model, cost_total, typed, interrupts = merge_buckets([fields for _, fields, _ in contributions])
        first_activity = format_timestamp(min(first for _, _, first in contributions)) if contributions else creator["_first_invocation_at"]
        opened_at = detail.get("opened_at") or creator["_pr_moments"][key]
        hashes = {session["skill_hash"] for session in contributing_sessions}
        ticket_key = ticket_in_branch(head_refs.get(key)) or ticket_for_moment(creator["tickets"], creator["_pr_moments"][key])
        records.append({
            "schema_version": SCHEMA_VERSION,
            "record_type": "pr",
            "engineer_id": creator["engineer_id"],
            "pr_repo": repo,
            "pr_number": int(number),
            "client": creator["client"],
            "ticket_key": ticket_key,
            "entry_skill": creator["entry_skill"],
            "driver": creator["driver"],
            "skill_hash": hashes.pop() if len(hashes) == 1 else "mixed",
            "session_count": len(contributing_sessions),
            "session_id_hashes": [session["session_id_hash"] for session in contributing_sessions],
            "tokens_by_model": tokens,
            "cost_usd_by_model": cost_by_model,
            "cost_usd_total": cost_total,
            "typed_prompts": typed,
            "interrupts": interrupts,
            "interventions": typed + interrupts,
            "first_activity_at": first_activity,
            "time_to_pr_hours": hours_between(first_activity, opened_at) if contributions else None,
            **PULL_REQUEST_FIELDS,
            **{field: value for field, value in detail.items() if field in PULL_REQUEST_FIELDS},
            "opened_at": opened_at,
        })
    return sorted(records, key=lambda record: record["opened_at"])


def refresh_github_fields(pull_requests, fetch_pull_request):
    """Overwrite exported GitHub fields with a fresh lookup, so every export is judged by the same GitHub data.
    A field the lookup can't fill keeps its exported value; an unreadable PR keeps all of them. Returns the PRs refreshed."""
    refreshed = 0
    for pull_request in pull_requests:
        fresh = fetch_pull_request(pull_request["pr_repo"], pull_request["pr_number"])
        if fresh is None:
            continue
        refreshed += 1
        for field in PULL_REQUEST_FIELDS:
            if fresh[field] is not None:
                pull_request[field] = fresh[field]
    return refreshed


def unattributed_output_share(sessions, pull_requests):
    """Share of output tokens in in-scope sessions that no Skill PR received (work that never became a PR)."""
    total = sum(t["output"] for s in sessions for t in s["tokens_by_model"].values())
    attributed = sum(t["output"] for pr in pull_requests for t in pr["tokens_by_model"].values())
    return round(1 - attributed / total, 3) if total else None

