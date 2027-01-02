from __future__ import annotations

import os
import plistlib
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import app_auditor


def _make_app(path: Path, info: dict | None = None, *, system_extension: bool = False) -> Path:
    contents = path / "Contents"
    contents.mkdir(parents=True, exist_ok=True)
    if info is not None:
        with open(contents / "Info.plist", "wb") as handle:
            plistlib.dump(info, handle)
    if system_extension:
        (contents / "Library" / "SystemExtensions").mkdir(parents=True, exist_ok=True)
    return path


class AppAuditorTests(unittest.TestCase):
    def test_discovery_is_limited_to_two_levels(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            top = root / "Top.app"
            nested = root / "Vendor" / "Nested.app"
            too_deep = root / "Vendor" / "Group" / "TooDeep.app"
            top.mkdir()
            nested.mkdir(parents=True)
            too_deep.mkdir(parents=True)

            result = app_auditor.discover_apps([str(root)])

        self.assertEqual(set(result), {str(top), str(nested)})

    def test_spotlight_metadata_is_batched_into_one_bounded_command(self):
        apps = ["/Applications/One.app", "/Applications/Two.app"]
        runner = Mock(
            return_value=SimpleNamespace(
                returncode=0,
                stdout="2025-01-01 00:00:00 +0000\0(null)",
            )
        )
        cache = {}

        result = app_auditor.get_last_used_many(
            apps,
            {},
            cache,
            timeout=1.25,
            command_runner=runner,
        )

        runner.assert_called_once()
        command = runner.call_args.args[0]
        self.assertEqual(command[-2:], apps)
        self.assertEqual(runner.call_args.kwargs["timeout"], 1.25)
        self.assertEqual(result[apps[0]][1], "2025-01-01")
        self.assertEqual(result[apps[1]], (None, "Unknown"))
        self.assertEqual(cache[app_auditor.normalize_app_path(apps[0])], "2025-01-01")

    def test_metadata_timeout_uses_cache_without_retry(self):
        app = "/Applications/One.app"
        normalized = os.path.realpath(app)
        runner = Mock(side_effect=subprocess.TimeoutExpired(["mdls"], 0.1))

        result = app_auditor.get_last_used_many(
            [app],
            {},
            {normalized: "2024-03-04"},
            timeout=0.1,
            command_runner=runner,
        )

        runner.assert_called_once()
        self.assertEqual(result[app][1], "2024-03-04")

    def test_more_recent_spotlight_date_takes_precedence_over_older_app_usage(self):
        app = "/Applications/One.app"
        normalized = app_auditor.normalize_app_path(app)
        runner = Mock(
            return_value=SimpleNamespace(
                returncode=0,
                stdout="2026-10-04 00:00:00 +0000",
            )
        )
        # Usage timestamp from 2026-07-01 (1782864000) is older than Spotlight 2026-10-04
        app_usage = {normalized: 1782864000.0}

        result = app_auditor.get_last_used_many(
            [app],
            app_usage,
            {},
            timeout=1.0,
            command_runner=runner,
        )

        self.assertEqual(result[app][1], "2026-10-04")

    def test_more_recent_app_usage_takes_precedence_over_older_spotlight_date(self):
        app = "/Applications/One.app"
        normalized = app_auditor.normalize_app_path(app)
        runner = Mock(
            return_value=SimpleNamespace(
                returncode=0,
                stdout="2026-05-01 00:00:00 +0000",
            )
        )
        from datetime import datetime
        dt = datetime(2026, 10, 4, 12, 0)
        app_usage = {normalized: dt.timestamp()}

        result = app_auditor.get_last_used_many(
            [app],
            app_usage,
            {},
            timeout=1.0,
            command_runner=runner,
        )

        self.assertIn("observed", result[app][1])
        self.assertTrue(result[app][1].startswith("2026-10-04"))

    def test_same_day_spotlight_time_takes_precedence_over_older_app_usage(self):
        from datetime import datetime, timezone

        app = "/Applications/One.app"
        normalized = app_auditor.normalize_app_path(app)
        runner = Mock(
            return_value=SimpleNamespace(
                returncode=0,
                stdout="2026-10-04 18:00:00 +0000",
            )
        )
        app_usage = {normalized: datetime(2026, 10, 4, 12, 0, tzinfo=timezone.utc).timestamp()}

        result = app_auditor.get_last_used_many(
            [app],
            app_usage,
            {},
            timeout=1.0,
            command_runner=runner,
        )

        self.assertEqual(result[app][1], "2026-10-04")

    def test_excludes_local_automation_helpers_and_launchagent_apps(self):
        import plistlib
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local_auto = root / "Applications" / "Local Automation"
            helper = local_auto / "Codex Automation Helper.app"
            helper.mkdir(parents=True)

            launch_agents = root / "LaunchAgents"
            launch_agents.mkdir()
            agent_app = root / "Applications" / "Git Sync.app"
            agent_app.mkdir(parents=True)
            plist_path = launch_agents / "com.example.gitsync.plist"
            with open(plist_path, "wb") as handle:
                plistlib.dump(
                    {"Label": "com.example.gitsync", "ProgramArguments": [str(agent_app / "Contents/MacOS/Runner")]},
                    handle,
                )

            regular_old = root / "Applications" / "OldApp.app"
            regular_old.mkdir(parents=True)
            old_ts = 1_700_000_000.0
            os.utime(regular_old, (old_ts, old_ts))

            launchagent_apps = app_auditor.launchagent_referenced_app_paths([str(launch_agents)])
            config = {"excluded_app_dirs": [str(local_auto)], "app_min_age_days": 14}

            self.assertTrue(app_auditor.is_excluded_app(str(helper), config, launchagent_apps))
            self.assertTrue(app_auditor.is_excluded_app(str(agent_app), config, launchagent_apps))
            # Freshly created directory has age ~0 (< 14 days), so also excluded when now_ts is near creation;
            # far in the future (> 14 days after creation), regular_old is NOT excluded.
            self.assertFalse(
                app_auditor.is_excluded_app(
                    str(regular_old),
                    config,
                    launchagent_apps,
                    now_ts=os.stat(regular_old).st_mtime + 30 * 86400,
                )
            )

    def test_discovery_skips_hidden_apps_and_hidden_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            visible = root / "Visible.app"
            hidden_app = root / ".HiddenDriver.app"
            hidden_dir_app = root / ".BuildTemp" / "TempHelper.app"
            visible.mkdir()
            hidden_app.mkdir()
            hidden_dir_app.mkdir(parents=True)

            result = app_auditor.discover_apps([str(root)])

        self.assertEqual(result, [str(visible)])

    def test_launchd_associated_bundle_ids_and_file_urls_exclude_daemon_backed_apps(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            launch_daemons = root / "LaunchDaemons"
            launch_agents = root / "LaunchAgents"
            launch_daemons.mkdir()
            launch_agents.mkdir()

            scheduler_app = _make_app(
                root / "Applications" / "BackupScheduler.app",
                {"CFBundleIdentifier": "com.example.backupscheduler.app"},
            )
            url_agent_app = _make_app(
                root / "Applications" / "ScheduledTool.app",
                {"CFBundleIdentifier": "com.example.scheduledtool"},
            )
            regular_app = _make_app(
                root / "Applications" / "RegularApp.app",
                {"CFBundleIdentifier": "com.example.regular"},
            )

            with open(launch_daemons / "com.example.backupscheduler.daemon.plist", "wb") as handle:
                plistlib.dump(
                    {
                        "Label": "com.example.backupscheduler.daemon",
                        "ProgramArguments": ["/Library/Example/scheduler-daemon"],
                        "AssociatedBundleIdentifiers": "com.example.backupscheduler.app",
                    },
                    handle,
                )
            with open(launch_agents / "com.example.scheduledtool.plist", "wb") as handle:
                plistlib.dump(
                    {
                        "Label": "com.example.scheduledtool",
                        "ProgramArguments": [f"file://{url_agent_app}/"],
                        "AssociatedBundleIdentifiers": ["com.example.other"],
                    },
                    handle,
                )

            paths, bundle_ids = app_auditor.launchd_referenced_apps(
                [str(launch_agents), str(launch_daemons)]
            )
            future_ts = os.stat(regular_app).st_mtime + 30 * 86400
            config = {"app_min_age_days": 14}

            self.assertIn("com.example.backupscheduler.app", bundle_ids)
            self.assertTrue(
                app_auditor.is_excluded_app(
                    str(scheduler_app),
                    config,
                    paths,
                    now_ts=future_ts,
                    launchd_bundle_ids=bundle_ids,
                )
            )
            self.assertTrue(
                app_auditor.is_excluded_app(
                    str(url_agent_app),
                    config,
                    paths,
                    now_ts=future_ts,
                    launchd_bundle_ids=bundle_ids,
                )
            )
            self.assertFalse(
                app_auditor.is_excluded_app(
                    str(regular_app),
                    config,
                    paths,
                    now_ts=future_ts,
                    launchd_bundle_ids=bundle_ids,
                )
            )

    def test_excludes_tcc_permission_helpers_system_extensions_and_running_apps(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            user_apps = fake_home / "Applications"
            sys_apps = root / "Applications"

            user_perm_app = _make_app(
                user_apps / "AutomationPermissions.app",
                {"CFBundleIdentifier": "com.example.automation-permissions"},
            )
            menubar_perm_app = _make_app(
                sys_apps / "MenuBarHelper.app",
                {"CFBundleIdentifier": "com.example.menubar-helper", "LSUIElement": True},
            )
            regular_tcc_gui_app = _make_app(
                sys_apps / "RegularGuiApp.app",
                {"CFBundleIdentifier": "com.example.regular-gui"},
            )
            sysext_app = _make_app(
                sys_apps / "DriverHost.app",
                {"CFBundleIdentifier": "com.example.driver-host"},
                system_extension=True,
            )
            running_app = _make_app(
                sys_apps / "RunningUtility.app",
                {"CFBundleIdentifier": "com.example.running"},
            )
            ignored_bid_app = _make_app(
                sys_apps / "CustomIgnored.app",
                {"CFBundleIdentifier": "com.example.ignored-id"},
            )
            denied_tcc_app = _make_app(
                user_apps / "DeniedPerm.app",
                {"CFBundleIdentifier": "com.example.denied-perm"},
            )

            tcc_db = root / "TCC.db"
            conn = sqlite3.connect(tcc_db)
            conn.execute("CREATE TABLE access (service TEXT, client TEXT, auth_value INTEGER)")
            conn.executemany(
                "INSERT INTO access (service, client, auth_value) VALUES (?, ?, ?)",
                [
                    ("kTCCServiceSystemPolicyAllFiles", "com.example.automation-permissions", 2),
                    ("kTCCServiceAccessibility", "com.example.menubar-helper", 2),
                    ("kTCCServiceAccessibility", "com.example.regular-gui", 2),
                    ("kTCCServiceSystemPolicyAllFiles", "com.example.denied-perm", 0),
                ],
            )
            conn.commit()
            conn.close()

            tcc_bids, tcc_paths = app_auditor.tcc_granted_clients([str(tcc_db)])
            ps_runner = Mock(
                return_value=SimpleNamespace(
                    returncode=0,
                    stdout=f"{running_app}/Contents/MacOS/RunningUtility --background\n",
                )
            )
            running_set = app_auditor.running_app_paths(command_runner=ps_runner)

            future_ts = os.stat(regular_tcc_gui_app).st_mtime + 30 * 86400
            config = {
                "app_min_age_days": 14,
                "ignored_bundle_ids": ["COM.EXAMPLE.IGNORED-ID"],
            }

            with patch.dict(os.environ, {"HOME": str(fake_home)}, clear=False):
                self.assertTrue(
                    app_auditor.is_excluded_app(
                        str(user_perm_app),
                        config,
                        set(),
                        now_ts=future_ts,
                        tcc_bundle_ids=tcc_bids,
                        tcc_app_paths=tcc_paths,
                    )
                )
                self.assertTrue(
                    app_auditor.is_excluded_app(
                        str(menubar_perm_app),
                        config,
                        set(),
                        now_ts=future_ts,
                        tcc_bundle_ids=tcc_bids,
                        tcc_app_paths=tcc_paths,
                    )
                )
                self.assertFalse(
                    app_auditor.is_excluded_app(
                        str(regular_tcc_gui_app),
                        config,
                        set(),
                        now_ts=future_ts,
                        tcc_bundle_ids=tcc_bids,
                        tcc_app_paths=tcc_paths,
                    )
                )
                self.assertFalse(
                    app_auditor.is_excluded_app(
                        str(denied_tcc_app),
                        config,
                        set(),
                        now_ts=future_ts,
                        tcc_bundle_ids=tcc_bids,
                        tcc_app_paths=tcc_paths,
                    )
                )
                self.assertTrue(
                    app_auditor.is_excluded_app(
                        str(sysext_app),
                        config,
                        set(),
                        now_ts=future_ts,
                    )
                )
                self.assertTrue(
                    app_auditor.is_excluded_app(
                        str(running_app),
                        config,
                        set(),
                        now_ts=future_ts,
                        running_apps=running_set,
                    )
                )
                self.assertTrue(
                    app_auditor.is_excluded_app(
                        str(ignored_bid_app),
                        config,
                        set(),
                        now_ts=future_ts,
                    )
                )
                # Opting out of TCC permission exclusion restores regular checking.
                self.assertFalse(
                    app_auditor.is_excluded_app(
                        str(menubar_perm_app),
                        {"app_min_age_days": 14, "exclude_permission_apps": False},
                        set(),
                        now_ts=future_ts,
                        tcc_bundle_ids=tcc_bids,
                        tcc_app_paths=tcc_paths,
                    )
                )


if __name__ == "__main__":
    unittest.main()
