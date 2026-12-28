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

var bridgeMode = false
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
    case "--bridge": bridgeMode = true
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

// MARK: - Voice Bridge (--bridge)

private var bridgeStopFlag: sig_atomic_t = 0

private func handleBridgeSignal(_ sig: Int32) {
    bridgeStopFlag = 1
}

private func exactBridgeInt(_ value: Any?) -> Int? {
    guard let num = value as? NSNumber,
          CFGetTypeID(num) != CFBooleanGetTypeID() else {
        return nil
    }
    let d = num.doubleValue
    guard d.isFinite && floor(d) == d && d >= Double(Int.min) && d <= Double(Int.max) else {
        return nil
    }
    return num.intValue
}

private func bridgeErrorExit(_ code: String, detail: [String: Any] = [:], exitCode: Int32 = 1) -> Never {
    var obj = detail
    obj["error"] = code
    if let data = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys]),
       var str = String(data: data, encoding: .utf8) {
        str.append("\n")
        fputs(str, stderr)
    } else {
        fputs("{\"error\":\"\(code)\"}\n", stderr)
    }
    exit(exitCode)
}

private func validateBridgeSocket(path: String) {
    var st = stat()
    guard lstat(path, &st) == 0 else {
        let err = errno
        bridgeErrorExit(err == ENOENT ? "socket_not_found" : "socket_stat_failed", detail: ["path": path, "errno": Int(err)])
    }
    guard (st.st_mode & S_IFMT) == S_IFSOCK else {
        bridgeErrorExit("not_a_socket", detail: ["path": path])
    }
    guard st.st_uid == getuid() else {
        bridgeErrorExit("unsafe_socket_owner", detail: ["path": path, "uid": Int(st.st_uid)])
    }
    let perms = st.st_mode & 0o777
    guard perms == 0o600 else {
        bridgeErrorExit("unsafe_socket_permissions", detail: ["path": path, "mode": String(format: "0o%03o", perms)])
    }
}

private func readSingleLineWithDeadline(fd: Int32, maxBytes: Int, deadline: TimeInterval) -> String? {
    var data = Data()
    var chunk = [UInt8](repeating: 0, count: 4096)
    while true {
        let remaining = deadline - monotonicNow()
        if remaining <= 0 { return nil }
        let pollMs = Int32(min(Double(Int32.max), max(1.0, ceil(remaining * 1000.0))))
        var pfd = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
        let prc = poll(&pfd, 1, pollMs)
        if prc < 0 {
            if errno == EINTR { continue }
            return nil
        }
        if prc == 0 { return nil }
        let toRead = min(chunk.count, (maxBytes + 1) - data.count)
        let n = read(fd, &chunk, toRead)
        if n < 0 {
            if errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK { continue }
            return nil
        }
        if n == 0 { return nil }
        if let nlIdx = chunk[0..<n].firstIndex(of: 0x0A) {
            if nlIdx > 0 { data.append(contentsOf: chunk[0..<nlIdx]) }
            guard data.count <= maxBytes else { return nil }
            return String(data: data, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines)
        }
        data.append(contentsOf: chunk[0..<n])
        if data.count > maxBytes { return nil }
    }
}

private func probeBridgeProtocol(sockPath: String) {
    let fd = socket(AF_UNIX, SOCK_STREAM, 0)
    guard fd >= 0 else {
        bridgeErrorExit("socket_create_failed", detail: ["errno": Int(errno)])
    }
    defer { close(fd) }
    var noSigPipe: Int32 = 1
    _ = setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &noSigPipe, socklen_t(MemoryLayout<Int32>.size))

    let deadline = monotonicNow() + 2.0
    guard connectWithDeadline(fd: fd, path: sockPath, deadline: deadline) else {
        bridgeErrorExit("connect_failed", detail: ["path": sockPath])
    }
    let pingData = "{\"event\":\"ping\"}\n".data(using: .utf8)!
    guard writeAllWithDeadline(fd: fd, data: pingData, deadline: deadline) else {
        bridgeErrorExit("probe_write_failed", detail: ["path": sockPath])
    }
    guard let line = readSingleLineWithDeadline(fd: fd, maxBytes: 16_384, deadline: deadline),
          let respData = line.data(using: .utf8),
          let json = (try? JSONSerialization.jsonObject(with: respData)) as? [String: Any],
          (json["status"] as? String) == "ok" else {
        bridgeErrorExit("probe_invalid_response", detail: ["path": sockPath])
    }
    guard let proto = exactBridgeInt(json["bridge_protocol"]), proto >= 1 else {
        bridgeErrorExit("daemon_protocol_unsupported", detail: ["path": sockPath], exitCode: 2)
    }
}

private enum BridgeFlushStatus {
    case drained
    case wouldBlock
    case brokenPipe
}

private struct BridgeWriteQueue {
    var active: Data? = nil
    var offset: Int = 0
    var pending: [Data] = []
    var pendingBytes: Int = 0
    let maxFrames: Int
    let maxBytes: Int

    var hasData: Bool { active != nil || !pending.isEmpty }
    var isFull: Bool { pending.count >= maxFrames || pendingBytes >= maxBytes }

    mutating func enqueue(_ frame: Data) {
        pending.append(frame)
        pendingBytes += frame.count
    }

    mutating func flush(to fd: Int32, maxBytes: Int = 64 * 1024, maxIters: Int = 16) -> BridgeFlushStatus {
        var totalWritten = 0
        var iters = 0
        while totalWritten < maxBytes && iters < maxIters {
            iters += 1
            if active == nil {
                guard !pending.isEmpty else { return .drained }
                let next = pending.removeFirst()
                pendingBytes -= next.count
                active = next
                offset = 0
            }
            guard let frame = active else { return .drained }
            let remaining = frame.count - offset
            let n: Int = frame.withUnsafeBytes { rawBuf in
                guard let base = rawBuf.baseAddress else { return 0 }
                return Darwin.write(fd, base.advanced(by: offset), remaining)
            }
            if n > 0 {
                totalWritten += n
                offset += n
                if offset >= frame.count {
                    active = nil
                    offset = 0
                }
                continue
            } else if n < 0 {
                let err = errno
                if err == EINTR { continue }
                if err == EAGAIN || err == EWOULDBLOCK { return .wouldBlock }
                return .brokenPipe
            } else {
                return .brokenPipe
            }
        }
        return hasData ? .wouldBlock : .drained
    }
}

private struct BridgeStdoutQueue {
    var active: Data? = nil
    var offset: Int = 0
    var controlFrames: [Data] = []
    var controlBytes: Int = 0
    var mirrorFrames: [Data] = []
    var mirrorBytes: Int = 0
    let maxControlFrames: Int = 256
    let maxControlBytes: Int = 512 * 1024
    let maxMirrorFrames: Int = 64
    let maxMirrorBytes: Int = 256 * 1024

    var hasData: Bool { active != nil || !controlFrames.isEmpty || !mirrorFrames.isEmpty }
    var isControlFull: Bool { controlFrames.count >= maxControlFrames || controlBytes >= maxControlBytes }

    mutating func enqueueControl(_ frame: Data, dropPendingMirrors: Bool = false) {
        if dropPendingMirrors {
            mirrorFrames.removeAll(keepingCapacity: false)
            mirrorBytes = 0
        }
        controlFrames.append(frame)
        controlBytes += frame.count
    }

    mutating func enqueueMirror(_ frame: Data) {
        guard frame.count <= maxMirrorBytes else { return }
        while mirrorFrames.count >= maxMirrorFrames || (mirrorBytes + frame.count > maxMirrorBytes && !mirrorFrames.isEmpty) {
            let dropped = mirrorFrames.removeFirst()
            mirrorBytes -= dropped.count
        }
        mirrorFrames.append(frame)
        mirrorBytes += frame.count
    }

    mutating func flush(to fd: Int32, maxBytes: Int = 64 * 1024, maxIters: Int = 16) -> BridgeFlushStatus {
        var totalWritten = 0
        var iters = 0
        while totalWritten < maxBytes && iters < maxIters {
            iters += 1
            if active == nil {
                if !controlFrames.isEmpty {
                    let next = controlFrames.removeFirst()
                    controlBytes -= next.count
                    active = next
                    offset = 0
                } else if !mirrorFrames.isEmpty {
                    let next = mirrorFrames.removeFirst()
                    mirrorBytes -= next.count
                    active = next
                    offset = 0
                } else {
                    return .drained
                }
            }
            guard let frame = active else { return .drained }
            let remaining = frame.count - offset
            let n: Int = frame.withUnsafeBytes { rawBuf in
                guard let base = rawBuf.baseAddress else { return 0 }
                return Darwin.write(fd, base.advanced(by: offset), remaining)
            }
            if n > 0 {
                totalWritten += n
                offset += n
                if offset >= frame.count {
                    active = nil
                    offset = 0
                }
                continue
            } else if n < 0 {
                let err = errno
                if err == EINTR { continue }
                if err == EAGAIN || err == EWOULDBLOCK { return .wouldBlock }
                return .brokenPipe
            } else {
                return .brokenPipe
            }
        }
        return hasData ? .wouldBlock : .drained
    }
}

private func parseBridgeFrameOp(_ lineData: Data) -> String? {
    guard let obj = (try? JSONSerialization.jsonObject(with: lineData)) as? [String: Any] else {
        return nil
    }
    return obj["op"] as? String
}

private func runBridgeMode(sockPath: String) -> Never {
    signal(SIGTERM, handleBridgeSignal)
    signal(SIGINT, handleBridgeSignal)

    // P1-R04: Validate & configure STDIN/STDOUT non-blocking BEFORE opening any sockets so a closed fd 0/1
    // cannot be silently reused by socket() and any fcntl failure immediately exits non-zero.
    for (fdName, fd) in [("stdin", STDIN_FILENO), ("stdout", STDOUT_FILENO)] {
        let fl = fcntl(fd, F_GETFL, 0)
        guard fl >= 0 else {
            bridgeErrorExit("fcntl_getfl_failed", detail: ["fd": fdName, "errno": Int(errno)])
        }
        guard fcntl(fd, F_SETFL, fl | O_NONBLOCK) == 0 else {
            bridgeErrorExit("fcntl_setfl_nonblock_failed", detail: ["fd": fdName, "errno": Int(errno)])
        }
    }

    validateBridgeSocket(path: sockPath)
    probeBridgeProtocol(sockPath: sockPath)

    // Re-validate right before opening the long-lived control connection.
    validateBridgeSocket(path: sockPath)
    let sockFD = socket(AF_UNIX, SOCK_STREAM, 0)
    guard sockFD >= 0 else {
        bridgeErrorExit("socket_create_failed", detail: ["errno": Int(errno)])
    }
    var noSigPipe: Int32 = 1
    _ = setsockopt(sockFD, SOL_SOCKET, SO_NOSIGPIPE, &noSigPipe, socklen_t(MemoryLayout<Int32>.size))
    guard connectWithDeadline(fd: sockFD, path: sockPath, deadline: monotonicNow() + 2.0) else {
        close(sockFD)
        bridgeErrorExit("connect_failed", detail: ["path": sockPath])
    }

    let sockFl = fcntl(sockFD, F_GETFL, 0)
    guard sockFl >= 0 else {
        let err = Int(errno)
        close(sockFD)
        bridgeErrorExit("fcntl_getfl_failed", detail: ["fd": "socket", "errno": err])
    }
    guard fcntl(sockFD, F_SETFL, sockFl | O_NONBLOCK) == 0 else {
        let err = Int(errno)
        close(sockFD)
        bridgeErrorExit("fcntl_setfl_nonblock_failed", detail: ["fd": "socket", "errno": err])
    }

    let maxBytesPerPollRound = 64 * 1024
    let maxItersPerPollRound = 16
    var stdinBuf = Data()
    var sockBuf = Data()
    var toSock = BridgeWriteQueue(maxFrames: 128, maxBytes: 256 * 1024)
    var toStdout = BridgeStdoutQueue()
    var sockEOF = false
    var gotSuperseded = false
    var drainDeadline: TimeInterval? = nil
    var chunk = [UInt8](repeating: 0, count: 8192)

    func closeAndExit(_ code: Int32) -> Never {
        close(sockFD)
        exit(code)
    }

    func drainStdinFrames() {
        while !toSock.isFull, let nlIdx = stdinBuf.firstIndex(of: 0x0A) {
            if nlIdx - stdinBuf.startIndex > 16_384 {
                closeAndExit(1)
            }
            let frame = Data(stdinBuf[stdinBuf.startIndex...nlIdx])
            stdinBuf.removeSubrange(stdinBuf.startIndex...nlIdx)
            toSock.enqueue(frame)
        }
        if stdinBuf.count > 16_384 {
            closeAndExit(1)
        }
    }

    func drainSockFrames() {
        while !gotSuperseded && !toStdout.isControlFull, let nlIdx = sockBuf.firstIndex(of: 0x0A) {
            if nlIdx - sockBuf.startIndex > 65_536 {
                sockEOF = true
                return
            }
            let linePayload = Data(sockBuf[sockBuf.startIndex..<nlIdx])
            let frame = Data(sockBuf[sockBuf.startIndex...nlIdx])
            sockBuf.removeSubrange(sockBuf.startIndex...nlIdx)
            let op = parseBridgeFrameOp(linePayload)
            if op == "mirror_event" {
                toStdout.enqueueMirror(frame)
            } else {
                let isSup = (op == "lease_superseded")
                if isSup {
                    gotSuperseded = true
                }
                toStdout.enqueueControl(frame, dropPendingMirrors: isSup)
            }
        }
        if sockBuf.count > 65_536 {
            sockEOF = true
        }
    }

    while bridgeStopFlag == 0 {
        if !stdinBuf.isEmpty && !toSock.isFull {
            drainStdinFrames()
        }
        if !sockBuf.isEmpty && !gotSuperseded && !toStdout.isControlFull {
            drainSockFrames()
        }
        if sockEOF || gotSuperseded {
            if !toStdout.hasData {
                closeAndExit(0)
            }
            if drainDeadline == nil {
                drainDeadline = monotonicNow() + 0.25
            } else if monotonicNow() >= drainDeadline! {
                closeAndExit(0)
            }
        }

        // Always monitor STDIN_FILENO even when STDOUT_FILENO is stalled/backpressured!
        let stdinEvents: Int16 = toSock.isFull ? 0 : Int16(POLLIN)
        let stdoutEvents: Int16 = toStdout.hasData ? Int16(POLLOUT) : 0
        var sockEvents: Int16 = 0
        if !sockEOF {
            // Keep reading daemon frames while control queue has capacity so control frames never stall behind mirrors.
            if !gotSuperseded && !toStdout.isControlFull {
                sockEvents |= Int16(POLLIN)
            }
            if toSock.hasData {
                sockEvents |= Int16(POLLOUT)
            }
        }

        var pfds = [
            pollfd(fd: STDIN_FILENO, events: stdinEvents, revents: 0),
            pollfd(fd: STDOUT_FILENO, events: stdoutEvents, revents: 0),
            pollfd(fd: sockEOF ? -1 : sockFD, events: sockEvents, revents: 0),
        ]

        let pollTimeoutMs: Int32
        if let dd = drainDeadline {
            let remMs = Int32(max(1.0, min(100.0, ceil((dd - monotonicNow()) * 1000.0))))
            pollTimeoutMs = remMs
        } else {
            pollTimeoutMs = 100
        }
        let prc = poll(&pfds, nfds_t(pfds.count), pollTimeoutMs)
        if prc < 0 {
            if errno == EINTR { continue }
            closeAndExit(1)
        }
        if prc == 0 { continue }

        // 1. Prioritize STDIN_FILENO so stdin EOF/POLLHUP closes sockFD immediately even during stdout backpressure.
        let inRev = pfds[0].revents
        if (inRev & Int16(POLLNVAL)) != 0 {
            closeAndExit(0)
        }
        if (inRev & Int16(POLLIN)) != 0 {
            var stdinReadBytes = 0
            var stdinReadIters = 0
            while !toSock.isFull && stdinReadBytes < maxBytesPerPollRound && stdinReadIters < maxItersPerPollRound {
                stdinReadIters += 1
                let n = Darwin.read(STDIN_FILENO, &chunk, chunk.count)
                if n > 0 {
                    stdinReadBytes += n
                    stdinBuf.append(contentsOf: chunk[0..<n])
                    drainStdinFrames()
                    if !sockEOF && toSock.hasData {
                        if toSock.flush(to: sockFD, maxBytes: maxBytesPerPollRound, maxIters: maxItersPerPollRound) == .brokenPipe {
                            sockEOF = true
                        }
                    }
                } else if n == 0 {
                    closeAndExit(0)
                } else {
                    let err = errno
                    if err == EINTR { continue }
                    if err == EAGAIN || err == EWOULDBLOCK { break }
                    closeAndExit(0)
                }
            }
        }
        if (inRev & Int16(POLLHUP | POLLERR)) != 0 && (inRev & Int16(POLLIN)) == 0 {
            closeAndExit(0)
        }

        // 2. Drain queued complete frames to STDOUT_FILENO without splitting active frames.
        let outRev = pfds[1].revents
        if (outRev & Int16(POLLERR | POLLHUP | POLLNVAL)) != 0 {
            closeAndExit(0)
        }
        if (outRev & Int16(POLLOUT)) != 0 {
            if toStdout.flush(to: STDOUT_FILENO, maxBytes: maxBytesPerPollRound, maxIters: maxItersPerPollRound) == .brokenPipe {
                closeAndExit(0)
            }
            if !sockBuf.isEmpty && !gotSuperseded && !toStdout.isControlFull {
                drainSockFrames()
            }
        }

        // 3. Multiplex sockFD write & read (bounded per-round budget prevents starving STDIN EOF on mirror floods).
        if !sockEOF {
            let sockRev = pfds[2].revents
            if (sockRev & Int16(POLLOUT)) != 0 {
                if toSock.flush(to: sockFD, maxBytes: maxBytesPerPollRound, maxIters: maxItersPerPollRound) == .brokenPipe {
                    sockEOF = true
                }
                if !stdinBuf.isEmpty && !toSock.isFull {
                    drainStdinFrames()
                }
            }
            if !sockEOF && (sockRev & Int16(POLLIN)) != 0 {
                var sockReadBytes = 0
                var sockReadIters = 0
                while !toStdout.isControlFull && !gotSuperseded && sockReadBytes < maxBytesPerPollRound && sockReadIters < maxItersPerPollRound {
                    sockReadIters += 1
                    let n = Darwin.read(sockFD, &chunk, chunk.count)
                    if n > 0 {
                        sockReadBytes += n
                        sockBuf.append(contentsOf: chunk[0..<n])
                        drainSockFrames()
                        if toStdout.hasData {
                            if toStdout.flush(to: STDOUT_FILENO, maxBytes: maxBytesPerPollRound, maxIters: maxItersPerPollRound) == .brokenPipe {
                                closeAndExit(0)
                            }
                        }
                    } else if n == 0 {
                        sockEOF = true
                        break
                    } else {
                        let err = errno
                        if err == EINTR { continue }
                        if err == EAGAIN || err == EWOULDBLOCK { break }
                        sockEOF = true
                        break
                    }
                }
            }
            if !sockEOF && (sockRev & Int16(POLLHUP | POLLERR | POLLNVAL)) != 0 && (sockRev & Int16(POLLIN)) == 0 {
                sockEOF = true
            }
        }
    }

    closeAndExit(0)
}

if bridgeMode {
    runBridgeMode(sockPath: sockPath)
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

private let maxTernPaneID: UInt64 = 9_007_199_254_740_991

private func normalizeTernPane(_ raw: String?) -> String? {
    guard let s = raw else { return nil }
    let trimmed = s.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !trimmed.isEmpty else { return nil }
    if trimmed.count > 1 && trimmed.utf8.first == 0x30 {
        return nil
    }
    guard trimmed.utf8.allSatisfy({ $0 >= 0x30 && $0 <= 0x39 }),
          let val = UInt64(trimmed),
          val <= maxTernPaneID else {
        return nil
    }
    return trimmed
}

var payload: [String: Any] = ["agent": String(agent.trimmingCharacters(in: .whitespacesAndNewlines).lowercased().prefix(32)), "event": finalEvent, "session": sessionID]
if dryRun { payload["dry_run"] = true }
if isQuestion { payload["question"] = true }
if let sr = simRoute { payload["sim_route"] = sr }
if let srp = simRoutePost { payload["sim_route_post"] = srp }
if let proj = projectName, !proj.isEmpty { payload["project"] = String(proj.prefix(40)) }
if let tn = toolName, !tn.isEmpty { payload["tool"] = String(tn.prefix(40)) }
if let dt = dedupToolName, !dt.isEmpty { payload["dedup_tool"] = String(dt.prefix(40)) }
if let tx = textOverride, !tx.isEmpty { payload["text"] = String(tx.prefix(120)) }
let hookEnv = ProcessInfo.processInfo.environment
if let ternPane = normalizeTernPane(hookEnv["TERN_PANE"]) {
    payload["tern_pane"] = ternPane
    if let tp = hookEnv["TERM_PROGRAM"]?.trimmingCharacters(in: .whitespacesAndNewlines), !tp.isEmpty {
        payload["term_program"] = String(tp.prefix(64))
    }
}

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
