import AVFoundation
import CoreAudio
import Darwin
import Foundation

// MARK: - Monotonic Clock

private func monotonicNow() -> TimeInterval {
    Double(clock_gettime_nsec_np(CLOCK_MONOTONIC)) / 1_000_000_000.0
}

// MARK: - CoreAudio Route Gate (in-process, ~7 ms, fail-closed on unknown mic/output)

enum MicrophoneState: Equatable {
    case idle
    case busy
    case unknown(OSStatus)

    var label: String {
        switch self {
        case .idle: return "idle"
        case .busy: return "busy"
        case .unknown(let st): return "unknown(\(st))"
        }
    }

    var isBusy: Bool {
        if case .busy = self { return true }
        return false
    }
}

struct AudioDeviceSnapshot {
    let id: AudioDeviceID
    let status: OSStatus
    let name: String
    let uid: String
    let transport: String
    let dataSource: String
    let dataSourceFourCC: String
    let micState: MicrophoneState
}

struct RouteVerdict {
    let allowed: Bool
    let reason: String
    let output: AudioDeviceSnapshot
    let input: AudioDeviceSnapshot
}

private func defaultDeviceIDWithStatus(selector: AudioObjectPropertySelector) -> (AudioDeviceID, OSStatus) {
    var deviceID = AudioDeviceID(kAudioObjectUnknown)
    var size = UInt32(MemoryLayout<AudioDeviceID>.size)
    var address = AudioObjectPropertyAddress(
        mSelector: selector,
        mScope: kAudioObjectPropertyScopeGlobal,
        mElement: kAudioObjectPropertyElementMain
    )
    let st = AudioObjectGetPropertyData(
        AudioObjectID(kAudioObjectSystemObject), &address, 0, nil, &size, &deviceID
    )
    if st != noErr {
        return (AudioDeviceID(kAudioObjectUnknown), st)
    }
    return (deviceID, noErr)
}

private func stringProp(_ dev: AudioDeviceID, _ selector: AudioObjectPropertySelector) -> String {
    guard dev != AudioDeviceID(kAudioObjectUnknown) else { return "" }
    var address = AudioObjectPropertyAddress(
        mSelector: selector, mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain
    )
    var value: Unmanaged<CFString>?
    var size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
    if AudioObjectGetPropertyData(dev, &address, 0, nil, &size, &value) == noErr,
       let str = value?.takeRetainedValue() {
        return str as String
    }
    return ""
}

private func uint32PropWithStatus(
    _ dev: AudioDeviceID,
    _ selector: AudioObjectPropertySelector,
    scope: AudioObjectPropertyScope = kAudioObjectPropertyScopeGlobal
) -> (UInt32?, OSStatus) {
    guard dev != AudioDeviceID(kAudioObjectUnknown) else {
        return (nil, OSStatus(kAudioHardwareBadDeviceError))
    }
    var address = AudioObjectPropertyAddress(
        mSelector: selector, mScope: scope, mElement: kAudioObjectPropertyElementMain
    )
    var val: UInt32 = 0
    var size = UInt32(MemoryLayout<UInt32>.size)
    let st = AudioObjectGetPropertyData(dev, &address, 0, nil, &size, &val)
    return st == noErr ? (val, noErr) : (nil, st)
}

private func fourCCString(_ t: UInt32?) -> String {
    guard let t = t else { return "" }
    let bytes: [UInt8] = [
        UInt8((t >> 24) & 0xFF), UInt8((t >> 16) & 0xFF),
        UInt8((t >> 8) & 0xFF), UInt8(t & 0xFF),
    ]
    return String(bytes: bytes, encoding: .ascii)?.trimmingCharacters(in: .whitespaces) ?? String(format: "0x%08x", t)
}

private func dataSourceInfo(_ dev: AudioDeviceID, scope: AudioObjectPropertyScope) -> (name: String, fourCC: String) {
    guard var id = uint32PropWithStatus(dev, kAudioDevicePropertyDataSource, scope: scope).0 else { return ("", "") }
    let code = fourCCString(id)
    var value: Unmanaged<CFString>?
    var status: OSStatus = -1
    withUnsafeMutablePointer(to: &id) { idPtr in
        withUnsafeMutablePointer(to: &value) { valPtr in
            var translation = AudioValueTranslation(
                mInputData: UnsafeMutableRawPointer(idPtr),
                mInputDataSize: UInt32(MemoryLayout<UInt32>.size),
                mOutputData: UnsafeMutableRawPointer(valPtr),
                mOutputDataSize: UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
            )
            var size = UInt32(MemoryLayout<AudioValueTranslation>.size)
            var address = AudioObjectPropertyAddress(
                mSelector: kAudioDevicePropertyDataSourceNameForIDCFString,
                mScope: scope,
                mElement: kAudioObjectPropertyElementMain
            )
            status = AudioObjectGetPropertyData(dev, &address, 0, nil, &size, &translation)
        }
    }
    if status == noErr, let str = value?.takeRetainedValue() {
        return (str as String, code)
    }
    return ("", code)
}

private func transportFourCC(_ t: UInt32?) -> String {
    let s = fourCCString(t)
    return s.isEmpty ? "unknown" : s
}

private let speakerKeywords = [
    "speaker", "扬声器", "スピーカー", "soundbar", "display", "monitor", "hdmi",
]

private final class PlaybackDelegate: NSObject, AVAudioPlayerDelegate {
    private let lock = NSLock()
    private var _finished = false
    private var _succeeded = false
    private var _decodeError: String? = nil

    func audioPlayerDidFinishPlaying(_ player: AVAudioPlayer, successfully flag: Bool) {
        lock.lock()
        _finished = true
        _succeeded = flag
        lock.unlock()
    }

    func audioPlayerDecodeErrorDidOccur(_ player: AVAudioPlayer, error: Error?) {
        lock.lock()
        _finished = true
        _succeeded = false
        _decodeError = error.map { "\($0)" } ?? "unknown_decode_error"
        lock.unlock()
    }

    func snapshot() -> (finished: Bool, succeeded: Bool, decodeError: String?) {
        lock.lock()
        defer { lock.unlock() }
        return (_finished, _succeeded, _decodeError)
    }
}

private func runSelfTestRoute() -> Int32 {
    func snap(
        id: AudioDeviceID = 1,
        status: OSStatus = noErr,
        name: String,
        transport: String,
        ds: String = "",
        dsCode: String = "",
        mic: MicrophoneState = .idle
    ) -> AudioDeviceSnapshot {
        AudioDeviceSnapshot(
            id: id,
            status: status,
            name: name,
            uid: "test-uid",
            transport: transport,
            dataSource: ds,
            dataSourceFourCC: dsCode,
            micState: mic
        )
    }

    let idleIn = snap(name: "Test Mic", transport: "blue", mic: .idle)
    let busyIn = snap(name: "Test Mic", transport: "blue", mic: .busy)
    let unknownIn = snap(name: "Test Mic", transport: "blue", mic: .unknown(OSStatus(kAudioHardwareBadDeviceError)))

    let strictCases: [(String, AudioDeviceSnapshot, AudioDeviceSnapshot, Bool, String)] = [
        ("bt_headphones_idle", snap(name: "AirPods Pro", transport: "blue"), idleIn, true, "headphones_ready"),
        ("bt_speaker_blocked", snap(name: "JBL Speaker", transport: "blue"), idleIn, false, "blocked_transport"),
        ("bt_soundbar_blocked", snap(name: "Living Room Soundbar", transport: "blue"), idleIn, false, "blocked_transport"),
        ("wired_hdpn_fourcc", snap(name: "Built-in Output", transport: "bltn", ds: "External", dsCode: "hdpn"), idleIn, true, "headphones_ready"),
        ("wired_zh_headphone", snap(name: "内置输出", transport: "bltn", ds: "外置耳机", dsCode: ""), idleIn, true, "headphones_ready"),
        ("builtin_speakers", snap(name: "MacBook Pro Speakers", transport: "bltn", ds: "Internal Speakers", dsCode: "ispk"), idleIn, false, "blocked_transport"),
        ("usb_dac_named", snap(name: "USB-C Audio DAC", transport: "usb"), idleIn, true, "headphones_ready"),
        ("usb_unnamed_blocked", snap(name: "   ", transport: "usb"), idleIn, false, "blocked_transport"),
        ("usb_speaker_blocked", snap(name: "USB Desk Speaker", transport: "usb"), idleIn, false, "blocked_transport"),
        ("hdmi_blocked", snap(name: "Monitor Audio", transport: "hdmi"), idleIn, false, "blocked_transport"),
        ("virt_blocked", snap(name: "Virtual Audio Device", transport: "virt"), idleIn, false, "blocked_transport"),
        ("mic_busy_blocked", snap(name: "AirPods Pro", transport: "blue"), busyIn, false, "blocked_mic_busy"),
        ("mic_unknown_blocked", snap(name: "AirPods Pro", transport: "blue"), unknownIn, false, "blocked_mic_unknown"),
        ("output_unknown_blocked", snap(id: AudioDeviceID(kAudioObjectUnknown), status: -1, name: "", transport: "unknown"), idleIn, false, "blocked_output_unknown"),
    ]

    for (label, outS, inS, expectAllowed, expectPrefix) in strictCases {
        let v = evaluateRouteSnapshots(output: outS, input: inS, requireHeadphones: true)
        if v.allowed != expectAllowed || !v.reason.hasPrefix(expectPrefix) {
            fputs("[FAIL] route self-test strict/\(label): got allowed=\(v.allowed) reason=\(v.reason)\n", stderr)
            return 1
        }
    }

    let defaultCases: [(String, AudioDeviceSnapshot, AudioDeviceSnapshot, Bool, String)] = [
        ("bt_headphones_idle", snap(name: "AirPods Pro", transport: "blue"), idleIn, true, "headphones_ready"),
        ("builtin_speakers_allowed", snap(name: "MacBook Pro Speakers", transport: "bltn", ds: "Internal Speakers", dsCode: "ispk"), idleIn, true, "output_ready"),
        ("bt_speaker_allowed", snap(name: "JBL Speaker", transport: "blue"), idleIn, true, "output_ready"),
        ("usb_unnamed_allowed", snap(name: "   ", transport: "usb"), idleIn, true, "output_ready"),
        ("hdmi_allowed", snap(name: "Monitor Audio", transport: "hdmi"), idleIn, true, "output_ready"),
        ("virt_allowed", snap(name: "Virtual Audio Device", transport: "virt"), idleIn, true, "output_ready"),
        ("mic_busy_still_blocked", snap(name: "MacBook Pro Speakers", transport: "bltn", ds: "Internal Speakers", dsCode: "ispk"), busyIn, false, "blocked_mic_busy"),
        ("mic_unknown_still_blocked", snap(name: "MacBook Pro Speakers", transport: "bltn", ds: "Internal Speakers", dsCode: "ispk"), unknownIn, false, "blocked_mic_unknown"),
        ("output_unknown_still_blocked", snap(id: AudioDeviceID(kAudioObjectUnknown), status: -1, name: "", transport: "unknown"), idleIn, false, "blocked_output_unknown"),
    ]

    for (label, outS, inS, expectAllowed, expectPrefix) in defaultCases {
        let v = evaluateRouteSnapshots(output: outS, input: inS)
        if v.allowed != expectAllowed || !v.reason.hasPrefix(expectPrefix) {
            fputs("[FAIL] route self-test default/\(label): got allowed=\(v.allowed) reason=\(v.reason)\n", stderr)
            return 1
        }
    }

    let total = strictCases.count + defaultCases.count
    print("[PASS] evaluateRouteSnapshots self-test (\(total)/\(total) cases)")
    return 0
}

private func looksLikeSpeaker(_ name: String) -> Bool {
    let lower = name.lowercased()
    for kw in speakerKeywords {
        if lower.contains(kw) || name.contains(kw) {
            return true
        }
    }
    return false
}

func evaluateRouteSnapshots(
    output outSnap: AudioDeviceSnapshot,
    input inSnap: AudioDeviceSnapshot,
    requireHeadphones: Bool = false
) -> RouteVerdict {
    if outSnap.status != noErr || outSnap.id == AudioDeviceID(kAudioObjectUnknown) {
        return RouteVerdict(
            allowed: false,
            reason: "blocked_output_unknown:\(outSnap.status)",
            output: outSnap,
            input: inSnap
        )
    }

    let tr = outSnap.transport
    let lowerDS = outSnap.dataSource.lowercased()
    let lowerDSCode = outSnap.dataSourceFourCC.lowercased()
    let trimmedName = outSnap.name.trimmingCharacters(in: .whitespacesAndNewlines)

    // Keep transport allowlist (no forced UID whitelist) while filtering speakers & unnamed USB devices.
    let isBT = tr == "blue" && !looksLikeSpeaker(trimmedName)
    let isWiredHP = tr == "bltn" && (lowerDSCode == "hdpn" || lowerDS.contains("headphone") || outSnap.dataSource.contains("耳机"))
    let isUSB = tr == "usb" && !trimmedName.isEmpty && !looksLikeSpeaker(trimmedName)
    let isHeadphones = isBT || isWiredHP || isUSB

    if requireHeadphones && !isHeadphones {
        return RouteVerdict(allowed: false, reason: "blocked_transport:\(tr):\(outSnap.name)", output: outSnap, input: inSnap)
    }

    // Fail-closed microphone gate: only explicit .idle is permitted.
    switch inSnap.micState {
    case .idle:
        return RouteVerdict(
            allowed: true,
            reason: isHeadphones ? "headphones_ready" : "output_ready",
            output: outSnap,
            input: inSnap
        )
    case .busy:
        return RouteVerdict(allowed: false, reason: "blocked_mic_busy:\(inSnap.name)", output: outSnap, input: inSnap)
    case .unknown(let st):
        return RouteVerdict(allowed: false, reason: "blocked_mic_unknown:\(st):\(inSnap.name)", output: outSnap, input: inSnap)
    }
}

func checkRoute(requireHeadphones: Bool = false) -> RouteVerdict {
    let (outID, outStatus) = defaultDeviceIDWithStatus(selector: kAudioHardwarePropertyDefaultOutputDevice)
    let (inID, inStatus) = defaultDeviceIDWithStatus(selector: kAudioHardwarePropertyDefaultInputDevice)
    let outDS = dataSourceInfo(outID, scope: kAudioDevicePropertyScopeOutput)
    let inDS = dataSourceInfo(inID, scope: kAudioDevicePropertyScopeInput)

    let outSnap = AudioDeviceSnapshot(
        id: outID,
        status: outStatus,
        name: stringProp(outID, kAudioDevicePropertyDeviceNameCFString),
        uid: stringProp(outID, kAudioDevicePropertyDeviceUID),
        transport: transportFourCC(uint32PropWithStatus(outID, kAudioDevicePropertyTransportType).0),
        dataSource: outDS.name,
        dataSourceFourCC: outDS.fourCC,
        micState: .idle // Never trust output device in_running (false-positive on AirPods!)
    )

    let micState: MicrophoneState
    if inStatus != noErr || inID == AudioDeviceID(kAudioObjectUnknown) {
        let code = inStatus != noErr ? inStatus : OSStatus(kAudioHardwareBadDeviceError)
        micState = .unknown(code)
    } else {
        let (runVal, runStatus) = uint32PropWithStatus(
            inID,
            kAudioDevicePropertyDeviceIsRunningSomewhere,
            scope: kAudioObjectPropertyScopeInput
        )
        if runStatus != noErr || runVal == nil {
            micState = .unknown(runStatus != noErr ? runStatus : OSStatus(kAudioHardwareUnknownPropertyError))
        } else {
            micState = (runVal! != 0) ? .busy : .idle
        }
    }

    let inSnap = AudioDeviceSnapshot(
        id: inID,
        status: inStatus,
        name: stringProp(inID, kAudioDevicePropertyDeviceNameCFString),
        uid: stringProp(inID, kAudioDevicePropertyDeviceUID),
        transport: transportFourCC(uint32PropWithStatus(inID, kAudioDevicePropertyTransportType).0),
        dataSource: inDS.name,
        dataSourceFourCC: inDS.fourCC,
        micState: micState
    )

    return evaluateRouteSnapshots(output: outSnap, input: inSnap, requireHeadphones: requireHeadphones)
}

// MARK: - Volume, Lock & Socket Framing Safety Helpers

private func ensureVolumeMounted(for path: String) throws {
    let std = (path as NSString).standardizingPath
    if std.hasPrefix("/Volumes/") {
        let comps = std.split(separator: "/")
        if comps.count >= 2 {
            let volRoot = "/Volumes/\(comps[1])"
            var fs = statfs()
            // Verify volRoot is an actual mounted filesystem (not a stale folder under /Volumes/).
            guard statfs(volRoot, &fs) == 0 else {
                throw NSError(
                    domain: "voice-notifyd",
                    code: Int(errno),
                    userInfo: [NSLocalizedDescriptionKey: "Volume not mounted: \(volRoot)"]
                )
            }
            let mountPoint = withUnsafePointer(to: &fs.f_mntonname) { ptr in
                ptr.withMemoryRebound(to: CChar.self, capacity: Int(MAXPATHLEN)) { String(cString: $0) }
            }
            guard mountPoint == volRoot else {
                throw NSError(
                    domain: "voice-notifyd",
                    code: Int(ENOENT),
                    userInfo: [NSLocalizedDescriptionKey: "Path is not an active mount point (\(mountPoint)): \(volRoot)"]
                )
            }
        }
    }
}

@discardableResult
private func configureSocketSafety(_ fd: Int32, timeoutSec: TimeInterval) -> Bool {
    var noSigPipe: Int32 = 1
    let r1 = setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &noSigPipe, socklen_t(MemoryLayout<Int32>.size))
    let clamped = max(0.01, timeoutSec)
    let wholeSec = Int(clamped)
    let microSec = Int32((clamped - TimeInterval(wholeSec)) * 1_000_000.0)
    var tv = timeval(tv_sec: wholeSec, tv_usec: microSec)
    let r2 = setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))
    let r3 = setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))
    return r1 == 0 && r2 == 0 && r3 == 0
}

private enum ReadLineResult {
    case line(String, Data)
    case tooLarge
    case incomplete
    case timeout
    case ioError
}

private func readLineWithDeadline(fd: Int32, maxBytes: Int, deadline: TimeInterval) -> ReadLineResult {
    var data = Data()
    var chunk = [UInt8](repeating: 0, count: 4096)

    while true {
        let remaining = deadline - monotonicNow()
        if remaining <= 0 {
            return .timeout
        }
        let pollMs = Int32(min(Double(Int32.max), max(1.0, ceil(remaining * 1000.0))))
        var pfd = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
        let prc = poll(&pfd, 1, pollMs)
        if prc < 0 {
            if errno == EINTR { continue }
            return .ioError
        }
        if prc == 0 {
            return .timeout
        }

        let toRead = min(chunk.count, (maxBytes + 1) - data.count)
        let n = read(fd, &chunk, toRead)
        if n < 0 {
            if errno == EINTR { continue }
            if errno == EAGAIN || errno == EWOULDBLOCK { continue }
            return .ioError
        }
        if n == 0 {
            return .incomplete
        }

        if let nlIdx = chunk[0..<n].firstIndex(of: 0x0A) {
            if nlIdx > 0 {
                data.append(contentsOf: chunk[0..<nlIdx])
            }
            if data.count > maxBytes {
                return .tooLarge
            }
            let leftover = (nlIdx + 1 < n) ? Data(chunk[(nlIdx + 1)..<n]) : Data()
            guard let line = String(data: data, encoding: .utf8) else {
                return .ioError
            }
            return .line(line.trimmingCharacters(in: .whitespacesAndNewlines), leftover)
        }

        data.append(contentsOf: chunk[0..<n])
        if data.count > maxBytes {
            return .tooLarge
        }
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

private func connectWithDeadline(fd: Int32, path: String, deadline: TimeInterval) -> Bool {
    var addr = sockaddr_un()
    addr.sun_family = sa_family_t(AF_UNIX)
    let bytes = path.utf8CString
    guard bytes.count <= MemoryLayout.size(ofValue: addr.sun_path) else { return false }
    withUnsafeMutablePointer(to: &addr.sun_path) { ptr in
        ptr.withMemoryRebound(to: CChar.self, capacity: bytes.count) { dst in
            for i in 0..<bytes.count { dst[i] = bytes[i] }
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

private func safeUnlinkSocketIfMatch(path: String, expectedDev: dev_t?, expectedIno: ino_t?) throws {
    var st = stat()
    if lstat(path, &st) != 0 {
        if errno == ENOENT { return }
        throw NSError(domain: "voice-notifyd", code: Int(errno), userInfo: [NSLocalizedDescriptionKey: "lstat failed for \(path)"])
    }
    guard (st.st_mode & S_IFMT) == S_IFSOCK else {
        throw NSError(domain: "voice-notifyd", code: Int(EEXIST), userInfo: [NSLocalizedDescriptionKey: "Refusing to unlink non-socket path: \(path)"])
    }
    if let dev = expectedDev, let ino = expectedIno {
        guard st.st_dev == dev && st.st_ino == ino else { return }
    }
    unlink(path)
}

// MARK: - Daemon State & Event Governor

struct CacheEntry: Codable {
    let agent: String
    let event: String
    let voice: String
    let text: String
    let wav: String
    let duration_s: Double
    let f0_med_hz: Double
}

struct RuntimeClip {
    let wav: String
    let voice: String
    let f0MedHz: Double
    let cacheHit: Bool
    let synthMs: Double
}

struct QueuedEvent {
    let eventId: String
    let source: String
    let agent: String
    let event: String
    let session: String
    let ternPane: String?
    let commandName: String?
    let tookMs: Int?
    let exitStatus: Int?
    let dedupKey: String
    let genericDedupKey: String?
    let priority: Int
    let project: String?
    let tool: String?
    let dedupTool: String?
    let text: String?
    let enqueuedAt: TimeInterval
    let simulatedRoute: String?
    let simulatedRoutePost: String?
    let dryRun: Bool
}

private func resolveDefaultBaseDir() -> String {
    if let envDir = ProcessInfo.processInfo.environment["VOICE_NOTIFY_BASE_DIR"]?.trimmingCharacters(in: .whitespacesAndNewlines),
       !envDir.isEmpty {
        return (envDir as NSString).expandingTildeInPath
    }
    let cfgPath = (NSHomeDirectory() as NSString).appendingPathComponent(".config/voice-notify/base_dir")
    if let raw = try? String(contentsOfFile: cfgPath, encoding: .utf8) {
        let firstLine = raw.split(whereSeparator: \.isNewline).first.map(String.init)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        if !firstLine.isEmpty {
            return (firstLine as NSString).expandingTildeInPath
        }
    }
    return (NSHomeDirectory() as NSString).appendingPathComponent("Library/Application Support/voice-notify")
}

let defaultBaseDir = resolveDefaultBaseDir()
let minF0Hz = 200.0
let ttlSec = 60.0
let maxQueueSize = 5
let maxRecentKeys = 256
let maxReqBytes = 16_384
let maxTTSRespBytes = 65_536
let maxConcurrentConns = 32
let maxLogBytes: UInt64 = 5 * 1024 * 1024
let sockProbeIntervalSec = 2.0
let sockProbeMaxFailures = 3
let bridgeProtocolVersion = 1
let defaultLeaseTTLSec: TimeInterval = 75.0
let maxControlSessions = 8
let maxMirrorQueueItems = 64
let maxMirrorQueueBytes = 256 * 1024
let maxControlQueueFrames = 256
let maxTernPaneID: UInt64 = 9_007_199_254_740_991
let requiredTernPools = [
    "tern:command_failed",
    "tern:command_finished",
    "tern:error",
    "tern:needs_input",
    "tern:permission_prompt",
    "tern:stop",
]
let knownControlOps: Set<String> = [
    "lease_open",
    "lease_update",
    "heartbeat",
    "emit",
    "pane_lifecycle",
    "ping_route",
]

private func exactInt(_ value: Any?) -> Int? {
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

private func exactBool(_ value: Any?) -> Bool? {
    guard let num = value as? NSNumber,
          CFGetTypeID(num) == CFBooleanGetTypeID() else {
        return nil
    }
    return num.boolValue
}

private func normalizeTernPane(_ raw: Any?) -> String? {
    guard let s = raw as? String else { return nil }
    let trimmed = s.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !trimmed.isEmpty,
          trimmed.utf8.allSatisfy({ $0 >= 0x30 && $0 <= 0x39 }),
          let val = UInt64(trimmed),
          val <= maxTernPaneID else {
        return nil
    }
    return String(val)
}

private func encodeJSONLine(_ obj: [String: Any]) -> Data? {
    guard let data = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys]) else { return nil }
    var out = data
    out.append(0x0A)
    return out
}

// MARK: - Control Channel & Lease Session

enum SpeakPolicyMode: String {
    case always = "always"
    case unfocusedPane = "unfocused_pane"
    case backgroundOnly = "background_only"
}

struct SpeakPolicy {
    var mode: SpeakPolicyMode = .always
    var muted: Bool = false
    var highPriorityPassthrough: Bool = true
}

struct LeaseState {
    let sessionId: UInt64
    let client: String
    let connId: String
    let epoch: Int
    let appBundleId: String
    var policy: SpeakPolicy
    var windowCount: Int
    var focusedPane: String?
    var lastHeartbeatAt: TimeInterval
}

struct LeaseOpenRequest {
    let client: String
    let connId: String
    let epoch: Int
    let appBundleId: String
    let policy: SpeakPolicy
    let windowCount: Int
    let focusedPane: String?
}

private enum LeaseOpenParseResult {
    case valid(LeaseOpenRequest)
    case reject(String)
}

private func parsePolicyObject(_ raw: Any?, base: SpeakPolicy) -> SpeakPolicy? {
    guard let raw = raw else { return base }
    guard let dict = raw as? [String: Any] else { return nil }
    var out = base
    if let modeRaw = dict["mode"] {
        guard let modeStr = modeRaw as? String, let parsed = SpeakPolicyMode(rawValue: modeStr) else {
            return nil
        }
        out.mode = parsed
    }
    if let mutedRaw = dict["muted"] {
        guard let b = exactBool(mutedRaw) else { return nil }
        out.muted = b
    }
    if let hiRaw = dict["high_priority_passthrough"] {
        guard let b = exactBool(hiRaw) else { return nil }
        out.highPriorityPassthrough = b
    }
    return out
}

/// Manages a single long-lived control-channel UDS connection strictly on `controlQueue`.
/// Owns `fd` exclusively and closes it exactly once only after all DispatchSource cancel handlers finish.
final class LeaseSession {
    let id: UInt64
    let fd: Int32
    let client: String
    let connId: String
    let epoch: Int

    private let queue: DispatchQueue
    private var readSource: DispatchSourceRead?
    private var writeSource: DispatchSourceWrite?
    private var ttlTimer: DispatchSourceTimer?
    private var drainTimer: DispatchSourceTimer?
    private var readSourceSuspended = true
    private var writeSourceSuspended = true
    private var remainingCancelHandlers = 0
    private var fdClosed = false
    private var closing = false
    private var closeAfterDrain = false

    private var readBuf = Data()
    private var activeFrame: Data? = nil
    private var activeOffset: Int = 0
    private var controlFrames: [Data] = []
    private var mirrorFrames: [Data] = []
    private var mirrorBytes: Int = 0
    private(set) var droppedMirrorFrames: Int = 0

    var onFrame: ((LeaseSession, String) -> Void)?
    var onDisconnect: ((LeaseSession, String) -> Void)?
    var onTTLTimeout: ((LeaseSession) -> Void)?
    var onFullyClosed: ((LeaseSession) -> Void)?

    init(id: UInt64, fd: Int32, client: String, connId: String, epoch: Int, queue: DispatchQueue) {
        self.id = id
        self.fd = fd
        self.client = client
        self.connId = connId
        self.epoch = epoch
        self.queue = queue
    }

    func start(initialLeftover: Data, ttlSec: TimeInterval) {
        let origFlags = fcntl(fd, F_GETFL, 0)
        if origFlags >= 0 {
            _ = fcntl(fd, F_SETFL, origFlags | O_NONBLOCK)
        }
        var noSigPipe: Int32 = 1
        _ = setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &noSigPipe, socklen_t(MemoryLayout<Int32>.size))

        let rs = DispatchSource.makeReadSource(fileDescriptor: fd, queue: queue)
        let ws = DispatchSource.makeWriteSource(fileDescriptor: fd, queue: queue)
        self.readSource = rs
        self.writeSource = ws
        self.readSourceSuspended = true
        self.writeSourceSuspended = true
        self.remainingCancelHandlers = 2

        let handleSourceCancelled: () -> Void = { [weak self] in
            guard let self = self else { return }
            self.remainingCancelHandlers -= 1
            if self.remainingCancelHandlers == 0 {
                if !self.fdClosed {
                    self.fdClosed = true
                    Darwin.close(self.fd)
                }
                self.readSource = nil
                self.writeSource = nil
                let cb = self.onFullyClosed
                self.onFrame = nil
                self.onDisconnect = nil
                self.onTTLTimeout = nil
                self.onFullyClosed = nil
                cb?(self)
            }
        }

        rs.setCancelHandler(handler: handleSourceCancelled)
        ws.setCancelHandler(handler: handleSourceCancelled)
        rs.setEventHandler { [weak self] in self?.handleReadable() }
        ws.setEventHandler { [weak self] in self?.flushWrites() }

        resetTTL(ttlSec)

        if !initialLeftover.isEmpty {
            ingestBytes(initialLeftover)
        }

        if !closing && !closeAfterDrain {
            if readSourceSuspended {
                rs.resume()
                readSourceSuspended = false
            }
        }
        flushWrites()
    }

    func resetTTL(_ ttlSec: TimeInterval) {
        guard !closing && !closeAfterDrain else { return }
        ttlTimer?.cancel()
        let timer = DispatchSource.makeTimerSource(queue: queue)
        let ms = max(10, Int((ttlSec * 1000.0).rounded()))
        timer.schedule(deadline: .now() + .milliseconds(ms))
        timer.setEventHandler { [weak self] in
            guard let self = self, !self.closing else { return }
            self.onTTLTimeout?(self)
        }
        ttlTimer = timer
        timer.resume()
    }

    func enqueueControl(_ frame: Data, closeAfter: Bool = false) {
        guard !closing else { return }
        if controlFrames.count >= maxControlQueueFrames {
            onDisconnect?(self, "control_queue_overflow")
            closeNow()
            return
        }
        controlFrames.append(frame)
        if closeAfter {
            closeAfterDrain = true
            ttlTimer?.cancel()
            ttlTimer = nil
            // Drop unstarted mirror frames when closing, preserving any in-flight activeFrame intact.
            mirrorFrames.removeAll(keepingCapacity: false)
            mirrorBytes = 0
            armDrainGraceTimer()
        }
        flushWrites()
    }

    func enqueueMirror(_ frame: Data) {
        guard !closing && !closeAfterDrain else { return }
        guard frame.count <= maxMirrorQueueBytes else {
            droppedMirrorFrames += 1
            return
        }
        while mirrorFrames.count >= maxMirrorQueueItems || (mirrorBytes + frame.count > maxMirrorQueueBytes && !mirrorFrames.isEmpty) {
            let dropped = mirrorFrames.removeFirst()
            mirrorBytes -= dropped.count
            droppedMirrorFrames += 1
        }
        mirrorFrames.append(frame)
        mirrorBytes += frame.count
        flushWrites()
    }

    func supersedeAndClose(frame: Data) {
        guard !closing else { return }
        ttlTimer?.cancel()
        ttlTimer = nil
        closeAfterDrain = true
        if !readSourceSuspended, let rs = readSource {
            rs.suspend()
            readSourceSuspended = true
        }
        // Clear unstarted mirror frames; never corrupt activeFrame if one is partially written.
        mirrorFrames.removeAll(keepingCapacity: false)
        mirrorBytes = 0
        controlFrames.append(frame)
        armDrainGraceTimer()
        flushWrites()
    }

    private func armDrainGraceTimer() {
        drainTimer?.cancel()
        let timer = DispatchSource.makeTimerSource(queue: queue)
        timer.schedule(deadline: .now() + .milliseconds(80))
        timer.setEventHandler { [weak self] in
            self?.closeNow()
        }
        drainTimer = timer
        timer.resume()
    }

    func closeNow() {
        guard !closing else { return }
        closing = true
        ttlTimer?.cancel()
        ttlTimer = nil
        drainTimer?.cancel()
        drainTimer = nil

        if remainingCancelHandlers == 0 {
            if !fdClosed {
                fdClosed = true
                Darwin.close(fd)
            }
            let cb = onFullyClosed
            onFrame = nil
            onDisconnect = nil
            onTTLTimeout = nil
            onFullyClosed = nil
            cb?(self)
            return
        }

        if let rs = readSource {
            if readSourceSuspended {
                rs.resume()
                readSourceSuspended = false
            }
            rs.cancel()
        }
        if let ws = writeSource {
            if writeSourceSuspended {
                ws.resume()
                writeSourceSuspended = false
            }
            ws.cancel()
        }
    }

    private func handleReadable() {
        guard !closing && !closeAfterDrain else { return }
        var chunk = [UInt8](repeating: 0, count: 4096)
        while !closing && !closeAfterDrain {
            let n = Darwin.read(fd, &chunk, chunk.count)
            if n > 0 {
                ingestBytes(Data(chunk[0..<n]))
            } else if n == 0 {
                onDisconnect?(self, "eof")
                closeNow()
                return
            } else {
                let err = errno
                if err == EINTR { continue }
                if err == EAGAIN || err == EWOULDBLOCK { return }
                onDisconnect?(self, "read_error:\(err)")
                closeNow()
                return
            }
        }
    }

    private func ingestBytes(_ bytes: Data) {
        guard !bytes.isEmpty else { return }
        readBuf.append(bytes)
        while !closing && !closeAfterDrain {
            guard let nlIdx = readBuf.firstIndex(of: 0x0A) else {
                if readBuf.count > maxReqBytes {
                    if let errFrame = "{\"status\":\"frame_too_large\"}\n".data(using: .utf8) {
                        enqueueControl(errFrame, closeAfter: true)
                    } else {
                        closeNow()
                    }
                    onDisconnect?(self, "frame_too_large")
                }
                return
            }
            let lineLen = nlIdx - readBuf.startIndex
            if lineLen > maxReqBytes {
                if let errFrame = "{\"status\":\"frame_too_large\"}\n".data(using: .utf8) {
                    enqueueControl(errFrame, closeAfter: true)
                } else {
                    closeNow()
                }
                onDisconnect?(self, "frame_too_large")
                return
            }
            let frameData = Data(readBuf[readBuf.startIndex..<nlIdx])
            readBuf.removeSubrange(readBuf.startIndex...nlIdx)
            guard let line = String(data: frameData, encoding: .utf8) else {
                if let errFrame = "{\"status\":\"bad_frame\"}\n".data(using: .utf8) {
                    enqueueControl(errFrame, closeAfter: true)
                } else {
                    closeNow()
                }
                onDisconnect?(self, "bad_utf8")
                return
            }
            let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
            if !trimmed.isEmpty {
                onFrame?(self, trimmed)
            }
        }
    }

    private func flushWrites() {
        while !closing {
            if activeFrame == nil {
                if !controlFrames.isEmpty {
                    activeFrame = controlFrames.removeFirst()
                    activeOffset = 0
                } else if !mirrorFrames.isEmpty {
                    let next = mirrorFrames.removeFirst()
                    mirrorBytes -= next.count
                    activeFrame = next
                    activeOffset = 0
                } else {
                    if !writeSourceSuspended, let ws = writeSource {
                        ws.suspend()
                        writeSourceSuspended = true
                    }
                    if closeAfterDrain {
                        closeNow()
                    }
                    return
                }
            }

            guard let frame = activeFrame else { return }
            let remaining = frame.count - activeOffset
            let written: Int = frame.withUnsafeBytes { rawBuf in
                guard let base = rawBuf.baseAddress else { return 0 }
                return Darwin.write(fd, base.advanced(by: activeOffset), remaining)
            }
            if written > 0 {
                activeOffset += written
                if activeOffset >= frame.count {
                    activeFrame = nil
                    activeOffset = 0
                }
                continue
            } else if written < 0 {
                let err = errno
                if err == EINTR { continue }
                if err == EAGAIN || err == EWOULDBLOCK {
                    if writeSourceSuspended, let ws = writeSource {
                        ws.resume()
                        writeSourceSuspended = false
                    }
                    return
                }
                onDisconnect?(self, "write_error:\(err)")
                closeNow()
                return
            } else {
                onDisconnect?(self, "write_zero")
                closeNow()
                return
            }
        }
    }
}

private func hasSimFields(_ json: [String: Any]) -> Bool {
    if let v = json["sim_route"] {
        if let s = v as? String {
            if !s.isEmpty { return true }
        } else if !(v is NSNull) {
            return true
        }
    }
    if let v = json["sim_route_post"] {
        if let s = v as? String {
            if !s.isEmpty { return true }
        } else if !(v is NSNull) {
            return true
        }
    }
    if json["sim_frontmost"] != nil {
        return true
    }
    return false
}

private func eventPriority(_ event: String) -> Int {
    switch event {
    case "permission_prompt", "permission_request": return 3
    case "needs_input", "error", "elicitation", "elicitation_dialog": return 2
    default: return 1
    }
}

private func dedupWindow(for event: String) -> TimeInterval {
    switch event {
    case "permission_prompt", "permission_request": return 12.0 // Dedup PermissionRequest + 6s Notification duplicate
    case "needs_input", "error": return 10.0
    case "stop": return 10.0
    default: return 15.0
    }
}

final class VoiceNotifyDaemon {
    let baseDir: String
    let sockPath: String
    let lockPath: String
    let ttsSockPath: String
    let ttsTimeoutSec: TimeInterval
    let useTTS: Bool
    let allowSimRoute: Bool
    let dryRunAll: Bool
    let leaseTTLSec: TimeInterval
    let requireHeadphones: Bool
    let manifestPath: String
    let logPath: String

    private var manifestPools: [String: [CacheEntry]] = [:]
    private var manifestClipCount = 0
    private var lastVariantIdx: [String: Int] = [:]
    private var manifestMtime: Date?
    private let lock = NSLock()
    private let cond = NSCondition()
    private let connSem = DispatchSemaphore(value: maxConcurrentConns)
    private var queue: [QueuedEvent] = []
    private var recentKeys: [String: TimeInterval] = [:]
    private var running = true
    private var serverFD: Int32 = -1
    private var lockFD: Int32 = -1
    private var boundSockDev: dev_t? = nil
    private var boundSockIno: ino_t? = nil
    private var sigSources: [DispatchSourceSignal] = []

    init(
        baseDir: String,
        ttsSockPath: String?,
        ttsTimeoutSec: TimeInterval,
        useTTS: Bool,
        allowSimRoute: Bool,
        dryRunAll: Bool = false,
        leaseTTLSec: TimeInterval = defaultLeaseTTLSec,
        requireHeadphones: Bool = false
    ) {
        self.baseDir = baseDir
        self.sockPath = "\(baseDir)/notify.sock"
        self.lockPath = "\(baseDir)/.notifyd.lock"
        self.ttsSockPath = ttsSockPath ?? "\(baseDir)/tts.sock"
        self.ttsTimeoutSec = ttsTimeoutSec
        self.useTTS = useTTS
        self.allowSimRoute = allowSimRoute
        self.dryRunAll = dryRunAll
        self.leaseTTLSec = leaseTTLSec
        self.requireHeadphones = requireHeadphones
        self.manifestPath = "\(baseDir)/cache/manifest.json"
        self.logPath = "\(baseDir)/logs/daemon.jsonl"
    }

    private let logQueue = DispatchQueue(label: "voice-notifyd.log", qos: .utility)
    private let controlQueue = DispatchQueue(label: "voice-notifyd.control", qos: .userInitiated)
    private let logLock = NSLock()
    private let cleanupLock = NSLock()
    private let isoFormatter = ISO8601DateFormatter()

    // Protected by `cond` (single arbitration lock):
    private var nextLeaseSessionID: UInt64 = 1
    private var activeLeases: [String: LeaseState] = [:]
    private var activeSessionsByClient: [String: LeaseSession] = [:]
    // Accessed strictly on `controlQueue`:
    private var controlSessions: [UInt64: LeaseSession] = [:]

    func logAsync(_ fields: [String: Any]) {
        logQueue.async { [weak self] in self?.log(fields) }
    }

    func log(_ fields: [String: Any]) {
        logLock.lock()
        defer { logLock.unlock() }
        // Never create directories or write logs if external volume is not actively mounted.
        guard (try? ensureVolumeMounted(for: logPath)) != nil else { return }
        var obj = fields
        obj["ts"] = isoFormatter.string(from: Date())
        guard let data = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys]),
              let line = String(data: data, encoding: .utf8) else { return }
        let logsDir = (logPath as NSString).deletingLastPathComponent
        try? FileManager.default.createDirectory(
            atPath: logsDir,
            withIntermediateDirectories: true,
            attributes: [.posixPermissions: 0o700]
        )
        _ = chmod(logsDir, 0o700)

        var st = stat()
        if lstat(logPath, &st) == 0 {
            if (st.st_mode & S_IFMT) == S_IFLNK {
                return
            }
            if UInt64(max(0, st.st_size)) >= maxLogBytes {
                let rotated = logPath + ".1"
                var rotSt = stat()
                if lstat(rotated, &rotSt) == 0 && (rotSt.st_mode & S_IFMT) == S_IFLNK {
                    return
                }
                _ = unlink(rotated)
                _ = rename(logPath, rotated)
            }
        }

        // Session IDs and device names are private: owner-only POSIX write avoids ObjC I/O exceptions on ENOSPC/EIO.
        let fd = open(logPath, O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC | O_NOFOLLOW, S_IRUSR | S_IWUSR)
        guard fd >= 0 else { return }
        defer { close(fd) }
        _ = fchmod(fd, 0o600)

        let bytes = Array((line + "\n").utf8)
        bytes.withUnsafeBytes { rawBuf in
            guard let basePtr = rawBuf.baseAddress else { return }
            var offset = 0
            while offset < bytes.count {
                let n = Darwin.write(fd, basePtr.advanced(by: offset), bytes.count - offset)
                if n < 0 {
                    if errno == EINTR { continue }
                    break
                }
                if n == 0 { break }
                offset += n
            }
        }
    }

    func loadManifestIfNeeded(force: Bool = false) {
        guard (try? ensureVolumeMounted(for: manifestPath)) != nil else { return }
        let mtime = (try? FileManager.default.attributesOfItem(atPath: manifestPath))?[.modificationDate] as? Date
        lock.lock()
        let unchanged = !force && mtime != nil && mtime == manifestMtime
        lock.unlock()
        if unchanged { return }

        let url = URL(fileURLWithPath: manifestPath)
        guard let data = try? Data(contentsOf: url),
              let decoded = try? JSONDecoder().decode([String: CacheEntry].self, from: data) else {
            if force {
                log(["event": "manifest_load_failed", "path": manifestPath])
            }
            return
        }
        // Double-enforce F0 >= 200 Hz gate at daemon load time!
        var pools: [String: [(String, CacheEntry)]] = [:]
        var validCount = 0
        var rejected = 0
        for (k, v) in decoded {
            if v.f0_med_hz >= minF0Hz && FileManager.default.fileExists(atPath: v.wav) {
                let poolKey = "\(v.agent.lowercased()):\(v.event.lowercased())"
                pools[poolKey, default: []].append((k, v))
                validCount += 1
            } else {
                rejected += 1
            }
        }
        var sortedPools: [String: [CacheEntry]] = [:]
        for (pk, items) in pools {
            sortedPools[pk] = items.sorted { $0.0 < $1.0 }.map { $0.1 }
        }
        lock.lock()
        manifestPools = sortedPools
        manifestClipCount = validCount
        manifestMtime = mtime
        lock.unlock()
        log(["event": "manifest_loaded", "count": validCount, "pools": sortedPools.count, "rejected": rejected])
    }

    private func evaluateRoute(simulated: String?) -> (Bool, String, String) {
        if let sim = simulated, !sim.isEmpty {
            guard allowSimRoute else {
                return (false, "blocked_sim_route_disabled", "SIM:Disabled")
            }
            func simSnap(
                name: String,
                transport: String,
                ds: String = "",
                dsCode: String = "",
                mic: MicrophoneState = .idle
            ) -> AudioDeviceSnapshot {
                AudioDeviceSnapshot(
                    id: 1,
                    status: noErr,
                    name: name,
                    uid: "sim-uid",
                    transport: transport,
                    dataSource: ds,
                    dataSourceFourCC: dsCode,
                    micState: mic
                )
            }
            let idleIn = simSnap(name: "SIM:Mic", transport: "blue", mic: .idle)
            let verdict: RouteVerdict
            switch sim {
            case "airpods_ok":
                verdict = evaluateRouteSnapshots(
                    output: simSnap(name: "SIM:AirPods", transport: "blue"),
                    input: idleIn,
                    requireHeadphones: requireHeadphones
                )
            case "airpods_call":
                verdict = evaluateRouteSnapshots(
                    output: simSnap(name: "SIM:AirPods", transport: "blue"),
                    input: simSnap(name: "SIM:AirPods", transport: "blue", mic: .busy),
                    requireHeadphones: requireHeadphones
                )
            case "mic_unknown":
                verdict = evaluateRouteSnapshots(
                    output: simSnap(name: "SIM:AirPods", transport: "blue"),
                    input: simSnap(name: "SIM:UnknownMic", transport: "blue", mic: .unknown(-1)),
                    requireHeadphones: requireHeadphones
                )
            case "speakers":
                verdict = evaluateRouteSnapshots(
                    output: simSnap(name: "MacBook Pro Speakers", transport: "bltn", ds: "Internal Speakers", dsCode: "ispk"),
                    input: idleIn,
                    requireHeadphones: requireHeadphones
                )
            case "hdmi":
                verdict = evaluateRouteSnapshots(
                    output: simSnap(name: "U27N3G6R4B", transport: "hdmi"),
                    input: idleIn,
                    requireHeadphones: requireHeadphones
                )
            case "virt":
                verdict = evaluateRouteSnapshots(
                    output: simSnap(name: "LarkAudioDevice", transport: "virt"),
                    input: idleIn,
                    requireHeadphones: requireHeadphones
                )
            default:
                return (false, "blocked_unknown_sim:\(sim)", sim)
            }
            return (verdict.allowed, verdict.reason, verdict.output.name)
        }
        let v = checkRoute(requireHeadphones: requireHeadphones)
        return (v.allowed, v.reason, v.output.name)
    }

    private func pickVariantLocked(poolKey: String) -> CacheEntry? {
        guard let list = manifestPools[poolKey], !list.isEmpty else { return nil }
        if list.count == 1 {
            lastVariantIdx[poolKey] = 0
            return list[0]
        }
        let prev = lastVariantIdx[poolKey]
        let candidates = list.indices.filter { $0 != prev }
        let chosen = candidates.randomElement() ?? 0
        lastVariantIdx[poolKey] = chosen
        return list[chosen]
    }

    private func resolveExactClip(agent: String, event: String) -> CacheEntry? {
        loadManifestIfNeeded(force: false)
        lock.lock()
        defer { lock.unlock() }
        if let exact = pickVariantLocked(poolKey: "\(agent):\(event)") { return exact }
        if event == "permission_request", let p = pickVariantLocked(poolKey: "\(agent):permission_prompt") { return p }
        return nil
    }

    private func resolveClip(agent: String, event: String) -> CacheEntry? {
        loadManifestIfNeeded(force: false)
        lock.lock()
        defer { lock.unlock() }
        if let exact = pickVariantLocked(poolKey: "\(agent):\(event)") { return exact }
        if event == "permission_request", let p = pickVariantLocked(poolKey: "\(agent):permission_prompt") { return p }
        if event == "needs_input" {
            if let ni = pickVariantLocked(poolKey: "\(agent):needs_input") { return ni }
            if let pp = pickVariantLocked(poolKey: "\(agent):permission_prompt") { return pp }
        }
        if event == "error", let er = pickVariantLocked(poolKey: "\(agent):error") { return er }
        if let fallback = pickVariantLocked(poolKey: "\(agent):notification") { return fallback }
        return pickVariantLocked(poolKey: "\(agent):stop")
    }

    private func requestRuntimeTTS(_ item: QueuedEvent) -> RuntimeClip? {
        guard useTTS, access(ttsSockPath, F_OK) == 0 else { return nil }
        var req: [String: Any] = [
            "op": "synthesize",
            "agent": item.agent,
            "event": item.event,
        ]
        if let p = item.project, !p.isEmpty { req["project"] = p }
        if let t = item.tool, !t.isEmpty { req["tool"] = t }
        if let tx = item.text, !tx.isEmpty { req["text"] = tx }

        guard let body = try? JSONSerialization.data(withJSONObject: req),
              let lineData = String(data: body, encoding: .utf8).map({ ($0 + "\n").data(using: .utf8)! }) else { return nil }

        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { return nil }
        defer { close(fd) }
        // Free text is a live summary: past 12 s (worker loading its model) the static clip is more useful.
        let timeoutSec = (item.text ?? "").isEmpty ? ttsTimeoutSec : min(ttsTimeoutSec, 12.0)
        guard configureSocketSafety(fd, timeoutSec: timeoutSec) else {
            log(["action": "tts_sockopt_failed", "agent": item.agent, "ev": item.event])
            return nil
        }

        // Single monotonic end-to-end deadline across connect + writeAll + readLine.
        let deadline = monotonicNow() + timeoutSec
        guard connectWithDeadline(fd: fd, path: ttsSockPath, deadline: deadline) else {
            log(["action": "tts_connect_failed", "agent": item.agent, "ev": item.event, "sock": ttsSockPath])
            return nil
        }
        guard writeAllWithDeadline(fd: fd, data: lineData, deadline: deadline) else {
            log(["action": "tts_write_failed", "agent": item.agent, "ev": item.event])
            return nil
        }

        let readRes = readLineWithDeadline(fd: fd, maxBytes: maxTTSRespBytes, deadline: deadline)
        let line: String
        switch readRes {
        case .line(let l, _):
            line = l
        case .timeout:
            log(["action": "tts_timeout_or_bad_response", "agent": item.agent, "ev": item.event, "reason": "timeout"])
            return nil
        case .tooLarge, .incomplete, .ioError:
            log(["action": "tts_timeout_or_bad_response", "agent": item.agent, "ev": item.event, "reason": "frame_error"])
            return nil
        }

        guard let respData = line.data(using: .utf8),
              let json = (try? JSONSerialization.jsonObject(with: respData)) as? [String: Any] else {
            log(["action": "tts_timeout_or_bad_response", "agent": item.agent, "ev": item.event, "reason": "bad_json"])
            return nil
        }
        guard (json["status"] as? String) == "ok",
              let wav = json["wav"] as? String,
              let f0 = json["f0_med_hz"] as? Double else {
            log(["action": "tts_error", "agent": item.agent, "ev": item.event, "error": "\(json["error"] ?? "unknown")"])
            return nil
        }
        // Independent daemon-side hard F0 gate!
        guard f0 >= minF0Hz, FileManager.default.fileExists(atPath: wav) else {
            log(["action": "tts_rejected_gate", "agent": item.agent, "ev": item.event, "f0": f0, "wav": wav])
            return nil
        }
        let voice = (json["voice"] as? String) ?? "runtime"
        let cacheHit = (json["cache_hit"] as? Bool) ?? false
        let synthMs = (json["synth_ms"] as? Double) ?? 0.0
        return RuntimeClip(wav: wav, voice: voice, f0MedHz: f0, cacheHit: cacheHit, synthMs: synthMs)
    }

    private func pruneRecentKeysLocked(now: TimeInterval) {
        if recentKeys.count < maxRecentKeys { return }
        let cutoff = now - 60.0
        recentKeys = recentKeys.filter { $0.value >= cutoff }
        if recentKeys.count >= maxRecentKeys {
            let overflow = recentKeys.count - maxRecentKeys + 1
            let oldest = recentKeys.sorted { $0.value < $1.value }.prefix(overflow)
            for (k, _) in oldest {
                recentKeys.removeValue(forKey: k)
            }
        }
    }

    private func ternPoolsSnapshotLocked() -> (ready: Bool, available: [String]) {
        var available: [String] = []
        for pool in requiredTernPools {
            if let list = manifestPools[pool], !list.isEmpty {
                available.append(pool)
            }
        }
        return (available.count == requiredTernPools.count, available)
    }

    func hasActiveLease() -> Bool {
        cond.lock()
        let active = !activeLeases.isEmpty
        cond.unlock()
        return active
    }

    private func routeSnapshotDict(_ v: RouteVerdict) -> [String: Any] {
        return [
            "allowed": v.allowed,
            "reason": v.reason,
            "output": v.output.name,
            "transport": v.output.transport,
            "mic_busy": v.input.micState.isBusy,
            "mic_state": v.input.micState.label,
            "require_headphones": requireHeadphones,
        ]
    }

    private func manifestStatusSnapshot() -> (clips: Int, pools: Int, ternReady: Bool, ternAvailable: [String]) {
        loadManifestIfNeeded(force: false)
        lock.lock()
        let clips = manifestClipCount
        let pools = manifestPools.count
        let (ternReady, ternAvailable) = ternPoolsSnapshotLocked()
        lock.unlock()
        return (clips, pools, ternReady, ternAvailable)
    }

    private func tryParseLeaseOpen(_ raw: String) -> LeaseOpenParseResult? {
        guard let data = raw.data(using: .utf8),
              let json = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              (json["op"] as? String) == "lease_open" else {
            return nil
        }
        if hasSimFields(json) && !allowSimRoute {
            logAsync(["action": "sim_route_rejected", "op": "lease_open"])
            return .reject("{\"status\":\"sim_route_disabled\"}\n")
        }
        guard exactInt(json["protocol"]) == bridgeProtocolVersion else {
            return .reject("{\"status\":\"protocol_error\"}\n")
        }
        guard let clientRaw = json["client"] as? String else {
            return .reject("{\"status\":\"protocol_error\"}\n")
        }
        let client = clientRaw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !client.isEmpty else {
            return .reject("{\"status\":\"protocol_error\"}\n")
        }
        let connId: String
        if let cid = json["conn_id"] as? String, !cid.isEmpty {
            connId = cid
        } else {
            connId = UUID().uuidString
        }
        let epoch: Int
        if let epRaw = json["epoch"] {
            guard let ep = exactInt(epRaw) else { return .reject("{\"status\":\"protocol_error\"}\n") }
            epoch = ep
        } else {
            epoch = 0
        }
        let appBundleId = (json["app_bundle_id"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? "so.stencil.tern"
        guard let policy = parsePolicyObject(json["policy"], base: SpeakPolicy()) else {
            return .reject("{\"status\":\"protocol_error\"}\n")
        }
        let windowCount: Int
        if let wcRaw = json["window_count"] {
            guard let wc = exactInt(wcRaw), wc >= 0 else { return .reject("{\"status\":\"protocol_error\"}\n") }
            windowCount = wc
        } else {
            windowCount = 1
        }
        let focusedPane: String?
        if let actionRaw = json["focused_pane_action"] {
            guard let action = actionRaw as? String else { return .reject("{\"status\":\"protocol_error\"}\n") }
            switch action {
            case "clear":
                focusedPane = nil
            case "set":
                focusedPane = normalizeTernPane(json["focused_pane"])
            case "keep":
                focusedPane = nil
            default:
                return .reject("{\"status\":\"protocol_error\"}\n")
            }
        } else if json["focused_pane"] != nil {
            focusedPane = normalizeTernPane(json["focused_pane"])
        } else {
            focusedPane = nil
        }

        return .valid(LeaseOpenRequest(
            client: client,
            connId: connId,
            epoch: epoch,
            appBundleId: appBundleId,
            policy: policy,
            windowCount: windowCount,
            focusedPane: focusedPane
        ))
    }

    /// Exclusively takes ownership of `fd` if returning `true`.
    /// Atomically swaps `activeLeases[client]` under `cond` before dispatching non-blocking I/O onto `controlQueue`.
    private func acceptLease(fd: Int32, openReq: LeaseOpenRequest, leftover: Data) -> Bool {
        cond.lock()
        guard running else {
            cond.unlock()
            return false
        }
        let existing = activeSessionsByClient[openReq.client]
        if existing == nil && activeLeases.count >= maxControlSessions {
            cond.unlock()
            return false
        }
        let sessionId = nextLeaseSessionID
        nextLeaseSessionID += 1
        let now = monotonicNow()
        let leaseState = LeaseState(
            sessionId: sessionId,
            client: openReq.client,
            connId: openReq.connId,
            epoch: openReq.epoch,
            appBundleId: openReq.appBundleId,
            policy: openReq.policy,
            windowCount: openReq.windowCount,
            focusedPane: openReq.focusedPane,
            lastHeartbeatAt: now
        )
        let session = LeaseSession(
            id: sessionId,
            fd: fd,
            client: openReq.client,
            connId: openReq.connId,
            epoch: openReq.epoch,
            queue: controlQueue
        )
        activeLeases[openReq.client] = leaseState
        activeSessionsByClient[openReq.client] = session
        cond.unlock()

        logAsync([
            "event": "lease_opened",
            "client": openReq.client,
            "conn_id": openReq.connId,
            "epoch": openReq.epoch,
            "session_id": sessionId,
            "window_count": openReq.windowCount,
            "policy_mode": openReq.policy.mode.rawValue,
            "muted": openReq.policy.muted,
            "superseded_prev": existing != nil,
        ])

        controlQueue.async { [weak self] in
            guard let self = self else {
                Darwin.close(fd)
                return
            }

            // Configure and register the new session first, then enqueue lease_ack before touching old session.
            self.controlSessions[session.id] = session
            session.onFrame = { [weak self] s, line in
                self?.handleControlFrame(session: s, raw: line)
            }
            session.onDisconnect = { [weak self] s, reason in
                self?.revokeLeaseIfCurrent(session: s, reason: reason)
            }
            session.onTTLTimeout = { [weak self] s in
                self?.revokeLeaseIfCurrent(session: s, reason: "ttl_expired")
                s.closeNow()
            }
            session.onFullyClosed = { [weak self] s in
                self?.controlSessions.removeValue(forKey: s.id)
            }

            let v = checkRoute(requireHeadphones: self.requireHeadphones)
            let ms = self.manifestStatusSnapshot()
            let ackObj: [String: Any] = [
                "op": "lease_ack",
                "status": "ok",
                "protocol": bridgeProtocolVersion,
                "conn_id": session.connId,
                "epoch": session.epoch,
                "route": self.routeSnapshotDict(v),
                "tern_pools_ready": ms.ternReady,
                "tern_pools_available": ms.ternAvailable,
                "clips": ms.clips,
                "pools": ms.pools,
            ]
            if let ackData = encodeJSONLine(ackObj) {
                session.enqueueControl(ackData)
            }

            // Start new session (drains leftover bytes before enabling DispatchSourceRead).
            session.start(initialLeftover: leftover, ttlSec: self.leaseTTLSec)

            // Best-effort non-blocking supersede notification & cancel/close of old session without blocking new lease_ack.
            if let old = existing {
                self.logAsync([
                    "event": "lease_superseded",
                    "client": old.client,
                    "old_conn_id": old.connId,
                    "old_epoch": old.epoch,
                    "new_conn_id": session.connId,
                    "new_epoch": session.epoch,
                ])
                if let supData = encodeJSONLine(["op": "lease_superseded", "conn_id": old.connId]) {
                    old.supersedeAndClose(frame: supData)
                } else {
                    old.closeNow()
                }
            }
        }
        return true
    }

    private func revokeLeaseIfCurrent(session: LeaseSession, reason: String) {
        cond.lock()
        let isCurrent = activeLeases[session.client]?.sessionId == session.id
        if isCurrent {
            activeLeases.removeValue(forKey: session.client)
            if activeSessionsByClient[session.client]?.id == session.id {
                activeSessionsByClient.removeValue(forKey: session.client)
            }
        }
        cond.unlock()
        if isCurrent {
            logAsync([
                "event": reason == "ttl_expired" ? "lease_expired" : "lease_closed",
                "client": session.client,
                "conn_id": session.connId,
                "epoch": session.epoch,
                "session_id": session.id,
                "reason": reason,
            ])
        }
    }

    private func closeAllControlSessions() {
        cond.lock()
        activeLeases.removeAll()
        activeSessionsByClient.removeAll()
        cond.unlock()
        controlQueue.async { [weak self] in
            guard let self = self else { return }
            let list = Array(self.controlSessions.values)
            for s in list {
                s.closeNow()
            }
        }
    }

    private func handleControlFrame(session: LeaseSession, raw: String) {
        guard let data = raw.data(using: .utf8),
              let json = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
            if let d = "{\"status\":\"bad_json\"}\n".data(using: .utf8) {
                session.enqueueControl(d, closeAfter: true)
            } else {
                session.closeNow()
            }
            revokeLeaseIfCurrent(session: session, reason: "bad_json")
            return
        }

        guard let op = json["op"] as? String else {
            if let d = "{\"status\":\"protocol_error\"}\n".data(using: .utf8) {
                session.enqueueControl(d, closeAfter: true)
            } else {
                session.closeNow()
            }
            revokeLeaseIfCurrent(session: session, reason: "protocol_error")
            return
        }

        if hasSimFields(json) && !allowSimRoute {
            logAsync(["action": "sim_route_rejected", "op": op, "conn_id": session.connId])
            var errObj: [String: Any] = ["op": "error", "status": "sim_route_disabled", "reason": "sim_route_disabled"]
            if let eid = json["event_id"] as? String, !eid.isEmpty {
                errObj["event_id"] = eid
            }
            if let d = encodeJSONLine(errObj) {
                session.enqueueControl(d)
            }
            return
        }

        // Verify this session is still the authoritative generation for its client.
        cond.lock()
        let currentLease = activeLeases[session.client]
        let isCurrent = currentLease?.sessionId == session.id
        cond.unlock()
        if !isCurrent {
            // Stale superseded generation: never mutate active lease state.
            return
        }

        switch op {
        case "lease_update":
            cond.lock()
            guard var lease = activeLeases[session.client], lease.sessionId == session.id else {
                cond.unlock()
                return
            }
            if let polRaw = json["policy"] {
                guard let updatedPol = parsePolicyObject(polRaw, base: lease.policy) else {
                    cond.unlock()
                    if let d = "{\"status\":\"protocol_error\"}\n".data(using: .utf8) {
                        session.enqueueControl(d, closeAfter: true)
                    }
                    revokeLeaseIfCurrent(session: session, reason: "bad_policy")
                    return
                }
                lease.policy = updatedPol
            }
            if let wcRaw = json["window_count"], let wc = exactInt(wcRaw), wc >= 0 {
                lease.windowCount = wc
            }
            let action = (json["focused_pane_action"] as? String) ?? "keep"
            switch action {
            case "clear":
                lease.focusedPane = nil
            case "set":
                lease.focusedPane = normalizeTernPane(json["focused_pane"])
            case "keep":
                break
            default:
                cond.unlock()
                if let d = "{\"status\":\"protocol_error\"}\n".data(using: .utf8) {
                    session.enqueueControl(d, closeAfter: true)
                }
                revokeLeaseIfCurrent(session: session, reason: "bad_focused_pane_action")
                return
            }
            activeLeases[session.client] = lease
            let snap = lease
            cond.unlock()

            var logObj: [String: Any] = [
                "event": "lease_updated",
                "client": snap.client,
                "conn_id": snap.connId,
                "epoch": snap.epoch,
                "window_count": snap.windowCount,
                "policy_mode": snap.policy.mode.rawValue,
                "muted": snap.policy.muted,
                "high_priority_passthrough": snap.policy.highPriorityPassthrough,
            ]
            if let fp = snap.focusedPane {
                logObj["focused_pane"] = fp
            }
            logAsync(logObj)

        case "heartbeat":
            let now = monotonicNow()
            cond.lock()
            guard var lease = activeLeases[session.client], lease.sessionId == session.id else {
                cond.unlock()
                return
            }
            lease.lastHeartbeatAt = now
            activeLeases[session.client] = lease
            cond.unlock()

            session.resetTTL(leaseTTLSec)
            let v = checkRoute(requireHeadphones: requireHeadphones)
            let ms = manifestStatusSnapshot()
            let ackObj: [String: Any] = [
                "op": "heartbeat_ack",
                "status": "ok",
                "route": routeSnapshotDict(v),
                "tern_pools_ready": ms.ternReady,
                "tern_pools_available": ms.ternAvailable,
            ]
            if let d = encodeJSONLine(ackObj) {
                session.enqueueControl(d)
            }

        case "ping_route":
            let v = checkRoute(requireHeadphones: requireHeadphones)
            let ms = manifestStatusSnapshot()
            let obj: [String: Any] = [
                "op": "route_state",
                "route": routeSnapshotDict(v),
                "tern_pools_ready": ms.ternReady,
                "tern_pools_available": ms.ternAvailable,
                "clips": ms.clips,
                "pools": ms.pools,
            ]
            if let d = encodeJSONLine(obj) {
                session.enqueueControl(d)
            }

        case "pane_lifecycle":
            let pane = normalizeTernPane(json["tern_pane"])
            let kind = (json["kind"] as? String) ?? ""
            let gen = exactInt(json["execution_generation"])
            var logObj: [String: Any] = [
                "event": "pane_lifecycle",
                "client": session.client,
                "conn_id": session.connId,
                "kind": kind,
            ]
            if let p = pane { logObj["tern_pane"] = p }
            if let g = gen { logObj["execution_generation"] = g }
            logAsync(logObj)

        case "emit":
            _ = enqueueFromJSON(json, defaultSource: "tern_native")

        case "lease_open":
            if let d = "{\"status\":\"protocol_error\"}\n".data(using: .utf8) {
                session.enqueueControl(d, closeAfter: true)
            }
            revokeLeaseIfCurrent(session: session, reason: "duplicate_lease_open")

        default:
            if let d = "{\"status\":\"bad_op\"}\n".data(using: .utf8) {
                session.enqueueControl(d, closeAfter: true)
            }
            revokeLeaseIfCurrent(session: session, reason: "bad_op")
        }
    }

    private func broadcastMirrorEvent(
        eventId: String,
        source: String,
        agent: String,
        event: String,
        ternPane: String?,
        verdict: String,
        reason: String,
        commandName: String? = nil,
        tookMs: Int? = nil,
        exitStatus: Int? = nil,
        dedupTool: String? = nil,
        text: String? = nil
    ) {
        // Fast check under cond to skip work when no control leases exist.
        guard hasActiveLease() else { return }
        let tsMs = Int64((Date().timeIntervalSince1970 * 1000.0).rounded())
        var obj: [String: Any] = [
            "op": "mirror_event",
            "event_id": eventId,
            "ts_ms": tsMs,
            "source": source,
            "agent": agent,
            "event": event,
            "native_observed": source == "tern_native",
            "native_notification_class": "none",
            "verdict": verdict,
            "reason": reason,
        ]
        if let p = ternPane { obj["tern_pane"] = p }
        if let cn = commandName { obj["command_name"] = cn }
        if let tm = tookMs { obj["took_ms"] = tm }
        if let es = exitStatus { obj["exit_status"] = es }
        if let dt = dedupTool { obj["dedup_tool"] = dt }
        if let tx = text { obj["text"] = tx }

        controlQueue.async { [weak self] in
            guard let self = self, !self.controlSessions.isEmpty, let frame = encodeJSONLine(obj) else { return }
            for session in self.controlSessions.values {
                session.enqueueMirror(frame)
            }
        }
    }

    private func enqueueFromJSON(_ json: [String: Any], defaultSource: String) -> (status: String, eventId: String) {
        let eventId = (json["event_id"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? UUID().uuidString
        let source = (json["source"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? defaultSource
        let agent = ((json["agent"] as? String) ?? "claude").lowercased()
        let event = ((json["event"] as? String) ?? "notification").lowercased()
        let session = (json["session"] as? String) ?? "default"
        let ternPane = normalizeTernPane(json["tern_pane"])
        let commandName = (json["command_name"] as? String).flatMap { $0.isEmpty ? nil : $0 }
        let tookMs = exactInt(json["took_ms"])
        let exitStatus = exactInt(json["exit_status"])
        let simRoute = (json["sim_route"] as? String).flatMap { $0.isEmpty ? nil : $0 }
        let simRoutePost = (json["sim_route_post"] as? String).flatMap { $0.isEmpty ? nil : $0 }
        let requestedDryRun = (json["dry_run"] as? Bool) ?? false
        let project = json["project"] as? String
        let tool = json["tool"] as? String
        let text = json["text"] as? String

        let hasSim = hasSimFields(json)
        if hasSim && !allowSimRoute {
            logAsync(["action": "sim_route_rejected", "event_id": eventId, "agent": agent, "ev": event, "session": session])
            return ("sim_route_disabled", eventId)
        }
        let effectiveDryRun = dryRunAll || requestedDryRun || hasSim

        // Monotonic clock for dedup & TTL; commit dedup ONLY after enqueue succeeds!
        let now = monotonicNow()
        let prio = eventPriority(event)
        let dedupTool = (json["dedup_tool"] as? String).flatMap { $0.isEmpty ? nil : $0 }
            ?? tool.flatMap { $0.isEmpty ? nil : $0 }
        let dedupKey = "\(agent)|\(session)|\(event)|\(project ?? "")|\(dedupTool ?? "")|\(text ?? "")"
        let isPermission = event == "permission_prompt" || event == "permission_request"
        let isQuestion = event == "needs_input" && ((json["question"] as? Bool) ?? false)
        let genericKey: String? = (isPermission && (text ?? "").isEmpty) || isQuestion ? "\(agent)|\(session)|permission" : nil
        let lookupKey = isPermission && (dedupTool ?? "").isEmpty ? (genericKey ?? dedupKey) : dedupKey
        let window = dedupWindow(for: event)

        var evictedVictim: QueuedEvent? = nil

        cond.lock()
        if let last = recentKeys[lookupKey], now - last < window {
            cond.unlock()
            logAsync(["action": "dedup_dropped", "event_id": eventId, "agent": agent, "ev": event, "session": session])
            broadcastMirrorEvent(
                eventId: eventId,
                source: source,
                agent: agent,
                event: event,
                ternPane: ternPane,
                verdict: "dedup_dropped",
                reason: "dedup_window",
                commandName: commandName,
                tookMs: tookMs,
                exitStatus: exitStatus,
                dedupTool: dedupTool,
                text: text
            )
            return ("dedup_dropped", eventId)
        }

        let item = QueuedEvent(
            eventId: eventId,
            source: source,
            agent: agent,
            event: event,
            session: session,
            ternPane: ternPane,
            commandName: commandName,
            tookMs: tookMs,
            exitStatus: exitStatus,
            dedupKey: dedupKey,
            genericDedupKey: genericKey,
            priority: prio,
            project: project,
            tool: tool,
            dedupTool: dedupTool,
            text: text,
            enqueuedAt: now,
            simulatedRoute: simRoute,
            simulatedRoutePost: simRoutePost,
            dryRun: effectiveDryRun
        )

        if queue.count >= maxQueueSize {
            if let victimIdx = queue.enumerated().min(by: {
                if $0.element.priority != $1.element.priority { return $0.element.priority < $1.element.priority }
                return $0.element.enqueuedAt < $1.element.enqueuedAt
            })?.offset {
                let victim = queue[victimIdx]
                if item.priority >= victim.priority {
                    queue.remove(at: victimIdx)
                    for key in [victim.dedupKey, victim.genericDedupKey].compactMap({ $0 }) where recentKeys[key] == victim.enqueuedAt {
                        recentKeys.removeValue(forKey: key)
                    }
                    evictedVictim = victim
                    queue.append(item)
                } else {
                    cond.unlock()
                    logAsync([
                        "action": "overflow_dropped",
                        "event_id": item.eventId,
                        "agent": item.agent,
                        "ev": item.event,
                        "session": item.session,
                        "prio": item.priority,
                    ])
                    broadcastMirrorEvent(
                        eventId: item.eventId,
                        source: item.source,
                        agent: item.agent,
                        event: item.event,
                        ternPane: item.ternPane,
                        verdict: "overflow_dropped",
                        reason: "queue_full_low_priority",
                        commandName: item.commandName,
                        tookMs: item.tookMs,
                        exitStatus: item.exitStatus,
                        dedupTool: item.dedupTool,
                        text: item.text
                    )
                    return ("overflow_dropped", eventId)
                }
            }
        } else {
            queue.append(item)
        }

        pruneRecentKeysLocked(now: now)
        recentKeys[dedupKey] = now
        if let genericKey = genericKey { recentKeys[genericKey] = now }
        cond.signal()
        cond.unlock()

        if let victim = evictedVictim {
            logAsync([
                "action": "overflow_dropped",
                "event_id": victim.eventId,
                "agent": victim.agent,
                "ev": victim.event,
                "session": victim.session,
                "prio": victim.priority,
            ])
            broadcastMirrorEvent(
                eventId: victim.eventId,
                source: victim.source,
                agent: victim.agent,
                event: victim.event,
                ternPane: victim.ternPane,
                verdict: "overflow_dropped",
                reason: "queue_evicted",
                commandName: victim.commandName,
                tookMs: victim.tookMs,
                exitStatus: victim.exitStatus,
                dedupTool: victim.dedupTool,
                text: victim.text
            )
        }

        logAsync([
            "action": "enqueued",
            "event_id": item.eventId,
            "agent": item.agent,
            "ev": item.event,
            "session": item.session,
            "source": item.source,
        ])
        broadcastMirrorEvent(
            eventId: item.eventId,
            source: item.source,
            agent: item.agent,
            event: item.event,
            ternPane: item.ternPane,
            verdict: "enqueued",
            reason: "enqueued",
            commandName: item.commandName,
            tookMs: item.tookMs,
            exitStatus: item.exitStatus,
            dedupTool: item.dedupTool,
            text: item.text
        )
        return ("enqueued", eventId)
    }

    func handleRequest(_ raw: String) -> String {
        guard let data = raw.data(using: .utf8),
              let json = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
            return "{\"status\":\"bad_json\"}\n"
        }
        if let opVal = json["op"] {
            if let op = opVal as? String, knownControlOps.contains(op) {
                return "{\"status\":\"protocol_error\"}\n"
            }
            return "{\"status\":\"bad_op\"}\n"
        }
        let event = ((json["event"] as? String) ?? "notification").lowercased()

        if event == "ping" {
            let v = checkRoute(requireHeadphones: requireHeadphones)
            let ms = manifestStatusSnapshot()
            let resp: [String: Any] = [
                "status": "ok",
                "output": v.output.name,
                "transport": v.output.transport,
                "allowed": v.allowed,
                "reason": v.reason,
                "mic_busy": v.input.micState.isBusy,
                "mic_state": v.input.micState.label,
                "clips": ms.clips,
                "pools": ms.pools,
                "tts_sock_present": useTTS && access(ttsSockPath, F_OK) == 0,
                "allow_sim_route": allowSimRoute,
                "require_headphones": requireHeadphones,
                "bridge_protocol": bridgeProtocolVersion,
                "lease_active": hasActiveLease(),
                "tern_pools_ready": ms.ternReady,
                "tern_pools_available": ms.ternAvailable,
            ]
            let out = (try? JSONSerialization.data(withJSONObject: resp)).flatMap { String(data: $0, encoding: .utf8) } ?? "{\"status\":\"ok\"}"
            return out + "\n"
        }

        let (status, eventId) = enqueueFromJSON(json, defaultSource: "hook")
        if status == "sim_route_disabled" {
            return "{\"status\":\"sim_route_disabled\"}\n"
        }
        if let data = encodeJSONLine(["status": status, "event_id": eventId]),
           let str = String(data: data, encoding: .utf8) {
            return str
        }
        return "{\"status\":\"\(status)\"}\n"
    }

    private func isRunning() -> Bool {
        cond.lock()
        let r = running
        cond.unlock()
        return r
    }

    private func rollbackDedupKeys(for item: QueuedEvent) {
        cond.lock()
        for key in [item.dedupKey, item.genericDedupKey].compactMap({ $0 }) where recentKeys[key] == item.enqueuedAt {
            recentKeys.removeValue(forKey: key)
        }
        cond.unlock()
    }

    private func popHighestPriority() -> QueuedEvent? {
        cond.lock()
        while queue.isEmpty && running {
            cond.wait(until: Date().addingTimeInterval(0.5))
        }
        if !running {
            cond.unlock()
            return nil
        }
        guard let bestIdx = queue.enumerated().max(by: {
            if $0.element.priority != $1.element.priority { return $0.element.priority < $1.element.priority }
            return $0.element.enqueuedAt > $1.element.enqueuedAt
        })?.offset else {
            cond.unlock()
            return nil
        }
        let item = queue.remove(at: bestIdx)
        cond.unlock()
        return item
    }

    /// Play WAV entirely from RAM via AVAudioPlayer (eliminates USB SSD I/O stutter under heavy load)
    /// while continuously checking CoreAudio route and enforcing a strict playback deadline.
    private func playClipInMemory(
        wavPath: String,
        item: QueuedEvent,
        voiceName: String,
        f0Med: Double,
        postDev: String,
        source: String,
        cacheHit: Bool,
        synthMs: Double
    ) {
        let audioData: Data
        do {
            audioData = try Data(contentsOf: URL(fileURLWithPath: wavPath))
        } catch {
            log(["action": "play_error", "event_id": item.eventId, "agent": item.agent, "ev": item.event, "reason": "read_failed", "error": "\(error)"])
            emitMirrorForItem(item, verdict: "play_error", reason: "read_failed")
            return
        }

        let player: AVAudioPlayer
        do {
            player = try AVAudioPlayer(data: audioData)
        } catch {
            log(["action": "play_error", "event_id": item.eventId, "agent": item.agent, "ev": item.event, "reason": "decode_failed", "error": "\(error)"])
            emitMirrorForItem(item, verdict: "play_error", reason: "decode_failed")
            return
        }

        let delegate = PlaybackDelegate()
        player.delegate = delegate

        guard player.prepareToPlay() else {
            log(["action": "play_error", "event_id": item.eventId, "agent": item.agent, "ev": item.event, "session": item.session, "reason": "prepare_failed"])
            emitMirrorForItem(item, verdict: "play_error", reason: "prepare_failed")
            return
        }

        // HIGH-01: Final route, TTL, and shutdown check AFTER reading WAV and prepareToPlay(), right before play().
        if !isRunning() {
            log(["action": "play_interrupted_shutdown", "event_id": item.eventId, "agent": item.agent, "ev": item.event, "session": item.session])
            return
        }
        let finalAge = monotonicNow() - item.enqueuedAt
        if finalAge > ttlSec {
            log(["action": "ttl_dropped_final", "event_id": item.eventId, "agent": item.agent, "ev": item.event, "session": item.session, "age_s": round(finalAge * 100) / 100])
            emitMirrorForItem(item, verdict: "ttl_dropped", reason: "ttl_expired_final")
            return
        }
        let finalVerdict = checkRoute(requireHeadphones: requireHeadphones)
        if !finalVerdict.allowed {
            log([
                "action": "blocked_preplay_final",
                "event_id": item.eventId,
                "agent": item.agent,
                "ev": item.event,
                "session": item.session,
                "reason": finalVerdict.reason,
                "dev": finalVerdict.output.name,
                "source": source,
            ])
            rollbackDedupKeys(for: item)
            emitMirrorForItem(item, verdict: mirrorVerdictForRouteBlock(finalVerdict.reason), reason: finalVerdict.reason)
            return
        }

        let playStart = monotonicNow()
        guard player.play() else {
            log(["action": "play_error", "event_id": item.eventId, "agent": item.agent, "ev": item.event, "session": item.session, "reason": "start_failed"])
            emitMirrorForItem(item, verdict: "play_error", reason: "start_failed")
            return
        }

        let maxPlaySec = max(player.duration + 5.0, 20.0)
        let deadline = playStart + maxPlaySec
        var nextRouteCheck = playStart + 0.05

        while player.isPlaying {
            if !isRunning() {
                player.stop()
                log(["action": "play_interrupted_shutdown", "event_id": item.eventId, "agent": item.agent, "ev": item.event, "session": item.session])
                return
            }
            let now = monotonicNow()
            if now >= deadline {
                player.stop()
                log(["action": "play_error", "event_id": item.eventId, "agent": item.agent, "ev": item.event, "session": item.session, "reason": "playback_timeout"])
                emitMirrorForItem(item, verdict: "play_error", reason: "playback_timeout")
                return
            }
            if now >= nextRouteCheck {
                let v = checkRoute(requireHeadphones: requireHeadphones)
                if !v.allowed {
                    player.stop()
                    log([
                        "action": "play_interrupted_route",
                        "event_id": item.eventId,
                        "agent": item.agent,
                        "ev": item.event,
                        "session": item.session,
                        "reason": v.reason,
                        "dev": v.output.name,
                    ])
                    emitMirrorForItem(item, verdict: mirrorVerdictForRouteBlock(v.reason), reason: v.reason)
                    return
                }
                nextRouteCheck = now + 0.06
            }
            // This thread's run loop has no sources, so RunLoop.run would return at once and spin.
            // Delegate callbacks arrive on the main run loop driven by start().
            usleep(25_000)
        }

        // Allow AVAudioPlayerDelegate callback on RunLoop.main to settle (MEDIUM-06).
        let settleDeadline = monotonicNow() + 0.5
        while !delegate.snapshot().finished && monotonicNow() < settleDeadline {
            usleep(10_000)
        }
        let elapsedSec = round((monotonicNow() - playStart) * 100) / 100
        let snap = delegate.snapshot()
        if let err = snap.decodeError {
            log([
                "action": "play_error",
                "event_id": item.eventId,
                "agent": item.agent,
                "ev": item.event,
                "session": item.session,
                "reason": "decode_error",
                "error": err,
                "elapsed_s": elapsedSec,
            ])
            emitMirrorForItem(item, verdict: "play_error", reason: "decode_error")
            return
        }
        guard snap.finished && snap.succeeded else {
            log([
                "action": "play_error",
                "event_id": item.eventId,
                "agent": item.agent,
                "ev": item.event,
                "session": item.session,
                "reason": "incomplete_playback",
                "delegate_finished": snap.finished,
                "delegate_succeeded": snap.succeeded,
                "elapsed_s": elapsedSec,
                "duration_s": round(player.duration * 100) / 100,
            ])
            emitMirrorForItem(item, verdict: "play_error", reason: "incomplete_playback")
            return
        }

        log([
            "action": "played",
            "event_id": item.eventId,
            "agent": item.agent,
            "ev": item.event,
            "session": item.session,
            "prio": item.priority,
            "voice": voiceName,
            "f0": f0Med,
            "dev": finalVerdict.output.name,
            "source": source,
            "cache_hit": cacheHit,
            "synth_ms": synthMs,
            "duration_s": round(player.duration * 100) / 100,
            "elapsed_s": elapsedSec,
        ])
        emitMirrorForItem(item, verdict: "played", reason: finalVerdict.reason)
    }

    private func mirrorVerdictForRouteBlock(_ reason: String) -> String {
        if reason.hasPrefix("blocked_mic_busy") { return "blocked_mic_busy" }
        if reason.hasPrefix("blocked_mic_unknown") { return "blocked_mic_unknown" }
        return "blocked_route"
    }

    private func emitMirrorForItem(_ item: QueuedEvent, verdict: String, reason: String) {
        broadcastMirrorEvent(
            eventId: item.eventId,
            source: item.source,
            agent: item.agent,
            event: item.event,
            ternPane: item.ternPane,
            verdict: verdict,
            reason: reason,
            commandName: item.commandName,
            tookMs: item.tookMs,
            exitStatus: item.exitStatus,
            dedupTool: item.dedupTool,
            text: item.text
        )
    }

    private func workerLoop() {
        while let item = popHighestPriority() {
            let age = monotonicNow() - item.enqueuedAt
            if age > ttlSec {
                log(["action": "ttl_dropped", "event_id": item.eventId, "agent": item.agent, "ev": item.event, "session": item.session, "age_s": round(age * 100) / 100])
                emitMirrorForItem(item, verdict: "ttl_dropped", reason: "ttl_expired")
                continue
            }

            // First pre-synth route check (save GPU work if unplugged / mic busy / mic unknown)
            let (preOk, preReason, preDev) = evaluateRoute(simulated: item.simulatedRoute)
            if !preOk {
                log(["action": "blocked_preplay", "event_id": item.eventId, "agent": item.agent, "ev": item.event, "session": item.session, "reason": preReason, "dev": preDev])
                rollbackDedupKeys(for: item)
                emitMirrorForItem(item, verdict: mirrorVerdictForRouteBlock(preReason), reason: preReason)
                continue
            }

            // Two-tier routing: static exact pool -> 0 GPU; dynamic context or uncached -> runtime tts.sock -> fallback cache
            var wavPath: String?
            var voiceName = ""
            var f0Med = 0.0
            var source = "cache"
            var cacheHit = true
            var synthMs = 0.0

            let hasCustomText = !(item.text ?? "").isEmpty
            let hasStopProject = item.event == "stop" && !(item.project ?? "").isEmpty
            let hasPermTool = (item.event == "permission_prompt" || item.event == "permission_request") && !(item.tool ?? "").isEmpty
            let hasDynamicContext = hasCustomText || hasStopProject || hasPermTool
            if !hasDynamicContext, let exactClip = resolveExactClip(agent: item.agent, event: item.event), exactClip.f0_med_hz >= minF0Hz {
                wavPath = exactClip.wav
                voiceName = exactClip.voice
                f0Med = exactClip.f0_med_hz
                source = "cache_pool"
                cacheHit = true
            } else if let rtClip = requestRuntimeTTS(item) {
                wavPath = rtClip.wav
                voiceName = rtClip.voice
                f0Med = rtClip.f0MedHz
                source = "runtime"
                cacheHit = rtClip.cacheHit
                synthMs = rtClip.synthMs
            } else if let clip = resolveClip(agent: item.agent, event: item.event), clip.f0_med_hz >= minF0Hz {
                wavPath = clip.wav
                voiceName = clip.voice
                f0Med = clip.f0_med_hz
                source = "cache"
            }

            guard let finalWav = wavPath, f0Med >= minF0Hz else {
                log(["action": "no_safe_clip", "event_id": item.eventId, "agent": item.agent, "ev": item.event, "session": item.session])
                emitMirrorForItem(item, verdict: "no_safe_clip", reason: "no_safe_clip")
                continue
            }

            // Re-check TTL after synthesis/fallback before playing stale notifications.
            let postAge = monotonicNow() - item.enqueuedAt
            if postAge > ttlSec {
                log(["action": "ttl_dropped_post_synth", "event_id": item.eventId, "agent": item.agent, "ev": item.event, "session": item.session, "age_s": round(postAge * 100) / 100])
                emitMirrorForItem(item, verdict: "ttl_dropped", reason: "ttl_expired_post_synth")
                continue
            }

            // Second post-synthesis route check (anti-race when runtime TTS takes seconds!)
            let postSim = item.simulatedRoutePost ?? item.simulatedRoute
            let (postOk, postReason, postDev) = evaluateRoute(simulated: postSim)
            if !postOk {
                log([
                    "action": "blocked_post_synth",
                    "event_id": item.eventId,
                    "agent": item.agent,
                    "ev": item.event,
                    "session": item.session,
                    "reason": postReason,
                    "dev": postDev,
                    "source": source,
                ])
                rollbackDedupKeys(for: item)
                emitMirrorForItem(item, verdict: mirrorVerdictForRouteBlock(postReason), reason: postReason)
                continue
            }

            // Defense-in-depth for H1 & --dry-run-all: simulated routes or global dry-run can NEVER invoke real audio playback.
            if dryRunAll || item.dryRun || item.simulatedRoute != nil || item.simulatedRoutePost != nil {
                log([
                    "action": "dry_run_play",
                    "event_id": item.eventId,
                    "agent": item.agent,
                    "ev": item.event,
                    "session": item.session,
                    "prio": item.priority,
                    "voice": voiceName,
                    "f0": f0Med,
                    "wav": finalWav,
                    "dev": postDev,
                    "source": source,
                    "cache_hit": cacheHit,
                    "synth_ms": synthMs,
                ])
                emitMirrorForItem(item, verdict: "dry_run_play", reason: postReason)
                continue
            }

            playClipInMemory(
                wavPath: finalWav,
                item: item,
                voiceName: voiceName,
                f0Med: f0Med,
                postDev: postDev,
                source: source,
                cacheHit: cacheHit,
                synthMs: synthMs
            )
        }
    }

    private func installSignalHandlers() {
        signal(SIGPIPE, SIG_IGN)
        let sigQueue = DispatchQueue(label: "voice-notifyd.signals")
        for sig in [SIGTERM, SIGINT] {
            signal(sig, SIG_IGN)
            let src = DispatchSource.makeSignalSource(signal: sig, queue: sigQueue)
            src.setEventHandler { [weak self] in
                self?.shutdown()
            }
            src.resume()
            sigSources.append(src)
        }
    }

    private func cleanupSocketAndLock() {
        cleanupLock.lock()
        let sfd = serverFD
        serverFD = -1
        let dev = boundSockDev
        let ino = boundSockIno
        boundSockDev = nil
        boundSockIno = nil
        let lfd = lockFD
        lockFD = -1
        cleanupLock.unlock()

        if sfd >= 0 {
            _ = Darwin.shutdown(sfd, SHUT_RDWR)
            close(sfd)
        }
        if let dev = dev, let ino = ino {
            try? safeUnlinkSocketIfMatch(path: sockPath, expectedDev: dev, expectedIno: ino)
        }
        if lfd >= 0 {
            _ = flock(lfd, LOCK_UN)
            close(lfd)
        }
    }

    func shutdown() {
        cond.lock()
        let wasRunning = running
        running = false
        cond.broadcast()
        cond.unlock()
        guard wasRunning else { return }
        closeAllControlSessions()
        cleanupSocketAndLock()
        log(["event": "daemon_stopped", "pid": getpid()])
    }

    /// Connect to our own sockPath. A remounted volume keeps the socket file (often with the same inode),
    /// so only a real connect() proves clients can still reach this process.
    private func isSocketReachable() -> Bool {
        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { return true } // fd exhaustion is handled by the accept loop
        defer { close(fd) }
        return connectWithDeadline(fd: fd, path: sockPath, deadline: monotonicNow() + 0.5)
    }

    private func acquireInstanceLock() throws {
        let fd = open(lockPath, O_CREAT | O_RDWR | O_CLOEXEC | O_NOFOLLOW, S_IRUSR | S_IWUSR)
        guard fd >= 0 else {
            throw NSError(domain: "voice-notifyd", code: Int(errno), userInfo: [NSLocalizedDescriptionKey: "Failed to open lock file: \(lockPath)"])
        }
        _ = fchmod(fd, 0o600)
        if flock(fd, LOCK_EX | LOCK_NB) != 0 {
            let err = errno
            close(fd)
            throw NSError(
                domain: "voice-notifyd",
                code: Int(err),
                userInfo: [NSLocalizedDescriptionKey: "Another voice-notifyd instance holds lock: \(lockPath)"]
            )
        }
        lockFD = fd
    }

    func start() throws {
        installSignalHandlers()
        try ensureVolumeMounted(for: baseDir)
        try FileManager.default.createDirectory(
            atPath: baseDir,
            withIntermediateDirectories: true,
            attributes: [.posixPermissions: 0o700]
        )
        var bst = stat()
        guard lstat(baseDir, &bst) == 0,
              (bst.st_mode & S_IFMT) == S_IFDIR,
              bst.st_uid == getuid() else {
            throw NSError(domain: "voice-notifyd", code: Int(EACCES), userInfo: [NSLocalizedDescriptionKey: "Invalid or unsafe base directory: \(baseDir)"])
        }
        guard chmod(baseDir, 0o700) == 0 else {
            throw NSError(domain: "voice-notifyd", code: Int(errno), userInfo: [NSLocalizedDescriptionKey: "chmod(0700) failed on base directory: \(baseDir)"])
        }
        try acquireInstanceLock()
        defer {
            cleanupSocketAndLock()
            logQueue.sync {}
        }

        for path in [logPath, logPath + ".1"] {
            var lst = stat()
            if lstat(path, &lst) == 0 && (lst.st_mode & S_IFMT) == S_IFREG {
                _ = chmod(path, 0o600) // tighten logs from older versions without following symlinks
            }
        }
        loadManifestIfNeeded(force: true)
        _ = checkRoute(requireHeadphones: requireHeadphones) // Warm up CoreAudio handle before accepting connections
        try safeUnlinkSocketIfMatch(path: sockPath, expectedDev: nil, expectedIno: nil)

        serverFD = socket(AF_UNIX, SOCK_STREAM, 0)
        guard serverFD >= 0 else {
            throw NSError(domain: "voice-notifyd", code: Int(errno), userInfo: [NSLocalizedDescriptionKey: "socket() failed"])
        }
        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        let bytes = sockPath.utf8CString
        guard bytes.count <= MemoryLayout.size(ofValue: addr.sun_path) else {
            throw NSError(domain: "voice-notifyd", code: 1, userInfo: [NSLocalizedDescriptionKey: "socket path too long"])
        }
        withUnsafeMutablePointer(to: &addr.sun_path) { ptr in
            ptr.withMemoryRebound(to: CChar.self, capacity: bytes.count) { dst in
                for i in 0..<bytes.count { dst[i] = bytes[i] }
            }
        }
        let len = socklen_t(MemoryLayout<sockaddr_un>.size)
        let rcBind: Int32 = {
            let oldMask = umask(0o077)
            defer { _ = umask(oldMask) }
            return withUnsafePointer(to: &addr) { ptr in
                ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { bind(serverFD, $0, len) }
            }
        }()
        guard rcBind == 0 else {
            throw NSError(domain: "voice-notifyd", code: Int(errno), userInfo: [NSLocalizedDescriptionKey: "bind() failed"])
        }
        guard chmod(sockPath, 0o600) == 0 else {
            throw NSError(domain: "voice-notifyd", code: Int(errno), userInfo: [NSLocalizedDescriptionKey: "chmod(0600) failed on socket: \(sockPath)"])
        }
        var st = stat()
        if lstat(sockPath, &st) == 0 {
            boundSockDev = st.st_dev
            boundSockIno = st.st_ino
        }

        guard listen(serverFD, 32) == 0 else {
            throw NSError(domain: "voice-notifyd", code: Int(errno), userInfo: [NSLocalizedDescriptionKey: "listen() failed"])
        }

        let worker = Thread { [weak self] in self?.workerLoop() }
        worker.qualityOfService = .userInteractive
        worker.start()

        log([
            "event": "daemon_started",
            "sock": sockPath,
            "tts_sock": ttsSockPath,
            "use_tts": useTTS,
            "allow_sim_route": allowSimRoute,
            "dry_run_all": dryRunAll,
            "lease_ttl_sec": leaseTTLSec,
            "require_headphones": requireHeadphones,
            "pid": getpid(),
        ])

        let connQueue = DispatchQueue(label: "voice-notifyd.conn", qos: .userInitiated, attributes: .concurrent)
        let errLock = NSLock()
        var fatalAcceptError: Error? = nil

        let listenFD = serverFD
        let acceptThread = Thread { [weak self] in
            guard let self = self else { return }
            var consecutiveResourceErrors = 0
            while self.isRunning() {
                let cli = accept(listenFD, nil, nil)
                if cli < 0 {
                    let err = errno
                    if !self.isRunning() { break }
                    if err == EINTR || err == ECONNABORTED || err == EAGAIN || err == EWOULDBLOCK {
                        consecutiveResourceErrors = 0
                        continue
                    }
                    if err == EMFILE || err == ENFILE || err == ENOBUFS || err == ENOMEM {
                        consecutiveResourceErrors += 1
                        self.log(["event": "accept_transient_error", "errno": err, "count": consecutiveResourceErrors])
                        if consecutiveResourceErrors >= 10 {
                            errLock.lock()
                            fatalAcceptError = NSError(
                                domain: "voice-notifyd",
                                code: Int(err),
                                userInfo: [NSLocalizedDescriptionKey: "Persistent accept() resource error: \(err)"]
                            )
                            errLock.unlock()
                            self.shutdown()
                            return
                        }
                        usleep(50_000)
                        continue
                    }
                    self.log(["event": "accept_fatal_error", "errno": err])
                    errLock.lock()
                    fatalAcceptError = NSError(
                        domain: "voice-notifyd",
                        code: Int(err),
                        userInfo: [NSLocalizedDescriptionKey: "Fatal accept() error: \(err)"]
                    )
                    errLock.unlock()
                    self.shutdown()
                    return
                }
                consecutiveResourceErrors = 0

                guard configureSocketSafety(cli, timeoutSec: 0.5) else {
                    close(cli)
                    continue
                }

                if self.connSem.wait(timeout: .now()) != .success {
                    let busy = "{\"status\":\"busy\"}\n".data(using: .utf8)!
                    _ = writeAllWithDeadline(fd: cli, data: busy, deadline: monotonicNow() + 0.05)
                    close(cli)
                    continue
                }

                connQueue.async { [weak self] in
                    var handedOff = false
                    defer {
                        if !handedOff {
                            close(cli)
                            self?.connSem.signal()
                        }
                    }
                    guard let self = self else { return }
                    let deadline = monotonicNow() + 0.5
                    let rawLine: String
                    let leftover: Data
                    switch readLineWithDeadline(fd: cli, maxBytes: maxReqBytes, deadline: deadline) {
                    case .line(let raw, let extra):
                        rawLine = raw
                        leftover = extra
                    case .tooLarge:
                        if let respData = "{\"status\":\"frame_too_large\"}\n".data(using: .utf8) {
                            _ = writeAllWithDeadline(fd: cli, data: respData, deadline: deadline)
                        }
                        return
                    case .incomplete:
                        if let respData = "{\"status\":\"incomplete_frame\"}\n".data(using: .utf8) {
                            _ = writeAllWithDeadline(fd: cli, data: respData, deadline: deadline)
                        }
                        return
                    case .timeout:
                        if let respData = "{\"status\":\"timeout\"}\n".data(using: .utf8) {
                            _ = writeAllWithDeadline(fd: cli, data: respData, deadline: deadline)
                        }
                        return
                    case .ioError:
                        if let respData = "{\"status\":\"bad_frame\"}\n".data(using: .utf8) {
                            _ = writeAllWithDeadline(fd: cli, data: respData, deadline: deadline)
                        }
                        return
                    }

                    if let handshake = self.tryParseLeaseOpen(rawLine) {
                        switch handshake {
                        case .valid(let openReq):
                            if self.acceptLease(fd: cli, openReq: openReq, leftover: leftover) {
                                handedOff = true
                                self.connSem.signal()
                                return
                            } else {
                                let errResp = self.isRunning() ? "{\"status\":\"too_many_leases\"}\n" : "{\"status\":\"shutting_down\"}\n"
                                if let respData = errResp.data(using: .utf8) {
                                    _ = writeAllWithDeadline(fd: cli, data: respData, deadline: deadline)
                                }
                                return
                            }
                        case .reject(let errResp):
                            if let respData = errResp.data(using: .utf8) {
                                _ = writeAllWithDeadline(fd: cli, data: respData, deadline: deadline)
                            }
                            return
                        }
                    }

                    let resp = self.handleRequest(rawLine)
                    if let respData = resp.data(using: .utf8) {
                        _ = writeAllWithDeadline(fd: cli, data: respData, deadline: deadline)
                    }
                }
            }
        }
        acceptThread.start()

        // Drive RunLoop.main so AVAudioPlayerDelegate callbacks are delivered reliably while running.
        var nextProbe = monotonicNow() + sockProbeIntervalSec
        var probeFailures = 0
        while isRunning() {
            RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.1))
            guard monotonicNow() >= nextProbe else { continue }
            nextProbe = monotonicNow() + sockProbeIntervalSec
            // While the volume is away there is nothing to rebind; wait for it to come back.
            if (try? ensureVolumeMounted(for: baseDir)) == nil || isSocketReachable() {
                probeFailures = 0
                continue
            }
            probeFailures += 1
            if probeFailures >= sockProbeMaxFailures && isRunning() {
                log(["event": "socket_unreachable", "sock": sockPath])
                shutdown()
                // Non-zero exit makes launchd (KeepAlive.SuccessfulExit=false) start a fresh instance.
                throw NSError(domain: "voice-notifyd", code: Int(ECONNREFUSED), userInfo: [NSLocalizedDescriptionKey: "Socket no longer reachable: \(sockPath)"])
            }
        }

        errLock.lock()
        let acceptErr = fatalAcceptError
        errLock.unlock()
        if let acceptErr = acceptErr {
            throw acceptErr
        }
    }
}

// MARK: - CLI Entry

signal(SIGPIPE, SIG_IGN)
let args = CommandLine.arguments
var baseDir = defaultBaseDir
var ttsSockOverride: String? = nil
var ttsTimeoutSec: TimeInterval = 45.0
var useTTS = true
var allowSimRoute = false
var dryRunAll = false
var leaseTTLSec: TimeInterval = defaultLeaseTTLSec
var requireHeadphones = false
var selfTestRoute = false
var checkRouteOnly = false

var idx = 1
while idx < args.count {
    switch args[idx] {
    case "--base-dir": if idx + 1 < args.count { baseDir = args[idx + 1]; idx += 1 }
    case "--tts-sock": if idx + 1 < args.count { ttsSockOverride = args[idx + 1]; idx += 1 }
    case "--tts-timeout": if idx + 1 < args.count, let v = Double(args[idx + 1]), v > 0 { ttsTimeoutSec = v; idx += 1 }
    case "--no-tts": useTTS = false
    case "--allow-sim-route": allowSimRoute = true
    case "--dry-run-all": dryRunAll = true
    case "--lease-ttl-sec": if idx + 1 < args.count, let v = Double(args[idx + 1]), v > 0 { leaseTTLSec = v; idx += 1 }
    case "--require-headphones": requireHeadphones = true
    case "--self-test-route": selfTestRoute = true
    case "--check-route": checkRouteOnly = true
    default: break
    }
    idx += 1
}

if selfTestRoute {
    exit(runSelfTestRoute())
}
if checkRouteOnly {
    let v = checkRoute(requireHeadphones: requireHeadphones)
    let obj: [String: Any] = [
        "allowed": v.allowed,
        "reason": v.reason,
        "require_headphones": requireHeadphones,
        "output": [
            "name": v.output.name,
            "uid": v.output.uid,
            "transport": v.output.transport,
            "data_source": v.output.dataSource,
            "data_source_fourcc": v.output.dataSourceFourCC,
        ],
        "input": [
            "name": v.input.name,
            "uid": v.input.uid,
            "transport": v.input.transport,
            "in_running": v.input.micState.isBusy,
            "mic_state": v.input.micState.label,
        ],
    ]
    let d = try! JSONSerialization.data(withJSONObject: obj, options: [.prettyPrinted, .sortedKeys])
    print(String(data: d, encoding: .utf8)!)
    exit(0)
}

let daemon = VoiceNotifyDaemon(
    baseDir: baseDir,
    ttsSockPath: ttsSockOverride,
    ttsTimeoutSec: ttsTimeoutSec,
    useTTS: useTTS,
    allowSimRoute: allowSimRoute,
    dryRunAll: dryRunAll,
    leaseTTLSec: leaseTTLSec,
    requireHeadphones: requireHeadphones
)
do {
    try daemon.start()
} catch {
    fputs("voice-notifyd error: \(error)\n", stderr)
    exit(1)
}
