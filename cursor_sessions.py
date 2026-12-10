"""Reads Cursor agent chats from Cursor's local SQLite store into the same session shape transcripts.py builds.
Cursor keeps no token usage locally, so Cursor sessions carry no tokens and PR cost is null."""
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from schema import SCHEMA_VERSION
from transcripts import (
    AGENT_SKILLS, CORE_SKILL, IN_SCOPE_SKILLS, PR_COMMAND_PATTERN, PR_URL_PATTERN, SKILL_PATH_PATTERN, TICKET_PATTERN,
    WRAPPER_SKILL, build_ticket_ranges, compute_skill_hash, engineer_id, format_timestamp, parse_timestamp,
    public_skill_name, range_index, session_id_hash, ticket_in_branch, worktree_folder,
)

DEFAULT_DATABASE = Path.home() / "Library" / "Application Support" / "Cursor" / "User" / "globalStorage" / "state.vscdb"
USER_MESSAGE, ASSISTANT_MESSAGE = 1, 2
LOCAL_SKILL_PATTERN = re.compile(r"/skills/([a-z0-9-]+)/SKILL\.md$")
BARE_SKILL_NAMES = {CORE_SKILL.split(":")[1]: CORE_SKILL, WRAPPER_SKILL.split(":")[1]: WRAPPER_SKILL}
SLASH_COMMAND_PATTERN = re.compile(r"^\s*/((?:[a-z0-9-]+:)?[a-z0-9-]+)\b")


def open_database(path):
    return sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True)


def load_json(raw):
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def read_chats(connection):
    """[(chat, [messages sorted by time])] for top-level chats; subagent chats are left out (Cursor stores no tokens for them either)."""
    chats = {}
    for key, raw in connection.execute("select key, value from cursorDiskKV where key like 'composerData:%'"):
        chat = load_json(raw)
        if chat and chat.get("composerId"):
            chats[chat["composerId"]] = chat
    subagents = {child for chat in chats.values() for child in chat.get("subagentComposerIds") or []}
    result = []
    for chat_id, chat in chats.items():
        if chat_id in subagents:
            continue
        rows = connection.execute("select value from cursorDiskKV where key like ?", (f"bubbleId:{chat_id}:%",))
        messages = [message for message in (load_json(raw) for (raw,) in rows) if message]
        messages.sort(key=lambda message: message.get("createdAt") or "")
        result.append((chat, messages))
    return result


def milliseconds_to_moment(value):
    return datetime.fromtimestamp(value / 1000, timezone.utc) if isinstance(value, (int, float)) else None


def skill_from_file(path):
    """(skill name, (plugin, version) or None) for a SKILL.md path, else None."""
    if not isinstance(path, str) or not path.endswith("/SKILL.md"):
        return None
    found = SKILL_PATH_PATTERN.search(path[: -len("/SKILL.md")])
    if found:
        plugin, version, skill = found.groups()
        return f"{plugin}:{skill}", (plugin, version)
    local = LOCAL_SKILL_PATTERN.search(path)
    if local:
        return BARE_SKILL_NAMES.get(local.group(1), local.group(1)), None
    return None


def tool_call(message):
    tool = message.get("toolFormerData")
    if not isinstance(tool, dict):
        return "", {}, {}
    return tool.get("name") or "", load_json(tool.get("params")) or {}, load_json(tool.get("result")) or {}


def latest_branch(chat):
    branches = [branch for repo in chat.get("trackedGitRepos") or [] for branch in repo.get("branches") or []]
    branches.sort(key=lambda branch: branch.get("lastInteractionAt") or 0)
    name = branches[-1].get("branchName") if branches else None
    return name if name not in (None, "", "HEAD") else None


def parse_chat(chat, messages, plugins_cache, user=None):
    """A session record (private '_' keys included) or None when the chat never loaded an in-scope skill.
    A skill counts as invoked when the agent reads its SKILL.md or the user starts a message with /<skill>."""
    chat_started = milliseconds_to_moment(chat.get("createdAt"))
    invocations, plugin_versions, prs = [], {}, []
    moments, location_changes, worktree_events, ticket_args = [], [], [], []
    prompt_moments = {"typed": [], "interrupt": []}
    first_invocation, agent_entry = None, None

    def invoke(name, moment):
        nonlocal first_invocation, agent_entry
        invocations.append(name)
        if name in AGENT_SKILLS and agent_entry is None and first_invocation is None:
            agent_entry = AGENT_SKILLS[name]
        if name in IN_SCOPE_SKILLS and first_invocation is None:
            first_invocation = moment

    for message in messages:
        moment = parse_timestamp(message.get("createdAt")) or chat_started
        if moment is None:
            continue
        moments.append(moment)
        kind = message.get("type")
        if kind == USER_MESSAGE and not message.get("isSimulatedMsg"):
            text = message.get("text") or ""
            command = SLASH_COMMAND_PATTERN.match(text)
            if command:
                name = BARE_SKILL_NAMES.get(command.group(1), command.group(1))
                invoke(name, moment)
                if name in IN_SCOPE_SKILLS | set(AGENT_SKILLS):
                    ticket_args += [(moment, key) for key in TICKET_PATTERN.findall(text)[:1]]
            if first_invocation is not None and text.strip():
                prompt_moments["typed"].append(moment)
                if message.get("isSteer"):
                    prompt_moments["interrupt"].append(moment)
            continue
        if kind != ASSISTANT_MESSAGE:
            continue
        name, params, result = tool_call(message)
        if name.startswith("read_file"):
            found = skill_from_file(params.get("targetFile") or params.get("path"))
            if found:
                skill, owner = found
                if owner and owner[0].startswith("braze-"):
                    plugin_versions[owner[0]] = owner[1]
                invoke(skill, moment)
        elif name.startswith("run_terminal_command"):
            folder = worktree_folder(params.get("cwd"))
            if folder:
                worktree_events.append((moment, ticket_in_branch(folder)))
                if not location_changes or location_changes[-1][1] != (None, folder):
                    location_changes.append((moment, (None, folder)))
            if first_invocation is not None and PR_COMMAND_PATTERN.search(str(params.get("command") or "")):
                prs += [(f"{owner}/{repo}", int(number), moment)
                        for owner, repo, number in PR_URL_PATTERN.findall(str(result.get("output") or ""))]
        if first_invocation is not None and (message.get("toolFormerData") or {}).get("status") == "cancelled":
            prompt_moments["interrupt"].append(moment)

    names = set(invocations)
    if not names & IN_SCOPE_SKILLS or not moments:
        return None
    started_at, ended_at = min(moments), max(moments)
    branch = latest_branch(chat)
    if not location_changes and branch:
        location_changes = [(started_at, (branch, None))]
    location_events = [event for event in worktree_events if event[1]] or [(started_at, ticket_in_branch(branch))]
    ranges = build_ticket_ranges(sorted(location_events + ticket_args, key=lambda event: event[0]), ended_at)

    range_counts = [{"typed": 0, "interrupt": 0} for _ in ranges]
    for field, field_moments in prompt_moments.items():
        for moment in field_moments if ranges else ():
            range_counts[range_index(ranges, moment)][field] += 1

    unique_prs, seen = [], set()
    for repo, number, moment in prs:
        if (repo, number) not in seen:
            seen.add((repo, number))
            unique_prs.append((repo, number, moment))
    is_wrapper = WRAPPER_SKILL in names
    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": "session",
        "engineer_id": engineer_id(user),
        "session_id_hash": session_id_hash(chat["composerId"]),
        "client": "cursor",
        "started_at": format_timestamp(started_at),
        "ended_at": format_timestamp(ended_at),
        "tokens_by_model": {},
        "skill_invocations": [public_skill_name(name) for name in invocations],
        "entry_skill": agent_entry or ("developing-currents-features" if is_wrapper else "developing-features"),
        "driver": "agent" if agent_entry else "human",
        "simplify_ran": "simplify" in names,
        "typed_prompts": len(prompt_moments["typed"]),
        "interrupts": len(prompt_moments["interrupt"]),
        "tickets": [
            {"ticket_key": key, "from": format_timestamp(start), "to": format_timestamp(end), "tokens_by_model": {},
             "typed_prompts": counts["typed"], "interrupts": counts["interrupt"]}
            for (key, start, end), counts in zip(ranges, range_counts)
        ],
        "prs": [{"pr_repo": repo, "pr_number": number} for repo, number, _ in unique_prs],
        "skill_hash": compute_skill_hash(names, plugin_versions, plugins_cache),
        "plugin_versions": dict(sorted(plugin_versions.items())),
        "_cache_write_1h_by_model": {},
        "_cost_usd_by_model": {},
        "_first_invocation_at": format_timestamp(first_invocation),
        "_usage": [],
        "_prompt_moments": prompt_moments,
        "_location_changes": location_changes,
        "_pr_moments": {f"{repo}#{number}": format_timestamp(moment) for repo, number, moment in unique_prs},
    }


def collect_cursor_sessions(database, plugins_cache, cutoff, user=None):
    if not Path(database).is_file():
        return []
    connection = open_database(database)
    try:
        chats = read_chats(connection)
    finally:
        connection.close()
    sessions = []
    for chat, messages in chats:
        updated = milliseconds_to_moment(chat.get("lastUpdatedAt"))
        if updated is not None and updated < cutoff:
            continue
        session = parse_chat(chat, messages, plugins_cache, user)
        if session and parse_timestamp(session["ended_at"]) >= cutoff:
            sessions.append(session)
    return sessions
