"""Shared HID-idle helpers for automatic review presentation."""
from __future__ import annotations

import os
import re
import subprocess
import time
from typing import Any, Callable


from maintenance_logger import log_slowdown, log_timeout

DEFAULT_IGNORE_DISPLAY_SLEEP_PROCESSES = (
    "caffeinate",
    "amphetamine",
    "keepingyouawake",
    "caffeine",
    "powerd",
)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def read_idle_seconds(
    command_runner: Callable[..., Any] | None = None,
    *,
    slow_threshold: float = 2.0,
) -> float | None:
    """Read HID idle time without privileges; return unknown when unavailable."""
    runner = command_runner or subprocess.run
    start = time.perf_counter()
    try:
        result = runner(
            ["/usr/sbin/ioreg", "-c", "IOHIDSystem", "-d", "4"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        log_timeout("idle_gate", "read_idle_seconds (ioreg)", timeout=5.0, details=str(exc))
        return None
    except (OSError, subprocess.SubprocessError):
        return None
    duration = time.perf_counter() - start
    if duration >= slow_threshold:
        log_slowdown("idle_gate", "read_idle_seconds (ioreg)", duration=duration, threshold=slow_threshold)
    if result.returncode != 0:
        return None
    match = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', result.stdout or "")
    return int(match.group(1)) / 1_000_000_000 if match else None


def read_idle_state(
    *,
    base_dir: str | None = None,
    native_reader: Callable[[str], dict[str, Any] | None] | None = None,
    idle_seconds_reader: Callable[[], float | None] | None = None,
) -> dict[str, Any]:
    """Read native idle, screen-lock, display-sleep, media-assertion, and focus state.

    Falls back to HID-only `read_idle_seconds` when the compiled helper is unavailable.
    """
    resolved_base = base_dir or BASE_DIR
    native: dict[str, Any] | None = None
    try:
        if native_reader is not None:
            native = native_reader(resolved_base)
        else:
            from prompt_session import read_native_idle_state

            native = read_native_idle_state(resolved_base)
    except Exception:
        native = None

    if isinstance(native, dict) and native.get("idle_seconds") is not None:
        try:
            idle_val = max(0.0, float(native["idle_seconds"]))
        except (TypeError, ValueError):
            idle_val = None
        if idle_val is not None:
            blockers = native.get("display_sleep_blockers")
            return {
                "source": "native",
                "idle_seconds": idle_val,
                "screen_locked": bool(native.get("screen_locked", False)),
                "display_asleep": bool(native.get("display_asleep", False)),
                "on_console": bool(native.get("on_console", True)),
                "prevent_display_sleep": bool(native.get("prevent_display_sleep", False)),
                "display_sleep_blockers": [str(x) for x in blockers] if isinstance(blockers, list) else [],
                "frontmost_app": str(native.get("frontmost_app") or ""),
                "frontmost_fullscreen": bool(native.get("frontmost_fullscreen", False)),
            }

    fallback_reader = idle_seconds_reader or read_idle_seconds
    idle_seconds = fallback_reader()
    return {
        "source": "ioreg-fallback",
        "idle_seconds": idle_seconds,
        "screen_locked": None,
        "display_asleep": None,
        "on_console": None,
        "prevent_display_sleep": None,
        "display_sleep_blockers": [],
        "frontmost_app": "",
        "frontmost_fullscreen": False,
    }


def idle_window_contains(
    idle_seconds: float | None,
    minimum_seconds: float,
    maximum_seconds: float = 0,
) -> bool:
    """Return whether a known idle sample is in the configured review window.

    A nonpositive maximum means there is no upper bound.
    """
    if idle_seconds is None:
        return False
    idle = float(idle_seconds)
    minimum = max(0.0, float(minimum_seconds))
    maximum = float(maximum_seconds)
    return idle >= minimum and (maximum <= 0 or idle < max(minimum, maximum))


def _has_active_media_or_display_blocker(
    state: dict[str, Any],
    config: dict[str, Any],
) -> bool:
    ignored_raw = config.get(
        "idle_gate_ignore_display_sleep_processes",
        DEFAULT_IGNORE_DISPLAY_SLEEP_PROCESSES,
    )
    ignored = {
        str(item).strip().lower()
        for item in (ignored_raw or ())
        if str(item).strip()
    }
    blockers = state.get("display_sleep_blockers")
    if isinstance(blockers, list) and blockers:
        return any(str(name).strip().lower() not in ignored for name in blockers if str(name).strip())
    return bool(state.get("prevent_display_sleep") is True)


def evaluate_idle_gate(
    state: dict[str, Any] | None,
    config: dict[str, Any],
    *,
    minimum_seconds: float | None = None,
    maximum_seconds: float | None = None,
) -> tuple[bool, str]:
    """Return (eligible, reason) for showing an automatic popup only when truly idle."""
    if not isinstance(state, dict):
        return False, "idle-state-unavailable"
    idle_seconds = state.get("idle_seconds")
    if idle_seconds is None:
        return False, "idle-unavailable"

    active_cutoff = max(0.0, float(config.get("return_active_cutoff_seconds", 30)))
    min_idle = (
        max(0.0, float(minimum_seconds))
        if minimum_seconds is not None
        else max(active_cutoff, float(config.get("review_prompt_idle_seconds", 300)))
    )
    max_idle = (
        float(maximum_seconds)
        if maximum_seconds is not None
        else float(config.get("review_prompt_idle_max_seconds", 1800))
    )
    if not idle_window_contains(idle_seconds, min_idle, max_idle):
        return False, "not-in-idle-window"

    if bool(config.get("idle_gate_require_unlocked", True)):
        if state.get("screen_locked") is True:
            return False, "screen-locked"
        if state.get("display_asleep") is True:
            return False, "display-asleep"
        if state.get("on_console") is False:
            return False, "off-console"

    if bool(config.get("idle_gate_check_media_and_focus", True)):
        if _has_active_media_or_display_blocker(state, config):
            return False, "display-sleep-prevented"
        if state.get("frontmost_fullscreen") is True:
            return False, "frontmost-fullscreen"
        suppressed_raw = config.get("resource_monitor_suppress_fullscreen_or_call_apps") or ()
        suppressed = [str(item).strip().lower() for item in suppressed_raw if str(item).strip()]
        front = str(state.get("frontmost_app") or "").strip().lower()
        if front and any(target in front for target in suppressed):
            return False, "suppressed-app-active"

    return True, "idle"


def is_actually_idle(
    config: dict[str, Any],
    *,
    base_dir: str | None = None,
    state_provider: Callable[[], dict[str, Any]] | None = None,
    minimum_seconds: float | None = None,
    maximum_seconds: float | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Sample current idle/session state and evaluate whether an automatic popup may open."""
    state = state_provider() if state_provider is not None else read_idle_state(base_dir=base_dir)
    eligible, reason = evaluate_idle_gate(
        state,
        config,
        minimum_seconds=minimum_seconds,
        maximum_seconds=maximum_seconds,
    )
    return eligible, reason, state


def wait_until_idle(
    minimum_seconds: float,
    *,
    maximum_seconds: float = 0,
    idle_provider: Callable[[], float | None] = read_idle_seconds,
    poll_interval: float = 30,
    sleep_fn: Callable[[float], None] = time.sleep,
    slow_threshold: float = 10.0,
    timeout: float | None = None,
) -> float:
    """Wait for a known HID sample to meet the configured idle window."""
    delay = max(1.0, float(poll_interval))
    start = time.perf_counter()
    last_warning = start
    effective_timeout = timeout if timeout is not None else (maximum_seconds if maximum_seconds > 0 else None)
    while True:
        idle_seconds = idle_provider()
        now = time.perf_counter()
        elapsed = now - start
        if idle_window_contains(idle_seconds, minimum_seconds, maximum_seconds):
            if elapsed >= slow_threshold:
                log_slowdown(
                    "idle_gate",
                    "wait_until_idle",
                    duration=elapsed,
                    threshold=slow_threshold,
                    details=f"waited {elapsed:.1f}s for {minimum_seconds:.0f}s idle window",
                )
            return float(idle_seconds)
        if effective_timeout is not None and elapsed >= effective_timeout:
            log_timeout(
                "idle_gate",
                "wait_until_idle",
                timeout=effective_timeout,
                details=f"target {minimum_seconds:.0f}s not reached within {effective_timeout:.0f}s limit",
            )
            return float(idle_seconds) if idle_seconds is not None else 0.0
        if elapsed >= slow_threshold and (now - last_warning) >= 60.0:
            last_warning = now
            log_slowdown(
                "idle_gate",
                "wait_until_idle",
                duration=elapsed,
                threshold=slow_threshold,
                details=f"still waiting ({elapsed:.1f}s elapsed, target {minimum_seconds:.0f}s, current idle {idle_seconds}s)",
            )
        sleep_fn(delay)

