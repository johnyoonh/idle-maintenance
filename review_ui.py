"""Persistent review-window overlay for app and process maintenance approvals."""
from __future__ import annotations

import inspect
import os
import subprocess
import threading
import time
from typing import Any

from idle_config import keep_entry_is_active
from process_review import next_process_keep_delay_days, process_keep_is_active, record_process_keep
from prompt_session import ask_batch_app_review, ask_review, close_review_session


def _cpu_samples(proc: dict[str, Any]) -> list[float]:
    values = proc.get("cpu_samples")
    if not isinstance(values, list) or not values:
        values = [proc.get("cpu", 0)]
    parsed: list[float] = []
    for value in values:
        try:
            parsed.append(float(value))
        except (TypeError, ValueError):
            continue
    return parsed or [0.0]


def process_headline(proc: dict[str, Any]) -> str:
    """Describe the actual review trigger instead of treating CPU as universal."""
    samples = _cpu_samples(proc)
    rates = proc.get("io_samples")
    if isinstance(rates, list) and rates:
        totals = []
        for rate in rates:
            if not isinstance(rate, dict):
                continue
            try:
                totals.append(float(rate.get("total_mib_s", 0) or 0))
            except (TypeError, ValueError):
                continue
        if totals and max(totals) > 0:
            return (
                f"I/O trigger: peak {max(totals):.1f} MiB/s"
                f" • CPU sample {samples[-1]:.1f}%"
            )

    triage = proc.get("resource_triage")
    triage_reason = str(triage.get("reason", "")) if isinstance(triage, dict) else ""
    reason = str(proc.get("reason", ""))
    if "recur" in triage_reason.lower():
        return f"Recurrence trigger • CPU samples: {', '.join(f'{value:.1f}%' for value in samples)}"
    if "cpu" in reason.lower() or max(samples) > 0:
        return "CPU samples: " + ", ".join(f"{value:.1f}%" for value in samples)
    return "Resource-policy trigger • CPU sample 0.0%"


def _process_detail(pr: Any, proc: dict[str, Any], *, still_running: bool | None = None) -> str:
    cpu = ", ".join(f"{x:.1f}%" for x in _cpu_samples(proc))
    mem_mib = float(proc.get("memory_mib") or 0.0)
    mem_suffix = f" • Mem {mem_mib:.0f} MiB" if mem_mib > 0 else ""
    detail = (
        f"PID {proc['pid']} • CPU samples: {cpu}{mem_suffix} • Elapsed {proc.get('etime', '?')}\n"
        f"Reason: {proc.get('reason', 'Matched resource policy')}"
    )
    rates = proc.get("io_samples", [])
    if rates:
        detail += "\nI/O: " + ", ".join(
            f"{x['total_mib_s']:.1f} MiB/s ({x['write_mib_s']:.1f} write)" for x in rates
        )
        detail += f"\n{pr.ATTRIBUTION_NOTE}"
    context = pr._known_context(proc)
    if context:
        detail += "\n" + "\n".join(context)
    resource_triage = proc.get("resource_triage")
    if isinstance(resource_triage, dict):
        detail += f"\nTriage: {resource_triage.get('decision', 'review')} — {resource_triage.get('reason', '')}"
    if still_running is False:
        detail += "\nStatus: Process is no longer running (Stop unavailable)."
    return detail


def prompt_process(
    core: Any,
    pr: Any,
    proc: dict[str, Any],
    snooze_hours: float = 24,
    keep_days: float = 1,
    *,
    config: dict[str, Any] | None = None,
    pending: int = 0,
) -> str:
    if hasattr(pr, "effective_process_action_policy"):
        policy, still_running = pr.effective_process_action_policy(proc)
    else:
        policy, still_running = pr.process_action_policy(proc), True
    payload = {
        "name": pr._display(proc),
        "path": proc.get("command") or proc.get("comm", ""),
        "closeOnUnfocus": False,
        "mode": "process",
        "detail": _process_detail(pr, proc, still_running=still_running),
        "snoozeHours": snooze_hours,
        "keepDays": keep_days,
        "policy": policy,
        "copyText": pr.investigation_prompt(core, proc, config),
        "pending": max(0, int(pending)),
        "headline": process_headline(proc),
    }
    value = ask_review(core.BASE_DIR, payload)
    allowed = {"INVESTIGATE", "KEEP", "SNOOZE", "QUIT"}
    if policy == "graceful-quit":
        allowed.add("GRACEFUL_QUIT")
    return value if value in allowed else "QUIT"


def _pending_app_reviews(core: Any) -> int:
    """Read the active maintenance app-loop state without changing core semantics."""
    frame = inspect.currentframe()
    try:
        frame = frame.f_back if frame else None
        while frame is not None:
            local = frame.f_locals
            if {
                "current_queue",
                "processed",
                "max_prompts",
                "app_snooze_hours",
            }.issubset(local):
                queue = local.get("current_queue")
                if not isinstance(queue, list):
                    return 0
                remaining_budget = max(0, int(local.get("max_prompts", 0)) - int(local.get("processed", 0)))
                snooze = float(local.get("app_snooze_hours", 0))
                eligible = sum(
                    1
                    for item in queue
                    if isinstance(item, dict) and not core.queue_item_is_snoozed(item, snooze)
                )
                return min(remaining_budget, eligible)
            frame = frame.f_back
    finally:
        del frame
    return 0


def _planned_app_reviews(
    core: Any,
    config: dict[str, Any],
    process_pending: int,
    prompt_budget: int | None,
    stale_output: list[str] | None = None,
) -> int:
    """Count app approvals expected after the process stage within this run's budget."""
    if prompt_budget is None:
        return 0
    remaining_budget = max(0, int(prompt_budget) - max(0, int(process_pending)))
    app_limit = min(
        max(0, int(config.get("max_prompts", core.DEFAULT_MAX_PROMPTS))),
        remaining_budget,
    )
    if app_limit <= 0:
        return 0

    if stale_output is None:
        auditor_path = os.path.join(core.BASE_DIR, "app_auditor.py")
        try:
            result = subprocess.run(
                ["/usr/bin/python3", auditor_path],
                text=True,
                capture_output=True,
                check=False,
                timeout=7,
            )
            stale_output = result.stdout.splitlines() if result.returncode == 0 else []
        except (OSError, subprocess.SubprocessError):
            return 0

    stale_apps = []
    for line in stale_output:
        line = line.strip()
        if not line:
            continue
        stale_apps.append(line.split("|", 1)[0] if "|" in line else line)

    queue = core.load_json(core.QUEUE_PATH)
    if not isinstance(queue, list):
        queue = []
    whitelist = core.load_custom_whitelist(core.WHITELIST_PATH)
    queue = [item for item in queue if isinstance(item, dict) and item.get("path") in stale_apps]
    existing = {item.get("path") for item in queue}
    for app in stale_apps:
        if app not in existing and not keep_entry_is_active(config, whitelist.get(app)):
            queue.append({"path": app, "last_prompted": 0})
    queue.sort(key=lambda item: item.get("last_prompted", 0))

    snooze = max(0.0, float(config.get("app_snooze_hours", 720)))
    eligible = sum(1 for item in queue if not core.queue_item_is_snoozed(item, snooze))
    return min(app_limit, eligible)


def prompt_app(
    core: Any,
    app_path: str,
    close_on_unfocus: bool = False,
    detail: str = "",
    snooze_hours: float = 720,
    keep_days: float = 60,
) -> str:
    payload = {
        "name": os.path.basename(app_path),
        "path": app_path,
        "closeOnUnfocus": bool(close_on_unfocus),
        "mode": "app",
        "detail": detail,
        "snoozeHours": snooze_hours,
        "keepDays": keep_days,
        "policy": "review-only",
        "copyText": "",
        "pending": _pending_app_reviews(core),
        "headline": "",
    }
    value = ask_review(core.BASE_DIR, payload)
    return value if value in {"SNOOZE", "KEEP", "DELETE", "TRY", "QUIT"} else "QUIT"


def prompt_app_batch(
    core: Any,
    items: list[dict[str, Any]],
    *,
    snooze_hours: float = 720,
    title: str | None = None,
) -> dict[str, Any]:
    """Show all eligible stale apps in a single fast selection window."""
    if not items:
        return {"cancelled": False, "decisions": {}}
    payload = {
        "title": title or f"Review stale applications ({len(items)})",
        "snoozeHours": snooze_hours,
        "items": items,
    }
    response = ask_batch_app_review(core.BASE_DIR, payload)
    cancelled = bool(response.get("cancelled", False))
    raw_decisions = response.get("decisions") if isinstance(response.get("decisions"), dict) else {}
    allowed = {"KEEP", "SNOOZE", "DELETE"}
    decisions = {
        str(path): str(action).upper()
        for path, action in raw_decisions.items()
        if str(action).upper() in allowed
    }
    return {"cancelled": cancelled, "decisions": {} if cancelled else decisions}


def run_process_audit(
    core: Any,
    pr: Any,
    config: dict[str, Any],
    prompt_budget: int | None = None,
    planned_app_output: list[str] | None = None,
    idle_gate_check: Any | None = None,
    deferred_out: list[str] | None = None,
) -> tuple[bool, int]:
    """Process audit with an exact pending count for the complete current run."""
    limit = int(config.get("process_max_prompts", core.DEFAULT_MAX_PROMPTS))
    if prompt_budget is not None:
        limit = min(limit, max(0, int(prompt_budget)))
    if limit <= 0:
        return True, 0

    candidates = []
    for proc in pr.get_candidate_processes(config):
        resource_triage = pr.triage_process(proc, pr.known_process_guidance(proc), config)
        if resource_triage["decision"] == "suppress":
            continue
        reviewed = dict(proc)
        reviewed["resource_triage"] = resource_triage
        candidates.append(reviewed)

    by_key = {proc["process_key"]: proc for proc in candidates}
    queue = core.load_json(core.PROCESS_QUEUE_PATH)
    queue = queue if isinstance(queue, list) else []
    whitelist = core.load_custom_whitelist(core.PROCESS_WHITELIST_PATH)

    migrated = []
    for item in queue:
        key = item.get("process_key")
        if not key and item.get("comm"):
            key = next((p["process_key"] for p in candidates if p.get("comm") == item["comm"]), None)
        if key in by_key:
            migrated.append({"process_key": key, "last_prompted": item.get("last_prompted", 0)})
    queue = migrated

    existing = {x["process_key"] for x in queue}
    for proc in candidates:
        key = proc["process_key"]
        kept = process_keep_is_active(config, whitelist, proc)
        if key not in existing and not kept:
            queue.append({"process_key": key, "last_prompted": 0})
    queue.sort(key=lambda x: x.get("last_prompted", 0))

    current = list(queue)
    done = 0
    snooze = max(0.0, float(config.get("process_snooze_hours", 24)))
    reviewable = [
        item
        for item in queue
        if by_key.get(item.get("process_key")) and not core.queue_item_is_snoozed(item, snooze)
    ]
    process_pending = min(limit, len(reviewable))
    app_pending = _planned_app_reviews(
        core,
        config,
        process_pending,
        prompt_budget,
        stale_output=planned_app_output,
    )
    run_pending = process_pending + app_pending
    background_actions: list[threading.Thread] = []

    for item in queue:
        if done >= limit:
            break
        proc = by_key.get(item["process_key"])
        if not proc or core.queue_item_is_snoozed(item, snooze):
            continue
        keep_days = next_process_keep_delay_days(config, whitelist, proc)
        remaining = max(1, run_pending - done)
        if idle_gate_check is not None:
            idle_ok, idle_reason = idle_gate_check()
            if not idle_ok:
                if deferred_out is not None:
                    deferred_out.append(str(idle_reason))
                close_review_session(core.BASE_DIR)
                for worker in background_actions:
                    worker.join(timeout=6.0)
                core.save_json(core.PROCESS_QUEUE_PATH, current)
                core.save_json(core.PROCESS_WHITELIST_PATH, whitelist)
                return False, done
        action = prompt_process(
            core,
            pr,
            proc,
            snooze,
            keep_days,
            config=config,
            pending=remaining,
        )
        if action == "QUIT":
            close_review_session(core.BASE_DIR)
            for worker in background_actions:
                worker.join(timeout=6.0)
            core.save_json(core.PROCESS_QUEUE_PATH, current)
            core.save_json(core.PROCESS_WHITELIST_PATH, whitelist)
            return False, done
        if remaining <= 1:
            close_review_session(core.BASE_DIR)
        if action == "KEEP":
            record_process_keep(whitelist, proc, core.record_keep)
            current = [x for x in current if x["process_key"] != item["process_key"]]
        else:
            if action == "GRACEFUL_QUIT" and remaining > 1:
                worker = threading.Thread(
                    target=pr.handle_process_action,
                    args=(core, dict(proc), action, config),
                    daemon=True,
                )
                worker.start()
                background_actions.append(worker)
            else:
                pr.handle_process_action(core, proc, action, config)
            for entry in current:
                if entry["process_key"] == item["process_key"]:
                    entry["last_prompted"] = int(time.time())
        done += 1

    for worker in background_actions:
        worker.join(timeout=6.0)
    core.save_json(core.PROCESS_QUEUE_PATH, current)
    core.save_json(core.PROCESS_WHITELIST_PATH, whitelist)
    return True, done


def install(core: Any, process_review_module: Any) -> None:
    """Overlay only review presentation/session behavior on the compatibility core."""
    pr = process_review_module
    default_prompt_user = lambda app_path, close_on_unfocus=False, detail="", snooze_hours=720, keep_days=60: prompt_app(
        core, app_path, close_on_unfocus, detail, snooze_hours, keep_days
    )
    core.prompt_user = default_prompt_user
    core._DEFAULT_PROMPT_USER = default_prompt_user
    core.prompt_app_batch = lambda items, snooze_hours=720, title=None: prompt_app_batch(
        core, items, snooze_hours=snooze_hours, title=title
    )
    core.prompt_process = lambda proc, snooze_hours=24, keep_days=1: prompt_process(
        core, pr, proc, snooze_hours, keep_days
    )
    core.run_process_audit = lambda config, prompt_budget=None, planned_app_output=None, idle_gate_check=None, deferred_out=None: run_process_audit(
        core,
        pr,
        config,
        prompt_budget,
        planned_app_output,
        idle_gate_check=idle_gate_check,
        deferred_out=deferred_out,
    )
    core._PERSISTENT_REVIEW_UI_INSTALLED = True
