# Workload-aware maintenance

This optional policy uses explicit workload ownership instead of keyboard
inactivity to decide whether maintenance may start. It does not discover another
account's work. A shared machine therefore needs either a cooperative reservation
in the configured provider or an explicit agreement between users.

## Enable safely

Merge the following key into the existing configuration file from the normal
config search order. Keep unrelated keys. Do not replace a personal profile with
this example.

```json
{
  "workload_policy": {
    "enabled": true,
    "advisory_only": true,
    "status_command": ["~/.local/bin/mac-work", "status", "--json"],
    "release_command": ["~/.local/bin/mac-work", "release", "--json"],
    "timeout_seconds": 5,
    "max_age_seconds": 30
  }
}
```

`enabled` defaults to false on unchanged personal profiles. Enabling the policy
defaults to advisory mode: even an idle report does not launch scheduled updates,
Xcode pruning, cache deletion or app cleanup. `maint run` remains an explicit
terminal decision, but active or uncertain workload status still blocks it.
An advisory profile can use the completed-workload release command independently
of ordinary maintenance.

An owned simulator/emulator that is ready and has no active jobs is eligible for
an explicit release even while it blocks maintenance. Reservations and LLM-priority
also allow giving back verified owned capacity; they still block updates/cleanup.
Starting or uncertain devices, active/waiting/stale/unknown jobs and unrecognized
blockers prevent release. The owner revalidates device ownership at execution.

```bash
python3 ~/repos/idle-maintenance/maint.py workload status --json
python3 ~/repos/idle-maintenance/maint.py workload plan --json
python3 ~/repos/idle-maintenance/maint.py workload release
python3 ~/repos/idle-maintenance/maint.py workload release --confirm
```

`plan` and unconfirmed `release` only invoke the read-only status provider and
print a report. They do not write state/logs, delete files or signal processes.
The provider itself must implement status as a read-only operation. `--confirm`
performs a fresh check and delegates release to the configured owner. Cancellation
flags in `release_command` are rejected. Active, waiting, unknown or stale jobs
must be resolved in the owner controller; this policy never cancels them. Build,
SDK and model caches stay with their owner.

## Connect the existing scheduler

There is no new scheduler or watcher. In the existing automation dispatch, wrap
the current runner invocation with the guard:

```bash
python3 "$HOME/repos/idle-maintenance/maint.py" workload run -- "$EXISTING_RUNNER" "$@"
```

Here `EXISTING_RUNNER` is the existing executable path already selected by that
automation. Keep its existing AC, idle, load and in-flight guards. Keep its status
invocation direct so status remains available while maintenance is deferred.
This repository cannot rewrite an external automation repository or its installed
LaunchAgent. Verify the real dispatch uses the wrapper before relying on it.

The wrapper admits one invocation and preserves its arguments and exit status.
It returns exit **75** when deferred. It never terminates an already running
maintenance child. In non-advisory deployments, the authoritative runner should
also call the gate before each task and during its existing cooperative guard
checks:

```bash
python3 "$HOME/repos/idle-maintenance/maint.py" workload gate --json
```

A failing gate means defer the next task or stop at the existing task's safe
checkpoint. Do not use a failed gate as authorization to kill arbitrary processes.
An admission snapshot is not an atomic lock: another workload can start afterward.
Leave advisory mode enabled until shared-Mac tests and in-flight coordination are
verified. The wrapper is additional admission policy, never a replacement for
the scheduled runner's original safeguards.

Local storage-cleanup and app-cleanup entrypoints also check the policy before
mutating work, and queued app deletion rechecks immediately before deletion.
`maint status` includes the safe, aggregate decision. The legacy resident watcher
is neither enabled nor revived.

## Generic JSON provider contract, version 1

`status_command` is an argv array. It runs without a shell, with stdin closed and
a timeout of at most 30 seconds. Successful observation requires exit 0 and a
single JSON object. Nonzero exit, invalid JSON, oversized output, unknown schema,
malformed fields or stale observation defer all automatic work. Provider stdout,
stderr, prompts, command arguments, paths and identity fields are not copied to
maintenance reports.

```json
{
  "schema_version": 1,
  "source": "example-controller",
  "generated_at": 1900000000,
  "state": "idle",
  "safe_to_maintain": true,
  "jobs": [
    {"id": "job-opaque-1", "state": "completed", "cancelable": false}
  ],
  "reservations": [],
  "blockers": []
}
```

`generated_at` is UTC Unix seconds, sampled for this observation. It must be no
older than `max_age_seconds` (1–30) and no more than five seconds ahead of the
consumer clock. The example timestamp is illustrative, not a reusable fixture.

| Field | Accepted values and behavior |
| --- | --- |
| `state` | `idle`, `active`, `unknown`, `reserved`; only idle can permit admission |
| `safe_to_maintain` | Boolean; false always blocks |
| `jobs` | Array of unique opaque IDs, lifecycle state and boolean `cancelable` |
| Job state | `active` / `waiting` block; `unknown` / `stale` block; `completed` may be reviewed for release |
| `reservations` | Array of opaque `id` and numeric `expires_at`; any listed reservation blocks |
| `blockers` | Array; any listed blocker prevents maintenance |
| `devices` | Optional array of opaque `id`, `platform` (`ios`/`android`), `state` (`ready`/`starting`/`unknown`) and boolean `owned`; only ready owned devices without live/uncertain jobs are release candidates |

The owner resolves reservations, including expired/conflicting ones. Maintenance
does not infer ownership or permission from their expiry. IDs must use only ASCII
letters, digits, `.`, `_`, `:`, `-`, start with an alphanumeric character and be
at most 128 characters. They must not encode account names, file paths or prompts.
Extra provider fields such as aggregate memory pressure are ignored. The owner
is responsible for PID/start-time validation and for reflecting unknown ownership
as unsafe; this consumer performs no cross-user process inspection.

Release eligibility is separate from maintenance admission. The recognized
`owned-device`, `peer-reservation` and `llm-priority` blockers permit an explicit
completed-resource release when every job is completed and every listed device
is owned and ready. Unknown blocker codes fail closed for release as well.

`release_command` is a separately configured argv array. It must only release
completed resources with ownership revalidated by the controller, preserve caches
and refuse uncertain state. Exit 0 means success; other exits/timeouts are reported
as failure without echoing potentially sensitive output. This consumer cannot make
an arbitrary configured executable safe: review the provider and release commands
before enabling them.

## Verification and rollback

Automated fixtures cover detached active work, waiting jobs, completed jobs, stale
leases, conflicting reservations, provider failures, malformed JSON, timestamp
checks, dry-run/no-command behavior, release delegation, scheduler admission and
unchanged disabled profiles.

```bash
python3 -m unittest discover -s tests -p 'test_workload_policy.py' -v
```

On the shared Mac, keep the policy advisory for these checks:

1. Verify the installed scheduled dispatch goes through the wrapper and returns
   75 without launching maintenance; original AC/idle/load checks remain present.
2. Start a synthetic remote/detached job and leave the keyboard idle. Verify the
   job and its process tree remain untouched and the policy reports active work.
3. Record only aggregate pressure/swap/CPU observations, let the job finish, inspect
   `plan`, then explicitly release completed resources through their owner.
4. Have the other account exercise a consenting local workload or reserve capacity.
   Confirm its workload and remote access continue throughout the handoff.
5. Test provider outage and stale observation. Both must defer instead of falling
   back to keyboard inactivity. Capture tool/OS versions and non-sensitive outcomes.

These physical checks are not replaced by fixture tests. No live host measurements
are claimed by this implementation.

Rollback is setting `workload_policy.enabled` to false and restoring the previous
external dispatch invocation if desired. Existing configuration and normal task
history are preserved; no system power or security setting needs restoration.
