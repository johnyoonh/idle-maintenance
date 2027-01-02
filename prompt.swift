#!/usr/bin/env swift
import AppKit
import CoreGraphics
import Darwin
import Foundation
import IOKit
import IOKit.pwr_mgt
import LocalAuthentication

func formatHourDuration(_ hours: Double) -> String {
    if hours >= 24, hours.truncatingRemainder(dividingBy: 24) == 0 {
        let days = Int(hours / 24)
        return days == 1 ? "1 day" : "\(days) days"
    }
    let value = Int(hours.rounded())
    return value == 1 ? "1 hour" : "\(value) hours"
}

func formatDayDuration(_ days: Double) -> String {
    let value = Int(days.rounded())
    return value == 1 ? "1 day" : "\(value) days"
}

struct PromptAction {
    let title: String
    let key: String
    let result: String
    let confirmation: String?
    let toolTip: String
}

enum ReviewState: Equatable {
    case loading
    case reviewing
    case transitioning
}

struct ReviewPayload: Decodable {
    let name: String
    let path: String
    let closeOnUnfocus: Bool?
    let mode: String?
    let detail: String?
    let snoozeHours: Double?
    let keepDays: Double?
    let policy: String?
    let copyText: String?
    let pending: Int?
    let headline: String?
}

final class ActionButton: NSButton {
    var result = ""
    var hoverDescription = ""
    var onHoverChange: ((String?) -> Void)?
    private var hoverTrackingArea: NSTrackingArea?

    override func acceptsFirstMouse(for event: NSEvent?) -> Bool {
        true
    }

    override func updateTrackingAreas() {
        super.updateTrackingAreas()
        if let existing = hoverTrackingArea {
            removeTrackingArea(existing)
        }
        let area = NSTrackingArea(
            rect: .zero,
            options: [.mouseEnteredAndExited, .activeAlways, .inVisibleRect],
            owner: self,
            userInfo: nil
        )
        addTrackingArea(area)
        hoverTrackingArea = area
    }

    override func mouseEntered(with event: NSEvent) {
        super.mouseEntered(with: event)
        if !hoverDescription.isEmpty {
            onHoverChange?(hoverDescription)
        }
    }

    override func mouseExited(with event: NSEvent) {
        super.mouseExited(with: event)
        onHoverChange?(nil)
    }
}

final class KeyablePanel: NSPanel {
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { true }

    override init(
        contentRect: NSRect,
        styleMask style: NSWindow.StyleMask,
        backing backingStoreType: NSWindow.BackingStoreType,
        defer flag: Bool
    ) {
        super.init(contentRect: contentRect, styleMask: style, backing: backingStoreType, defer: flag)
        // Persist visibly when another app takes focus or when opening an app for inspection.
        self.hidesOnDeactivate = false
    }
}

final class MaintenanceApp: NSObject, NSApplicationDelegate, NSWindowDelegate {
    let window: KeyablePanel = {
        let panel = KeyablePanel(
            contentRect: NSRect(x: 0, y: 0, width: 640, height: 400),
            styleMask: [.titled, .closable, .miniaturizable],
            backing: .buffered,
            defer: false
        )
        panel.isFloatingPanel = true
        panel.hidesOnDeactivate = false
        panel.becomesKeyOnlyIfNeeded = false
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        return panel
    }()
    let sessionMode: Bool
    var itemName: String
    var itemPath: String
    var mode = "app"
    var detailText = ""
    var policy = "review-only"
    var copyText = ""
    var headlineText = ""
    var pendingApprovals = 0
    var closeOnUnfocus = false
    var canCloseOnUnfocus = false
    var snoozeHours: Double = 720
    var keepDays: Double = 60
    var deleteEnabled = true
    var statusItem: NSStatusItem?
    var feedbackLabel: NSTextField?
    var persistentFeedbackText = ""
    var didFinish = false
    var reviewState: ReviewState = .loading
    var transitionGeneration = 0
    var keyMonitor: Any?

    init(sessionMode: Bool, name: String = "", path: String = "") {
        self.sessionMode = sessionMode
        itemName = name
        itemPath = path
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        window.title = "Idle Maintenance"
        window.center()
        window.isReleasedWhenClosed = false
        window.level = .floating
        window.delegate = self
        setupMenuBar()
        installKeyMonitor()
        if sessionMode {
            showLoadingWindow()
            startSessionReader()
        } else {
            setupWindow()
        }
        NSApp.activate(ignoringOtherApps: true)
    }

    func duration(hours: Double) -> String {
        formatHourDuration(hours)
    }

    func dayDuration(_ days: Double) -> String {
        formatDayDuration(days)
    }

    func setPersistentFeedback(_ text: String) {
        persistentFeedbackText = text
        feedbackLabel?.stringValue = text
    }

    func actions() -> [PromptAction] {
        let snoozeText = duration(hours: snoozeHours)
        let keepText = dayDuration(keepDays)
        if mode != "process" {
            return [
                PromptAction(
                    title: "S. Snooze \(snoozeText)",
                    key: "s",
                    result: "SNOOZE",
                    confirmation: nil,
                    toolTip: "Ask again after \(snoozeText) without marking this app as kept (the snooze delay stays fixed)."
                ),
                PromptAction(
                    title: "T. Move to Trash",
                    key: "t",
                    result: "DELETE",
                    confirmation: "Move this application to Trash?",
                    toolTip: deleteEnabled
                        ? "Queue this application to move to Trash with restore-source tracking and a deletion ledger entry."
                        : "Move to Trash is disabled because no restore source is known for this application."
                ),
                PromptAction(
                    title: "O. Open",
                    key: "o",
                    result: "TRY",
                    confirmation: nil,
                    toolTip: "Launch this application now to inspect it without closing this review window."
                ),
                PromptAction(
                    title: "K. Keep \(keepText)",
                    key: "k",
                    result: "KEEP",
                    confirmation: nil,
                    toolTip: "Mark this app as intentionally kept and hide it for \(keepText). Each future Keep doubles the quiet period (up to 365 days)."
                ),
            ]
        }
        let snoozeProcessAction = PromptAction(
            title: "S. Snooze \(snoozeText)",
            key: "s",
            result: "SNOOZE",
            confirmation: nil,
            toolTip: "Pause alerts for this process for \(snoozeText) without marking it as expected (asks again after the same interval)."
        )
        let stopProcessAction = PromptAction(
            title: "Q. Stop",
            key: "q",
            result: "GRACEFUL_QUIT",
            confirmation: "Stop this process gracefully?",
            toolTip: "Verify the exact same process is still running, then send a graceful stop signal (SIGTERM; no force-kill)."
        )
        let copyPromptAction = PromptAction(
            title: "C. Copy Prompt",
            key: "c",
            result: "COPY",
            confirmation: nil,
            toolTip: copyText.isEmpty
                ? "No investigation prompt is available for this process."
                : "Copy the read-only investigation prompt to your clipboard without closing this window."
        )
        let investigateAction = PromptAction(
            title: "I. Investigate",
            key: "i",
            result: "INVESTIGATE",
            confirmation: nil,
            toolTip: "Copy the investigation prompt and open a Codex investigation tab in your terminal."
        )
        let leaveProcessAction = PromptAction(
            title: "L. Leave \(keepText)",
            key: "l",
            result: "KEEP",
            confirmation: nil,
            toolTip: "Mark this process family as expected/allowed for \(keepText). Each future Leave doubles the quiet period (up to 60 days)."
        )
        if policy == "graceful-quit" {
            return [
                snoozeProcessAction,
                stopProcessAction,
                copyPromptAction,
                investigateAction,
                leaveProcessAction,
            ]
        }
        return [
            snoozeProcessAction,
            copyPromptAction,
            investigateAction,
            leaveProcessAction,
        ]
    }

    func setupMenuBar() {
        let mainMenu = NSMenu()
        let appMenuItem = NSMenuItem()
        mainMenu.addItem(appMenuItem)
        let appMenu = NSMenu(title: "Idle Maintenance")
        appMenu.addItem(withTitle: "About Idle Maintenance", action: nil, keyEquivalent: "")
        appMenu.addItem(NSMenuItem.separator())
        let closeItem = appMenu.addItem(withTitle: "Close Review", action: #selector(onClose), keyEquivalent: "w")
        closeItem.target = self
        appMenuItem.submenu = appMenu
        NSApp.mainMenu = mainMenu

        if statusItem == nil {
            let status = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
            status.button?.title = "🛠"
            statusItem = status
        }
        let menu = NSMenu(title: "Idle Maintenance")
        let showItem = menu.addItem(withTitle: "Show Review", action: #selector(showWindow), keyEquivalent: "")
        showItem.target = self
        menu.addItem(NSMenuItem.separator())
        for action in actions() {
            let item = menu.addItem(withTitle: action.title, action: #selector(onMenuAction(_:)), keyEquivalent: action.key)
            item.target = self
            item.representedObject = action.result
            item.toolTip = action.toolTip
            if action.result == "DELETE" { item.isEnabled = deleteEnabled }
            if action.result == "COPY" { item.isEnabled = !copyText.isEmpty }
        }
        menu.addItem(NSMenuItem.separator())
        let closeReview = menu.addItem(withTitle: "Close Review", action: #selector(onClose), keyEquivalent: "")
        closeReview.target = self
        statusItem?.menu = menu
    }

    func installKeyMonitor() {
        guard keyMonitor == nil else { return }
        keyMonitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { event in
            guard let key = event.charactersIgnoringModifiers?.lowercased() else { return event }
            if key == "\u{1b}" { self.onClose(); return nil }
            guard self.reviewState == .reviewing else { return event }
            if let action = self.actions().first(where: { $0.key == key }) {
                self.perform(action)
                return nil
            }
            return event
        }
    }

    @objc func showWindow() {
        window.deminiaturize(nil)
        window.orderFrontRegardless()
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        showWindow()
        return true
    }

    func showLoadingWindow() {
        reviewState = .loading
        let content = NSView(frame: window.contentRect(forFrameRect: window.frame))
        let label = NSTextField(labelWithString: "Loading maintenance review…")
        label.font = .systemFont(ofSize: 15, weight: .medium)
        label.alignment = .center
        label.frame = NSRect(x: 24, y: 185, width: 592, height: 24)
        content.addSubview(label)
        window.contentView = content
        window.makeKeyAndOrderFront(nil)
    }

    func severityColor(
        value: Double,
        moderate: Double,
        elevated: Double,
        critical: Double
    ) -> NSColor? {
        guard value >= moderate else { return nil }
        if value >= critical { return .systemRed }
        if value >= elevated {
            let fraction = (value - elevated) / max(critical - elevated, 0.001)
            return NSColor.systemOrange.blended(withFraction: fraction, of: .systemRed)
        }
        let fraction = (value - moderate) / max(elevated - moderate, 0.001)
        return NSColor.systemYellow.blended(withFraction: fraction, of: .systemOrange)
    }

    func severityMetrics(_ text: String, font: NSFont, baseColor: NSColor) -> NSAttributedString {
        let result = NSMutableAttributedString(
            string: text,
            attributes: [.font: font, .foregroundColor: baseColor]
        )
        let metrics: [(String, Double, Double, Double)] = [
            (#"(\d+(?:\.\d+)?)%"#, 20, 50, 90),
            (#"(\d+(?:\.\d+)?)\s+MiB/s"#, 20, 50, 100),
        ]
        let range = NSRange(text.startIndex..<text.endIndex, in: text)
        for (pattern, moderate, elevated, critical) in metrics {
            guard let expression = try? NSRegularExpression(pattern: pattern) else { continue }
            for match in expression.matches(in: text, range: range) {
                guard match.numberOfRanges > 1,
                      let valueRange = Range(match.range(at: 1), in: text),
                      let value = Double(text[valueRange]),
                      let color = severityColor(
                          value: value,
                          moderate: moderate,
                          elevated: elevated,
                          critical: critical
                      ) else { continue }
                result.addAttributes(
                    [.foregroundColor: color, .font: NSFont.monospacedDigitSystemFont(
                        ofSize: font.pointSize,
                        weight: .bold
                    )],
                    range: match.range(at: 1)
                )
            }
        }
        return result
    }

    func resolveIcon(for path: String) -> NSImage {
        let trimmed = path.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmed.isEmpty {
            let candidate = trimmed.components(separatedBy: ".app/").first.map {
                trimmed.contains(".app/") ? "\($0).app" : trimmed
            } ?? trimmed
            if FileManager.default.fileExists(atPath: candidate) {
                return NSWorkspace.shared.icon(forFile: candidate)
            }
        }
        return NSImage(named: NSImage.applicationIconName) ?? NSWorkspace.shared.icon(forFile: "/System/Library/CoreServices/Finder.app")
    }

    func setupWindow() {
        let content = NSView(frame: window.contentRect(forFrameRect: window.frame))
        window.contentView = content

        let icon = resolveIcon(for: itemPath)
        icon.size = NSSize(width: 56, height: 56)
        let image = NSImageView(frame: NSRect(x: 24, y: 300, width: 56, height: 56))
        image.image = icon
        content.addSubview(image)

        let heading = mode == "process" ? "Review sustained resource use" : "Review stale application"
        let section = NSTextField(labelWithString: heading)
        section.font = .boldSystemFont(ofSize: 13)
        section.frame = NSRect(x: 96, y: 337, width: 330, height: 20)
        content.addSubview(section)

        if pendingApprovals > 0 {
            let pending = NSTextField(labelWithString: "Approvals pending: \(pendingApprovals)")
            pending.font = .systemFont(ofSize: 11, weight: .medium)
            pending.textColor = .secondaryLabelColor
            pending.alignment = .right
            pending.frame = NSRect(x: 420, y: 337, width: 196, height: 20)
            content.addSubview(pending)
        }

        let name = NSTextField(wrappingLabelWithString: itemName)
        name.font = mode == "process" ? .monospacedSystemFont(ofSize: 17, weight: .medium) : .systemFont(ofSize: 18, weight: .medium)
        name.frame = NSRect(x: 96, y: 307, width: 520, height: 28)
        content.addSubview(name)

        let path = NSTextField(wrappingLabelWithString: itemPath)
        path.font = mode == "process" ? .monospacedSystemFont(ofSize: 10, weight: .regular) : .systemFont(ofSize: 10)
        path.textColor = .secondaryLabelColor
        path.frame = NSRect(x: 96, y: 271, width: 520, height: 34)
        path.isSelectable = true
        content.addSubview(path)

        var detailTop: CGFloat = 255
        if mode == "process", !headlineText.isEmpty {
            let headline = NSTextField(wrappingLabelWithString: headlineText)
            let headlineFont = NSFont.boldSystemFont(ofSize: 16)
            headline.attributedStringValue = severityMetrics(
                headlineText,
                font: headlineFont,
                baseColor: .labelColor
            )
            headline.alignment = .center
            headline.frame = NSRect(x: 24, y: 229, width: 592, height: 26)
            content.addSubview(headline)
            detailTop = 222
        }

        let detail = NSTextField(wrappingLabelWithString: detailText)
        let detailFont = NSFont.systemFont(ofSize: 11)
        detail.attributedStringValue = mode == "process"
            ? severityMetrics(detailText, font: detailFont, baseColor: .secondaryLabelColor)
            : NSAttributedString(
                string: detailText,
                attributes: [.font: detailFont, .foregroundColor: NSColor.secondaryLabelColor]
            )
        detail.alignment = .center
        detail.isSelectable = true
        detail.frame = NSRect(x: 24, y: 121, width: 592, height: max(54, detailTop - 121))
        content.addSubview(detail)

        let feedback = NSTextField(labelWithString: "")
        feedback.font = .systemFont(ofSize: 11, weight: .medium)
        feedback.alignment = .center
        feedback.lineBreakMode = .byTruncatingTail
        feedback.frame = NSRect(x: 24, y: 92, width: 592, height: 18)
        content.addSubview(feedback)
        feedbackLabel = feedback
        persistentFeedbackText = ""

        let helpText = mode == "process"
            ? "Hover a button for details • Use a highlighted letter; C copies without closing; Escape closes."
            : "Hover a button for details • Use a highlighted letter; Escape closes."
        let help = NSTextField(labelWithString: helpText)
        help.font = .systemFont(ofSize: 11)
        help.alignment = .center
        help.frame = NSRect(x: 24, y: 70, width: 592, height: 18)
        content.addSubview(help)

        let values = actions()
        let spacing: CGFloat = 8
        let totalWidth: CGFloat = 592
        let width = (totalWidth - spacing * CGFloat(values.count - 1)) / CGFloat(values.count)
        for (index, action) in values.enumerated() {
            let button = ActionButton(title: action.title, target: self, action: #selector(onButton(_:)))
            button.frame = NSRect(x: 24 + CGFloat(index) * (width + spacing), y: 25, width: width, height: 34)
            button.result = action.result
            button.toolTip = action.toolTip
            button.hoverDescription = action.toolTip
            button.onHoverChange = { [weak self] text in
                guard let self = self, self.reviewState == .reviewing else { return }
                self.feedbackLabel?.stringValue = text ?? self.persistentFeedbackText
            }
            if action.result == "DELETE" { button.isEnabled = deleteEnabled }
            if action.result == "COPY" { button.isEnabled = !copyText.isEmpty }
            content.addSubview(button)
        }

        reviewState = .reviewing
        transitionGeneration += 1
        canCloseOnUnfocus = false
        window.orderFrontRegardless()
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        DispatchQueue.main.asyncAfter(deadline: .now() + 1) {
            self.canCloseOnUnfocus = true
        }
    }

    func apply(_ payload: ReviewPayload) {
        guard !didFinish else { return }
        itemName = payload.name
        itemPath = payload.path
        closeOnUnfocus = payload.closeOnUnfocus ?? false
        mode = payload.mode ?? "app"
        detailText = payload.detail ?? ""
        snoozeHours = payload.snoozeHours ?? (mode == "process" ? 24 : 720)
        keepDays = payload.keepDays ?? (mode == "process" ? 1 : 60)
        policy = payload.policy ?? "review-only"
        copyText = payload.copyText ?? ""
        pendingApprovals = max(0, payload.pending ?? 0)
        headlineText = payload.headline ?? ""
        deleteEnabled = !detailText.contains("delete disabled")
        setupMenuBar()
        setupWindow()
    }

    func setActionControlsEnabled(_ enabled: Bool) {
        window.contentView?.subviews.compactMap { $0 as? ActionButton }.forEach { button in
            button.isEnabled = enabled && (button.result != "DELETE" || deleteEnabled)
        }
        statusItem?.menu?.items.forEach { item in
            guard item.representedObject is String else { return }
            item.isEnabled = enabled
        }
    }

    func beginTransition() {
        reviewState = .transitioning
        transitionGeneration += 1
        let generation = transitionGeneration
        setActionControlsEnabled(false)
        feedbackLabel?.stringValue = "Preparing next review… Escape or Command-W remains available."
        DispatchQueue.main.asyncAfter(deadline: .now() + 2) {
            guard !self.didFinish,
                  self.reviewState == .transitioning,
                  self.transitionGeneration == generation else { return }
            self.feedbackLabel?.stringValue = "Next review is delayed. Press Escape or Command-W to close."
        }
    }

    func startSessionReader() {
        DispatchQueue.global(qos: .userInitiated).async {
            while let line = readLine(strippingNewline: true) {
                if line.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty { continue }
                guard let data = line.data(using: .utf8) else { continue }
                do {
                    let payload = try JSONDecoder().decode(ReviewPayload.self, from: data)
                    DispatchQueue.main.async {
                        self.apply(payload)
                    }
                } catch {
                    continue
                }
            }
            DispatchQueue.main.async {
                if !self.didFinish {
                    self.didFinish = true
                    NSApp.terminate(nil)
                }
            }
        }
    }

    func copyInvestigationPrompt() {
        guard !copyText.isEmpty else {
            setPersistentFeedback("No investigation prompt is available.")
            return
        }
        let pasteboard = NSPasteboard.general
        pasteboard.clearContents()
        if pasteboard.setString(copyText, forType: .string) {
            setPersistentFeedback("Copied the Investigate prompt.")
        } else {
            setPersistentFeedback("Could not copy the Investigate prompt.")
        }
    }

    func openCurrentApp() {
        guard mode != "process" else { return }
        canCloseOnUnfocus = false
        let opened = NSWorkspace.shared.open(URL(fileURLWithPath: itemPath))
        if opened {
            setPersistentFeedback("Opened—choose Keep, Snooze, or Move to Trash.")
        } else {
            setPersistentFeedback("Could not open this application; choose Keep, Snooze, or Move to Trash.")
            canCloseOnUnfocus = true
        }
    }

    func perform(_ action: PromptAction) {
        guard reviewState == .reviewing else { return }
        if action.result == "DELETE" && !deleteEnabled { return }
        if action.result == "COPY" {
            copyInvestigationPrompt()
            return
        }
        if action.result == "TRY" && mode != "process" {
            openCurrentApp()
            return
        }
        if action.result == "INVESTIGATE" && !copyText.isEmpty {
            let pasteboard = NSPasteboard.general
            pasteboard.clearContents()
            _ = pasteboard.setString(copyText, forType: .string)
        }
        if let confirmation = action.confirmation {
            let alert = NSAlert()
            alert.alertStyle = action.result == "DELETE" ? .critical : .warning
            alert.messageText = confirmation
            alert.informativeText = action.result == "DELETE"
                ? "The application will be queued, revalidated, moved to Trash, and recorded in the deletion ledger."
                : "The process identity will be revalidated before a graceful stop signal (SIGTERM) is sent."
            alert.addButton(withTitle: "Cancel")
            alert.addButton(withTitle: action.result == "DELETE" ? "Move to Trash" : "Stop Process")
            guard alert.runModal() == .alertSecondButtonReturn else { return }
        }
        finish(action.result)
    }

    @objc func onButton(_ sender: ActionButton) {
        guard let action = actions().first(where: { $0.result == sender.result }) else { return }
        perform(action)
    }

    @objc func onMenuAction(_ sender: NSMenuItem) {
        guard let result = sender.representedObject as? String,
              let action = actions().first(where: { $0.result == result }) else { return }
        perform(action)
    }

    @objc func onClose() { finish("QUIT") }

    func emit(_ result: String) {
        guard let data = "\(result)\n".data(using: .utf8) else { return }
        FileHandle.standardOutput.write(data)
        fflush(stdout)
    }

    func finish(_ result: String) {
        guard !didFinish else {
            window.orderOut(nil)
            statusItem = nil
            NSApp.terminate(nil)
            return
        }
        if result == "QUIT" {
            didFinish = true
            window.orderOut(nil)
            statusItem = nil
            emit(result)
            NSApp.terminate(nil)
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.15) {
                Foundation.exit(0)
            }
            return
        }
        guard reviewState == .reviewing else { return }
        if sessionMode && result != "QUIT" && pendingApprovals != 1 {
            beginTransition()
            emit(result)
            return
        }
        didFinish = true
        window.orderOut(nil)
        statusItem = nil
        emit(result)
        NSApp.terminate(nil)
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.15) {
            Foundation.exit(0)
        }
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        sender.orderOut(nil)
        finish("QUIT")
        return true
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        return didFinish
    }

    func windowDidResignKey(_ notification: Notification) {
        // Keep the review window open across focus changes; never auto-close on unfocus.
    }
}

struct IdleStateSnapshot: Encodable {
    let idle_seconds: Double
    let screen_locked: Bool
    let display_asleep: Bool
    let on_console: Bool
    let prevent_display_sleep: Bool
    let display_sleep_blockers: [String]
    let frontmost_app: String
    let frontmost_fullscreen: Bool
}

struct BatchTrashRequestItem: Decodable {
    let app_path: String
    let dest_path: String?
}

struct BatchTrashResultItem: Encodable {
    let app_path: String
    let ok: Bool
    let method: String
    let trash_path: String
    let error: String
}

struct BatchTrashResponse: Encodable {
    let results: [BatchTrashResultItem]
}

struct BatchReviewItem: Decodable {
    let name: String
    let path: String
    let detail: String?
    let shortDetail: String?
    let keepDays: Double?
    let snoozeHours: Double?
    let deleteEnabled: Bool?
    let requiresAdmin: Bool?
    let leftoverSummary: String?
}

struct BatchReviewPayload: Decodable {
    let title: String?
    let snoozeHours: Double?
    let items: [BatchReviewItem]
}

struct BatchReviewResponse: Encodable {
    let cancelled: Bool
    let decisions: [String: String]
}

func emitJSON<T: Encodable>(_ value: T) {
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.sortedKeys]
    guard let data = try? encoder.encode(value) else { return }
    FileHandle.standardOutput.write(data)
    if let newline = "\n".data(using: .utf8) {
        FileHandle.standardOutput.write(newline)
    }
    fflush(stdout)
}

func readBoolValue(_ raw: Any?, defaultValue: Bool) -> Bool {
    if let value = raw as? Bool { return value }
    if let value = raw as? NSNumber { return value.intValue != 0 }
    if let value = raw as? Int { return value != 0 }
    return defaultValue
}

func detectDisplaySleepBlockers() -> (preventDisplaySleep: Bool, blockers: [String]) {
    let ignoredKeepAwake: Set<String> = [
        "caffeinate",
        "amphetamine",
        "keepingyouawake",
        "caffeine",
        "powerd",
    ]
    var unmanagedByProc: Unmanaged<CFDictionary>?
    let byProcResult = IOPMCopyAssertionsByProcess(&unmanagedByProc)
    if byProcResult == kIOReturnSuccess,
       let raw = unmanagedByProc?.takeRetainedValue() as? [NSNumber: [[String: Any]]] {
        var blockers: [String] = []
        var seen: Set<String> = []
        for (_, items) in raw {
            for item in items {
                let assertType = (item["AssertType"] as? String) ?? ""
                if assertType != "PreventUserIdleDisplaySleep" && assertType != "NoDisplaySleepAssertion" {
                    continue
                }
                let procName = ((item["Process Name"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                let label = procName.isEmpty ? ((item["AssertName"] as? String) ?? "unknown") : procName
                let key = label.lowercased()
                if !seen.contains(key) {
                    seen.insert(key)
                    blockers.append(label)
                }
            }
        }
        let nonIgnored = blockers.filter { !ignoredKeepAwake.contains($0.lowercased()) }
        return (!nonIgnored.isEmpty, blockers.sorted())
    }
    var unmanagedStatus: Unmanaged<CFDictionary>?
    let result = IOPMCopyAssertionsStatus(&unmanagedStatus)
    guard result == kIOReturnSuccess,
          let status = unmanagedStatus?.takeRetainedValue() as? [String: Any] else {
        return (false, [])
    }
    for key in ["PreventUserIdleDisplaySleep", "NoDisplaySleepAssertion"] {
        if let count = status[key] as? NSNumber, count.intValue > 0 {
            return (true, ["system"])
        }
    }
    return (false, [])
}

func activeCGDisplayBounds() -> [CGRect] {
    var count: UInt32 = 0
    guard CGGetActiveDisplayList(0, nil, &count) == .success, count > 0 else {
        return []
    }
    var displays = [CGDirectDisplayID](repeating: 0, count: Int(count))
    guard CGGetActiveDisplayList(count, &displays, &count) == .success else {
        return []
    }
    return displays.prefix(Int(count)).map { CGDisplayBounds($0) }
}

func detectFrontmostFullscreen(frontmostPid: pid_t, frontmostBundleId: String) -> Bool {
    guard frontmostPid > 0 else { return false }
    let ignoredBundles: Set<String> = [
        "com.apple.finder",
        "com.apple.dock",
        "com.apple.loginwindow",
        "com.apple.notificationcenterui",
    ]
    if ignoredBundles.contains(frontmostBundleId.lowercased()) {
        return false
    }
    let displayBounds = activeCGDisplayBounds()
    guard !displayBounds.isEmpty else { return false }
    guard let windowList = CGWindowListCopyWindowInfo(
        [.optionOnScreenOnly, .excludeDesktopElements],
        kCGNullWindowID
    ) as? [[String: Any]] else {
        return false
    }
    let tolerance: CGFloat = 2.0
    for info in windowList {
        guard let ownerPid = info[kCGWindowOwnerPID as String] as? NSNumber,
              ownerPid.int32Value == frontmostPid else {
            continue
        }
        let layer = (info[kCGWindowLayer as String] as? NSNumber)?.intValue ?? 0
        if layer != 0 { continue }
        guard let boundsDict = info[kCGWindowBounds as String] as? [String: Any],
              let bounds = CGRect(dictionaryRepresentation: boundsDict as CFDictionary) else {
            continue
        }
        for display in displayBounds {
            guard display.width > 0, display.height > 0 else { continue }
            let matchesOrigin = abs(bounds.origin.x - display.origin.x) <= tolerance
                && abs(bounds.origin.y - display.origin.y) <= tolerance
            let matchesSize = abs(bounds.width - display.width) <= tolerance
                && abs(bounds.height - display.height) <= tolerance
            if matchesOrigin && matchesSize {
                return true
            }
        }
    }
    return false
}

func runIdleStateCommand() -> Never {
    let anyEvent = CGEventType(rawValue: ~0)!
    let idleSeconds = max(0.0, CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: anyEvent))
    let displayAsleep = CGDisplayIsAsleep(CGMainDisplayID()) != 0
    let sessionDict = (CGSessionCopyCurrentDictionary() as? [String: Any]) ?? [:]
    let screenLocked = readBoolValue(sessionDict["CGSSessionScreenIsLocked"], defaultValue: false)
    let onConsole = readBoolValue(sessionDict["kCGSSessionOnConsoleKey"], defaultValue: true)
    let displaySleep = detectDisplaySleepBlockers()
    let frontApp = NSWorkspace.shared.frontmostApplication
    let frontName = frontApp?.localizedName ?? frontApp?.bundleIdentifier ?? ""
    let frontBundleId = frontApp?.bundleIdentifier ?? ""
    let frontPid = frontApp?.processIdentifier ?? 0
    let frontFullscreen = detectFrontmostFullscreen(frontmostPid: frontPid, frontmostBundleId: frontBundleId)

    let snapshot = IdleStateSnapshot(
        idle_seconds: idleSeconds,
        screen_locked: screenLocked,
        display_asleep: displayAsleep,
        on_console: onConsole,
        prevent_display_sleep: displaySleep.preventDisplaySleep,
        display_sleep_blockers: displaySleep.blockers,
        frontmost_app: frontName,
        frontmost_fullscreen: frontFullscreen
    )
    emitJSON(snapshot)
    Foundation.exit(0)
}

func shellSingleQuote(_ value: String) -> String {
    return "'" + value.replacingOccurrences(of: "'", with: "'\"'\"'") + "'"
}

func appleScriptStringLiteral(_ value: String) -> String {
    let escaped = value
        .replacingOccurrences(of: "\\", with: "\\\\")
        .replacingOccurrences(of: "\"", with: "\\\"")
    return "\"\(escaped)\""
}

func uniqueTrashDestination(for appPath: String, requestedDest: String?) -> String {
    let fm = FileManager.default
    let trashDir = fm.homeDirectoryForCurrentUser.appendingPathComponent(".Trash").path
    let baseName = URL(fileURLWithPath: appPath).lastPathComponent
    var candidate = (requestedDest?.isEmpty == false)
        ? requestedDest!
        : (trashDir as NSString).appendingPathComponent(baseName)
    if fm.fileExists(atPath: candidate) {
        let suffix = UUID().uuidString.prefix(8).lowercased()
        candidate = (trashDir as NSString).appendingPathComponent("\(baseName)_\(suffix)")
    }
    return candidate
}

let sudoAuthMarker = "__IDLE_MAINT_AUTH_OK__"

func pamFileEnablesTouchID(
    _ serviceName: String,
    pamDir: String = "/etc/pam.d",
    visited: inout Set<String>
) -> Bool {
    guard visited.insert(serviceName).inserted else { return false }
    let path = (pamDir as NSString).appendingPathComponent(serviceName)
    guard let content = try? String(contentsOfFile: path, encoding: .utf8) else {
        return false
    }
    for rawLine in content.components(separatedBy: .newlines) {
        let trimmed = rawLine.trimmingCharacters(in: .whitespaces)
        if trimmed.isEmpty || trimmed.hasPrefix("#") { continue }
        let tokens = trimmed.split(whereSeparator: { $0.isWhitespace }).map(String.init)
        guard tokens.count >= 3 else { continue }
        let facility = tokens[0].lowercased()
        guard facility == "auth" || facility == "-auth" else { continue }
        let control = tokens[1].lowercased()
        let module = tokens[2]
        if control == "include" {
            if pamFileEnablesTouchID(module, pamDir: pamDir, visited: &visited) {
                return true
            }
            continue
        }
        let moduleBase = URL(fileURLWithPath: module).lastPathComponent.lowercased()
        if moduleBase.hasPrefix("pam_tid.so") || moduleBase.hasPrefix("pam_watchid.so") {
            return true
        }
    }
    return false
}

func sudoTouchIDConfigured(pamDir: String = "/etc/pam.d") -> Bool {
    var visited = Set<String>()
    return pamFileEnablesTouchID("sudo", pamDir: pamDir, visited: &visited)
}

func biometricOrCompanionAuthAvailable() -> Bool {
    let context = LAContext()
    var error: NSError?
    if #available(macOS 15.0, *) {
        if context.canEvaluatePolicy(.deviceOwnerAuthenticationWithBiometricsOrCompanion, error: &error) {
            return true
        }
    } else {
        if context.canEvaluatePolicy(.deviceOwnerAuthenticationWithBiometricsOrWatch, error: &error) {
            return true
        }
    }
    error = nil
    return context.canEvaluatePolicy(.deviceOwnerAuthenticationWithBiometrics, error: &error)
}

func runDetachedProcess(executable: String, arguments: [String]) -> (exitCode: Int32, stdout: String, stderr: String) {
    var stdoutPipe: [Int32] = [0, 0]
    var stderrPipe: [Int32] = [0, 0]
    guard pipe(&stdoutPipe) == 0 else {
        return (-1, "", "failed to create stdout pipe")
    }
    guard pipe(&stderrPipe) == 0 else {
        close(stdoutPipe[0])
        close(stdoutPipe[1])
        return (-1, "", "failed to create stderr pipe")
    }
    let devNull = open("/dev/null", O_RDONLY)
    if devNull < 0 {
        close(stdoutPipe[0])
        close(stdoutPipe[1])
        close(stderrPipe[0])
        close(stderrPipe[1])
        return (-1, "", "failed to open /dev/null")
    }

    var fileActions: posix_spawn_file_actions_t?
    posix_spawn_file_actions_init(&fileActions)
    posix_spawn_file_actions_adddup2(&fileActions, devNull, STDIN_FILENO)
    posix_spawn_file_actions_adddup2(&fileActions, stdoutPipe[1], STDOUT_FILENO)
    posix_spawn_file_actions_adddup2(&fileActions, stderrPipe[1], STDERR_FILENO)
    posix_spawn_file_actions_addclose(&fileActions, devNull)
    posix_spawn_file_actions_addclose(&fileActions, stdoutPipe[0])
    posix_spawn_file_actions_addclose(&fileActions, stdoutPipe[1])
    posix_spawn_file_actions_addclose(&fileActions, stderrPipe[0])
    posix_spawn_file_actions_addclose(&fileActions, stderrPipe[1])

    var spawnAttr: posix_spawnattr_t?
    posix_spawnattr_init(&spawnAttr)
    posix_spawnattr_setflags(&spawnAttr, Int16(POSIX_SPAWN_SETSID))

    let fullArgs = [executable] + arguments
    let cArgs: [UnsafeMutablePointer<CChar>?] = fullArgs.map { strdup($0) } + [nil]
    let envEntries: [String] = ProcessInfo.processInfo.environment
        .filter { $0.key != "SUDO_ASKPASS" }
        .map { "\($0.key)=\($0.value)" }
    let cEnv: [UnsafeMutablePointer<CChar>?] = envEntries.map { strdup($0) } + [nil]

    var pid: pid_t = 0
    let spawnResult = posix_spawn(&pid, executable, &fileActions, &spawnAttr, cArgs, cEnv)

    posix_spawn_file_actions_destroy(&fileActions)
    posix_spawnattr_destroy(&spawnAttr)
    for ptr in cArgs { if let p = ptr { free(p) } }
    for ptr in cEnv { if let p = ptr { free(p) } }
    close(devNull)
    close(stdoutPipe[1])
    close(stderrPipe[1])

    guard spawnResult == 0 else {
        close(stdoutPipe[0])
        close(stderrPipe[0])
        return (-1, "", "posix_spawn failed with error \(spawnResult)")
    }

    let stdoutHandle = FileHandle(fileDescriptor: stdoutPipe[0], closeOnDealloc: true)
    let stderrHandle = FileHandle(fileDescriptor: stderrPipe[0], closeOnDealloc: true)
    var stdoutData = Data()
    var stderrData = Data()
    let group = DispatchGroup()

    group.enter()
    DispatchQueue.global(qos: .userInitiated).async {
        stdoutData = stdoutHandle.readDataToEndOfFile()
        group.leave()
    }
    group.enter()
    DispatchQueue.global(qos: .userInitiated).async {
        stderrData = stderrHandle.readDataToEndOfFile()
        group.leave()
    }
    group.wait()

    var status: Int32 = 0
    while waitpid(pid, &status, 0) < 0 && errno == EINTR {}
    let exitCode: Int32 = ((status & 0x7f) == 0) ? ((status >> 8) & 0xff) : -1
    let stdoutText = String(data: stdoutData, encoding: .utf8) ?? ""
    let stderrText = String(data: stderrData, encoding: .utf8) ?? ""
    return (exitCode, stdoutText, stderrText)
}

func runBatchMoveWithSudoTouchID(
    pairs: [(appPath: String, destPath: String)]
) -> (authSucceeded: Bool, exitCode: Int32, errorMessage: String) {
    guard sudoTouchIDConfigured() && biometricOrCompanionAuthAvailable() else {
        return (false, -1, "")
    }
    let script = """
    printf '\(sudoAuthMarker)\\n'
    rc=0
    while [ "$#" -ge 2 ]; do
      /bin/mkdir -p -- "$(/usr/bin/dirname -- "$2")" && /bin/mv -- "$1" "$2" || rc=1
      shift 2
    done
    exit "$rc"
    """
    var args: [String] = ["--", "/bin/sh", "-c", script, "_"]
    for pair in pairs {
        args.append(pair.appPath)
        args.append(pair.destPath)
    }
    let result = runDetachedProcess(executable: "/usr/bin/sudo", arguments: args)
    let authSucceeded = result.stdout.contains(sudoAuthMarker)
    let err = result.stderr.trimmingCharacters(in: .whitespacesAndNewlines)
    return (authSucceeded, result.exitCode, err)
}

func runBatchTrashCommand() -> Never {
    let inputData = FileHandle.standardInput.readDataToEndOfFile()
    guard let requests = try? JSONDecoder().decode([BatchTrashRequestItem].self, from: inputData) else {
        emitJSON(BatchTrashResponse(results: []))
        Foundation.exit(1)
    }

    let fm = FileManager.default
    var resultsByPath: [String: BatchTrashResultItem] = [:]
    var needsAdmin: [(appPath: String, destPath: String)] = []

    for item in requests {
        let appPath = item.app_path
        if !fm.fileExists(atPath: appPath) {
            resultsByPath[appPath] = BatchTrashResultItem(
                app_path: appPath,
                ok: true,
                method: "missing-app",
                trash_path: "",
                error: ""
            )
            continue
        }
        var resultingURL: NSURL?
        do {
            try fm.trashItem(at: URL(fileURLWithPath: appPath), resultingItemURL: &resultingURL)
            resultsByPath[appPath] = BatchTrashResultItem(
                app_path: appPath,
                ok: true,
                method: "trashed",
                trash_path: resultingURL?.path ?? uniqueTrashDestination(for: appPath, requestedDest: item.dest_path),
                error: ""
            )
        } catch {
            let destPath = uniqueTrashDestination(for: appPath, requestedDest: item.dest_path)
            needsAdmin.append((appPath: appPath, destPath: destPath))
        }
    }

    if !needsAdmin.isEmpty {
        let sudoAttempt = runBatchMoveWithSudoTouchID(pairs: needsAdmin)
        var errorMessage = sudoAttempt.errorMessage

        if !sudoAttempt.authSucceeded {
            let remaining = needsAdmin.filter { fm.fileExists(atPath: $0.appPath) }
            if !remaining.isEmpty {
                let trashDir = fm.homeDirectoryForCurrentUser.appendingPathComponent(".Trash").path
                var commands: [String] = ["mkdir -p \(shellSingleQuote(trashDir))"]
                for pair in remaining {
                    commands.append("mv -- \(shellSingleQuote(pair.appPath)) \(shellSingleQuote(pair.destPath))")
                }
                let shellCmd = commands.joined(separator: " && ")
                let scriptSource = "do shell script \(appleScriptStringLiteral(shellCmd)) with administrator privileges"
                var scriptError: NSDictionary?
                let appleScript = NSAppleScript(source: scriptSource)
                _ = appleScript?.executeAndReturnError(&scriptError)
                errorMessage = (scriptError?[NSAppleScript.errorMessage] as? String) ?? ""
            }
        }

        for pair in needsAdmin {
            let moved = !fm.fileExists(atPath: pair.appPath) && fm.fileExists(atPath: pair.destPath)
            if moved {
                resultsByPath[pair.appPath] = BatchTrashResultItem(
                    app_path: pair.appPath,
                    ok: true,
                    method: "admin-trash",
                    trash_path: pair.destPath,
                    error: ""
                )
            } else {
                resultsByPath[pair.appPath] = BatchTrashResultItem(
                    app_path: pair.appPath,
                    ok: false,
                    method: "admin-trash",
                    trash_path: "",
                    error: errorMessage.isEmpty ? "privileged move did not complete" : errorMessage
                )
            }
        }
    }

    let orderedResults = requests.map { item in
        resultsByPath[item.app_path] ?? BatchTrashResultItem(
            app_path: item.app_path,
            ok: false,
            method: "unknown",
            trash_path: "",
            error: "unprocessed"
        )
    }
    emitJSON(BatchTrashResponse(results: orderedResults))
    Foundation.exit(0)
}

final class BatchAppRowView: NSView {
    let rowIndex: Int
    let item: BatchReviewItem
    let defaultSnoozeHours: Double
    var onSelectRow: ((Int) -> Void)?
    var onDecisionChanged: ((Int, String?) -> Void)?
    var onOpenApp: ((Int) -> Void)?

    private let selectionBg = NSBox()
    private let segmented = NSSegmentedControl()
    private let statePill = NSTextField(labelWithString: "")
    private var currentDecision: String?

    init(frame: NSRect, index: Int, item: BatchReviewItem, defaultSnoozeHours: Double = 720) {
        self.rowIndex = index
        self.item = item
        self.defaultSnoozeHours = defaultSnoozeHours
        super.init(frame: frame)
        setupView()
    }

    required init?(coder: NSCoder) {
        fatalError("init(coder:) has not been implemented")
    }

    private func setupView() {
        wantsLayer = true
        selectionBg.boxType = .custom
        selectionBg.cornerRadius = 8
        selectionBg.borderWidth = 1
        selectionBg.borderColor = .clear
        selectionBg.fillColor = .clear
        selectionBg.frame = bounds.insetBy(dx: 4, dy: 3)
        selectionBg.autoresizingMask = [.width, .height]
        addSubview(selectionBg)

        let icon = FileManager.default.fileExists(atPath: item.path)
            ? NSWorkspace.shared.icon(forFile: item.path)
            : (NSImage(named: NSImage.applicationIconName) ?? NSWorkspace.shared.icon(forFile: "/System/Library/CoreServices/Finder.app"))
        icon.size = NSSize(width: 36, height: 36)
        let imageView = NSImageView(frame: NSRect(x: 14, y: 18, width: 36, height: 36))
        imageView.image = icon
        addSubview(imageView)

        let deleteEnabled = item.deleteEnabled ?? true
        let requiresAdmin = item.requiresAdmin ?? false

        var titleText = item.name
        if requiresAdmin && deleteEnabled {
            titleText += "  [Auth]"
        } else if !deleteEnabled {
            titleText += "  [Delete disabled]"
        }
        let nameLabel = NSTextField(labelWithString: titleText)
        nameLabel.font = .systemFont(ofSize: 13.5, weight: .semibold)
        nameLabel.lineBreakMode = .byTruncatingTail
        nameLabel.frame = NSRect(x: 60, y: 40, width: 340, height: 20)
        nameLabel.autoresizingMask = [.width]
        addSubview(nameLabel)

        let subtitleText = (item.shortDetail?.isEmpty == false ? item.shortDetail! : (item.detail ?? item.path))
        let detailLabel = NSTextField(labelWithString: subtitleText)
        detailLabel.font = .systemFont(ofSize: 11)
        detailLabel.textColor = .secondaryLabelColor
        detailLabel.lineBreakMode = .byTruncatingTail
        detailLabel.frame = NSRect(x: 60, y: 20, width: 350, height: 17)
        detailLabel.autoresizingMask = [.width]
        addSubview(detailLabel)

        let leftoverText = item.leftoverSummary ?? ""
        if !leftoverText.isEmpty {
            let leftoverLabel = NSTextField(labelWithString: leftoverText)
            leftoverLabel.font = .systemFont(ofSize: 10)
            leftoverLabel.textColor = .tertiaryLabelColor
            leftoverLabel.lineBreakMode = .byTruncatingTail
            leftoverLabel.frame = NSRect(x: 60, y: 6, width: 350, height: 14)
            leftoverLabel.autoresizingMask = [.width]
            addSubview(leftoverLabel)
        } else {
            let pathLabel = NSTextField(labelWithString: item.path)
            pathLabel.font = .systemFont(ofSize: 10)
            pathLabel.textColor = .tertiaryLabelColor
            pathLabel.lineBreakMode = .byTruncatingMiddle
            pathLabel.frame = NSRect(x: 60, y: 6, width: 350, height: 14)
            pathLabel.autoresizingMask = [.width]
            addSubview(pathLabel)
        }

        let tooltipLines = [item.path, item.detail ?? "", leftoverText].filter { !$0.isEmpty }
        self.toolTip = tooltipLines.joined(separator: "\n")

        let openBtn = NSButton(title: "Open", target: self, action: #selector(onOpenClicked))
        openBtn.bezelStyle = .rounded
        openBtn.controlSize = .small
        openBtn.toolTip = "Launch \(item.name) now to inspect it without closing this review window."
        openBtn.frame = NSRect(x: bounds.width - 310, y: 24, width: 52, height: 24)
        openBtn.autoresizingMask = [.minXMargin]
        addSubview(openBtn)

        let keepDaysVal = Int((item.keepDays ?? 60).rounded())
        let keepText = formatDayDuration(item.keepDays ?? 60)
        let snoozeText = formatHourDuration(item.snoozeHours ?? defaultSnoozeHours)
        segmented.segmentCount = 3
        segmented.trackingMode = .selectOne
        segmented.setLabel("K Keep (\(keepDaysVal)d)", forSegment: 0)
        segmented.setLabel("S Snooze", forSegment: 1)
        segmented.setLabel("T Trash", forSegment: 2)
        segmented.setToolTip(
            "Mark \(item.name) as intentionally kept and hide it for \(keepText). Each future Keep doubles the quiet period (up to 365 days).",
            forSegment: 0
        )
        segmented.setToolTip(
            "Ask again after \(snoozeText) without marking \(item.name) as kept (the snooze delay stays fixed).",
            forSegment: 1
        )
        segmented.setToolTip(
            deleteEnabled
                ? "Queue \(item.name) to move to Trash when you click Apply (with restore-source tracking and deletion ledger)."
                : "Move to Trash is disabled for \(item.name) because no restore source is known.",
            forSegment: 2
        )
        segmented.setEnabled(deleteEnabled, forSegment: 2)
        segmented.setWidth(92, forSegment: 0)
        segmented.setWidth(74, forSegment: 1)
        segmented.setWidth(70, forSegment: 2)
        segmented.target = self
        segmented.action = #selector(onSegmentChanged)
        segmented.frame = NSRect(x: bounds.width - 252, y: 22, width: 242, height: 28)
        segmented.autoresizingMask = [.minXMargin]
        addSubview(segmented)

        statePill.font = .systemFont(ofSize: 10, weight: .semibold)
        statePill.alignment = .right
        statePill.frame = NSRect(x: bounds.width - 252, y: 5, width: 238, height: 14)
        statePill.autoresizingMask = [.minXMargin]
        addSubview(statePill)
    }

    func setSelected(_ selected: Bool) {
        if selected {
            selectionBg.fillColor = NSColor.controlAccentColor.withAlphaComponent(0.12)
            selectionBg.borderColor = NSColor.controlAccentColor.withAlphaComponent(0.55)
        } else {
            selectionBg.fillColor = .clear
            selectionBg.borderColor = NSColor.separatorColor.withAlphaComponent(0.25)
        }
    }

    func setDecision(_ decision: String?) {
        currentDecision = decision
        switch decision {
        case "KEEP":
            segmented.selectedSegment = 0
            statePill.stringValue = "Will Keep"
            statePill.textColor = .systemGreen
        case "SNOOZE":
            segmented.selectedSegment = 1
            statePill.stringValue = "Will Snooze"
            statePill.textColor = .systemBlue
        case "DELETE":
            segmented.selectedSegment = 2
            statePill.stringValue = (item.requiresAdmin ?? false) ? "Will Trash (batch auth)" : "Will Trash"
            statePill.textColor = .systemRed
        default:
            segmented.selectedSegment = -1
            statePill.stringValue = ""
        }
    }

    override func mouseDown(with event: NSEvent) {
        onSelectRow?(rowIndex)
        super.mouseDown(with: event)
    }

    @objc private func onOpenClicked() {
        onSelectRow?(rowIndex)
        onOpenApp?(rowIndex)
    }

    @objc private func onSegmentChanged() {
        onSelectRow?(rowIndex)
        let chosen: String?
        switch segmented.selectedSegment {
        case 0: chosen = "KEEP"
        case 1: chosen = "SNOOZE"
        case 2: chosen = (item.deleteEnabled ?? true) ? "DELETE" : nil
        default: chosen = nil
        }
        if chosen == currentDecision {
            setDecision(nil)
            onDecisionChanged?(rowIndex, nil)
        } else {
            setDecision(chosen)
            onDecisionChanged?(rowIndex, chosen)
        }
    }
}

final class BatchReviewApp: NSObject, NSApplicationDelegate, NSWindowDelegate {
    let payload: BatchReviewPayload
    var decisions: [String: String] = [:]
    var selectedIndex = 0
    var rowViews: [BatchAppRowView] = []
    var summaryLabel: NSTextField?
    var applyButton: NSButton?
    var statusItem: NSStatusItem?
    var alwaysOnTopItem: NSMenuItem?
    var keepOnTop = true
    var keyMonitor: Any?
    var didFinish = false

    let window: KeyablePanel

    init(payload: BatchReviewPayload) {
        self.payload = payload
        let height = min(580, max(280, 160 + payload.items.count * 74))
        let panel = KeyablePanel(
            contentRect: NSRect(x: 0, y: 0, width: 780, height: height),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        panel.isFloatingPanel = true
        panel.hidesOnDeactivate = false
        panel.becomesKeyOnlyIfNeeded = false
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        panel.minSize = NSSize(width: 680, height: 260)
        self.window = panel
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        window.title = "Idle Maintenance"
        window.center()
        window.isReleasedWhenClosed = false
        window.hidesOnDeactivate = false
        window.level = keepOnTop ? .floating : .normal
        window.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        window.delegate = self
        setupMenuBar()
        setupUI()
        installKeyMonitor()
        showWindow()
    }

    private func setupMenuBar() {
        let mainMenu = NSMenu()
        let appMenuItem = NSMenuItem()
        mainMenu.addItem(appMenuItem)
        let appMenu = NSMenu(title: "Idle Maintenance")
        let showMenuItem = appMenu.addItem(withTitle: "Show Review", action: #selector(showWindow), keyEquivalent: "")
        showMenuItem.target = self
        let closeItem = appMenu.addItem(withTitle: "Close Review", action: #selector(onCancel), keyEquivalent: "w")
        closeItem.target = self
        appMenuItem.submenu = appMenu
        NSApp.mainMenu = mainMenu

        if statusItem == nil {
            let status = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
            status.button?.title = "🛠"
            status.button?.toolTip = "Idle Maintenance Review"
            statusItem = status
        }
        let menu = NSMenu(title: "Idle Maintenance")
        let showItem = menu.addItem(withTitle: "Show Review", action: #selector(showWindow), keyEquivalent: "")
        showItem.target = self
        let pinItem = menu.addItem(withTitle: "Keep Window on Top", action: #selector(onToggleAlwaysOnTop), keyEquivalent: "")
        pinItem.target = self
        pinItem.state = keepOnTop ? .on : .off
        alwaysOnTopItem = pinItem
        menu.addItem(NSMenuItem.separator())
        let applyItem = menu.addItem(withTitle: "Apply Decisions", action: #selector(onApply), keyEquivalent: "")
        applyItem.target = self
        let closeReview = menu.addItem(withTitle: "Close Review", action: #selector(onCancel), keyEquivalent: "")
        closeReview.target = self
        statusItem?.menu = menu
    }

    @objc func showWindow() {
        window.deminiaturize(nil)
        window.orderFrontRegardless()
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    @objc private func onToggleAlwaysOnTop() {
        keepOnTop.toggle()
        window.level = keepOnTop ? .floating : .normal
        alwaysOnTopItem?.state = keepOnTop ? .on : .off
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        showWindow()
        return true
    }

    private func setupUI() {
        let bounds = window.contentRect(forFrameRect: window.frame)
        let content = NSView(frame: bounds)
        window.contentView = content

        let titleText = payload.title ?? "Review stale applications (\(payload.items.count))"
        let header = NSTextField(labelWithString: titleText)
        header.font = .systemFont(ofSize: 16, weight: .semibold)
        header.frame = NSRect(x: 20, y: bounds.height - 38, width: bounds.width - 40, height: 24)
        header.autoresizingMask = [.width, .minYMargin]
        content.addSubview(header)

        let hint = NSTextField(labelWithString: "↑/↓ select • K Keep • S Snooze • T Trash • O Open • U Clear • ⌘↩ Apply • Esc Close")
        hint.font = .systemFont(ofSize: 11)
        hint.textColor = .secondaryLabelColor
        hint.frame = NSRect(x: 20, y: bounds.height - 58, width: bounds.width - 40, height: 18)
        hint.autoresizingMask = [.width, .minYMargin]
        content.addSubview(hint)

        let scrollHeight = max(100, bounds.height - 134)
        let scroll = NSScrollView(frame: NSRect(x: 16, y: 66, width: bounds.width - 32, height: scrollHeight))
        scroll.hasVerticalScroller = true
        scroll.autohidesScrollers = true
        scroll.drawsBackground = false
        scroll.borderType = .noBorder
        scroll.autoresizingMask = [.width, .height]

        let rowHeight: CGFloat = 72
        let docHeight = max(scrollHeight, CGFloat(payload.items.count) * rowHeight + 8)
        let docView = NSView(frame: NSRect(x: 0, y: 0, width: scroll.bounds.width, height: docHeight))
        docView.autoresizingMask = [.width]

        let batchSnoozeHours = payload.snoozeHours ?? 720
        let batchSnoozeText = formatHourDuration(batchSnoozeHours)
        rowViews.removeAll()
        for (index, item) in payload.items.enumerated() {
            let y = docHeight - CGFloat(index + 1) * rowHeight - 4
            let row = BatchAppRowView(
                frame: NSRect(x: 0, y: y, width: docView.bounds.width, height: rowHeight),
                index: index,
                item: item,
                defaultSnoozeHours: batchSnoozeHours
            )
            row.autoresizingMask = [.width, .minYMargin]
            row.onSelectRow = { [weak self] idx in
                self?.selectRow(idx)
            }
            row.onDecisionChanged = { [weak self] idx, decision in
                self?.recordDecision(index: idx, decision: decision, autoAdvance: false)
            }
            row.onOpenApp = { [weak self] idx in
                self?.openApp(index: idx)
            }
            docView.addSubview(row)
            rowViews.append(row)
        }
        scroll.documentView = docView
        content.addSubview(scroll)

        let summary = NSTextField(labelWithString: "")
        summary.font = .systemFont(ofSize: 11.5, weight: .medium)
        summary.textColor = .secondaryLabelColor
        summary.frame = NSRect(x: 20, y: 24, width: 320, height: 20)
        summary.autoresizingMask = [.width, .maxYMargin]
        content.addSubview(summary)
        summaryLabel = summary

        let snoozeRest = NSButton(title: "Snooze Rest", target: self, action: #selector(onSnoozeRest))
        snoozeRest.bezelStyle = .rounded
        snoozeRest.toolTip = "Mark all untouched apps as Snooze: ask again after \(batchSnoozeText) without marking them as kept."
        snoozeRest.frame = NSRect(x: bounds.width - 420, y: 18, width: 102, height: 30)
        snoozeRest.autoresizingMask = [.minXMargin, .maxYMargin]
        content.addSubview(snoozeRest)

        let keepRest = NSButton(title: "Keep Rest", target: self, action: #selector(onKeepRest))
        keepRest.bezelStyle = .rounded
        keepRest.toolTip = "Mark all untouched apps as intentionally kept (each Keep doubles the quiet period, up to 365 days)."
        keepRest.frame = NSRect(x: bounds.width - 310, y: 18, width: 90, height: 30)
        keepRest.autoresizingMask = [.minXMargin, .maxYMargin]
        content.addSubview(keepRest)

        let cancelBtn = NSButton(title: "Cancel", target: self, action: #selector(onCancel))
        cancelBtn.bezelStyle = .rounded
        cancelBtn.toolTip = "Close this review window without saving or applying any decisions."
        cancelBtn.frame = NSRect(x: bounds.width - 212, y: 18, width: 80, height: 30)
        cancelBtn.autoresizingMask = [.minXMargin, .maxYMargin]
        content.addSubview(cancelBtn)

        let applyBtn = NSButton(title: "Apply", target: self, action: #selector(onApply))
        applyBtn.bezelStyle = .rounded
        applyBtn.keyEquivalent = "\r"
        applyBtn.toolTip = "Save all Keep and Snooze choices and queue any Trash selections as a single batch."
        applyBtn.frame = NSRect(x: bounds.width - 124, y: 18, width: 104, height: 30)
        applyBtn.autoresizingMask = [.minXMargin, .maxYMargin]
        content.addSubview(applyBtn)
        applyButton = applyBtn

        selectRow(0)
        updateSummary()
    }

    private func selectRow(_ index: Int) {
        guard !rowViews.isEmpty else { return }
        selectedIndex = max(0, min(index, rowViews.count - 1))
        for (idx, row) in rowViews.enumerated() {
            row.setSelected(idx == selectedIndex)
        }
        rowViews[selectedIndex].scrollToVisible(rowViews[selectedIndex].bounds)
    }

    private func recordDecision(index: Int, decision: String?, autoAdvance: Bool) {
        guard index >= 0 && index < payload.items.count else { return }
        let item = payload.items[index]
        if decision == "DELETE" && !(item.deleteEnabled ?? true) {
            summaryLabel?.stringValue = "Delete is disabled for \(item.name) (unknown restore source)."
            return
        }
        if let decision = decision {
            decisions[item.path] = decision
        } else {
            decisions.removeValue(forKey: item.path)
        }
        rowViews[index].setDecision(decision)
        updateSummary()
        if autoAdvance {
            advanceSelection(from: index)
        }
    }

    private func advanceSelection(from index: Int) {
        guard payload.items.count > 1 else { return }
        for offset in 1..<payload.items.count {
            let candidate = (index + offset) % payload.items.count
            if decisions[payload.items[candidate].path] == nil {
                selectRow(candidate)
                return
            }
        }
        if index + 1 < payload.items.count {
            selectRow(index + 1)
        }
    }

    private func openApp(index: Int) {
        guard index >= 0 && index < payload.items.count else { return }
        let item = payload.items[index]
        let opened = NSWorkspace.shared.open(URL(fileURLWithPath: item.path))
        summaryLabel?.stringValue = opened
            ? "Opened \(item.name)—choose Keep, Snooze, or Trash."
            : "Could not open \(item.name)."
    }

    private func updateSummary() {
        var keepCount = 0
        var snoozeCount = 0
        var deleteCount = 0
        var adminDeleteCount = 0
        for item in payload.items {
            switch decisions[item.path] {
            case "KEEP": keepCount += 1
            case "SNOOZE": snoozeCount += 1
            case "DELETE":
                deleteCount += 1
                if item.requiresAdmin ?? false { adminDeleteCount += 1 }
            default: break
            }
        }
        let untouched = payload.items.count - (keepCount + snoozeCount + deleteCount)
        var parts: [String] = []
        if deleteCount > 0 {
            let authNote = adminDeleteCount > 0 ? " (\(adminDeleteCount) auth)" : ""
            parts.append("\(deleteCount) Trash\(authNote)")
        }
        if keepCount > 0 { parts.append("\(keepCount) Keep") }
        if snoozeCount > 0 { parts.append("\(snoozeCount) Snooze") }
        if untouched > 0 { parts.append("\(untouched) untouched") }
        summaryLabel?.stringValue = parts.isEmpty ? "No changes selected" : parts.joined(separator: " • ")
        applyButton?.title = deleteCount > 0 ? "Apply (\(deleteCount) Trash)" : "Apply"
    }

    private func installKeyMonitor() {
        guard keyMonitor == nil else { return }
        keyMonitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { [weak self] event in
            guard let self = self else { return event }
            let flags = event.modifierFlags.intersection(.deviceIndependentFlagsMask)
            if event.keyCode == 53 { // Escape
                self.onCancel()
                return nil
            }
            if flags.contains(.command) && (event.keyCode == 36 || event.keyCode == 76) {
                self.onApply()
                return nil
            }
            if flags.contains(.command) {
                return event
            }
            switch event.keyCode {
            case 126: // Up
                self.selectRow(self.selectedIndex - 1)
                return nil
            case 125: // Down
                self.selectRow(self.selectedIndex + 1)
                return nil
            case 48: // Tab
                if flags.contains(.shift) {
                    self.selectRow(self.selectedIndex - 1)
                } else {
                    self.selectRow(self.selectedIndex + 1)
                }
                return nil
            case 51, 117: // Backspace / Forward Delete
                self.recordDecision(index: self.selectedIndex, decision: nil, autoAdvance: false)
                return nil
            case 36, 76: // Return / Enter
                if !self.decisions.isEmpty {
                    self.onApply()
                } else {
                    self.summaryLabel?.stringValue = "Press K, S, or T to choose an action (or Esc to cancel)."
                }
                return nil
            default:
                break
            }
            guard let key = event.charactersIgnoringModifiers?.lowercased() else { return event }
            switch key {
            case "k":
                self.recordDecision(index: self.selectedIndex, decision: "KEEP", autoAdvance: true)
                return nil
            case "s":
                self.recordDecision(index: self.selectedIndex, decision: "SNOOZE", autoAdvance: true)
                return nil
            case "t":
                self.recordDecision(index: self.selectedIndex, decision: "DELETE", autoAdvance: true)
                return nil
            case "o":
                self.openApp(index: self.selectedIndex)
                return nil
            case "u":
                self.recordDecision(index: self.selectedIndex, decision: nil, autoAdvance: false)
                return nil
            default:
                return event
            }
        }
    }

    @objc private func onSnoozeRest() {
        for (idx, item) in payload.items.enumerated() where decisions[item.path] == nil {
            decisions[item.path] = "SNOOZE"
            rowViews[idx].setDecision("SNOOZE")
        }
        updateSummary()
    }

    @objc private func onKeepRest() {
        for (idx, item) in payload.items.enumerated() where decisions[item.path] == nil {
            decisions[item.path] = "KEEP"
            rowViews[idx].setDecision("KEEP")
        }
        updateSummary()
    }

    @objc private func onCancel() {
        finish(cancelled: true)
    }

    @objc private func onApply() {
        finish(cancelled: false)
    }

    private func finish(cancelled: Bool) {
        guard !didFinish else { return }
        didFinish = true
        window.orderOut(nil)
        statusItem = nil
        emitJSON(BatchReviewResponse(cancelled: cancelled, decisions: cancelled ? [:] : decisions))
        NSApp.terminate(nil)
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.15) {
            Foundation.exit(0)
        }
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        sender.orderOut(nil)
        finish(cancelled: true)
        return true
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        return didFinish
    }
}

func runBatchAppReviewCommand() -> Never {
    let inputData = FileHandle.standardInput.readDataToEndOfFile()
    guard let payload = try? JSONDecoder().decode(BatchReviewPayload.self, from: inputData),
          !payload.items.isEmpty else {
        emitJSON(BatchReviewResponse(cancelled: true, decisions: [:]))
        Foundation.exit(0)
    }
    let delegate = BatchReviewApp(payload: payload)
    let app = NSApplication.shared
    app.delegate = delegate
    app.setActivationPolicy(.regular)
    app.run()
    Foundation.exit(0)
}

let args = CommandLine.arguments
ProcessInfo.processInfo.processName = "Idle Maintenance"
UserDefaults.standard.set("Idle Maintenance", forKey: "CFBundleName")
UserDefaults.standard.set("Idle Maintenance", forKey: "CFBundleExecutable")

if args.count >= 2, args[1] == "--idle-state" {
    runIdleStateCommand()
} else if args.count >= 2, args[1] == "--batch-trash" {
    runBatchTrashCommand()
} else if args.count >= 2, args[1] == "--batch-app-review" {
    runBatchAppReviewCommand()
} else if args.count >= 2, args[1] == "--session" {
    let delegate = MaintenanceApp(sessionMode: true)
    let app = NSApplication.shared
    app.delegate = delegate
    app.setActivationPolicy(.regular)
    app.run()
} else {
    guard args.count >= 4, !args[1].isEmpty, !args[2].isEmpty else { exit(0) }
    let delegate = MaintenanceApp(sessionMode: false, name: args[1], path: args[2])
    delegate.closeOnUnfocus = args[3] == "true"
    if args.count >= 8, args[4] == "app" || args[4] == "process" {
        delegate.mode = args[4]
        delegate.detailText = args[5]
        delegate.snoozeHours = Double(args[6]) ?? (delegate.mode == "process" ? 24 : 720)
        delegate.keepDays = Double(args[7]) ?? (delegate.mode == "process" ? 1 : 60)
        if args.count >= 9 { delegate.policy = args[8] }
        if args.count >= 10 { delegate.copyText = args[9] }
        if args.count >= 11 { delegate.pendingApprovals = max(0, Int(args[10]) ?? 0) }
        if args.count >= 12 { delegate.headlineText = args[11] }
    } else if args.count > 4 {
        delegate.detailText = args[4]
    }
    delegate.deleteEnabled = !delegate.detailText.contains("delete disabled")

    let app = NSApplication.shared
    app.delegate = delegate
    app.setActivationPolicy(.regular)
    app.run()
}
