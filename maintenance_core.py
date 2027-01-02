#!/usr/bin/python3
import subprocess
import os
import json
import time
import sys
import shlex
import shutil
import signal
import tempfile
import uuid
from pathlib import Path
import app_leftovers
from idle_config import (
    APP_SUPPORT_DIR,
    DEFAULT_CONFIG,
    keep_entry_is_active,
    load_config,
    next_keep_delay_days,
    parse_keep_entry,
)
from restore_sources import app_metadata, classify_app_restore_source

LOCK_FILE = "/tmp/idle_maintenance.lock"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = APP_SUPPORT_DIR
from maintenance_logger import (
    LOG_DIR,
    LOG_PATH,
    SLOW_LOG_PATH,
    load_recent_slowdowns,
    log,
    log_slowdown,
    log_timeout,
    track_slowdown,
)
QUEUE_PATH = os.path.join(STATE_DIR, "stale_queue.json")
WHITELIST_PATH = os.path.join(STATE_DIR, "custom_whitelist.json")
PROCESS_QUEUE_PATH = os.path.join(STATE_DIR, "process_queue.json")
PROCESS_WHITELIST_PATH = os.path.join(STATE_DIR, "process_whitelist.json")
DELETION_LEDGER_PATH = os.path.join(STATE_DIR, "app-deletions.jsonl")
DEFAULT_MAX_PROMPTS = int(DEFAULT_CONFIG["max_prompts"])

_DARWIN_LIBC = None
_PRIO_DARWIN_PROCESS = 4
_IOPOL_TYPE_DISK = 0
_IOPOL_SCOPE_PROCESS = 0
_IOPOL_DEFAULT = 0


def ensure_interactive_qos():
    """Clear inherited Darwin background/throttled I/O policy for interactive work."""
    global _DARWIN_LIBC
    if sys.platform != "darwin":
        return False
    cleared = False
    try:
        if os.getpriority(_PRIO_DARWIN_PROCESS, 0) != 0:
            os.setpriority(_PRIO_DARWIN_PROCESS, 0, 0)
            cleared = True
    except OSError:
        pass
    try:
        if _DARWIN_LIBC is None:
            import ctypes

            _DARWIN_LIBC = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        if _DARWIN_LIBC.getiopolicy_np(_IOPOL_TYPE_DISK, _IOPOL_SCOPE_PROCESS) != _IOPOL_DEFAULT:
            _DARWIN_LIBC.setiopolicy_np(_IOPOL_TYPE_DISK, _IOPOL_SCOPE_PROCESS, _IOPOL_DEFAULT)
            cleared = True
    except Exception:
        pass
    return cleared


def _terminal_notifier_path():
    discovered = shutil.which("terminal-notifier")
    if discovered:
        return discovered
    for candidate in (
        "/opt/homebrew/bin/terminal-notifier",
        "/usr/local/bin/terminal-notifier",
    ):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def notify_user(title, message, *, click_path=None):
    ensure_interactive_qos()
    if click_path is not None:
        notifier = _terminal_notifier_path()
        if notifier:
            resolved_path = str(Path(click_path).expanduser().resolve())
            editor_command = (
                "/usr/bin/open -a "
                + shlex.quote("Visual Studio Code")
                + " -- "
                + shlex.quote(resolved_path)
                + " || /usr/bin/open -t -- "
                + shlex.quote(resolved_path)
            )
            try:
                result = subprocess.run(
                    [
                        notifier,
                        "-title",
                        title,
                        "-message",
                        message,
                        "-execute",
                        editor_command,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
                if result.returncode == 0:
                    log("Actionable notification delivered.")
                    return
                detail = (result.stderr or result.stdout or "").strip()
                log(f"Actionable notification failed: {detail or f'exit {result.returncode}'}")
                return
            except subprocess.TimeoutExpired as error:
                log(f"Actionable notification delivery uncertain: timed out after {getattr(error, 'timeout', 15)}s")
                return
            except OSError as error:
                log(f"Actionable notification failed before delivery: {getattr(error, 'strerror', None) or error}")

    script = '''
on run argv
    display notification (item 2 of argv) with title (item 1 of argv)
end run
'''
    try:
        subprocess.run(
            ["osascript", "-"] + [title, message],
            input=script,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        pass

def is_running():
    if os.path.exists(LOCK_FILE):
        try:
            with open(LOCK_FILE, "r") as f:
                pid = int(f.read().strip())
            os.kill(pid, 0)
            return True
        except (OSError, ValueError):
            return False
    return False

def create_lock():
    with open(LOCK_FILE, "w") as f:
        f.write(str(os.getpid()))

def load_json(path):
    if os.path.exists(path):
        try:
            with open(path, "r") as f:
                return json.load(f)
        except: pass
    return []

def ensure_state_dir():
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
    except Exception as e:
        log(f"Failed to create state directory {STATE_DIR}: {e}")

def load_custom_whitelist(path):
    if os.path.exists(path):
        try:
            with open(path, "r") as f:
                data = json.load(f)
                if isinstance(data, list):
                    return {app: time.time() for app in data}
                return data
        except: pass
    return {}

def record_keep(whitelist, key):
    previous = parse_keep_entry(whitelist.get(key))
    keep_count = 1
    if previous:
        keep_count = previous["keep_count"] + 1
    whitelist[key] = {
        "kept_at": time.time(),
        "keep_count": keep_count
    }

def queue_item_is_snoozed(item, snooze_hours, now=None):
    last_prompted = float(item.get("last_prompted", 0) or 0)
    if last_prompted <= 0:
        return False
    current_time = time.time() if now is None else float(now)
    return current_time - last_prompted < max(0.0, float(snooze_hours)) * 3600

def save_json(path, data):
    ensure_state_dir()
    try:
        with open(path, "w") as f:
            json.dump(data, f, indent=2)
    except: pass

def append_jsonl(path, entry):
    path = os.path.expanduser(path)
    ensure_state_dir()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        with open(path, "a") as f:
            f.write(json.dumps(entry, sort_keys=True) + "\n")
        return True
    except Exception as e:
        log(f"Failed to append {path}: {e}")
        return False

def app_cleanup_config(config):
    cleanup = config.get("app_cleanup", {})
    if not isinstance(cleanup, dict):
        cleanup = {}
    hooks = config.get("hooks", {})
    if not isinstance(hooks, dict):
        hooks = {}
    return cleanup, hooks

def get_restore_source(config, app_path):
    cleanup, _ = app_cleanup_config(config)
    providers = cleanup.get("restore_sources", [])
    if not isinstance(providers, list):
        providers = []
    return classify_app_restore_source(app_path, providers)


def _quarantine_leftover_configs(app_path, metadata, config):
    if not app_leftovers.quarantine_enabled(config):
        return
    try:
        leftovers = app_leftovers.discover_leftovers(app_path, metadata, config)
        entries = app_leftovers.quarantine_leftovers(app_path, metadata, leftovers, config)
    except Exception as error:
        message = f"App moved to Trash, but config quarantine was incomplete for {app_path}: {error}"
        try:
            log(message)
        except Exception:
            pass
        try:
            notify_user(
                "Idle Maintenance",
                f"{os.path.basename(app_path)} moved to Trash, but config quarantine was incomplete. See IdleMaintenance.log.",
            )
        except Exception:
            pass
        return
    if entries:
        try:
            log(f"Quarantined {len(entries)} app config item(s) after moving {app_path} to Trash.")
        except Exception:
            pass

def app_usage_detail(last_used, stale_days_limit):
    value = (last_used or "Unknown").strip()
    if value == "Unknown":
        return (
            f"Last used: unknown • surfaced because the stale threshold is "
            f"{stale_days_limit} days"
        )

    date_text = value[:10]
    source = "observed usage" if "(observed)" in value else "Spotlight metadata"
    try:
        used_at = time.mktime(time.strptime(date_text, "%Y-%m-%d"))
        days_ago = max(0, int((time.time() - used_at) / 86400))
        return (
            f"Last used: {date_text} ({days_ago} days ago, {source}) • "
            f"stale threshold: {stale_days_limit} days"
        )
    except ValueError:
        return f"Last used: {value} • stale threshold: {stale_days_limit} days"

def run_delete_hooks(hook_paths, payload):
    for hook_path in hook_paths or []:
        hook_path = os.path.expanduser(str(hook_path))
        if not hook_path:
            continue
        try:
            result = subprocess.run(
                [hook_path, payload["app_path"], json.dumps(payload, sort_keys=True)],
                capture_output=True,
                text=True,
            )
        except Exception as e:
            log(f"Delete hook {hook_path} failed to run: {e}")
            return False

        if result.returncode != 0:
            details = (result.stderr or result.stdout).strip()
            log(f"Delete hook {hook_path} vetoed {payload['app_path']} with exit {result.returncode}: {details}")
            return False
    return True

def run_osascript(script, args):
    return subprocess.run(
        ["osascript", "-"] + args,
        input=script,
        capture_output=True,
        text=True,
    )

SUDO_AUTH_MARKER = "__IDLE_MAINT_AUTH_OK__"


def _pam_service_enables_touchid(service_name, pam_dir, visited):
    if service_name in visited:
        return False
    visited.add(service_name)
    pam_path = os.path.join(pam_dir, service_name)
    try:
        with open(pam_path, "r", encoding="utf-8") as handle:
            lines = handle.readlines()
    except OSError:
        return False
    for raw_line in lines:
        trimmed = raw_line.strip()
        if not trimmed or trimmed.startswith("#"):
            continue
        tokens = trimmed.split()
        if len(tokens) < 3:
            continue
        facility = tokens[0].lower()
        if facility not in {"auth", "-auth"}:
            continue
        control = tokens[1].lower()
        module = tokens[2]
        if control == "include":
            if _pam_service_enables_touchid(module, pam_dir, visited):
                return True
            continue
        module_base = os.path.basename(module).lower()
        if module_base.startswith("pam_tid.so") or module_base.startswith("pam_watchid.so"):
            return True
    return False


def sudo_touchid_enabled(pam_dir="/etc/pam.d"):
    """Return True when macOS PAM enables Touch ID or Apple Watch auth for sudo."""
    return _pam_service_enables_touchid("sudo", pam_dir, set())


def trash_pairs_with_sudo_touchid(
    pairs,
    *,
    runner=subprocess.run,
    pam_dir="/etc/pam.d",
    timeout=120,
):
    """Attempt privileged moves via sudo (using pam_tid.so Touch ID) without a TTY.

    Returns (auth_succeeded, returncode, error_message). When auth_succeeded is
    False, callers should fall back to the macOS password dialog.
    """
    if not pairs or not sudo_touchid_enabled(pam_dir=pam_dir):
        return False, -1, ""
    script = (
        f"printf '{SUDO_AUTH_MARKER}\\n'\n"
        "rc=0\n"
        'while [ "$#" -ge 2 ]; do\n'
        '  /bin/mkdir -p -- "$(/usr/bin/dirname -- "$2")" && /bin/mv -- "$1" "$2" || rc=1\n'
        "  shift 2\n"
        "done\n"
        'exit "$rc"\n'
    )
    argv = ["/usr/bin/sudo", "--", "/bin/sh", "-c", script, "_"]
    for app_path, dest_path in pairs:
        argv.extend([app_path, dest_path])
    env = {key: value for key, value in os.environ.items() if key != "SUDO_ASKPASS"}
    try:
        result = runner(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            start_new_session=True,
            env=env,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, -1, str(exc)
    auth_succeeded = SUDO_AUTH_MARKER in (result.stdout or "")
    details = (result.stderr or "").strip()
    return auth_succeeded, int(result.returncode), details


def trash_with_admin_mv(app_path, dest_path):
    auth_ok, rc, details = trash_pairs_with_sudo_touchid([(app_path, dest_path)])
    if auth_ok:
        if rc == 0 or ((not os.path.exists(app_path)) and os.path.exists(dest_path)):
            return True
        log(f"Admin move via Touch ID sudo failed to trash {app_path}: {details}")
        return False

    script = '''
on run argv
    set appPath to item 1 of argv
    set destPath to item 2 of argv
    set shellCommand to "mkdir -p " & quoted form of POSIX path of (path to trash folder) & " && mv " & quoted form of appPath & " " & quoted form of destPath
    do shell script shellCommand with administrator privileges
    return "true"
end run
'''
    result = run_osascript(script, [app_path, dest_path])
    if result.returncode == 0 and "true" in result.stdout.lower():
        return True
    details = (result.stderr or result.stdout).strip()
    log(f"Admin move failed to trash {app_path}: {details}")
    return False


def app_requires_admin_trash(app_path):
    """Best-effort read-only check for whether trashing an app likely needs elevation."""
    try:
        resolved = os.path.abspath(os.path.expanduser(str(app_path)))
        if not os.path.exists(resolved):
            return False
        parent = os.path.dirname(resolved) or "/"
        if not os.access(parent, os.W_OK):
            return True
        if os.path.isdir(resolved) and not os.access(resolved, os.W_OK):
            return True
        return False
    except OSError:
        return False


def trash_batch_with_admin_mv(pairs):
    """Fallback single batched privileged move when the native Swift helper is unavailable."""
    if not pairs:
        return {}
    auth_ok, rc, details = trash_pairs_with_sudo_touchid(pairs)
    if auth_ok:
        if rc != 0:
            log(f"Batched admin move via Touch ID sudo had failures for {len(pairs)} app(s): {details}")
    else:
        trash_dir = os.path.expanduser("~/.Trash")
        commands = [f"mkdir -p {shlex.quote(trash_dir)}"]
        for app_path, dest_path in pairs:
            commands.append(f"mv -- {shlex.quote(app_path)} {shlex.quote(dest_path)}")
        shell_command = " && ".join(commands)
        script = '''
on run argv
    set shellCommand to item 1 of argv
    do shell script shellCommand with administrator privileges
    return "true"
end run
'''
        result = run_osascript(script, [shell_command])
        if result.returncode != 0 or "true" not in result.stdout.lower():
            details = (result.stderr or result.stdout).strip()
            log(f"Batched admin move failed for {len(pairs)} app(s): {details}")
    outcomes = {}
    for app_path, dest_path in pairs:
        outcomes[app_path] = (not os.path.exists(app_path)) and os.path.exists(dest_path)
    return outcomes

def prompt_user(app_path, close_on_unfocus=False, detail="", snooze_hours=720, keep_days=60):
    app_name = os.path.basename(app_path)
    swift_script = os.path.join(BASE_DIR, "prompt.swift")
    try:
        cmd = [
            "swift", swift_script, app_name, app_path,
            str(close_on_unfocus).lower(), "app", detail,
            str(snooze_hours), str(keep_days),
        ]
        res = subprocess.check_output(cmd, text=True).strip()
        for keyword in ["WHITELIST", "SNOOZE", "KEEP", "DELETE", "TRY", "SKIP", "QUIT"]:
            if keyword in res: return keyword
        return "QUIT"
    except:
        return "QUIT"

def parse_etime_seconds(etime):
    # ps etime format: [[dd-]hh:]mm:ss
    etime = etime.strip()
    days = 0
    if "-" in etime:
        day_part, time_part = etime.split("-", 1)
        days = int(day_part)
    else:
        time_part = etime

    parts = [int(p) for p in time_part.split(":")]
    if len(parts) == 3:
        hours, minutes, seconds = parts
    elif len(parts) == 2:
        hours = 0
        minutes, seconds = parts
    else:
        return 0
    return days * 86400 + hours * 3600 + minutes * 60 + seconds

def get_process_snapshot(config):
    ignored = set(config.get("process_ignore_commands", []))
    current_user = os.getenv("USER", "")

    try:
        output = subprocess.check_output(
            ["ps", "-Ao", "pid,user,%cpu,etime,comm,command", "-r"],
            text=True
        ).splitlines()
    except Exception as e:
        log(f"Failed to collect process list: {e}")
        return {}

    snapshot = {}

    for line in output[1:]:
        parts = line.strip().split(None, 5)
        if len(parts) < 6:
            continue
        pid_str, user, cpu_str, etime, comm, command = parts
        try:
            pid = int(pid_str)
            cpu = float(cpu_str)
            elapsed = parse_etime_seconds(etime)
        except ValueError:
            continue

        if user != current_user:
            continue
        if pid == os.getpid():
            continue
        if comm in ignored:
            continue

        snapshot[pid] = {
            "pid": pid,
            "user": user,
            "cpu": cpu,
            "etime": etime,
            "elapsed_seconds": elapsed,
            "comm": comm,
            "command": command
        }

    return snapshot

def get_candidate_processes(config, snapshot_provider=None, sleep_fn=time.sleep):
    high_cpu_threshold = float(config.get("process_high_cpu_threshold", 75.0))
    long_running_hours = int(config.get("process_long_running_hours", 24))
    long_running_min_cpu = float(config.get("process_long_running_min_cpu", 15.0))
    sample_count = max(1, int(config.get("process_cpu_sample_count", 3)))
    sample_interval = max(0.0, float(config.get("process_cpu_sample_interval_seconds", 30)))
    min_long_seconds = long_running_hours * 3600
    provider = snapshot_provider or (lambda: get_process_snapshot(config))

    first = provider()
    high_pids = {
        pid for pid, proc in first.items()
        if proc["cpu"] >= high_cpu_threshold
    }
    samples = [first]
    for _ in range(1, sample_count):
        if not high_pids:
            break
        sleep_fn(sample_interval)
        current = provider()
        samples.append(current)
        high_pids = {
            pid for pid in high_pids
            if pid in current and current[pid]["cpu"] >= high_cpu_threshold
        }

    candidates_by_comm = {}
    long_running_pids = {
        pid for pid, proc in first.items()
        if proc["elapsed_seconds"] >= min_long_seconds
        and proc["cpu"] >= long_running_min_cpu
    }
    eligible_pids = long_running_pids | high_pids
    latest = samples[-1]
    for pid in eligible_pids:
        proc = dict(latest.get(pid) or first[pid])
        cpu_samples = [sample[pid]["cpu"] for sample in samples if pid in sample]
        reasons = []
        if pid in high_pids and len(cpu_samples) == sample_count:
            reasons.append(
                f"CPU stayed at or above {high_cpu_threshold:.1f}% for "
                f"{sample_count} samples over {sample_interval * (sample_count - 1):.0f}s"
            )
        if pid in long_running_pids:
            reasons.append(
                f"Running {proc['etime']} (limit {long_running_hours}h) with "
                f"CPU at or above {long_running_min_cpu:.1f}%"
            )
        proc["cpu_samples"] = cpu_samples
        proc["reason"] = " • ".join(reasons)
        existing = candidates_by_comm.get(proc["comm"])
        if not existing or proc["cpu"] > existing["cpu"]:
            candidates_by_comm[proc["comm"]] = proc

    candidates = list(candidates_by_comm.values())
    candidates.sort(key=lambda p: (-p["cpu"], -p["elapsed_seconds"]))
    return candidates

def get_fileprovider_offender_summary(pid):
    try:
        output = subprocess.check_output(
            ["lsof", "-p", str(pid), "-Fn"],
            text=True,
            stderr=subprocess.DEVNULL
        )
    except Exception as e:
        log(f"Failed to inspect fileproviderd offenders: {e}")
        return ""

    counts = {
        "OneDrive": 0,
        "Dropbox": 0,
        "iCloud": 0,
        "GoogleDrive": 0,
        "Other": 0
    }

    for line in output.splitlines():
        if not line.startswith("n"):
            continue
        path = line[1:]
        if "/Library/CloudStorage/OneDrive" in path:
            counts["OneDrive"] += 1
        elif "/Library/CloudStorage/Dropbox" in path:
            counts["Dropbox"] += 1
        elif "/Library/Mobile Documents" in path:
            counts["iCloud"] += 1
        elif "/Library/CloudStorage/GoogleDrive" in path:
            counts["GoogleDrive"] += 1
        elif "/Library/CloudStorage/" in path:
            counts["Other"] += 1

    total = sum(counts.values())
    if total == 0:
        return ""

    ranked = sorted(
        [(name, count) for name, count in counts.items() if count > 0],
        key=lambda x: x[1],
        reverse=True
    )
    top = ranked[:3]
    parts = [f"{name} {((count / total) * 100):.0f}%" for name, count in top]
    return "Providers: " + " • ".join(parts)

def prompt_process(proc, snooze_hours=24, keep_days=1):
    command = (proc.get("command") or "").strip()
    cmd_token = (command.split() or [proc["comm"]])[0]
    process_name = os.path.basename(cmd_token) or os.path.basename(proc["comm"]) or proc["comm"]
    display_name = process_name
    if command and command != process_name:
        display_name = f"{process_name} ({command})"
    samples = proc.get("cpu_samples") or [proc["cpu"]]
    sample_text = ", ".join(f"{value:.1f}%" for value in samples)
    detail = (
        f"PID {proc['pid']} • CPU samples: {sample_text} • Elapsed {proc['etime']}"
        f"\nReason: {proc.get('reason', 'Matched the configured process policy')}"
    )
    if process_name == "fileproviderd":
        offender_summary = get_fileprovider_offender_summary(proc["pid"])
        if offender_summary:
            detail += f" • {offender_summary}"
    display_path = command or proc["comm"]
    swift_script = os.path.join(BASE_DIR, "prompt.swift")
    command = [
        "swift",
        swift_script,
        display_name,
        display_path,
        "false",
        "process",
        detail,
        str(snooze_hours),
        str(keep_days),
    ]
    try:
        result = subprocess.run(command, text=True, capture_output=True, check=False)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or f"swift exited {result.returncode}").strip()
            raise RuntimeError(detail.splitlines()[-1][:500])
        res = result.stdout.strip()
        upper = res.upper()
        if upper == "DELETE":
            return "KILL"
        if upper in {"INVESTIGATE", "KILL", "KEEP", "SNOOZE", "TRY", "SKIP", "WHITELIST", "QUIT"}:
            return upper
        return "QUIT"
    except Exception as e:
        log(f"Process prompt failed for {proc.get('comm', '?')}: {e}")
        raise RuntimeError(f"process prompt failed: {e}") from e

def build_process_investigation_prompt(proc):
    lines = [
        "Investigate this high-impact macOS process and help me decide what to do.",
        "",
        "Please cover:",
        "1. What this process likely is.",
        "2. The most likely reason it is using resources right now.",
        "3. Whether it is usually safe to kill.",
        "4. Concrete commands to verify the cause on macOS.",
        "5. Recommended next action.",
        "",
        "Process details:",
        f"- PID: {proc['pid']}",
        f"- Command name: {proc['comm']}",
        f"- Full command: {proc['command']}",
        f"- CPU: {proc['cpu']:.1f}%",
        f"- Elapsed: {proc['etime']}",
    ]
    if proc["comm"] == "fileproviderd":
        offender_summary = get_fileprovider_offender_summary(proc["pid"])
        if offender_summary:
            lines.append(f"- Notes: {offender_summary}")
    return "\n".join(lines)

_STDLIB_SUBPROCESS_RUN = subprocess.run


def copy_text_to_clipboard(text):
    ensure_interactive_qos()
    try:
        subprocess.run(["pbcopy"], input=text, text=True, check=True, timeout=2)
        return True
    except Exception as e:
        log(f"Failed to copy investigation prompt to clipboard: {e}")
        return False

def process_cwd(proc, default="/", *, cwd_reader=None):
    pid = proc.get("pid") if isinstance(proc, dict) else None
    if pid is not None and (cwd_reader is not None or subprocess.run is _STDLIB_SUBPROCESS_RUN):
        try:
            reader = cwd_reader
            if reader is None:
                from process_identity import read_cwd

                reader = read_cwd
            resolved = reader(pid)
            if resolved and os.path.isabs(resolved) and os.path.isdir(resolved):
                return resolved
        except Exception:
            pass
    ensure_interactive_qos()
    try:
        result = subprocess.run(
            ["lsof", "-n", "-P", "-a", "-p", str(proc["pid"]), "-d", "cwd", "-Fn"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                if line.startswith("n"):
                    cwd = line[1:]
                    if os.path.isabs(cwd) and os.path.isdir(cwd):
                        return cwd
    except Exception as e:
        log(f"Failed to resolve cwd for process {proc.get('pid', '?')}: {e}")
    return default

def build_codex_investigation_command(
    prompt_text,
    cwd="/",
    *,
    investigation_context=None,
    capture_script=None,
    investigation_token=None,
    started_at=None,
):
    launch_cwd = cwd if os.path.isabs(cwd) and os.path.isdir(cwd) else "/"
    context = investigation_context if isinstance(investigation_context, dict) else {}
    if not context or not capture_script or not os.path.isfile(capture_script):
        return "cd " + shlex.quote(launch_cwd) + " && exec codex " + shlex.quote(prompt_text)

    from activity_intelligence import investigation_summary_instruction

    token = str(investigation_token or uuid.uuid4().hex)
    launched_at = time.time() if started_at is None else float(started_at)
    augmented_prompt = prompt_text + investigation_summary_instruction(token)
    capture = [
        "/usr/bin/python3",
        capture_script,
        "capture",
        "--token",
        token,
        "--started-at",
        str(launched_at),
    ]
    for option, key in (
        ("--incident-id", "incident_id"),
        ("--process-key", "process_key"),
        ("--recurrence-group", "recurrence_group"),
    ):
        value = str(context.get(key) or "")
        if value:
            capture.extend([option, value])
    return (
        "cd " + shlex.quote(launch_cwd)
        + " && codex " + shlex.quote(augmented_prompt)
        + "; codex_status=$?; " + shlex.join(capture)
        + " >/dev/null 2>&1 || true; exit $codex_status"
    )

def create_codex_launch_file(
    prompt_text,
    cwd="/",
    directory=None,
    *,
    investigation_context=None,
    capture_script=None,
    investigation_token=None,
    started_at=None,
):
    """Create a private, self-deleting command file for a terminal tab."""
    codex_command = build_codex_investigation_command(
        prompt_text,
        cwd,
        investigation_context=investigation_context,
        capture_script=capture_script,
        investigation_token=investigation_token,
        started_at=started_at,
    )
    descriptor, path = tempfile.mkstemp(
        prefix="idle-maintenance-investigate-",
        suffix=".command",
        dir=directory,
        text=True,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write("#!/bin/zsh\n")
            handle.write('rm -f -- "$0"\n')
            handle.write(
                "exec /usr/bin/env -u TMUX -u TMUX_PANE "
                "TMUX_AUTO_ATTACH=0 "
                "TMUX_DIR_AUTO_ATTACH=0 "
                "TERMINAL_TMUX_AUTO_ATTACH=0 "
                "ITERM_TMUX_AUTO_START=0 "
                "TMUX_DISABLE_AUTO_START=1 "
                "/bin/zsh -lic "
                + shlex.quote(codex_command)
                + "\n"
            )
        os.chmod(path, 0o700)
    except Exception:
        try:
            os.close(descriptor)
        except OSError:
            pass
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    return path


def open_codex_in_terminal(
    prompt_text,
    cwd="/",
    launch_runner=subprocess.run,
    clipboard_fn=copy_text_to_clipboard,
    launch_directory=None,
    investigation_context=None,
    capture_script=None,
):
    """Open an investigation in a new terminal tab without Apple Events/TCC."""
    ensure_interactive_qos()
    prompt_copied = clipboard_fn(prompt_text)
    try:
        launch_file = create_codex_launch_file(
            prompt_text,
            cwd,
            launch_directory,
            investigation_context=investigation_context,
            capture_script=capture_script or os.path.join(BASE_DIR, "activity_intelligence.py"),
        )
    except OSError as error:
        log(f"Failed to create Codex investigation launch file: {error}")
        return False, None, prompt_copied

    launchers = (
        ("iTerm", ["/usr/bin/open", "-b", "com.googlecode.iterm2", launch_file]),
        ("Terminal", ["/usr/bin/open", "-b", "com.apple.Terminal", launch_file]),
    )
    for app_name, command in launchers:
        try:
            result = launch_runner(
                command,
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError) as error:
            log(f"Failed to open {app_name} for Codex investigation: {error}")
            continue
        if result.returncode == 0:
            return True, app_name, prompt_copied
        detail = (result.stderr or result.stdout or f"open exited {result.returncode}").strip()
        log(f"Failed to open {app_name} for Codex investigation: {detail}")

    try:
        os.unlink(launch_file)
    except OSError:
        pass
    return False, None, prompt_copied

def kill_process(pid):
    try:
        os.kill(pid, 15)
        time.sleep(0.4)
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except Exception:
        pass

    try:
        os.kill(pid, 9)
        return True
    except ProcessLookupError:
        return True
    except Exception as e:
        log(f"Failed to kill process {pid}: {e}")
        return False

def run_process_audit(config, prompt_budget=None):
    process_max_prompts = int(config.get("process_max_prompts", DEFAULT_MAX_PROMPTS))
    if prompt_budget is not None:
        process_max_prompts = min(process_max_prompts, max(0, int(prompt_budget)))
    if process_max_prompts <= 0:
        return True, 0

    process_queue = load_json(PROCESS_QUEUE_PATH)
    if isinstance(process_queue, dict):
        process_queue = []
    process_whitelist = load_custom_whitelist(PROCESS_WHITELIST_PATH)
    snooze_hours = max(0.0, float(config.get("process_snooze_hours", 24)))

    candidates = get_candidate_processes(config)
    candidate_by_comm = {p["comm"]: p for p in candidates}

    process_queue = [item for item in process_queue if item.get("comm") in candidate_by_comm]
    existing = {item.get("comm") for item in process_queue}
    for proc in candidates:
        if keep_entry_is_active(config, process_whitelist.get(proc["comm"]), "process_"):
            continue
        if proc["comm"] not in existing:
            process_queue.append({"comm": proc["comm"], "last_prompted": 0})

    process_queue.sort(key=lambda x: x.get("last_prompted", 0))
    current_queue = [item for item in process_queue]
    processed = 0

    for item in process_queue:
        if processed >= process_max_prompts:
            break
        proc = candidate_by_comm.get(item["comm"])
        if not proc:
            continue
        if queue_item_is_snoozed(item, snooze_hours):
            continue

        keep_days = next_keep_delay_days(
            config, process_whitelist.get(item["comm"]), "process_"
        )
        action = prompt_process(proc, snooze_hours=snooze_hours, keep_days=keep_days)
        if action == "QUIT":
            save_json(PROCESS_QUEUE_PATH, current_queue)
            save_json(PROCESS_WHITELIST_PATH, process_whitelist)
            return False, processed
        if action in {"KEEP", "WHITELIST"}:
            record_keep(process_whitelist, item["comm"])
            current_queue = [i for i in current_queue if i.get("comm") != item["comm"]]
            processed += 1
            continue
        if action == "KILL":
            success = kill_process(proc["pid"])
            if success:
                current_queue = [i for i in current_queue if i.get("comm") != item["comm"]]
                notify_user(
                    "Idle Maintenance",
                    f"Stopped {proc['comm']} (PID {proc['pid']}).",
                )
            else:
                for q_item in current_queue:
                    if q_item.get("comm") == item["comm"]:
                        q_item["last_prompted"] = int(time.time())
                notify_user(
                    "Idle Maintenance",
                    f"Could not stop {proc['comm']} (PID {proc['pid']}). See IdleMaintenance.log.",
                )
            processed += 1
            continue
        if action == "INVESTIGATE":
            prompt_text = build_process_investigation_prompt(proc)
            cwd = process_cwd(proc)
            opened, terminal_app, prompt_copied = open_codex_in_terminal(
                prompt_text,
                cwd,
                investigation_context={
                    "incident_id": str(proc.get("incident_id") or ""),
                    "process_key": str(proc.get("process_key") or ""),
                    "recurrence_group": str(proc.get("recurrence_group") or ""),
                },
            )
            if not opened:
                if prompt_copied:
                    log(f"Copied Codex investigation prompt for {proc['comm']} to clipboard.")
                    notify_user(
                        "Idle Maintenance",
                        "Could not open an investigation tab; the prompt was copied to the clipboard.",
                    )
                else:
                    log(f"Failed to open Codex investigation prompt for {proc['comm']}.")
                    notify_user(
                        "Idle Maintenance",
                        "Could not open or copy the investigation prompt. See IdleMaintenance.log.",
                    )
            for q_item in current_queue:
                if q_item.get("comm") == item["comm"]:
                    q_item["last_prompted"] = int(time.time())
            save_json(PROCESS_QUEUE_PATH, current_queue)
            processed += 1
            if opened:
                log(f"Opened Codex investigation for {proc['comm']} in {terminal_app} at {cwd}.")
            continue
        if action == "TRY":
            subprocess.run(["open", "-a", "Activity Monitor"], stderr=subprocess.DEVNULL)
            for q_item in current_queue:
                if q_item.get("comm") == item["comm"]:
                    q_item["last_prompted"] = int(time.time())
            save_json(PROCESS_QUEUE_PATH, current_queue)
            processed += 1
            time.sleep(1)
            continue

        # SNOOZE keeps the process in rotation but moves it behind older prompts.
        if action == "SNOOZE":
            for q_item in current_queue:
                if q_item.get("comm") == item["comm"]:
                    q_item["last_prompted"] = int(time.time())
            processed += 1
            continue

        # Backward compatibility for older prompt.swift processes.
        record_keep(process_whitelist, item["comm"])
        current_queue = [i for i in current_queue if i.get("comm") != item["comm"]]
        processed += 1

    save_json(PROCESS_QUEUE_PATH, current_queue)
    save_json(PROCESS_WHITELIST_PATH, process_whitelist)
    return True, processed

def find_app_pids(app_path, ps_runner=None):
    """Find PIDs whose executable binary resides inside the specified app bundle."""
    try:
        norm_app = os.path.realpath(os.path.abspath(app_path))
    except Exception:
        norm_app = os.path.abspath(app_path)
    norm_app_prefix = norm_app if norm_app.endswith(os.sep) else norm_app + os.sep

    if ps_runner is not None:
        raw_output = ps_runner()
    else:
        try:
            raw_output = subprocess.check_output(
                ["ps", "-axo", "pid=,comm="],
                text=True,
                stderr=subprocess.DEVNULL,
            )
        except (OSError, subprocess.CalledProcessError):
            return []

    if not isinstance(raw_output, str):
        if hasattr(raw_output, "stdout") and isinstance(raw_output.stdout, str):
            raw_output = raw_output.stdout
        else:
            raw_output = str(raw_output or "")

    pids = []
    my_pid = os.getpid()
    for line in raw_output.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) < 2:
            continue
        pid_str, comm = parts[0], parts[1]
        try:
            pid = int(pid_str)
        except ValueError:
            continue
        if pid <= 0 or pid == my_pid:
            continue
        try:
            norm_comm = os.path.realpath(os.path.abspath(comm))
        except Exception:
            norm_comm = os.path.abspath(comm)
        if norm_comm == norm_app or norm_comm.startswith(norm_app_prefix):
            pids.append(pid)
    return pids


def terminate_app_processes(
    app_path,
    cleanup_config=None,
    ps_runner=None,
    signal_fn=os.kill,
    sleep_fn=time.sleep,
    monotonic_fn=time.monotonic,
):
    """App-identity-scoped graceful termination with bounded SIGKILL fallback."""
    pids = find_app_pids(app_path, ps_runner=ps_runner)
    if not pids:
        return

    config = cleanup_config or {}
    grace_seconds = max(0.0, float(config.get("terminate_grace_seconds", 3.0)))
    poll_seconds = max(0.05, float(config.get("terminate_poll_seconds", 0.1)))

    alive = set()
    for pid in pids:
        try:
            signal_fn(pid, signal.SIGTERM)
            alive.add(pid)
        except (ProcessLookupError, PermissionError):
            pass

    if not alive or grace_seconds <= 0:
        return

    deadline = monotonic_fn() + grace_seconds
    while alive and monotonic_fn() < deadline:
        sleep_fn(min(poll_seconds, max(0.0, deadline - monotonic_fn())))
        still_alive = set()
        for pid in alive:
            try:
                signal_fn(pid, 0)
                still_alive.add(pid)
            except ProcessLookupError:
                pass
            except OSError:
                still_alive.add(pid)
        alive = still_alive

    for pid in alive:
        try:
            signal_fn(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    if alive:
        sleep_fn(0.1)


def delete_app(app_path, config):
    from workload_policy import collect_policy

    workload = collect_policy(config)
    if not workload["may_run"]:
        log(workload["summary"])
        return False
    cleanup, hooks = app_cleanup_config(config)
    restore_source = get_restore_source(config, app_path)
    allow_unknown = bool(cleanup.get("allow_unknown_restore_source", False))
    delete_mode = cleanup.get("delete_mode", "trash")
    ledger_path = cleanup.get("deletion_ledger", DELETION_LEDGER_PATH)

    if delete_mode != "trash":
        log(f"Refusing to delete {app_path}; unsupported delete_mode={delete_mode}.")
        notify_user("Idle Maintenance", f"Delete refused for {os.path.basename(app_path)}: unsupported delete mode.")
        return False

    if restore_source.get("source") == "unknown" and not allow_unknown:
        log(f"Refusing to delete unrecoverable app {app_path}; no Brewfile or MAS restore source found.")
        notify_user("Idle Maintenance", f"Delete refused for {os.path.basename(app_path)}: no restore source is configured.")
        return False

    metadata = app_metadata(app_path)
    hook_payload = {
        "action": "before_delete_app",
        "app_path": app_path,
        "bundle_id": metadata.get("bundle_id", ""),
        "delete_mode": delete_mode,
        "restore_command": restore_source.get("restore_command", ""),
        "restore_source": restore_source,
        "version": metadata.get("short_version") or metadata.get("version", ""),
    }
    if not run_delete_hooks(hooks.get("before_delete_app", []), hook_payload):
        notify_user("Idle Maintenance", f"Delete refused for {os.path.basename(app_path)}: a before-delete hook vetoed it.")
        return False

    terminate_app_processes(app_path, cleanup_config=cleanup)

    trash_dir = os.path.expanduser("~/.Trash")
    base_name = os.path.basename(app_path)
    dest_path = os.path.join(trash_dir, base_name)
    
    if os.path.exists(dest_path):
        import uuid
        dest_path = os.path.join(trash_dir, f"{base_name}_{uuid.uuid4().hex[:8]}")
        
    import shutil
    ledger_entry = {
        "action": "trashed",
        "app_path": app_path,
        "bundle_id": metadata.get("bundle_id", ""),
        "deleted_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "restore_command": restore_source.get("restore_command", ""),
        "restore_source": restore_source,
        "trash_path": dest_path,
        "version": metadata.get("short_version") or metadata.get("version", ""),
    }
    try:
        shutil.move(app_path, dest_path)
    except Exception as e:
        log(
            f"Failed to trash {app_path} via shutil; "
            f"skipping Finder automation and trying a privileged move: {e}"
        )
        success = trash_with_admin_mv(app_path, dest_path)
        if not success:
            notify_user("Idle Maintenance", f"Could not move {os.path.basename(app_path)} to Trash. See IdleMaintenance.log.")
            return False
        ledger_entry["action"] = "admin-trash"

    append_jsonl(ledger_path, ledger_entry)
    run_delete_hooks(hooks.get("after_delete_app", []), ledger_entry)
    _quarantine_leftover_configs(app_path, metadata, config)
    return True


def _unique_trash_path(app_path, reserved):
    trash_dir = os.path.expanduser("~/.Trash")
    base_name = os.path.basename(app_path)
    dest_path = os.path.join(trash_dir, base_name)
    while os.path.exists(dest_path) or dest_path in reserved:
        dest_path = os.path.join(trash_dir, f"{base_name}_{uuid.uuid4().hex[:8]}")
    reserved.add(dest_path)
    return dest_path


def batch_delete_apps(app_paths, config, *, base_dir=None, helper_runner=None):
    """Validate policy, terminate processes, and trash a batch of apps at once.

    User-owned apps are moved silently via the native Swift helper (FileManager.trashItem)
    with zero password prompts. Only root-owned apps requiring elevation trigger a single
    batched macOS auth prompt via the native Swift helper (never per-app from Python).
    """
    cleanup, hooks = app_cleanup_config(config)
    allow_unknown = bool(cleanup.get("allow_unknown_restore_source", False))
    delete_mode = cleanup.get("delete_mode", "trash")
    ledger_path = cleanup.get("deletion_ledger", DELETION_LEDGER_PATH)
    resolved_base = base_dir or BASE_DIR

    ordered_paths = [os.path.abspath(os.path.expanduser(str(p))) for p in app_paths]
    outcomes = {}
    prepared = []
    reserved_dests = set()

    for app_path in ordered_paths:
        app_name = os.path.basename(app_path) or "application"
        if not app_path or app_path == os.path.sep or not app_path.endswith(".app"):
            outcomes[app_path] = {
                "app_path": app_path,
                "ok": False,
                "action": "invalid-path",
                "trash_path": "",
                "restore_command": "",
                "restore_source": {},
                "error": "invalid application path",
            }
            continue
        if not os.path.exists(app_path):
            outcomes[app_path] = {
                "app_path": app_path,
                "ok": True,
                "action": "missing-app",
                "trash_path": "",
                "restore_command": "",
                "restore_source": {},
                "error": "",
            }
            continue
        if delete_mode != "trash":
            log(f"Refusing to delete {app_path}; unsupported delete_mode={delete_mode}.")
            outcomes[app_path] = {
                "app_path": app_path,
                "ok": False,
                "action": "refused",
                "trash_path": "",
                "restore_command": "",
                "restore_source": {},
                "error": f"unsupported delete_mode={delete_mode}",
            }
            continue

        restore_source = get_restore_source(config, app_path)
        if restore_source.get("source") == "unknown" and not allow_unknown:
            log(f"Refusing to delete unrecoverable app {app_path}; no Brewfile or MAS restore source found.")
            outcomes[app_path] = {
                "app_path": app_path,
                "ok": False,
                "action": "refused",
                "trash_path": "",
                "restore_command": "",
                "restore_source": restore_source,
                "error": "no restore source is configured",
            }
            continue

        metadata = app_metadata(app_path)
        hook_payload = {
            "action": "before_delete_app",
            "app_path": app_path,
            "bundle_id": metadata.get("bundle_id", ""),
            "delete_mode": delete_mode,
            "restore_command": restore_source.get("restore_command", ""),
            "restore_source": restore_source,
            "version": metadata.get("short_version") or metadata.get("version", ""),
        }
        if not run_delete_hooks(hooks.get("before_delete_app", []), hook_payload):
            outcomes[app_path] = {
                "app_path": app_path,
                "ok": False,
                "action": "vetoed",
                "trash_path": "",
                "restore_command": restore_source.get("restore_command", ""),
                "restore_source": restore_source,
                "error": "a before-delete hook vetoed it",
            }
            continue

        terminate_app_processes(app_path, cleanup_config=cleanup)
        dest_path = _unique_trash_path(app_path, reserved_dests)
        prepared.append({
            "app_path": app_path,
            "dest_path": dest_path,
            "metadata": metadata,
            "restore_source": restore_source,
        })

    if prepared:
        requests = [{"app_path": item["app_path"], "dest_path": item["dest_path"]} for item in prepared]
        helper_results = None
        if helper_runner is not None:
            helper_results = helper_runner(resolved_base, requests)
        else:
            try:
                from prompt_session import run_batch_trash

                helper_results = run_batch_trash(resolved_base, requests)
            except Exception as error:
                log(f"Native batch-trash helper unavailable, falling back: {error}")
                helper_results = None

        trash_by_path = {}
        if isinstance(helper_results, list) and len(helper_results) == len(prepared):
            for entry in helper_results:
                if isinstance(entry, dict) and entry.get("app_path"):
                    trash_by_path[str(entry["app_path"])] = entry
        else:
            needs_admin = []
            for item in prepared:
                app_path = item["app_path"]
                dest_path = item["dest_path"]
                try:
                    shutil.move(app_path, dest_path)
                    trash_by_path[app_path] = {
                        "app_path": app_path,
                        "ok": True,
                        "method": "trashed",
                        "trash_path": dest_path,
                        "error": "",
                    }
                except Exception as exc:
                    log(
                        f"Failed to trash {app_path} via shutil; queueing for batched privileged move: {exc}"
                    )
                    needs_admin.append((app_path, dest_path))
            if needs_admin:
                admin_results = trash_batch_with_admin_mv(needs_admin)
                for app_path, dest_path in needs_admin:
                    moved = bool(admin_results.get(app_path))
                    trash_by_path[app_path] = {
                        "app_path": app_path,
                        "ok": moved,
                        "method": "admin-trash",
                        "trash_path": dest_path if moved else "",
                        "error": "" if moved else "batched admin move failed",
                    }

        for item in prepared:
            app_path = item["app_path"]
            metadata = item["metadata"]
            restore_source = item["restore_source"]
            res = trash_by_path.get(app_path) or {}
            ok = bool(res.get("ok"))
            method = str(res.get("method") or "trashed")
            trash_path = str(res.get("trash_path") or item["dest_path"])
            error = str(res.get("error") or "")

            if not ok:
                outcomes[app_path] = {
                    "app_path": app_path,
                    "ok": False,
                    "action": "delete-failed",
                    "trash_path": "",
                    "restore_command": restore_source.get("restore_command", ""),
                    "restore_source": restore_source,
                    "error": error or "could not move application to Trash",
                }
                continue

            if method == "missing-app":
                outcomes[app_path] = {
                    "app_path": app_path,
                    "ok": True,
                    "action": "missing-app",
                    "trash_path": "",
                    "restore_command": restore_source.get("restore_command", ""),
                    "restore_source": restore_source,
                    "error": "",
                }
                continue

            ledger_entry = {
                "action": "admin-trash" if method == "admin-trash" else "trashed",
                "app_path": app_path,
                "bundle_id": metadata.get("bundle_id", ""),
                "deleted_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "restore_command": restore_source.get("restore_command", ""),
                "restore_source": restore_source,
                "trash_path": trash_path,
                "version": metadata.get("short_version") or metadata.get("version", ""),
            }
            append_jsonl(ledger_path, ledger_entry)
            run_delete_hooks(hooks.get("after_delete_app", []), ledger_entry)
            _quarantine_leftover_configs(app_path, metadata, config)
            outcomes[app_path] = {
                "app_path": app_path,
                "ok": True,
                "action": ledger_entry["action"],
                "trash_path": trash_path,
                "restore_command": restore_source.get("restore_command", ""),
                "restore_source": restore_source,
                "error": "",
            }

    return [outcomes[p] for p in ordered_paths]

def main():
    process_only = len(sys.argv) > 1 and sys.argv[1] == "--process-audit"
    from workload_policy import collect_policy

    config = load_config(BASE_DIR)
    workload = collect_policy(config)
    if not workload["may_run"]:
        # No queue, lock, audit or process sampling on the deferred path.
        print(workload["summary"], file=sys.stderr)
        return

    if is_running():
        log("Already running (lock file active). Exiting.")
        return
    ensure_state_dir()
    create_lock()

    try:
        if process_only:
            run_process_audit(config)
            return

        max_entries = int(config.get("max_entries_per_idle_return", config.get("max_prompts", DEFAULT_MAX_PROMPTS)))
        max_entries = max(0, max_entries)

        process_ok, process_prompts = run_process_audit(config, prompt_budget=max_entries)
        if not process_ok:
            return
        remaining_prompts = max(0, max_entries - process_prompts)

        auditor_path = os.path.join(BASE_DIR, "app_auditor.py")
        try:
            stale_output = subprocess.check_output(["/usr/bin/python3", auditor_path], text=True).splitlines()
        except:
            stale_output = []

        stale_apps = []
        stale_dates = {}
        for line in stale_output:
            line = line.strip()
            if not line:
                continue
            if "|" in line:
                path, date_str = line.split("|", 1)
                stale_apps.append(path)
                stale_dates[path] = date_str
            else:
                stale_apps.append(line)
                stale_dates[line] = "Unknown"

        max_prompts = min(int(config.get("max_prompts", DEFAULT_MAX_PROMPTS)), remaining_prompts)
        close_on_unfocus = False
        app_snooze_hours = max(0.0, float(config.get("app_snooze_hours", 720)))
        stale_days_limit = int(config.get("stale_days_limit", 90))

        queue = load_json(QUEUE_PATH)
        if isinstance(queue, dict): queue = []  # Just in case it gets mangled
        whitelist = load_custom_whitelist(WHITELIST_PATH)

        queue = [item for item in queue if item["path"] in stale_apps]
        existing_paths = [item["path"] for item in queue]
        for app in stale_apps:
            if app not in existing_paths and not keep_entry_is_active(config, whitelist.get(app)):
                queue.append({"path": app, "last_prompted": 0})

        queue.sort(key=lambda x: x["last_prompted"])

        processed = 0
        current_queue = [item for item in queue]

        for item in queue:
            if processed >= max_prompts:
                break
            if queue_item_is_snoozed(item, app_snooze_hours):
                continue

            app_done = False
            while not app_done and processed < max_prompts:
                last_used_info = app_usage_detail(
                    stale_dates.get(item["path"], "Unknown"), stale_days_limit
                )
                restore_source = get_restore_source(config, item["path"])
                cleanup, _ = app_cleanup_config(config)
                allow_unknown_restore = bool(cleanup.get("allow_unknown_restore_source", False))
                if restore_source.get("source") == "unknown" and not allow_unknown_restore:
                    last_used_info += " • Restore: unknown; delete disabled"
                elif restore_source.get("source") == "unknown":
                    last_used_info += " • Restore: unknown"
                else:
                    last_used_info += f" • Restore: {restore_source.get('restore_command', restore_source.get('source'))}"
                if item.get("last_prompted", 0) > 0:
                    last_used_info += f" (Last prompted/tried: {time.strftime('%Y-%m-%d', time.localtime(item['last_prompted']))})"
                keep_days = next_keep_delay_days(config, whitelist.get(item["path"]))
                action = prompt_user(
                    item["path"], close_on_unfocus, last_used_info,
                    snooze_hours=app_snooze_hours, keep_days=keep_days,
                )

                if action == "QUIT":
                    save_json(QUEUE_PATH, current_queue)
                    save_json(WHITELIST_PATH, whitelist)
                    return

                if action in {"KEEP", "WHITELIST"}:
                    record_keep(whitelist, item["path"])
                    current_queue = [i for i in current_queue if i["path"] != item["path"]]
                    processed += 1
                    app_done = True
                elif action == "DELETE":
                    success = delete_app(item["path"], config)
                    if success:
                        current_queue = [i for i in current_queue if i["path"] != item["path"]]
                        restore_command = restore_source.get("restore_command", "")
                        restore_note = f" Restore with: {restore_command}" if restore_command else ""
                        notify_user(
                            "Idle Maintenance",
                            f"Moved {os.path.basename(item['path'])} to Trash.{restore_note}",
                        )
                    else:
                        for q_item in current_queue:
                            if q_item["path"] == item["path"]:
                                q_item["last_prompted"] = int(time.time())
                    processed += 1
                    app_done = True
                elif action == "TRY":
                    subprocess.run(["open", item["path"]])
                    for q_item in current_queue:
                        if q_item["path"] == item["path"]:
                            q_item["last_prompted"] = int(time.time())
                    save_json(QUEUE_PATH, current_queue)
                    processed += 1
                    app_done = True
                else:  # SNOOZE/SKIP
                    for q_item in current_queue:
                        if q_item["path"] == item["path"]:
                            q_item["last_prompted"] = int(time.time())
                    processed += 1
                    app_done = True

        save_json(QUEUE_PATH, current_queue)
        save_json(WHITELIST_PATH, whitelist)

    finally:
        # Always clean up the lock file, even on crash or early exit
        if os.path.exists(LOCK_FILE):
            os.remove(LOCK_FILE)

if __name__ == "__main__":
    main()
