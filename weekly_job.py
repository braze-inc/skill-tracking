"""macOS plumbing for the scheduled job: the Datadog key in the login Keychain, the tracker copied out of folders a
background job can't read (Desktop, Documents, Downloads), and a LaunchAgent that runs `send` once a week."""
import os
import plistlib
import shutil
import subprocess
import sys
import zipapp
from pathlib import Path

KEYCHAIN_SERVICE = "skill-tracking-datadog"
STATE_DIR = Path.home() / "Library" / "Application Support" / "skill-tracking"
LAUNCH_AGENTS = Path.home() / "Library" / "LaunchAgents"
LOGS = Path.home() / "Library" / "Logs"
SOURCE_DIR = Path(__file__).resolve().parent
SYSTEM_PATH = ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
ENV_PYTHON = ["/usr/bin/env", "python3"]


def label(tool_name):
    return f"com.braze.{tool_name}"


def plist_path(tool_name):
    return LAUNCH_AGENTS / f"{label(tool_name)}.plist"


def log_path(tool_name):
    return LOGS / f"{tool_name}.log"


def keychain_key(run=subprocess.run):
    result = run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", os.environ.get("USER", ""), "-w"],
                 capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None


def store_key(api_key, run=subprocess.run):
    run(["security", "add-generic-password", "-U", "-s", KEYCHAIN_SERVICE, "-a", os.environ.get("USER", ""),
         "-l", "skill-tracking Datadog API key", "-w", api_key], check=True, capture_output=True)


def forget_key(run=subprocess.run):
    run(["security", "delete-generic-password", "-s", KEYCHAIN_SERVICE, "-a", os.environ.get("USER", "")],
        capture_output=True)


def install_archive(tool_name, entry_point, state_dir=STATE_DIR):
    """Copy the running .pyz, or pack this source folder, into the state folder and return its path."""
    state_dir.mkdir(parents=True, exist_ok=True)
    target = state_dir / f"{tool_name}.pyz"
    running = Path(sys.argv[0]).resolve()
    if running.suffix == ".pyz":
        if running != target:
            shutil.copyfile(running, target)
    else:
        zipapp.create_archive(SOURCE_DIR, target, interpreter="/usr/bin/env python3", main=entry_point,
                              filter=lambda path: path.suffix == ".py" and path.parts[0] != "tests")
    return target


def job_path(path_entries):
    return ":".join(dict.fromkeys(path_entries))


def python_command(path_entries, run=subprocess.run):
    """How the job starts Python: `/usr/bin/env python3` when the job's PATH finds a new-enough python3, so a Homebrew
    upgrade that removes the running interpreter's versioned folder doesn't break the job; else the running interpreter."""
    check = run(ENV_PYTHON + ["-c", "import sys; sys.exit(sys.version_info < (3, 12))"],
                env={"PATH": job_path(path_entries)}, capture_output=True)
    return ENV_PYTHON if check.returncode == 0 else [sys.executable]


def launch_agent(tool_name, python_command, archive, weekday, hour, path_entries):
    return {
        "Label": label(tool_name),
        "ProgramArguments": [*python_command, str(archive), "send"],
        "StartCalendarInterval": {"Hour": hour, "Minute": 0} | ({} if weekday is None else {"Weekday": weekday}),
        "EnvironmentVariables": {"PATH": job_path(path_entries)},
        "StandardOutPath": str(log_path(tool_name)),
        "StandardErrorPath": str(log_path(tool_name)),
        "ProcessType": "Background",
    }


def path_entries():
    """PATH for the job: gh's folder, then python3's folders (the unversioned link first), then the system folders."""
    found = [str(Path(tool).parent) for tool in (shutil.which("gh"), shutil.which("python3"), sys.executable) if tool]
    return found + SYSTEM_PATH


def load(tool_name, agent, run=subprocess.run):
    LAUNCH_AGENTS.mkdir(parents=True, exist_ok=True)
    LOGS.mkdir(parents=True, exist_ok=True)
    unload(tool_name, run)
    plist_path(tool_name).write_bytes(plistlib.dumps(agent))
    run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(plist_path(tool_name))], check=True, capture_output=True)


def unload(tool_name, run=subprocess.run):
    run(["launchctl", "bootout", f"gui/{os.getuid()}/{label(tool_name)}"], capture_output=True)


def remove(tool_name, state_dir=STATE_DIR, run=subprocess.run):
    unload(tool_name, run)
    plist_path(tool_name).unlink(missing_ok=True)
    (state_dir / f"{tool_name}.pyz").unlink(missing_ok=True)
    (state_dir / f"{tool_name}-last-export.json").unlink(missing_ok=True)
