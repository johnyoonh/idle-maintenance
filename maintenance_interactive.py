"""Compatibility entrypoint with resource-aware process review installed."""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import subprocess
import sys
import time
from typing import Any, Callable, Iterator

import activity_intelligence as _activity_intelligence
import app_actions as _app_actions
import app_leftovers
import idle_gate as _idle_gate
import maintenance_core as _core
import process_review as _process_review
import recommendations
from idle_config import keep_entry_is_active, load_config, next_keep_delay_days
from process_review import install as _install
from prompt_session import close_review_session
from review_ui import install as _install_review_ui
from shortcut_review import render_result, run_shortcut_review

EXIT_DEFERRED_NOT_IDLE = 75

_install(_core)
_install_review_ui(_core, _process_review)
_activity_intelligence.install_codex_event_hook(_core)
for _name, _value in vars(_core).items():
    if not _name.startswith("__"):
        globals()[_name] = _value


@contextlib.contextmanager
def _interactive_lock() -> Iterator[bool]:
    """Use the existing interactive lock without involving the detached worker lock."""
    os.makedirs(os.path.dirname(_core.LOCK_FILE), exist_ok=True)
    handle = open(_core.LOCK_FILE, "a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, BlockingIOError):
            yield False
            return
        yield True
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        handle.close()


def _persist_app_state(current_queue: list[dict[str, Any]], whitelist: dict[str, Any]) -> None:
    """Persist each review disposition before another prompt can be shown."""
    _core.save_json(_core.QUEUE_PATH, current_queue)
    _core.save_json(_core.WHITELIST_PATH, whitelist)


def _leftover_review_summary(app_path: str, config: dict[str, Any]) -> tuple[str, str]:
    """Return (short_summary, full_detail) for configured leftover quarantine."""
    if not app_leftovers.quarantine_enabled(config):
        return "", ""
    try:
        metadata = _core.app_metadata(app_path)
        leftovers = app_leftovers.discover_leftovers(app_path, metadata, config)
    except Exception as error:
        _core.log(f"Could not inspect app config leftovers for {app_path}: {error}")
        msg = "Config quarantine is enabled, but paths could not be inspected; no config will be moved."
        return "Leftovers: inspection failed", msg
    details = app_leftovers.describe_leftovers(leftovers)
    if not details:
        return "", "Config quarantine is enabled, but no eligible config paths were found."
    summary = app_leftovers.summarize_leftovers(leftovers)
    return summary, f"Config quarantine is enabled. {summary}\n{details}"


def _leftover_review_detail(app_path: str, config: dict[str, Any]) -> str:
    _, detail = _leftover_review_summary(app_path, config)
    return detail


def _remove_app(current_queue: list[dict[str, Any]], app_path: str) -> list[dict[str, Any]]:
    return [entry for entry in current_queue if entry.get("path") != app_path]


def _handle_app_action(
    action: str,
    item: dict[str, Any],
    current_queue: list[dict[str, Any]],
    whitelist: dict[str, Any],
    config: dict[str, Any],
    *,
    now_fn: Callable[[], float] = time.time,
    enqueue_fn: Callable[..., dict[str, Any]] | None = None,
    launch_fn: Callable[..., bool] | None = None,
    launch_worker_now: bool = True,
    open_runner: Callable[..., Any] = subprocess.run,
) -> tuple[list[dict[str, Any]], bool, int]:
    """Apply one app decision, persisting it before the caller advances."""
    app_path = str(item["path"])
    if action in {"KEEP", "WHITELIST"}:
        _core.record_keep(whitelist, app_path)
        current_queue = _remove_app(current_queue, app_path)
        _persist_app_state(current_queue, whitelist)
        return current_queue, True, 1

    if action == "DELETE":
        enqueue = enqueue_fn or _app_actions.enqueue_trash_action
        launch = launch_fn or _app_actions.launch_worker
        try:
            enqueue(app_path)
        except Exception as error:
            _core.log(f"Failed to queue Trash action for {app_path}: {error}")
            _core.notify_user(
                "Idle Maintenance",
                f"Could not queue {os.path.basename(app_path)} for Trash; the review remains open.",
            )
            return current_queue, False, 0

        current_queue = _remove_app(current_queue, app_path)
        _persist_app_state(current_queue, whitelist)
        if launch_worker_now and not launch(base_dir=_core.BASE_DIR):
            _core.log(
                f"Trash action for {app_path} is durable, but the background worker could not start; "
                "it will resume on a later maintenance run."
            )
            _core.notify_user(
                "Idle Maintenance",
                f"Queued {os.path.basename(app_path)} for Trash; background processing will resume later.",
            )
        return current_queue, True, 1

    if action == "TRY":
        # Compatibility only. Updated prompt.swift handles Open itself and emits no disposition.
        try:
            open_runner(["open", app_path], check=False)
        except (OSError, subprocess.SubprocessError):
            pass
        return current_queue, False, 0

    # SNOOZE/SKIP remain cheap interactive state changes.
    for entry in current_queue:
        if entry.get("path") == app_path:
            entry["last_prompted"] = int(now_fn())
    _persist_app_state(current_queue, whitelist)
    return current_queue, True, 1


def _apply_batch_app_decisions(
    decisions: dict[str, str],
    current_queue: list[dict[str, Any]],
    whitelist: dict[str, Any],
    *,
    now_fn: Callable[[], float] = time.time,
    enqueue_batch_fn: Callable[..., list[dict[str, Any]]] | None = None,
    launch_fn: Callable[..., bool] | None = None,
) -> tuple[list[dict[str, Any]], int, list[str]]:
    """Apply all KEEP/SNOOZE choices and enqueue DELETE choices as a single end-of-review batch."""
    now_ts = int(now_fn())
    pending_deletes: list[str] = []
    processed = 0

    for app_path, raw_action in decisions.items():
        action = str(raw_action or "").upper()
        if action in {"KEEP", "WHITELIST"}:
            _core.record_keep(whitelist, app_path)
            current_queue = _remove_app(current_queue, app_path)
            processed += 1
        elif action == "SNOOZE":
            for entry in current_queue:
                if entry.get("path") == app_path:
                    entry["last_prompted"] = now_ts
            processed += 1
        elif action == "DELETE":
            pending_deletes.append(app_path)

    if pending_deletes:
        enqueue_batch = enqueue_batch_fn or _app_actions.enqueue_trash_batch
        launch = launch_fn or _app_actions.launch_worker
        try:
            enqueue_batch(pending_deletes)
        except Exception as error:
            _core.log(f"Failed to queue batch Trash action for {len(pending_deletes)} app(s): {error}")
            _core.notify_user(
                "Idle Maintenance",
                f"Could not queue {len(pending_deletes)} app(s) for Trash. See IdleMaintenance.log.",
            )
            _persist_app_state(current_queue, whitelist)
            return current_queue, processed, []
        delete_set = set(pending_deletes)
        current_queue = [entry for entry in current_queue if entry.get("path") not in delete_set]
        processed += len(pending_deletes)
        _persist_app_state(current_queue, whitelist)
        if not launch(base_dir=_core.BASE_DIR):
            _core.log(
                f"Batch Trash for {len(pending_deletes)} app(s) is durable, but the background worker "
                "could not start; it will resume on a later maintenance run."
            )
            _core.notify_user(
                "Idle Maintenance",
                f"Queued {len(pending_deletes)} app(s) for Trash; background processing will resume later.",
            )
        return current_queue, processed, pending_deletes

    _persist_app_state(current_queue, whitelist)
    return current_queue, processed, []


def _short_app_summary(last_used_str: str, restore_source: dict[str, Any], allow_unknown: bool) -> str:
    value = (last_used_str or "Unknown").strip()
    if value == "Unknown":
        age_part = "Last used: unknown"
    else:
        date_text = value[:10]
        try:
            used_at = time.mktime(time.strptime(date_text, "%Y-%m-%d"))
            days_ago = max(0, int((time.time() - used_at) / 86400))
            age_part = f"Unused {days_ago}d ({date_text})"
        except ValueError:
            age_part = f"Last used: {value}"

    source = str(restore_source.get("source") or "unknown")
    if source == "unknown":
        restore_part = "Restore: unknown" if allow_unknown else "Restore: unknown (delete disabled)"
    else:
        restore_part = f"Restore: {restore_source.get('restore_command') or source}"
    return f"{age_part} • {restore_part}"


def _run_app_review(
    *,
    automatic: bool = False,
    idle_checker: Callable[[dict[str, Any]], tuple[bool, str, dict[str, Any]]] | None = None,
    deferred_out: list[str] | None = None,
) -> bool:
    """Run the app review stage while destructive work runs as a single batch at the end."""
    _core.ensure_interactive_qos()
    with _interactive_lock() as acquired:
        if not acquired:
            _core.log("Already running (interactive lock active). Exiting.")
            return False

        config = load_config(_core.BASE_DIR)
        # Resume previously queued work on every interactive launch. A singleton worker
        # lock keeps this safe even if a worker is already active.
        _app_actions.launch_worker(base_dir=_core.BASE_DIR)

        max_entries = int(config.get("max_entries_per_idle_return", config.get("max_prompts", _core.DEFAULT_MAX_PROMPTS)))
        max_entries = max(0, max_entries)

        def _check_still_idle() -> tuple[bool, str]:
            checker = idle_checker or (
                lambda cfg: _idle_gate.is_actually_idle(cfg, base_dir=_core.BASE_DIR)
            )
            eligible, reason, _state = checker(config)
            return eligible, reason

        # Complete bounded discovery before opening any review window.
        auditor_path = os.path.join(_core.BASE_DIR, "app_auditor.py")
        with _core.track_slowdown("maintenance_interactive", "app_auditor.py", threshold=3.0):
            try:
                result = subprocess.run(
                    ["/usr/bin/python3", auditor_path],
                    text=True,
                    capture_output=True,
                    check=False,
                    timeout=7,
                )
                stale_output = result.stdout.splitlines() if result.returncode == 0 else []
            except subprocess.TimeoutExpired as exc:
                _core.log_timeout("maintenance_interactive", "app_auditor.py", timeout=7.0, details=str(exc))
                stale_output = []
            except (OSError, subprocess.SubprocessError):
                stale_output = []

        active_action_paths = _app_actions.active_action_paths()
        stale_output = [
            line
            for line in stale_output
            if (line.split("|", 1)[0] if "|" in line else line) not in active_action_paths
        ]

        process_deferred: list[str] = []
        with _core.track_slowdown("maintenance_interactive", "run_process_audit", threshold=5.0):
            if automatic:
                process_ok, process_prompts = _core.run_process_audit(
                    config,
                    prompt_budget=max_entries,
                    planned_app_output=stale_output,
                    idle_gate_check=_check_still_idle,
                    deferred_out=process_deferred,
                )
            else:
                process_ok, process_prompts = _core.run_process_audit(
                    config,
                    prompt_budget=max_entries,
                    planned_app_output=stale_output,
                )
        if process_deferred:
            if deferred_out is not None:
                deferred_out.extend(process_deferred)
            _core.log(f"Deferring automatic review after process audit: {process_deferred[0]}")
            return False
        if not process_ok:
            # Closing the process review ends this stage cleanly without showing post-review shortcuts.
            return False
        remaining_prompts = max(0, max_entries - process_prompts)

        stale_apps: list[str] = []
        stale_dates: dict[str, str] = {}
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

        # A durable pending/running action is already a final decision for this audit.
        # Do not surface the same app again while that action is still active.
        stale_apps = [path for path in stale_apps if path not in active_action_paths]

        max_prompts = min(int(config.get("max_prompts", _core.DEFAULT_MAX_PROMPTS)), remaining_prompts)
        close_on_unfocus = False
        app_snooze_hours = max(0.0, float(config.get("app_snooze_hours", 720)))
        stale_days_limit = int(config.get("stale_days_limit", 90))

        queue = _core.load_json(_core.QUEUE_PATH)
        if not isinstance(queue, list):
            queue = []
        whitelist = _core.load_custom_whitelist(_core.WHITELIST_PATH)

        queue = [item for item in queue if isinstance(item, dict) and item.get("path") in stale_apps]
        existing_paths = {item.get("path") for item in queue}
        for app in stale_apps:
            if app not in existing_paths and not keep_entry_is_active(config, whitelist.get(app)):
                queue.append({"path": app, "last_prompted": 0})

        queue.sort(key=lambda item: item.get("last_prompted", 0))
        current_queue = [dict(item) for item in queue]

        eligible_items: list[dict[str, Any]] = []
        for item in queue:
            if len(eligible_items) >= max_prompts:
                break
            if _core.queue_item_is_snoozed(item, app_snooze_hours):
                continue
            eligible_items.append(item)

        if not eligible_items:
            _persist_app_state(current_queue, whitelist)
            return True

        # Re-check actual idle state right before presenting the popup so a 1-2 minute
        # process audit never interrupts the user after they resumed working.
        if automatic:
            still_idle, idle_reason = _check_still_idle()
            if not still_idle:
                if deferred_out is not None:
                    deferred_out.append(idle_reason)
                _core.log(f"Deferring automatic app review right before popup: {idle_reason}")
                return False

        cleanup, _ = _core.app_cleanup_config(config)
        allow_unknown_restore = bool(cleanup.get("allow_unknown_restore_source", False))

        def _build_item_context(queue_item: dict[str, Any]) -> dict[str, Any]:
            app_path = str(queue_item["path"])
            last_used_raw = stale_dates.get(app_path, "Unknown")
            detail_text = _core.app_usage_detail(last_used_raw, stale_days_limit)
            restore_source = _core.get_restore_source(config, app_path)
            delete_enabled = True
            if restore_source.get("source") == "unknown" and not allow_unknown_restore:
                detail_text += " • Restore: unknown; delete disabled"
                delete_enabled = False
            elif restore_source.get("source") == "unknown":
                detail_text += " • Restore: unknown"
            else:
                detail_text += f" • Restore: {restore_source.get('restore_command', restore_source.get('source'))}"
            leftover_summary, leftover_detail = _leftover_review_summary(app_path, config)
            if leftover_detail:
                detail_text += "\n" + leftover_detail
            if queue_item.get("last_prompted", 0) > 0:
                detail_text += (
                    " (Last prompted/tried: "
                    + time.strftime("%Y-%m-%d", time.localtime(queue_item["last_prompted"]))
                    + ")"
                )
            keep_days = next_keep_delay_days(config, whitelist.get(app_path))
            return {
                "name": os.path.basename(app_path),
                "path": app_path,
                "detail": detail_text,
                "shortDetail": _short_app_summary(last_used_raw, restore_source, allow_unknown_restore),
                "keepDays": keep_days,
                "snoozeHours": app_snooze_hours,
                "deleteEnabled": delete_enabled,
                "requiresAdmin": _core.app_requires_admin_trash(app_path),
                "leftoverSummary": leftover_summary,
            }

        prepared_contexts = {str(item["path"]): _build_item_context(item) for item in eligible_items}

        use_batch_ui = (
            hasattr(_core, "prompt_app_batch")
            and _core.prompt_user is getattr(_core, "_DEFAULT_PROMPT_USER", None)
        )
        if use_batch_ui:
            batch_payload_items = [prepared_contexts[str(item["path"])] for item in eligible_items]
            try:
                with _core.track_slowdown(
                    "maintenance_interactive",
                    f"prompt_app_batch:{len(batch_payload_items)}",
                    threshold=30.0,
                ) as ctx:
                    batch_result = _core.prompt_app_batch(
                        batch_payload_items,
                        snooze_hours=app_snooze_hours,
                    )
                    ctx["details"] = (
                        "cancelled"
                        if batch_result.get("cancelled")
                        else f"decisions={len(batch_result.get('decisions') or {})}"
                    )
                if batch_result.get("cancelled"):
                    _persist_app_state(current_queue, whitelist)
                    return False
                decisions = batch_result.get("decisions") or {}
                current_queue, _processed, _queued_deletes = _apply_batch_app_decisions(
                    decisions,
                    current_queue,
                    whitelist,
                )
                return True
            except Exception as error:
                _core.log(f"Batch app review UI failed, falling back to single-item prompts: {error}")

        processed = 0
        queued_deletes = 0
        for item in eligible_items:
            if processed >= max_prompts:
                break

            app_done = False
            while not app_done and processed < max_prompts:
                app_path = str(item["path"])
                item_ctx = prepared_contexts[app_path]
                app_name = item_ctx["name"]
                with _core.track_slowdown("maintenance_interactive", f"prompt_user:{app_name}", threshold=15.0) as ctx:
                    action = _core.prompt_user(
                        app_path,
                        close_on_unfocus,
                        item_ctx["detail"],
                        snooze_hours=app_snooze_hours,
                        keep_days=item_ctx["keepDays"],
                    )
                    ctx["details"] = f"action={action}"

                if action == "QUIT":
                    _persist_app_state(current_queue, whitelist)
                    if queued_deletes > 0:
                        _app_actions.launch_worker(base_dir=_core.BASE_DIR)
                    return False

                current_queue, app_done, delta = _handle_app_action(
                    action,
                    item,
                    current_queue,
                    whitelist,
                    config,
                    launch_worker_now=False,
                )
                if action == "DELETE" and app_done:
                    queued_deletes += 1
                processed += delta

        _persist_app_state(current_queue, whitelist)
        if queued_deletes > 0:
            _app_actions.launch_worker(base_dir=_core.BASE_DIR)
    return True


RESULT_FILE_ENV = "IDLE_MAINTENANCE_RESULT_FILE"


def _write_result_file(result: dict[str, Any]) -> None:
    """Persist structured maintenance summary for the calling return watcher."""
    path = os.environ.get(RESULT_FILE_ENV, "").strip()
    if not path:
        return
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        fd = os.open(path, flags, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(result, handle, sort_keys=True)
                handle.write("\n")
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
    except OSError:
        pass


def _finish_shortcut_review() -> dict[str, Any] | None:
    if len(sys.argv) > 1 and sys.argv[1] == "--process-audit":
        return None
    if os.environ.get("IDLE_MAINTENANCE_SKIP_SHORTCUT_REVIEW") == "1":
        return None
    config = dict(load_config(_core.BASE_DIR))
    if not config.get("show_shortcuts_on_finish", True):
        return None
    config.setdefault("shortcut_skip_idle_wait", True)
    with _core.track_slowdown("maintenance_interactive", "shortcut_review", threshold=5.0):
        result = run_shortcut_review(config, automatic=True)
    if not result.get("ok") or result.get("skipped"):
        print(render_result(result), file=sys.stderr)
    return result


def _start_activity_intelligence() -> None:
    """Process accumulated activity evidence without blocking the interactive handoff."""
    config = load_config(_core.BASE_DIR)
    with _core.track_slowdown("maintenance_interactive", "activity_intelligence_launch", threshold=3.0):
        if not _activity_intelligence.launch_cycle(config, base_dir=_core.BASE_DIR):
            _core.log("Activity intelligence cycle was not launched (disabled or unavailable).")


def main(argv: list[str] | None = None) -> Any:
    _core.ensure_interactive_qos()
    args = list(sys.argv[1:] if argv is None else argv)
    automatic = ("--automatic" in args) or (os.environ.get("IDLE_MAINTENANCE_AUTOMATIC") == "1")
    _should_review_shortcuts = False
    deferred_reasons: list[str] = []
    try:
        if args and args[0] == "--process-audit":
            _result = _core.main()
        else:
            if automatic:
                _should_review_shortcuts = _run_app_review(
                    automatic=True,
                    deferred_out=deferred_reasons,
                )
            else:
                _should_review_shortcuts = _run_app_review()
            _result = EXIT_DEFERRED_NOT_IDLE if deferred_reasons else None
    finally:
        close_review_session(_core.BASE_DIR)
    if deferred_reasons:
        return EXIT_DEFERRED_NOT_IDLE
    shortcut_result: dict[str, Any] | None = None
    if _should_review_shortcuts:
        shortcut_result = _finish_shortcut_review()
    shortcut_completed = bool(
        isinstance(shortcut_result, dict)
        and shortcut_result.get("ok")
        and not shortcut_result.get("skipped")
    )
    shortcut_provider = (
        shortcut_result.get("provider")
        if isinstance(shortcut_result, dict)
        else None
    )
    _write_result_file(
        {
            "shortcut_review_provider": shortcut_provider,
            "shortcut_review_completed": shortcut_completed,
            "suppress_return_windows": bool(shortcut_completed and shortcut_provider == "apple"),
        }
    )
    try:
        recommendations.sync_recommendations()
    except Exception:
        pass
    _start_activity_intelligence()
    return _result


if __name__ == "__main__":
    raise SystemExit(main())
