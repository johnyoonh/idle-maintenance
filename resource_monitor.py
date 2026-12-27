#!/usr/bin/env python3
"""Continuously detect sustained process I/O without claiming physical attribution."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from idle_config import APP_SUPPORT_DIR, atomic_write_json, load_config, sample_disk_activity
from idle_gate import evaluate_idle_gate, idle_window_contains, read_idle_seconds, read_idle_state
from maintenance_logger import log_slowdown, log_timeout, track_slowdown
import process_identity as identity
from process_triage import triage_process

MIB = 1024 * 1024
STATE_SCHEMA = 1
DEFAULT_STATE_PATH = Path(APP_SUPPORT_DIR) / "resource-monitor-state.json"
DEFAULT_HISTORY_PATH = Path(APP_SUPPORT_DIR) / "resource-monitor-history.jsonl"
DEFAULT_LOCK_PATH = Path(APP_SUPPORT_DIR) / "resource-monitor.lock"
DEFAULT_PROCESS_WHITELIST_PATH = Path(APP_SUPPORT_DIR) / "process_whitelist.json"
ATTRIBUTION_NOTE = (
    "I/O charged to this process during the sampled window; "
    "this is not definitive physical-disk attribution."
)


def now_epoch() -> float:
    return time.time()


def process_instance_id(proc: dict[str, Any]) -> str:
    start = proc.get("start_abstime")
    if start is None:
        start = proc.get("start_time", "unknown")
    payload = "\0".join(
        [
            str(proc.get("uid", "")),
            str(proc.get("pid", "")),
            str(start),
            str(proc.get("fingerprint") or identity.fingerprint(proc.get("command", ""))),
        ]
    )
    return hashlib.sha256(payload.encode("utf-8", "replace")).hexdigest()[:24]


def rolling_delta(previous: dict[str, Any], current: dict[str, Any], seconds: float) -> dict[str, Any] | None:
    """Return one monotonic process-I/O interval, rejecting reuse and counter resets."""
    if seconds <= 0 or not identity.same(previous, current):
        return None
    required = ("io_read_bytes", "io_write_bytes")
    if any(key not in previous or key not in current for key in required):
        return None
    read_bytes = int(current["io_read_bytes"]) - int(previous["io_read_bytes"])
    write_bytes = int(current["io_write_bytes"]) - int(previous["io_write_bytes"])
    if read_bytes < 0 or write_bytes < 0:
        return None
    total_bytes = read_bytes + write_bytes
    return {
        "read_bytes": read_bytes,
        "write_bytes": write_bytes,
        "total_bytes": total_bytes,
        "read_mib_s": read_bytes / MIB / seconds,
        "write_mib_s": write_bytes / MIB / seconds,
        "total_mib_s": total_bytes / MIB / seconds,
    }


def _default_state() -> dict[str, Any]:
    return {
        "schema_version": STATE_SCHEMA,
        "health": {},
        "incidents": [],
        "active": {},
        "notifications": {},
        "pending_prompts": [],
        "idle_armed": False,
        "return_armed": False,
        "return_pending": False,
        "last_return_flow_at": 0.0,
        "return_health": {},
    }


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _default_state()
    if not isinstance(value, dict) or value.get("schema_version") != STATE_SCHEMA:
        return _default_state()
    base = _default_state()
    base.update(value)
    # Sampling windows cannot survive a restart because the matching previous
    # process snapshot is intentionally runtime-only. Drop legacy persisted
    # windows so old state is compacted on the next write.
    base.pop("windows", None)
    for key, expected in (("incidents", list), ("active", dict), ("notifications", dict),
                          ("pending_prompts", list), ("health", dict), ("return_health", dict)):
        if not isinstance(base.get(key), expected):
            base[key] = expected()
    return base


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def append_history_record(path: Path, record: dict[str, Any]) -> None:
    """Append a history record in bounded O(1) time without reading or rewriting the file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, sort_keys=True, separators=(",", ":"))
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def compact_bounded_jsonl(path: Path, limit: int) -> None:
    """Compact history file to the newest bounded set atomically."""
    if not path.exists():
        return
    rows: list[str] = []
    try:
        rows = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except OSError:
        return
    bounded_limit = max(1, int(limit))
    if len(rows) <= bounded_limit:
        return
    compacted = rows[-bounded_limit:]
    _atomic_write_text(path, "\n".join(compacted) + "\n")


def append_bounded_jsonl(path: Path, record: dict[str, Any], limit: int) -> None:
    """Append a history record and compact retention."""
    append_history_record(path, record)
    compact_bounded_jsonl(path, limit)


def _known_process_guidance(proc: dict[str, Any]) -> dict[str, Any] | None:
    from process_review import known_process_guidance

    return known_process_guidance(proc)


def _frontmost_app_name() -> str:
    try:
        completed = subprocess.run(
            ["lsappinfo", "front"],
            text=True,
            capture_output=True,
            timeout=1.5,
            check=False,
        )
    except Exception:
        return ""
    if completed.returncode != 0 or not completed.stdout:
        return ""
    match = re.search(r'\"([^\"]+)\"', completed.stdout)
    if match:
        return match.group(1)
    try:
        asn = completed.stdout.strip()
        info = subprocess.run(
            ["lsappinfo", "info", "-only", "name", asn],
            text=True,
            capture_output=True,
            timeout=1.5,
            check=False,
        )
        name_match = re.search(r'\"LSDisplayName\"=\"([^\"]+)\"', info.stdout)
        return name_match.group(1) if name_match else ""
    except Exception:
        return ""


class ResourceMonitor:
    """State machine for aggregate-gated, sustained per-process I/O incidents."""

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        *,
        state_path: Path = DEFAULT_STATE_PATH,
        history_path: Path = DEFAULT_HISTORY_PATH,
        now_fn: Callable[[], float] = now_epoch,
        notify_fn: Callable[[str, str], None] | None = None,
        prompt_fn: Callable[[dict[str, Any], dict[str, Any]], str] | None = None,
        identity_reader: Callable[[int], dict[str, Any] | None] = identity.read,
        return_fn: Callable[[], Any] | None = None,
        idle_provider: Callable[[], float | None] = read_idle_seconds,
        idle_state_provider: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.config = config or load_config(os.path.dirname(__file__))
        self.state_path = Path(state_path)
        self.history_path = Path(history_path)
        configured_whitelist = self.config.get("process_whitelist_path")
        self.process_whitelist_path = Path(
            os.path.expanduser(str(configured_whitelist))
            if configured_whitelist
            else self.state_path.parent / DEFAULT_PROCESS_WHITELIST_PATH.name
        )
        self.now_fn = now_fn
        self.notify_fn = notify_fn or self._notify_default
        self.prompt_fn = prompt_fn or self._prompt_default
        self.identity_reader = identity_reader
        self.return_fn = return_fn or self._return_default
        self.idle_provider = idle_provider
        self.idle_state_provider = idle_state_provider
        self._last_idle_state: dict[str, Any] | None = None
        self.state = _read_json(self.state_path)
        self._windows: dict[str, list[dict[str, Any]]] = {}
        self._history_dirty = True
        health = self.state.get("health") if isinstance(self.state.get("health"), dict) else {}
        self._last_persist_at = float(
            health.get("last_persisted_at") or health.get("last_sample_at") or 0
        )

    @property
    def interval_seconds(self) -> float:
        return max(1.0, float(self.config.get("resource_monitor_interval_seconds", 10)))

    @property
    def state_flush_seconds(self) -> float:
        return max(
            self.interval_seconds,
            float(self.config.get("resource_monitor_state_flush_seconds", 300)),
        )

    @property
    def idle_poll_seconds(self) -> float:
        return max(
            self.interval_seconds,
            float(self.config.get("resource_monitor_idle_poll_seconds", 30)),
        )

    def _notify_default(self, title: str, message: str) -> None:
        from maintenance_core import notify_user

        notify_user(title, message, click_path=self.history_path)

    def _load_process_whitelist(self) -> dict[str, Any]:
        from maintenance_core import load_custom_whitelist

        return load_custom_whitelist(str(self.process_whitelist_path))

    def _save_process_whitelist(self, whitelist: dict[str, Any]) -> None:
        if not atomic_write_json(self.process_whitelist_path, whitelist):
            raise OSError(f"failed to save process whitelist: {self.process_whitelist_path}")

    def _prompt_default(self, proc: dict[str, Any], incident: dict[str, Any]) -> str:
        import maintenance_interactive as core
        from activity_intelligence import (
            DB_PATH as INTELLIGENCE_DB_PATH,
            investigation_suggestion,
            status as intelligence_status,
        )
        from process_review import (
            handle_process_action,
            next_process_keep_delay_days,
            prompt_process,
            record_process_keep,
        )

        review_proc = dict(proc)
        review_proc["incident_id"] = str(incident.get("id") or "")
        known_process = incident.get("known_process")
        if isinstance(known_process, dict):
            review_proc["recurrence_group"] = str(
                known_process.get("recurrence_group") or ""
            )
        review_proc["resource_triage"] = incident.get("triage")
        triage_reason = (incident.get("triage") or {}).get("reason")
        review_proc["reason"] = (
            f"{triage_reason + ' ' if triage_reason else ''}Sustained I/O incident: "
            f"peak {float(incident.get('peak_total_mib_s', 0)):.1f} MiB/s total, "
            f"{float(incident.get('peak_write_mib_s', 0)):.1f} MiB/s writes; {ATTRIBUTION_NOTE}"
        )
        prior = investigation_suggestion(
            process_key=str(incident.get("process_key") or ""),
            recurrence_group=str(
                known_process.get("recurrence_group") or ""
            ) if isinstance(known_process, dict) else "",
            db_path=Path(
                os.path.expanduser(
                    str(self.config.get("activity_intelligence_db_path", INTELLIGENCE_DB_PATH))
                )
            ),
        )
        if prior:
            review_proc["reason"] += " " + prior
        try:
            intelligence = intelligence_status(
                Path(os.path.expanduser(str(self.config.get("activity_intelligence_db_path", INTELLIGENCE_DB_PATH))))
            )
            latest = intelligence.get("latest") if isinstance(intelligence, dict) else None
            event_id = f"idle-maintenance:{incident.get('id')}"
            if isinstance(latest, dict) and event_id in latest.get("event_ids", []):
                remedy = " ".join(str(latest.get("response") or "").split())
                if remedy:
                    review_proc["reason"] += f" Smart pattern suggestion: {remedy[:800]}"
        except Exception:
            pass
        review_proc["io_samples"] = [
            {
                "total_mib_s": float(incident.get("peak_total_mib_s", 0)),
                "write_mib_s": float(incident.get("peak_write_mib_s", 0)),
            }
        ]
        whitelist = self._load_process_whitelist()
        keep_days = next_process_keep_delay_days(self.config, whitelist, review_proc)
        action = prompt_process(
            core,
            review_proc,
            float(self.config.get("process_snooze_hours", 24)),
            keep_days,
        )
        if action == "KEEP":
            record_process_keep(whitelist, review_proc, core.record_keep)
            self._save_process_whitelist(whitelist)
        else:
            handle_process_action(core, review_proc, action, self.config)
        return action

    def _return_default(self) -> Any:
        from idle_watcher import trigger_maintenance

        return trigger_maintenance()

    def _persist(self, *, force: bool = False, now: float | None = None) -> bool:
        persisted_at = self.now_fn() if now is None else float(now)
        elapsed = persisted_at - self._last_persist_at
        if self._last_persist_at and not force and 0 <= elapsed < self.state_flush_seconds:
            return False
        health = self.state.setdefault("health", {})
        health["last_persisted_at"] = persisted_at
        if not atomic_write_json(self.state_path, self.state):
            raise OSError(f"failed to atomically write {self.state_path}")
        self._last_persist_at = persisted_at
        return True

    def _event_signature(self) -> tuple[Any, ...]:
        incidents = tuple(
            (
                item.get("id"),
                item.get("status"),
                item.get("prompt_status"),
                item.get("ended_at"),
            )
            for item in self.state.get("incidents", [])
            if isinstance(item, dict)
        )
        prompt_health = self.state.get("prompt_health")
        prompt_error = prompt_health.get("last_error") if isinstance(prompt_health, dict) else None
        return_health = self.state.get("return_health")
        return_error = return_health.get("last_error") if isinstance(return_health, dict) else None
        return (
            tuple(sorted(self.state.get("active", {}).items())),
            tuple(self.state.get("pending_prompts", [])),
            bool(self.state.get("idle_armed")),
            bool(self.state.get("return_armed")),
            bool(self.state.get("return_pending")),
            float(self.state.get("last_return_flow_at") or 0),
            incidents,
            prompt_error,
            return_error,
        )

    def _history(self, event: str, incident: dict[str, Any], **fields: Any) -> None:
        record = {
            "schema_version": STATE_SCHEMA,
            "event": event,
            "timestamp": self.now_fn(),
            "incident_id": incident["id"],
            "process_identity": incident["process_identity"],
            "pid": incident.get("pid"),
            "process": incident.get("process"),
            **fields,
        }
        append_history_record(self.history_path, record)
        self._history_dirty = True

    def _incident_by_id(self, incident_id: str) -> dict[str, Any] | None:
        return next((item for item in self.state["incidents"] if item.get("id") == incident_id), None)

    def _prune(self, now: float) -> None:
        incident_limit = max(1, int(self.config.get("resource_monitor_incident_limit", 50)))
        self.state["incidents"] = sorted(
            [item for item in self.state["incidents"] if isinstance(item, dict)],
            key=lambda item: float(item.get("last_seen_at", item.get("started_at", 0)) or 0),
        )[-incident_limit:]
        valid_ids = {item.get("id") for item in self.state["incidents"]}
        active_ids = {
            item.get("id")
            for item in self.state["incidents"]
            if item.get("status", "active") == "active"
        }
        self.state["active"] = {
            key: value for key, value in self.state["active"].items() if value in valid_ids
        }
        self.state["pending_prompts"] = [
            value for value in self.state["pending_prompts"] if value in active_ids
        ][-incident_limit:]
        cooldown = max(
            float(self.config.get("resource_monitor_notification_cooldown_seconds", 6 * 3600)),
            float(self.config.get("resource_monitor_known_notification_cooldown_seconds", 24 * 3600)),
        )
        notifications = sorted(
            ((key, float(value)) for key, value in self.state["notifications"].items()),
            key=lambda item: item[1],
        )
        self.state["notifications"] = {
            key: value for key, value in notifications[-100:] if now - value <= cooldown * 2
        }
        if self._history_dirty:
            compact_bounded_jsonl(
                self.history_path,
                int(self.config.get("resource_monitor_history_limit", 500)),
            )
            self._history_dirty = False

    def _qualified(self, interval: dict[str, Any]) -> bool:
        total_limit = float(self.config.get("process_high_io_total_mib_per_second", 30))
        write_limit = float(self.config.get("process_high_io_write_mib_per_second", 15))
        return interval["total_mib_s"] >= total_limit or interval["write_mib_s"] >= write_limit

    def _is_focus_suppressed(self) -> bool:
        raw = self.config.get("resource_monitor_suppress_fullscreen_or_call_apps")
        if not raw:
            return False
        targets = [str(item).strip().lower() for item in raw if str(item).strip()]
        if not targets:
            return False
        front = _frontmost_app_name().strip().lower()
        return bool(front and any(target in front for target in targets))

    def _open_incident(
        self,
        proc: dict[str, Any],
        instance: str,
        window: list[dict[str, Any]],
        system_rate: float,
        now: float,
    ) -> dict[str, Any]:
        process_key = proc.get("process_key") or identity.key(proc)
        guidance = _known_process_guidance(proc)
        recurrence_group = guidance.get("recurrence_group") if guidance else None

        def same_logical_process(item: dict[str, Any]) -> bool:
            if item.get("process_identity") == instance or item.get("process_key") == process_key:
                return True
            previous_guidance = item.get("known_process") if isinstance(item.get("known_process"), dict) else {}
            return bool(
                recurrence_group
                and previous_guidance.get("recurrence_group") == recurrence_group
            )

        recurrence_window = float(self.config.get("resource_monitor_recurrence_seconds", 30 * 60))
        recent_recoveries = [
            float(item.get("ended_at", 0) or 0)
            for item in self.state["incidents"]
            if same_logical_process(item)
            and item.get("ended_at")
            and 0 <= now - float(item.get("ended_at", 0) or 0) <= recurrence_window
        ]
        recurrence = bool(recent_recoveries)
        recurrence_count = len(recent_recoveries) + 1 if recurrence else 0
        peak_total = max(item["total_mib_s"] for item in window)
        peak_write = max(item["write_mib_s"] for item in window)
        from process_review import process_keep_is_active

        resource_triage = triage_process(
            proc,
            guidance,
            self.config,
            peak_total_mib_s=peak_total,
            peak_write_mib_s=peak_write,
            recurrence=recurrence,
            recurrence_count=recurrence_count if recurrence else None,
            window_count=len(window),
        )
        if process_keep_is_active(
            self.config,
            self._load_process_whitelist(),
            proc,
            now=now,
        ):
            resource_triage = dict(resource_triage)
            resource_triage.update(
                {
                    "decision": "suppress",
                    "classification": "process-kept",
                    "reason": "Process Leave window is still active.",
                }
            )
        suppressed = resource_triage["decision"] in {"suppress", "log-only"}
        incident_id = f"{int(now)}-{instance[:12]}"
        command = str(proc.get("command") or proc.get("comm") or "process")
        incident = {
            "id": incident_id,
            "process_identity": instance,
            "process_key": process_key,
            "process": os.path.basename(str(proc.get("comm") or command)) or "process",
            "pid": int(proc["pid"]),
            "started_at": now,
            "last_seen_at": now,
            "ended_at": None,
            "cool_samples": 0,
            "status": "active",
            "prompt_status": "suppressed" if suppressed else "queued",
            "recurrence": recurrence,
            "triage": resource_triage,
            "system_mib_s": round(system_rate, 3),
            "peak_total_mib_s": round(peak_total, 3),
            "peak_write_mib_s": round(peak_write, 3),
            "window_bytes": int(sum(item["total_bytes"] for item in window)),
            "attribution": ATTRIBUTION_NOTE,
            "process_snapshot": {
                key: proc.get(key)
                for key in (
                    "pid", "ppid", "uid", "comm", "command", "fingerprint",
                    "start_abstime", "start_time", "process_key", "etime", "elapsed_seconds",
                )
            },
        }
        if guidance:
            incident["known_process"] = guidance
        self.state["incidents"].append(incident)
        self.state["active"][instance] = incident_id
        if not suppressed:
            self.state["pending_prompts"].append(incident_id)
        self._history(
            "opened",
            incident,
            recurrence=recurrence,
            attribution=ATTRIBUTION_NOTE,
            known_role=guidance.get("role") if guidance else None,
            triage_decision=resource_triage["decision"],
            triage_classification=resource_triage["classification"],
        )

        if suppressed:
            self._history(
                "suppressed",
                incident,
                reason=resource_triage["reason"],
                recurrence_group=recurrence_group,
            )
            return incident

        self._notify_incident(incident, guidance, resource_triage, now)
        return incident

    def _notify_incident(
        self,
        incident: dict[str, Any],
        guidance: dict[str, Any] | None,
        resource_triage: dict[str, Any],
        now: float,
    ) -> None:
        recurrence_group = guidance.get("recurrence_group") if isinstance(guidance, dict) else None
        cooldown_key = (
            "resource_monitor_known_notification_cooldown_seconds"
            if guidance
            else "resource_monitor_notification_cooldown_seconds"
        )
        cooldown_default = 24 * 3600 if guidance else 6 * 3600
        cooldown = float(self.config.get(cooldown_key, cooldown_default))
        notification_key = f"group:{recurrence_group}" if recurrence_group else incident["process_identity"]
        last_value = self.state["notifications"].get(notification_key)
        last_notified = float(last_value) if last_value is not None else None
        if last_notified is None or now - last_notified >= cooldown:
            rate_detail = f"{incident['peak_total_mib_s']:.1f} MiB/s"
            if incident.get("peak_write_mib_s", 0) > 0:
                rate_detail += f" (write {incident['peak_write_mib_s']:.1f} MiB/s)"
            if guidance:
                title = "IM review"
                message = (
                    f"{incident['process']} ({guidance['role']}) sustained "
                    f"{rate_detail}. {resource_triage['reason']} "
                    f"Default: {guidance['default_action']}"
                )
            else:
                title = "IM incident"
                message = (
                    f"{incident['process']} sustained {rate_detail}. "
                    f"{ATTRIBUTION_NOTE}"
                )
            self.notify_fn(title, message)
            self.state["notifications"][notification_key] = now
            incident["notified_at"] = now

    def _maybe_escalate_suppressed_incident(
        self,
        incident: dict[str, Any],
        proc: dict[str, Any],
        now: float,
    ) -> None:
        if incident.get("prompt_status") != "suppressed":
            return
        prior_triage = incident.get("triage") if isinstance(incident.get("triage"), dict) else {}
        if prior_triage.get("classification") == "process-kept":
            return
        from process_review import process_keep_is_active

        if process_keep_is_active(
            self.config,
            self._load_process_whitelist(),
            proc,
            now=now,
        ):
            return

        guidance = incident.get("known_process") if isinstance(incident.get("known_process"), dict) else _known_process_guidance(proc)
        escalated = triage_process(
            proc,
            guidance,
            self.config,
            peak_total_mib_s=float(incident.get("peak_total_mib_s", 0) or 0),
            peak_write_mib_s=float(incident.get("peak_write_mib_s", 0) or 0),
            recurrence=False,
            window_count=max(2, int(self.config.get("resource_monitor_min_consecutive_windows", 2))),
        )
        duration = max(0.0, now - float(incident.get("started_at", now) or now))
        sustained_limit = max(
            0.0,
            float(self.config.get("resource_monitor_suppressed_escalation_seconds", 15 * 60)),
        )
        if escalated["decision"] != "review" and sustained_limit > 0 and duration >= sustained_limit:
            minutes = max(1, int(round(duration / 60.0)))
            escalated = {
                "decision": "review",
                "classification": "routine-known" if guidance else prior_triage.get("classification", "unknown"),
                "reason": (
                    f"Sustained high I/O persisted continuously for {minutes}m "
                    "without cooling."
                ),
                "guidance": guidance,
            }
        if escalated["decision"] != "review":
            return

        incident["triage"] = escalated
        incident["prompt_status"] = "queued"
        if incident["id"] not in self.state["pending_prompts"]:
            self.state["pending_prompts"].append(incident["id"])
        recurrence_group = guidance.get("recurrence_group") if isinstance(guidance, dict) else None
        self._history(
            "escalated",
            incident,
            reason=escalated["reason"],
            recurrence_group=recurrence_group,
        )
        self._notify_incident(incident, guidance, escalated, now)

    def _current_idle_state(self, *, idle_seconds_override: float | None = None) -> dict[str, Any]:
        if self.idle_state_provider is not None:
            state = dict(self.idle_state_provider() or {})
            if idle_seconds_override is not None and state.get("idle_seconds") is None:
                state["idle_seconds"] = idle_seconds_override
            self._last_idle_state = state
            return state
        if self.idle_provider is read_idle_seconds:
            state = read_idle_state(base_dir=os.path.dirname(__file__))
            if idle_seconds_override is not None and state.get("idle_seconds") is None:
                state["idle_seconds"] = idle_seconds_override
            self._last_idle_state = state
            return state
        sampled = idle_seconds_override if idle_seconds_override is not None else self.idle_provider()
        state = {
            "source": "custom-idle-provider",
            "idle_seconds": sampled,
            "screen_locked": False,
            "display_asleep": False,
            "on_console": True,
            "prevent_display_sleep": False,
            "display_sleep_blockers": [],
            "frontmost_app": "",
            "frontmost_fullscreen": False,
        }
        self._last_idle_state = state
        return state

    def _deliver_prompt(self, incident: dict[str, Any], now: float) -> bool:
        """Deliver a queued prompt only if input is still idle at presentation time."""
        if incident.get("status", "active") != "active":
            incident["prompt_status"] = "cancelled"
            incident["prompted_at"] = now
            self._history("prompt-skipped", incident, reason="incident is no longer active")
        else:
            expected = incident.get("process_snapshot") or {}
            current = self.identity_reader(int(incident["pid"]))
            if identity.same(expected, current):
                from process_review import process_keep_is_active

                if process_keep_is_active(
                    self.config,
                    self._load_process_whitelist(),
                    current,
                    now=now,
                ):
                    incident["prompt_status"] = "suppressed"
                    incident["prompted_at"] = now
                    self._history(
                        "prompt-skipped",
                        incident,
                        reason="process Leave window is active",
                    )
                else:
                    prompt_idle_seconds = max(
                        max(0.0, float(self.config.get("return_active_cutoff_seconds", 30))),
                        float(self.config.get("review_prompt_idle_seconds", 300)),
                    )
                    prompt_idle_max_seconds = float(
                        self.config.get("review_prompt_idle_max_seconds", 0)
                    )
                    fresh_state = self._current_idle_state()
                    eligible, _reason = evaluate_idle_gate(
                        fresh_state,
                        self.config,
                        minimum_seconds=prompt_idle_seconds,
                        maximum_seconds=prompt_idle_max_seconds,
                    )
                    if not eligible:
                        return False
                    try:
                        action = self.prompt_fn(current, incident)
                    except Exception as error:
                        detail = str(error).strip() or type(error).__name__
                        incident["prompt_status"] = "failed"
                        incident["prompt_error"] = detail[:500]
                        incident["prompted_at"] = now
                        self.state["prompt_health"] = {
                            "last_error": detail[:500],
                            "last_error_at": now,
                        }
                        self._history("prompt-failed", incident, error=detail[:500])
                    else:
                        incident["prompt_status"] = "completed"
                        incident["prompt_action"] = str(action)
                        incident["prompted_at"] = now
                        self.state["prompt_health"] = {
                            "last_error": "",
                            "last_success_at": now,
                        }
                        self._history("prompted", incident, action=str(action))
            else:
                incident["prompt_status"] = "stale"
                incident["prompted_at"] = now
                self._history("prompt-skipped", incident, reason="process identity changed")
        self.state["pending_prompts"] = [
            value for value in self.state["pending_prompts"] if value != incident["id"]
        ]
        return True

    def _handle_idle_return(
        self,
        idle_seconds: float,
        now: float,
        *,
        idle_state: dict[str, Any] | None = None,
    ) -> None:
        active_cutoff = max(
            0.0,
            float(self.config.get("return_active_cutoff_seconds", 30)),
        )
        prompt_idle_seconds = max(
            active_cutoff,
            float(self.config.get("review_prompt_idle_seconds", 300)),
        )
        prompt_idle_max_seconds = float(
            self.config.get("review_prompt_idle_max_seconds", 1800)
        )
        return_threshold = max(
            0.0,
            float(self.config.get("idle_threshold_minutes", 10)),
        ) * 60

        effective_state = (
            dict(idle_state)
            if isinstance(idle_state, dict)
            else self._current_idle_state(idle_seconds_override=idle_seconds)
        )
        if effective_state.get("idle_seconds") is None:
            effective_state["idle_seconds"] = idle_seconds
        gate_ok, _gate_reason = evaluate_idle_gate(
            effective_state,
            self.config,
            minimum_seconds=prompt_idle_seconds,
            maximum_seconds=prompt_idle_max_seconds,
        )
        focus_suppressed = (
            self._is_focus_suppressed()
            if effective_state.get("source") != "native"
            else False
        )

        # Review only from a fresh HID sample beyond the quiet-input threshold,
        # when unlocked, awake, and not in media/fullscreen/call focus.
        self.state["idle_armed"] = False
        prompt_delivered = False
        if (
            self.state.get("pending_prompts")
            and gate_ok
            and not focus_suppressed
        ):
            for incident_id in list(self.state["pending_prompts"]):
                incident = self._incident_by_id(incident_id)
                if incident is None:
                    self.state["pending_prompts"].remove(incident_id)
                    continue
                if incident.get("status", "active") != "active":
                    self._deliver_prompt(incident, now)
                    continue
                prompt_delivered = self._deliver_prompt(incident, now) is not False
                break

        if not bool(self.config.get("return_routing_enabled", True)):
            self.state["return_armed"] = False
            self.state["return_pending"] = False
            return

        if idle_seconds > return_threshold:
            self.state["return_armed"] = True
            return
        if self.state.get("return_armed") and idle_seconds < active_cutoff:
            self.state["return_armed"] = False
            self.state["return_pending"] = True
        if (
            not self.state.get("return_pending")
            or prompt_delivered
            or not gate_ok
            or focus_suppressed
        ):
            return

        cooldown = max(
            0.0,
            float(self.config.get("post_trigger_cooldown_seconds", 3600)),
        )
        last_triggered = float(self.state.get("last_return_flow_at") or 0)
        if last_triggered and now - last_triggered < cooldown:
            return

        fresh_state = self._current_idle_state()
        fresh_ok, _fresh_reason = evaluate_idle_gate(
            fresh_state,
            self.config,
            minimum_seconds=prompt_idle_seconds,
            maximum_seconds=prompt_idle_max_seconds,
        )
        if not fresh_ok:
            return

        previous_last_return = self.state.get("last_return_flow_at")
        self.state["return_pending"] = False
        self.state["last_return_flow_at"] = now
        with track_slowdown("resource_monitor", "return_flow", threshold=5.0):
            try:
                result = self.return_fn()
            except Exception as error:
                detail = str(error).strip() or type(error).__name__
                self.state["return_health"] = {
                    "last_error": detail[:500],
                    "last_error_at": now,
                }
            else:
                if isinstance(result, dict) and result.get("deferred"):
                    self.state["return_pending"] = True
                    self.state["last_return_flow_at"] = previous_last_return or 0.0
                    prior = dict(self.state.get("return_health") or {})
                    prior["last_deferred_at"] = now
                    prior["last_deferred_reason"] = str(result.get("reason") or "not-idle")
                    self.state["return_health"] = prior
                else:
                    self.state["return_health"] = {
                        "last_error": "",
                        "last_success_at": now,
                        "fallback": bool(result.get("fallback")) if isinstance(result, dict) else False,
                    }

    def observe(
        self,
        previous: dict[int, dict[str, Any]],
        current: dict[int, dict[str, Any]],
        system_status: dict[str, Any],
        *,
        seconds: float | None = None,
        idle_seconds: float | None = None,
        idle_state: dict[str, Any] | None = None,
        idle_sample_fresh: bool = True,
        now: float | None = None,
    ) -> bool:
        """Consume one interval and persist lifecycle changes immediately, heartbeats at a bounded cadence."""
        observed_at = self.now_fn() if now is None else float(now)
        elapsed = self.interval_seconds if seconds is None else float(seconds)
        available = bool(system_status.get("available"))
        system_rate = float(system_status.get("mib_per_second") or 0)
        system_gate = float(self.config.get("system_disk_busy_mib_per_second", 75))
        aggregate_hot = available and system_rate >= system_gate
        hot_instances: set[str] = set()
        tracked_instances: set[str] = set()
        before_events = self._event_signature()
        previous_health = self.state.get("health") if isinstance(self.state.get("health"), dict) else {}
        previous_error = str(previous_health.get("last_error") or "")

        if not aggregate_hot:
            self._windows.clear()

        required = max(1, int(self.config.get("process_io_required_intervals", 2)))
        min_consecutive = max(1, int(self.config.get("resource_monitor_min_consecutive_windows", 2)))
        needed_windows = max(2, required, min_consecutive)

        for pid, proc in current.items():
            instance = process_instance_id(proc)
            old = previous.get(pid)
            interval = rolling_delta(old, proc, elapsed) if old else None
            if interval is None:
                self._windows.pop(instance, None)
                continue
            interval["qualified"] = bool(aggregate_hot and self._qualified(interval))
            active_id = self.state["active"].get(instance)
            window: list[dict[str, Any]] | None = None
            if aggregate_hot and not active_id:
                window = self._windows.setdefault(instance, [])
                window.append(interval)
                del window[:-needed_windows]
                tracked_instances.add(instance)
            else:
                self._windows.pop(instance, None)
            if interval["qualified"]:
                hot_instances.add(instance)

            if active_id:
                incident = self._incident_by_id(active_id)
                if incident:
                    incident["last_seen_at"] = observed_at
                    incident["peak_total_mib_s"] = max(
                        float(incident.get("peak_total_mib_s", 0)), interval["total_mib_s"]
                    )
                    incident["peak_write_mib_s"] = max(
                        float(incident.get("peak_write_mib_s", 0)), interval["write_mib_s"]
                    )
                    if interval["qualified"]:
                        incident["cool_samples"] = 0
                        self._maybe_escalate_suppressed_incident(incident, proc, observed_at)

            if window is not None:
                minimum = float(self.config.get("process_io_minimum_window_mib", 384)) * MIB
                qualifying = sum(bool(item.get("qualified")) for item in window)
                total_bytes = sum(int(item.get("total_bytes", 0)) for item in window)
                if (
                    len(window) >= needed_windows
                    and qualifying >= required
                    and total_bytes >= minimum
                ):
                    self._open_incident(proc, instance, list(window), system_rate, observed_at)
                    self._windows.pop(instance, None)
                    tracked_instances.discard(instance)

        if aggregate_hot:
            self._windows = {
                instance: window
                for instance, window in self._windows.items()
                if instance in tracked_instances and window
            }

        if available:
            recovery_samples = max(1, int(self.config.get("resource_monitor_recovery_cool_samples", 6)))
            for instance, incident_id in list(self.state["active"].items()):
                if instance in hot_instances:
                    continue
                incident = self._incident_by_id(incident_id)
                if not incident:
                    self.state["active"].pop(instance, None)
                    continue
                incident["cool_samples"] = int(incident.get("cool_samples", 0)) + 1
                if incident["cool_samples"] >= recovery_samples:
                    incident["status"] = "recovered"
                    incident["ended_at"] = observed_at
                    incident["last_seen_at"] = observed_at
                    self.state["active"].pop(instance, None)
                    self._windows.pop(instance, None)
                    if incident_id in self.state["pending_prompts"]:
                        self.state["pending_prompts"] = [
                            value
                            for value in self.state["pending_prompts"]
                            if value != incident_id
                        ]
                        incident["prompt_status"] = "cancelled"
                        self._history(
                            "prompt-skipped",
                            incident,
                            reason="incident recovered before review",
                        )
                    self._history("recovered", incident, cool_samples=recovery_samples)

        idle_sample_available = idle_seconds is not None
        if idle_sample_available and idle_sample_fresh:
            self._handle_idle_return(
                float(idle_seconds),
                observed_at,
                idle_state=idle_state,
            )
        prompt_health = self.state.get("prompt_health") if isinstance(self.state.get("prompt_health"), dict) else {}
        return_health = self.state.get("return_health") if isinstance(self.state.get("return_health"), dict) else {}
        new_error = "" if available else str(system_status.get("error") or "iostat unavailable")
        self.state["health"] = {
            "pid": os.getpid(),
            "last_sample_at": observed_at,
            "sample_interval_seconds": self.interval_seconds,
            "state_flush_seconds": self.state_flush_seconds,
            "idle_poll_seconds": self.idle_poll_seconds,
            "idle_sample_available": idle_sample_available,
            "idle_sample_seconds": float(idle_seconds) if idle_sample_available else None,
            "last_idle_sample_at": (
                observed_at
                if idle_sample_available and idle_sample_fresh
                else previous_health.get("last_idle_sample_at")
            ),
            "last_idle_sample_error": "" if idle_sample_available else "HID idle time unavailable",
            "prompt_idle_seconds": max(
                max(
                    0.0,
                    float(self.config.get("return_active_cutoff_seconds", 30)),
                ),
                float(self.config.get("review_prompt_idle_seconds", 300)),
            ),
            "prompt_idle_max_seconds": max(
                0.0,
                float(self.config.get("review_prompt_idle_max_seconds", 1800)),
            ),
            "return_routing_enabled": bool(self.config.get("return_routing_enabled", True)),
            "return_active_cutoff_seconds": max(
                0.0,
                float(self.config.get("return_active_cutoff_seconds", 30)),
            ),
            "snapshot_mode": "aggregate-gated",
            "last_system_mib_s": system_rate if available else None,
            "last_error": new_error,
            "last_prompt_error": str(prompt_health.get("last_error") or ""),
            "last_prompt_error_at": prompt_health.get("last_error_at"),
            "last_prompt_success_at": prompt_health.get("last_success_at"),
            "last_return_flow_at": self.state.get("last_return_flow_at"),
            "return_review_pending": bool(self.state.get("return_pending")),
            "last_return_error": str(return_health.get("last_error") or ""),
            "last_return_error_at": return_health.get("last_error_at"),
            "last_return_success_at": return_health.get("last_success_at"),
            "active_incidents": len(self.state["active"]),
            "pending_prompts": len(self.state["pending_prompts"]),
            "sampled_processes": len(current),
            "tracked_windows": len(self._windows),
            "suppressed_incidents": sum(
                1
                for incident in self.state["incidents"]
                if incident.get("status") == "active" and incident.get("prompt_status") == "suppressed"
            ),
        }
        self._prune(observed_at)
        force_persist = before_events != self._event_signature() or previous_error != new_error
        self._persist(force=force_persist, now=observed_at)
        return force_persist


def acquire_single_instance(path: Path) -> Any | None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, BlockingIOError):
        handle.close()
        return None
    handle.seek(0)
    handle.truncate()
    handle.write(f"{os.getpid()}\n")
    handle.flush()
    return handle


def run_monitor(
    config: dict[str, Any] | None = None,
    *,
    once: bool = False,
    snapshot_provider: Callable[[], dict[int, dict[str, Any]]] | None = None,
    disk_provider: Callable[[float], dict[str, Any]] | None = None,
    idle_provider: Callable[[], float | None] = read_idle_seconds,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> int:
    cfg = config or load_config(os.path.dirname(__file__))
    lock_path = Path(os.path.expanduser(str(cfg.get("resource_monitor_lock_path", DEFAULT_LOCK_PATH))))
    lock = acquire_single_instance(lock_path)
    if lock is None:
        return 0
    stop = False

    def request_stop(_signum: int, _frame: Any) -> None:
        nonlocal stop
        stop = True

    previous_handlers = {
        signum: signal.signal(signum, request_stop) for signum in (signal.SIGTERM, signal.SIGINT)
    }
    try:
        monitor = ResourceMonitor(cfg, idle_provider=idle_provider)
        provider = snapshot_provider or (lambda: identity.snapshot(cfg))
        disk = disk_provider or (
            lambda seconds: sample_disk_activity(seconds, executable="/usr/sbin/iostat")
        )
        previous: dict[int, dict[str, Any]] = {}
        next_idle_poll_at = 0.0
        cached_idle_seconds: float | None = None
        cached_idle_state: dict[str, Any] | None = None
        while not stop:
            status = disk(monitor.interval_seconds)
            available = bool(status.get("available"))
            system_rate = float(status.get("mib_per_second") or 0)
            aggregate_hot = available and system_rate >= float(
                cfg.get("system_disk_busy_mib_per_second", 75)
            )
            current = provider() if aggregate_hot else {}

            now_mono = monotonic_fn()
            idle_sample_fresh = False
            if now_mono >= next_idle_poll_at:
                if idle_provider is read_idle_seconds:
                    cached_idle_state = read_idle_state(base_dir=os.path.dirname(__file__))
                    cached_idle_seconds = cached_idle_state.get("idle_seconds")
                else:
                    cached_idle_state = None
                    cached_idle_seconds = idle_provider()
                next_idle_poll_at = now_mono + monitor.idle_poll_seconds
                idle_sample_fresh = True
            idle_seconds = cached_idle_seconds

            observe_kwargs: dict[str, Any] = {
                "seconds": monitor.interval_seconds,
                "idle_seconds": idle_seconds,
                "idle_sample_fresh": idle_sample_fresh,
            }
            if cached_idle_state is not None:
                observe_kwargs["idle_state"] = cached_idle_state
            lifecycle_changed = monitor.observe(
                previous if aggregate_hot else {},
                current,
                status,
                **observe_kwargs,
            )
            if lifecycle_changed is True and bool(cfg.get("activity_intelligence_enabled", True)):
                try:
                    from activity_intelligence import launch_cycle

                    launch_cycle(cfg, base_dir=os.path.dirname(__file__))
                except Exception:
                    pass
            previous = current if aggregate_hot else {}
            if once:
                break
        return 0
    finally:
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        finally:
            lock.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Collect one 10-second interval and exit.")
    args = parser.parse_args(argv)
    return run_monitor(once=args.once)


if __name__ == "__main__":
    raise SystemExit(main())
