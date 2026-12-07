from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REQUIRED = (
    "workload_policy.py",
    "activity_intelligence.py",
    "maint.py",
    "maintenance_logger.py",
    "shortcut_review.py",
    "maintenance_status_extended.py",
    "process_triage.py",
    "prompt_session.py",
    "review_ui.py",
    "resource_monitor.py",
    "idle_gate.py",
    "app_leftovers.py",
)


def test_review_runtime_is_packaged_for_app_and_script_deployments():
    app_build = (ROOT / "build_app.sh").read_text(encoding="utf-8")
    script_deploy = (ROOT / "deploy_core.sh").read_text(encoding="utf-8")
    for filename in REQUIRED:
        assert filename in app_build
        assert filename in script_deploy
    assert "idle_gate.py" in (ROOT / "build_app_core.sh").read_text(encoding="utf-8")
