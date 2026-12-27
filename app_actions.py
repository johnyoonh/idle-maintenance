#!/usr/bin/env python3
"""Durable serial background processing for destructive application actions."""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterator

from idle_config import APP_SUPPORT_DIR, load_config

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(APP_SUPPORT_DIR, "app-actions.json")
STATE_LOCK_PATH = os.path.join(APP_SUPPORT_DIR, "app-actions-state.lock")
WORKER_LOCK_PATH = os.path.join(APP_SUPPORT_DIR, "app-actions-worker.lock")
TERMINAL_RETENTION_SECONDS = 30 * 24 * 60 * 60
MAX_TERMINAL_JOBS = 100
ACTIVE_STATES = {"pending", "running"}
TERMINAL_STATES = {"completed", "failed"}


def _default_state() -> dict[str, Any]:
    return {"version": 1, "jobs": []}


def _state_lock_path(state_path: str, lock_path: str | None) -> str:
    if lock_path:
        return lock_path
    if os.path.abspath(state_path) == os.path.abspath(STATE_PATH):
        return STATE_LOCK_PATH
    return state_path + ".lock"


def _load_state_unlocked(path: str) -> dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return _default_state()
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        return _default_state()
    data.setdefault("version", 1)
    return data


def _atomic_write(path: str, data: dict[str, Any]) -> None:
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".app-actions.", suffix=".tmp", dir=directory, text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        try:
            directory_fd = os.open(directory, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _prune_jobs(state: dict[str, Any], now: float) -> None:
    active: list[dict[str, Any]] = []
    terminal: list[dict[str, Any]] = []
    cutoff = now - TERMINAL_RETENTION_SECONDS
    for raw in state.get("jobs", []):
        if not isinstance(raw, dict):
            continue
        job = dict(raw)
        if job.get("state") in ACTIVE_STATES:
            active.append(job)
            continue
        if job.get("state") not in TERMINAL_STATES:
            continue
        finished = float(job.get("finished_at") or 0)
        if finished >= cutoff:
            terminal.append(job)
    terminal.sort(key=lambda job: float(job.get("finished_at") or 0), reverse=True)
    state["jobs"] = active + terminal[:MAX_TERMINAL_JOBS]


@contextlib.contextmanager
def _locked_state(
    state_path: str = STATE_PATH,
    *,
    lock_path: str | None = None,
    now: float | None = None,
) -> Iterator[dict[str, Any]]:
    resolved_lock = _state_lock_path(state_path, lock_path)
    os.makedirs(os.path.dirname(state_path), exist_ok=True)
    os.makedirs(os.path.dirname(resolved_lock), exist_ok=True)
    current = time.time() if now is None else float(now)
    with open(resolved_lock, "a+", encoding="utf-8") as lock_handle:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        state = _load_state_unlocked(state_path)
        _prune_jobs(state, current)
        try:
            yield state
        finally:
            _prune_jobs(state, current)
            _atomic_write(state_path, state)
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)


def enqueue_trash_action(
    app_path: str,
    *,
    state_path: str = STATE_PATH,
    lock_path: str | None = None,
    now: float | None = None,
    job_id: str | None = None,
) -> dict[str, Any]:
    """Durably enqueue one Trash request before the review advances."""
    path = os.path.abspath(os.path.expanduser(str(app_path)))
    if not path or path == os.path.sep:
        raise ValueError("invalid application path")
    requested = time.time() if now is None else float(now)
    job = {
        "id": job_id or uuid.uuid4().hex,
        "action": "trash",
        "app_path": path,
        "state": "pending",
        "requested_at": requested,
        "started_at": None,
        "finished_at": None,
        "error": "",
        "result": {},
    }
    with _locked_state(state_path, lock_path=lock_path, now=requested) as state:
        for existing in state["jobs"]:
            if existing.get("state") in ACTIVE_STATES and existing.get("app_path") == path:
                return dict(existing)
        state["jobs"].append(job)
    return dict(job)


def enqueue_trash_batch(
    app_paths: list[str],
    *,
    state_path: str = STATE_PATH,
    lock_path: str | None = None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Durably enqueue multiple Trash requests atomically in one lock acquisition."""
    if not app_paths:
        return []
    requested = time.time() if now is None else float(now)
    normalized: list[str] = []
    for raw in app_paths:
        path = os.path.abspath(os.path.expanduser(str(raw)))
        if not path or path == os.path.sep:
            raise ValueError("invalid application path")
        if path not in normalized:
            normalized.append(path)

    queued: list[dict[str, Any]] = []
    with _locked_state(state_path, lock_path=lock_path, now=requested) as state:
        active_by_path = {
            str(existing.get("app_path")): existing
            for existing in state["jobs"]
            if existing.get("state") in ACTIVE_STATES and existing.get("app_path")
        }
        for offset, path in enumerate(normalized):
            existing = active_by_path.get(path)
            if existing is not None:
                queued.append(dict(existing))
                continue
            job = {
                "id": uuid.uuid4().hex,
                "action": "trash",
                "app_path": path,
                "state": "pending",
                "requested_at": requested + offset * 1e-6,
                "started_at": None,
                "finished_at": None,
                "error": "",
                "result": {},
            }
            state["jobs"].append(job)
            active_by_path[path] = job
            queued.append(dict(job))
    return queued


def active_action_paths(
    *,
    state_path: str = STATE_PATH,
    lock_path: str | None = None,
    now: float | None = None,
) -> set[str]:
    """Return apps already committed to destructive background processing."""
    current = time.time() if now is None else float(now)
    with _locked_state(state_path, lock_path=lock_path, now=current) as state:
        return {
            str(job.get("app_path"))
            for job in state["jobs"]
            if job.get("state") in ACTIVE_STATES and job.get("app_path")
        }


def _has_pending_jobs(state_path: str, lock_path: str | None) -> bool:
    try:
        with _locked_state(state_path, lock_path=lock_path) as state:
            return any(job.get("state") == "pending" for job in state.get("jobs", []))
    except Exception:
        return False


def _acquire_worker_lock(
    worker_lock_fd: int,
    *,
    has_pending_jobs: Callable[[], bool] | None = None,
    retries: int = 20,
    retry_delay: float = 0.05,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bool:
    try:
        fcntl.flock(worker_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        pass

    if has_pending_jobs is None or not has_pending_jobs():
        return False

    for _ in range(retries):
        sleep_fn(retry_delay)
        try:
            fcntl.flock(worker_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            pass
        if not has_pending_jobs():
            return False
    return False


def _claim_next_job(
    *,
    state_path: str,
    lock_path: str | None,
    now: float,
    worker_lock_fileno: int | None = None,
) -> dict[str, Any] | None:
    claimed: dict[str, Any] | None = None
    with _locked_state(state_path, lock_path=lock_path, now=now) as state:
        pending = [job for job in state["jobs"] if job.get("state") == "pending"]
        pending.sort(key=lambda job: float(job.get("requested_at") or 0))
        if pending:
            target_id = pending[0].get("id")
            for job in state["jobs"]:
                if job.get("id") == target_id:
                    job["state"] = "running"
                    job["started_at"] = now
                    job["error"] = ""
                    claimed = dict(job)
                    break
        elif worker_lock_fileno is not None:
            try:
                fcntl.flock(worker_lock_fileno, fcntl.LOCK_UN)
            except OSError:
                pass
    return claimed


def _claim_pending_batch(
    *,
    state_path: str,
    lock_path: str | None,
    now: float,
    worker_lock_fileno: int | None = None,
) -> list[dict[str, Any]]:
    claimed: list[dict[str, Any]] = []
    with _locked_state(state_path, lock_path=lock_path, now=now) as state:
        pending = [job for job in state["jobs"] if job.get("state") == "pending"]
        pending.sort(key=lambda job: float(job.get("requested_at") or 0))
        if pending:
            target_ids = {job.get("id") for job in pending}
            claimed_by_id: dict[str, dict[str, Any]] = {}
            for job in state["jobs"]:
                job_id = job.get("id")
                if job_id in target_ids:
                    job["state"] = "running"
                    job["started_at"] = now
                    job["error"] = ""
                    claimed_by_id[str(job_id)] = dict(job)
            claimed = [claimed_by_id[str(job["id"])] for job in pending if str(job["id"]) in claimed_by_id]
        elif worker_lock_fileno is not None:
            try:
                fcntl.flock(worker_lock_fileno, fcntl.LOCK_UN)
            except OSError:
                pass
    return claimed


def _finish_job(
    job_id: str,
    outcome: dict[str, Any],
    *,
    state_path: str,
    lock_path: str | None,
    now: float,
) -> None:
    terminal_state = "completed" if outcome.get("state") == "completed" else "failed"
    with _locked_state(state_path, lock_path=lock_path, now=now) as state:
        for job in state["jobs"]:
            if job.get("id") != job_id:
                continue
            job["state"] = terminal_state
            job["finished_at"] = now
            job["error"] = str(outcome.get("error") or "")
            result = outcome.get("result")
            job["result"] = dict(result) if isinstance(result, dict) else {}
            break


def _fail_interrupted_running(
    *,
    state_path: str,
    lock_path: str | None,
    now: float,
) -> None:
    """Do not retry an interrupted destructive action automatically."""
    with _locked_state(state_path, lock_path=lock_path, now=now) as state:
        for job in state["jobs"]:
            if job.get("state") != "running":
                continue
            job["state"] = "failed"
            job["finished_at"] = now
            job["error"] = "worker interrupted before completion status was recorded; not retried"
            job["result"] = {"outcome": "interrupted"}


def _execute_trash_job(job: dict[str, Any], *, base_dir: str = BASE_DIR) -> dict[str, Any]:
    """Revalidate current policy and delegate the actual move/ledger/hooks to maintenance_core."""
    import maintenance_core as core

    app_path = os.path.abspath(os.path.expanduser(str(job.get("app_path") or "")))
    app_name = os.path.basename(app_path) or "application"
    if not app_path or app_path == os.path.sep or not app_path.endswith(".app"):
        core.notify_user("Idle Maintenance", f"Trash action failed for {app_name}: invalid application path.")
        return {"state": "failed", "error": "invalid application path", "result": {"outcome": "invalid-path"}}
    if not os.path.exists(app_path):
        core.notify_user("Idle Maintenance", f"Skipped {app_name}: application is no longer installed.")
        return {"state": "completed", "result": {"outcome": "missing-app"}}

    try:
        config = load_config(base_dir)
        cleanup, hooks = core.app_cleanup_config(config)
        restore_source = core.get_restore_source(config, app_path)
        # Touch the values here so the worker explicitly validates their current shape;
        # maintenance_core.delete_app re-reads and enforces them immediately before moving.
        if not isinstance(cleanup, dict) or not isinstance(hooks, dict) or not isinstance(restore_source, dict):
            raise RuntimeError("invalid cleanup policy state")
        success = bool(core.delete_app(app_path, config))
    except Exception as error:
        core.log(f"Background Trash action failed for {app_path}: {error}")
        core.notify_user("Idle Maintenance", f"Could not process Trash action for {app_name}. See IdleMaintenance.log.")
        return {
            "state": "failed",
            "error": str(error),
            "result": {"outcome": "exception"},
        }

    if not success:
        return {
            "state": "failed",
            "error": "destructive action was refused or failed",
            "result": {"outcome": "delete-failed", "restore_source": restore_source},
        }

    restore_command = str(restore_source.get("restore_command") or "")
    restore_note = f" Restore with: {restore_command}" if restore_command else ""
    core.notify_user("Idle Maintenance", f"Moved {app_name} to Trash.{restore_note}")
    return {
        "state": "completed",
        "result": {
            "outcome": "trashed",
            "restore_command": restore_command,
            "restore_source": restore_source,
        },
    }


def _execute_trash_batch(jobs: list[dict[str, Any]], *, base_dir: str = BASE_DIR) -> dict[str, dict[str, Any]]:
    """Execute all pending trash jobs as a single batch with one summary notification."""
    import maintenance_core as core

    if not jobs:
        return {}
    if len(jobs) == 1 and not hasattr(core, "batch_delete_apps"):
        return {str(jobs[0]["id"]): _execute_trash_job(jobs[0], base_dir=base_dir)}

    config = load_config(base_dir)
    app_paths = [os.path.abspath(os.path.expanduser(str(job.get("app_path") or ""))) for job in jobs]
    try:
        results = core.batch_delete_apps(app_paths, config, base_dir=base_dir)
    except Exception as error:
        core.log(f"Batch Trash action failed for {len(jobs)} app(s): {error}")
        core.notify_user(
            "Idle Maintenance",
            f"Could not process batch Trash for {len(jobs)} app(s). See IdleMaintenance.log.",
        )
        return {
            str(job["id"]): {
                "state": "failed",
                "error": str(error),
                "result": {"outcome": "exception"},
            }
            for job in jobs
        }

    outcomes_by_id: dict[str, dict[str, Any]] = {}
    trashed_names: list[str] = []
    trashed_restore_cmd = ""
    missing_names: list[str] = []
    failed_names: list[str] = []

    for job, res in zip(jobs, results):
        job_id = str(job["id"])
        app_name = os.path.basename(str(res.get("app_path") or job.get("app_path") or "")) or "application"
        action = str(res.get("action") or "")
        if res.get("ok"):
            if action == "missing-app":
                missing_names.append(app_name)
                outcomes_by_id[job_id] = {
                    "state": "completed",
                    "result": {"outcome": "missing-app"},
                }
            else:
                trashed_names.append(app_name)
                trashed_restore_cmd = str(res.get("restore_command") or "")
                outcomes_by_id[job_id] = {
                    "state": "completed",
                    "result": {
                        "outcome": action or "trashed",
                        "trash_path": str(res.get("trash_path") or ""),
                        "restore_command": trashed_restore_cmd,
                        "restore_source": res.get("restore_source") or {},
                    },
                }
        else:
            failed_names.append(app_name)
            outcomes_by_id[job_id] = {
                "state": "failed",
                "error": str(res.get("error") or "destructive action was refused or failed"),
                "result": {
                    "outcome": action or "delete-failed",
                    "restore_source": res.get("restore_source") or {},
                },
            }

    parts: list[str] = []
    if len(trashed_names) == 1 and not failed_names and not missing_names:
        restore_note = f" Restore with: {trashed_restore_cmd}" if trashed_restore_cmd else ""
        parts.append(f"Moved {trashed_names[0]} to Trash.{restore_note}")
    elif trashed_names:
        shown = ", ".join(trashed_names[:4])
        extra = f" (+{len(trashed_names) - 4} more)" if len(trashed_names) > 4 else ""
        parts.append(f"Moved {len(trashed_names)} app(s) to Trash: {shown}{extra}.")
    if missing_names:
        parts.append(f"Skipped {len(missing_names)} already-removed app(s).")
    if failed_names:
        shown = ", ".join(failed_names[:3])
        parts.append(f"Could not trash {len(failed_names)} app(s): {shown}. See IdleMaintenance.log.")
    if parts:
        core.notify_user("Idle Maintenance", " ".join(parts))

    return outcomes_by_id


def run_worker(
    *,
    state_path: str = STATE_PATH,
    state_lock_path: str | None = None,
    worker_lock_path: str = WORKER_LOCK_PATH,
    base_dir: str = BASE_DIR,
    execute: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    now_fn: Callable[[], float] = time.time,
    retries: int = 20,
    retry_delay: float = 0.05,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> int:
    """Run pending destructive actions strictly one at a time under a singleton lock."""
    os.makedirs(os.path.dirname(worker_lock_path), exist_ok=True)
    with open(worker_lock_path, "a+", encoding="utf-8") as worker_lock:
        acquired = _acquire_worker_lock(
            worker_lock.fileno(),
            has_pending_jobs=lambda: _has_pending_jobs(state_path, state_lock_path),
            retries=retries,
            retry_delay=retry_delay,
            sleep_fn=sleep_fn,
        )
        if not acquired:
            return 0
        worker_lock.seek(0)
        worker_lock.truncate()
        worker_lock.write(str(os.getpid()))
        worker_lock.flush()

        _fail_interrupted_running(
            state_path=state_path,
            lock_path=state_lock_path,
            now=float(now_fn()),
        )
        if execute is not None:
            while True:
                claimed = _claim_next_job(
                    state_path=state_path,
                    lock_path=state_lock_path,
                    now=float(now_fn()),
                    worker_lock_fileno=worker_lock.fileno(),
                )
                if claimed is None:
                    break
                try:
                    outcome = execute(claimed)
                except Exception as error:
                    outcome = {"state": "failed", "error": str(error), "result": {"outcome": "exception"}}
                if not isinstance(outcome, dict):
                    outcome = {"state": "failed", "error": "worker returned an invalid result", "result": {}}
                _finish_job(
                    str(claimed["id"]),
                    outcome,
                    state_path=state_path,
                    lock_path=state_lock_path,
                    now=float(now_fn()),
                )
        else:
            while True:
                batch = _claim_pending_batch(
                    state_path=state_path,
                    lock_path=state_lock_path,
                    now=float(now_fn()),
                    worker_lock_fileno=worker_lock.fileno(),
                )
                if not batch:
                    break
                try:
                    outcomes_by_id = _execute_trash_batch(batch, base_dir=base_dir)
                except Exception as error:
                    outcomes_by_id = {
                        str(job["id"]): {
                            "state": "failed",
                            "error": str(error),
                            "result": {"outcome": "exception"},
                        }
                        for job in batch
                    }
                finished_at = float(now_fn())
                for job in batch:
                    job_id = str(job["id"])
                    outcome = outcomes_by_id.get(job_id)
                    if not isinstance(outcome, dict):
                        outcome = {"state": "failed", "error": "worker returned an invalid result", "result": {}}
                    _finish_job(
                        job_id,
                        outcome,
                        state_path=state_path,
                        lock_path=state_lock_path,
                        now=finished_at,
                    )
        try:
            fcntl.flock(worker_lock.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
    return 0


def launch_worker(
    *,
    base_dir: str = BASE_DIR,
    popen: Callable[..., subprocess.Popen[Any]] = subprocess.Popen,
) -> bool:
    """Detach a worker so queued work outlives the review process."""
    script = os.path.join(base_dir, "app_actions.py")
    if not os.path.exists(script):
        return False
    try:
        popen(
            [sys.executable or "/usr/bin/python3", script, "--worker"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def app_action_status(
    *,
    state_path: str = STATE_PATH,
    lock_path: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    current = time.time() if now is None else float(now)
    with _locked_state(state_path, lock_path=lock_path, now=current) as state:
        jobs = [dict(job) for job in state["jobs"] if isinstance(job, dict)]
    completed = [job for job in jobs if job.get("state") == "completed"]
    completed.sort(key=lambda job: float(job.get("finished_at") or 0), reverse=True)
    failed = [job for job in jobs if job.get("state") == "failed"]
    failed.sort(key=lambda job: float(job.get("finished_at") or 0), reverse=True)
    return {
        "queued": sum(1 for job in jobs if job.get("state") == "pending"),
        "running": sum(1 for job in jobs if job.get("state") == "running"),
        "failed": len(failed),
        "most_recent_completion": completed[0] if completed else None,
        "most_recent_failure": failed[0] if failed else None,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", action="store_true", help="Process pending app actions and exit.")
    parser.add_argument("--status-json", action="store_true", help="Print app-action status as JSON.")
    args = parser.parse_args(argv)
    if args.worker:
        return run_worker()
    if args.status_json:
        print(json.dumps(app_action_status(), indent=2, sort_keys=True))
        return 0
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
