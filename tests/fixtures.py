import json
from datetime import datetime
from pathlib import Path

SECRET = "SECRET-TOKEN-xyz123"
SESSION_ID = "11111111-2222-3333-4444-555555555555"
CORE = "braze-pde:developing-features"
WRAPPER = "braze-currents:developing-currents-features"
PLUGINS_CACHE_SKILLS = {("braze-pde", "1.2.3", "developing-features"): b"core skill bytes",
                        ("braze-currents", "4.5.6", "developing-currents-features"): b"wrapper skill bytes"}


def line(kind, moment, branch="main", **fields):
    return {"type": kind, "timestamp": moment, "sessionId": SESSION_ID, "cwd": f"/home/u/{SECRET}", "gitBranch": branch,
            "isSidechain": False, **fields}


def assistant(moment, message_id, blocks, branch="main", usage=None, model="claude-opus-5-5"):
    usage = usage or {"input_tokens": 10, "output_tokens": 20, "cache_read_input_tokens": 100,
                      "cache_creation_input_tokens": 50, "cache_creation": {"ephemeral_5m_input_tokens": 30, "ephemeral_1h_input_tokens": 20}}
    return line("assistant", moment, branch, message={"id": message_id, "model": model, "usage": usage, "content": blocks})


def skill_call(call_id, name, args=None):
    tool_input = {"skill": name}
    if args:
        tool_input["args"] = args
    return {"type": "tool_use", "id": call_id, "name": "Skill", "input": tool_input}


def human(moment, text, branch="main", **extra):
    return line("user", moment, branch, origin={"kind": "human"}, message={"role": "user", "content": text}, **extra)


def tool_result(moment, call_id, text, branch="main"):
    return line("user", moment, branch, toolUseResult={"x": 1},
                message={"role": "user", "content": [{"type": "tool_result", "tool_use_id": call_id, "content": text}]})


def base_directory(moment, plugin, version, skill, branch="main"):
    path = f"/home/u/.claude/plugins/cache/braze-agent-plugins/{plugin}/{version}/skills/{skill}"
    return line("user", moment, branch, isMeta=True,
                message={"role": "user", "content": [{"type": "text", "text": f"Base directory for this skill: {path}\n\n# {SECRET}"}]})


def make_plugins_cache(root):
    for (plugin, version, skill), content in PLUGINS_CACHE_SKILLS.items():
        target = Path(root) / plugin / version / "skills" / skill
        target.mkdir(parents=True)
        (target / "SKILL.md").write_bytes(content)
    return root


def sample_entries():
    return [
        human("2026-12-01T10:00:00.000Z", f"before skill {SECRET}"),
        assistant("2026-12-01T10:01:00.000Z", "m0", [skill_call("s0", "braze-swe-bot:working-sprint")]),
        assistant("2026-12-01T10:02:00.000Z", "m1", [skill_call("s1", CORE, f"DI-123 implement {SECRET}")], branch="vadym/DI-123-thing"),
        assistant("2026-12-01T10:02:01.000Z", "m1", [{"type": "text", "text": f"answer {SECRET}"}], branch="vadym/DI-123-thing"),
        base_directory("2026-12-01T10:02:02.000Z", "braze-pde", "1.2.3", "developing-features", "vadym/DI-123-thing"),
        assistant("2026-12-01T10:03:00.000Z", "m2", [skill_call("s2", "feature-flip")], branch="vadym/DI-123-thing"),
        assistant("2026-12-01T10:04:00.000Z", "m3", [skill_call("s3", "braze-currents:reviewing-currents-changes"), skill_call("s4", "simplify")], branch="vadym/DI-123-thing"),
        human("2026-12-01T10:05:00.000Z", f"please fix {SECRET}", branch="vadym/DI-123-thing"),
        human("2026-12-01T10:05:30.000Z", "<command-name>/clear</command-name>", branch="vadym/DI-123-thing"),
        human("2026-12-01T10:05:40.000Z", "queued", branch="vadym/DI-123-thing", isMeta=True),
        line("user", "2026-12-01T10:05:50.000Z", "vadym/DI-123-thing", turnOrigin="sdk", promptSource="sdk",
             message={"role": "user", "content": "injected"}),
        tool_result("2026-12-01T10:06:00.000Z", "x", f"output {SECRET}", branch="vadym/DI-123-thing"),
        line("user", "2026-12-01T10:07:00.000Z", "vadym/DI-123-thing",
             message={"role": "user", "content": [{"type": "text", "text": "[Request interrupted by user for tool use]"}]}),
        assistant("2026-12-01T10:08:00.000Z", "m4", [{"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": f"pr-create-draft --title {SECRET}"}}], branch="vadym/DI-456-other"),
        tool_result("2026-12-01T10:09:00.000Z", "b1", f"created https://github.com/acme/widgets/pull/77 {SECRET}", branch="vadym/DI-456-other"),
        assistant("2026-12-01T10:10:00.000Z", "m5", [{"type": "tool_use", "id": "b2", "name": "Bash", "input": {"command": "ls"}}], branch="vadym/DI-456-other"),
        tool_result("2026-12-01T10:11:00.000Z", "b2", "see https://github.com/other/ignored/pull/5", branch="vadym/DI-456-other"),
    ]


def write_jsonl(path, entries):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n")


def datetime_at(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))
