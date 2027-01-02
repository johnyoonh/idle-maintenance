import json
import subprocess
import time
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

import maint
import workload_policy as policy


def payload(**overrides):
    return {
        "schema_version": 1,
        "source": "fixture",
        "generated_at": 1000,
        "state": "idle",
        "safe_to_maintain": True,
        "jobs": [],
        "reservations": [],
        "blockers": [],
        **overrides,
    }


def job(state, **overrides):
    return {"id": "job-opaque", "state": state, "cancelable": False, **overrides}


def result(value, code=0):
    return subprocess.CompletedProcess([], code, stdout=json.dumps(value), stderr="private-token")


class WorkloadPolicyTests(unittest.TestCase):
    def setUp(self):
        self.config = {"workload_policy": {"enabled": True}}

    def collect(self, value, **kwargs):
        return policy.collect_policy(self.config, runner=Mock(return_value=result(value)), now=1000, **kwargs)

    def test_disabled_keeps_personal_policy_without_calling_provider(self):
        runner = Mock(side_effect=AssertionError("provider should not run"))
        status = policy.collect_policy({}, runner=runner)
        self.assertTrue(status["may_run"])
        self.assertFalse(status["enabled"])
        runner.assert_not_called()

    def test_shared_opt_in_defaults_to_advisory_even_when_idle(self):
        status = self.collect(payload())
        self.assertFalse(status["may_run"])
        self.assertTrue(status["release_ready"])
        self.assertEqual(status["reason"], "advisory_only")

    def test_nonadvisory_still_requires_fresh_empty_status(self):
        self.config["workload_policy"]["advisory_only"] = False
        self.assertTrue(self.collect(payload())["may_run"])
        self.assertFalse(self.collect(payload(generated_at=900))["may_run"])

    def test_remote_work_blocks_without_keyboard_or_process_inspection(self):
        for state in ("active", "waiting"):
            with self.subTest(state=state):
                status = self.collect(payload(jobs=[job(state)]))
                self.assertEqual(status["reason"], "active_work")
                self.assertFalse(status["release_ready"])

    def test_stale_and_unknown_jobs_block_even_if_provider_claims_idle(self):
        for state in ("unknown", "stale"):
            with self.subTest(state=state):
                status = self.collect(payload(jobs=[job(state)]))
                self.assertEqual(status["reason"], "uncertain_work")
                self.assertFalse(status["may_run"])

    def test_completed_jobs_can_be_delegated_without_killing(self):
        status = self.collect(payload(jobs=[job("completed")]))
        plan = policy.release_plan(status)
        self.assertEqual(plan["eligible_completed_jobs"], ["job-opaque"])
        self.assertTrue(plan["dry_run"])
        self.assertTrue(plan["requires_explicit_confirmation"])

    def test_conflicting_and_expired_reservations_fail_closed(self):
        for reservations in (
            [{"id": "peer-a", "expires_at": 1200}],
            [{"id": "peer-a", "expires_at": 900}],
            [{"id": "peer-a", "expires_at": 1200}, {"id": "peer-b", "expires_at": 1250}],
        ):
            with self.subTest(reservations=reservations):
                status = self.collect(payload(reservations=reservations))
                self.assertEqual(status["reason"], "reservation")
                self.assertFalse(status["maintenance_ready"])

    def test_ready_owned_device_can_be_released_while_maintenance_stays_blocked(self):
        value = payload(state="active", safe_to_maintain=False, blockers=["owned-device"],
                        devices=[{"id": "device-1", "platform": "ios", "state": "ready", "owned": True}])
        status = self.collect(value)
        self.assertFalse(status["may_run"])
        self.assertFalse(status["maintenance_ready"])
        self.assertTrue(status["release_ready"])
        self.assertEqual(policy.release_plan(status)["eligible_owned_devices"], ["device-1"])
        runner = Mock(side_effect=[result(value), result({"schema_version": 1})])
        report, code = policy.release_completed(self.config, confirmed=True, runner=runner, now=1000)
        self.assertEqual(code, 0)
        self.assertEqual(report["release_status"], "completed")
        self.assertEqual(runner.call_count, 2)
        self.assertNotIn("--cancel", runner.call_args.args[0])

    def test_explicit_handoff_is_allowed_during_reservation_or_llm_priority(self):
        for blockers in (["owned-device", "peer-reservation"], ["owned-device", "llm-priority"]):
            with self.subTest(blockers=blockers):
                value = payload(state="reserved", safe_to_maintain=False, blockers=blockers,
                                reservations=[{"id": "peer-a", "expires_at": 1200}],
                                devices=[{"id": "device-1", "platform": "android", "state": "ready", "owned": True}])
                status = self.collect(value)
                self.assertTrue(status["release_ready"])
                self.assertFalse(status["maintenance_ready"])
                self.assertFalse(status["may_run"])

    def test_starting_unknown_or_unowned_devices_and_unknown_blockers_prevent_release(self):
        for state, owned in (("starting", True), ("unknown", True), ("ready", False)):
            with self.subTest(state=state, owned=owned):
                status = self.collect(payload(state="active", safe_to_maintain=False, blockers=["owned-device"],
                                             devices=[{"id": "device-1", "platform": "ios", "state": state, "owned": owned}]))
                self.assertFalse(status["release_ready"])
        for blockers in (["owned-device", "ownership-unknown"], ["owned-device", {}]):
            status = self.collect(payload(state="active", safe_to_maintain=False, blockers=blockers,
                                         devices=[{"id": "device-1", "platform": "ios", "state": "ready", "owned": True}]))
            self.assertFalse(status["release_ready"])

    def test_device_release_permission_does_not_allow_terminal_cleanup(self):
        status = self.collect(payload(state="active", safe_to_maintain=False, blockers=["owned-device"],
                                      devices=[{"id": "device-1", "platform": "ios", "state": "ready", "owned": True}]))
        command = Mock()
        with patch("workload_policy.collect_policy", return_value=status), redirect_stderr(StringIO()):
            self.assertEqual(maint.run_command({"description": "cleanup", "command": "cleanup"}, runner=command), policy.DEFERRED)
        command.assert_not_called()

    def test_malformed_contracts_never_permit_maintenance(self):
        values = [None, [], {}, payload(schema_version=True), payload(schema_version=2),
                  payload(generated_at=float("nan")), payload(generated_at=True),
                  payload(generated_at=1006), payload(generated_at=969),
                  payload(jobs=[job("bad")]), payload(jobs=[job("completed"), job("completed")]),
                  payload(jobs=[job("completed", id="private path/prompt")]),
                  payload(jobs=[job("completed", cancelable="false")]),
                  payload(reservations=[{"id": "x"}]), payload(blockers="bad"),
                  payload(safe_to_maintain="true"), payload(state="missing"), payload(state=[]),
                  payload(jobs=[job([])]), payload(generated_at=10 ** 1000)]
        for value in values:
            with self.subTest(value=value):
                status = self.collect(value)
                self.assertFalse(status["may_run"])
                self.assertFalse(status["release_ready"])

    def test_controller_false_and_blockers_override_empty_jobs(self):
        for value in (payload(safe_to_maintain=False), payload(blockers=["capacity_unknown"])):
            self.assertEqual(self.collect(value)["reason"], "controller_blocked")

    def test_provider_failures_do_not_leak_stderr_or_private_fields(self):
        for failure in (FileNotFoundError("secret/path"), subprocess.TimeoutExpired("secret", 5)):
            runner = Mock(side_effect=failure)
            status = policy.collect_policy(self.config, runner=runner)
            self.assertEqual(status["reason"], "provider_unavailable")
            self.assertNotIn("secret", json.dumps(status))
        private = payload(jobs=[job("completed", prompt="secret", argv=["secret"], pid=999)],
                          private="secret", memory={"private": "secret"})
        self.assertNotIn("secret", json.dumps(self.collect(private)))
        runner = Mock(return_value=result(payload(), code=1))
        self.assertEqual(policy.collect_policy(self.config, runner=runner)["reason"], "provider_unavailable")

    def test_status_command_uses_argv_and_timeout(self):
        self.config["workload_policy"]["status_command"] = ["~/bin/provider", "status", "a;b"]
        runner = Mock(return_value=result(payload()))
        policy.collect_policy(self.config, runner=runner, home=Path("/synthetic/home"), now=1000)
        runner.assert_called_once_with(["/synthetic/home/bin/provider", "status", "a;b"],
                                       capture_output=True, text=True, check=False,
                                       timeout=5, stdin=subprocess.DEVNULL)

    def test_invalid_config_and_provider_output_are_deferred(self):
        for config in ({"workload_policy": "bad"}, {"workload_policy": {"enabled": "true"}},
                       {"workload_policy": {"enabled": True, "status_command": "sh unsafe"}}):
            self.assertEqual(policy.collect_policy(config)["reason"], "invalid_config")
        for text in ("not json", "x" * (policy.MAX_BYTES + 1)):
            runner = Mock(return_value=subprocess.CompletedProcess([], 0, stdout=text))
            self.assertEqual(policy.collect_policy(self.config, runner=runner)["reason"], "invalid_status")

    def test_release_without_confirmation_is_read_only(self):
        runner = Mock(return_value=result(payload(jobs=[job("completed")])))
        report, code = policy.release_completed(self.config, runner=runner, now=1000)
        self.assertEqual(code, 0)
        self.assertTrue(report["dry_run"])
        self.assertEqual(runner.call_count, 1)

    def test_confirmed_release_delegates_only_to_reviewed_argv(self):
        runner = Mock(side_effect=[result(payload(jobs=[job("completed")])), result({"secret": "token"})])
        report, code = policy.release_completed(self.config, confirmed=True, runner=runner,
                                               now=1000, home=Path("/synthetic/home"))
        self.assertEqual(code, 0)
        self.assertEqual(runner.call_args_list[1].args[0], ["/synthetic/home/.local/bin/mac-work", "release", "--json"])
        self.assertFalse(report["dry_run"])
        self.assertNotIn("secret", json.dumps(report))

    def test_release_rechecks_active_or_unknown_work_and_refuses_cancel_flags(self):
        for state in ("active", "unknown", "stale"):
            runner = Mock(return_value=result(payload(jobs=[job(state)])))
            _report, code = policy.release_completed(self.config, confirmed=True, runner=runner, now=1000)
            self.assertEqual(code, policy.DEFERRED)
            self.assertEqual(runner.call_count, 1)
        self.config["workload_policy"]["release_command"] = ["mac-work", "release", "--cancel-all"]
        runner = Mock(return_value=result(payload()))
        _report, code = policy.release_completed(self.config, confirmed=True, runner=runner, now=1000)
        self.assertEqual(code, 1)
        self.assertEqual(runner.call_count, 1)

    def test_advisory_scheduled_wrapper_never_runs_existing_runner(self):
        command = Mock()
        provider = Mock(return_value=result(payload(generated_at=time.time())))
        with redirect_stderr(StringIO()):
            code = policy.run_guarded(self.config, ["existing-runner"], status_runner=provider, command_runner=command)
        self.assertEqual(code, policy.DEFERRED)
        command.assert_not_called()

    def test_disabled_wrapper_preserves_runner_exit_and_arguments(self):
        runner = Mock(return_value=subprocess.CompletedProcess([], 23))
        code = policy.run_guarded({}, ["existing-runner", "--existing-guard"], command_runner=runner)
        self.assertEqual(code, 23)
        runner.assert_called_once_with(["existing-runner", "--existing-guard"], check=False)

    def test_maint_dispatches_workload_subcommand(self):
        with patch("workload_policy.main", return_value=0) as main:
            self.assertEqual(maint.main(["workload", "plan", "--json"]), 0)
        main.assert_called_once_with(["plan", "--json"])

    def test_guarded_storage_and_app_cleanup_stop_before_files_or_processes(self):
        import storage_cleanup
        import maintenance_core

        deferred = self.collect(payload(jobs=[job("active")]))
        with patch("storage_cleanup.load_config", return_value=self.config), \
             patch("storage_cleanup.collect_policy", return_value=deferred), \
             patch("storage_cleanup.StorageCleaner") as cleaner, redirect_stderr(StringIO()):
            self.assertEqual(storage_cleanup.main([]), policy.DEFERRED)
            cleaner.assert_not_called()
        with patch("workload_policy.collect_policy", return_value=deferred), \
             patch("maintenance_core.log"), patch("maintenance_core.terminate_app_processes") as quit_app:
            self.assertFalse(maintenance_core.delete_app("/synthetic/App.app", self.config))
            quit_app.assert_not_called()


if __name__ == "__main__":
    unittest.main()
