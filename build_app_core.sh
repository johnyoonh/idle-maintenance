#!/bin/bash
set -euo pipefail

SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_NAME="IdleMaintenance.app"
DEST_DIR="${1:-$HOME/Applications}"
APP_PATH="$DEST_DIR/$APP_NAME"
RES_DIR="$APP_PATH/Contents/Resources/maintenance"
MACOS_DIR="$APP_PATH/Contents/MacOS"
INFO_PLIST="$APP_PATH/Contents/Info.plist"
CODESIGN_IDENTITY="${CODESIGN_IDENTITY:--}"

mkdir -p "$DEST_DIR"
rm -rf "$APP_PATH"

mkdir -p "$RES_DIR" "$MACOS_DIR"

TMP_SWIFT="$(mktemp /tmp/idlemaintenance-launcher.XXXXXX.swift)"
trap 'rm -f "$TMP_SWIFT"' EXIT

cat > "$TMP_SWIFT" <<'EOF'
import AppKit
import Foundation
import Dispatch

struct WatchJobsFile: Decodable {
    let jobs: [String: WatchJob]
}

struct HealthChecksFile: Decodable {
    let healthChecks: [String: HealthCheck]?
}

struct WatchJob: Decodable {
    let watchDirectory: String
    let filePrefix: String
    let fileSuffix: String
    let stateFile: String?
    let alertLockFile: String?
    let alertTitle: String
    let alertMessage: String
    let timestampRegex: String?
    let openAppPath: String?
    let processName: String?
}

struct HealthCheck: Decodable {
    let processName: String
    let appPath: String
    let stateFile: String?
    let lockFile: String?
    let minimumRelaunchIntervalSeconds: Double?
}

enum WatchJobError: Error, CustomStringConvertible {
    case missingConfig(String)
    case missingJob(String)
    case missingHealthCheck(String)
    case invalidLock

    var description: String {
        switch self {
        case .missingConfig(let path):
            return "watch job config is missing: \(path)"
        case .missingJob(let name):
            return "watch job is not configured: \(name)"
        case .missingHealthCheck(let name):
            return "health check is not configured: \(name)"
        case .invalidLock:
            return "unable to create alert lock"
        }
    }
}

func expandedPath(_ path: String) -> String {
    if path == "~" {
        return FileManager.default.homeDirectoryForCurrentUser.path
    }
    if path.hasPrefix("~/") {
        return FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(String(path.dropFirst(2)))
            .path
    }
    return path
}

func appSupportDirectory() -> URL {
    FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Application Support/idle-maintenance")
}

func defaultWatchJobsConfigPath() -> String {
    appSupportDirectory().appendingPathComponent("watch-jobs.json").path
}

func defaultStateFile(jobName: String) -> String {
    appSupportDirectory()
        .appendingPathComponent("watch-jobs")
        .appendingPathComponent("\(jobName).last")
        .path
}

func defaultAlertLockFile(jobName: String) -> String {
    appSupportDirectory()
        .appendingPathComponent("watch-jobs")
        .appendingPathComponent("\(jobName).alert.lock")
        .path
}

func defaultHealthStateFile(name: String) -> String {
    appSupportDirectory()
        .appendingPathComponent("health-checks")
        .appendingPathComponent("\(name).last-reopen")
        .path
}

func defaultHealthLockFile(name: String) -> String {
    appSupportDirectory()
        .appendingPathComponent("health-checks")
        .appendingPathComponent("\(name).lock")
        .path
}

func readWatchJob(name: String, configPath: String = defaultWatchJobsConfigPath()) throws -> WatchJob {
    let url = URL(fileURLWithPath: expandedPath(configPath))
    guard FileManager.default.fileExists(atPath: url.path) else {
        throw WatchJobError.missingConfig(url.path)
    }

    let data = try Data(contentsOf: url)
    let file = try JSONDecoder().decode(WatchJobsFile.self, from: data)
    guard let job = file.jobs[name] else {
        throw WatchJobError.missingJob(name)
    }
    return job
}

func readHealthCheck(name: String, configPath: String = defaultWatchJobsConfigPath()) throws -> HealthCheck {
    let url = URL(fileURLWithPath: expandedPath(configPath))
    guard FileManager.default.fileExists(atPath: url.path) else {
        throw WatchJobError.missingConfig(url.path)
    }

    let data = try Data(contentsOf: url)
    let file = try JSONDecoder().decode(HealthChecksFile.self, from: data)
    guard let check = file.healthChecks?[name] else {
        throw WatchJobError.missingHealthCheck(name)
    }
    return check
}

func newestMatchingFile(job: WatchJob) throws -> URL? {
    let directory = URL(fileURLWithPath: expandedPath(job.watchDirectory))
    let contents = try FileManager.default.contentsOfDirectory(
        at: directory,
        includingPropertiesForKeys: [.contentModificationDateKey, .isRegularFileKey],
        options: [.skipsHiddenFiles]
    )

    let matches = contents.filter { url in
        let name = url.lastPathComponent
        return name.hasPrefix(job.filePrefix) && name.hasSuffix(job.fileSuffix)
    }

    return try matches.max { left, right in
        let leftDate = try left.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate ?? .distantPast
        let rightDate = try right.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate ?? .distantPast
        return leftDate < rightDate
    }
}

func readStringIfPresent(_ path: String) -> String {
    (try? String(contentsOfFile: path, encoding: .utf8))?
        .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
}

func writeString(_ value: String, to path: String) throws {
    let url = URL(fileURLWithPath: path)
    try FileManager.default.createDirectory(
        at: url.deletingLastPathComponent(),
        withIntermediateDirectories: true
    )
    try value.write(to: url, atomically: true, encoding: .utf8)
}

func pidIsRunning(_ pid: Int32) -> Bool {
    kill(pid, 0) == 0 || errno == EPERM
}

func createAlertLock(path: String) throws -> FileHandle? {
    let url = URL(fileURLWithPath: path)
    try FileManager.default.createDirectory(
        at: url.deletingLastPathComponent(),
        withIntermediateDirectories: true
    )

    if FileManager.default.fileExists(atPath: path) {
        let existingPid = Int32(readStringIfPresent(path)) ?? -1
        if existingPid > 0 && pidIsRunning(existingPid) {
            return nil
        }
        try? FileManager.default.removeItem(atPath: path)
    }

    let fd = open(path, O_WRONLY | O_CREAT | O_EXCL, S_IRUSR | S_IWUSR)
    if fd < 0 {
        if errno == EEXIST {
            return nil
        }
        throw WatchJobError.invalidLock
    }

    let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
    if let data = "\(getpid())\n".data(using: .utf8) {
        try handle.write(contentsOf: data)
    }
    return handle
}

func createProcessLock(path: String) throws -> FileHandle? {
    try createAlertLock(path: path)
}

func extractTimestamp(from report: URL, regex pattern: String?) -> String {
    guard let pattern,
          let firstLine = try? String(contentsOf: report, encoding: .utf8)
            .split(separator: "\n", maxSplits: 1, omittingEmptySubsequences: false)
            .first
    else {
        return ""
    }

    let text = String(firstLine)
    guard let regex = try? NSRegularExpression(pattern: pattern),
          let match = regex.firstMatch(in: text, range: NSRange(text.startIndex..., in: text)),
          match.numberOfRanges > 1,
          let range = Range(match.range(at: 1), in: text)
    else {
        return ""
    }
    return String(text[range])
}

func isProcessRunning(name: String) -> Bool {
    let process = Process()
    process.executableURL = URL(fileURLWithPath: "/usr/bin/pgrep")
    process.arguments = ["-x", name]
    process.standardOutput = Pipe()
    process.standardError = Pipe()
    do {
        try process.run()
        process.waitUntilExit()
        return process.terminationStatus == 0
    } catch {
        return false
    }
}

func showAlert(title: String, message: String) {
    NSApp.setActivationPolicy(.accessory)
    let alert = NSAlert()
    alert.alertStyle = .critical
    alert.messageText = title
    alert.informativeText = message
    alert.addButton(withTitle: "OK")
    NSApp.activate(ignoringOtherApps: true)
    alert.runModal()
}

func runWatchJob(name: String) throws {
    let job = try readWatchJob(name: name)
    guard let latest = try newestMatchingFile(job: job) else {
        return
    }

    let statePath = expandedPath(job.stateFile ?? defaultStateFile(jobName: name))
    if readStringIfPresent(statePath) == latest.path {
        return
    }

    let lockPath = expandedPath(job.alertLockFile ?? defaultAlertLockFile(jobName: name))
    guard let lockHandle = try createAlertLock(path: lockPath) else {
        return
    }
    defer {
        try? lockHandle.close()
        try? FileManager.default.removeItem(atPath: lockPath)
    }

    let timestamp = extractTimestamp(from: latest, regex: job.timestampRegex)
    let message = job.alertMessage
        .replacingOccurrences(of: "{timestamp}", with: timestamp)
        .replacingOccurrences(of: "{timestampSuffix}", with: timestamp.isEmpty ? "" : " at \(timestamp)")
        .replacingOccurrences(of: "{path}", with: latest.path)

    try writeString(latest.path, to: statePath)
    showAlert(title: job.alertTitle, message: message)

    if let appPath = job.openAppPath {
        if let processName = job.processName, isProcessRunning(name: processName) {
            return
        }
        NSWorkspace.shared.openApplication(
            at: URL(fileURLWithPath: expandedPath(appPath)),
            configuration: NSWorkspace.OpenConfiguration()
        )
    }
}

func runHealthCheck(name: String) throws {
    let check = try readHealthCheck(name: name)
    if isProcessRunning(name: check.processName) {
        return
    }

    let lockPath = expandedPath(check.lockFile ?? defaultHealthLockFile(name: name))
    guard let lockHandle = try createProcessLock(path: lockPath) else {
        return
    }
    defer {
        try? lockHandle.close()
        try? FileManager.default.removeItem(atPath: lockPath)
    }

    if isProcessRunning(name: check.processName) {
        return
    }

    let statePath = expandedPath(check.stateFile ?? defaultHealthStateFile(name: name))
    let now = Date().timeIntervalSince1970
    let minimumInterval = check.minimumRelaunchIntervalSeconds ?? 300
    if let lastReopen = Double(readStringIfPresent(statePath)),
       now - lastReopen < minimumInterval {
        return
    }

    NSWorkspace.shared.openApplication(
        at: URL(fileURLWithPath: expandedPath(check.appPath)),
        configuration: NSWorkspace.OpenConfiguration()
    )
    try writeString(String(Int(now)), to: statePath)
}

func appendSmartCaffeinateLog(_ message: String) {
    let logURL = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Logs/smart_caffeinate/activity.log")
    let formatter = DateFormatter()
    formatter.dateFormat = "yyyy-MM-dd HH:mm:ss"
    let line = "\(formatter.string(from: Date())) - \(message)\n"

    do {
        try FileManager.default.createDirectory(
            at: logURL.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        if !FileManager.default.fileExists(atPath: logURL.path) {
            FileManager.default.createFile(atPath: logURL.path, contents: nil)
        }
        let handle = try FileHandle(forWritingTo: logURL)
        try handle.seekToEnd()
        try handle.write(contentsOf: Data(line.utf8))
        try handle.close()
    } catch {
        FileHandle.standardError.write(Data("Smart caffeinate log failed: \(error)\n".utf8))
    }
}

func processOutput(executable: String, arguments: [String]) -> String {
    let process = Process()
    let output = Pipe()
    process.executableURL = URL(fileURLWithPath: executable)
    process.arguments = arguments
    process.standardOutput = output
    process.standardError = Pipe()

    do {
        try process.run()
        process.waitUntilExit()
        let data = output.fileHandleForReading.readDataToEndOfFile()
        return String(data: data, encoding: .utf8) ?? ""
    } catch {
        return ""
    }
}

func regexMatches(_ regex: NSRegularExpression, _ text: String) -> Bool {
    regex.firstMatch(in: text, range: NSRange(text.startIndex..., in: text)) != nil
}

func activeDevelopmentProcess(
    threshold: Double,
    processRegex: NSRegularExpression,
    excludeRegex: NSRegularExpression
) -> (cpu: Double, command: String)? {
    let output = processOutput(executable: "/bin/ps", arguments: ["-arcxo", "%cpu,command"])
    var best: (cpu: Double, command: String)?

    for rawLine in output.split(separator: "\n", omittingEmptySubsequences: true) {
        let line = String(rawLine).trimmingCharacters(in: .whitespacesAndNewlines)
        let fields = line.split(whereSeparator: { $0 == " " || $0 == "\t" })
        guard fields.count >= 2, let cpu = Double(fields[0]), cpu > threshold else {
            continue
        }
        guard regexMatches(processRegex, line), !regexMatches(excludeRegex, line) else {
            continue
        }

        let command = fields.dropFirst().joined(separator: " ")
        if best == nil || cpu > best!.cpu {
            best = (cpu: cpu, command: command)
        }
    }

    return best
}

func startCaffeinate(duration: Int) -> Process? {
    let process = Process()
    process.executableURL = URL(fileURLWithPath: "/usr/bin/caffeinate")
    process.arguments = ["-dimsu", "-t", String(duration)]
    process.standardOutput = Pipe()
    process.standardError = Pipe()

    do {
        try process.run()
        return process
    } catch {
        appendSmartCaffeinateLog("Failed to start caffeinate: \(error)")
        return nil
    }
}

func runSmartCaffeinate() -> Never {
    let processPattern = "Antigravity|Claude|Codex|Cursor|Gemini|gemini|claude|codex"
    let excludePattern = "Helper|Renderer|GPU|Plugin|UIViewService|smart_caffeinate|caffeinate|Sparkle|Autoupdate|Updater|Usage4Claude"
    let threshold = 8.5
    let checkInterval: UInt32 = 30
    let caffeinateDuration = 900
    let processRegex = try! NSRegularExpression(pattern: processPattern, options: [.caseInsensitive])
    let excludeRegex = try! NSRegularExpression(pattern: excludePattern, options: [.caseInsensitive])
    var caffeinateProcess: Process?

    func stopCaffeinate() {
        if let process = caffeinateProcess, process.isRunning {
            process.terminate()
            process.waitUntilExit()
        }
        caffeinateProcess = nil
    }

    let signalQueue = DispatchQueue(label: "com.john.idlemaintenance.smart-caffeinate.signals")
    signal(SIGTERM, SIG_IGN)
    signal(SIGINT, SIG_IGN)
    let termSource = DispatchSource.makeSignalSource(signal: SIGTERM, queue: signalQueue)
    let intSource = DispatchSource.makeSignalSource(signal: SIGINT, queue: signalQueue)
    let stopHandler = {
        appendSmartCaffeinateLog("Smart Caffeinate Service Stopped")
        stopCaffeinate()
        exit(0)
    }
    termSource.setEventHandler(handler: stopHandler)
    intSource.setEventHandler(handler: stopHandler)
    termSource.resume()
    intSource.resume()

    appendSmartCaffeinateLog(
        "Smart Caffeinate Service Started via IdleMaintenance.app; watching: \(processPattern); excluding: \(excludePattern); threshold: \(threshold)% CPU; duration: \(caffeinateDuration)s"
    )

    while true {
        if let active = activeDevelopmentProcess(
            threshold: threshold,
            processRegex: processRegex,
            excludeRegex: excludeRegex
        ) {
            appendSmartCaffeinateLog(
                String(
                    format: "Activity detected: %@ at %.1f%% CPU. Extending caffeinate for %ds.",
                    active.command,
                    active.cpu,
                    caffeinateDuration
                )
            )
            stopCaffeinate()
            caffeinateProcess = startCaffeinate(duration: caffeinateDuration)
        }
        sleep(checkInterval)
    }
}

final class IdleMaintenanceApp: NSObject, NSApplicationDelegate {
    var statusItem: NSStatusItem?
    var watcher: Process?
    var statusWindow: NSWindow?
    var statusTextView: NSTextView?

    let logsDir = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Logs")

    var maintenanceDir: URL {
        Bundle.main.resourceURL!.appendingPathComponent("maintenance")
    }

    var idleWatcherPath: URL {
        maintenanceDir.appendingPathComponent("idle_watcher.py")
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        setupStatusItem()
    }

    func setupStatusItem() {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        item.button?.title = "🛠"
        item.button?.toolTip = "Idle Maintenance"

        let menu = NSMenu(title: "Idle Maintenance")
        menu.addItem(withTitle: "Maintenance Status…", action: #selector(showMaintenanceStatus), keyEquivalent: "s")
        menu.addItem(NSMenuItem.separator())
        menu.addItem(withTitle: "Review Sustained High CPU (1 min)", action: #selector(reviewHighCpuApps), keyEquivalent: "h")
        menu.addItem(withTitle: "Review Keyboard Shortcuts", action: #selector(reviewKeyboardShortcuts), keyEquivalent: "k")
        menu.addItem(withTitle: "Run Next Maintenance Prompt", action: #selector(runMaintenanceReview), keyEquivalent: "m")
        menu.addItem(withTitle: "Open Activity Monitor", action: #selector(openActivityMonitor), keyEquivalent: "a")
        menu.addItem(NSMenuItem.separator())
        menu.addItem(withTitle: "Start / Restart Legacy Watcher", action: #selector(restartWatcher), keyEquivalent: "r")
        menu.addItem(withTitle: "Open Logs", action: #selector(openLogs), keyEquivalent: "l")
        menu.addItem(NSMenuItem.separator())
        menu.addItem(withTitle: "Quit", action: #selector(quit), keyEquivalent: "q")
        item.menu = menu
        statusItem = item
    }

    func makeStatusWindow() -> NSWindow {
        if let existing = statusWindow {
            return existing
        }

        let window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 760, height: 560),
            styleMask: [.titled, .closable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.title = "Idle Maintenance Status"
        window.center()
        window.isReleasedWhenClosed = false

        let content = NSView(frame: window.contentRect(forFrameRect: window.frame))
        window.contentView = content

        let scroll = NSScrollView(frame: NSRect(x: 20, y: 60, width: 720, height: 480))
        scroll.hasVerticalScroller = true
        scroll.autoresizingMask = [.width, .height]
        let textView = NSTextView(frame: scroll.bounds)
        textView.isEditable = false
        textView.isSelectable = true
        textView.font = NSFont.monospacedSystemFont(ofSize: 12, weight: .regular)
        textView.textContainerInset = NSSize(width: 10, height: 10)
        scroll.documentView = textView
        content.addSubview(scroll)

        let refresh = NSButton(title: "Refresh", target: self, action: #selector(refreshMaintenanceStatus))
        refresh.frame = NSRect(x: 20, y: 16, width: 100, height: 32)
        content.addSubview(refresh)

        let logs = NSButton(title: "Open Logs", target: self, action: #selector(openLogs))
        logs.frame = NSRect(x: 130, y: 16, width: 100, height: 32)
        content.addSubview(logs)

        statusWindow = window
        statusTextView = textView
        return window
    }

    @objc func showMaintenanceStatus() {
        let window = makeStatusWindow()
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        refreshMaintenanceStatus()
    }

    @objc func refreshMaintenanceStatus() {
        statusTextView?.string = "Loading maintenance status…"
        let statusScript = maintenanceDir.appendingPathComponent("maintenance_status.py").path
        DispatchQueue.global(qos: .userInitiated).async {
            let process = Process()
            let output = Pipe()
            let errors = Pipe()
            process.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
            process.arguments = [statusScript]
            process.standardOutput = output
            process.standardError = errors

            var text = ""
            do {
                try process.run()
                let data = output.fileHandleForReading.readDataToEndOfFile()
                let errorData = errors.fileHandleForReading.readDataToEndOfFile()
                process.waitUntilExit()
                text = String(data: data, encoding: .utf8) ?? ""
                if text.isEmpty {
                    text = String(data: errorData, encoding: .utf8) ?? "Status command produced no output."
                }
            } catch {
                text = "Unable to load maintenance status: \(error)"
            }

            DispatchQueue.main.async {
                self.statusTextView?.string = text.trimmingCharacters(in: .whitespacesAndNewlines)
            }
        }
    }

    func startWatcherIfNeeded() {
        if isWatcherRunning() {
            return
        }

        try? FileManager.default.createDirectory(at: logsDir, withIntermediateDirectories: true)
        let outURL = logsDir.appendingPathComponent("IdleMaintenance.out")
        let errURL = logsDir.appendingPathComponent("IdleMaintenance.err")
        FileManager.default.createFile(atPath: outURL.path, contents: nil)
        FileManager.default.createFile(atPath: errURL.path, contents: nil)

        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        process.arguments = [idleWatcherPath.path]
        process.standardOutput = try? FileHandle(forWritingTo: outURL)
        process.standardError = try? FileHandle(forWritingTo: errURL)
        do {
            try process.run()
            watcher = process
        } catch {
            NSWorkspace.shared.open(logsDir)
        }
    }

    func isWatcherRunning() -> Bool {
        let process = Process()
        let pipe = Pipe()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/pgrep")
        process.arguments = ["-f", "[i]dle_watcher.py"]
        process.standardOutput = pipe
        process.standardError = Pipe()
        do {
            try process.run()
            process.waitUntilExit()
            return process.terminationStatus == 0
        } catch {
            return false
        }
    }

    @objc func restartWatcher() {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/pkill")
        process.arguments = ["-f", "idle_watcher.py"]
        try? process.run()
        process.waitUntilExit()
        watcher = nil
        startWatcherIfNeeded()
    }

    func runDetached(executable: String, arguments: [String]) {
        try? FileManager.default.createDirectory(at: logsDir, withIntermediateDirectories: true)
        let outURL = logsDir.appendingPathComponent("IdleMaintenance.menu.out")
        let errURL = logsDir.appendingPathComponent("IdleMaintenance.menu.err")
        FileManager.default.createFile(atPath: outURL.path, contents: nil)
        FileManager.default.createFile(atPath: errURL.path, contents: nil)

        let process = Process()
        process.executableURL = URL(fileURLWithPath: executable)
        process.arguments = arguments
        if let out = try? FileHandle(forWritingTo: outURL) {
            _ = try? out.seekToEnd()
            process.standardOutput = out
        }
        if let err = try? FileHandle(forWritingTo: errURL) {
            _ = try? err.seekToEnd()
            process.standardError = err
        }
        try? process.run()
    }

    @objc func reviewHighCpuApps() {
        runDetached(
            executable: "/usr/bin/python3",
            arguments: [
                maintenanceDir.appendingPathComponent("maintenance_interactive.py").path,
                "--process-audit"
            ]
        )
    }

    @objc func reviewKeyboardShortcuts() {
        runDetached(
            executable: "/bin/zsh",
            arguments: [
                "-lc",
                "$HOME/.local/bin/kb popup --surface gui --group auto --force"
            ]
        )
    }

    @objc func runMaintenanceReview() {
        runDetached(
            executable: "/usr/bin/python3",
            arguments: [maintenanceDir.appendingPathComponent("maintenance_interactive.py").path]
        )
    }

    @objc func openActivityMonitor() {
        NSWorkspace.shared.openApplication(
            at: URL(fileURLWithPath: "/System/Applications/Utilities/Activity Monitor.app"),
            configuration: NSWorkspace.OpenConfiguration()
        )
    }

    @objc func openLogs() {
        NSWorkspace.shared.open(logsDir)
    }

    @objc func quit() {
        NSApp.terminate(nil)
    }
}

if CommandLine.arguments.count >= 2 && CommandLine.arguments[1] == "run-smart-caffeinate" {
    runSmartCaffeinate()
}

let app = NSApplication.shared
if CommandLine.arguments.count >= 3 && CommandLine.arguments[1] == "run-watch-job" {
    do {
        try runWatchJob(name: CommandLine.arguments[2])
        exit(0)
    } catch {
        FileHandle.standardError.write(Data("IdleMaintenance watch job failed: \(error)\n".utf8))
        exit(1)
    }
}

if CommandLine.arguments.count >= 3 && CommandLine.arguments[1] == "run-health-check" {
    do {
        try runHealthCheck(name: CommandLine.arguments[2])
        exit(0)
    } catch {
        FileHandle.standardError.write(Data("IdleMaintenance health check failed: \(error)\n".utf8))
        exit(1)
    }
}

let delegate = IdleMaintenanceApp()
app.delegate = delegate
app.run()
EOF

swiftc -O -o "$MACOS_DIR/IdleMaintenance" "$TMP_SWIFT"

cat > "$INFO_PLIST" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key>
  <string>en</string>
  <key>CFBundleExecutable</key>
  <string>IdleMaintenance</string>
  <key>CFBundleIdentifier</key>
  <string>com.john.idlemaintenance</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>CFBundleName</key>
  <string>IdleMaintenance</string>
  <key>CFBundleDisplayName</key>
  <string>IdleMaintenance</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleSignature</key>
  <string>????</string>
  <key>CFBundleShortVersionString</key>
  <string>1.0</string>
  <key>CFBundleVersion</key>
  <string>1</string>
  <key>LSMinimumSystemVersion</key>
  <string>12.0</string>
  <key>LSUIElement</key>
  <true/>
</dict>
</plist>
EOF

echo -n "APPL????" > "$APP_PATH/Contents/PkgInfo"

cp "$SRC_DIR/app_auditor.py" "$RES_DIR/"
cp "$SRC_DIR/idle_config.py" "$RES_DIR/"
cp "$SRC_DIR/workload_policy.py" "$RES_DIR/"
cp "$SRC_DIR/idle_gate.py" "$RES_DIR/"
cp "$SRC_DIR/idle_watcher.py" "$RES_DIR/"
cp "$SRC_DIR/maintenance_interactive.py" "$RES_DIR/"
cp "$SRC_DIR/maintenance_status.py" "$RES_DIR/"
cp "$SRC_DIR/prompt.swift" "$RES_DIR/"
cp "$SRC_DIR/restore_sources.py" "$RES_DIR/"
cp "$SRC_DIR/app_usage_watcher.swift" "$RES_DIR/"
cp "$SRC_DIR/config.json" "$RES_DIR/"

swiftc -O -o "$RES_DIR/app_usage_watcher" "$SRC_DIR/app_usage_watcher.swift"

chmod +x "$MACOS_DIR/IdleMaintenance" "$RES_DIR/"*.py "$RES_DIR/"*.swift

codesign --force --deep --sign "$CODESIGN_IDENTITY" "$APP_PATH" >/dev/null

echo "Built: $APP_PATH"
echo "Launch with: open \"$APP_PATH\""
