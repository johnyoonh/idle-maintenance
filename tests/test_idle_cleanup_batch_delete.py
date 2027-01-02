from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import app_actions
import idle_gate
import idle_watcher
import maintenance_core
import maintenance_interactive as maintenance
import prompt_session
import review_ui
from resource_monitor import ResourceMonitor


ROOT = Path(__file__).resolve().parents[1]


class IdleGateEvaluationTests(unittest.TestCase):
    def base_state(self, **overrides):
        state = {
            "source": "native",
            "idle_seconds": 360.0,
            "screen_locked": False,
            "display_asleep": False,
            "on_console": True,
            "prevent_display_sleep": False,
            "display_sleep_blockers": [],
            "frontmost_app": "Notes",
            "frontmost_fullscreen": False,
        }
        state.update(overrides)
        return state

    def base_config(self, **overrides):
        cfg = {
            "return_active_cutoff_seconds": 30,
            "review_prompt_idle_seconds": 300,
            "review_prompt_idle_max_seconds": 1800,
            "idle_gate_require_unlocked": True,
            "idle_gate_check_media_and_focus": True,
            "idle_gate_ignore_display_sleep_processes": [
                "caffeinate",
                "amphetamine",
                "powerd",
            ],
            "resource_monitor_suppress_fullscreen_or_call_apps": [
                "zoom.us",
                "FaceTime",
                "Keynote",
            ],
        }
        cfg.update(overrides)
        return cfg

    def test_allows_when_unlocked_awake_and_idle(self):
        ok, reason = idle_gate.evaluate_idle_gate(self.base_state(), self.base_config())
        self.assertTrue(ok)
        self.assertEqual(reason, "idle")

    def test_blocks_when_screen_locked_or_display_asleep_or_off_console(self):
        for field, value, expected in (
            ("screen_locked", True, "screen-locked"),
            ("display_asleep", True, "display-asleep"),
            ("on_console", False, "off-console"),
        ):
            ok, reason = idle_gate.evaluate_idle_gate(
                self.base_state(**{field: value}),
                self.base_config(),
            )
            self.assertFalse(ok)
            self.assertEqual(reason, expected)

    def test_blocks_media_fullscreen_and_call_apps_but_ignores_caffeinate(self):
        ok, reason = idle_gate.evaluate_idle_gate(
            self.base_state(display_sleep_blockers=["caffeinate"], prevent_display_sleep=False),
            self.base_config(),
        )
        self.assertTrue(ok)
        self.assertEqual(reason, "idle")

        ok, reason = idle_gate.evaluate_idle_gate(
            self.base_state(display_sleep_blockers=["caffeinate", "VLC"], prevent_display_sleep=True),
            self.base_config(),
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "display-sleep-prevented")

        ok, reason = idle_gate.evaluate_idle_gate(
            self.base_state(frontmost_fullscreen=True),
            self.base_config(),
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "frontmost-fullscreen")

        ok, reason = idle_gate.evaluate_idle_gate(
            self.base_state(frontmost_app="zoom.us"),
            self.base_config(),
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "suppressed-app-active")

    def test_fails_closed_when_idle_unknown(self):
        ok, reason = idle_gate.evaluate_idle_gate(
            self.base_state(idle_seconds=None),
            self.base_config(),
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "idle-unavailable")


class DeferredReturnAndIdleMonitorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.config = {
            "resource_monitor_interval_seconds": 10,
            "resource_monitor_idle_poll_seconds": 30,
            "resource_monitor_state_flush_seconds": 30,
            "resource_monitor_incident_limit": 10,
            "resource_monitor_history_limit": 10,
            "resource_monitor_notification_cooldown_seconds": 3600,
            "resource_monitor_recovery_cool_samples": 6,
            "system_disk_busy_mib_per_second": 50,
            "idle_threshold_minutes": 10,
            "return_active_cutoff_seconds": 30,
            "review_prompt_idle_seconds": 300,
            "review_prompt_idle_max_seconds": 1800,
            "post_trigger_cooldown_seconds": 3600,
        }

    def tearDown(self):
        self.temp.cleanup()

    def test_locked_or_fullscreen_blocks_return_flow_until_actually_idle(self):
        events = []
        current_state = {
            "source": "native",
            "idle_seconds": 350.0,
            "screen_locked": True,
            "display_asleep": False,
            "on_console": True,
            "prevent_display_sleep": False,
            "display_sleep_blockers": [],
            "frontmost_app": "Notes",
            "frontmost_fullscreen": False,
        }
        monitor = ResourceMonitor(
            self.config,
            state_path=self.root / "state.json",
            history_path=self.root / "history.jsonl",
            notify_fn=lambda *_args: None,
            return_fn=lambda: events.append("return") or {"ok": True},
            idle_state_provider=lambda: dict(current_state),
        )

        # Arm away, return active, then idle while screen locked -> must NOT fire.
        current_state["idle_seconds"] = 700.0
        monitor.observe({}, {}, {"available": True, "mib_per_second": 0}, idle_seconds=700.0, idle_state=dict(current_state), now=1000)
        current_state["idle_seconds"] = 5.0
        current_state["screen_locked"] = False
        monitor.observe({}, {}, {"available": True, "mib_per_second": 0}, idle_seconds=5.0, idle_state=dict(current_state), now=1010)
        self.assertTrue(monitor.state["return_pending"])

        current_state["idle_seconds"] = 350.0
        current_state["screen_locked"] = True
        monitor.observe({}, {}, {"available": True, "mib_per_second": 0}, idle_seconds=350.0, idle_state=dict(current_state), now=1400)
        self.assertEqual(events, [])
        self.assertTrue(monitor.state["return_pending"])

        # Unlock and genuinely idle -> fires cleanly.
        current_state["screen_locked"] = False
        monitor.observe({}, {}, {"available": True, "mib_per_second": 0}, idle_seconds=350.0, idle_state=dict(current_state), now=1430)
        self.assertEqual(events, ["return"])
        self.assertFalse(monitor.state["return_pending"])

    def test_deferred_return_preserves_pending_and_cooldown(self):
        calls = []
        current_state = {
            "source": "native",
            "idle_seconds": 350.0,
            "screen_locked": False,
            "display_asleep": False,
            "on_console": True,
            "prevent_display_sleep": False,
            "display_sleep_blockers": [],
            "frontmost_app": "Notes",
            "frontmost_fullscreen": False,
        }

        def fake_return():
            calls.append(len(calls) + 1)
            if len(calls) == 1:
                return {"ok": True, "deferred": True, "reason": "not-idle"}
            return {"ok": True, "fallback": False}

        monitor = ResourceMonitor(
            self.config,
            state_path=self.root / "state.json",
            history_path=self.root / "history.jsonl",
            notify_fn=lambda *_args: None,
            return_fn=fake_return,
            idle_state_provider=lambda: dict(current_state),
        )
        monitor.state["return_pending"] = True
        monitor.observe({}, {}, {"available": True, "mib_per_second": 0}, idle_seconds=350.0, idle_state=dict(current_state), now=2000)

        self.assertEqual(calls, [1])
        self.assertTrue(monitor.state["return_pending"])
        self.assertEqual(monitor.state["last_return_flow_at"], 0.0)
        self.assertEqual(monitor.state["return_health"]["last_deferred_reason"], "not-idle")

        # Next tick can retry immediately without waiting for the 1-hour cooldown.
        monitor.observe({}, {}, {"available": True, "mib_per_second": 0}, idle_seconds=380.0, idle_state=dict(current_state), now=2030)
        self.assertEqual(calls, [1, 2])
        self.assertFalse(monitor.state["return_pending"])
        self.assertEqual(monitor.state["last_return_flow_at"], 2030)

    def test_trigger_maintenance_skips_handoff_when_interactive_defers(self):
        seen = []

        def runner(command, **kwargs):
            seen.append((command, kwargs))
            return subprocess.CompletedProcess(command, idle_watcher.DEFERRED_EXIT_CODE)

        result = idle_watcher.trigger_maintenance(command_runner=runner)
        self.assertTrue(result["deferred"])
        self.assertTrue(result["ok"])
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][1]["env"].get("IDLE_MAINTENANCE_AUTOMATIC"), "1")


class BatchAppReviewAndDeferredPopupTests(unittest.TestCase):
    def test_automatic_app_review_defers_if_user_resumes_activity_before_popup(self):
        audit = Mock(returncode=0, stdout="/Applications/SampleOne.app|2025-01-01\n")
        config = {"max_prompts": 5, "max_entries_per_idle_return": 5}
        deferred = []
        batch_prompt = Mock()

        with (
            patch.object(maintenance, "_interactive_lock", return_value=contextlib.nullcontext(True)),
            patch.object(maintenance, "load_config", return_value=config),
            patch.object(maintenance.subprocess, "run", return_value=audit),
            patch.object(maintenance._app_actions, "launch_worker", return_value=True),
            patch.object(maintenance._app_actions, "active_action_paths", return_value=set()),
            patch.object(maintenance._core, "run_process_audit", return_value=(True, 0)),
            patch.object(maintenance._core, "load_json", return_value=[]),
            patch.object(maintenance._core, "load_custom_whitelist", return_value={}),
            patch.object(maintenance._core, "queue_item_is_snoozed", return_value=False),
            patch.object(maintenance._core, "prompt_app_batch", batch_prompt),
        ):
            ok = maintenance._run_app_review(
                automatic=True,
                idle_checker=lambda _cfg: (False, "not-in-idle-window", {"idle_seconds": 2.0}),
                deferred_out=deferred,
            )

        self.assertFalse(ok)
        self.assertEqual(deferred, ["not-in-idle-window"])
        batch_prompt.assert_not_called()

    def test_batch_app_review_applies_all_choices_and_launches_worker_once_at_end(self):
        audit = Mock(
            returncode=0,
            stdout=(
                "/Applications/AppKeep.app|2025-01-01\n"
                "/Applications/AppSnooze.app|2025-01-02\n"
                "/Applications/AppTrashOne.app|2025-01-03\n"
                "/Applications/AppTrashTwo.app|2025-01-04\n"
                "/Applications/AppUntouched.app|2025-01-05\n"
            ),
        )
        config = {"max_prompts": 5, "max_entries_per_idle_return": 5, "app_snooze_hours": 720}
        saved_states = []
        queued_batches = []
        launch_calls = []

        def fake_batch_prompt(items, **_kwargs):
            self.assertEqual(len(items), 5)
            return {
                "cancelled": False,
                "decisions": {
                    "/Applications/AppKeep.app": "KEEP",
                    "/Applications/AppSnooze.app": "SNOOZE",
                    "/Applications/AppTrashOne.app": "DELETE",
                    "/Applications/AppTrashTwo.app": "DELETE",
                },
            }

        with (
            patch.object(maintenance, "_interactive_lock", return_value=contextlib.nullcontext(True)),
            patch.object(maintenance, "load_config", return_value=config),
            patch.object(maintenance.subprocess, "run", return_value=audit),
            patch.object(maintenance._app_actions, "active_action_paths", return_value=set()),
            patch.object(
                maintenance._app_actions,
                "enqueue_trash_batch",
                side_effect=lambda paths: queued_batches.append(list(paths)) or [],
            ),
            patch.object(
                maintenance._app_actions,
                "launch_worker",
                side_effect=lambda **kwargs: launch_calls.append(kwargs) or True,
            ),
            patch.object(maintenance._core, "run_process_audit", return_value=(True, 0)),
            patch.object(maintenance._core, "load_json", return_value=[]),
            patch.object(maintenance._core, "load_custom_whitelist", return_value={}),
            patch.object(maintenance._core, "queue_item_is_snoozed", return_value=False),
            patch.object(maintenance._core, "app_usage_detail", return_value="detail"),
            patch.object(
                maintenance._core,
                "get_restore_source",
                return_value={"source": "brew", "restore_command": "brew install --cask demo"},
            ),
            patch.object(maintenance._core, "app_cleanup_config", return_value=({}, {})),
            patch.object(maintenance._core, "app_requires_admin_trash", return_value=False),
            patch.object(maintenance._core, "prompt_app_batch", side_effect=fake_batch_prompt),
            patch.object(
                maintenance,
                "_persist_app_state",
                side_effect=lambda q, w: saved_states.append((list(q), dict(w))),
            ),
        ):
            ok = maintenance._run_app_review()

        self.assertTrue(ok)
        # All deletes queued in one single batch!
        self.assertEqual(
            queued_batches,
            [["/Applications/AppTrashOne.app", "/Applications/AppTrashTwo.app"]],
        )
        # launch_worker called once on startup resume + once at end for the batch (not per app)
        self.assertEqual(len(launch_calls), 2)
        final_queue, final_whitelist = saved_states[-1]
        remaining_paths = {item["path"] for item in final_queue}
        self.assertEqual(remaining_paths, {"/Applications/AppSnooze.app", "/Applications/AppUntouched.app"})
        self.assertIn("/Applications/AppKeep.app", final_whitelist)
        snoozed = next(item for item in final_queue if item["path"] == "/Applications/AppSnooze.app")
        untouched = next(item for item in final_queue if item["path"] == "/Applications/AppUntouched.app")
        self.assertGreater(snoozed["last_prompted"], 0)
        self.assertEqual(untouched["last_prompted"], 0)


class BatchDeleteAndPrivilegeTests(unittest.TestCase):
    def test_batch_delete_apps_uses_native_helper_once_and_logs_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app1 = root / "UserOwned.app"
            app2 = root / "RootOwned.app"
            app_veto = root / "Vetoed.app"
            for app in (app1, app2, app_veto):
                app.mkdir()
            ledger = root / "deletions.jsonl"
            trash_dir = root / "Trash"
            trash_dir.mkdir()

            config = {
                "app_cleanup": {
                    "delete_mode": "trash",
                    "allow_unknown_restore_source": True,
                    "deletion_ledger": str(ledger),
                },
                "hooks": {"before_delete_app": [], "after_delete_app": []},
            }

            helper_calls = []

            def fake_helper(_base_dir, requests):
                helper_calls.append(requests)
                out = []
                for req in requests:
                    src = Path(req["app_path"])
                    dst = trash_dir / src.name
                    shutil.move(str(src), str(dst))
                    method = "admin-trash" if src.name == "RootOwned.app" else "trashed"
                    out.append({
                        "app_path": str(src),
                        "ok": True,
                        "method": method,
                        "trash_path": str(dst),
                        "error": "",
                    })
                return out

            def fake_hooks(hook_paths, payload):
                if payload.get("action") == "before_delete_app" and payload["app_path"].endswith("Vetoed.app"):
                    return False
                return True

            with (
                patch.object(maintenance_core, "get_restore_source", return_value={"source": "brew", "restore_command": "brew install --cask x"}),
                patch.object(maintenance_core, "app_metadata", return_value={"bundle_id": "com.example.demo", "version": "1.0"}),
                patch.object(maintenance_core, "run_delete_hooks", side_effect=fake_hooks),
                patch.object(maintenance_core, "terminate_app_processes"),
            ):
                results = maintenance_core.batch_delete_apps(
                    [str(app1), str(app_veto), str(app2)],
                    config,
                    helper_runner=fake_helper,
                )

            self.assertEqual(len(helper_calls), 1)
            self.assertEqual(len(helper_calls[0]), 2)
            self.assertEqual([r["ok"] for r in results], [True, False, True])
            self.assertEqual(results[0]["action"], "trashed")
            self.assertEqual(results[1]["action"], "vetoed")
            self.assertEqual(results[2]["action"], "admin-trash")
            self.assertTrue(app_veto.exists())
            self.assertFalse(app1.exists())
            self.assertFalse(app2.exists())

            ledger_lines = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(ledger_lines), 2)
            self.assertEqual({entry["action"] for entry in ledger_lines}, {"trashed", "admin-trash"})

    def test_batch_delete_fallback_groups_admin_moves_into_single_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app1 = root / "UserApp.app"
            app2 = root / "AdminAppA.app"
            app3 = root / "AdminAppB.app"
            for app in (app1, app2, app3):
                app.mkdir()
            ledger = root / "deletions.jsonl"
            config = {
                "app_cleanup": {
                    "delete_mode": "trash",
                    "allow_unknown_restore_source": True,
                    "deletion_ledger": str(ledger),
                },
                "hooks": {"before_delete_app": [], "after_delete_app": []},
            }

            admin_batches = []

            def fake_shutil_move(src, dst):
                if "AdminApp" in src:
                    raise PermissionError("root-owned")
                Path(dst).parent.mkdir(parents=True, exist_ok=True)
                Path(src).rename(dst)

            def fake_admin_batch(pairs):
                admin_batches.append(list(pairs))
                return {app_path: True for app_path, _dest in pairs}

            with (
                patch.object(maintenance_core, "get_restore_source", return_value={"source": "mas", "restore_command": "mas install 1"}),
                patch.object(maintenance_core, "app_metadata", return_value={}),
                patch.object(maintenance_core, "run_delete_hooks", return_value=True),
                patch.object(maintenance_core, "terminate_app_processes"),
                patch.object(maintenance_core, "_unique_trash_path", side_effect=lambda p, _r: str(root / "Trash" / Path(p).name)),
                patch.object(shutil, "move", side_effect=fake_shutil_move),
                patch.object(maintenance_core, "trash_batch_with_admin_mv", side_effect=fake_admin_batch),
            ):
                results = maintenance_core.batch_delete_apps(
                    [str(app1), str(app2), str(app3)],
                    config,
                    helper_runner=lambda *_args: None,
                )

            self.assertEqual(len(admin_batches), 1)
            self.assertEqual(len(admin_batches[0]), 2)
            self.assertEqual([r["action"] for r in results], ["trashed", "admin-trash", "admin-trash"])

    def test_app_actions_worker_batches_pending_jobs_and_sends_one_notification(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = str(root / "app-actions.json")
            state_lock = str(root / "state.lock")
            worker_lock = str(root / "worker.lock")

            queued = app_actions.enqueue_trash_batch(
                ["/Applications/One.app", "/Applications/Two.app", "/Applications/One.app"],
                state_path=state_path,
                lock_path=state_lock,
                now=100,
            )
            self.assertEqual(len(queued), 2)

            fake_core = types.ModuleType("maintenance_core")
            fake_core.notify_user = Mock()
            fake_core.log = Mock()
            fake_core.batch_delete_apps = Mock(
                return_value=[
                    {"app_path": "/Applications/One.app", "ok": True, "action": "trashed", "trash_path": "/tmp/One.app", "restore_command": "", "restore_source": {}, "error": ""},
                    {"app_path": "/Applications/Two.app", "ok": True, "action": "admin-trash", "trash_path": "/tmp/Two.app", "restore_command": "", "restore_source": {}, "error": ""},
                ]
            )

            with (
                patch.dict("sys.modules", {"maintenance_core": fake_core}),
                patch.object(app_actions, "load_config", return_value={"app_cleanup": {}}),
            ):
                rc = app_actions.run_worker(
                    state_path=state_path,
                    state_lock_path=state_lock,
                    worker_lock_path=worker_lock,
                    now_fn=lambda: 200,
                )

            self.assertEqual(rc, 0)
            fake_core.batch_delete_apps.assert_called_once()
            fake_core.notify_user.assert_called_once()
            self.assertIn("Moved 2 app(s) to Trash", fake_core.notify_user.call_args.args[1])
            status = app_actions.app_action_status(state_path=state_path, lock_path=state_lock, now=200)
            self.assertEqual(status["queued"], 0)
            self.assertEqual(status["failed"], 0)


class SudoTouchIDTests(unittest.TestCase):
    def test_sudo_touchid_enabled_follows_pam_includes_and_ignores_comments(self):
        with tempfile.TemporaryDirectory() as tmp:
            pam_dir = Path(tmp)
            (pam_dir / "sudo").write_text(
                "# sudo\nauth include sudo_local\nauth required pam_opendirectory.so\n",
                encoding="utf-8",
            )
            (pam_dir / "sudo_local").write_text(
                "# auth sufficient pam_tid.so\n",
                encoding="utf-8",
            )
            self.assertFalse(maintenance_core.sudo_touchid_enabled(pam_dir=str(pam_dir)))

            (pam_dir / "sudo_local").write_text(
                "auth sufficient pam_tid.so\n",
                encoding="utf-8",
            )
            self.assertTrue(maintenance_core.sudo_touchid_enabled(pam_dir=str(pam_dir)))

    def test_sudo_touchid_enabled_handles_cycles_and_watchid(self):
        with tempfile.TemporaryDirectory() as tmp:
            pam_dir = Path(tmp)
            (pam_dir / "sudo").write_text("auth include a\n", encoding="utf-8")
            (pam_dir / "a").write_text("auth include sudo\n", encoding="utf-8")
            self.assertFalse(maintenance_core.sudo_touchid_enabled(pam_dir=str(pam_dir)))

            (pam_dir / "a").write_text("auth sufficient /usr/local/lib/pam/pam_watchid.so\n", encoding="utf-8")
            self.assertTrue(maintenance_core.sudo_touchid_enabled(pam_dir=str(pam_dir)))

    def test_trash_pairs_with_sudo_touchid_strips_askpass_and_detaches_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            pam_dir = Path(tmp)
            (pam_dir / "sudo").write_text("auth sufficient pam_tid.so\n", encoding="utf-8")
            calls = []

            def fake_runner(argv, **kwargs):
                calls.append((argv, kwargs))
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=f"{maintenance_core.SUDO_AUTH_MARKER}\n",
                    stderr="",
                )

            with patch.dict(os.environ, {"SUDO_ASKPASS": "/tmp/fake-askpass"}, clear=False):
                auth_ok, rc, err = maintenance_core.trash_pairs_with_sudo_touchid(
                    [("/Applications/Sample App.app", "/tmp/Trash/Sample App.app")],
                    runner=fake_runner,
                    pam_dir=str(pam_dir),
                )

            self.assertTrue(auth_ok)
            self.assertEqual(rc, 0)
            self.assertEqual(err, "")
            self.assertEqual(len(calls), 1)
            argv, kwargs = calls[0]
            self.assertEqual(argv[0], "/usr/bin/sudo")
            self.assertNotIn("-A", argv)
            self.assertEqual(argv[-2:], ["/Applications/Sample App.app", "/tmp/Trash/Sample App.app"])
            self.assertTrue(kwargs["start_new_session"])
            self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
            self.assertNotIn("SUDO_ASKPASS", kwargs["env"])

    def test_trash_with_admin_mv_prefers_touchid_sudo_and_skips_osascript_when_auth_succeeds(self):
        with (
            patch.object(maintenance_core, "trash_pairs_with_sudo_touchid", return_value=(True, 0, "")) as sudo_mock,
            patch.object(maintenance_core, "run_osascript") as osa_mock,
        ):
            ok = maintenance_core.trash_with_admin_mv("/Applications/Demo.app", "/tmp/Trash/Demo.app")

        self.assertTrue(ok)
        sudo_mock.assert_called_once_with([("/Applications/Demo.app", "/tmp/Trash/Demo.app")])
        osa_mock.assert_not_called()

    def test_trash_with_admin_mv_does_not_reprompt_when_touchid_auth_ok_but_mv_fails(self):
        with (
            patch.object(maintenance_core, "trash_pairs_with_sudo_touchid", return_value=(True, 1, "Operation not permitted")),
            patch.object(maintenance_core, "run_osascript") as osa_mock,
            patch.object(maintenance_core, "log"),
        ):
            ok = maintenance_core.trash_with_admin_mv("/Applications/Protected.app", "/tmp/Trash/Protected.app")

        self.assertFalse(ok)
        osa_mock.assert_not_called()

    def test_trash_batch_with_admin_mv_falls_back_to_osascript_when_touchid_auth_not_completed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = root / "RootApp.app"
            dest = root / "Trash" / "RootApp.app"
            app.mkdir()
            dest.parent.mkdir()

            def fake_osascript(_script, _args):
                shutil.move(str(app), str(dest))
                return subprocess.CompletedProcess(["osascript"], 0, stdout="true\n", stderr="")

            with (
                patch.object(maintenance_core, "trash_pairs_with_sudo_touchid", return_value=(False, 1, "a terminal is required")),
                patch.object(maintenance_core, "run_osascript", side_effect=fake_osascript) as osa_mock,
            ):
                outcomes = maintenance_core.trash_batch_with_admin_mv([(str(app), str(dest))])

            self.assertEqual(outcomes, {str(app): True})
            osa_mock.assert_called_once()


class SwiftHelperContractTests(unittest.TestCase):
    def test_prompt_swift_exposes_idle_state_batch_trash_and_batch_review_without_finder_applescript(self):
        text = (ROOT / "prompt.swift").read_text(encoding="utf-8")
        self.assertIn('args[1] == "--idle-state"', text)
        self.assertIn('args[1] == "--batch-trash"', text)
        self.assertIn('args[1] == "--batch-app-review"', text)
        self.assertIn("IOPMCopyAssertionsByProcess", text)
        self.assertIn("CGDisplayBounds", text)
        self.assertIn("fm.trashItem(at:", text)
        self.assertIn("class BatchReviewApp", text)
        self.assertNotIn('tell application "Finder"', text)

    def test_prompt_swift_uses_sudo_touchid_with_applescript_fallback(self):
        text = (ROOT / "prompt.swift").read_text(encoding="utf-8")
        self.assertIn("import LocalAuthentication", text)
        self.assertIn("func sudoTouchIDConfigured(", text)
        self.assertIn("func biometricOrCompanionAuthAvailable(", text)
        self.assertIn("POSIX_SPAWN_SETSID", text)
        self.assertIn("func runBatchMoveWithSudoTouchID(", text)
        self.assertIn('executable: "/usr/bin/sudo"', text)
        self.assertIn("if !sudoAttempt.authSucceeded {", text)
        self.assertIn("with administrator privileges", text)


if __name__ == "__main__":
    unittest.main()
