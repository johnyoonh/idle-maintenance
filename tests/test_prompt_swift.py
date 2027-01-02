import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class PromptSwiftTests(unittest.TestCase):
    def test_prompt_typechecks(self):
        result = subprocess.run(
            ["swiftc", "-typecheck", str(ROOT / "prompt.swift")],
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(0, result.returncode, result.stderr)

    def test_app_open_is_local_and_non_final(self):
        text = (ROOT / "prompt.swift").read_text(encoding="utf-8")
        self.assertIn("func openCurrentApp()", text)
        self.assertIn("NSWorkspace.shared.open(URL(fileURLWithPath: itemPath))", text)
        self.assertIn("Opened—choose Keep, Snooze, or Move to Trash.", text)
        self.assertIn("Could not open this application; choose Keep, Snooze, or Move to Trash.", text)
        branch = '''if action.result == "TRY" && mode != "process" {
            openCurrentApp()
            return
        }'''
        self.assertIn(branch, text)
        self.assertLess(text.index(branch), text.index("finish(action.result)", text.index("func perform")))

    def test_transition_never_swallows_keyboard_and_escape_always_closes(self):
        text = (ROOT / "prompt.swift").read_text(encoding="utf-8")
        monitor = text[text.index("func installKeyMonitor()"):text.index("func showLoadingWindow()")]
        escape = 'if key == "\\u{1b}" { self.onClose(); return nil }'
        state_guard = "guard self.reviewState == .reviewing else { return event }"
        self.assertIn(escape, monitor)
        self.assertIn(state_guard, monitor)
        self.assertLess(monitor.index(escape), monitor.index(state_guard))
        self.assertNotIn("waitingForNext", text)
        self.assertIn("Escape or Command-W remains available.", text)

    def test_process_metrics_use_yellow_orange_red_severity_gradient(self):
        text = (ROOT / "prompt.swift").read_text(encoding="utf-8")
        self.assertIn("func severityMetrics", text)
        self.assertIn("NSColor.systemYellow.blended", text)
        self.assertIn("NSColor.systemOrange.blended", text)
        self.assertIn("return .systemRed", text)
        self.assertIn('#"(\\d+(?:\\.\\d+)?)%"#', text)
        self.assertIn('#"(\\d+(?:\\.\\d+)?)\\s+MiB/s"#', text)

    def test_final_session_approval_terminates_immediately_and_investigate_copies_prompt(self):
        text = (ROOT / "prompt.swift").read_text(encoding="utf-8")
        self.assertIn('if sessionMode && result != "QUIT" && pendingApprovals != 1 {', text)
        self.assertIn('if action.result == "INVESTIGATE" && !copyText.isEmpty {', text)

    def test_review_windows_persist_when_focus_is_lost(self):
        text = (ROOT / "prompt.swift").read_text(encoding="utf-8")
        self.assertIn("self.hidesOnDeactivate = false", text)
        self.assertIn("panel.hidesOnDeactivate = false", text)
        self.assertIn("panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]", text)
        self.assertIn("func applicationShouldHandleReopen(", text)
        self.assertIn("Keep Window on Top", text)
        self.assertNotIn('if canCloseOnUnfocus && closeOnUnfocus { finish("QUIT") }', text)
        import idle_config
        self.assertFalse(idle_config.DEFAULT_CONFIG["close_on_unfocus"])

    def test_graceful_stop_action_confirms_sigterm_stop(self):
        text = (ROOT / "prompt.swift").read_text(encoding="utf-8")
        self.assertIn('title: "Q. Stop"', text)
        self.assertIn('result: "GRACEFUL_QUIT"', text)
        self.assertIn('confirmation: "Stop this process gracefully?"', text)
        self.assertIn("graceful stop signal (SIGTERM)", text)
        self.assertIn('"Stop Process"', text)

    def test_review_buttons_provide_hover_tooltips(self):
        text = (ROOT / "prompt.swift").read_text(encoding="utf-8")
        self.assertIn("let toolTip: String", text)
        self.assertIn("button.toolTip = action.toolTip", text)
        self.assertIn("button.onHoverChange =", text)
        self.assertIn("segmented.setToolTip(", text)
        self.assertIn("snoozeRest.toolTip =", text)
        self.assertIn("keepRest.toolTip =", text)
        self.assertIn("applyBtn.toolTip =", text)
        self.assertIn("cancelBtn.toolTip =", text)


if __name__ == "__main__":
    unittest.main()

