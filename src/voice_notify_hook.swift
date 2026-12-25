import Darwin
import Foundation

// Ultra-fast fire-and-forget UDS hook client (<15 ms typical, strict 80 ms socket deadline, always exits 0).
signal(SIGPIPE, SIG_IGN)

private func monotonicNow() -> TimeInterval {
    Double(clock_gettime_nsec_np(CLOCK_MONOTONIC)) / 1_000_000_000.0
}

// Unified 80 ms monotonic end-to-end budget shared across stdin read and UDS connect/write/read (MEDIUM-04).
let processDeadline = monotonicNow() + 0.08

private func resolveDefaultSockPath() -> String {
    let env = ProcessInfo.processInfo.environment
    if let envSock = env["VOICE_NOTIFY_SOCK"]?.trimmingCharacters(in: .whitespacesAndNewlines), !envSock.isEmpty {
        return (envSock as NSString).expandingTildeInPath
    }
    if let envDir = env["VOICE_NOTIFY_BASE_DIR"]?.trimmingCharacters(in: .whitespacesAndNewlines), !envDir.isEmpty {
        let dir = (envDir as NSString).expandingTildeInPath
        return (dir as NSString).appendingPathComponent("notify.sock")
    }
    let cfgPath = (NSHomeDirectory() as NSString).appendingPathComponent(".config/voice-notify/base_dir")
    if let raw = try? String(contentsOfFile: cfgPath, encoding: .utf8) {
        let firstLine = raw.split(whereSeparator: \.isNewline).first.map(String.init)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        if !firstLine.isEmpty {
            let dir = (firstLine as NSString).expandingTildeInPath
            return (dir as NSString).appendingPathComponent("notify.sock")
        }
    }
    return (NSHomeDirectory() as NSString).appendingPathComponent("Library/Application Support/voice-notify/notify.sock")
}

var agent = "claude"
var eventOverride: String? = nil
var emitEmptyJSON = false
var sockPath = resolveDefaultSockPath()
var dryRun = false
var simRoute: String? = nil
var simRoutePost: String? = nil
var projectOverride: String? = nil
var textOverride: String? = nil
var includeContext = false
var allowSubagent = false

let args = CommandLine.arguments
var i = 1
while i < args.count {
    switch args[i] {
    case "--agent": if i + 1 < args.count { agent = args[i + 1]; i += 1 }
    case "--event": if i + 1 < args.count { eventOverride = args[i + 1]; i += 1 }
    case "--sock": if i + 1 < args.count { sockPath = args[i + 1]; i += 1 }
    case "--sim-route": if i + 1 < args.count { simRoute = args[i + 1]; i += 1 }
    case "--sim-route-post": if i + 1 < args.count { simRoutePost = args[i + 1]; i += 1 }
    case "--project": if i + 1 < args.count { projectOverride = args[i + 1]; i += 1 }
    case "--text": if i + 1 < args.count { textOverride = args[i + 1]; i += 1 }
    case "--include-context": includeContext = true
    case "--allow-subagent": allowSubagent = true
    case "--emit-empty-json": emitEmptyJSON = true
    case "--dry-run": dryRun = true
    default: break
    }
    i += 1
}

func finish() -> Never {
    if emitEmptyJSON {
        print("{}")
    }
    exit(0)
}

private func basename(_ path: String) -> String {
    let trimmed = path.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !trimmed.isEmpty else { return "" }
    return URL(fileURLWithPath: trimmed).lastPathComponent
}

/// Bounded non-blocking stdin read capped by a monotonic deadline so an unclosed pipe never stalls the hook.
private func readBoundedStdin(maxBytes: Int = 1_048_576, deadline: TimeInterval) -> (data: Data, truncated: Bool) {
    let origFlags = fcntl(STDIN_FILENO, F_GETFL, 0)
    if origFlags >= 0 {
        _ = fcntl(STDIN_FILENO, F_SETFL, origFlags | O_NONBLOCK)
    }
    defer {
        if origFlags >= 0 {
            _ = fcntl(STDIN_FILENO, F_SETFL, origFlags)
        }
    }

    var out = Data()
    var truncated = false
    var buf = [UInt8](repeating: 0, count: 65_536)
    let limit = maxBytes + 1
    while out.count < limit {
        let remaining = deadline - monotonicNow()
        if remaining <= 0 { break }
        let pollMs = Int32(min(Double(Int32.max), max(1.0, ceil(remaining * 1000.0))))
        var pfd = pollfd(fd: STDIN_FILENO, events: Int16(POLLIN), revents: 0)
        let prc = poll(&pfd, 1, pollMs)
        if prc < 0 {
            if errno == EINTR { continue }
            break
        }
        if prc == 0 { break }

        let toRead = min(buf.count, limit - out.count)
        let n = read(STDIN_FILENO, &buf, toRead)
        if n < 0 {
            if errno == EINTR { continue }
            if errno == EAGAIN || errno == EWOULDBLOCK { continue }
            break
        }
        if n == 0 { break }
        out.append(contentsOf: buf[0..<n])
        if out.count > maxBytes {
            truncated = true
            break
        }
    }
    return (out, truncated)
}

private func isAsciiWhitespaceOnly(_ data: Data) -> Bool {
    for b in data {
        if b != 0x20 && b != 0x09 && b != 0x0A && b != 0x0D {
            return false
        }
    }
    return true
}

private func connectWithDeadline(fd: Int32, path: String, deadline: TimeInterval) -> Bool {
    var addr = sockaddr_un()
    addr.sun_family = sa_family_t(AF_UNIX)
    let bytes = path.utf8CString
    guard bytes.count <= MemoryLayout.size(ofValue: addr.sun_path) else { return false }
    withUnsafeMutablePointer(to: &addr.sun_path) { ptr in
        ptr.withMemoryRebound(to: CChar.self, capacity: bytes.count) { dst in
            for j in 0..<bytes.count { dst[j] = bytes[j] }
        }
    }

    let origFlags = fcntl(fd, F_GETFL, 0)
    guard origFlags >= 0, fcntl(fd, F_SETFL, origFlags | O_NONBLOCK) == 0 else { return false }
    defer { _ = fcntl(fd, F_SETFL, origFlags) }

    let len = socklen_t(MemoryLayout<sockaddr_un>.size)
    let rc = withUnsafePointer(to: &addr) { ptr in
        ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { connect(fd, $0, len) }
    }
    if rc == 0 { return true }
    guard errno == EINPROGRESS || errno == EAGAIN else { return false }

    while true {
        let remaining = deadline - monotonicNow()
        if remaining <= 0 { return false }
        let pollMs = Int32(min(Double(Int32.max), max(1.0, ceil(remaining * 1000.0))))
        var pfd = pollfd(fd: fd, events: Int16(POLLOUT), revents: 0)
        let prc = poll(&pfd, 1, pollMs)
        if prc < 0 {
            if errno == EINTR { continue }
            return false
        }
        if prc == 0 { return false }
        var soErr: Int32 = 0
        var errLen = socklen_t(MemoryLayout<Int32>.size)
        if getsockopt(fd, SOL_SOCKET, SO_ERROR, &soErr, &errLen) != 0 || soErr != 0 {
            return false
        }
        return true
    }
}

private func writeAllWithDeadline(fd: Int32, data: Data, deadline: TimeInterval) -> Bool {
    return data.withUnsafeBytes { rawBuf -> Bool in
        guard let basePtr = rawBuf.baseAddress else { return true }
        var offset = 0
        let total = data.count
        while offset < total {
            let remaining = deadline - monotonicNow()
            if remaining <= 0 { return false }
            let pollMs = Int32(min(Double(Int32.max), max(1.0, ceil(remaining * 1000.0))))
            var pfd = pollfd(fd: fd, events: Int16(POLLOUT), revents: 0)
            let prc = poll(&pfd, 1, pollMs)
            if prc < 0 {
                if errno == EINTR { continue }
                return false
            }
            if prc == 0 { return false }

            let n = write(fd, basePtr.advanced(by: offset), total - offset)
            if n < 0 {
                if errno == EINTR { continue }
                if errno == EAGAIN || errno == EWOULDBLOCK { continue }
                return false
            }
            if n == 0 { return false }
            offset += n
        }
        return true
    }
}

private func drainResponseLineWithDeadline(fd: Int32, deadline: TimeInterval) {
    var buf = [UInt8](repeating: 0, count: 256)
    var total = 0
    while total < 1024 {
        let remaining = deadline - monotonicNow()
        if remaining <= 0 { return }
        let pollMs = Int32(min(Double(Int32.max), max(1.0, ceil(remaining * 1000.0))))
        var pfd = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
        let prc = poll(&pfd, 1, pollMs)
        if prc < 0 {
            if errno == EINTR { continue }
            return
        }
        if prc == 0 { return }
        let n = read(fd, &buf, buf.count)
        if n <= 0 { return }
        total += n
        if buf[0..<n].contains(0x0A) { return }
    }
}

/// Claude's Stop payload lists in-flight work in `background_tasks`. While it is non-empty the session is only
/// paused and normally wakes itself up, so the turn is not a completion (same policy as agy `fullyIdle == false`).
private func hasClaudeBackgroundTasks(_ json: [String: Any]) -> Bool {
    !((json["background_tasks"] as? [Any]) ?? []).isEmpty
}

/// The voice-summary mod sets VOICE_NOTIFY_SUMMARY=1 while loaded and announces these events itself.
private func isAnnouncedBySummaryMod(_ json: [String: Any]) -> Bool {
    guard ProcessInfo.processInfo.environment["VOICE_NOTIFY_SUMMARY"] == "1" else { return false }
    if (json["notification_type"] as? String)?.lowercased() == "permission_prompt" { return true }
    switch json["hook_event_name"] as? String {
    case "Stop", "PermissionRequest": return true
    case "PreToolUse": return ["AskUserQuestion", "ExitPlanMode"].contains(json["tool_name"] as? String ?? "")
    default: return false
    }
}

/// Claude fires both PreToolUse and PermissionRequest for these tools: one question to the user, not two alerts.
private func isClaudeQuestion(_ json: [String: Any]) -> Bool {
    let hn = (json["hook_event_name"] as? String) ?? (json["hookEventName"] as? String) ?? ""
    return ["PreToolUse", "PermissionRequest"].contains(hn)
        && ["AskUserQuestion", "ExitPlanMode"].contains(json["tool_name"] as? String ?? "")
}

private let ignoredLifecycleHooks: Set<String> = [
    "sessionstart",
    "sessionend",
    "posttooluse",
    "posttoolusefailure",
    "preinvocation",
    "postinvocation",
    "userpromptsubmit",
    "subagentstart",
    "subagentstop",
    "precompact",
    "teammateidle",
    "taskcompleted",
]

private func mapClaudeEvent(_ json: [String: Any]) -> String? {
    if let nt = (json["notification_type"] as? String)?.lowercased(), !nt.isEmpty {
        switch nt {
        case "permission_prompt": return "permission_prompt"
        case "idle_prompt", "elicitation_dialog": return "needs_input"
        case "auth_success": return "auth_success"
        default: return "notification"
        }
    }
    if let hn = (json["hook_event_name"] as? String) ?? (json["hookEventName"] as? String), !hn.isEmpty {
        if ignoredLifecycleHooks.contains(hn.lowercased()) { return nil }
        switch hn {
        case "Stop": return hasClaudeBackgroundTasks(json) ? nil : "stop"
        case "StopFailure", "PermissionDenied": return "error"
        case "PermissionRequest": return "permission_prompt"
        case "Elicitation": return "needs_input"
        case "PreToolUse":
            if let tn = json["tool_name"] as? String, tn == "AskUserQuestion" || tn == "ExitPlanMode" {
                return "needs_input"
            }
            return nil
        case "Notification": return "notification"
        default: return hn.lowercased()
        }
    }
    return "notification"
}

private func mapCodexEvent(_ json: [String: Any]) -> String? {
    let hn = (json["hook_event_name"] as? String) ?? (json["hookEventName"] as? String) ?? ""
    if !hn.isEmpty && ignoredLifecycleHooks.contains(hn.lowercased()) { return nil }
    switch hn {
    case "Stop": return "stop"
    case "PermissionRequest": return "permission_prompt"
    case "PreToolUse":
        if let tn = (json["tool_name"] as? String) ?? ((json["toolCall"] as? [String: Any])?["name"] as? String),
           tn == "request_user_input" || tn == "request_user_input_async" {
            return "needs_input"
        }
        return nil
    case "Notification": return "notification"
    default:
        return hn.isEmpty ? "stop" : hn.lowercased()
    }
}

private func isAgySubagent(_ json: [String: Any]) -> Bool {
    let cid = (json["conversationId"] as? String) ?? ""
    let rootCid = (json["rootConversationId"] as? String) ?? ""
    return !rootCid.isEmpty && !cid.isEmpty && rootCid != cid
}

/// Intentional precedence (L4):
/// 1) USER_CANCELED is always suppressed.
/// 2) ERROR / budget exhaustion ALWAYS alerts ("error"), even when fullyIdle == false.
/// 3) Normal Stop is suppressed when fullyIdle == false (background tasks still running).
private func mapAgyStopEvent(_ json: [String: Any]) -> String? {
    let reason = ((json["terminationReason"] as? String) ?? "").uppercased()
    if reason == "USER_CANCELED" {
        return nil
    }
    if reason == "ERROR"
        || reason == "MAX_INVOCATIONS"
        || reason == "MAX_FORCED_INVOCATIONS"
        || reason == "MAX_TOKEN_BUDGET_EXCEEDED" {
        return "error"
    }
    if let fullyIdle = json["fullyIdle"] as? Bool, !fullyIdle {
        return nil
    }
    return "stop"
}

private func mapAgyEvent(_ json: [String: Any], allowSubagent: Bool) -> String? {
    if isAgySubagent(json) && !allowSubagent {
        return nil
    }
    let hn = (json["hookEventName"] as? String) ?? (json["hook_event_name"] as? String) ?? ""
    if !hn.isEmpty && ignoredLifecycleHooks.contains(hn.lowercased()) {
        return nil
    }
    switch hn {
    case "Stop":
        return mapAgyStopEvent(json)
    case "PreToolUse":
        if let toolCall = json["toolCall"] as? [String: Any],
           let name = toolCall["name"] as? String {
            if name == "ask_question" {
                return "needs_input"
            }
            return nil
        }
        return nil
    case "Notification":
        return "notification"
    case "PermissionRequest":
        return "permission_prompt"
    default:
        if !hn.isEmpty {
            return hn.lowercased()
        }
        return "stop"
    }
}

// Fast check: if SSD isn't mounted or socket missing, exit silently immediately.
guard access(sockPath, F_OK) == 0 else { finish() }

if agent.lowercased() == "claude",
   textOverride == nil,
   ProcessInfo.processInfo.environment["VOICE_NOTIFY_SUMMARY"] == "1",
   let ev = eventOverride?.lowercased(),
   ev == "stop" || ev == "permission_prompt" || ev == "permission_request" {
    finish()
}

var eventName: String? = eventOverride
var sessionID = "default"
var projectName: String? = projectOverride
var toolName: String? = nil
var dedupToolName: String? = nil
var isQuestion = false

// Read stdin only if non-TTY (bounded by <= 40 ms slice inside the unified 80 ms processDeadline).
if isatty(STDIN_FILENO) == 0 {
    let stdinDeadline = min(monotonicNow() + 0.04, processDeadline)
    let (stdinData, stdinTruncated) = readBoundedStdin(deadline: stdinDeadline)
    if !isAsciiWhitespaceOnly(stdinData) {
        guard !stdinTruncated,
              let json = (try? JSONSerialization.jsonObject(with: stdinData)) as? [String: Any] else {
            // Fail closed on truncated or unparseable non-empty stdin so suppression guards are never bypassed.
            finish()
        }
        if let sid = (json["session_id"] as? String)
            ?? (json["thread_id"] as? String)
            ?? (json["conversationId"] as? String)
            ?? (json["rootConversationId"] as? String), !sid.isEmpty {
            sessionID = sid
        }
        let lowerAgent = agent.lowercased()
        if lowerAgent == "claude", textOverride == nil, isAnnouncedBySummaryMod(json) { finish() }
        if eventOverride == nil {
            if lowerAgent == "agy" {
                eventName = mapAgyEvent(json, allowSubagent: allowSubagent)
            } else if lowerAgent == "codex" {
                eventName = mapCodexEvent(json)
            } else {
                eventName = mapClaudeEvent(json)
            }
        } else if lowerAgent == "agy" {
            // Preserve explicit --event overrides for non-Stop hooks, while still guarding Stop subagents/cancels/bg tasks.
            if !allowSubagent && isAgySubagent(json) {
                eventName = nil
            } else if eventOverride == "stop" {
                let hn = (json["hookEventName"] as? String) ?? (json["hook_event_name"] as? String) ?? ""
                if hn == "Stop" || hn.isEmpty {
                    eventName = mapAgyStopEvent(json)
                }
            }
        } else if lowerAgent == "claude", eventOverride == "stop", hasClaudeBackgroundTasks(json) {
            eventName = nil
        }

        if lowerAgent == "claude", isClaudeQuestion(json) {
            eventName = "needs_input"
            isQuestion = true
        }

        let rawToolName: String? = {
            if let tn = json["tool_name"] as? String, !tn.isEmpty {
                return tn
            }
            if let tc = json["toolCall"] as? [String: Any], let tn = tc["name"] as? String, !tn.isEmpty {
                return tn
            }
            return nil
        }()

        if isQuestion {
            dedupToolName = nil
            toolName = nil
        } else if let rawTool = rawToolName {
            dedupToolName = rawTool
            if includeContext {
                toolName = rawTool
            }
        }

        if includeContext {
            if projectName == nil {
                if let cwd = json["cwd"] as? String, !cwd.isEmpty {
                    projectName = basename(cwd)
                } else if let ws = json["workspacePaths"] as? [String], let first = ws.first, !first.isEmpty {
                    projectName = basename(first)
                }
            }
        }
    }
}

guard let finalEvent = eventName, !finalEvent.isEmpty else {
    finish()
}

var payload: [String: Any] = ["agent": agent.lowercased(), "event": finalEvent, "session": sessionID]
if dryRun { payload["dry_run"] = true }
if isQuestion { payload["question"] = true }
if let sr = simRoute { payload["sim_route"] = sr }
if let srp = simRoutePost { payload["sim_route_post"] = srp }
if let proj = projectName, !proj.isEmpty { payload["project"] = String(proj.prefix(40)) }
if let tn = toolName, !tn.isEmpty { payload["tool"] = String(tn.prefix(40)) }
if let dt = dedupToolName, !dt.isEmpty { payload["dedup_tool"] = String(dt.prefix(40)) }
if let tx = textOverride, !tx.isEmpty { payload["text"] = String(tx.prefix(120)) }

guard let body = try? JSONSerialization.data(withJSONObject: payload),
      let lineData = String(data: body, encoding: .utf8).map({ ($0 + "\n").data(using: .utf8)! }) else { finish() }

let fd = socket(AF_UNIX, SOCK_STREAM, 0)
guard fd >= 0 else { finish() }
defer { close(fd) }

// Strict 80 ms end-to-end socket deadline + verified setsockopt so hooks never stall or crash on SIGPIPE.
var noSigPipe: Int32 = 1
var tv = timeval(tv_sec: 0, tv_usec: 80_000)
guard setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &noSigPipe, socklen_t(MemoryLayout<Int32>.size)) == 0,
      setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size)) == 0,
      setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size)) == 0 else {
    finish()
}

let deadline = processDeadline
guard monotonicNow() < deadline else { finish() }
guard connectWithDeadline(fd: fd, path: sockPath, deadline: deadline) else { finish() }
guard writeAllWithDeadline(fd: fd, data: lineData, deadline: deadline) else { finish() }
drainResponseLineWithDeadline(fd: fd, deadline: deadline)
finish()
