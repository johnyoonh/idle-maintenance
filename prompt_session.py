"""Persistent JSON-line client for the AppKit maintenance review window."""
from __future__ import annotations

import atexit
import fcntl
import hashlib
import json
import os
import subprocess
import threading
from typing import Any


PROMPT_HELPER_NAME = "IdleMaintenancePrompt"
PROMPT_COMPILE_TIMEOUT_SECONDS = 120


def prompt_command(base_dir: str, compiler_runner=subprocess.run) -> list[str]:
    """Return a precompiled prompt command, compiling a source checkout once if needed."""
    bundled_helper = os.path.join(base_dir, PROMPT_HELPER_NAME)
    if os.access(bundled_helper, os.X_OK):
        return [bundled_helper]

    script_path = os.path.join(base_dir, "prompt.swift")
    if not os.path.isfile(script_path):
        return ["swift", script_path]

    try:
        with open(script_path, "rb") as source:
            digest = hashlib.sha256(source.read()).hexdigest()
    except OSError:
        return ["swift", script_path]

    cache_root = os.path.join(
        os.path.expanduser("~/Library/Caches/idle-maintenance/prompt"),
        digest,
    )
    cached_helper = os.path.join(cache_root, PROMPT_HELPER_NAME)
    if os.access(cached_helper, os.X_OK):
        return [cached_helper]

    try:
        os.makedirs(cache_root, exist_ok=True)
    except OSError:
        return ["swift", script_path]
    lock_path = os.path.join(cache_root, ".compile.lock")
    temporary_helper = f"{cached_helper}.tmp.{os.getpid()}"
    try:
        with open(lock_path, "a", encoding="utf-8") as compile_lock:
            fcntl.flock(compile_lock.fileno(), fcntl.LOCK_EX)
            if os.access(cached_helper, os.X_OK):
                return [cached_helper]
            try:
                completed = compiler_runner(
                    [
                        "/usr/bin/xcrun",
                        "swiftc",
                        "-O",
                        "-framework",
                        "AppKit",
                        script_path,
                        "-o",
                        temporary_helper,
                    ],
                    text=True,
                    capture_output=True,
                    check=False,
                    timeout=PROMPT_COMPILE_TIMEOUT_SECONDS,
                )
                if completed.returncode == 0 and os.path.isfile(temporary_helper):
                    os.chmod(temporary_helper, 0o755)
                    os.replace(temporary_helper, cached_helper)
                    return [cached_helper]
            except (OSError, subprocess.SubprocessError):
                pass
            finally:
                try:
                    os.unlink(temporary_helper)
                except FileNotFoundError:
                    pass
    except OSError:
        pass
    return ["swift", script_path]


class PromptSession:
    """Reuse one Swift/AppKit process for a sequence of maintenance reviews."""

    def __init__(self, base_dir: str, runner=subprocess.Popen):
        self.base_dir = base_dir
        self.runner = runner
        self.command: list[str] | None = None
        self.process: subprocess.Popen[str] | None = None
        self.lock = threading.RLock()

    @property
    def script_path(self) -> str:
        return os.path.join(self.base_dir, "prompt.swift")

    def _start(self) -> subprocess.Popen[str]:
        process = self.process
        if process is not None and process.poll() is None:
            return process
        _ensure_interactive_qos()
        if self.command is None:
            self.command = prompt_command(self.base_dir)
        process = self.runner(
            [*self.command, "--session"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        self.process = process
        return process

    def ask(self, payload: dict[str, Any]) -> str:
        """Send one review to the persistent window and wait for its disposition."""
        with self.lock:
            process = self._start()
            if process.stdin is None or process.stdout is None:
                raise RuntimeError("review session did not expose stdin/stdout")
            try:
                process.stdin.write(json.dumps(payload, separators=(",", ":")) + "\n")
                process.stdin.flush()
                response = process.stdout.readline()
            except (BrokenPipeError, OSError) as error:
                self.close()
                raise RuntimeError(f"review session communication failed: {error}") from error
            if not response:
                code = process.poll()
                self.close()
                raise RuntimeError(f"review session closed without a response (exit {code})")
            return response.strip().upper()

    def close(self) -> None:
        with self.lock:
            process = self.process
            self.process = None
            if process is None:
                return
            if process.poll() is None:
                try:
                    if process.stdin is not None:
                        process.stdin.close()
                except OSError:
                    pass
                try:
                    process.terminate()
                    process.wait(timeout=1)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        process.kill()
                    except OSError:
                        pass


_SESSIONS: dict[str, PromptSession] = {}


def _ensure_interactive_qos() -> None:
    try:
        from maintenance_core import ensure_interactive_qos

        ensure_interactive_qos()
    except Exception:
        pass


def get_session(base_dir: str) -> PromptSession:
    key = os.path.abspath(base_dir)
    session = _SESSIONS.get(key)
    if session is None:
        session = PromptSession(key)
        _SESSIONS[key] = session
    return session


def legacy_prompt(base_dir: str, payload: dict[str, Any]) -> str:
    """Fallback to the historical one-window-per-question invocation."""
    _ensure_interactive_qos()
    command = [
        *prompt_command(base_dir),
        str(payload.get("name", "")),
        str(payload.get("path", "")),
        str(bool(payload.get("closeOnUnfocus", False))).lower(),
        str(payload.get("mode", "app")),
        str(payload.get("detail", "")),
        str(payload.get("snoozeHours", 24)),
        str(payload.get("keepDays", 1)),
        str(payload.get("policy", "review-only")),
        str(payload.get("copyText", "")),
        str(int(payload.get("pending", 0) or 0)),
        str(payload.get("headline", "")),
    ]
    completed = subprocess.run(command, text=True, capture_output=True, check=False)
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or f"swift exited {completed.returncode}").strip()
        raise RuntimeError(detail.splitlines()[-1][:500] if detail else "review prompt failed")
    return completed.stdout.strip().upper()


def ask_review(base_dir: str, payload: dict[str, Any]) -> str:
    """Prefer the persistent UI, with a compatibility fallback if it cannot start."""
    try:
        return get_session(base_dir).ask(payload)
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return legacy_prompt(base_dir, payload)


def read_native_idle_state(
    base_dir: str,
    *,
    runner=subprocess.run,
    timeout: float = 3.0,
) -> dict[str, Any] | None:
    """Read HID idle, screen-lock, display-sleep, media-assertion, and focus state natively."""
    command = prompt_command(base_dir)
    if not command or command[0] == "swift":
        # Avoid paying Swift interpreter startup cost on background polling loops.
        return None
    try:
        completed = runner(
            [*command, "--idle-state"],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0 or not (completed.stdout or "").strip():
        return None
    try:
        parsed = json.loads(completed.stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def ask_batch_app_review(
    base_dir: str,
    payload: dict[str, Any],
    *,
    runner=subprocess.run,
) -> dict[str, Any]:
    """Open the multi-app batch review window and return {cancelled, decisions}."""
    _ensure_interactive_qos()
    command = [*prompt_command(base_dir), "--batch-app-review"]
    completed = runner(
        command,
        input=json.dumps(payload, separators=(",", ":")),
        text=True,
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or f"prompt exited {completed.returncode}").strip()
        raise RuntimeError(detail.splitlines()[-1][:500] if detail else "batch app review failed")
    output = (completed.stdout or "").strip()
    if not output:
        return {"cancelled": True, "decisions": {}}
    parsed = json.loads(output.splitlines()[-1])
    if not isinstance(parsed, dict):
        return {"cancelled": True, "decisions": {}}
    decisions = parsed.get("decisions")
    return {
        "cancelled": bool(parsed.get("cancelled", False)),
        "decisions": dict(decisions) if isinstance(decisions, dict) else {},
    }


def run_batch_trash(
    base_dir: str,
    items: list[dict[str, str]],
    *,
    runner=subprocess.run,
    timeout: float = 180.0,
) -> list[dict[str, Any]] | None:
    """Trash apps via the native Swift helper (unprivileged first, single batched auth if needed)."""
    if not items:
        return []
    _ensure_interactive_qos()
    command = [*prompt_command(base_dir), "--batch-trash"]
    try:
        completed = runner(
            command,
            input=json.dumps(items, separators=(",", ":")),
            text=True,
            capture_output=True,
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0 or not (completed.stdout or "").strip():
        return None
    try:
        parsed = json.loads(completed.stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    results = parsed.get("results") if isinstance(parsed, dict) else None
    return results if isinstance(results, list) else None


def close_review_session(base_dir: str | None = None) -> None:
    if base_dir is not None:
        key = os.path.abspath(base_dir)
        session = _SESSIONS.pop(key, None)
        if session is not None:
            session.close()
        return
    sessions = list(_SESSIONS.values())
    _SESSIONS.clear()
    for session in sessions:
        session.close()


atexit.register(close_review_session)
