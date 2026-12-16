# skill_tracking

Measures the quality and efficiency of the `braze-pde:developing-features` skill (and its wrapper
`braze-currents:developing-currents-features`) from local Claude Code transcripts plus GitHub PR data.
Hackathon prototype; stdlib only, Python 3.12, `gh` CLI for GitHub.

## Team setup: daily job (macOS, about 2 minutes)

Each engineer runs a background job that, once a day, reads their own last 45 days of Claude Code (or Cursor) sessions,
looks up their PRs with their own `gh` login, and sends weekly metrics (metadata only; see Privacy guarantees) to the
"Weekly trends" section of the [dashboard](https://app.datadoghq.com/dashboard/zv8-2b8-v32/skill-tracking-developing-features).
Nothing is sent from the folder you clone into: the job runs a copy in `~/Library/Application Support/skill-tracking/`.

**Before you start:** Python 3.12 or newer (`python3 --version`; `brew install python` if older) and `gh auth status`
showing you signed in to GitHub (`gh auth login` if not). Without `gh` the job still runs, but sends sessions without PR data.

**1. Get the Datadog API key.** In Datadog, open **Organization Settings > API Keys**
(<https://app.datadoghq.com/organization-settings/api-keys>), search for **`Data Eng API Key`**, open it and copy the
key: 32 letters and digits, nothing else. If you can't open or copy it, your Datadog role can't read API keys: ask the
person who shared this repository. This key can write any data into Braze's Datadog, so keep it only in your Keychain
(the next step puts it there); don't paste it into chats, files or commits.

**2. Install the job** from a clone of this repository:

```
python3 track.py schedule            # Cursor users: python3 cursor_track.py schedule
```

It asks for the key (input hidden), checks it with Datadog, stores it in your login Keychain (item
`skill-tracking-datadog`), installs a LaunchAgent that runs every day at 10:00 (or at the next wake if the laptop was
asleep), and sends once right away so you can see it work. The output ends with `sent N weekly metric series`.
If Datadog can't be reached (for example right after the laptop wakes), the job retries for about 3 minutes, then logs
`could not reach Datadog`; the next day's run sends those weeks again. The job starts Python as `/usr/bin/env python3`
when that finds Python 3.12+, so Homebrew upgrades don't break it; otherwise `schedule` warns that you must run it again
after upgrading Python.

**Check, update, remove:**

```
tail ~/Library/Logs/skill-tracking.log                           # what the last runs sent
python3 track.py send --dry-run                                  # collect and count without sending
git pull && python3 track.py schedule                            # update to a new version (keeps the key)
python3 track.py schedule --new-key                              # replace the stored key
python3 track.py unschedule                                      # remove the job (add --forget-key to delete the key too)
```

What the last run collected is in `~/Library/Application Support/skill-tracking/skill-tracking-last-export.json`.
`--hour` changes the time; `--weekday` (0 = Sunday) runs it weekly on that day instead. Cursor users run `cursor_track.py` instead, and its files
are named `skill-tracking-cursor` (log, export).

**For the organizer, once:** Datadog keeps these points only when historical ingestion is on for the
`skill_tracking.weekly.v2` prefix (Metrics Catalog > Actions > Manage Historical Metrics; needs the
`late_metrics_config_write` permission). After the first engineer's run, check that the `skill_tracking.weekly.v2.*`
metrics show it enabled. Points can take up to 14 h to appear.

## What it collects

Per in-scope session (one that invoked the core or wrapper skill): hashed IDs, start/end time, token counts per model,
ordered skill names (allowlisted, else `other`), counts of typed prompts / interrupts, ticket keys with time ranges,
PR repo + number, skill hash, plugin versions. Per Skill PR (a PR a session opened after invoking the skill): tokens, cost
(price table in `prices.py`), typed prompts and interrupts of all work on that PR, review cycle included, plus time to PR and,
for merged PRs, rework ratio, human/bot reviews and review threads, and whether CI (Danger included) was green when it opened.

Subagent transcripts (`<project>/<session>/subagents/*.jsonl`) add their token usage and the skills they ran to the parent
session. A skill counts as run when the `Skill` tool calls it or the user types `/plugin:skill` (also `/simplify`, `/code-review`).
Only sessions that ran the core or wrapper skill are in scope: a standalone review session (for example only
`reviewing-currents-changes`) is not collected, even on a Skill PR's branch.

## Privacy guarantees

- Every record passes an allowlist validator (`schema.py`) before export, upload or printing. Unknown keys are errors;
  strings are only allowed in fields with a fixed enum or a strict regex (hashes, timestamps, ticket keys, `owner/repo`, model ids,
  allowlisted skill names, versions). Free text cannot pass.
- Never collected: prompt or response text, code, file paths, branch names (only the extracted ticket key), review text, usernames.
  `engineer_id` is a salted hash of `$USER`; session IDs are hashed.
- Remaining identifying metadata: ticket keys and `owner/repo` names. Check them before sharing.
- Tests include a no-leak test with a secret planted in prompts, args, paths, branches, tool output and PR text.

Inspect before sharing: `python3 -m json.tool out.json | less`, or `python3 track.py summary out.json`.

## One-off export (hackathon flow)

The organizer builds one file with `python3 build_pyz.py` from a checkout and shares `skill-tracking.pyz`. Then:

```
python3 ~/Downloads/skill-tracking.pyz collect
```

It reads the last 30 days of transcripts (`--since-days` to change), writes `skill-tracking-export.json` in the folder you run it from (`--export` to
change), prints a summary and the file path. Check the file, then send it to the organizer. GitHub lookups use your own
`gh` login and are cached in `~/.cache/skill-tracking/` (`$XDG_CACHE_HOME` if set; `--cache-dir` to change). Without `gh`,
or when it is signed out, the run warns and collects without PR data; `--no-github` does that on purpose. Private or
missing PRs become nulls and a warning count on stderr.

From a checkout instead: `python3 /path/to/skill-tracking/track.py collect`. To call it by name, link it once:
`ln -s /path/to/skill-tracking/track.py ~/.local/bin/skill-tracking`.

Claude Code in VS Code, JetBrains and the desktop app writes to the same `~/.claude/projects` folder, so those sessions are
included. Continued or resumed sessions count too: their copied history decides scope, and only their own lines are counted.

### Cursor users

`build_pyz.py` also builds `skill-tracking-cursor.pyz`:

```
python3 ~/Downloads/skill-tracking-cursor.pyz collect
```

It reads Cursor's chat store (`~/Library/Application Support/Cursor/User/globalStorage/state.vscdb`, opened read-only;
`--cursor-database` to change) and writes `skill-tracking-cursor-export.json` in the folder you run it from. Everything else (GitHub, summary, upload,
validator) is shared with the Claude Code script, and records carry `client: cursor`. Differences:

- **No tokens or cost.** Cursor keeps no token usage locally (every message has 0/0), so Cursor sessions have empty
  `tokens_by_model` and Cursor PRs have null cost. Compare Cursor and Claude Code on quality only, never on efficiency.
- **Skill use is inferred.** A skill counts as invoked when the agent reads its `SKILL.md`, or a typed message starts with
  `/<skill>` (`/developing-features` or `/braze-pde:developing-features`). Plugin versions come from the `SKILL.md` path.
- **Prompts.** Typed prompts are user messages after the first invocation, excluding Cursor's simulated messages.
  Interrupts are messages sent while the agent was running (`isSteer`) plus cancelled tool calls.
- **Location.** The worktree folder of terminal commands' `cwd`; without one, the chat's most recently used branch.
- **Not read:** subagent chats and the Cursor CLI (`~/.cursor/chats`), which uses another format.
- The store is undocumented and changes between Cursor versions; a new version can silently find nothing.

## Organizer

```
skill-tracking summary a.json b.json
export DD_API_KEY=...            # optional: DD_SITE=datadoghq.eu
skill-tracking upload a.json b.json --dry-run
skill-tracking upload a.json b.json
```

Exports are merged (sessions by `session_id_hash`, PRs by `engineer_id` + repo + number), re-validated, and POSTed to
`https://http-intake.logs.<DD_SITE>/api/v2/logs` in batches of at most 1000 logs / 5 MB with `ddsource: skill-tracking`,
`service: developing-features`, and tags for record type, entry skill, driver, skill hash and PR repos. The log timestamp is the
upload time (Datadog rejects logs older than 18 h); real times stay as attributes. `--intake-url` exists for testing against a fake server.
Before uploading, the PRs' GitHub fields are re-fetched with the organizer's `gh`, so every export is judged by the same
GitHub data whatever script version or access its sender had; a field the lookup can't fill keeps its exported value
(`--no-github-refresh` skips this). For a branch rebased after the PR opened, rework splits commits by author date.

The dashboard ("Skill tracking: developing-features") reads log-based metrics (`skill_tracking.pr.*`, `skill_tracking.session.*`),
which only count logs that arrive after the metrics exist, so create them before the first upload. `datadog_setup.py` creates
the metrics and the dashboard, then uploads (needs `DD_API_KEY` and `DD_APP_KEY`; `--no-upload`, `--no-dashboard`, or
`--write-dashboard PATH` for a JSON to import in the UI without keys).

Upload also sends the weekly metrics (`skill_tracking.weekly.v2.*`, see `weekly_metrics.py`), the same ones the weekly
job sends, stamped with the real dates: PR efficiency at `opened_at`, PR quality at `merged_at`, sessions at `started_at`.
They feed the dashboard's "Weekly trends" section, which sums them per calendar week. Datadog drops points older than an
hour unless Historical Metrics Ingestion is enabled for the prefix (see Team setup), and older points can take up to 14 h
to appear. Historical metrics can't be distributions, so weekly values are means (sum ÷ `pr.measured{measure:<field>}`),
not medians. Datadog keeps the latest value per metric, tag set and timestamp, so re-sending replaces weekly points rather
than doubling them; that is why no tag may change after a record is first sent (v1, `skill_tracking.weekly.*`, tagged PRs
with their state and is abandoned). The scheduled job collects 45 days but sends a PR's opened-time values (cost, time to PR,
interventions) only while its first activity is at least 14 days inside that window, so a PR whose oldest sessions have
dropped out is not overwritten with a smaller cost. Two engineers sending the same PR overwrite each other's opened-time
values rather than adding up. `--no-logs` sends only these metrics; `--no-metrics` sends only logs.

## Metric notes and approximations

- Typed prompt: `user` line after the first in-scope invocation with `origin.kind == "human"` (or `turnOrigin == "human"`; with neither,
  `promptSource` absent/`typed`), not `isMeta`, `isCompactSummary` or sidechain, no `tool_result`, not starting with an interrupt marker,
  command/bash/task-notification tags, and non-empty after removing `<system-reminder>` blocks.
- Assistant lines repeat per content block with the same `message.id`; usage is counted once per id.
- Forked/resumed transcripts copy parent history, either under the parent's `sessionId` (skipped) or under their own with a
  `forkedFrom` marker (used only for scope and the current ticket; adds no tokens, prompts or PRs).
- Ticket key: from the worktree folder in `cwd` (`…/worktrees/DI-123-…`) when the session ever works in one, since the main
  checkout's `gitBranch` is often a stale branch; otherwise from `gitBranch`, plus keys in the skill's arguments.
- Head at open = last PR commit whose committer date (author date as fallback) is at or before `created_at`. Rebases or force pushes
  rewrite dates, so rework is approximate.
- Work per PR: each line goes to the Skill PR whose head branch matches the line's checked-out branch; if the branch
  matches no Skill PR, its worktree folder is tried instead. Both are needed: the branch can be stale (the main checkout's
  branch while working in a worktree), and one worktree folder can hold many branches over time. Follow-up sessions on the
  PR's branch (review fixes) count too. Lines that match no PR (`main`, design work, branches that never got a PR) stay
  unattributed, except work in the 4 hours before the session itself opened a PR from the same location, with no location change in
  between, (for example a deployments
  PR opened from `main`). Each line counts once; `output tokens not tied to a PR` shows what is left over.
  Branch names are used only for this matching and are never exported.
- Time to PR: from the PR's first line (not before the session invoked the skill) to the PR's `created_at`. A PR with no
  attributed work has null time to PR and null cost, not 0 or a huge number.
- Reviews: submitted GitHub reviews on Skill PRs only, split human/bot; the author's own thread replies are skipped.
- Session `tickets` ranges split a session by time between ticket keys; they are context only.
- Green on open: any failed status or check run on the head at open is red; cancelled or stale runs are unknown.
- Cost: cache writes priced at 5m/1h rates from `usage.cache_creation`; fast-mode surcharges are ignored. Models without a price give null,
  and a PR with any unpriced model has `cost_usd_total` null.
- PRs only use sessions inside the `--since-days` window.

Run tests from anywhere: `python3 -m unittest discover -s /path/to/skill-tracking -t /path/to/skill-tracking`.
