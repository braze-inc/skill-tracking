import re

SCHEMA_VERSION = 1

TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z$")
HASH12 = re.compile(r"^[0-9a-f]{12}$")
HASH16 = re.compile(r"^[0-9a-f]{16}$")
SKILL_HASH = re.compile(r"^([0-9a-f]{16}|unknown|mixed)$")
TICKET_KEY = re.compile(r"^[A-Z][A-Z0-9]+-\d+$")
REPO = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
MODEL = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
PLUGIN = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
VERSION = re.compile(r"^\d+(\.\d+){0,3}([-+][A-Za-z0-9.]{1,32})?$")
SKILL_NAME = re.compile(
    r"^(other|simplify|code-review|(braze-[a-z0-9-]+|anthropic-skills|plugin-dev|mattpocock-skills):[a-z0-9-]{1,64})$"
)

ENTRY_SKILLS = frozenset({"working-sprint", "routing-work", "developing-currents-features", "developing-features"})
ENTRY_SKILLS_RULE = ("enum", ENTRY_SKILLS)
DRIVERS = ("enum", frozenset({"agent", "human"}))
CLIENTS = ("enum", frozenset({"claude-code", "cursor"}))

TOKENS = ("obj", {key: "int" for key in ("input", "output", "cache_read", "cache_write")})
TOKENS_BY_MODEL = ("map", (MODEL, TOKENS))

SESSION = ("obj", {
    "schema_version": ("enum", frozenset({SCHEMA_VERSION})),
    "record_type": ("enum", frozenset({"session"})),
    "engineer_id": ("str", HASH12),
    "session_id_hash": ("str", HASH16),
    "client": CLIENTS,
    "started_at": ("str", TIMESTAMP),
    "ended_at": ("str", TIMESTAMP),
    "tokens_by_model": TOKENS_BY_MODEL,
    "skill_invocations": ("list", ("str", SKILL_NAME)),
    "entry_skill": ENTRY_SKILLS_RULE,
    "driver": DRIVERS,
    "simplify_ran": "bool",
    "typed_prompts": "int",
    "interrupts": "int",
    "tickets": ("list", ("obj", {
        "ticket_key": ("str", TICKET_KEY), "from": ("str", TIMESTAMP), "to": ("str", TIMESTAMP),
        "tokens_by_model": TOKENS_BY_MODEL, "typed_prompts": "int", "interrupts": "int",
    })),
    "prs": ("list", ("obj", {"pr_repo": ("str", REPO), "pr_number": "int"})),
    "skill_hash": ("str", SKILL_HASH),
    "plugin_versions": ("map", (PLUGIN, ("str", VERSION))),
})

PULL_REQUEST = ("obj", {
    "schema_version": ("enum", frozenset({SCHEMA_VERSION})),
    "record_type": ("enum", frozenset({"pr"})),
    "engineer_id": ("str", HASH12),
    "pr_repo": ("str", REPO),
    "pr_number": "int",
    "client": CLIENTS,
    "ticket_key": ("opt", ("str", TICKET_KEY)),
    "entry_skill": ENTRY_SKILLS_RULE,
    "driver": DRIVERS,
    "skill_hash": ("str", SKILL_HASH),
    "session_count": "int",
    "session_id_hashes": ("list", ("str", HASH16)),
    "tokens_by_model": TOKENS_BY_MODEL,
    "cost_usd_by_model": ("map", (MODEL, ("opt", "num"))),
    "cost_usd_total": ("opt", "num"),
    "typed_prompts": "int",
    "interrupts": "int",
    "interventions": "int",
    "first_activity_at": ("str", TIMESTAMP),
    "time_to_pr_hours": ("opt", "num"),
    "state": ("opt", ("enum", frozenset({"open", "merged", "closed"}))),
    "opened_at": ("str", TIMESTAMP),
    "merged_at": ("opt", ("str", TIMESTAMP)),
    "rework_ratio": ("opt", "num"),
    "reviews_human": ("opt", "int"),
    "reviews_bot": ("opt", "int"),
    "review_changes_requested": ("opt", "int"),
    "review_threads_human": ("opt", "int"),
    "review_threads_bot": ("opt", "int"),
    "green_on_open": ("opt", "bool"),
})

EXPORT = ("obj", {
    "schema_version": ("enum", frozenset({SCHEMA_VERSION})),
    "generated_at": ("str", TIMESTAMP),
    "sessions": ("list", SESSION),
    "pull_requests": ("list", PULL_REQUEST),
})


class ValidationError(ValueError):
    pass


def _check(rule, value, path, errors):
    if isinstance(rule, str):
        kind, arg = rule, None
    else:
        kind, arg = rule
    if kind == "opt":
        if value is not None:
            _check(arg, value, path, errors)
    elif kind == "int":
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            errors.append(f"{path}: expected non-negative int")
    elif kind == "num":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            errors.append(f"{path}: expected number")
    elif kind == "bool":
        if not isinstance(value, bool):
            errors.append(f"{path}: expected bool")
    elif kind == "enum":
        if isinstance(value, bool) or value not in arg:
            errors.append(f"{path}: value not in enum")
    elif kind == "str":
        if not isinstance(value, str) or not arg.fullmatch(value):
            errors.append(f"{path}: string does not match its pattern")
    elif kind == "list":
        if not isinstance(value, list):
            errors.append(f"{path}: expected list")
        else:
            for index, item in enumerate(value):
                _check(arg, item, f"{path}[{index}]", errors)
    elif kind == "map":
        key_pattern, value_rule = arg
        if not isinstance(value, dict):
            errors.append(f"{path}: expected object")
        else:
            for key, item in value.items():
                if not isinstance(key, str) or not key_pattern.fullmatch(key):
                    errors.append(f"{path}: key does not match its pattern")
                else:
                    _check(value_rule, item, f"{path}.{key}", errors)
    elif kind == "obj":
        if not isinstance(value, dict):
            errors.append(f"{path}: expected object")
            return
        for key in value.keys() - arg.keys():
            errors.append(f"{path}: unknown key '{_safe_key(key)}'")
        for key in arg.keys() - value.keys():
            errors.append(f"{path}: missing key '{key}'")
        for key in arg.keys() & value.keys():
            _check(arg[key], value[key], f"{path}.{key}", errors)


def _safe_key(key):
    return key if isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9_]{1,40}", key) else "<redacted>"


def validate(rule, value, label="record"):
    errors = []
    _check(rule, value, label, errors)
    if errors:
        raise ValidationError("; ".join(errors[:10]))
    return value


def validate_record(record):
    record_type = record.get("record_type") if isinstance(record, dict) else None
    return validate({"session": SESSION, "pr": PULL_REQUEST}.get(record_type, SESSION), record)


def validate_export(export):
    return validate(EXPORT, export, "export")
