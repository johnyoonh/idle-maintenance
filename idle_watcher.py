#!/usr/bin/python3
import json
import os
import signal
import subprocess
import sys
import tempfile
import time

from idle_config import APP_SUPPORT_DIR, get_handoff_app, get_handoff_url, load_config
from idle_gate import idle_window_contains, read_idle_seconds
from maintenance_logger import log_slowdown, log_timeout, track_slowdown
from shortcut_review import normalize_command

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = APP_SUPPORT_DIR
WATCHER_LOCK_FILE = "/tmp/idle_watcher.lock"
APP_USAGE_WATCHER_LOCK_FILE = "/tmp/idle_maintenance_app_usage_watcher.lock"
DEFERRED_EXIT_CODE = 75


def get_idle_time_seconds():
    return read_idle_seconds()


def review_gate_transition(
    idle_time,
    *,
    was_idle,
    review_pending,
    away_seconds,
    active_cutoff_seconds,
    review_idle_seconds,
    review_idle_max_seconds,
):
    """Advance the legacy review gate without observing individual input events."""
    if idle_time is None:
        return was_idle, review_pending, False
    if was_idle and idle_time < active_cutoff_seconds:
        return False, True, False
    if review_pending and idle_window_contains(
        idle_time, review_idle_seconds, review_idle_max_seconds
    ):
        return was_idle, False, True
    if idle_time > away_seconds:
        return True, review_pending, False
    return was_idle, review_pending, False


def review_cooldown_transition(
    should_review,
    *,
    review_pending,
    now,
    last_triggered,
    cooldown_seconds,
):
    """Retain a due review until the post-trigger cooldown expires."""
    if not should_review:
        return review_pending, False
    cooldown = max(0.0, float(cooldown_seconds))
    if now - last_triggered >= cooldown:
        return False, True
    return True, False


def _run_return_command(command, *, command_runner):
    cmd_name = command[0] if isinstance(command, (list, tuple)) and command else str(command)
    with track_slowdown("idle_watcher", f"return_command:{cmd_name}", threshold=2.0):
        try:
            result = command_runner(command, check=False)
        except (OSError, subprocess.SubprocessError) as error:
            return {
                "command": command,
                "returncode": 127,
                "error": str(error),
            }

    returncode = int(getattr(result, "returncode", 0))
    return {
        "command": command,
        "returncode": returncode,
        "error": "" if returncode == 0 else f"exit {returncode}",
    }


def open_return_page_review(
    config,
    *,
    command_runner=subprocess.run,
    sleep_fn=time.sleep,
):
    """Activate Obsidian and review the Markdown page it currently shows."""
    obsidian_command = normalize_command(config.get("return_obsidian_command"))
    srs_command = normalize_command(config.get("return_obsidian_srs_command"))
    if not obsidian_command and not srs_command:
        return {"configured": False, "ok": True, "steps": []}

    steps = []
    if obsidian_command:
        steps.append(_run_return_command(obsidian_command, command_runner=command_runner))

    if srs_command:
        if obsidian_command:
            try:
                delay = max(0.0, float(config.get("return_obsidian_srs_delay_seconds", 0.8)))
            except (TypeError, ValueError):
                delay = 0.8
            if delay:
                sleep_fn(delay)
        steps.append(_run_return_command(srs_command, command_runner=command_runner))

    return {
        "configured": True,
        "ok": all(step["returncode"] == 0 for step in steps),
        "steps": steps,
    }


RESULT_FILE_ENV = "IDLE_MAINTENANCE_RESULT_FILE"


def _read_interactive_result(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def trigger_maintenance(
    *,
    command_runner=subprocess.run,
    sleep_fn=time.sleep,
    automatic=True,
):
    """Finish reviews, restore focus, then open Obsidian's current-page SRS."""
    interactive_script = os.path.join(BASE_DIR, "maintenance_interactive.py")
    child_env = os.environ.copy()
    child_env.pop("IDLE_MAINTENANCE_SKIP_SHORTCUT_REVIEW", None)
    if automatic:
        child_env["IDLE_MAINTENANCE_AUTOMATIC"] = "1"
    else:
        child_env.pop("IDLE_MAINTENANCE_AUTOMATIC", None)
    with tempfile.TemporaryDirectory(prefix="idle-maint-result-") as tmpdir:
        result_file = os.path.join(tmpdir, "result.json")
        child_env[RESULT_FILE_ENV] = result_file
        with track_slowdown("idle_watcher", "maintenance_interactive.py", threshold=5.0):
            interactive_result = command_runner(
                ["/usr/bin/python3", interactive_script],
                check=False,
                env=child_env,
            )
        interactive_metadata = _read_interactive_result(result_file)
    if int(getattr(interactive_result, "returncode", 0) or 0) == DEFERRED_EXIT_CODE:
        return {
            "ok": True,
            "deferred": True,
            "reason": "not-idle",
            "command": [],
            "returncode": DEFERRED_EXIT_CODE,
            "fallback": False,
            "error": "",
            "page_review": {"configured": False, "ok": True, "steps": []},
        }
    if interactive_metadata.get("suppress_return_windows"):
        return {
            "ok": True,
            "skipped_followup": True,
            "reason": "apple-shortcut-review-completed",
            "command": [],
            "returncode": 0,
            "fallback": False,
            "error": "",
            "page_review": {"configured": False, "ok": True, "steps": []},
        }

    config = load_config(BASE_DIR)
    focus_command = normalize_command(
        config.get("return_focus_command") or config.get("return_handoff_command")
    )
    focus_error = ""
    focus_returncode = 127
    if focus_command:
        with track_slowdown("idle_watcher", "return_focus_command", threshold=2.0):
            try:
                focus_result = command_runner(focus_command, check=False)
                focus_returncode = int(focus_result.returncode)
            except (OSError, subprocess.SubprocessError) as error:
                focus_error = str(error)
    if focus_returncode != 0:
        # Preserve the existing handoff as a fail-safe when Hammerspoon or the
        # configured coordinator cannot be launched.
        target_url = get_handoff_url(config)
        if target_url:
            with track_slowdown("idle_watcher", "fallback_open_url", threshold=2.0):
                command_runner(["open", target_url], check=False)
        else:
            target_app = get_handoff_app(config)
            if target_app:
                with track_slowdown("idle_watcher", f"fallback_open_app:{target_app}", threshold=2.0):
                    command_runner(["open", "-a", target_app], check=False)

    page_review = open_return_page_review(
        config,
        command_runner=command_runner,
        sleep_fn=sleep_fn,
    )
    return {
        "ok": focus_returncode == 0,
        "command": focus_command,
        "returncode": focus_returncode,
        "fallback": focus_returncode != 0,
        "error": (
            focus_error
            or (f"resume focus exited {focus_returncode}" if focus_returncode != 0 else "")
        ),
        "page_review": page_review,
    }


def is_pid_running(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def is_app_usage_watcher_running():
    if os.path.exists(APP_USAGE_WATCHER_LOCK_FILE):
        try:
            with open(APP_USAGE_WATCHER_LOCK_FILE, "r") as handle:
                pid = int(handle.read().strip())
            return is_pid_running(pid)
        except (OSError, ValueError):
            pass
    return False


def start_app_usage_watcher():
    if is_app_usage_watcher_running():
        return

    watcher_binary = os.path.join(BASE_DIR, "app_usage_watcher")
    watcher_script = os.path.join(BASE_DIR, "app_usage_watcher.swift")
    if os.path.exists(watcher_binary) and os.access(watcher_binary, os.X_OK):
        cmd = [watcher_binary]
    elif os.path.exists(watcher_script):
        cmd = ["/usr/bin/swift", watcher_script]
    else:
        return

    subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def is_watcher_running():
    if os.path.exists(WATCHER_LOCK_FILE):
        try:
            with open(WATCHER_LOCK_FILE, "r") as handle:
                pid = int(handle.read().strip())
            os.kill(pid, 0)
            return True
        except (OSError, ValueError):
            pass
    return False


def create_watcher_lock():
    with open(WATCHER_LOCK_FILE, "w") as handle:
        handle.write(str(os.getpid()))


def remove_watcher_lock():
    if os.path.exists(WATCHER_LOCK_FILE):
        os.remove(WATCHER_LOCK_FILE)


def main():
    if is_watcher_running():
        print("idle_watcher already running. Exiting.")
        sys.exit(0)
    create_watcher_lock()
    start_app_usage_watcher()

    signal.signal(signal.SIGTERM, lambda *_: (remove_watcher_lock(), sys.exit(0)))
    signal.signal(signal.SIGINT, lambda *_: (remove_watcher_lock(), sys.exit(0)))

    try:
        config = load_config(BASE_DIR)
        idle_threshold_seconds = max(0.0, float(config.get("idle_threshold_minutes", 10))) * 60
        check_interval_seconds = max(1.0, float(config.get("check_interval_seconds", 30)))
        post_trigger_cooldown_seconds = max(
            0.0,
            float(config.get("post_trigger_cooldown_seconds", 3600)),
        )
        active_cutoff_seconds = max(
            0.0,
            float(config.get("return_active_cutoff_seconds", 30)),
        )
        review_idle_seconds = max(
            active_cutoff_seconds,
            float(config.get("review_prompt_idle_seconds", 300)),
        )
        review_idle_max_seconds = float(
            config.get("review_prompt_idle_max_seconds", 0)
        )

        # This watcher is opt-in. Starting it intentionally runs one review immediately.
        trigger_maintenance()
        last_triggered = time.time()

        was_idle = False
        review_pending = False
        while True:
            idle_time = get_idle_time_seconds()
            was_idle, review_pending, should_review = review_gate_transition(
                idle_time,
                was_idle=was_idle,
                review_pending=review_pending,
                away_seconds=idle_threshold_seconds,
                active_cutoff_seconds=active_cutoff_seconds,
                review_idle_seconds=review_idle_seconds,
                review_idle_max_seconds=review_idle_max_seconds,
            )

            if should_review:
                review_pending, should_trigger = review_cooldown_transition(
                    should_review,
                    review_pending=review_pending,
                    now=time.time(),
                    last_triggered=last_triggered,
                    cooldown_seconds=post_trigger_cooldown_seconds,
                )
                if should_trigger:
                    trigger_maintenance()
                    last_triggered = time.time()

            time.sleep(check_interval_seconds)
    finally:
        remove_watcher_lock()


if __name__ == "__main__":
    main()
