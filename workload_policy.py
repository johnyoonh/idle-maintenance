#!/usr/bin/env python3
"""Opt-in, one-shot workload admission guard; never a process monitor or cleaner."""
from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import sys
import time
from pathlib import Path

DEFAULT_POLICY = {
    "enabled": False,
    "advisory_only": True,
    "status_command": ["~/.local/bin/mac-work", "status", "--json"],
    "release_command": ["~/.local/bin/mac-work", "release", "--json"],
    "timeout_seconds": 5,
    "max_age_seconds": 30,
}
DEFERRED = 75
MAX_BYTES = 262144
OPAQUE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
STATES = {"active", "waiting", "completed", "unknown", "stale"}
REASONS = {
    "disabled": "Workload policy disabled; existing maintenance policy applies.",
    "invalid_config": "Invalid workload policy configuration; work deferred.",
    "provider_unavailable": "Workload provider failed or timed out; work deferred.",
    "invalid_status": "Provider status is missing, malformed or unsupported; work deferred.",
    "stale_status": "Provider observation is stale or from the future; work deferred.",
    "active_work": "Registered work is active or waiting, even if the keyboard is idle.",
    "owned_devices": "Owned devices still occupy resources; completed-resource release may be reviewed.",
    "uncertain_work": "Workload ownership or completion is uncertain; work deferred.",
    "reservation": "An explicit reservation blocks maintenance.",
    "controller_blocked": "The owning controller has not permitted maintenance.",
    "advisory_only": "Advisory policy requires an explicit decision before scheduled work.",
    "ready": "Fresh provider status permits admission; existing power/load/idle guards still apply.",
}


def _number(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _argv(value, home=None):
    if not isinstance(value, list) or not value or len(value) > 64:
        raise ValueError("command must be an argument array")
    if not all(isinstance(item, str) and item and "\x00" not in item for item in value):
        raise ValueError("invalid command argument")
    root = str(home or Path.home())
    return [root + item[1:] if item.startswith("~/") else item for item in value]


def policy_from(config):
    raw = config.get("workload_policy", {})
    if not isinstance(raw, dict):
        raise ValueError("invalid workload policy")
    policy = {**DEFAULT_POLICY, **raw}
    if type(policy["enabled"]) is not bool or type(policy["advisory_only"]) is not bool:
        raise ValueError("policy flags must be booleans")
    for key, lower, upper in (("timeout_seconds", 0.1, 30), ("max_age_seconds", 1, 30)):
        if not _number(policy[key]) or not lower <= policy[key] <= upper:
            raise ValueError("invalid policy interval")
    return policy


def _decision(reason, *, enabled=True, advisory=True, state="unknown", jobs=None,
              reservations=0, ready=False, devices=None, release_ready=None):
    return {
        "schema_version": 1,
        "enabled": enabled,
        "advisory_only": advisory,
        "state": state,
        "reason": reason,
        "summary": REASONS[reason],
        "may_run": not enabled or (ready and not advisory),
        "maintenance_ready": not enabled or ready,
        "release_ready": enabled and (ready if release_ready is None else release_ready),
        "jobs": jobs or [],
        "devices": devices or [],
        "reservation_count": reservations,
    }


def evaluate_status(payload, policy, *, now=None):
    """Validate the v1 contract and return only bounded, non-sensitive fields."""
    advisory = policy["advisory_only"]

    def decision(reason, **kwargs):
        return _decision(reason, advisory=advisory, **kwargs)

    if not isinstance(payload, dict) or type(payload.get("schema_version")) is not int or payload["schema_version"] != 1:
        return decision("invalid_status")
    generated = payload.get("generated_at")
    if not _number(generated):
        return decision("invalid_status")
    age = (time.time() if now is None else now) - generated
    if age < -5 or age > policy["max_age_seconds"]:
        return decision("stale_status")
    state = payload.get("state")
    if not isinstance(state, str) or state not in {"idle", "active", "unknown", "reserved"} or type(payload.get("safe_to_maintain")) is not bool:
        return decision("invalid_status")
    jobs, reservations, blockers = payload.get("jobs"), payload.get("reservations"), payload.get("blockers")
    devices = payload.get("devices", [])
    if not all(isinstance(value, list) and len(value) <= 1000 for value in (jobs, reservations, blockers, devices)):
        return decision("invalid_status")
    safe_jobs = []
    seen = set()
    for job in jobs:
        if not isinstance(job, dict) or not isinstance(job.get("id"), str) or not OPAQUE_ID.fullmatch(job["id"]):
            return decision("invalid_status")
        if (job["id"] in seen or not isinstance(job.get("state"), str)
                or job["state"] not in STATES or type(job.get("cancelable")) is not bool):
            return decision("invalid_status")
        seen.add(job["id"])
        safe_jobs.append({"id": job["id"], "state": job["state"], "cancelable": job["cancelable"]})
    for reservation in reservations:
        if not isinstance(reservation, dict) or not isinstance(reservation.get("id"), str) or not OPAQUE_ID.fullmatch(reservation["id"]):
            return decision("invalid_status")
        if not _number(reservation.get("expires_at")):
            return decision("invalid_status")
    safe_devices = []
    seen_devices = set()
    for device in devices:
        if (not isinstance(device, dict) or not isinstance(device.get("id"), str)
                or not OPAQUE_ID.fullmatch(device["id"]) or device["id"] in seen_devices
                or device.get("platform") not in ("ios", "android")
                or device.get("state") not in ("ready", "starting", "unknown")
                or type(device.get("owned")) is not bool):
            return decision("invalid_status")
        seen_devices.add(device["id"])
        safe_devices.append({key: device[key] for key in ("id", "platform", "state", "owned")})
    common = {"state": state, "jobs": safe_jobs, "reservations": len(reservations), "devices": safe_devices}
    if any(job["state"] in {"unknown", "stale"} for job in safe_jobs) or state == "unknown":
        return decision("uncertain_work", **common)
    if any(job["state"] in {"active", "waiting"} for job in safe_jobs):
        return decision("active_work", **common)
    if any(device["state"] != "ready" or not device["owned"] for device in safe_devices):
        return decision("uncertain_work", **common)
    if state == "active" and not safe_devices:
        return decision("active_work", **common)
    # Releasing a verified owned device frees capacity and is distinct from
    # permission to run cleanup. Reservations/LLM priority may block maintenance
    # while permitting an explicit handoff. Unknown blockers still fail closed.
    release_blockers = {"owned-device", "peer-reservation", "llm-priority"}
    may_release = (payload["safe_to_maintain"] and not blockers) or (
        bool(blockers) and all(isinstance(reason, str) and reason in release_blockers for reason in blockers))
    # An expired reservation remains blocking until its owner resolves it. We do
    # not infer permission from another component's stale lease or clock.
    if reservations or state == "reserved":
        return decision("reservation", release_ready=may_release, **common)
    if safe_devices:
        return decision("owned_devices", release_ready=may_release, **common)
    if not payload["safe_to_maintain"] or blockers:
        return decision("controller_blocked", release_ready=may_release, **common)
    return decision("advisory_only" if advisory else "ready", ready=True, **common)


def collect_policy(config, *, runner=subprocess.run, now=None, home=None):
    try:
        policy = policy_from(config)
        if not policy["enabled"]:
            return _decision("disabled", enabled=False, advisory=False, state="disabled")
        command = _argv(policy["status_command"], home)
    except (ValueError, TypeError, AttributeError):
        return _decision("invalid_config")
    try:
        result = runner(command, capture_output=True, text=True, check=False,
                        timeout=policy["timeout_seconds"], stdin=subprocess.DEVNULL)
        if result.returncode != 0:
            return _decision("provider_unavailable", advisory=policy["advisory_only"])
        output = result.stdout or ""
        if len(output.encode("utf-8")) > MAX_BYTES:
            return _decision("invalid_status", advisory=policy["advisory_only"])
        payload = json.loads(output)
    except (OSError, subprocess.SubprocessError):
        return _decision("provider_unavailable", advisory=policy["advisory_only"])
    except (ValueError, TypeError, UnicodeError):
        return _decision("invalid_status", advisory=policy["advisory_only"])
    return evaluate_status(payload, policy, now=now)


def release_plan(status):
    completed = [job["id"] for job in status["jobs"] if job["state"] == "completed"]
    return {
        **status,
        "dry_run": True,
        "eligible_completed_jobs": completed if status["release_ready"] else [],
        "eligible_owned_devices": [device["id"] for device in status["devices"]] if status["release_ready"] else [],
        "blocked_jobs": [job["id"] for job in status["jobs"] if job["state"] != "completed"],
        "requires_explicit_confirmation": True,
        "action": "Delegate completed-resource release to the configured owner; keep caches and active work.",
    }


def release_completed(config, *, confirmed=False, runner=subprocess.run, now=None, home=None):
    status = collect_policy(config, runner=runner, now=now, home=home)
    plan = release_plan(status)
    if not confirmed:
        return plan, 0
    if not status["release_ready"]:
        return plan, DEFERRED
    try:
        policy = policy_from(config)
        command = _argv(policy["release_command"], home)
        # Deliberately reject every cancellation option. The idle policy never
        # cancels a running job, even when a local config is copied incorrectly.
        if any(arg == "--cancel-all" or arg.startswith("--cancel") for arg in command):
            raise ValueError("cancellation is not a maintenance operation")
        result = runner(command, capture_output=True, text=True, check=False,
                        timeout=policy["timeout_seconds"], stdin=subprocess.DEVNULL)
    except (ValueError, TypeError, OSError, subprocess.SubprocessError):
        return {**plan, "dry_run": False, "release_status": "failed"}, 1
    # Provider output may contain account paths or command arguments. The owner
    # prints its own detailed report when invoked directly; never echo it here.
    return {**plan, "dry_run": False,
            "release_status": "completed" if result.returncode == 0 else "failed"}, 0 if result.returncode == 0 else 1


def run_guarded(config, command, *, status_runner=subprocess.run, command_runner=subprocess.run):
    """Admit one existing scheduled runner without replacing its own guards."""
    status = collect_policy(config, runner=status_runner)
    if not status["may_run"]:
        print(status["summary"], file=sys.stderr)
        return DEFERRED
    try:
        argv = _argv(command)
        return command_runner(argv, check=False).returncode
    except (ValueError, TypeError, OSError):
        print("Scheduled command unavailable or invalid.", file=sys.stderr)
        return 1


def render_text(status):
    lines = [status["summary"],
             f"Workloads: {len(status['jobs'])}; reservations: {status['reservation_count']}"]
    if "eligible_completed_jobs" in status:
        lines.append(f"Completed jobs eligible for owner review: {len(status['eligible_completed_jobs'])}")
        lines.append(f"Owned devices eligible for release: {len(status['eligible_owned_devices'])}")
        lines.append("Explicit release: maint workload release --confirm")
    return "\n".join(lines)


def main(argv=None):
    from idle_config import load_config

    args = list(sys.argv[1:] if argv is None else argv)
    config = load_config(Path(__file__).resolve().parent)
    if args and args[0] == "run":
        if len(args) < 3 or args[1] != "--":
            print("Usage: maint workload run -- <existing scheduled runner> [arguments]", file=sys.stderr)
            return 2
        return run_guarded(config, args[2:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "plan", "gate", "release"), nargs="?", default="status")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--confirm", action="store_true", help="Delegate completed-resource release only.")
    parsed = parser.parse_args(args)
    if parsed.confirm and parsed.action != "release":
        parser.error("--confirm is only supported for release")
    if parsed.action == "release":
        status, code = release_completed(config, confirmed=parsed.confirm)
    else:
        status = collect_policy(config)
        code = DEFERRED if parsed.action == "gate" and not status["may_run"] else 0
        if parsed.action == "plan":
            status = release_plan(status)
    print(json.dumps(status, indent=2, sort_keys=True) if parsed.json else render_text(status))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
