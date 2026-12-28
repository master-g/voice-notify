import AppKit
import AVFoundation
import CoreAudio
import Darwin
import Foundation

// MARK: - Monotonic Clock

private func monotonicNow() -> TimeInterval {
    Double(clock_gettime_nsec_np(CLOCK_MONOTONIC)) / 1_000_000_000.0
}

// MARK: - Main-Thread NSWorkspace Frontmost Application Cache

/// Tracks the macOS frontmost application's bundle identifier strictly on the main run loop
/// using NSWorkspace notifications (never touching NSApplication / NSApp and never touching
/// AppKit off the main thread). Nil or transient system overlays degrade fail-open.
final class FrontmostAppTracker {
    private let lock = NSLock()
    private var cachedBundleId: String? = nil
    private var workspaceObservers: [NSObjectProtocol] = []
    private var distributedObservers: [NSObjectProtocol] = []

    func startOnMainThread() {
        let initial = NSWorkspace.shared.frontmostApplication?.bundleIdentifier
        setBundleId(initial)

        let wsCenter = NSWorkspace.shared.notificationCenter
        let actObs = wsCenter.addObserver(
            forName: NSWorkspace.didActivateApplicationNotification,
            object: nil,
            queue: .main
        ) { [weak self] note in
            let app = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication
            self?.setBundleId(app?.bundleIdentifier)
        }
        let resignObs = wsCenter.addObserver(
            forName: NSWorkspace.sessionDidResignActiveNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            self?.setBundleId(nil)
        }
        let becomeObs = wsCenter.addObserver(
            forName: NSWorkspace.sessionDidBecomeActiveNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            self?.setBundleId(NSWorkspace.shared.frontmostApplication?.bundleIdentifier)
        }
        workspaceObservers = [actObs, resignObs, becomeObs]

        let distCenter = DistributedNotificationCenter.default()
        let lockObs = distCenter.addObserver(
            forName: Notification.Name("com.apple.screenIsLocked"),
            object: nil,
            queue: .main
        ) { [weak self] _ in
            self?.setBundleId(nil)
        }
        let unlockObs = distCenter.addObserver(
            forName: Notification.Name("com.apple.screenIsUnlocked"),
            object: nil,
            queue: .main
        ) { [weak self] _ in
            self?.setBundleId(NSWorkspace.shared.frontmostApplication?.bundleIdentifier)
        }
        distributedObservers = [lockObs, unlockObs]
    }

    func stop() {
        let wsCenter = NSWorkspace.shared.notificationCenter
        for obs in workspaceObservers { wsCenter.removeObserver(obs) }
        workspaceObservers.removeAll()
        let distCenter = DistributedNotificationCenter.default()
        for obs in distributedObservers { distCenter.removeObserver(obs) }
        distributedObservers.removeAll()
    }

    private func setBundleId(_ bundleId: String?) {
        lock.lock()
        cachedBundleId = bundleId
        lock.unlock()
    }

    func currentBundleId() -> String? {
        lock.lock()
        let v = cachedBundleId
        lock.unlock()
        return v
    }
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

struct CrossSourceKey: Hashable {
    let ternPane: String
    let generation: Int
    let semanticClass: String
}

struct HookInstanceKey: Hashable {
    let ternPane: String
    let generation: Int
    let agent: String
    let semanticClass: String
}

struct CrossSourceEntry {
    let eventId: String
    let source: String
    let recordedAt: TimeInterval
    var confirmed: Bool
}

struct PendingCrossSourceCandidate {
    let blockingEventId: String
    let leaseClient: String
    let leaseSessionId: UInt64
    let leaseEpoch: Int
    let eventId: String
    let source: String
    let agent: String
    let event: String
    let session: String
    let ternPane: String
    let generation: Int
    let crossSourceKey: CrossSourceKey
    let dedupKey: String
    let nativeObserved: Bool
    let nativeNotificationClass: String
    let commandName: String?
    let tookMs: Int?
    let exitStatus: Int?
    let project: String?
    let tool: String?
    let dedupTool: String?
    let text: String?
    let isQuestion: Bool
    let simulatedRoute: String?
    let simulatedRoutePost: String?
    let simFrontmost: SimFrontmostOverride
    let dryRun: Bool
    let enqueuedAt: TimeInterval
}

struct RouteAndPoolSnapshot {
    let route: [String: Any]
    let routeSeq: UInt64
    let poolSeq: UInt64
    let clips: Int
    let pools: Int
    let ternReady: Bool
    let ternAvailable: [String]
}

enum SimFrontmostOverride: Equatable {
    case none
    case set(String?)
}

struct QueuedEvent {
    let eventId: String
    let source: String
    let agent: String
    let event: String
    let session: String
    let ternPane: String?
    let ternGoverned: Bool
    let leaseClient: String?
    let leaseSessionId: UInt64?
    let leaseEpoch: Int?
    let crossSourceKey: CrossSourceKey?
    let nativeObserved: Bool
    let nativeNotificationClass: String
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
    let dedupStamp: TimeInterval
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
let defaultHoldbackMs: Int = 400
let crossSourceDedupWindowSec: TimeInterval = 3.0
let hookBackedTTLSec: TimeInterval = 6.0 * 3600.0
let maxHookBackedInstances = 512
let maxCrossSourceRecent = 256
let maxPendingCandidatesPerKey = 4
let maxPendingCrossSourceCandidates = 64
let maxPendingHoldbacks = 128
let maxTrackedPanes = 1024
let maxControlSessions = 8
let maxMirrorQueueItems = 64
let maxMirrorQueueBytes = 256 * 1024
let maxControlQueueFrames = 256
let maxTernPaneID: UInt64 = 9_007_199_254_740_991
let knownSimKeys: Set<String> = ["sim_route", "sim_route_post", "sim_frontmost"]
let validControlEmitSources: Set<String> = ["tern_native", "tern_command", "tern_test"]
let validPaneLifecycleKinds: Set<String> = [
    "command_finished",
    "agent_exited",
    "pane_exited",
    "pane_closed",
]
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

private func isIdentifierTrimScalar(_ scalar: Unicode.Scalar) -> Bool {
    let v = scalar.value
    if v <= 0x20 || v == 0x7F || v == 0x85 {
        return true
    }
    return scalar.properties.isWhitespace
}

private func normalizeIdentifierScalar(_ raw: String?, maxScalars: Int, fallback: String) -> String {
    guard let s = raw else { return fallback }
    var scalars = Array(s.unicodeScalars)
    while let first = scalars.first, isIdentifierTrimScalar(first) {
        scalars.removeFirst()
    }
    while let last = scalars.last, isIdentifierTrimScalar(last) {
        scalars.removeLast()
    }
    if scalars.isEmpty {
        return fallback
    }
    // Lowercase and truncate strictly by Unicode scalar count (matching Python str[:N])
    let lowerScalars = Array(String(String.UnicodeScalarView(scalars)).lowercased().unicodeScalars)
    var sliced = Array(lowerScalars.prefix(maxScalars))
    while let first = sliced.first, isIdentifierTrimScalar(first) {
        sliced.removeFirst()
    }
    while let last = sliced.last, isIdentifierTrimScalar(last) {
        sliced.removeLast()
    }
    if sliced.isEmpty {
        return fallback
    }
    return String(String.UnicodeScalarView(sliced))
}

private func hasDisallowedControlScalar(_ s: String) -> Bool {
    return s.unicodeScalars.contains { $0.value < 0x20 || $0.value == 0x7F }
}

private func normalizeAgentName(_ raw: String?, fallback: String = "claude") -> String {
    return normalizeIdentifierScalar(raw, maxScalars: 32, fallback: fallback)
}

private func normalizeEventName(_ raw: String?, fallback: String = "notification") -> String {
    return normalizeIdentifierScalar(raw, maxScalars: 40, fallback: fallback)
}

private func normalizeTernPane(_ raw: Any?) -> String? {
    guard let s = raw as? String else { return nil }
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

private func encodeJSONLine(_ obj: [String: Any]) -> Data? {
    guard let data = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys]) else { return nil }
    var out = data
    out.append(0x0A)
    return out
}

private func parseSimFrontmost(_ json: [String: Any]) -> SimFrontmostOverride {
    guard let raw = json["sim_frontmost"] else { return .none }
    if raw is NSNull { return .set(nil) }
    if let s = raw as? String {
        let trimmed = s.trimmingCharacters(in: .whitespacesAndNewlines)
        return .set(trimmed.isEmpty ? nil : trimmed)
    }
    return .set(nil)
}

private func semanticClass(for event: String) -> String {
    switch event {
    case "permission_prompt", "permission_request", "needs_input", "elicitation", "elicitation_dialog":
        return "attention"
    case "stop":
        return "complete"
    case "error":
        return "error"
    case "command_finished", "command_failed":
        return "command"
    default:
        return "other"
    }
}

private func defaultNativeNotificationClass(for event: String) -> String {
    switch semanticClass(for: event) {
    case "attention":
        return "needs_attention"
    case "complete", "error":
        return "turn_finished"
    default:
        return "none"
    }
}

private func isHighPriorityEvent(_ event: String) -> Bool {
    event == "permission_prompt" || event == "permission_request" || event == "error"
}

private func isTernFrontmost(frontmostBundleId: String?, appBundleId: String) -> Bool {
    guard let fb = frontmostBundleId, !fb.isEmpty else { return false }
    if fb == "com.apple.UserNotificationCenter" { return false }
    return fb == appBundleId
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
    var simFrontmost: SimFrontmostOverride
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
    let simFrontmost: SimFrontmostOverride
}

struct PendingHoldback {
    let holdbackId: UInt64
    let leaseSessionId: UInt64
    let leaseClient: String
    let leaseEpoch: Int
    let ternPane: String
    let generation: Int
    let semanticClass: String
    let eventId: String
    let source: String
    let agent: String
    let event: String
    let session: String
    let commandName: String?
    let tookMs: Int?
    let exitStatus: Int?
    let project: String?
    let tool: String?
    let dedupTool: String?
    let text: String?
    let isQuestion: Bool
    let simulatedRoute: String?
    let simulatedRoutePost: String?
    let simFrontmost: SimFrontmostOverride
    let dryRun: Bool
    let nativeObserved: Bool
    let nativeNotificationClass: String
    let createdAt: TimeInterval
    let timer: DispatchSourceTimer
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
    private var started = false
    private var fdClosed = false
    private var closing = false
    private var closeAfterDrain = false
    private var onPhysicalClose: (() -> Void)?

    private var readBuf = Data()
    private var activeFrame: Data? = nil
    private var activeOffset: Int = 0
    private var controlFrames: [Data] = []
    private var mirrorFrames: [Data] = []
    private var mirrorBytes: Int = 0
    private(set) var droppedMirrorFrames: Int = 0
    private(set) var writeWouldBlockCount: Int = 0
    private(set) var partialWriteCount: Int = 0

    var onFrame: ((LeaseSession, String) -> Void)?
    var onDisconnect: ((LeaseSession, String) -> Void)?
    var onTTLTimeout: ((LeaseSession) -> Void)?
    var onFullyClosed: ((LeaseSession) -> Void)?

    init(
        id: UInt64,
        fd: Int32,
        client: String,
        connId: String,
        epoch: Int,
        queue: DispatchQueue,
        onPhysicalClose: (() -> Void)? = nil
    ) {
        self.id = id
        self.fd = fd
        self.client = client
        self.connId = connId
        self.epoch = epoch
        self.queue = queue
        self.onPhysicalClose = onPhysicalClose
    }

    private func closeFDOnce() {
        guard !fdClosed else { return }
        fdClosed = true
        Darwin.close(fd)
        let physCb = onPhysicalClose
        onPhysicalClose = nil
        physCb?()
    }

    /// Safe two-stage preparation & activation (P0-01):
    /// 1) Set O_NONBLOCK and SO_NOSIGPIPE, abort immediately on any failure.
    /// 2) Create and register both DispatchSources + cancel handlers (remainingCancelHandlers = 2).
    /// 3) Only after FD & sources are ready, enqueue the initial control frame (e.g. lease_ack) and ingest leftover.
    /// 4) Activate read source only if session is still open.
    @discardableResult
    func prepareAndStart(
        initialAck: Data?,
        closeAfterAck: Bool = false,
        initialLeftover: Data,
        ttlSec: TimeInterval
    ) -> Bool {
        guard !closing && !started && !fdClosed else { return false }

        let origFlags = fcntl(fd, F_GETFL, 0)
        guard origFlags >= 0, fcntl(fd, F_SETFL, origFlags | O_NONBLOCK) == 0 else {
            onDisconnect?(self, "fcntl_nonblock_failed")
            closeNow()
            return false
        }
        var noSigPipe: Int32 = 1
        guard setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &noSigPipe, socklen_t(MemoryLayout<Int32>.size)) == 0 else {
            onDisconnect?(self, "setsockopt_failed")
            closeNow()
            return false
        }

        let rs = DispatchSource.makeReadSource(fileDescriptor: fd, queue: queue)
        let ws = DispatchSource.makeWriteSource(fileDescriptor: fd, queue: queue)
        self.readSource = rs
        self.writeSource = ws
        self.readSourceSuspended = true
        self.writeSourceSuspended = true
        self.remainingCancelHandlers = 2
        self.started = true

        let handleSourceCancelled: () -> Void = { [weak self] in
            guard let self = self else { return }
            self.remainingCancelHandlers -= 1
            if self.remainingCancelHandlers == 0 {
                self.closeFDOnce()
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

        if !closeAfterAck {
            resetTTL(ttlSec)
        }

        if let ack = initialAck {
            enqueueControl(ack, closeAfter: closeAfterAck)
            if closing {
                return false
            }
        }

        if !closing && !closeAfterDrain && !initialLeftover.isEmpty {
            ingestBytes(initialLeftover)
        }

        if !closing && !closeAfterDrain {
            if readSourceSuspended {
                rs.resume()
                readSourceSuspended = false
            }
        }
        if !closing {
            flushWrites()
        }
        return !closing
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
        guard !closing && started else { return }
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
        guard !closing && !closeAfterDrain && started else { return }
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
        guard !closing && !closeAfterDrain else { return }
        if !started {
            _ = prepareAndStart(initialAck: frame, closeAfterAck: true, initialLeftover: Data(), ttlSec: 0)
            return
        }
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
            closeFDOnce()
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
                if written < remaining {
                    partialWriteCount += 1
                }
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
                    writeWouldBlockCount += 1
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

private enum SimFieldCheckResult {
    case none
    case allowed
    case disabled
    case badField
}

private func inspectSimFields(_ json: [String: Any], allowSimRoute: Bool) -> SimFieldCheckResult {
    let simKeys = json.keys.filter { $0.hasPrefix("sim_") }
    if simKeys.isEmpty {
        return .none
    }
    if !allowSimRoute {
        return .disabled
    }
    for k in simKeys where !knownSimKeys.contains(k) {
        return .badField
    }
    return .allowed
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
    let holdbackMs: Int
    let dedupWindowOverrideSec: TimeInterval?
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
        holdbackMs: Int = defaultHoldbackMs,
        dedupWindowOverrideSec: TimeInterval? = nil,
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
        self.holdbackMs = max(0, holdbackMs)
        self.dedupWindowOverrideSec = dedupWindowOverrideSec
        self.requireHeadphones = requireHeadphones
        self.manifestPath = "\(baseDir)/cache/manifest.json"
        self.logPath = "\(baseDir)/logs/daemon.jsonl"
    }

    private let logQueue = DispatchQueue(label: "voice-notifyd.log", qos: .utility)
    private let controlQueue = DispatchQueue(label: "voice-notifyd.control", qos: .userInitiated)
    private let routeRefreshQueue = DispatchQueue(label: "voice-notifyd.route-refresh", qos: .utility)
    private let holdbackQueue = DispatchQueue(label: "voice-notifyd.holdback", qos: .userInitiated)
    private let frontmostTracker = FrontmostAppTracker()
    private let logLock = NSLock()
    private let cleanupLock = NSLock()
    private let isoFormatter = ISO8601DateFormatter()

    private struct PendingRouteReply {
        let sessionId: UInt64
        let client: String
        let reqId: String?
    }

    // Protected by `lock`:
    private var nextRouteSeq: UInt64 = 1
    private var nextPoolSeq: UInt64 = 1
    private var routeRefreshInFlight = false
    private var routeRefreshPending = false
    private var routeRefreshPendingReplies: [PendingRouteReply] = []
    private var routeRefreshExecCount: Int = 0
    private var testSlowRefreshHook: (() -> Void)? = nil
    private var cachedRoutePoolSnap: RouteAndPoolSnapshot = RouteAndPoolSnapshot(
        route: [
            "allowed": false,
            "reason": "initializing",
            "output": "",
            "transport": "unknown",
            "mic_busy": false,
            "mic_state": "unknown(-1)",
            "require_headphones": false,
            "route_seq": UInt64(0),
        ],
        routeSeq: 0,
        poolSeq: 0,
        clips: 0,
        pools: 0,
        ternReady: false,
        ternAvailable: []
    )

    // Protected by `cond` (single arbitration lock):
    private var nextLeaseSessionID: UInt64 = 1
    private var liveControlFDs: Int = 0
    private var activeLeases: [String: LeaseState] = [:]
    private var activeSessionsByClient: [String: LeaseSession] = [:]
    private var nextGlobalPaneGenID: Int = 1
    private var paneGenerations: [String: Int] = [:]
    private var hookBackedInstances: [HookInstanceKey: TimeInterval] = [:]
    private var crossSourceRecent: [CrossSourceKey: CrossSourceEntry] = [:]
    private var pendingCrossSourceCandidates: [CrossSourceKey: [PendingCrossSourceCandidate]] = [:]
    private var pendingHoldbacks: [UInt64: PendingHoldback] = [:]
    private var nextHoldbackID: UInt64 = 1
    private var nextMirrorEventSeq: UInt64 = 0
    private var lastDedupStamp: TimeInterval = 0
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
                let poolKey = "\(normalizeAgentName(v.agent, fallback: "claude")):\(normalizeEventName(v.event, fallback: "notification"))"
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

    private func resolveTernClipLocked(event: String) -> CacheEntry? {
        switch event {
        case "command_failed":
            return pickVariantLocked(poolKey: "tern:command_failed")
                ?? pickVariantLocked(poolKey: "tern:error")
        case "command_finished":
            return pickVariantLocked(poolKey: "tern:command_finished")
                ?? pickVariantLocked(poolKey: "tern:stop")
        case "error":
            return pickVariantLocked(poolKey: "tern:error")
        case "permission_prompt", "permission_request":
            return pickVariantLocked(poolKey: "tern:permission_prompt")
        case "needs_input":
            return pickVariantLocked(poolKey: "tern:needs_input")
                ?? pickVariantLocked(poolKey: "tern:permission_prompt")
        case "stop":
            return pickVariantLocked(poolKey: "tern:stop")
        default:
            return nil
        }
    }

    private func resolveTernFallbackClip(event: String) -> CacheEntry? {
        loadManifestIfNeeded(force: false)
        lock.lock()
        defer { lock.unlock() }
        return resolveTernClipLocked(event: event)
    }

    private func resolveExactClip(agent: String, event: String, allowTernNamespace: Bool) -> CacheEntry? {
        loadManifestIfNeeded(force: false)
        lock.lock()
        defer { lock.unlock() }
        if agent == "tern" {
            guard allowTernNamespace else { return nil }
            switch event {
            case "command_failed", "command_finished", "error", "needs_input", "permission_prompt", "stop":
                return pickVariantLocked(poolKey: "tern:\(event)")
            case "permission_request":
                return pickVariantLocked(poolKey: "tern:permission_prompt")
            default:
                return nil
            }
        }
        if let exact = pickVariantLocked(poolKey: "\(agent):\(event)") { return exact }
        if event == "permission_request", let p = pickVariantLocked(poolKey: "\(agent):permission_prompt") { return p }
        return nil
    }

    private func resolveClip(agent: String, event: String, allowTernFallback: Bool) -> CacheEntry? {
        loadManifestIfNeeded(force: false)
        lock.lock()
        defer { lock.unlock() }
        if agent == "tern" {
            guard allowTernFallback else { return nil }
            return resolveTernClipLocked(event: event)
        }
        if let exact = pickVariantLocked(poolKey: "\(agent):\(event)") { return exact }
        if event == "permission_request", let p = pickVariantLocked(poolKey: "\(agent):permission_prompt") { return p }
        if event == "needs_input" {
            if let ni = pickVariantLocked(poolKey: "\(agent):needs_input") { return ni }
            if let pp = pickVariantLocked(poolKey: "\(agent):permission_prompt") { return pp }
        }
        if event == "error", let er = pickVariantLocked(poolKey: "\(agent):error") { return er }
        if let fallback = pickVariantLocked(poolKey: "\(agent):notification") { return fallback }
        if let stopClip = pickVariantLocked(poolKey: "\(agent):stop") { return stopClip }
        if allowTernFallback {
            return resolveTernClipLocked(event: event)
        }
        return nil
    }

    private func requestRuntimeTTS(_ item: QueuedEvent) -> RuntimeClip? {
        if item.agent == "tern" && !item.ternGoverned {
            return nil
        }
        if hasDisallowedControlScalar(item.agent) || hasDisallowedControlScalar(item.event) {
            return nil
        }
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

    private func activeLeaseSnapshot() -> (active: Bool, connId: String?, sessionId: UInt64?) {
        cond.lock()
        let lease = activeLeases["tern"] ?? activeLeases.values.first
        let res = (lease != nil, lease?.connId, lease?.sessionId)
        cond.unlock()
        return res
    }

    private func currentLiveControlFDs() -> Int {
        cond.lock()
        let count = liveControlFDs
        cond.unlock()
        return count
    }

    private func allocateRouteSeq() -> UInt64 {
        lock.lock()
        let seq = nextRouteSeq
        nextRouteSeq += 1
        lock.unlock()
        return seq
    }

    private func allocatePoolSeq() -> UInt64 {
        lock.lock()
        let seq = nextPoolSeq
        nextPoolSeq += 1
        lock.unlock()
        return seq
    }

    private func effectiveDedupWindow(for event: String) -> TimeInterval {
        if let ov = dedupWindowOverrideSec, ov > 0 {
            return ov
        }
        return dedupWindow(for: event)
    }

    /// P1-R09: Daemon-global monotonic sequence number (O(1) memory, never evicted or reset).
    private func nextEventSeqLocked() -> UInt64 {
        nextMirrorEventSeq += 1
        return nextMirrorEventSeq
    }

    private func allocateEventSeq() -> UInt64 {
        cond.lock()
        let seq = nextEventSeqLocked()
        cond.unlock()
        return seq
    }

    private func routeSnapshotDict(_ v: RouteVerdict, routeSeq: UInt64) -> [String: Any] {
        return [
            "allowed": v.allowed,
            "reason": v.reason,
            "output": v.output.name,
            "transport": v.output.transport,
            "mic_busy": v.input.micState.isBusy,
            "mic_state": v.input.micState.label,
            "require_headphones": requireHeadphones,
            "route_seq": routeSeq,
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

    /// P1-R03: Monotonic snapshot publisher; rejects stale route samples (older `routeSeq`) so slow refreshes
    /// can never overwrite a fresher mid-playback route interruption.
    private func publishRouteAndPoolSnapshot(
        routeVerdict: RouteVerdict,
        routeSeq: UInt64,
        poolSnapshot: (clips: Int, pools: Int, ternReady: Bool, ternAvailable: [String])?,
        poolSeq: UInt64?
    ) -> RouteAndPoolSnapshot {
        lock.lock()
        let cur = cachedRoutePoolSnap
        let finalRoute: [String: Any]
        let finalRouteSeq: UInt64
        if routeSeq > cur.routeSeq {
            finalRoute = routeSnapshotDict(routeVerdict, routeSeq: routeSeq)
            finalRouteSeq = routeSeq
        } else {
            finalRoute = cur.route
            finalRouteSeq = cur.routeSeq
        }

        let finalClips: Int
        let finalPools: Int
        let finalTernReady: Bool
        let finalTernAvailable: [String]
        let finalPoolSeq: UInt64
        if let ms = poolSnapshot, let pSeq = poolSeq, pSeq > cur.poolSeq {
            finalClips = ms.clips
            finalPools = ms.pools
            finalTernReady = ms.ternReady
            finalTernAvailable = ms.ternAvailable
            finalPoolSeq = pSeq
        } else {
            finalClips = cur.clips
            finalPools = cur.pools
            finalTernReady = cur.ternReady
            finalTernAvailable = cur.ternAvailable
            finalPoolSeq = cur.poolSeq
        }

        let snap = RouteAndPoolSnapshot(
            route: finalRoute,
            routeSeq: finalRouteSeq,
            poolSeq: finalPoolSeq,
            clips: finalClips,
            pools: finalPools,
            ternReady: finalTernReady,
            ternAvailable: finalTernAvailable
        )
        cachedRoutePoolSnap = snap
        lock.unlock()
        return snap
    }

    /// Runs CoreAudio route inspection & manifest reload OFF `controlQueue` and publishes a monotonic cache snapshot.
    private func refreshRouteAndPoolSnapshotSync() -> (verdict: RouteVerdict, snap: RouteAndPoolSnapshot) {
        let rSeq = allocateRouteSeq()
        let v = checkRoute(requireHeadphones: requireHeadphones)
        lock.lock()
        let slowHook = testSlowRefreshHook
        lock.unlock()
        slowHook?()
        let pSeq = allocatePoolSeq()
        let ms = manifestStatusSnapshot()
        let snap = publishRouteAndPoolSnapshot(routeVerdict: v, routeSeq: rSeq, poolSnapshot: ms, poolSeq: pSeq)
        return (v, snap)
    }

    /// Fast lock-only read of the latest cached snapshot (zero CoreAudio or disk I/O; safe on `controlQueue`).
    private func readCachedRoutePoolSnapshot() -> RouteAndPoolSnapshot {
        lock.lock()
        let snap = cachedRoutePoolSnap
        lock.unlock()
        return snap
    }

    private func updateCachedRoute(_ v: RouteVerdict, routeSeq: UInt64? = nil) -> RouteAndPoolSnapshot {
        let rSeq = routeSeq ?? allocateRouteSeq()
        return publishRouteAndPoolSnapshot(routeVerdict: v, routeSeq: rSeq, poolSnapshot: nil, poolSeq: nil)
    }

    private func broadcastRouteStateToActiveLeases() {
        cond.lock()
        let hasAny = !activeLeases.isEmpty
        cond.unlock()
        guard hasAny else { return }

        controlQueue.async { [weak self] in
            guard let self = self else { return }
            let latest = self.readCachedRoutePoolSnapshot()
            let obj: [String: Any] = [
                "op": "route_state",
                "route": latest.route,
                "route_seq": latest.routeSeq,
                "tern_pools_ready": latest.ternReady,
                "tern_pools_available": latest.ternAvailable,
                "clips": latest.clips,
                "pools": latest.pools,
            ]
            guard let frame = encodeJSONLine(obj) else { return }
            self.cond.lock()
            let currentIds = Set(self.activeLeases.values.map { $0.sessionId })
            self.cond.unlock()
            for sid in currentIds {
                if let session = self.controlSessions[sid] {
                    session.enqueueControl(frame)
                }
            }
        }
    }

    /// P1-R02: Coalesced background route+manifest refresh. At most 1 refresh runs in-flight and at most 1 follow-up
    /// pass is pending regardless of heartbeat/ping_route burst rate.
    private func scheduleCoalescedRouteRefresh(reply: PendingRouteReply? = nil) {
        lock.lock()
        if let r = reply {
            if routeRefreshPendingReplies.count >= 64 {
                routeRefreshPendingReplies.removeFirst()
            }
            routeRefreshPendingReplies.append(r)
        }
        if routeRefreshInFlight {
            routeRefreshPending = true
            lock.unlock()
            return
        }
        routeRefreshInFlight = true
        routeRefreshPending = false
        let initialReplies = routeRefreshPendingReplies
        routeRefreshPendingReplies.removeAll(keepingCapacity: true)
        lock.unlock()

        routeRefreshQueue.async { [weak self] in
            self?.runCoalescedRouteRefreshLoop(initialReplies: initialReplies)
        }
    }

    private func runCoalescedRouteRefreshLoop(initialReplies: [PendingRouteReply]) {
        var replies = initialReplies
        while true {
            guard isRunning() else {
                lock.lock()
                routeRefreshInFlight = false
                routeRefreshPending = false
                routeRefreshPendingReplies.removeAll(keepingCapacity: false)
                lock.unlock()
                return
            }

            lock.lock()
            routeRefreshExecCount += 1
            lock.unlock()

            _ = refreshRouteAndPoolSnapshotSync()

            if !replies.isEmpty {
                let batch = replies
                controlQueue.async { [weak self] in
                    guard let self = self else { return }
                    let latest = self.readCachedRoutePoolSnapshot()
                    for r in batch {
                        self.cond.lock()
                        let stillActive = self.running && self.activeLeases[r.client]?.sessionId == r.sessionId
                        self.cond.unlock()
                        guard stillActive, let session = self.controlSessions[r.sessionId] else { continue }
                        var obj: [String: Any] = [
                            "op": "route_state",
                            "route": latest.route,
                            "route_seq": latest.routeSeq,
                            "tern_pools_ready": latest.ternReady,
                            "tern_pools_available": latest.ternAvailable,
                            "clips": latest.clips,
                            "pools": latest.pools,
                        ]
                        if let rid = r.reqId {
                            obj["req_id"] = rid
                        }
                        if let frame = encodeJSONLine(obj) {
                            session.enqueueControl(frame)
                        }
                    }
                }
            }

            lock.lock()
            if routeRefreshPending || !routeRefreshPendingReplies.isEmpty {
                routeRefreshPending = false
                replies = routeRefreshPendingReplies
                routeRefreshPendingReplies.removeAll(keepingCapacity: true)
                lock.unlock()
                continue
            }
            routeRefreshInFlight = false
            lock.unlock()
            return
        }
    }

    private func tryParseLeaseOpen(_ raw: String) -> LeaseOpenParseResult? {
        guard let data = raw.data(using: .utf8),
              let json = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              (json["op"] as? String) == "lease_open" else {
            return nil
        }
        switch inspectSimFields(json, allowSimRoute: allowSimRoute) {
        case .disabled:
            logAsync(["action": "sim_route_rejected", "op": "lease_open"])
            return .reject("{\"status\":\"sim_route_disabled\"}\n")
        case .badField:
            logAsync(["action": "bad_sim_field", "op": "lease_open"])
            return .reject("{\"status\":\"bad_sim_field\"}\n")
        case .none, .allowed:
            break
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

        let simFrontmost: SimFrontmostOverride = allowSimRoute ? parseSimFrontmost(json) : .none

        return .valid(LeaseOpenRequest(
            client: client,
            connId: connId,
            epoch: epoch,
            appBundleId: appBundleId,
            policy: policy,
            windowCount: windowCount,
            focusedPane: focusedPane,
            simFrontmost: simFrontmost
        ))
    }

    /// Exclusively takes ownership of `fd` if returning `true`.
    /// Atomically swaps `activeLeases[client]`, reserves `liveControlFDs`, and enqueues the async
    /// `controlQueue` initialization closure INSIDE `cond` (strict FIFO, never blocking under lock).
    private func acceptLease(fd: Int32, openReq: LeaseOpenRequest, leftover: Data) -> Bool {
        var cancelledHoldbacks: [PendingHoldback] = []
        let sessionId: UInt64
        let existing: LeaseSession?

        cond.lock()
        guard running else {
            cond.unlock()
            return false
        }
        existing = activeSessionsByClient[openReq.client]
        if existing == nil && activeLeases.count >= maxControlSessions {
            cond.unlock()
            return false
        }
        // P1-02: Enforce hard physical FD limit across all active & draining control sessions (including same-client rapid supersedure).
        if liveControlFDs >= maxControlSessions {
            cond.unlock()
            return false
        }
        liveControlFDs += 1

        sessionId = nextLeaseSessionID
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
            simFrontmost: openReq.simFrontmost,
            lastHeartbeatAt: now
        )
        let session = LeaseSession(
            id: sessionId,
            fd: fd,
            client: openReq.client,
            connId: openReq.connId,
            epoch: openReq.epoch,
            queue: controlQueue,
            onPhysicalClose: { [weak self] in
                guard let self = self else { return }
                self.cond.lock()
                let underflow = (self.liveControlFDs <= 0)
                if !underflow {
                    self.liveControlFDs -= 1
                }
                self.cond.unlock()
                if underflow {
                    self.logAsync(["event": "live_control_fds_underflow", "session_id": sessionId])
                }
            }
        )
        activeLeases[openReq.client] = leaseState
        activeSessionsByClient[openReq.client] = session
        if let old = existing {
            cancelledHoldbacks = extractHoldbacksLocked { $0.leaseSessionId == old.id }
            removePendingCandidatesLocked { $0.leaseSessionId == old.id }
        }

        // P1-01 & P1-R01: Enqueue async initialization inside `cond` (zero wait) so controlQueue order matches
        // ownership order. ALWAYS supersede & close `existing` even if `session` itself was superseded before running!
        controlQueue.async { [weak self] in
            guard let self = self else {
                existing?.closeNow()
                session.closeNow()
                return
            }

            let supersedeExisting: () -> Void = {
                guard let old = existing else { return }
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
                self?.logAsync([
                    "event": "control_session_closed",
                    "client": s.client,
                    "conn_id": s.connId,
                    "epoch": s.epoch,
                    "session_id": s.id,
                    "dropped_mirror_frames": s.droppedMirrorFrames,
                    "write_would_block_count": s.writeWouldBlockCount,
                    "partial_write_count": s.partialWriteCount,
                ])
            }

            // Re-verify ownership before preparing/sending lease_ack (handles rapid 3+ gen concurrent supersedure).
            self.cond.lock()
            let isStillCurrent = self.running && self.activeLeases[session.client]?.sessionId == session.id
            let daemonRunning = self.running
            self.cond.unlock()

            if !isStillCurrent {
                if daemonRunning {
                    supersedeExisting()
                    if let supData = encodeJSONLine(["op": "lease_superseded", "conn_id": session.connId]) {
                        _ = session.prepareAndStart(
                            initialAck: supData,
                            closeAfterAck: true,
                            initialLeftover: Data(),
                            ttlSec: self.leaseTTLSec
                        )
                    } else {
                        session.closeNow()
                    }
                } else {
                    existing?.closeNow()
                    session.closeNow()
                }
                return
            }

            // P1-03: Read immutable in-memory snapshot without blocking controlQueue on CoreAudio or disk I/O.
            let snap = self.readCachedRoutePoolSnapshot()
            let ackObj: [String: Any] = [
                "op": "lease_ack",
                "status": "ok",
                "protocol": bridgeProtocolVersion,
                "conn_id": session.connId,
                "epoch": session.epoch,
                "route": snap.route,
                "route_seq": snap.routeSeq,
                "tern_pools_ready": snap.ternReady,
                "tern_pools_available": snap.ternAvailable,
                "clips": snap.clips,
                "pools": snap.pools,
            ]
            let ackData = encodeJSONLine(ackObj)

            // P0-01: Prepare O_NONBLOCK + DispatchSources + cancel handlers BEFORE enqueuing lease_ack & consuming leftover.
            _ = session.prepareAndStart(
                initialAck: ackData,
                closeAfterAck: false,
                initialLeftover: leftover,
                ttlSec: self.leaseTTLSec
            )

            // Keep cached snapshot fresh asynchronously off controlQueue (coalesced).
            self.scheduleCoalescedRouteRefresh()

            // Best-effort non-blocking supersede notification & cancel/close of old session without blocking new lease_ack.
            supersedeExisting()
        }
        cond.unlock()

        for hb in cancelledHoldbacks {
            hb.timer.cancel()
        }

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
        return true
    }

    private func extractHoldbacksLocked(where predicate: (PendingHoldback) -> Bool) -> [PendingHoldback] {
        var removed: [PendingHoldback] = []
        for (id, hb) in pendingHoldbacks where predicate(hb) {
            removed.append(hb)
            pendingHoldbacks.removeValue(forKey: id)
        }
        return removed
    }

    private func revokeLeaseIfCurrent(session: LeaseSession, reason: String) {
        var cancelledHoldbacks: [PendingHoldback] = []
        cond.lock()
        let isCurrent = activeLeases[session.client]?.sessionId == session.id
        if isCurrent {
            activeLeases.removeValue(forKey: session.client)
            if activeSessionsByClient[session.client]?.id == session.id {
                activeSessionsByClient.removeValue(forKey: session.client)
            }
            cancelledHoldbacks = extractHoldbacksLocked { $0.leaseSessionId == session.id }
            removePendingCandidatesLocked { $0.leaseSessionId == session.id }
            if activeLeases.isEmpty {
                hookBackedInstances.removeAll()
                crossSourceRecent.removeAll()
                pendingCrossSourceCandidates.removeAll()
            }
        }
        cond.unlock()
        for hb in cancelledHoldbacks {
            hb.timer.cancel()
        }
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
        let cancelledHoldbacks = Array(pendingHoldbacks.values)
        pendingHoldbacks.removeAll()
        hookBackedInstances.removeAll()
        crossSourceRecent.removeAll()
        pendingCrossSourceCandidates.removeAll()
        cond.unlock()
        for hb in cancelledHoldbacks {
            hb.timer.cancel()
        }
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

        // P0-03: Uniform sim_* prefix gate before entering ANY business branch.
        switch inspectSimFields(json, allowSimRoute: allowSimRoute) {
        case .disabled:
            logAsync(["action": "sim_route_rejected", "op": "\(json["op"] ?? "")", "conn_id": session.connId])
            var errObj: [String: Any] = ["op": "error", "status": "sim_route_disabled", "reason": "sim_route_disabled"]
            if let eid = json["event_id"] as? String, !eid.isEmpty {
                errObj["event_id"] = eid
            }
            if let d = encodeJSONLine(errObj) {
                session.enqueueControl(d)
            }
            return
        case .badField:
            logAsync(["action": "bad_sim_field", "op": "\(json["op"] ?? "")", "conn_id": session.connId])
            var errObj: [String: Any] = ["op": "error", "status": "bad_sim_field", "reason": "bad_sim_field"]
            if let eid = json["event_id"] as? String, !eid.isEmpty {
                errObj["event_id"] = eid
            }
            if let d = encodeJSONLine(errObj) {
                session.enqueueControl(d)
            }
            return
        case .none, .allowed:
            break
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
            if allowSimRoute && json["sim_frontmost"] != nil {
                lease.simFrontmost = parseSimFrontmost(json)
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
            // P1-R02: Reply immediately with the current in-memory cached snapshot so slow disk/CoreAudio I/O
            // can never stall heartbeat_ack, then trigger a coalesced background refresh.
            let snap = readCachedRoutePoolSnapshot()
            let ackObj: [String: Any] = [
                "op": "heartbeat_ack",
                "status": "ok",
                "route": snap.route,
                "route_seq": snap.routeSeq,
                "tern_pools_ready": snap.ternReady,
                "tern_pools_available": snap.ternAvailable,
            ]
            if let ackFrame = encodeJSONLine(ackObj) {
                session.enqueueControl(ackFrame)
            }
            scheduleCoalescedRouteRefresh()

        case "ping_route":
            let reqId = (json["req_id"] as? String).flatMap { $0.isEmpty ? nil : $0 }
            // P1-R02 & P1-14: Coalesced async refresh off controlQueue; replies with route_state + req_id if still current.
            scheduleCoalescedRouteRefresh(reply: PendingRouteReply(sessionId: session.id, client: session.client, reqId: reqId))

        case "pane_lifecycle":
            handlePaneLifecycle(session: session, json: json)

        case "emit":
            let (status, eventId) = enqueueFromJSON(json, controlSession: session)
            if status == "bad_source" || status == "bad_sim_field" || status == "sim_route_disabled" {
                let errObj: [String: Any] = [
                    "op": "error",
                    "status": status,
                    "reason": status,
                    "event_id": eventId,
                ]
                if let d = encodeJSONLine(errObj) {
                    session.enqueueControl(d)
                }
            }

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
        ternGoverned: Bool,
        leaseClient: String?,
        leaseSessionId: UInt64?,
        leaseEpoch: Int?,
        eventId: String,
        eventSeq: UInt64,
        source: String,
        agent: String,
        event: String,
        ternPane: String?,
        verdict: String,
        reason: String,
        nativeObserved: Bool? = nil,
        nativeNotificationClass: String? = nil,
        commandName: String? = nil,
        tookMs: Int? = nil,
        exitStatus: Int? = nil,
        dedupTool: String? = nil
    ) {
        // P1-08: Only mirror Tern-governed events bound to a specific active lease; never leak external Hooks or raw text.
        guard ternGoverned,
              let targetClient = leaseClient,
              let targetSessionId = leaseSessionId,
              let targetEpoch = leaseEpoch else {
            return
        }
        let tsMs = Int64((Date().timeIntervalSince1970 * 1000.0).rounded())
        let obs = nativeObserved ?? (source == "tern_native")
        let notifClass = nativeNotificationClass ?? (obs ? defaultNativeNotificationClass(for: event) : "none")
        var obj: [String: Any] = [
            "op": "mirror_event",
            "event_id": eventId,
            "event_seq": eventSeq,
            "ts_ms": tsMs,
            "source": source,
            "agent": agent,
            "event": event,
            "native_observed": obs,
            "native_notification_class": notifClass,
            "verdict": verdict,
            "reason": reason,
        ]
        if let p = ternPane { obj["tern_pane"] = p }
        if let cn = commandName { obj["command_name"] = cn }
        if let tm = tookMs { obj["took_ms"] = tm }
        if let es = exitStatus { obj["exit_status"] = es }
        if let dt = dedupTool { obj["dedup_tool"] = dt }

        controlQueue.async { [weak self] in
            guard let self = self, let frame = encodeJSONLine(obj) else { return }
            self.cond.lock()
            let active = self.activeLeases[targetClient]
            let matched = (active?.sessionId == targetSessionId && active?.epoch == targetEpoch)
            self.cond.unlock()
            guard matched, let session = self.controlSessions[targetSessionId] else { return }
            session.enqueueMirror(frame)
        }
    }

    private enum PolicyDecision {
        case allow
        case suppress(verdict: String, reason: String)
    }

    private func evaluateSpeakPolicyLocked(
        lease: LeaseState?,
        source: String,
        event: String,
        ternPane: String?,
        frontmostBundleId: String?
    ) -> PolicyDecision {
        // tern_test always bypasses user Speak Policy (still obeys CoreAudio output, fail-closed mic, and F0 gates).
        if source == "tern_test" {
            return .allow
        }
        guard let lease = lease else {
            return .allow
        }
        let isTernGoverned = (ternPane != nil) || source == "tern_native" || source == "tern_command"
        guard isTernGoverned else {
            return .allow
        }

        let policy = lease.policy
        if policy.muted {
            return .suppress(verdict: "suppressed_muted", reason: "policy_muted")
        }

        switch policy.mode {
        case .always:
            return .allow

        case .unfocusedPane:
            guard isTernFrontmost(frontmostBundleId: frontmostBundleId, appBundleId: lease.appBundleId) else {
                return .allow
            }
            // Honest fail-open when multiple Tern windows are open (cannot verify which window has OS focus).
            guard lease.windowCount == 1 else {
                return .allow
            }
            guard let evPane = ternPane, let focused = lease.focusedPane, evPane == focused else {
                return .allow
            }
            if policy.highPriorityPassthrough && isHighPriorityEvent(event) {
                return .allow
            }
            return .suppress(verdict: "suppressed_focus", reason: "unfocused_pane_focused")

        case .backgroundOnly:
            guard isTernFrontmost(frontmostBundleId: frontmostBundleId, appBundleId: lease.appBundleId) else {
                return .allow
            }
            if policy.highPriorityPassthrough && isHighPriorityEvent(event) {
                return .allow
            }
            return .suppress(verdict: "suppressed_focus", reason: "background_only_frontmost")
        }
    }

    private func pruneHookBackedLocked(now: TimeInterval) {
        guard hookBackedInstances.count >= maxHookBackedInstances else { return }
        let cutoff = now - hookBackedTTLSec
        hookBackedInstances = hookBackedInstances.filter { $0.value >= cutoff }
        if hookBackedInstances.count >= maxHookBackedInstances {
            let overflow = hookBackedInstances.count - maxHookBackedInstances + 1
            for (k, _) in hookBackedInstances.sorted(by: { $0.value < $1.value }).prefix(overflow) {
                hookBackedInstances.removeValue(forKey: k)
            }
        }
    }

    private func pruneCrossSourceRecentLocked(now: TimeInterval) {
        guard crossSourceRecent.count >= maxCrossSourceRecent else { return }
        let cutoff = now - crossSourceDedupWindowSec
        crossSourceRecent = crossSourceRecent.filter { $0.value.recordedAt >= cutoff }
        if crossSourceRecent.count >= maxCrossSourceRecent {
            let overflow = crossSourceRecent.count - maxCrossSourceRecent + 1
            for (k, _) in crossSourceRecent.sorted(by: { $0.value.recordedAt < $1.value.recordedAt }).prefix(overflow) {
                crossSourceRecent.removeValue(forKey: k)
            }
        }
    }

    private func currentPaneGenerationLocked(for pane: String) -> Int {
        if let g = paneGenerations[pane] {
            return g
        }
        let g = nextGlobalPaneGenID
        nextGlobalPaneGenID += 1
        paneGenerations[pane] = g
        prunePaneGenerationsLocked(protecting: pane)
        return g
    }

    private func prunePaneGenerationsLocked(protecting: String? = nil) {
        guard paneGenerations.count > maxTrackedPanes else { return }
        var activePanes = Set<String>()
        if let p = protecting { activePanes.insert(p) }
        for k in hookBackedInstances.keys { activePanes.insert(k.ternPane) }
        for hb in pendingHoldbacks.values { activePanes.insert(hb.ternPane) }
        for k in crossSourceRecent.keys { activePanes.insert(k.ternPane) }
        for (p, _) in paneGenerations where !activePanes.contains(p) {
            paneGenerations.removeValue(forKey: p)
            if paneGenerations.count <= maxTrackedPanes { break }
        }
    }

    private func totalPendingCandidatesLocked() -> Int {
        var total = 0
        for list in pendingCrossSourceCandidates.values {
            total += list.count
        }
        return total
    }

    private func removePendingCandidatesLocked(where predicate: (PendingCrossSourceCandidate) -> Bool) {
        for k in Array(pendingCrossSourceCandidates.keys) {
            guard var list = pendingCrossSourceCandidates[k] else { continue }
            list.removeAll(where: predicate)
            if list.isEmpty {
                pendingCrossSourceCandidates.removeValue(forKey: k)
            } else {
                pendingCrossSourceCandidates[k] = list
            }
        }
    }

    private func removePendingCandidatesLocked(for key: CrossSourceKey, blockingEventId: String) {
        guard var list = pendingCrossSourceCandidates[key] else { return }
        list.removeAll { $0.blockingEventId == blockingEventId }
        if list.isEmpty {
            pendingCrossSourceCandidates.removeValue(forKey: key)
        } else {
            pendingCrossSourceCandidates[key] = list
        }
    }

    private func prunePendingCandidatesLocked(now: TimeInterval) {
        let cutoff = now - ttlSec
        for k in Array(pendingCrossSourceCandidates.keys) {
            guard let list = pendingCrossSourceCandidates[k] else { continue }
            let kept = list.filter { $0.enqueuedAt >= cutoff }
            if kept.isEmpty {
                pendingCrossSourceCandidates.removeValue(forKey: k)
            } else if kept.count != list.count {
                pendingCrossSourceCandidates[k] = kept
            }
        }
        while totalPendingCandidatesLocked() >= maxPendingCrossSourceCandidates {
            var oldestKey: CrossSourceKey? = nil
            var oldestIdx = 0
            var oldestTime = TimeInterval.greatestFiniteMagnitude
            for (k, list) in pendingCrossSourceCandidates {
                for (i, c) in list.enumerated() {
                    if c.enqueuedAt < oldestTime {
                        oldestTime = c.enqueuedAt
                        oldestKey = k
                        oldestIdx = i
                    }
                }
            }
            guard let ok = oldestKey, var list = pendingCrossSourceCandidates[ok] else { break }
            list.remove(at: oldestIdx)
            if list.isEmpty {
                pendingCrossSourceCandidates.removeValue(forKey: ok)
            } else {
                pendingCrossSourceCandidates[ok] = list
            }
        }
    }

    private func insertPendingCandidateLocked(_ candidate: PendingCrossSourceCandidate, now: TimeInterval) {
        prunePendingCandidatesLocked(now: now)
        var list = pendingCrossSourceCandidates[candidate.crossSourceKey] ?? []
        if let existingIdx = list.firstIndex(where: { $0.dedupKey == candidate.dedupKey }) {
            list.remove(at: existingIdx)
        } else if list.count >= maxPendingCandidatesPerKey {
            list.removeFirst()
        }
        list.append(candidate)
        pendingCrossSourceCandidates[candidate.crossSourceKey] = list
    }

    private func computeLayer3DedupKeys(
        source: String,
        eventId: String,
        agent: String,
        session: String,
        event: String,
        project: String?,
        dedupTool: String?,
        text: String?,
        isQuestion: Bool,
        executionGeneration: Int? = nil
    ) -> (dedupKey: String, genericKey: String?, lookupKey: String) {
        if source == "tern_test" {
            let k = "tern_test|\(eventId)"
            return (k, nil, k)
        }
        // P1-04: Scope tern_native Layer 3 identity to the daemon-authoritative execution generation
        // so consecutive hookless native Agent instances in the same pane (fixed session="tern:<pane>")
        // are not falsely dropped within the 10 s dedup window after pane_lifecycle(agent_exited).
        let effectiveSession: String
        if source == "tern_native", let gen = executionGeneration {
            effectiveSession = "\(session)#gen:\(gen)"
        } else {
            effectiveSession = session
        }
        let dedupKey = "\(agent)|\(effectiveSession)|\(event)|\(project ?? "")|\(dedupTool ?? "")|\(text ?? "")"
        let isPermission = event == "permission_prompt" || event == "permission_request"
        let genericKey = (isPermission && (text ?? "").isEmpty) || isQuestion ? "\(agent)|\(effectiveSession)|permission" : nil
        let lookupKey = isPermission && (dedupTool ?? "").isEmpty ? (genericKey ?? dedupKey) : dedupKey
        return (dedupKey, genericKey, lookupKey)
    }

    private func handlePaneLifecycle(session: LeaseSession, json: [String: Any]) {
        let pane = normalizeTernPane(json["tern_pane"])
        let kind = (json["kind"] as? String) ?? ""

        var cancelledHoldbacks: [(hb: PendingHoldback, eventSeq: UInt64)] = []
        var newGen: Int? = nil

        if let p = pane, validPaneLifecycleKinds.contains(kind) {
            cond.lock()
            if activeLeases[session.client]?.sessionId == session.id {
                // P0-02 + P2-04: Daemon allocates a globally monotonic pane execution_generation so even after
                // >maxTrackedPanes eviction, a pane can never fall back to 0 or collide with a prior generation.
                let nextGen = nextGlobalPaneGenID
                nextGlobalPaneGenID += 1
                paneGenerations[p] = nextGen
                newGen = nextGen

                for k in Array(hookBackedInstances.keys) where k.ternPane == p && k.generation < nextGen {
                    hookBackedInstances.removeValue(forKey: k)
                }
                for k in Array(crossSourceRecent.keys) where k.ternPane == p && k.generation < nextGen {
                    crossSourceRecent.removeValue(forKey: k)
                }
                for k in Array(pendingCrossSourceCandidates.keys) where k.ternPane == p && k.generation < nextGen {
                    pendingCrossSourceCandidates.removeValue(forKey: k)
                }
                let removedHBs = extractHoldbacksLocked { $0.ternPane == p && $0.generation < nextGen }
                for hb in removedHBs {
                    cancelledHoldbacks.append((hb, nextEventSeqLocked()))
                }
                prunePaneGenerationsLocked(protecting: p)
            }
            cond.unlock()
        }

        for entry in cancelledHoldbacks {
            let hb = entry.hb
            hb.timer.cancel()
            logAsync([
                "action": "holdback_cancelled_lifecycle",
                "event_id": hb.eventId,
                "agent": hb.agent,
                "ev": hb.event,
                "tern_pane": hb.ternPane,
                "kind": kind,
            ])
            broadcastMirrorEvent(
                ternGoverned: true,
                leaseClient: hb.leaseClient,
                leaseSessionId: hb.leaseSessionId,
                leaseEpoch: hb.leaseEpoch,
                eventId: hb.eventId,
                eventSeq: entry.eventSeq,
                source: hb.source,
                agent: hb.agent,
                event: hb.event,
                ternPane: hb.ternPane,
                verdict: "suppressed_dual_source",
                reason: "pane_lifecycle:\(kind)",
                nativeObserved: hb.nativeObserved,
                nativeNotificationClass: hb.nativeNotificationClass,
                commandName: hb.commandName,
                tookMs: hb.tookMs,
                exitStatus: hb.exitStatus,
                dedupTool: hb.dedupTool
            )
        }

        var logObj: [String: Any] = [
            "event": "pane_lifecycle",
            "client": session.client,
            "conn_id": session.connId,
            "kind": kind,
        ]
        if let p = pane { logObj["tern_pane"] = p }
        if let g = newGen { logObj["execution_generation"] = g }
        logAsync(logObj)
    }

    private enum EnqueueCommitOutcome {
        case enqueued(item: QueuedEvent, eventSeq: UInt64, evicted: QueuedEvent?, evictedSeq: UInt64?)
        case dedupDropped(eventSeq: UInt64)
        case overflowDropped(prio: Int, eventSeq: UInt64)
    }

    /// Must be called while holding `cond`. Performs Layer 3 same-source dedup, priority queue
    /// admission/eviction (rolling back both `recentKeys` and `crossSourceRecent` on eviction),
    /// allocates monotonic `event_seq` under `cond` BEFORE waking `workerLoop`, and atomically
    /// commits `recentKeys` + optional `crossSourceRecent`.
    private func commitQueueAndDedupLocked(
        eventId: String,
        source: String,
        agent: String,
        event: String,
        session: String,
        ternPane: String?,
        ternGoverned: Bool,
        leaseClient: String?,
        leaseSessionId: UInt64?,
        leaseEpoch: Int?,
        crossSourceKey: CrossSourceKey?,
        nativeObserved: Bool,
        nativeNotificationClass: String,
        commandName: String?,
        tookMs: Int?,
        exitStatus: Int?,
        project: String?,
        tool: String?,
        dedupTool: String?,
        text: String?,
        isQuestion: Bool,
        simulatedRoute: String?,
        simulatedRoutePost: String?,
        dryRun: Bool,
        now: TimeInterval,
        enqueuedAt: TimeInterval? = nil
    ) -> EnqueueCommitOutcome {
        let itemEnqueuedAt = enqueuedAt ?? now
        let prio = eventPriority(event)
        let nativeGen: Int? = (source == "tern_native") ? (crossSourceKey?.generation ?? ternPane.map { currentPaneGenerationLocked(for: $0) }) : nil
        let (dedupKey, genericKey, lookupKey) = computeLayer3DedupKeys(
            source: source,
            eventId: eventId,
            agent: agent,
            session: session,
            event: event,
            project: project,
            dedupTool: dedupTool,
            text: text,
            isQuestion: isQuestion,
            executionGeneration: nativeGen
        )
        let window = effectiveDedupWindow(for: event)

        if source != "tern_test", let last = recentKeys[lookupKey], now - last < window {
            return .dedupDropped(eventSeq: nextEventSeqLocked())
        }

        // P1-R05: Separate Layer 3 dedup arbitration timestamp (replay/commit time) from
        // original event arrival timestamp `itemEnqueuedAt` (used strictly for 60s TTL & FIFO).
        let dedupStamp: TimeInterval = (source != "tern_test") ? max(now, lastDedupStamp.nextUp) : now

        let item = QueuedEvent(
            eventId: eventId,
            source: source,
            agent: agent,
            event: event,
            session: session,
            ternPane: ternPane,
            ternGoverned: ternGoverned,
            leaseClient: leaseClient,
            leaseSessionId: leaseSessionId,
            leaseEpoch: leaseEpoch,
            crossSourceKey: crossSourceKey,
            nativeObserved: nativeObserved,
            nativeNotificationClass: nativeNotificationClass,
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
            enqueuedAt: itemEnqueuedAt,
            dedupStamp: dedupStamp,
            simulatedRoute: simulatedRoute,
            simulatedRoutePost: simulatedRoutePost,
            dryRun: dryRun
        )

        var evictedVictim: QueuedEvent? = nil
        var evictedSeq: UInt64? = nil
        if queue.count >= maxQueueSize {
            if let victimIdx = queue.enumerated().min(by: {
                if $0.element.priority != $1.element.priority { return $0.element.priority < $1.element.priority }
                return $0.element.enqueuedAt < $1.element.enqueuedAt
            })?.offset {
                let victim = queue[victimIdx]
                if item.priority >= victim.priority {
                    queue.remove(at: victimIdx)
                    for key in [victim.dedupKey, victim.genericDedupKey].compactMap({ $0 }) where recentKeys[key] == victim.dedupStamp {
                        recentKeys.removeValue(forKey: key)
                    }
                    if let vcs = victim.crossSourceKey {
                        if crossSourceRecent[vcs]?.eventId == victim.eventId {
                            crossSourceRecent.removeValue(forKey: vcs)
                        }
                        removePendingCandidatesLocked(for: vcs, blockingEventId: victim.eventId)
                    }
                    evictedVictim = victim
                    evictedSeq = nextEventSeqLocked()
                    queue.append(item)
                } else {
                    return .overflowDropped(prio: item.priority, eventSeq: nextEventSeqLocked())
                }
            }
        } else {
            queue.append(item)
        }

        if source != "tern_test" {
            lastDedupStamp = dedupStamp
            pruneRecentKeysLocked(now: now)
            recentKeys[dedupKey] = max(recentKeys[dedupKey] ?? 0, dedupStamp)
            if let genericKey = genericKey {
                recentKeys[genericKey] = max(recentKeys[genericKey] ?? 0, dedupStamp)
            }
        }
        if let csKey = crossSourceKey {
            pruneCrossSourceRecentLocked(now: now)
            crossSourceRecent[csKey] = CrossSourceEntry(
                eventId: item.eventId,
                source: item.source,
                recordedAt: now,
                confirmed: false
            )
        }
        let enqueuedSeq = nextEventSeqLocked()
        cond.signal()
        return .enqueued(item: item, eventSeq: enqueuedSeq, evicted: evictedVictim, evictedSeq: evictedSeq)
    }

    private func emitCommitOutcome(
        _ outcome: EnqueueCommitOutcome,
        ternGoverned: Bool,
        leaseClient: String?,
        leaseSessionId: UInt64?,
        leaseEpoch: Int?,
        eventId: String,
        source: String,
        agent: String,
        event: String,
        session: String,
        ternPane: String?,
        nativeObserved: Bool,
        nativeNotificationClass: String,
        commandName: String?,
        tookMs: Int?,
        exitStatus: Int?,
        dedupTool: String?
    ) -> String {
        switch outcome {
        case .dedupDropped(let eventSeq):
            logAsync(["action": "dedup_dropped", "event_id": eventId, "agent": agent, "ev": event, "session": session])
            broadcastMirrorEvent(
                ternGoverned: ternGoverned,
                leaseClient: leaseClient,
                leaseSessionId: leaseSessionId,
                leaseEpoch: leaseEpoch,
                eventId: eventId,
                eventSeq: eventSeq,
                source: source,
                agent: agent,
                event: event,
                ternPane: ternPane,
                verdict: "dedup_dropped",
                reason: "dedup_window",
                nativeObserved: nativeObserved,
                nativeNotificationClass: nativeNotificationClass,
                commandName: commandName,
                tookMs: tookMs,
                exitStatus: exitStatus,
                dedupTool: dedupTool
            )
            return "dedup_dropped"

        case .overflowDropped(let prio, let eventSeq):
            logAsync([
                "action": "overflow_dropped",
                "event_id": eventId,
                "agent": agent,
                "ev": event,
                "session": session,
                "prio": prio,
            ])
            broadcastMirrorEvent(
                ternGoverned: ternGoverned,
                leaseClient: leaseClient,
                leaseSessionId: leaseSessionId,
                leaseEpoch: leaseEpoch,
                eventId: eventId,
                eventSeq: eventSeq,
                source: source,
                agent: agent,
                event: event,
                ternPane: ternPane,
                verdict: "overflow_dropped",
                reason: "queue_full_low_priority",
                nativeObserved: nativeObserved,
                nativeNotificationClass: nativeNotificationClass,
                commandName: commandName,
                tookMs: tookMs,
                exitStatus: exitStatus,
                dedupTool: dedupTool
            )
            return "overflow_dropped"

        case .enqueued(let item, let eventSeq, let evictedVictim, let evictedSeq):
            if let victim = evictedVictim {
                logAsync([
                    "action": "overflow_dropped",
                    "event_id": victim.eventId,
                    "agent": victim.agent,
                    "ev": victim.event,
                    "session": victim.session,
                    "prio": victim.priority,
                ])
                emitMirrorForItem(victim, verdict: "overflow_dropped", reason: "queue_evicted", eventSeq: evictedSeq)
            }
            var enqLog: [String: Any] = [
                "action": "enqueued",
                "event_id": item.eventId,
                "agent": item.agent,
                "ev": item.event,
                "session": item.session,
                "source": item.source,
                "effective_dry_run": item.dryRun,
                "tern_governed": item.ternGoverned,
            ]
            if let pane = item.ternPane {
                enqLog["tern_pane"] = pane
            }
            if let lsid = item.leaseSessionId {
                enqLog["lease_session_id"] = lsid
            }
            logAsync(enqLog)
            emitMirrorForItem(item, verdict: "enqueued", reason: "enqueued", eventSeq: eventSeq)
            return "enqueued"
        }
    }

    private func fireHoldback(holdbackId: UInt64) {
        // Read live frontmost BEFORE acquiring cond to avoid lock nesting or AppKit access under cond.
        let liveFrontmost = frontmostTracker.currentBundleId()
        let now = monotonicNow()

        var pending: PendingHoldback? = nil
        var suppressed: (verdict: String, reason: String, eventSeq: UInt64)? = nil
        var commitOutcome: EnqueueCommitOutcome? = nil

        cond.lock()
        guard let hb = pendingHoldbacks.removeValue(forKey: holdbackId) else {
            cond.unlock()
            return
        }
        pending = hb

        guard running,
              let lease = activeLeases[hb.leaseClient],
              lease.sessionId == hb.leaseSessionId,
              lease.epoch == hb.leaseEpoch else {
            cond.unlock()
            return
        }

        let curGen = currentPaneGenerationLocked(for: hb.ternPane)
        if curGen != hb.generation {
            suppressed = ("suppressed_dual_source", "instance_switched", nextEventSeqLocked())
        } else {
            if hb.semanticClass != "error" {
                let hk = HookInstanceKey(ternPane: hb.ternPane, generation: curGen, agent: hb.agent, semanticClass: hb.semanticClass)
                if let ts = hookBackedInstances[hk], now - ts < hookBackedTTLSec {
                    suppressed = ("suppressed_dual_source", "hook_backed_instance", nextEventSeqLocked())
                }
            }
            let csKey = CrossSourceKey(ternPane: hb.ternPane, generation: curGen, semanticClass: hb.semanticClass)
            if suppressed == nil,
               let existing = crossSourceRecent[csKey],
               existing.source != hb.source,
               now - existing.recordedAt < crossSourceDedupWindowSec {
                suppressed = ("suppressed_dual_source", "cross_source_dedup", nextEventSeqLocked())
            }
            if suppressed == nil {
                let effectiveFrontmost: String?
                let usedLeaseSim: Bool
                switch hb.simFrontmost {
                case .set(let v):
                    effectiveFrontmost = v
                    usedLeaseSim = false
                case .none:
                    if case .set(let v) = lease.simFrontmost {
                        effectiveFrontmost = v
                        usedLeaseSim = true
                    } else {
                        effectiveFrontmost = liveFrontmost
                        usedLeaseSim = false
                    }
                }
                let polDecision = evaluateSpeakPolicyLocked(
                    lease: lease,
                    source: hb.source,
                    event: hb.event,
                    ternPane: hb.ternPane,
                    frontmostBundleId: effectiveFrontmost
                )
                switch polDecision {
                case .suppress(let v, let r):
                    suppressed = (v, r, nextEventSeqLocked())
                case .allow:
                    commitOutcome = commitQueueAndDedupLocked(
                        eventId: hb.eventId,
                        source: hb.source,
                        agent: hb.agent,
                        event: hb.event,
                        session: hb.session,
                        ternPane: hb.ternPane,
                        ternGoverned: true,
                        leaseClient: lease.client,
                        leaseSessionId: lease.sessionId,
                        leaseEpoch: lease.epoch,
                        crossSourceKey: csKey,
                        nativeObserved: hb.nativeObserved,
                        nativeNotificationClass: hb.nativeNotificationClass,
                        commandName: hb.commandName,
                        tookMs: hb.tookMs,
                        exitStatus: hb.exitStatus,
                        project: hb.project,
                        tool: hb.tool,
                        dedupTool: hb.dedupTool,
                        text: hb.text,
                        isQuestion: hb.isQuestion,
                        simulatedRoute: hb.simulatedRoute,
                        simulatedRoutePost: hb.simulatedRoutePost,
                        dryRun: hb.dryRun || usedLeaseSim,
                        now: now
                    )
                }
            }
        }
        cond.unlock()

        guard let hb = pending else { return }

        if let sup = suppressed {
            logAsync([
                "action": sup.verdict,
                "event_id": hb.eventId,
                "agent": hb.agent,
                "ev": hb.event,
                "session": hb.session,
                "source": hb.source,
                "tern_pane": hb.ternPane,
                "reason": sup.reason,
            ])
            broadcastMirrorEvent(
                ternGoverned: true,
                leaseClient: hb.leaseClient,
                leaseSessionId: hb.leaseSessionId,
                leaseEpoch: hb.leaseEpoch,
                eventId: hb.eventId,
                eventSeq: sup.eventSeq,
                source: hb.source,
                agent: hb.agent,
                event: hb.event,
                ternPane: hb.ternPane,
                verdict: sup.verdict,
                reason: sup.reason,
                nativeObserved: hb.nativeObserved,
                nativeNotificationClass: hb.nativeNotificationClass,
                commandName: hb.commandName,
                tookMs: hb.tookMs,
                exitStatus: hb.exitStatus,
                dedupTool: hb.dedupTool
            )
            return
        }

        if let outcome = commitOutcome {
            _ = emitCommitOutcome(
                outcome,
                ternGoverned: true,
                leaseClient: hb.leaseClient,
                leaseSessionId: hb.leaseSessionId,
                leaseEpoch: hb.leaseEpoch,
                eventId: hb.eventId,
                source: hb.source,
                agent: hb.agent,
                event: hb.event,
                session: hb.session,
                ternPane: hb.ternPane,
                nativeObserved: hb.nativeObserved,
                nativeNotificationClass: hb.nativeNotificationClass,
                commandName: hb.commandName,
                tookMs: hb.tookMs,
                exitStatus: hb.exitStatus,
                dedupTool: hb.dedupTool
            )
        }
    }

    private func enqueueFromJSON(
        _ json: [String: Any],
        controlSession: LeaseSession? = nil
    ) -> (status: String, eventId: String) {
        let eventId = (json["event_id"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? UUID().uuidString

        // P0-04: Short connections are unconditionally fixed to "hook"; only active control sessions may specify Tern sources.
        let source: String
        if controlSession == nil {
            source = "hook"
        } else if let rawSrc = json["source"] {
            guard let s = rawSrc as? String, validControlEmitSources.contains(s) else {
                logAsync(["action": "bad_source", "event_id": eventId, "raw_source": "\(rawSrc)"])
                return ("bad_source", eventId)
            }
            source = s
        } else {
            source = "tern_native"
        }

        let defaultAgent = (source == "tern_command" || source == "tern_test") ? "tern" : "claude"
        let agent = normalizeAgentName(json["agent"] as? String, fallback: defaultAgent)
        let event = normalizeEventName(json["event"] as? String, fallback: "notification")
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
        let dedupTool = (json["dedup_tool"] as? String).flatMap { $0.isEmpty ? nil : $0 }
            ?? tool.flatMap { $0.isEmpty ? nil : $0 }
        let isQuestion = event == "needs_input" && ((json["question"] as? Bool) ?? false)

        // P0-03: Uniform sim_* check (key-presence based; test mode forces effectiveDryRun = true).
        let simCheck = inspectSimFields(json, allowSimRoute: allowSimRoute)
        switch simCheck {
        case .disabled:
            logAsync(["action": "sim_route_rejected", "event_id": eventId, "agent": agent, "ev": event, "session": session])
            return ("sim_route_disabled", eventId)
        case .badField:
            logAsync(["action": "bad_sim_field", "event_id": eventId, "agent": agent, "ev": event, "session": session])
            return ("bad_sim_field", eventId)
        case .none, .allowed:
            break
        }
        let hasSim = (simCheck == .allowed)
        let eventSimFrontmost: SimFrontmostOverride = allowSimRoute ? parseSimFrontmost(json) : .none
        let effectiveDryRun = dryRunAll || requestedDryRun || hasSim

        // Read live macOS frontmost bundle ID BEFORE acquiring cond (no AppKit / lock nesting under cond).
        let liveFrontmost = frontmostTracker.currentBundleId()
        let now = monotonicNow()
        let semClass = semanticClass(for: event)

        let explicitNativeObs = exactBool(json["native_observed"])
        var nativeObserved = explicitNativeObs ?? (source == "tern_native")
        var nativeNotifClass = nativeObserved ? defaultNativeNotificationClass(for: event) : "none"

        var cancelledHoldbacks: [(hb: PendingHoldback, eventSeq: UInt64)] = []
        var scheduledTimer: DispatchSourceTimer? = nil
        var suppressedResult: (verdict: String, reason: String, eventSeq: UInt64)? = nil
        var commitOutcome: EnqueueCommitOutcome? = nil
        var finalTernGoverned = false
        var finalLeaseClient: String? = nil
        var finalLeaseSessionId: UInt64? = nil
        var finalLeaseEpoch: Int? = nil

        cond.lock()
        let lease: LeaseState?
        if let cs = controlSession {
            if let l = activeLeases[cs.client], l.sessionId == cs.id {
                lease = l
            } else {
                cond.unlock()
                return ("stale_lease", eventId)
            }
        } else {
            lease = activeLeases["tern"]
        }

        let isTernGovernedHook = (source == "hook" && lease != nil && ternPane != nil)
        let isTernNative = (source == "tern_native" && lease != nil)
        finalTernGoverned = (lease != nil)
            && (ternPane != nil || source == "tern_native" || source == "tern_command" || source == "tern_test")
        if finalTernGoverned, let activeLease = lease {
            finalLeaseClient = activeLease.client
            finalLeaseSessionId = activeLease.sessionId
            finalLeaseEpoch = activeLease.epoch
        }

        if isTernNative, let pane = ternPane, let activeLease = lease {
            // P0-02 + P2-04: Always use daemon's authoritative monotonic pane generation.
            let effGen = currentPaneGenerationLocked(for: pane)

            // 1. Hook-Backed Pane check (error is exempt and still goes through 400 ms Holdback)
            if semClass != "error" {
                let hk = HookInstanceKey(ternPane: pane, generation: effGen, agent: agent, semanticClass: semClass)
                if let ts = hookBackedInstances[hk], now - ts < hookBackedTTLSec {
                    suppressedResult = ("suppressed_dual_source", "hook_backed_instance", nextEventSeqLocked())
                }
            }

            // 2. Cross-source 3 s dedup strictly against distinct sources (i.e. "hook")
            let csKey = CrossSourceKey(ternPane: pane, generation: effGen, semanticClass: semClass)
            if suppressedResult == nil,
               let existing = crossSourceRecent[csKey],
               existing.source != source,
               now - existing.recordedAt < crossSourceDedupWindowSec {
                suppressedResult = ("suppressed_dual_source", "cross_source_dedup", nextEventSeqLocked())
            }

            // 3. Schedule Dual-Source Holdback (default 400 ms)
            if suppressedResult == nil {
                if pendingHoldbacks.count >= maxPendingHoldbacks {
                    if let oldest = pendingHoldbacks.values.min(by: { $0.createdAt < $1.createdAt }) {
                        pendingHoldbacks.removeValue(forKey: oldest.holdbackId)
                        cancelledHoldbacks.append((oldest, nextEventSeqLocked()))
                    }
                }
                let hbId = nextHoldbackID
                nextHoldbackID += 1
                let timer = DispatchSource.makeTimerSource(queue: holdbackQueue)
                timer.schedule(deadline: .now() + .milliseconds(holdbackMs), leeway: .milliseconds(1))
                timer.setEventHandler { [weak self] in
                    self?.fireHoldback(holdbackId: hbId)
                }
                let usedLeaseSim = (eventSimFrontmost == .none && activeLease.simFrontmost != .none)
                let pending = PendingHoldback(
                    holdbackId: hbId,
                    leaseSessionId: activeLease.sessionId,
                    leaseClient: activeLease.client,
                    leaseEpoch: activeLease.epoch,
                    ternPane: pane,
                    generation: effGen,
                    semanticClass: semClass,
                    eventId: eventId,
                    source: source,
                    agent: agent,
                    event: event,
                    session: session,
                    commandName: commandName,
                    tookMs: tookMs,
                    exitStatus: exitStatus,
                    project: project,
                    tool: tool,
                    dedupTool: dedupTool,
                    text: text,
                    isQuestion: isQuestion,
                    simulatedRoute: simRoute,
                    simulatedRoutePost: simRoutePost,
                    simFrontmost: eventSimFrontmost,
                    dryRun: effectiveDryRun || usedLeaseSim,
                    nativeObserved: nativeObserved,
                    nativeNotificationClass: nativeNotifClass,
                    createdAt: now,
                    timer: timer
                )
                pendingHoldbacks[hbId] = pending
                scheduledTimer = timer
            }
            cond.unlock()
        } else {
            // Hook (legacy or Tern-governed), tern_command, tern_test, or pane-less tern_native
            var csKeyForCommit: CrossSourceKey? = nil

            let effectiveFrontmost: String?
            let usedLeaseSim: Bool
            switch eventSimFrontmost {
            case .set(let v):
                effectiveFrontmost = v
                usedLeaseSim = false
            case .none:
                if let l = lease, case .set(let v) = l.simFrontmost {
                    effectiveFrontmost = v
                    usedLeaseSim = true
                } else {
                    effectiveFrontmost = liveFrontmost
                    usedLeaseSim = false
                }
            }

            if isTernGovernedHook, let pane = ternPane {
                let curGen = currentPaneGenerationLocked(for: pane)
                let hk = HookInstanceKey(ternPane: pane, generation: curGen, agent: agent, semanticClass: semClass)
                pruneHookBackedLocked(now: now)
                hookBackedInstances[hk] = now

                // Cancel ONLY matching pending native holdbacks for same (tern_pane, curGen, semClass).
                // `error` has its own semanticClass ("error") so it is never cancelled by `attention` or `complete`.
                let matched = extractHoldbacksLocked { hb in
                    hb.ternPane == pane
                        && hb.generation == curGen
                        && hb.semanticClass == semClass
                }
                for hb in matched {
                    cancelledHoldbacks.append((hb, nextEventSeqLocked()))
                    if hb.nativeObserved {
                        nativeObserved = true
                        if hb.nativeNotificationClass != "none" {
                            nativeNotifClass = hb.nativeNotificationClass
                        }
                    }
                }

                // Cross-source 3 s dedup strictly against distinct sources (never suppresses rapid same-source Hooks!)
                let csKey = CrossSourceKey(ternPane: pane, generation: curGen, semanticClass: semClass)
                if let existing = crossSourceRecent[csKey],
                   existing.source != source,
                   now - existing.recordedAt < crossSourceDedupWindowSec {
                    // P1-R06: Check arrival-time Speak Policy BEFORE saving any fallback candidate so
                    // muted/focused Hooks are immediately suppressed and never resurrected on later unmute!
                    let arrivalPolicy = evaluateSpeakPolicyLocked(
                        lease: lease,
                        source: source,
                        event: event,
                        ternPane: ternPane,
                        frontmostBundleId: effectiveFrontmost
                    )
                    switch arrivalPolicy {
                    case .suppress(let v, let r):
                        suppressedResult = (v, r, nextEventSeqLocked())
                    case .allow:
                        // P1-R05: Save bounded per-key candidate list keyed by Layer 3 dedupKey (max 4/key, 64 total)
                        // so sequential Bash & Edit permission Hooks never overwrite each other.
                        if !existing.confirmed, let activeLease = lease {
                            let l3 = computeLayer3DedupKeys(
                                source: source,
                                eventId: eventId,
                                agent: agent,
                                session: session,
                                event: event,
                                project: project,
                                dedupTool: dedupTool,
                                text: text,
                                isQuestion: isQuestion
                            )
                            let candidate = PendingCrossSourceCandidate(
                                blockingEventId: existing.eventId,
                                leaseClient: activeLease.client,
                                leaseSessionId: activeLease.sessionId,
                                leaseEpoch: activeLease.epoch,
                                eventId: eventId,
                                source: source,
                                agent: agent,
                                event: event,
                                session: session,
                                ternPane: pane,
                                generation: curGen,
                                crossSourceKey: csKey,
                                dedupKey: l3.dedupKey,
                                nativeObserved: nativeObserved,
                                nativeNotificationClass: nativeNotifClass,
                                commandName: commandName,
                                tookMs: tookMs,
                                exitStatus: exitStatus,
                                project: project,
                                tool: tool,
                                dedupTool: dedupTool,
                                text: text,
                                isQuestion: isQuestion,
                                simulatedRoute: simRoute,
                                simulatedRoutePost: simRoutePost,
                                simFrontmost: eventSimFrontmost,
                                dryRun: effectiveDryRun || usedLeaseSim,
                                enqueuedAt: now
                            )
                            insertPendingCandidateLocked(candidate, now: now)
                        }
                        suppressedResult = ("suppressed_dual_source", "cross_source_dedup", nextEventSeqLocked())
                    }
                } else {
                    csKeyForCommit = csKey
                }
            }

            if suppressedResult == nil {
                let polDecision = evaluateSpeakPolicyLocked(
                    lease: lease,
                    source: source,
                    event: event,
                    ternPane: ternPane,
                    frontmostBundleId: effectiveFrontmost
                )
                switch polDecision {
                case .suppress(let v, let r):
                    suppressedResult = (v, r, nextEventSeqLocked())
                case .allow:
                    commitOutcome = commitQueueAndDedupLocked(
                        eventId: eventId,
                        source: source,
                        agent: agent,
                        event: event,
                        session: session,
                        ternPane: ternPane,
                        ternGoverned: finalTernGoverned,
                        leaseClient: finalLeaseClient,
                        leaseSessionId: finalLeaseSessionId,
                        leaseEpoch: finalLeaseEpoch,
                        crossSourceKey: csKeyForCommit,
                        nativeObserved: nativeObserved,
                        nativeNotificationClass: nativeNotifClass,
                        commandName: commandName,
                        tookMs: tookMs,
                        exitStatus: exitStatus,
                        project: project,
                        tool: tool,
                        dedupTool: dedupTool,
                        text: text,
                        isQuestion: isQuestion,
                        simulatedRoute: simRoute,
                        simulatedRoutePost: simRoutePost,
                        dryRun: effectiveDryRun || usedLeaseSim,
                        now: now
                    )
                }
            }
            cond.unlock()
        }

        // Post-lock async side effects (never hold cond across timers, logging, or mirror dispatch).
        for entry in cancelledHoldbacks {
            let hb = entry.hb
            hb.timer.cancel()
            logAsync([
                "action": "suppressed_dual_source",
                "event_id": hb.eventId,
                "agent": hb.agent,
                "ev": hb.event,
                "session": hb.session,
                "source": hb.source,
                "tern_pane": hb.ternPane,
                "reason": "hook_cancelled_holdback",
                "cancelled_by": eventId,
            ])
            broadcastMirrorEvent(
                ternGoverned: true,
                leaseClient: hb.leaseClient,
                leaseSessionId: hb.leaseSessionId,
                leaseEpoch: hb.leaseEpoch,
                eventId: hb.eventId,
                eventSeq: entry.eventSeq,
                source: hb.source,
                agent: hb.agent,
                event: hb.event,
                ternPane: hb.ternPane,
                verdict: "suppressed_dual_source",
                reason: "hook_cancelled_holdback",
                nativeObserved: hb.nativeObserved,
                nativeNotificationClass: hb.nativeNotificationClass,
                commandName: hb.commandName,
                tookMs: hb.tookMs,
                exitStatus: hb.exitStatus,
                dedupTool: hb.dedupTool
            )
        }

        if let timer = scheduledTimer {
            timer.resume()
            logAsync([
                "action": "holdback_scheduled",
                "event_id": eventId,
                "agent": agent,
                "ev": event,
                "session": session,
                "source": source,
                "tern_pane": ternPane ?? "",
                "holdback_ms": holdbackMs,
            ])
            return ("holdback", eventId)
        }

        if let sup = suppressedResult {
            var logObj: [String: Any] = [
                "action": sup.verdict,
                "event_id": eventId,
                "agent": agent,
                "ev": event,
                "session": session,
                "source": source,
                "reason": sup.reason,
            ]
            if let p = ternPane { logObj["tern_pane"] = p }
            logAsync(logObj)
            broadcastMirrorEvent(
                ternGoverned: finalTernGoverned,
                leaseClient: finalLeaseClient,
                leaseSessionId: finalLeaseSessionId,
                leaseEpoch: finalLeaseEpoch,
                eventId: eventId,
                eventSeq: sup.eventSeq,
                source: source,
                agent: agent,
                event: event,
                ternPane: ternPane,
                verdict: sup.verdict,
                reason: sup.reason,
                nativeObserved: nativeObserved,
                nativeNotificationClass: nativeNotifClass,
                commandName: commandName,
                tookMs: tookMs,
                exitStatus: exitStatus,
                dedupTool: dedupTool
            )
            return (sup.verdict, eventId)
        }

        if let outcome = commitOutcome {
            let status = emitCommitOutcome(
                outcome,
                ternGoverned: finalTernGoverned,
                leaseClient: finalLeaseClient,
                leaseSessionId: finalLeaseSessionId,
                leaseEpoch: finalLeaseEpoch,
                eventId: eventId,
                source: source,
                agent: agent,
                event: event,
                session: session,
                ternPane: ternPane,
                nativeObserved: nativeObserved,
                nativeNotificationClass: nativeNotifClass,
                commandName: commandName,
                tookMs: tookMs,
                exitStatus: exitStatus,
                dedupTool: dedupTool
            )
            return (status, eventId)
        }

        return ("dropped", eventId)
    }

    func handleRequest(_ raw: String) -> String {
        guard let data = raw.data(using: .utf8),
              let json = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
            return "{\"status\":\"bad_json\"}\n"
        }

        // P0-03: Uniform sim_* gate BEFORE ping, op, or any other business branch!
        switch inspectSimFields(json, allowSimRoute: allowSimRoute) {
        case .disabled:
            logAsync(["action": "sim_route_rejected", "event": "\(json["event"] ?? "")"])
            return "{\"status\":\"sim_route_disabled\"}\n"
        case .badField:
            logAsync(["action": "bad_sim_field", "event": "\(json["event"] ?? "")"])
            return "{\"status\":\"bad_sim_field\"}\n"
        case .none, .allowed:
            break
        }

        if let opVal = json["op"] {
            if let op = opVal as? String, knownControlOps.contains(op) {
                return "{\"status\":\"protocol_error\"}\n"
            }
            return "{\"status\":\"bad_op\"}\n"
        }
        let event = ((json["event"] as? String) ?? "notification").lowercased()

        if event == "ping" {
            let (_, snap) = refreshRouteAndPoolSnapshotSync()
            let r = snap.route
            let leaseSnap = activeLeaseSnapshot()
            var resp: [String: Any] = [
                "status": "ok",
                "output": r["output"] ?? "",
                "transport": r["transport"] ?? "unknown",
                "allowed": r["allowed"] ?? false,
                "reason": r["reason"] ?? "unknown",
                "mic_busy": r["mic_busy"] ?? false,
                "mic_state": r["mic_state"] ?? "unknown(-1)",
                "route_seq": snap.routeSeq,
                "clips": snap.clips,
                "pools": snap.pools,
                "tts_sock_present": useTTS && access(ttsSockPath, F_OK) == 0,
                "allow_sim_route": allowSimRoute,
                "require_headphones": requireHeadphones,
                "bridge_protocol": bridgeProtocolVersion,
                "lease_active": leaseSnap.active,
                "live_control_fds": currentLiveControlFDs(),
                "tern_pools_ready": snap.ternReady,
                "tern_pools_available": snap.ternAvailable,
            ]
            if let cid = leaseSnap.connId {
                resp["lease_conn_id"] = cid
            }
            if let sid = leaseSnap.sessionId {
                resp["lease_session_id"] = sid
            }
            let out = (try? JSONSerialization.data(withJSONObject: resp)).flatMap { String(data: $0, encoding: .utf8) } ?? "{\"status\":\"ok\"}"
            return out + "\n"
        }

        let (status, eventId) = enqueueFromJSON(json, controlSession: nil)
        if status == "sim_route_disabled" || status == "bad_sim_field" {
            return "{\"status\":\"\(status)\"}\n"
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
        for key in [item.dedupKey, item.genericDedupKey].compactMap({ $0 }) where recentKeys[key] == item.dedupStamp {
            recentKeys.removeValue(forKey: key)
        }
        if let csKey = item.crossSourceKey {
            if crossSourceRecent[csKey]?.eventId == item.eventId {
                crossSourceRecent.removeValue(forKey: csKey)
            }
            removePendingCandidatesLocked(for: csKey, blockingEventId: item.eventId)
        }
        cond.unlock()
    }

    private func confirmCrossSourceEntry(for item: QueuedEvent) {
        guard let csKey = item.crossSourceKey else { return }
        cond.lock()
        if var entry = crossSourceRecent[csKey], entry.eventId == item.eventId {
            entry.confirmed = true
            crossSourceRecent[csKey] = entry
        }
        removePendingCandidatesLocked(for: csKey, blockingEventId: item.eventId)
        cond.unlock()
    }

    /// P1-R05 & P1-R06: On `no_safe_clip`, roll back `crossSourceRecent` and automatically replay all
    /// compatible pending Hook candidates suppressed while this event awaited clip resolution.
    /// Re-reads LIVE frontmost app & current lease policy, respects original `enqueuedAt` + `ttlSec` (60s),
    /// and preserves Layer 3 per-tool distinctness.
    private func rollbackCrossSourceAndRequeueCandidate(for item: QueuedEvent) {
        guard let csKey = item.crossSourceKey else { return }
        let liveFrontmost = frontmostTracker.currentBundleId()
        let now = monotonicNow()

        var replayedOutcomes: [(cand: PendingCrossSourceCandidate, outcome: EnqueueCommitOutcome)] = []
        var suppressedReplays: [(cand: PendingCrossSourceCandidate, verdict: String, reason: String, eventSeq: UInt64)] = []

        cond.lock()
        if crossSourceRecent[csKey]?.eventId == item.eventId {
            crossSourceRecent.removeValue(forKey: csKey)
        }
        var extracted: [PendingCrossSourceCandidate] = []
        if var list = pendingCrossSourceCandidates[csKey] {
            var remaining: [PendingCrossSourceCandidate] = []
            for c in list {
                if c.blockingEventId == item.eventId {
                    extracted.append(c)
                } else {
                    remaining.append(c)
                }
            }
            list = remaining
            if list.isEmpty {
                pendingCrossSourceCandidates.removeValue(forKey: csKey)
            } else {
                pendingCrossSourceCandidates[csKey] = list
            }
        }

        for cand in extracted {
            guard running,
                  now - cand.enqueuedAt <= ttlSec,
                  let lease = activeLeases[cand.leaseClient],
                  lease.sessionId == cand.leaseSessionId,
                  lease.epoch == cand.leaseEpoch,
                  (paneGenerations[cand.ternPane] ?? 0) == cand.generation else {
                continue
            }
            if let existingCS = crossSourceRecent[csKey], existingCS.source != cand.source {
                continue
            }

            let effectiveFrontmost: String?
            let usedLeaseSim: Bool
            switch cand.simFrontmost {
            case .set(let v):
                effectiveFrontmost = v
                usedLeaseSim = false
            case .none:
                if case .set(let v) = lease.simFrontmost {
                    effectiveFrontmost = v
                    usedLeaseSim = true
                } else {
                    effectiveFrontmost = liveFrontmost
                    usedLeaseSim = false
                }
            }

            let pol = evaluateSpeakPolicyLocked(
                lease: lease,
                source: cand.source,
                event: cand.event,
                ternPane: cand.ternPane,
                frontmostBundleId: effectiveFrontmost
            )
            switch pol {
            case .suppress(let v, let r):
                suppressedReplays.append((cand, v, r, nextEventSeqLocked()))
            case .allow:
                let outcome = commitQueueAndDedupLocked(
                    eventId: cand.eventId,
                    source: cand.source,
                    agent: cand.agent,
                    event: cand.event,
                    session: cand.session,
                    ternPane: cand.ternPane,
                    ternGoverned: true,
                    leaseClient: lease.client,
                    leaseSessionId: lease.sessionId,
                    leaseEpoch: lease.epoch,
                    crossSourceKey: csKey,
                    nativeObserved: cand.nativeObserved,
                    nativeNotificationClass: cand.nativeNotificationClass,
                    commandName: cand.commandName,
                    tookMs: cand.tookMs,
                    exitStatus: cand.exitStatus,
                    project: cand.project,
                    tool: cand.tool,
                    dedupTool: cand.dedupTool,
                    text: cand.text,
                    isQuestion: cand.isQuestion,
                    simulatedRoute: cand.simulatedRoute,
                    simulatedRoutePost: cand.simulatedRoutePost,
                    dryRun: cand.dryRun || usedLeaseSim,
                    now: now,
                    enqueuedAt: cand.enqueuedAt
                )
                replayedOutcomes.append((cand, outcome))
            }
        }
        cond.unlock()

        for sup in suppressedReplays {
            let cand = sup.cand
            logAsync([
                "action": sup.verdict,
                "event_id": cand.eventId,
                "replaced_event_id": item.eventId,
                "agent": cand.agent,
                "ev": cand.event,
                "session": cand.session,
                "source": cand.source,
                "tern_pane": cand.ternPane,
                "reason": sup.reason,
            ])
            broadcastMirrorEvent(
                ternGoverned: true,
                leaseClient: cand.leaseClient,
                leaseSessionId: cand.leaseSessionId,
                leaseEpoch: cand.leaseEpoch,
                eventId: cand.eventId,
                eventSeq: sup.eventSeq,
                source: cand.source,
                agent: cand.agent,
                event: cand.event,
                ternPane: cand.ternPane,
                verdict: sup.verdict,
                reason: sup.reason,
                nativeObserved: cand.nativeObserved,
                nativeNotificationClass: cand.nativeNotificationClass,
                commandName: cand.commandName,
                tookMs: cand.tookMs,
                exitStatus: cand.exitStatus,
                dedupTool: cand.dedupTool
            )
        }

        for entry in replayedOutcomes {
            let cand = entry.cand
            if case .enqueued = entry.outcome {
                logAsync([
                    "action": "cross_source_candidate_requeued",
                    "event_id": cand.eventId,
                    "replaced_event_id": item.eventId,
                    "agent": cand.agent,
                    "ev": cand.event,
                    "tern_pane": cand.ternPane,
                ])
            }
            _ = emitCommitOutcome(
                entry.outcome,
                ternGoverned: true,
                leaseClient: cand.leaseClient,
                leaseSessionId: cand.leaseSessionId,
                leaseEpoch: cand.leaseEpoch,
                eventId: cand.eventId,
                source: cand.source,
                agent: cand.agent,
                event: cand.event,
                session: cand.session,
                ternPane: cand.ternPane,
                nativeObserved: cand.nativeObserved,
                nativeNotificationClass: cand.nativeNotificationClass,
                commandName: cand.commandName,
                tookMs: cand.tookMs,
                exitStatus: cand.exitStatus,
                dedupTool: cand.dedupTool
            )
        }
    }

    private func handlePlayInterruptedRoute(item: QueuedEvent, verdict v: RouteVerdict, routeSeq: UInt64? = nil) {
        log([
            "action": "play_interrupted_route",
            "event_id": item.eventId,
            "agent": item.agent,
            "ev": item.event,
            "session": item.session,
            "reason": v.reason,
            "dev": v.output.name,
        ])
        // P1-05: Roll back dedup & cross-source keys on mid-playback route interruption.
        rollbackDedupKeys(for: item)
        emitMirrorForItem(item, verdict: mirrorVerdictForRouteBlock(v.reason), reason: v.reason)
        // P1-14 & P1-R03: Monotonically update cached route & push route_state asynchronously to active leases.
        _ = updateCachedRoute(v, routeSeq: routeSeq)
        broadcastRouteStateToActiveLeases()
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
        let finalRouteSeq = allocateRouteSeq()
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
            _ = updateCachedRoute(finalVerdict, routeSeq: finalRouteSeq)
            broadcastRouteStateToActiveLeases()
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
                let rSeq = allocateRouteSeq()
                let v = checkRoute(requireHeadphones: requireHeadphones)
                if !v.allowed {
                    player.stop()
                    handlePlayInterruptedRoute(item: item, verdict: v, routeSeq: rSeq)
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

    private func emitMirrorForItem(_ item: QueuedEvent, verdict: String, reason: String, eventSeq: UInt64? = nil) {
        let seq = eventSeq ?? allocateEventSeq()
        broadcastMirrorEvent(
            ternGoverned: item.ternGoverned,
            leaseClient: item.leaseClient,
            leaseSessionId: item.leaseSessionId,
            leaseEpoch: item.leaseEpoch,
            eventId: item.eventId,
            eventSeq: seq,
            source: item.source,
            agent: item.agent,
            event: item.event,
            ternPane: item.ternPane,
            verdict: verdict,
            reason: reason,
            nativeObserved: item.nativeObserved,
            nativeNotificationClass: item.nativeNotificationClass,
            commandName: item.commandName,
            tookMs: item.tookMs,
            exitStatus: item.exitStatus,
            dedupTool: item.dedupTool
        )
    }

    private func workerLoop() {
        while let item = popHighestPriority() {
            let age = monotonicNow() - item.enqueuedAt
            if age > ttlSec {
                rollbackDedupKeys(for: item)
                log(["action": "ttl_dropped", "event_id": item.eventId, "agent": item.agent, "ev": item.event, "session": item.session, "age_s": round(age * 100) / 100])
                emitMirrorForItem(item, verdict: "ttl_dropped", reason: "ttl_expired")
                continue
            }

            let isEffectiveDryRun = dryRunAll || item.dryRun || item.simulatedRoute != nil || item.simulatedRoutePost != nil

            // First pre-synth route check (save GPU work if unplugged / mic busy / mic unknown)
            let (preOk, preReason, preDev) = evaluateRoute(simulated: item.simulatedRoute)
            if !preOk {
                log([
                    "action": "blocked_preplay",
                    "event_id": item.eventId,
                    "agent": item.agent,
                    "ev": item.event,
                    "session": item.session,
                    "reason": preReason,
                    "dev": preDev,
                    "effective_dry_run": isEffectiveDryRun,
                ])
                rollbackDedupKeys(for: item)
                emitMirrorForItem(item, verdict: mirrorVerdictForRouteBlock(preReason), reason: preReason)
                continue
            }

            // Two-tier routing:
            // - P1-R08: Static neutral `tern` events (!hasDynamicContext && agent == "tern") ALWAYS walk the strict
            //   semantic-whitelist static fallback chain BEFORE any runtime TTS, and fall through to `no_safe_clip`
            //   when all whitelisted static pools are missing (never bypassed by default useTTS=true).
            // - Other agents / dynamic context: static exact pool -> runtime tts.sock -> fallback cache.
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
            if !hasDynamicContext && item.agent == "tern" {
                if item.ternGoverned {
                    if let exactClip = resolveExactClip(agent: "tern", event: item.event, allowTernNamespace: true), exactClip.f0_med_hz >= minF0Hz {
                        wavPath = exactClip.wav
                        voiceName = exactClip.voice
                        f0Med = exactClip.f0_med_hz
                        source = "cache_pool"
                        cacheHit = true
                    } else if let ternFallback = resolveTernFallbackClip(event: item.event), ternFallback.f0_med_hz >= minF0Hz {
                        wavPath = ternFallback.wav
                        voiceName = ternFallback.voice
                        f0Med = ternFallback.f0_med_hz
                        source = "cache"
                        cacheHit = true
                    }
                }
            } else if !hasDynamicContext, let exactClip = resolveExactClip(agent: item.agent, event: item.event, allowTernNamespace: item.ternGoverned), exactClip.f0_med_hz >= minF0Hz {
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
            } else if let clip = resolveClip(agent: item.agent, event: item.event, allowTernFallback: item.ternGoverned), clip.f0_med_hz >= minF0Hz {
                wavPath = clip.wav
                voiceName = clip.voice
                f0Med = clip.f0_med_hz
                source = "cache"
            }

            guard let finalWav = wavPath, f0Med >= minF0Hz else {
                log(["action": "no_safe_clip", "event_id": item.eventId, "agent": item.agent, "ev": item.event, "session": item.session])
                emitMirrorForItem(item, verdict: "no_safe_clip", reason: "no_safe_clip")
                rollbackCrossSourceAndRequeueCandidate(for: item)
                continue
            }

            // Safe clip resolved: confirm cross-source entry and discard any pending fallback candidate.
            confirmCrossSourceEntry(for: item)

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
            if isEffectiveDryRun {
                var dryLog: [String: Any] = [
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
                    "effective_dry_run": true,
                    "tern_governed": item.ternGoverned,
                ]
                if let pane = item.ternPane {
                    dryLog["tern_pane"] = pane
                }
                if let lsid = item.leaseSessionId {
                    dryLog["lease_session_id"] = lsid
                }
                log(dryLog)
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

    func runSelfTestPlayInterruptedRoute() -> Int32 {
        var pair: [Int32] = [-1, -1]
        guard socketpair(AF_UNIX, SOCK_STREAM, 0, &pair) == 0 else {
            fputs("[FAIL] self-test-interrupt: socketpair failed\n", stderr)
            return 1
        }
        let srvFD = pair[0]
        let cliFD = pair[1]
        defer { close(cliFD) }

        let openReq = LeaseOpenRequest(
            client: "tern",
            connId: "self-test-int",
            epoch: 3,
            appBundleId: "so.stencil.tern",
            policy: SpeakPolicy(),
            windowCount: 1,
            focusedPane: nil,
            simFrontmost: .none
        )
        guard acceptLease(fd: srvFD, openReq: openReq, leftover: Data()) else {
            close(srvFD)
            fputs("[FAIL] self-test-interrupt: acceptLease failed\n", stderr)
            return 1
        }
        controlQueue.sync {}

        let now = monotonicNow()
        let csKey = CrossSourceKey(ternPane: "99", generation: 0, semanticClass: "complete")
        let dedupKey = "claude|int-s1|stop|||"
        let item = QueuedEvent(
            eventId: "ev-int-1",
            source: "hook",
            agent: "claude",
            event: "stop",
            session: "int-s1",
            ternPane: "99",
            ternGoverned: true,
            leaseClient: "tern",
            leaseSessionId: 1,
            leaseEpoch: 3,
            crossSourceKey: csKey,
            nativeObserved: false,
            nativeNotificationClass: "none",
            commandName: nil,
            tookMs: nil,
            exitStatus: nil,
            dedupKey: dedupKey,
            genericDedupKey: nil,
            priority: 1,
            project: nil,
            tool: nil,
            dedupTool: nil,
            text: "SECRET_SHOULD_NOT_MIRROR",
            enqueuedAt: now,
            dedupStamp: now,
            simulatedRoute: nil,
            simulatedRoutePost: nil,
            dryRun: true
        )
        let otherKey = "claude|int-s2|stop|||"
        cond.lock()
        recentKeys[dedupKey] = now
        recentKeys[otherKey] = now + 1.0
        crossSourceRecent[csKey] = CrossSourceEntry(eventId: item.eventId, source: "hook", recordedAt: now, confirmed: true)
        cond.unlock()

        let busyVerdict = RouteVerdict(
            allowed: false,
            reason: "blocked_mic_busy:TestMic",
            output: AudioDeviceSnapshot(id: 1, status: noErr, name: "AirPods", uid: "u", transport: "blue", dataSource: "", dataSourceFourCC: "", micState: .idle),
            input: AudioDeviceSnapshot(id: 2, status: noErr, name: "TestMic", uid: "u2", transport: "blue", dataSource: "", dataSourceFourCC: "", micState: .busy)
        )
        handlePlayInterruptedRoute(item: item, verdict: busyVerdict)
        controlQueue.sync {}

        cond.lock()
        let rolledBackDedup = (recentKeys[dedupKey] == nil)
        let keptOtherDedup = (recentKeys[otherKey] == now + 1.0)
        let rolledBackCS = (crossSourceRecent[csKey] == nil)
        cond.unlock()

        var frames: [[String: Any]] = []
        var rawBuf = Data()
        var chunk = [UInt8](repeating: 0, count: 4096)
        let deadline = monotonicNow() + 1.0
        while frames.count < 3 && monotonicNow() < deadline {
            while let nlIdx = rawBuf.firstIndex(of: 0x0A) {
                let lineData = Data(rawBuf[rawBuf.startIndex..<nlIdx])
                rawBuf.removeSubrange(rawBuf.startIndex...nlIdx)
                if let obj = (try? JSONSerialization.jsonObject(with: lineData)) as? [String: Any] {
                    frames.append(obj)
                }
            }
            if frames.count >= 3 { break }
            let rem = deadline - monotonicNow()
            if rem <= 0 { break }
            var pfd = pollfd(fd: cliFD, events: Int16(POLLIN), revents: 0)
            let prc = poll(&pfd, 1, Int32(max(1.0, ceil(rem * 1000.0))))
            if prc <= 0 { break }
            let n = read(cliFD, &chunk, chunk.count)
            if n <= 0 { break }
            rawBuf.append(contentsOf: chunk[0..<n])
        }
        closeAllControlSessions()
        controlQueue.sync {}

        let sawMirror = frames.first(where: { ($0["op"] as? String) == "mirror_event" && ($0["event_id"] as? String) == "ev-int-1" })
        let sawRoute = frames.first(where: { ($0["op"] as? String) == "route_state" })
        guard rolledBackDedup && keptOtherDedup && rolledBackCS else {
            fputs("[FAIL] self-test-interrupt: dedup/cs rollback failed (\(rolledBackDedup), \(keptOtherDedup), \(rolledBackCS))\n", stderr)
            return 1
        }
        guard let m = sawMirror,
              (m["verdict"] as? String) == "blocked_mic_busy",
              (m["event_seq"] as? NSNumber)?.uint64Value ?? 0 >= 1,
              m["text"] == nil else {
            fputs("[FAIL] self-test-interrupt: bad mirror frame: \(String(describing: sawMirror))\n", stderr)
            return 1
        }
        guard let r = sawRoute,
              let routeObj = r["route"] as? [String: Any],
              (routeObj["allowed"] as? Bool) == false,
              (routeObj["mic_busy"] as? Bool) == true,
              ((routeObj["route_seq"] as? NSNumber)?.uint64Value ?? 0) >= 1,
              ((r["route_seq"] as? NSNumber)?.uint64Value ?? 0) >= 1 else {
            fputs("[FAIL] self-test-interrupt: bad route_state frame: \(String(describing: sawRoute))\n", stderr)
            return 1
        }
        print("[PASS] handlePlayInterruptedRoute self-test (dedup+crossSource rollback, no-text mirror+event_seq, route_state+route_seq push)")
        return 0
    }

    /// Deterministic Swift self-tests for P1-R01 (A->B->C 3-gen supersedure), P1-R02 (non-blocking heartbeat_ack
    /// + bounded refresh coalescing), and P1-R03 (monotonic route_seq rejecting stale allowed=true overwrite).
    func runSelfTestConcurrency() -> Int32 {
        func readAllFramesUntilEOF(fd: Int32, timeoutSec: TimeInterval) -> (frames: [[String: Any]], sawEOF: Bool) {
            var frames: [[String: Any]] = []
            var rawBuf = Data()
            var chunk = [UInt8](repeating: 0, count: 4096)
            let deadline = monotonicNow() + timeoutSec
            var sawEOF = false
            while monotonicNow() < deadline {
                while let nlIdx = rawBuf.firstIndex(of: 0x0A) {
                    let lineData = Data(rawBuf[rawBuf.startIndex..<nlIdx])
                    rawBuf.removeSubrange(rawBuf.startIndex...nlIdx)
                    if let obj = (try? JSONSerialization.jsonObject(with: lineData)) as? [String: Any] {
                        frames.append(obj)
                    }
                }
                let rem = deadline - monotonicNow()
                if rem <= 0 { break }
                var pfd = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
                let prc = poll(&pfd, 1, Int32(max(1.0, ceil(rem * 1000.0))))
                if prc <= 0 { break }
                let n = read(fd, &chunk, chunk.count)
                if n == 0 {
                    sawEOF = true
                    break
                }
                if n < 0 {
                    if errno == EINTR { continue }
                    break
                }
                rawBuf.append(contentsOf: chunk[0..<n])
            }
            while let nlIdx = rawBuf.firstIndex(of: 0x0A) {
                let lineData = Data(rawBuf[rawBuf.startIndex..<nlIdx])
                rawBuf.removeSubrange(rawBuf.startIndex...nlIdx)
                if let obj = (try? JSONSerialization.jsonObject(with: lineData)) as? [String: Any] {
                    frames.append(obj)
                }
            }
            return (frames, sawEOF)
        }

        func readOneFrame(fd: Int32, buf: inout Data, timeoutSec: TimeInterval) -> [String: Any]? {
            var chunk = [UInt8](repeating: 0, count: 4096)
            let deadline = monotonicNow() + timeoutSec
            while monotonicNow() < deadline {
                if let nlIdx = buf.firstIndex(of: 0x0A) {
                    let lineData = Data(buf[buf.startIndex..<nlIdx])
                    buf.removeSubrange(buf.startIndex...nlIdx)
                    return (try? JSONSerialization.jsonObject(with: lineData)) as? [String: Any]
                }
                let rem = deadline - monotonicNow()
                if rem <= 0 { break }
                var pfd = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
                let prc = poll(&pfd, 1, Int32(max(1.0, ceil(rem * 1000.0))))
                if prc <= 0 { break }
                let n = read(fd, &chunk, chunk.count)
                if n <= 0 { break }
                buf.append(contentsOf: chunk[0..<n])
            }
            return nil
        }

        // --- Test 1: P1-R01 A -> B -> C rapid 3-gen supersedure while controlQueue is paused before B initializes ---
        var pA: [Int32] = [-1, -1]
        var pB: [Int32] = [-1, -1]
        var pC: [Int32] = [-1, -1]
        guard socketpair(AF_UNIX, SOCK_STREAM, 0, &pA) == 0,
              socketpair(AF_UNIX, SOCK_STREAM, 0, &pB) == 0,
              socketpair(AF_UNIX, SOCK_STREAM, 0, &pC) == 0 else {
            fputs("[FAIL] self-test-concurrency: socketpair failed\n", stderr)
            return 1
        }
        defer {
            close(pA[1])
            close(pB[1])
            close(pC[1])
        }

        let reqA = LeaseOpenRequest(client: "tern", connId: "tri-A", epoch: 1, appBundleId: "so.stencil.tern", policy: SpeakPolicy(), windowCount: 1, focusedPane: nil, simFrontmost: .none)
        let reqB = LeaseOpenRequest(client: "tern", connId: "tri-B", epoch: 2, appBundleId: "so.stencil.tern", policy: SpeakPolicy(), windowCount: 1, focusedPane: nil, simFrontmost: .none)
        let reqC = LeaseOpenRequest(client: "tern", connId: "tri-C", epoch: 3, appBundleId: "so.stencil.tern", policy: SpeakPolicy(), windowCount: 1, focusedPane: nil, simFrontmost: .none)

        guard acceptLease(fd: pA[0], openReq: reqA, leftover: Data()) else {
            close(pA[0]); close(pB[0]); close(pC[0])
            fputs("[FAIL] self-test-concurrency(P1-R01): accept A failed\n", stderr)
            return 1
        }
        controlQueue.sync {} // A is fully initialized and online

        // Pause controlQueue so B is superseded by C BEFORE B's controlQueue.async closure ever starts!
        let cqEntered = DispatchSemaphore(value: 0)
        let cqRelease = DispatchSemaphore(value: 0)
        controlQueue.async {
            cqEntered.signal()
            _ = cqRelease.wait(timeout: .now() + 2.0)
        }
        guard cqEntered.wait(timeout: .now() + 1.0) == .success else {
            fputs("[FAIL] self-test-concurrency(P1-R01): controlQueue pause failed\n", stderr)
            return 1
        }

        let okB = acceptLease(fd: pB[0], openReq: reqB, leftover: Data())
        let okC = acceptLease(fd: pC[0], openReq: reqC, leftover: Data())
        cqRelease.signal()

        guard okB && okC else {
            fputs("[FAIL] self-test-concurrency(P1-R01): accept B/C failed (\(okB), \(okC))\n", stderr)
            return 1
        }

        // Keep A and B client FDs OPEN (do NOT close from client side) and verify daemon supersedes & physically closes BOTH!
        let resA = readAllFramesUntilEOF(fd: pA[1], timeoutSec: 1.0)
        let resB = readAllFramesUntilEOF(fd: pB[1], timeoutSec: 1.0)
        var bufC = Data()
        let frameC = readOneFrame(fd: pC[1], buf: &bufC, timeoutSec: 1.0)

        // Wait briefly for cancel handlers to finish decrementing liveControlFDs
        let fdDeadline = monotonicNow() + 1.0
        while currentLiveControlFDs() != 1 && monotonicNow() < fdDeadline {
            usleep(10_000)
        }
        let liveAfterTri = currentLiveControlFDs()

        let aSup = resA.frames.contains { ($0["op"] as? String) == "lease_superseded" && ($0["conn_id"] as? String) == "tri-A" }
        let bSup = resB.frames.contains { ($0["op"] as? String) == "lease_superseded" && ($0["conn_id"] as? String) == "tri-B" }
        guard aSup && resA.sawEOF else {
            fputs("[FAIL] self-test-concurrency(P1-R01): A not superseded/closed: frames=\(resA.frames) eof=\(resA.sawEOF)\n", stderr)
            return 1
        }
        guard bSup && resB.sawEOF else {
            fputs("[FAIL] self-test-concurrency(P1-R01): B not superseded/closed: frames=\(resB.frames) eof=\(resB.sawEOF)\n", stderr)
            return 1
        }
        guard let fc = frameC, (fc["op"] as? String) == "lease_ack", (fc["conn_id"] as? String) == "tri-C" else {
            fputs("[FAIL] self-test-concurrency(P1-R01): C did not get lease_ack: \(String(describing: frameC))\n", stderr)
            return 1
        }
        guard liveAfterTri == 1 else {
            fputs("[FAIL] self-test-concurrency(P1-R01): liveControlFDs expected 1, got \(liveAfterTri)\n", stderr)
            return 1
        }

        // --- Test 2: P1-R02 heartbeat_ack immediate reply under slow refresh + bounded coalescing ---
        // Wait for any initial refresh from acceptLease to finish first.
        let idleDeadline = monotonicNow() + 2.0
        while monotonicNow() < idleDeadline {
            lock.lock()
            let inflight = routeRefreshInFlight
            lock.unlock()
            if !inflight { break }
            usleep(10_000)
        }

        let slowEntered = DispatchSemaphore(value: 0)
        let slowRelease = DispatchSemaphore(value: 0)
        var hookCalls = 0
        lock.lock()
        routeRefreshExecCount = 0
        testSlowRefreshHook = {
            hookCalls += 1
            if hookCalls == 1 {
                slowEntered.signal()
                _ = slowRelease.wait(timeout: .now() + 2.0)
            }
        }
        lock.unlock()

        // Send 10 rapid heartbeats on C while the first refresh is blocked in slowHook!
        let t0Hb = monotonicNow()
        let hbData = "{\"op\":\"heartbeat\",\"ts_ms\":1}\n".data(using: .utf8)!
        for i in 0..<10 {
            let written = hbData.withUnsafeBytes { raw in
                Darwin.write(pC[1], raw.baseAddress!, hbData.count)
            }
            guard written == hbData.count else {
                slowRelease.signal()
                fputs("[FAIL] self-test-concurrency(P1-R02): write heartbeat \(i) failed\n", stderr)
                return 1
            }
            if i == 0 {
                _ = slowEntered.wait(timeout: .now() + 1.0)
            }
        }

        var ackCount = 0
        let ackDeadline = monotonicNow() + 0.5
        while ackCount < 10 && monotonicNow() < ackDeadline {
            if let f = readOneFrame(fd: pC[1], buf: &bufC, timeoutSec: max(0.05, ackDeadline - monotonicNow())),
               (f["op"] as? String) == "heartbeat_ack" {
                guard ((f["route_seq"] as? NSNumber)?.uint64Value ?? 0) >= 1,
                      let rDict = f["route"] as? [String: Any],
                      ((rDict["route_seq"] as? NSNumber)?.uint64Value ?? 0) >= 1 else {
                    slowRelease.signal()
                    fputs("[FAIL] self-test-concurrency(P1-R02): heartbeat_ack missing route_seq: \(f)\n", stderr)
                    return 1
                }
                ackCount += 1
            }
        }
        let hbElapsedMs = (monotonicNow() - t0Hb) * 1000.0
        slowRelease.signal()

        let drainRefreshDeadline = monotonicNow() + 2.0
        while monotonicNow() < drainRefreshDeadline {
            lock.lock()
            let inflight = routeRefreshInFlight
            lock.unlock()
            if !inflight { break }
            usleep(10_000)
        }
        lock.lock()
        testSlowRefreshHook = nil
        let totalExecs = routeRefreshExecCount
        lock.unlock()

        guard ackCount == 10 && hbElapsedMs < 400.0 else {
            fputs("[FAIL] self-test-concurrency(P1-R02): heartbeat_ack stalled (acks=\(ackCount), elapsed=\(hbElapsedMs)ms)\n", stderr)
            return 1
        }
        guard totalExecs >= 1 && totalExecs <= 2 else {
            fputs("[FAIL] self-test-concurrency(P1-R02): refresh coalescing failed (10 heartbeats ran \(totalExecs) refreshes, expected <= 2)\n", stderr)
            return 1
        }

        // --- Test 3: P1-R03 older allowed=true snapshot arriving late MUST NOT overwrite newer blocked_mic_busy ---
        let oldSeq = allocateRouteSeq()
        let allowedVerdict = RouteVerdict(
            allowed: true,
            reason: "allowed_output:AirPods",
            output: AudioDeviceSnapshot(id: 1, status: noErr, name: "AirPods", uid: "u", transport: "blue", dataSource: "", dataSourceFourCC: "", micState: .idle),
            input: AudioDeviceSnapshot(id: 2, status: noErr, name: "AirPodsMic", uid: "u2", transport: "blue", dataSource: "", dataSourceFourCC: "", micState: .idle)
        )
        let newerSeq = allocateRouteSeq()
        let busyVerdict = RouteVerdict(
            allowed: false,
            reason: "blocked_mic_busy:CallMic",
            output: AudioDeviceSnapshot(id: 1, status: noErr, name: "AirPods", uid: "u", transport: "blue", dataSource: "", dataSourceFourCC: "", micState: .idle),
            input: AudioDeviceSnapshot(id: 2, status: noErr, name: "CallMic", uid: "u2", transport: "blue", dataSource: "", dataSourceFourCC: "", micState: .busy)
        )
        // Newer playback-interruption writes blocked_mic_busy first
        let snapNew = updateCachedRoute(busyVerdict, routeSeq: newerSeq)
        // Older slow refresh finishes later and tries to publish allowed=true with oldSeq (and fresh pool counts)
        let poolSeq = allocatePoolSeq()
        let snapAfterStale = publishRouteAndPoolSnapshot(
            routeVerdict: allowedVerdict,
            routeSeq: oldSeq,
            poolSnapshot: (clips: 7, pools: 6, ternReady: true, ternAvailable: requiredTernPools),
            poolSeq: poolSeq
        )
        guard snapNew.routeSeq == newerSeq,
              snapAfterStale.routeSeq == newerSeq,
              (snapAfterStale.route["allowed"] as? Bool) == false,
              (snapAfterStale.route["reason"] as? String) == "blocked_mic_busy:CallMic",
              (snapAfterStale.route["route_seq"] as? UInt64) == newerSeq,
              snapAfterStale.clips == 7 && snapAfterStale.ternReady == true else {
            fputs("[FAIL] self-test-concurrency(P1-R03): stale route overwrote newer blocked_mic_busy: \(snapAfterStale)\n", stderr)
            return 1
        }

        // --- Test 4: P1-R05 replay dedup time separated from 60s TTL (real 12s window, 15s wait, 61s TTL expiry) ---
        let p5Now = monotonicNow()
        let p5Pane = "9901"
        let p5CSKey = CrossSourceKey(ternPane: p5Pane, generation: 0, semanticClass: "attention")
        let p5Blocker = QueuedEvent(
            eventId: "p5-native-noclip",
            source: "tern_native",
            agent: "goose",
            event: "permission_prompt",
            session: "p5-nat",
            ternPane: p5Pane,
            ternGoverned: true,
            leaseClient: "tern",
            leaseSessionId: 3,
            leaseEpoch: 3,
            crossSourceKey: p5CSKey,
            nativeObserved: true,
            nativeNotificationClass: "needs_attention",
            commandName: nil,
            tookMs: nil,
            exitStatus: nil,
            dedupKey: "goose|p5-nat|permission_prompt|||",
            genericDedupKey: "goose|p5-nat|permission",
            priority: 3,
            project: nil,
            tool: nil,
            dedupTool: nil,
            text: nil,
            enqueuedAt: p5Now - 16.0,
            dedupStamp: p5Now - 16.0,
            simulatedRoute: "airpods_ok",
            simulatedRoutePost: nil,
            dryRun: true
        )
        let p5Cand1 = PendingCrossSourceCandidate(
            blockingEventId: p5Blocker.eventId,
            leaseClient: "tern",
            leaseSessionId: 3,
            leaseEpoch: 3,
            eventId: "p5-hk-bash",
            source: "hook",
            agent: "claude",
            event: "permission_prompt",
            session: "p5-sess",
            ternPane: p5Pane,
            generation: 0,
            crossSourceKey: p5CSKey,
            dedupKey: "claude|p5-sess|permission_prompt||Bash|",
            nativeObserved: false,
            nativeNotificationClass: "none",
            commandName: nil,
            tookMs: nil,
            exitStatus: nil,
            project: nil,
            tool: nil,
            dedupTool: "Bash",
            text: nil,
            isQuestion: false,
            simulatedRoute: "airpods_ok",
            simulatedRoutePost: nil,
            simFrontmost: .none,
            dryRun: true,
            enqueuedAt: p5Now - 15.0
        )
        let p5Cand2 = PendingCrossSourceCandidate(
            blockingEventId: p5Blocker.eventId,
            leaseClient: "tern",
            leaseSessionId: 3,
            leaseEpoch: 3,
            eventId: "p5-hk-toolless",
            source: "hook",
            agent: "claude",
            event: "permission_prompt",
            session: "p5-sess",
            ternPane: p5Pane,
            generation: 0,
            crossSourceKey: p5CSKey,
            dedupKey: "claude|p5-sess|permission_prompt|||",
            nativeObserved: false,
            nativeNotificationClass: "none",
            commandName: nil,
            tookMs: nil,
            exitStatus: nil,
            project: nil,
            tool: nil,
            dedupTool: nil,
            text: nil,
            isQuestion: false,
            simulatedRoute: "airpods_ok",
            simulatedRoutePost: nil,
            simFrontmost: .none,
            dryRun: true,
            enqueuedAt: p5Now - 14.5
        )
        let p5CandExpired = PendingCrossSourceCandidate(
            blockingEventId: p5Blocker.eventId,
            leaseClient: "tern",
            leaseSessionId: 3,
            leaseEpoch: 3,
            eventId: "p5-hk-expired",
            source: "hook",
            agent: "claude",
            event: "permission_prompt",
            session: "p5-sess-exp",
            ternPane: p5Pane,
            generation: 0,
            crossSourceKey: p5CSKey,
            dedupKey: "claude|p5-sess-exp|permission_prompt||Edit|",
            nativeObserved: false,
            nativeNotificationClass: "none",
            commandName: nil,
            tookMs: nil,
            exitStatus: nil,
            project: nil,
            tool: nil,
            dedupTool: "Edit",
            text: nil,
            isQuestion: false,
            simulatedRoute: "airpods_ok",
            simulatedRoutePost: nil,
            simFrontmost: .none,
            dryRun: true,
            enqueuedAt: p5Now - 61.0
        )
        cond.lock()
        queue.removeAll()
        recentKeys.removeAll()
        crossSourceRecent[p5CSKey] = CrossSourceEntry(eventId: p5Blocker.eventId, source: "tern_native", recordedAt: p5Now - 16.0, confirmed: false)
        pendingCrossSourceCandidates[p5CSKey] = [p5Cand1, p5Cand2, p5CandExpired]
        cond.unlock()

        rollbackCrossSourceAndRequeueCandidate(for: p5Blocker)

        cond.lock()
        let p5Queued = queue
        let p5GenericStamp = recentKeys["claude|p5-sess|permission"]
        queue.removeAll()
        cond.unlock()

        guard p5Queued.count == 1,
              p5Queued[0].eventId == "p5-hk-bash",
              abs(p5Queued[0].enqueuedAt - (p5Now - 15.0)) < 0.001,
              p5Queued[0].dedupStamp >= p5Now,
              let gStamp = p5GenericStamp,
              gStamp == p5Queued[0].dedupStamp else {
            fputs("[FAIL] self-test-concurrency(P1-R05): replay dedup/TTL separation failed: queued=\(p5Queued.map { $0.eventId }) genericStamp=\(String(describing: p5GenericStamp))\n", stderr)
            return 1
        }

        // --- Test 5: P1-R07 + P1-01 post-truncation scalar trim & Unicode/ASCII control parity (incl. U+200B) ---
        let padded33 = "tern" + String(repeating: " ", count: 28) + "x"
        let paddedMixed33 = "  TeRn" + String(repeating: "\t", count: 28) + "z"
        let ctrlSpaced = ["tern\u{001C}", "tern\u{001D}", "tern\u{001E}", "tern\u{001F}", "\u{001C}TeRn\u{001F}", "tern\u{0085}", "tern\u{3000}"]
        guard normalizeAgentName(padded33) == "tern",
              normalizeAgentName(paddedMixed33) == "tern",
              ctrlSpaced.allSatisfy({ normalizeAgentName($0) == "tern" }),
              normalizeAgentName("tern\u{200B}") == "tern\u{200B}",
              hasDisallowedControlScalar("te\u{001C}rn"),
              normalizeEventName("stop" + String(repeating: " ", count: 36) + "x") == "stop" else {
            fputs("[FAIL] self-test-concurrency(P1-R07/P1-01): identifier normalization failed\n", stderr)
            return 1
        }

        // --- Test 7: P2-04 paneGenerations capacity eviction NEVER resets a pane back to old generation ---
        cond.lock()
        paneGenerations.removeAll()
        let pEvictGen1 = currentPaneGenerationLocked(for: "evict-pane")
        for idx in 0..<(maxTrackedPanes + 32) {
            _ = currentPaneGenerationLocked(for: "fill-pane-\(idx)")
        }
        paneGenerations.removeValue(forKey: "evict-pane")
        let pEvictGen2 = currentPaneGenerationLocked(for: "evict-pane")
        paneGenerations.removeAll()
        cond.unlock()
        guard pEvictGen1 > 0 && pEvictGen2 > pEvictGen1 else {
            fputs("[FAIL] self-test-concurrency(P2-04): evicted pane generation recycled or fell back to 0: g1=\(pEvictGen1) g2=\(pEvictGen2)\n", stderr)
            return 1
        }

        // --- Test 6: P1-R09 global monotonic nextMirrorEventSeq survives >1100 interleaved events without resetting ---
        let seqStart = allocateEventSeq()
        for _ in 0..<1150 {
            _ = allocateEventSeq()
        }
        let seqEnd = allocateEventSeq()
        guard seqStart >= 1 && seqEnd == seqStart + 1151 else {
            fputs("[FAIL] self-test-concurrency(P1-R09): global event_seq did not stay monotonic across 1150 events: start=\(seqStart) end=\(seqEnd)\n", stderr)
            return 1
        }

        closeAllControlSessions()
        controlQueue.sync {}
        let zeroDeadline = monotonicNow() + 1.0
        while currentLiveControlFDs() != 0 && monotonicNow() < zeroDeadline {
            usleep(10_000)
        }
        guard currentLiveControlFDs() == 0 else {
            fputs("[FAIL] self-test-concurrency: liveControlFDs did not drain to 0: \(currentLiveControlFDs())\n", stderr)
            return 1
        }

        print("[PASS] concurrency self-test (P1-R01 A->B->C liveControlFDs=1, P1-R02 10 heartbeats in \(String(format: "%.1f", hbElapsedMs))ms coalesced to \(totalExecs) refreshes, P1-R03 monotonic route_seq, P1-R05 15s replay dedup/TTL split, P1-R07 33-char trim, P1-R09 global event_seq \(seqStart)->\(seqEnd))")
        return 0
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
        frontmostTracker.startOnMainThread()
        defer {
            frontmostTracker.stop()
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
        _ = refreshRouteAndPoolSnapshotSync() // Warm up CoreAudio handle & immutable cache before accepting connections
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
            "holdback_ms": holdbackMs,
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
var holdbackMs: Int = defaultHoldbackMs
var dedupWindowOverrideSec: TimeInterval? = nil
var requireHeadphones = false
var selfTestRoute = false
var selfTestInterrupt = false
var selfTestConcurrency = false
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
    case "--holdback-ms": if idx + 1 < args.count, let v = Int(args[idx + 1]), v >= 0 { holdbackMs = v; idx += 1 }
    case "--dedup-window-sec": if idx + 1 < args.count, let v = Double(args[idx + 1]), v > 0 { dedupWindowOverrideSec = v; idx += 1 }
    case "--require-headphones": requireHeadphones = true
    case "--self-test-route": selfTestRoute = true
    case "--self-test-interrupt": selfTestInterrupt = true
    case "--self-test-concurrency": selfTestConcurrency = true
    case "--check-route": checkRouteOnly = true
    default: break
    }
    idx += 1
}

if selfTestRoute {
    exit(runSelfTestRoute())
}
if selfTestInterrupt {
    let testDaemon = VoiceNotifyDaemon(
        baseDir: NSTemporaryDirectory(),
        ttsSockPath: nil,
        ttsTimeoutSec: 1.0,
        useTTS: false,
        allowSimRoute: false,
        dryRunAll: true
    )
    exit(testDaemon.runSelfTestPlayInterruptedRoute())
}
if selfTestConcurrency {
    let testDaemon = VoiceNotifyDaemon(
        baseDir: NSTemporaryDirectory(),
        ttsSockPath: nil,
        ttsTimeoutSec: 1.0,
        useTTS: false,
        allowSimRoute: false,
        dryRunAll: true
    )
    exit(testDaemon.runSelfTestConcurrency())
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
    holdbackMs: holdbackMs,
    dedupWindowOverrideSec: dedupWindowOverrideSec,
    requireHeadphones: requireHeadphones
)
do {
    try daemon.start()
} catch {
    fputs("voice-notifyd error: \(error)\n", stderr)
    exit(1)
}
