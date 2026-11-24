import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import process_identity as identity
from process_review import (
    PROTECTED_APPLE_DAEMONS,
    _io_profile_summary,
    _known_context,
    investigation_prompt,
    known_process_guidance,
    next_process_keep_delay_days,
    process_action_policy,
    process_keep_is_active,
    record_process_keep,
    should_suppress_process_alert,
    system_component_context,
)
from process_sampling import get_candidate_processes
from process_triage import triage_process
from resource_monitor import MIB, ResourceMonitor, run_monitor


def proc(
    pid=42,
    *,
    cpu=1.0,
    read=0,
    write=0,
    command="sample",
    comm="sample",
    start=100,
):
    value = {
        "pid": pid,
        "ppid": 1,
        "uid": os.getuid(),
        "cpu": cpu,
        "etime": "1-01:00:00",
        "elapsed_seconds": 25 * 3600,
        "start_time": "Fri Aug 7 12:00:00 2026",
        "start_abstime": start,
        "comm": comm,
        "command": command,
        "fingerprint": identity.fingerprint(command),
        "io_read_bytes": read,
        "io_write_bytes": write,
    }
    value["process_key"] = identity.key(value)
    return value


class SmartProcessIntelligenceTests(unittest.TestCase):
    def test_long_running_requires_sustained_cpu_not_one_hot_snapshot(self):
        samples = iter([
            {42: proc(cpu=12)},
            {42: proc(cpu=2)},
            {42: proc(cpu=1)},
        ])
        config = {
            "process_cpu_sample_count": 3,
            "process_cpu_sample_interval_seconds": 1,
            "process_io_enabled": False,
            "process_high_cpu_threshold": 50,
            "process_long_running_hours": 24,
            "process_long_running_min_cpu": 10,
        }
        found = get_candidate_processes(
            config,
            snapshot_provider=lambda: next(samples),
            sleep_fn=lambda _seconds: None,
        )
        self.assertEqual([], found)

    def test_long_running_sustained_cpu_is_still_reported(self):
        samples = iter([
            {42: proc(cpu=12)},
            {42: proc(cpu=11)},
            {42: proc(cpu=10)},
        ])
        config = {
            "process_cpu_sample_count": 3,
            "process_cpu_sample_interval_seconds": 1,
            "process_io_enabled": False,
            "process_high_cpu_threshold": 50,
            "process_long_running_hours": 24,
            "process_long_running_min_cpu": 10,
        }
        found = get_candidate_processes(
            config,
            snapshot_provider=lambda: next(samples),
            sleep_fn=lambda _seconds: None,
        )
        self.assertEqual(1, len(found))
        self.assertIn("across 3 samples", found[0]["reason"])

    def test_known_macos_activity_suppresses_normal_but_not_extreme_use(self):
        config = {
            "process_high_cpu_threshold": 50,
            "process_high_io_total_mib_per_second": 20,
            "process_high_io_write_mib_per_second": 10,
            "process_routine_review_multiplier": 4,
        }
        mds = proc(command="mds", comm="mds")
        mds["reason"] = (
            "Running 1-01:00:00 (limit 24h) with CPU at or above "
            "10.0% across 3 samples"
        )
        self.assertTrue(should_suppress_process_alert(mds, config))
        mds["reason"] = "CPU stayed at or above 50.0% for 3 samples over 60s"
        mds["cpu_samples"] = [75, 80, 70]
        self.assertTrue(should_suppress_process_alert(mds, config))
        mds["cpu_samples"] = [250, 240, 230]
        self.assertFalse(should_suppress_process_alert(mds, config))
        self.assertEqual("protected", process_action_policy(mds))

    def test_known_context_reuses_triage_and_recurrence_group(self):
        mds = proc(command="mds", comm="mds")
        guidance = known_process_guidance(mds)
        self.assertIn("Spotlight", guidance["role"])
        self.assertEqual("spotlight-indexing", guidance["recurrence_group"])
        triage = triage_process(mds, guidance, {}, recurrence=True)
        mds["resource_triage"] = triage
        prompt = investigation_prompt(None, mds, {})
        self.assertIn("Known macOS context", prompt)
        self.assertIn("Spotlight/Core Spotlight indexing", prompt)
        self.assertIn("Default handling", prompt)
        self.assertIn("Deterministic triage: review", prompt)
        self.assertIn("recurred within the review window", prompt)

    def test_leave_uses_executable_family_when_command_arguments_change(self):
        config = {
            "process_keep_days_limit": 1,
            "process_keep_backoff_multiplier": 2,
            "process_keep_backoff_max_days": 60,
        }
        first = proc(
            command="Cursor --type=renderer --field-trial-handle=one",
            comm="Cursor",
        )
        second = proc(
            command="Cursor --type=renderer --field-trial-handle=two",
            comm="Cursor",
        )
        whitelist = {}

        record_process_keep(
            whitelist,
            first,
            lambda state, key: state.update({key: {"kept_at": 1_000, "keep_count": 1}}),
        )

        self.assertNotEqual(first["process_key"], second["process_key"])
        self.assertTrue(process_keep_is_active(config, whitelist, second, now=1_000))
        self.assertEqual(next_process_keep_delay_days(config, whitelist, second), 2)

    def test_google_drive_sync_is_quiet_until_cpu_is_extreme(self):
        drive = proc(
            command="/Applications/Google Drive.app/Contents/MacOS/Google Drive --single_process",
            comm="/Applications/Google",
        )
        guidance = known_process_guidance(drive)
        self.assertEqual(guidance["recurrence_group"], "google-drive-sync")
        self.assertEqual(process_action_policy(drive), "graceful-quit")

        config = {
            "process_high_cpu_threshold": 50,
            "process_high_io_total_mib_per_second": 20,
            "process_high_io_write_mib_per_second": 10,
            "process_routine_review_multiplier": 4,
        }
        drive["cpu_samples"] = [60, 55, 50]
        drive["io_samples"] = [{"total_mib_s": 30, "write_mib_s": 5}]
        self.assertEqual(triage_process(drive, guidance, config)["decision"], "suppress")

        drive["cpu_samples"] = [100, 100, 100]
        triage = triage_process(drive, guidance, config)
        self.assertEqual(triage["decision"], "review")
        self.assertIn("CPU 100.0% >= 100.0%", triage["reason"])

    def test_known_background_first_io_incident_is_silent_but_recorded(self):
        with tempfile.TemporaryDirectory() as directory:
            notifications = []
            config = {
                "process_high_io_total_mib_per_second": 20,
                "process_high_io_write_mib_per_second": 10,
                "process_io_minimum_window_mib": 256,
                "process_io_required_intervals": 2,
                "system_disk_busy_mib_per_second": 50,
                "resource_monitor_interval_seconds": 10,
            }
            history_path = Path(directory) / "history.jsonl"
            monitor = ResourceMonitor(
                config,
                state_path=Path(directory) / "state.json",
                history_path=history_path,
                now_fn=lambda: 1000,
                notify_fn=lambda title, message: notifications.append((title, message)),
                identity_reader=lambda _pid: None,
            )
            p0 = proc(command="mds", comm="mds")
            p1 = proc(command="mds", comm="mds", read=160 * MIB, write=100 * MIB)
            p2 = proc(command="mds", comm="mds", read=320 * MIB, write=200 * MIB)
            status = {"available": True, "mib_per_second": 60, "error": ""}
            monitor.observe({42: p0}, {42: p1}, status, seconds=10, now=1010)
            monitor.observe({42: p1}, {42: p2}, status, seconds=10, now=1020)
            incident = monitor.state["incidents"][0]
            self.assertEqual("suppressed", incident["prompt_status"])
            self.assertEqual("suppress", incident["triage"]["decision"])
            self.assertEqual([], monitor.state["pending_prompts"])
            self.assertEqual([], notifications)
            self.assertIn("Spotlight", incident["known_process"]["role"])
            self.assertEqual(1, monitor.state["health"]["suppressed_incidents"])
            events = [json.loads(line)["event"] for line in history_path.read_text().splitlines()]
            self.assertEqual(["opened", "suppressed"], events[-2:])

    def test_known_recurrence_escalates_across_pid_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            notifications = []
            prompts = []
            current = {}
            config = {
                "process_high_io_total_mib_per_second": 20,
                "process_high_io_write_mib_per_second": 10,
                "process_io_minimum_window_mib": 256,
                "process_io_required_intervals": 2,
                "system_disk_busy_mib_per_second": 50,
                "resource_monitor_interval_seconds": 10,
                "resource_monitor_recovery_cool_samples": 1,
                "resource_monitor_recurrence_seconds": 30 * 60,
            }
            monitor = ResourceMonitor(
                config,
                state_path=Path(directory) / "state.json",
                history_path=Path(directory) / "history.jsonl",
                now_fn=lambda: 1000,
                notify_fn=lambda title, message: notifications.append((title, message)),
                prompt_fn=lambda process, incident: prompts.append((process, incident)) or "KEEP",
                identity_reader=lambda pid: current.get(pid),
            )
            status_hot = {"available": True, "mib_per_second": 60, "error": ""}
            status_cool = {"available": True, "mib_per_second": 1, "error": ""}

            p0 = proc(command="mds", comm="mds", start=100)
            p1 = proc(command="mds", comm="mds", read=160 * MIB, write=100 * MIB, start=100)
            p2 = proc(command="mds", comm="mds", read=320 * MIB, write=200 * MIB, start=100)
            current.clear(); current.update({42: p1})
            monitor.observe({42: p0}, {42: p1}, status_hot, seconds=10, now=1010)
            current.clear(); current.update({42: p2})
            monitor.observe({42: p1}, {42: p2}, status_hot, seconds=10, now=1020)
            cool = proc(command="mds", comm="mds", read=321 * MIB, write=200 * MIB, start=100)
            current.clear(); current.update({42: cool})
            monitor.observe({42: p2}, {42: cool}, status_cool, seconds=10, now=1030)
            self.assertEqual("recovered", monitor.state["incidents"][0]["status"])

            q0 = proc(43, command="mds --role changed", comm="mds", start=200)
            q1 = proc(43, command="mds --role changed", comm="mds", read=160 * MIB, write=100 * MIB, start=200)
            q2 = proc(43, command="mds --role changed", comm="mds", read=320 * MIB, write=200 * MIB, start=200)
            current.clear(); current.update({43: q1})
            monitor.observe({43: q0}, {43: q1}, status_hot, seconds=10, now=1340)
            current.clear(); current.update({43: q2})
            monitor.observe({43: q1}, {43: q2}, status_hot, seconds=10, now=1350)
            second = monitor.state["incidents"][-1]
            self.assertNotEqual(monitor.state["incidents"][0]["process_key"], second["process_key"])
            self.assertTrue(second["recurrence"])
            self.assertEqual("review", second["triage"]["decision"])
            self.assertEqual("queued", second["prompt_status"])
            self.assertEqual([second["id"]], monitor.state["pending_prompts"])
            self.assertEqual(1, len(notifications))
            self.assertEqual([], prompts)

    def test_extreme_known_io_still_queues_review(self):
        with tempfile.TemporaryDirectory() as directory:
            notifications = []
            config = {
                "process_high_io_total_mib_per_second": 20,
                "process_high_io_write_mib_per_second": 10,
                "process_io_minimum_window_mib": 256,
                "process_io_required_intervals": 2,
                "system_disk_busy_mib_per_second": 50,
                "resource_monitor_interval_seconds": 10,
                "process_routine_review_multiplier": 4,
            }
            monitor = ResourceMonitor(
                config,
                state_path=Path(directory) / "state.json",
                history_path=Path(directory) / "history.jsonl",
                now_fn=lambda: 1000,
                notify_fn=lambda title, message: notifications.append((title, message)),
                identity_reader=lambda _pid: None,
            )
            p0 = proc(command="mds", comm="mds")
            p1 = proc(command="mds", comm="mds", read=500 * MIB, write=500 * MIB)
            p2 = proc(command="mds", comm="mds", read=1000 * MIB, write=1000 * MIB)
            status = {"available": True, "mib_per_second": 120, "error": ""}
            monitor.observe({42: p0}, {42: p1}, status, seconds=10, now=1010)
            monitor.observe({42: p1}, {42: p2}, status, seconds=10, now=1020)
            incident = monitor.state["incidents"][0]
            self.assertEqual("review", incident["triage"]["decision"])
            self.assertEqual("queued", incident["prompt_status"])
            self.assertEqual([incident["id"]], monitor.state["pending_prompts"])
            self.assertEqual(1, len(notifications))
            self.assertEqual("IM review", notifications[0][0])

    def test_cool_monitor_iteration_skips_process_snapshot_but_polls_idle(self):
        with tempfile.TemporaryDirectory() as directory:
            snapshot = Mock(return_value={})
            idle = Mock(return_value=999)
            fake_monitor = Mock()
            fake_monitor.interval_seconds = 10
            fake_monitor.idle_poll_seconds = 30
            fake_monitor.state = {
                "pending_prompts": [],
                "idle_armed": False,
            }
            config = {
                "resource_monitor_lock_path": str(Path(directory) / "monitor.lock"),
                "resource_monitor_interval_seconds": 10,
                "system_disk_busy_mib_per_second": 50,
            }
            with patch("resource_monitor.ResourceMonitor", return_value=fake_monitor):
                run_monitor(
                    config,
                    once=True,
                    snapshot_provider=snapshot,
                    disk_provider=lambda _seconds: {
                        "available": True,
                        "mib_per_second": 2,
                        "error": "",
                    },
                    idle_provider=idle,
                )
            snapshot.assert_not_called()
            idle.assert_called_once_with()
            fake_monitor.observe.assert_called_once()
            self.assertEqual(
                999,
                fake_monitor.observe.call_args.kwargs["idle_seconds"],
            )

    def test_monitor_lifecycle_change_launches_pattern_cycle(self):
        with tempfile.TemporaryDirectory() as directory:
            fake_monitor = Mock()
            fake_monitor.interval_seconds = 10
            fake_monitor.idle_poll_seconds = 30
            fake_monitor.observe.return_value = True
            config = {
                "resource_monitor_lock_path": str(Path(directory) / "monitor.lock"),
                "activity_intelligence_enabled": True,
            }
            with (
                patch("resource_monitor.ResourceMonitor", return_value=fake_monitor),
                patch("activity_intelligence.launch_cycle", return_value=True) as launch,
            ):
                run_monitor(
                    config,
                    once=True,
                    disk_provider=lambda _seconds: {
                        "available": True,
                        "mib_per_second": 1,
                        "error": "",
                    },
                    idle_provider=lambda: 0,
                )
            launch.assert_called_once()

    def test_state_heartbeat_writes_are_throttled(self):
        with tempfile.TemporaryDirectory() as directory:
            writes = []
            config = {
                "resource_monitor_interval_seconds": 10,
                "resource_monitor_state_flush_seconds": 30,
                "system_disk_busy_mib_per_second": 50,
            }
            monitor = ResourceMonitor(
                config,
                state_path=Path(directory) / "state.json",
                history_path=Path(directory) / "history.jsonl",
                now_fn=lambda: 0,
                notify_fn=lambda _title, _message: None,
            )
            with patch(
                "resource_monitor.atomic_write_json",
                side_effect=lambda path, state: writes.append(
                    (path, json.loads(json.dumps(state)))
                ) or True,
            ):
                cool = {"available": True, "mib_per_second": 1, "error": ""}
                monitor.observe({}, {}, cool, now=10)
                monitor.observe({}, {}, cool, now=20)
                monitor.observe({}, {}, cool, now=30)
                monitor.observe({}, {}, cool, now=40)
            self.assertEqual(2, len(writes))
            self.assertEqual(10, writes[0][1]["health"]["last_sample_at"])
            self.assertEqual(40, writes[1][1]["health"]["last_sample_at"])

    def test_parse_line_handles_executable_paths_with_spaces(self):
        line = (
            "1234 1 501 5.2 01:23:45 Mon Sep 14 10:00:00 2026 "
            "/Applications/Microsoft Edge.app/Contents/Frameworks/Microsoft Edge Framework.framework/Helpers/Microsoft Edge Helper.app/Contents/MacOS/Microsoft Edge Helper "
            "--type=renderer --field-trial-handle=123"
        )
        parsed = identity.parse_line(line)
        self.assertIsNotNone(parsed)
        expected_comm = (
            "/Applications/Microsoft Edge.app/Contents/Frameworks/Microsoft Edge Framework.framework/Helpers/Microsoft Edge Helper.app/Contents/MacOS/Microsoft Edge Helper"
        )
        self.assertEqual(parsed["comm"], expected_comm)
        from process_review import _base_name
        self.assertEqual(_base_name(parsed), "microsoft edge helper")

    def test_browser_helpers_share_app_level_recurrence_group_and_retain_pid_validation(self):
        comm = (
            "/Applications/Microsoft Edge.app/Contents/Frameworks/Microsoft Edge Framework.framework/Helpers/Microsoft Edge Helper.app/Contents/MacOS/Microsoft Edge Helper"
        )
        first = proc(
            pid=101,
            command=f"{comm} --type=renderer --field-trial-handle=one",
            comm=comm,
            start=100,
        )
        second = proc(
            pid=102,
            command=f"{comm} --type=renderer --field-trial-handle=two",
            comm=comm,
            start=100,
        )

        guidance1 = known_process_guidance(first)
        guidance2 = known_process_guidance(second)

        self.assertIsNotNone(guidance1)
        self.assertIsNotNone(guidance2)
        # Shared recurrence group
        self.assertEqual(guidance1["recurrence_group"], "browser:microsoft-edge")
        self.assertEqual(guidance2["recurrence_group"], "browser:microsoft-edge")

        # PID-level revalidation is retained
        self.assertEqual(first["pid"], 101)
        self.assertEqual(second["pid"], 102)
        self.assertFalse(identity.same(first, second))

    def test_browser_helpers_share_notification_cooldown_in_monitor(self):
        with tempfile.TemporaryDirectory() as directory:
            notifications = []
            config = {
                "process_high_io_total_mib_per_second": 20,
                "process_high_io_write_mib_per_second": 10,
                "process_io_minimum_window_mib": 256,
                "process_io_required_intervals": 2,
                "system_disk_busy_mib_per_second": 50,
                "resource_monitor_interval_seconds": 10,
                "resource_monitor_notification_cooldown_seconds": 3600,
                "resource_monitor_known_notification_cooldown_seconds": 3600,
            }
            monitor = ResourceMonitor(
                config,
                state_path=Path(directory) / "state.json",
                history_path=Path(directory) / "history.jsonl",
                now_fn=lambda: 1000,
                notify_fn=lambda title, message: notifications.append((title, message)),
                identity_reader=lambda _pid: None,
            )
            comm = (
                "/Applications/Microsoft Edge.app/Contents/Frameworks/Microsoft Edge Framework.framework/Helpers/Microsoft Edge Helper.app/Contents/MacOS/Microsoft Edge Helper"
            )
            status_hot = {"available": True, "mib_per_second": 80, "error": ""}

            # Helper 1 (PID 101) triggers extreme I/O
            p1_0 = proc(pid=101, command=f"{comm} --type=renderer --flag=1", comm=comm)
            p1_1 = proc(pid=101, command=f"{comm} --type=renderer --flag=1", comm=comm, read=500 * MIB, write=500 * MIB)
            p1_2 = proc(pid=101, command=f"{comm} --type=renderer --flag=1", comm=comm, read=1000 * MIB, write=1000 * MIB)

            monitor.observe({101: p1_0}, {101: p1_1}, status_hot, seconds=10, now=1010)
            monitor.observe({101: p1_1}, {101: p1_2}, status_hot, seconds=10, now=1020)

            # Notification emitted for the group
            self.assertEqual(len(notifications), 1)
            self.assertIn("group:browser:microsoft-edge", monitor.state["notifications"])

            # Helper 2 (PID 102) also triggers extreme I/O within the cooldown period
            p2_0 = proc(pid=102, command=f"{comm} --type=renderer --flag=2", comm=comm)
            p2_1 = proc(pid=102, command=f"{comm} --type=renderer --flag=2", comm=comm, read=500 * MIB, write=500 * MIB)
            p2_2 = proc(pid=102, command=f"{comm} --type=renderer --flag=2", comm=comm, read=1000 * MIB, write=1000 * MIB)

            monitor.observe({101: p1_2, 102: p2_0}, {101: p1_2, 102: p2_1}, status_hot, seconds=10, now=1030)
            monitor.observe({101: p1_2, 102: p2_1}, {101: p1_2, 102: p2_2}, status_hot, seconds=10, now=1040)

            # Notification count should STILL be 1 because helpers share group:browser:microsoft-edge!
            self.assertEqual(len(notifications), 1)

    def test_macos_wallpaper_aerials_is_suppressed_until_extreme_or_recurrent(self):
        comm = (
            "/System/Library/ExtensionKit/Extensions/WallpaperAerialsExtension.appex"
            "/Contents/MacOS/WallpaperAerialsExtension"
        )
        wallpaper = proc(
            pid=748,
            cpu=25.5,
            command=f"{comm} -BSServiceDomains {{}}",
            comm=comm,
        )
        guidance = known_process_guidance(wallpaper)
        self.assertIsNotNone(guidance)
        self.assertEqual(guidance["recurrence_group"], "macos-wallpaper")
        self.assertEqual(process_action_policy(wallpaper), "graceful-quit")

        config = {
            "process_high_cpu_threshold": 75.0,
            "process_high_io_total_mib_per_second": 30.0,
            "process_high_io_write_mib_per_second": 15.0,
            "process_routine_review_multiplier": 4.0,
        }
        wallpaper["cpu_samples"] = [25.0, 24.8, 25.5]
        wallpaper["io_samples"] = [
            {"total_mib_s": 49.1, "write_mib_s": 0.0},
            {"total_mib_s": 56.7, "write_mib_s": 0.0},
        ]
        self.assertTrue(should_suppress_process_alert(wallpaper, config))

        # Extreme CPU (>= 150%) or extreme I/O (>= 120 MiB/s) still escalates to review
        hot_cpu = dict(wallpaper, cpu_samples=[155.0, 152.0])
        self.assertEqual(triage_process(hot_cpu, guidance, config)["decision"], "review")
        hot_io = dict(wallpaper, io_samples=[{"total_mib_s": 125.0, "write_mib_s": 0.0}])
        self.assertEqual(triage_process(hot_io, guidance, config)["decision"], "review")
        # Recurrence still escalates when recurrence threshold is met
        self.assertEqual(
            triage_process(wallpaper, guidance, config, recurrence=True)["decision"],
            "review",
        )

        prompt = investigation_prompt(None, wallpaper, config)
        self.assertIn("Known macOS context:", prompt)
        self.assertIn("macOS Wallpaper and Aerial video rendering", prompt)
        self.assertIn("System Settings -> Wallpaper", prompt)
        self.assertIn("I/O profile: peak 56.7 MiB/s total, 0.0 MiB/s writes (read-heavy;", prompt)

    def test_macos_wallpaper_siblings_share_group_and_third_party_does_not_match(self):
        image_ext = proc(
            pid=750,
            command="/System/Library/ExtensionKit/Extensions/WallpaperImageExtension.appex/Contents/MacOS/WallpaperImageExtension",
            comm="WallpaperImageExtension",
        )
        agent = proc(
            pid=708,
            command="/System/Library/CoreServices/WallpaperAgent.app/Contents/MacOS/WallpaperAgent",
            comm="WallpaperAgent",
        )
        third_party = proc(
            pid=999,
            command="/Applications/Wallpaper Engine.app/Contents/MacOS/Wallpaper Engine",
            comm="Wallpaper Engine",
        )
        self.assertEqual(known_process_guidance(image_ext)["recurrence_group"], "macos-wallpaper")
        self.assertEqual(process_action_policy(image_ext), "graceful-quit")
        self.assertEqual(known_process_guidance(agent)["recurrence_group"], "macos-wallpaper")
        self.assertEqual(process_action_policy(agent), "protected")
        self.assertIsNone(known_process_guidance(third_party))
        self.assertIsNone(system_component_context(third_party))

    def test_macos_wallpaper_first_io_incident_is_suppressed_in_monitor(self):
        with tempfile.TemporaryDirectory() as directory:
            notifications = []
            config = {
                "process_high_io_total_mib_per_second": 30.0,
                "process_high_io_write_mib_per_second": 15.0,
                "process_io_minimum_window_mib": 256,
                "process_io_required_intervals": 2,
                "system_disk_busy_mib_per_second": 50,
                "resource_monitor_interval_seconds": 10,
            }
            history_path = Path(directory) / "history.jsonl"
            monitor = ResourceMonitor(
                config,
                state_path=Path(directory) / "state.json",
                history_path=history_path,
                now_fn=lambda: 1000,
                notify_fn=lambda title, message: notifications.append((title, message)),
                identity_reader=lambda _pid: None,
            )
            comm = (
                "/System/Library/ExtensionKit/Extensions/WallpaperAerialsExtension.appex"
                "/Contents/MacOS/WallpaperAerialsExtension"
            )
            p0 = proc(pid=748, command=comm, comm=comm, cpu=25.0)
            p1 = proc(pid=748, command=comm, comm=comm, cpu=25.0, read=500 * MIB, write=0)
            p2 = proc(pid=748, command=comm, comm=comm, cpu=25.0, read=1000 * MIB, write=0)
            status = {"available": True, "mib_per_second": 60, "error": ""}
            monitor.observe({748: p0}, {748: p1}, status, seconds=10, now=1010)
            monitor.observe({748: p1}, {748: p2}, status, seconds=10, now=1020)

            incident = monitor.state["incidents"][0]
            self.assertEqual("suppressed", incident["prompt_status"])
            self.assertEqual("suppress", incident["triage"]["decision"])
            self.assertEqual("macos-wallpaper", incident["known_process"]["recurrence_group"])
            self.assertEqual([], monitor.state["pending_prompts"])
            self.assertEqual([], notifications)

    def test_unprofiled_macos_system_extension_surfaces_diagnostic_context_without_suppressing(self):
        comm = (
            "/System/Library/ExtensionKit/Extensions/SyntheticSystemExtension.appex"
            "/Contents/MacOS/SyntheticSystemExtension"
        )
        unprofiled = proc(pid=812, cpu=30.0, command=f"{comm} -LaunchArguments xyz", comm=comm)
        unprofiled["io_samples"] = [
            {"total_mib_s": 40.0, "write_mib_s": 12.0},
            {"total_mib_s": 38.0, "write_mib_s": 10.0},
        ]

        self.assertIsNone(known_process_guidance(unprofiled))
        self.assertEqual(triage_process(unprofiled, None, {})["decision"], "review")

        ctx = system_component_context(unprofiled)
        self.assertIsNotNone(ctx)
        self.assertEqual(ctx["origin"], "macos-system")
        self.assertIn("SyntheticSystemExtension.appex", ctx["kind"])

        context_lines = _known_context(unprofiled)
        self.assertTrue(any("Unprofiled macOS component:" in line for line in context_lines))
        self.assertTrue(any("KNOWN_PROCESS_PROFILES" in line for line in context_lines))

        prompt = investigation_prompt(None, unprofiled, {})
        self.assertIn("Detected macOS system component (unprofiled):", prompt)
        self.assertIn("SyntheticSystemExtension.appex", prompt)
        self.assertIn("Managed by macOS / System Settings", prompt)
        self.assertIn("KNOWN_PROCESS_PROFILES", prompt)
        self.assertIn("I/O profile: peak 40.0 MiB/s total, 12.0 MiB/s writes (includes active disk writes)", prompt)

    def test_monitor_opens_incident_when_min_consecutive_windows_exceeds_two(self):
        with tempfile.TemporaryDirectory() as directory:
            notifications = []
            config = {
                "process_high_io_total_mib_per_second": 30.0,
                "process_high_io_write_mib_per_second": 15.0,
                "process_io_minimum_window_mib": 256,
                "process_io_required_intervals": 2,
                "resource_monitor_min_consecutive_windows": 4,
                "system_disk_busy_mib_per_second": 50,
                "resource_monitor_interval_seconds": 10,
            }
            monitor = ResourceMonitor(
                config,
                state_path=Path(directory) / "state.json",
                history_path=Path(directory) / "history.jsonl",
                now_fn=lambda: 1000,
                notify_fn=lambda title, message: notifications.append((title, message)),
                identity_reader=lambda _pid: None,
            )
            status = {"available": True, "mib_per_second": 80, "error": ""}
            snaps = [
                proc(pid=90, command="/usr/local/bin/synthetic-io", comm="synthetic-io", read=i * 500 * MIB)
                for i in range(5)
            ]
            for idx in range(4):
                monitor.observe(
                    {90: snaps[idx]},
                    {90: snaps[idx + 1]},
                    status,
                    seconds=10,
                    now=1000 + (idx + 1) * 10,
                )
                if idx < 3:
                    self.assertEqual([], monitor.state["incidents"])
            self.assertEqual(1, len(monitor.state["incidents"]))
            self.assertEqual("queued", monitor.state["incidents"][0]["prompt_status"])
            self.assertEqual(1, len(notifications))

    def test_suppressed_active_wallpaper_incident_escalates_on_duration_and_extreme_spike(self):
        comm = (
            "/System/Library/ExtensionKit/Extensions/WallpaperAerialsExtension.appex"
            "/Contents/MacOS/WallpaperAerialsExtension"
        )
        status = {"available": True, "mib_per_second": 80, "error": ""}

        # (a) Sustained continuous duration escalation
        with tempfile.TemporaryDirectory() as directory:
            notifications = []
            config = {
                "process_high_io_total_mib_per_second": 30.0,
                "process_high_io_write_mib_per_second": 15.0,
                "process_io_minimum_window_mib": 256,
                "process_io_required_intervals": 2,
                "system_disk_busy_mib_per_second": 50,
                "resource_monitor_interval_seconds": 10,
                "resource_monitor_suppressed_escalation_seconds": 60,
            }
            monitor = ResourceMonitor(
                config,
                state_path=Path(directory) / "state.json",
                history_path=Path(directory) / "history.jsonl",
                now_fn=lambda: 1000,
                notify_fn=lambda title, message: notifications.append((title, message)),
                identity_reader=lambda _pid: None,
            )
            p0 = proc(pid=748, command=comm, comm=comm, cpu=25.0, read=0)
            p1 = proc(pid=748, command=comm, comm=comm, cpu=25.0, read=500 * MIB)
            p2 = proc(pid=748, command=comm, comm=comm, cpu=25.0, read=1000 * MIB)
            p3 = proc(pid=748, command=comm, comm=comm, cpu=25.0, read=1500 * MIB)
            monitor.observe({748: p0}, {748: p1}, status, seconds=10, now=1010)
            monitor.observe({748: p1}, {748: p2}, status, seconds=10, now=1020)
            self.assertEqual("suppressed", monitor.state["incidents"][0]["prompt_status"])
            self.assertEqual([], notifications)

            # Still continuously hot 60s later -> escalates
            monitor.observe({748: p2}, {748: p3}, status, seconds=10, now=1080)
            incident = monitor.state["incidents"][0]
            self.assertEqual("queued", incident["prompt_status"])
            self.assertIn("persisted continuously", incident["triage"]["reason"])
            self.assertEqual([incident["id"]], monitor.state["pending_prompts"])
            self.assertEqual(1, len(notifications))

        # (b) Extreme spike while already active escalates immediately
        with tempfile.TemporaryDirectory() as directory:
            notifications = []
            config = {
                "process_high_io_total_mib_per_second": 30.0,
                "process_high_io_write_mib_per_second": 15.0,
                "process_io_minimum_window_mib": 256,
                "process_io_required_intervals": 2,
                "system_disk_busy_mib_per_second": 50,
                "resource_monitor_interval_seconds": 10,
                "resource_monitor_suppressed_escalation_seconds": 900,
            }
            monitor = ResourceMonitor(
                config,
                state_path=Path(directory) / "state.json",
                history_path=Path(directory) / "history.jsonl",
                now_fn=lambda: 1000,
                notify_fn=lambda title, message: notifications.append((title, message)),
                identity_reader=lambda _pid: None,
            )
            p0 = proc(pid=748, command=comm, comm=comm, cpu=25.0, read=0)
            p1 = proc(pid=748, command=comm, comm=comm, cpu=25.0, read=500 * MIB)
            p2 = proc(pid=748, command=comm, comm=comm, cpu=25.0, read=1000 * MIB)
            p3 = proc(pid=748, command=comm, comm=comm, cpu=25.0, read=2500 * MIB)  # 150 MiB/s > 120 MiB/s
            monitor.observe({748: p0}, {748: p1}, status, seconds=10, now=1010)
            monitor.observe({748: p1}, {748: p2}, status, seconds=10, now=1020)
            self.assertEqual("suppressed", monitor.state["incidents"][0]["prompt_status"])

            monitor.observe({748: p2}, {748: p3}, status, seconds=10, now=1030)
            incident = monitor.state["incidents"][0]
            self.assertEqual("queued", incident["prompt_status"])
            self.assertIn("exceeded the review ceiling", incident["triage"]["reason"])
            self.assertEqual(1, len(notifications))

    def test_monitor_passes_recurrence_count_for_routine_recurrence_threshold(self):
        with tempfile.TemporaryDirectory() as directory:
            notifications = []
            config = {
                "process_high_io_total_mib_per_second": 30.0,
                "process_high_io_write_mib_per_second": 15.0,
                "process_io_minimum_window_mib": 256,
                "process_io_required_intervals": 2,
                "system_disk_busy_mib_per_second": 50,
                "resource_monitor_interval_seconds": 10,
                "resource_monitor_recovery_cool_samples": 1,
                "resource_monitor_recurrence_seconds": 30 * 60,
                "process_routine_recurrence_threshold": 3,
            }
            monitor = ResourceMonitor(
                config,
                state_path=Path(directory) / "state.json",
                history_path=Path(directory) / "history.jsonl",
                now_fn=lambda: 1000,
                notify_fn=lambda title, message: notifications.append((title, message)),
                identity_reader=lambda _pid: None,
            )
            comm = (
                "/System/Library/ExtensionKit/Extensions/WallpaperAerialsExtension.appex"
                "/Contents/MacOS/WallpaperAerialsExtension"
            )
            status_hot = {"available": True, "mib_per_second": 80, "error": ""}
            status_cool = {"available": True, "mib_per_second": 1, "error": ""}

            for cycle in range(3):
                base_t = 1000 + cycle * 200
                start_id = 100 + cycle
                pid = 748 + cycle
                a = proc(pid=pid, command=comm, comm=comm, read=0, start=start_id)
                b = proc(pid=pid, command=comm, comm=comm, read=500 * MIB, start=start_id)
                c = proc(pid=pid, command=comm, comm=comm, read=1000 * MIB, start=start_id)
                cool = proc(pid=pid, command=comm, comm=comm, read=1001 * MIB, start=start_id)
                monitor.observe({pid: a}, {pid: b}, status_hot, seconds=10, now=base_t + 10)
                monitor.observe({pid: b}, {pid: c}, status_hot, seconds=10, now=base_t + 20)
                if cycle < 2:
                    self.assertEqual("suppressed", monitor.state["incidents"][-1]["prompt_status"])
                    monitor.observe({pid: c}, {pid: cool}, status_cool, seconds=10, now=base_t + 30)
                else:
                    self.assertEqual("queued", monitor.state["incidents"][-1]["prompt_status"])
                    self.assertEqual("review", monitor.state["incidents"][-1]["triage"]["decision"])
            self.assertEqual(1, len(notifications))

    def test_protected_apple_daemons_excludes_graceful_quit_and_io_summary_tolerates_malformed_write(self):
        self.assertIn("wallpaperagent", PROTECTED_APPLE_DAEMONS)
        self.assertNotIn("wallpaperaerialsextension", PROTECTED_APPLE_DAEMONS)
        self.assertNotIn("google chrome", PROTECTED_APPLE_DAEMONS)

        summary = _io_profile_summary(
            {"io_samples": [{"total_mib_s": 50.0, "write_mib_s": "invalid"}]}
        )
        self.assertIsNotNone(summary)
        self.assertIn("peak 50.0 MiB/s total, 0.0 MiB/s writes (read-heavy;", summary)


if __name__ == "__main__":
    unittest.main()
