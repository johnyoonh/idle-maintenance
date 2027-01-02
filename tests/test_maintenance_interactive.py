import io
import os
import signal
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import Mock, patch

import maintenance_interactive as maintenance


def process(
    pid,
    cpu,
    *,
    elapsed=60,
    comm="/usr/bin/sample",
    command=None,
    etime="00:01:00",
    read=0,
    write=0,
    start=100,
):
    command = command or comm
    value = {
        "pid": pid,
        "ppid": 1,
        "uid": os.getuid(),
        "cpu": cpu,
        "etime": etime,
        "elapsed_seconds": elapsed,
        "start_time": "Sat Jul 25 12:00:00 2026",
        "start_abstime": start,
        "comm": comm,
        "command": command,
        "fingerprint": maintenance.command_fingerprint(comm, command),
        "io_read_bytes": read,
        "io_write_bytes": write,
    }
    value["process_key"] = maintenance.process_key(value)
    return value


class MaintenanceInteractiveTests(unittest.TestCase):
    def test_main_runs_shortcut_review_after_completed_app_review(self):
        events = []
        with (
            patch.object(maintenance, "_run_app_review", side_effect=lambda: events.append("apps") or True),
            patch.object(maintenance, "close_review_session", side_effect=lambda *_: events.append("close")),
            patch.object(maintenance, "_finish_shortcut_review", side_effect=lambda: events.append("shortcuts")),
            patch.object(maintenance, "_start_activity_intelligence", side_effect=lambda: events.append("activity")),
        ):
            self.assertIsNone(maintenance.main([]))

        self.assertEqual(events, ["apps", "close", "shortcuts", "activity"])

    def test_main_does_not_run_shortcut_review_when_app_stage_cannot_run(self):
        events = []
        with (
            patch.object(maintenance, "_run_app_review", return_value=False),
            patch.object(maintenance, "close_review_session", side_effect=lambda *_: events.append("close")),
            patch.object(maintenance, "_finish_shortcut_review", side_effect=lambda: events.append("shortcuts")),
            patch.object(maintenance, "_start_activity_intelligence", side_effect=lambda: events.append("activity")),
        ):
            self.assertIsNone(maintenance.main([]))

        self.assertEqual(events, ["close", "activity"])

    def test_main_records_suppress_return_windows_only_after_apple_shortcut_review(self):
        import json

        with tempfile.TemporaryDirectory() as directory:
            result_path = Path(directory) / "result.json"
            with (
                patch.dict(os.environ, {maintenance.RESULT_FILE_ENV: str(result_path)}),
                patch.object(maintenance, "_run_app_review", return_value=True),
                patch.object(maintenance, "close_review_session"),
                patch.object(
                    maintenance,
                    "_finish_shortcut_review",
                    return_value={"ok": True, "provider": "apple", "skipped": False},
                ),
                patch.object(maintenance, "_start_activity_intelligence"),
                patch.object(maintenance.recommendations, "sync_recommendations"),
            ):
                self.assertIsNone(maintenance.main([]))

            saved = json.loads(result_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["shortcut_review_provider"], "apple")
            self.assertTrue(saved["shortcut_review_completed"])
            self.assertTrue(saved["suppress_return_windows"])

            with (
                patch.dict(os.environ, {maintenance.RESULT_FILE_ENV: str(result_path)}),
                patch.object(maintenance, "_run_app_review", return_value=True),
                patch.object(maintenance, "close_review_session"),
                patch.object(
                    maintenance,
                    "_finish_shortcut_review",
                    return_value={"ok": True, "provider": "keyboard", "skipped": False},
                ),
                patch.object(maintenance, "_start_activity_intelligence"),
                patch.object(maintenance.recommendations, "sync_recommendations"),
            ):
                self.assertIsNone(maintenance.main([]))

            saved = json.loads(result_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["shortcut_review_provider"], "keyboard")
            self.assertTrue(saved["shortcut_review_completed"])
            self.assertFalse(saved["suppress_return_windows"])

            with (
                patch.dict(os.environ, {maintenance.RESULT_FILE_ENV: str(result_path)}),
                patch.object(maintenance, "_run_app_review", return_value=True),
                patch.object(maintenance, "close_review_session"),
                patch.object(
                    maintenance,
                    "_finish_shortcut_review",
                    return_value={"ok": True, "provider": "apple", "skipped": True, "reason": "no-candidates"},
                ),
                patch.object(maintenance, "_start_activity_intelligence"),
                patch.object(maintenance.recommendations, "sync_recommendations"),
            ):
                self.assertIsNone(maintenance.main([]))

            saved = json.loads(result_path.read_text(encoding="utf-8"))
            self.assertFalse(saved["shortcut_review_completed"])
            self.assertFalse(saved["suppress_return_windows"])

    def test_finish_shortcut_review_honors_disabled_config(self):
        with (
            patch.object(maintenance, "load_config", return_value={"show_shortcuts_on_finish": False}),
            patch.object(maintenance, "run_shortcut_review") as review,
        ):
            maintenance._finish_shortcut_review()

        review.assert_not_called()

    def test_finish_shortcut_review_reports_automatic_skip_reason(self):
        output = io.StringIO()
        result = {
            "ok": True,
            "skipped": True,
            "reason": "cooldown",
            "nextEligibleAt": "2026-09-11T20:37:58-05:00",
        }
        with (
            patch.object(maintenance, "load_config", return_value={"show_shortcuts_on_finish": True}),
            patch.object(maintenance, "run_shortcut_review", return_value=result),
            redirect_stderr(output),
        ):
            maintenance._finish_shortcut_review()

        self.assertIn("cooling down", output.getvalue())

    def test_finish_shortcut_review_sets_skip_idle_wait_by_default(self):
        captured = {}

        def fake_review(config, **_kwargs):
            captured.update(config)
            return {"ok": True, "skipped": False}

        with (
            patch.object(maintenance, "load_config", return_value={"show_shortcuts_on_finish": True}),
            patch.object(maintenance, "run_shortcut_review", side_effect=fake_review),
        ):
            maintenance._finish_shortcut_review()

        self.assertTrue(captured.get("shortcut_skip_idle_wait"))

    def test_run_app_review_returns_true_when_no_stale_apps_due(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            fake_config = {
                "max_prompts": 3,
                "app_snooze_hours": 24,
                "stale_days_limit": 90,
            }

            class NoOpLock:
                def __enter__(self):
                    return True

                def __exit__(self, *_args):
                    return False

            with (
                patch.object(maintenance, "_interactive_lock", return_value=NoOpLock()),
                patch.object(maintenance, "load_config", return_value=fake_config),
                patch.object(maintenance._app_actions, "launch_worker"),
                patch.object(
                    maintenance.subprocess,
                    "run",
                    return_value=Mock(returncode=0, stdout=""),
                ),
                patch.object(maintenance._core, "run_process_audit", return_value=(True, 0)),
                patch.object(maintenance._core, "load_json", return_value=[]),
                patch.object(maintenance._core, "load_custom_whitelist", return_value={}),
                patch.object(maintenance, "_persist_app_state"),
                patch.object(maintenance._app_actions, "active_action_paths", return_value=set()),
            ):
                self.assertTrue(maintenance._run_app_review())

    def test_queue_snooze_uses_configured_window(self):
        item = {"last_prompted": 1_000}
        self.assertTrue(maintenance.queue_item_is_snoozed(item, 24, now=1_000 + 86_399))
        self.assertFalse(maintenance.queue_item_is_snoozed(item, 24, now=1_000 + 86_400))

    def test_high_cpu_requires_all_samples(self):
        snapshots = iter([
            {11: process(11, 75)},
            {11: process(11, 70)},
            {11: process(11, 10)},
        ])
        sleeper = Mock()
        config = {
            "process_high_cpu_threshold": 50,
            "process_long_running_hours": 24,
            "process_long_running_min_cpu": 10,
            "process_cpu_sample_count": 3,
            "process_cpu_sample_interval_seconds": 30,
        }
        result = maintenance.get_candidate_processes(
            config, snapshot_provider=lambda: next(snapshots), sleep_fn=sleeper
        )
        self.assertEqual(result, [])
        self.assertEqual(sleeper.call_count, 2)

    def test_sustained_high_cpu_includes_samples_and_reason(self):
        snapshots = iter([
            {11: process(11, 75)},
            {11: process(11, 70)},
            {11: process(11, 65)},
        ])
        config = {
            "process_high_cpu_threshold": 50,
            "process_long_running_hours": 24,
            "process_long_running_min_cpu": 10,
            "process_cpu_sample_count": 3,
            "process_cpu_sample_interval_seconds": 30,
        }
        result = maintenance.get_candidate_processes(
            config, snapshot_provider=lambda: next(snapshots), sleep_fn=lambda _: None
        )
        self.assertEqual(result[0]["cpu_samples"], [75, 70, 65])
        self.assertIn("3 samples over 60s", result[0]["reason"])

    def test_long_running_process_does_not_need_high_cpu_samples(self):
        snapshot = {
            22: process(22, 12, elapsed=25 * 3600, comm="/usr/bin/worker", etime="1-01:00:00")
        }
        config = {
            "process_high_cpu_threshold": 50,
            "process_long_running_hours": 24,
            "process_long_running_min_cpu": 10,
            "process_cpu_sample_count": 3,
            "process_cpu_sample_interval_seconds": 30,
        }
        result = maintenance.get_candidate_processes(
            config, snapshot_provider=lambda: snapshot, sleep_fn=lambda _: None
        )
        self.assertEqual(len(result), 1)
        self.assertIn("Running 1-01:00:00", result[0]["reason"])

    def test_sustained_io_detects_low_cpu_process_with_attribution_boundary(self):
        mib = 1024 * 1024
        snapshots = iter([
            {31: process(31, 2, read=0, write=0)},
            {31: process(31, 2, read=150 * mib, write=100 * mib)},
            {31: process(31, 2, read=300 * mib, write=200 * mib)},
        ])
        config = {
            "process_high_cpu_threshold": 50,
            "process_long_running_hours": 24,
            "process_long_running_min_cpu": 10,
            "process_cpu_sample_count": 1,
            "process_cpu_sample_interval_seconds": 30,
            "process_io_enabled": True,
            "process_io_sample_count": 3,
            "process_io_sample_interval_seconds": 10,
            "process_high_io_total_mib_per_second": 20,
            "process_high_io_write_mib_per_second": 10,
            "process_io_required_intervals": 2,
            "process_io_minimum_window_mib": 256,
        }
        result = maintenance.get_candidate_processes(
            config, snapshot_provider=lambda: next(snapshots), sleep_fn=lambda _: None
        )
        self.assertEqual(len(result), 1)
        self.assertAlmostEqual(result[0]["average_total_mib_s"], 25.0)
        self.assertIn("I/O charged to the process averaged 25.0 MiB/s", result[0]["reason"])
        self.assertIn("not definitive physical-disk attribution", result[0]["reason"])

    def test_io_counter_reset_is_not_reported(self):
        mib = 1024 * 1024
        snapshots = iter([
            {31: process(31, 2, read=300 * mib, write=100 * mib)},
            {31: process(31, 2, read=10 * mib, write=5 * mib)},
        ])
        config = {
            "process_high_cpu_threshold": 50,
            "process_long_running_hours": 24,
            "process_long_running_min_cpu": 10,
            "process_cpu_sample_count": 1,
            "process_cpu_sample_interval_seconds": 30,
            "process_io_enabled": True,
            "process_io_sample_count": 2,
            "process_io_sample_interval_seconds": 10,
            "process_high_io_total_mib_per_second": 1,
            "process_high_io_write_mib_per_second": 1,
            "process_io_required_intervals": 1,
            "process_io_minimum_window_mib": 1,
        }
        self.assertEqual(
            maintenance.get_candidate_processes(
                config, snapshot_provider=lambda: next(snapshots), sleep_fn=lambda _: None
            ),
            [],
        )

    def test_process_key_distinguishes_same_executable_arguments(self):
        left = process(1, 5, comm="/usr/bin/python3", command="python3 worker_a.py")
        right = process(2, 5, comm="/usr/bin/python3", command="python3 worker_b.py")
        self.assertNotEqual(maintenance.process_key(left), maintenance.process_key(right))

    def test_termination_refuses_reused_pid(self):
        expected = process(42, 80, command="python3 old.py", start=100)
        current = process(42, 80, command="python3 new.py", start=200)
        signaler = Mock()
        result = maintenance.terminate_process(
            expected,
            {"process_terminate_grace_seconds": 0},
            identity_provider=lambda _: current,
            signal_fn=signaler,
        )
        self.assertEqual(result, "stale")
        signaler.assert_not_called()

    def test_termination_uses_sigterm_only(self):
        expected = process(42, 80)
        identities = iter([expected, expected, expected])
        signaler = Mock()
        monotonic = iter([0.0, 0.0, 1.0, 1.0])
        result = maintenance.terminate_process(
            expected,
            {
                "process_terminate_grace_seconds": 1,
                "process_terminate_poll_seconds": 1,
            },
            identity_provider=lambda _: next(identities),
            signal_fn=signaler,
            sleep_fn=lambda _: None,
            monotonic_fn=lambda: next(monotonic),
        )
        self.assertEqual(result, "still_running")
        signaler.assert_called_once_with(42, signal.SIGTERM)
        self.assertEqual(maintenance.force_kill_process(expected), "unsupported")

    def test_investigation_prompt_is_rootless_and_non_attributive(self):
        proc = process(55, 2)
        proc.update({"reason": "high I/O"})
        prompt = maintenance.build_process_investigation_prompt(proc, {})
        self.assertNotIn("fs_usage", prompt)
        self.assertNotIn("sudo", prompt)
        self.assertIn("rootless", prompt)
        self.assertIn("not definitive physical-disk attribution", prompt)

    def test_protected_daemon_policy_and_main_app_quit_policy(self):
        daemon = process(1, 5, comm="mediaanalysisd", command="mediaanalysisd")
        mail = process(
            2,
            5,
            comm="/System/Applications/Mail.app/Contents/MacOS/Mail",
            command="/System/Applications/Mail.app/Contents/MacOS/Mail",
        )
        shortcuts = process(
            3,
            5,
            comm="/System/Applications/Shortcuts.app/Contents/MacOS/Shortcuts",
            command="/System/Applications/Shortcuts.app/Contents/MacOS/Shortcuts",
        )
        self.assertEqual(maintenance.process_action_policy(daemon), "protected")
        self.assertEqual(maintenance.process_action_policy(mail), "graceful-quit")
        self.assertEqual(maintenance.process_action_policy(shortcuts), "graceful-quit")

    @patch("maintenance_interactive.time.time", return_value=1_735_776_000)
    def test_app_detail_explains_age_threshold_and_source(self, _time):
        detail = maintenance.app_usage_detail("2025-01-01 (observed)", 90)
        self.assertIn("observed usage", detail)
        self.assertIn("stale threshold: 90 days", detail)

    def test_save_json_is_atomic_and_readable(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            self.assertTrue(maintenance.save_json(path, {"ok": True}))
            self.assertEqual(maintenance.load_json(path, {}), {"ok": True})


if __name__ == "__main__":
    unittest.main()
