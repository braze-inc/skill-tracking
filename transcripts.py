import hashlib
import json
import os
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from prices import message_cost
from schema import SCHEMA_VERSION, SKILL_NAME, MODEL

CORE_SKILL = "braze-pde:developing-features"
WRAPPER_SKILL = "braze-currents:developing-currents-features"
AGENT_SKILLS = {"braze-swe-bot:working-sprint": "working-sprint", "braze-swe-bot:routing-work": "routing-work"}
IN_SCOPE_SKILLS = {CORE_SKILL, WRAPPER_SKILL}
SKILL_FILE_OWNERS = (("braze-pde", "developing-features"), ("braze-currents", "developing-currents-features"))

SALT = "skill-tracking-v1:"
TICKET_PATTERN = re.compile(r"(?<![A-Za-z0-9])[A-Z][A-Z0-9]+-\d+(?![A-Za-z0-9])")
PR_URL_PATTERN = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/(\d+)")
PR_COMMAND_PATTERN = re.compile(r"pr-create-draft|gh\s+pr\s+create")
SLASH_COMMAND_PATTERN = re.compile(r"^\s*<command-name>/?([A-Za-z0-9:_-]+)\s*</command-name>", re.MULTILINE)
SLASH_ARGS_PATTERN = re.compile(r"<command-args>(.*?)</command-args>", re.DOTALL)
WORKTREE_PATTERN = re.compile(r"worktrees/([^/]+)")
BASE_DIRECTORY_PATTERN = re.compile(r"Base directory for this skill: (\S+)")
SKILL_PATH_PATTERN = re.compile(r"/([a-z0-9-]+)/(\d+(?:\.\d+){0,3}[^/\s]*)/skills/(?:[^/\s]+/)*([a-z0-9-]+)$")
INJECTED_PREFIXES = (
    "<command-", "<local-command", "<bash-", "<task-notification", "<artifact-view-context",
    "<create-pr-command", "<user-prompt-submit-hook",
)
ALLOWED_SKILL_PREFIXES = ("braze-", "anthropic-skills:", "plugin-dev:", "mattpocock-skills:")


def engineer_id(user=None):
    user = user or os.environ.get("USER") or os.environ.get("USERNAME") or ""
    return hashlib.sha256((SALT + user).encode()).hexdigest()[:12]


def session_id_hash(session_id):
    return hashlib.sha256(session_id.encode()).hexdigest()[:16]


def parse_timestamp(raw):
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def format_timestamp(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def normalize_model(model):
    model = re.sub(r"\[.*?\]$", "", model or "").lower()
    return model if MODEL.fullmatch(model) else None


def public_skill_name(name):
    if not isinstance(name, str):
        return "other"
    if name in ("simplify", "code-review") or name.startswith(ALLOWED_SKILL_PREFIXES):
        return name if SKILL_NAME.fullmatch(name) else "other"
    return "other"


def read_entries(path):
    entries = []
    with open(path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict):
                entries.append(entry)
    return entries


def content_blocks(entry):
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []


def block_text(block):
    inner = block.get("content") if block.get("type") == "tool_result" else block.get("text")
    if isinstance(inner, str):
        return inner
    if isinstance(inner, list):
        return "\n".join(part.get("text", "") for part in inner if isinstance(part, dict) and isinstance(part.get("text"), str))
    return ""


def entry_text(entry):
    return "\n".join(block_text(block) for block in content_blocks(entry) if block.get("type") == "text")


def prompt_origin(entry):
    """'human' for a person's prompt, 'sdk' for one sent by an orchestrator, None for anything that is not a prompt."""
    if entry.get("type") != "user" or entry.get("isSidechain") or entry.get("isMeta") or entry.get("isCompactSummary"):
        return None
    blocks = content_blocks(entry)
    if "toolUseResult" in entry or any(block.get("type") == "tool_result" for block in blocks):
        return None
    text = re.sub(r"<system-reminder>.*?</system-reminder>", "", entry_text(entry), flags=re.DOTALL).strip()
    if text.startswith("[Request interrupted by user") or text.startswith(INJECTED_PREFIXES):
        return None
    if not text and not any(block.get("type") == "image" for block in blocks):
        return None
    origin = entry.get("origin")
    if isinstance(origin, dict) and origin.get("kind"):
        return "human" if origin["kind"] == "human" else None
    turn, source = entry.get("turnOrigin"), entry.get("promptSource")
    if turn == "human":
        return "human"
    if turn == "sdk" or (turn is None and (source == "sdk" or entry.get("entrypoint") == "orca")):
        return "sdk"
    if turn is not None or source not in (None, "typed"):
        return None
    return "human"


def is_typed_prompt(entry):
    return prompt_origin(entry) == "human"


def is_interrupt(entry):
    return (
        entry.get("type") == "user"
        and not entry.get("isSidechain")
        and entry_text(entry).lstrip().startswith("[Request interrupted by user")
    )


def ticket_in_branch(branch):
    match = TICKET_PATTERN.search(branch) if isinstance(branch, str) else None
    return match.group(0) if match else None


def worktree_folder(cwd):
    match = WORKTREE_PATTERN.search(cwd) if isinstance(cwd, str) else None
    return match.group(1) if match else None


def ticket_in_worktree(cwd):
    return ticket_in_branch(worktree_folder(cwd))


def line_location(entry):
    """(checked-out branch, worktree folder) the line ran in, or None; matched later against PR head branches. Never exported.
    Both are kept because either can be wrong: gitBranch can be stale (the main checkout's branch while working in a
    worktree), and one worktree folder can hold many branches over time."""
    branch = entry.get("gitBranch")
    location = (branch if branch not in (None, "", "HEAD") else None, worktree_folder(entry.get("cwd")))
    return location if any(location) else None


def build_ticket_ranges(events, ended_at):
    """[(ticket_key, start, end)]; keyless events are ignored so a flip to a keyless branch and back stays one range,
    and a switch at the same moment a range starts replaces it instead of leaving an empty range."""
    ranges, current, started = [], None, None
    for moment, key in events:
        if key is None or key == current:
            continue
        if current is None or moment > started:
            if current is not None:
                ranges.append((current, started, moment))
            started = moment
        current = key
    if current is not None:
        ranges.append((current, started, max(ended_at, started)))
    return ranges


def range_index(ranges, moment):
    """Index of the last range starting at or before the moment; earlier lines belong to the first range."""
    index = 0
    for position, (_, start, _) in enumerate(ranges):
        if start <= moment:
            index = position
    return index


def usage_events(entries, seen_message_ids):
    """(moment, model, usage) once per assistant message id."""
    events = []
    for entry in entries:
        message = entry.get("message")
        if entry.get("type") != "assistant" or not isinstance(message, dict) or not isinstance(message.get("usage"), dict):
            continue
        model = normalize_model(message.get("model"))
        message_id = message.get("id")
        if model is None or (message_id and message_id in seen_message_ids):
            continue
        if message_id:
            seen_message_ids.add(message_id)
        events.append((parse_timestamp(entry.get("timestamp")), model, message["usage"]))
    return events


def new_bucket():
    return {
        "tokens": defaultdict(lambda: {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}),
        "write_1h": defaultdict(int), "cost": {}, "typed_prompts": 0, "interrupts": 0,
    }


def add_usage(bucket, model, usage):
    cache_creation = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
    tokens = {
        "input": int(usage.get("input_tokens") or 0), "output": int(usage.get("output_tokens") or 0),
        "cache_read": int(usage.get("cache_read_input_tokens") or 0), "cache_write": int(usage.get("cache_creation_input_tokens") or 0),
    }
    write_1h = int(cache_creation.get("ephemeral_1h_input_tokens") or 0)
    for field, count in tokens.items():
        bucket["tokens"][model][field] += count
    bucket["write_1h"][model] += write_1h
    cost = message_cost(model, tokens, write_1h)
    previous = bucket["cost"].get(model, 0.0)
    bucket["cost"][model] = None if cost is None or previous is None else previous + cost


def bucket_fields(bucket):
    return {
        "tokens_by_model": {model: dict(tokens) for model, tokens in sorted(bucket["tokens"].items())},
        "typed_prompts": bucket["typed_prompts"], "interrupts": bucket["interrupts"],
        "_cache_write_1h_by_model": dict(bucket["write_1h"]),
        "_cost_usd_by_model": {m: None if c is None else round(c, 6) for m, c in bucket["cost"].items()},
    }

def locate_skill_file(plugins_cache, plugin, version, skill):
    return Path(plugins_cache) / plugin / version / "skills" / skill / "SKILL.md"


def compute_skill_hash(invoked_names, plugin_versions, plugins_cache):
    digest, used = hashlib.sha256(), False
    for (plugin, skill) in SKILL_FILE_OWNERS:
        if f"{plugin}:{skill}" not in invoked_names:
            continue
        used = True
        version = plugin_versions.get(plugin)
        path = locate_skill_file(plugins_cache, plugin, version, skill) if version else None
        if path is None or not path.is_file():
            return "unknown"
        digest.update(path.read_bytes())
    return digest.hexdigest()[:16] if used else "unknown"



def parse_session(entries, plugins_cache, subagent_entry_lists=(), user=None, own_session_id=None):
    """Returns a session record (private '_' keys included) or None if out of scope.
    Continued/resumed files copy their parent's history under the parent's sessionId; forks copy it under their own sessionId,
    marked with forkedFrom. Copied lines decide scope, the current ticket and location (a session continued from one that ran
    the skill is still in scope) but add no counts; the parent's own file counts them.
    Tickets come from the cwd's worktree folder when the session ever works in one (the main checkout's branch is often stale),
    else from gitBranch."""
    has_own_lines = bool(own_session_id) and any(e.get("sessionId") == own_session_id for e in entries)

    def copied(entry):
        return "forkedFrom" in entry or (has_own_lines and entry.get("sessionId") not in (None, own_session_id))
    seen_tool_uses = set()
    invocations, pending_pr_calls, prs = [], set(), []
    plugin_versions = {}
    moments, branch_events, worktree_events, ticket_args, location_changes = [], [], [], [], []
    scope_names = set()
    prompt_moments = {"typed": [], "interrupt": []}
    sdk_prompts = 0
    session_id = None
    simplify_ran = False
    first_invocation = None
    last_branch = object()
    agent_entry = None

    def record_invocation(name, args, moment, is_copied):
        """A skill run, from the Skill tool or a typed /<skill> command."""
        nonlocal simplify_ran, agent_entry, first_invocation
        scope_names.add(name)
        if not is_copied:
            invocations.append((moment, name))
            simplify_ran = simplify_ran or name == "simplify"
        if name in AGENT_SKILLS and agent_entry is None and first_invocation is None:
            agent_entry = AGENT_SKILLS[name]
        if name in IN_SCOPE_SKILLS | set(AGENT_SKILLS):
            keys = TICKET_PATTERN.findall(str(args or ""))
            if keys and moment:
                ticket_args.append((moment, keys[0]))
        if name in IN_SCOPE_SKILLS and first_invocation is None:
            first_invocation = moment

    for entry in entries:
        session_id = session_id or (own_session_id if has_own_lines else entry.get("sessionId"))
        moment = parse_timestamp(entry.get("timestamp"))
        is_copied = copied(entry)
        if moment and not is_copied:
            moments.append(moment)
        if entry.get("isSidechain"):
            continue
        location = line_location(entry)
        if moment and location and (not location_changes or location_changes[-1][1] != location):
            location_changes.append((moment, location))
        worktree_ticket = ticket_in_worktree(entry.get("cwd"))
        if moment and worktree_ticket:
            worktree_events.append((moment, worktree_ticket))
        branch = entry.get("gitBranch")
        if moment and "gitBranch" in entry and branch != last_branch:
            last_branch = branch
            branch_events.append((moment, ticket_in_branch(branch)))
        kind = entry.get("type")
        for block in content_blocks(entry):
            if kind == "assistant" and block.get("type") == "tool_use" and block.get("id") not in seen_tool_uses:
                seen_tool_uses.add(block.get("id"))
                tool_input = block.get("input") if isinstance(block.get("input"), dict) else {}
                if block.get("name") == "Skill":
                    record_invocation(tool_input.get("skill"), tool_input.get("args"), moment, is_copied)
                elif not is_copied and first_invocation is not None and block.get("name") == "Bash" and PR_COMMAND_PATTERN.search(str(tool_input.get("command") or "")):
                    pending_pr_calls.add(block.get("id"))
            elif kind == "user" and block.get("type") == "tool_result" and block.get("tool_use_id") in pending_pr_calls:
                for owner, repo, number in PR_URL_PATTERN.findall(block_text(block)):
                    prs.append((f"{owner}/{repo}", int(number), moment))
            elif kind == "user" and block.get("type") == "text":
                for path in BASE_DIRECTORY_PATTERN.findall(block_text(block)):
                    found = SKILL_PATH_PATTERN.search(path)
                    if found and found.group(1).startswith("braze-"):
                        plugin_versions[found.group(1)] = found.group(2)
                command = SLASH_COMMAND_PATTERN.search(block_text(block))
                if command and (":" in command.group(1) or command.group(1) in ("simplify", "code-review")):
                    args = SLASH_ARGS_PATTERN.search(block_text(block))
                    record_invocation(command.group(1), args.group(1) if args else None, moment, is_copied)
        if first_invocation is not None and kind == "user" and not is_copied:
            origin = prompt_origin(entry)
            sdk_prompts += origin == "sdk"
            if origin == "human":
                prompt_moments["typed"].append(moment)
            if is_interrupt(entry):
                prompt_moments["interrupt"].append(moment)
    names = scope_names
    if not names & IN_SCOPE_SKILLS or not moments or not session_id:
        return None

    for subagent_entries in subagent_entry_lists:
        subagent_pr_calls = set()
        for entry in subagent_entries:
            moment = parse_timestamp(entry.get("timestamp"))
            for block in content_blocks(entry):
                if entry.get("type") == "assistant" and block.get("type") == "tool_use":
                    tool_input = block.get("input") if isinstance(block.get("input"), dict) else {}
                    if block.get("name") == "Skill":
                        invocations.append((moment, tool_input.get("skill")))
                    elif (block.get("name") == "Bash" and first_invocation is not None and moment and moment >= first_invocation
                          and PR_COMMAND_PATTERN.search(str(tool_input.get("command") or ""))):
                        subagent_pr_calls.add(block.get("id"))
                elif block.get("type") == "tool_result" and block.get("tool_use_id") in subagent_pr_calls:
                    prs += [(f"{owner}/{repo}", int(number), moment) for owner, repo, number in PR_URL_PATTERN.findall(block_text(block))]
    invocations.sort(key=lambda invocation: invocation[0] or datetime.min.replace(tzinfo=timezone.utc))

    seen_messages = set()
    usage = usage_events([entry for entry in entries if not copied(entry)], seen_messages)
    for subagent_entries in subagent_entry_lists:
        usage += usage_events(subagent_entries, seen_messages)

    started_at, ended_at = min(moments), max(moments)
    location_events = worktree_events or branch_events
    ticket_events = sorted(location_events + ticket_args, key=lambda event: event[0])
    inherited = [key for moment, key in ticket_events if moment < started_at and key]
    inherited_locations = [location for moment, location in location_changes if moment < started_at]
    location_changes = [(started_at, location) for location in inherited_locations[-1:]] + [
        change for change in location_changes if change[0] >= started_at]
    ticket_events = [(started_at, key) for key in inherited[-1:]] + [event for event in ticket_events if event[0] >= started_at]
    ranges = build_ticket_ranges(ticket_events, ended_at)
    total, range_buckets = new_bucket(), [new_bucket() for _ in ranges]

    def buckets_for(moment):
        moment = moment or started_at
        return [total] + ([range_buckets[range_index(ranges, moment)]] if ranges else [])

    for moment, model, message_usage in usage:
        for bucket in buckets_for(moment):
            add_usage(bucket, model, message_usage)
    for field, key in (("typed", "typed_prompts"), ("interrupt", "interrupts")):
        for moment in prompt_moments[field]:
            for bucket in buckets_for(moment):
                bucket[key] += 1

    entry_skill = agent_entry or ("developing-currents-features" if WRAPPER_SKILL in names else "developing-features")
    is_orchestrated = total["typed_prompts"] == 0 and sdk_prompts > 0
    unique_prs, seen_prs = [], set()
    for repo, number, moment in prs:
        if (repo, number) not in seen_prs:
            seen_prs.add((repo, number))
            unique_prs.append((repo, number, moment))
    total_fields = bucket_fields(total)

    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": "session",
        "engineer_id": engineer_id(user),
        "session_id_hash": session_id_hash(session_id),
        "client": "claude-code",
        "started_at": format_timestamp(started_at),
        "ended_at": format_timestamp(ended_at),
        "tokens_by_model": total_fields["tokens_by_model"],
        "skill_invocations": [public_skill_name(name) for _, name in invocations],
        "entry_skill": entry_skill,
        "driver": "agent" if agent_entry or is_orchestrated else "human",
        "simplify_ran": simplify_ran,
        "typed_prompts": total["typed_prompts"],
        "interrupts": total["interrupts"],
        "tickets": [
            {"ticket_key": key, "from": format_timestamp(start), "to": format_timestamp(end), **bucket_fields(bucket)}
            for (key, start, end), bucket in zip(ranges, range_buckets)
        ],
        "prs": [{"pr_repo": repo, "pr_number": number} for repo, number, _ in unique_prs],
        "skill_hash": compute_skill_hash(names, plugin_versions, plugins_cache),
        "plugin_versions": dict(sorted(plugin_versions.items())),
        "_cache_write_1h_by_model": total_fields["_cache_write_1h_by_model"],
        "_cost_usd_by_model": total_fields["_cost_usd_by_model"],
        "_first_invocation_at": format_timestamp(first_invocation or started_at),
        "_usage": usage,
        "_prompt_moments": prompt_moments,
        "_location_changes": location_changes,
        "_pr_moments": {f"{repo}#{number}": format_timestamp(moment or ended_at) for repo, number, moment in unique_prs},
    }


def discover_transcripts(projects_dir, cutoff_epoch=None):
    """Top-level session files with their subagent files (<project>/<session>/subagents/*.jsonl)."""
    found = []
    for project in sorted(Path(projects_dir).iterdir()):
        if not project.is_dir():
            continue
        for path in sorted(project.glob("*.jsonl")):
            if cutoff_epoch is not None and path.stat().st_mtime < cutoff_epoch:
                continue
            found.append((path, sorted((project / path.stem / "subagents").glob("*.jsonl"))))
    return found


def collect_sessions(projects_dir, plugins_cache, cutoff, user=None):
    """Continued sessions copy their parent's subagent files; each subagent file (named by its agent id) is counted once,
    in the earliest session that has it."""
    transcripts = []
    for path, subagent_paths in discover_transcripts(projects_dir, cutoff.timestamp()):
        entries = read_entries(path)
        moments = [parse_timestamp(e.get("timestamp")) for e in entries if e.get("sessionId") == path.stem]
        first = min((m for m in moments if m), default=None) or datetime.max.replace(tzinfo=timezone.utc)
        transcripts.append((first, path, entries, subagent_paths))
    sessions, seen_agents = [], set()
    for _, path, entries, subagent_paths in sorted(transcripts, key=lambda item: (item[0], item[1].name)):
        new_subagents = [p for p in subagent_paths if p.name not in seen_agents]
        session = parse_session(entries, plugins_cache, [read_entries(p) for p in new_subagents], user, path.stem)
        if session:
            seen_agents.update(p.name for p in subagent_paths)
            if parse_timestamp(session["ended_at"]) >= cutoff:
                sessions.append(session)
    return sessions
