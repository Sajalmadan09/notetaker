// NotetakerHelper spike: hold Option+Space -> mic -> local int4 ASR (localhost
// server /api/quick) -> AX insertion (pasteboard fallback) -> read-back
// verification -> JSONL trace. Mechanisms per docs/dictation-layer-findings.md;
// implemented with public macOS APIs only.
import AppKit
import AVFoundation
import ApplicationServices
import Carbon
import Foundation

setbuf(stdout, nil)
let serverURL = ProcessInfo.processInfo.environment["NOTETAKER_SERVER"] ?? "http://127.0.0.1:8010"
let lang = ProcessInfo.processInfo.environment["NOTETAKER_LANG"] ?? "hi"
let traceDir = FileManager.default.homeDirectoryForCurrentUser
    .appendingPathComponent("Library/Logs/NotetakerHelper")

func trace(_ fields: [String: Any]) {
    try? FileManager.default.createDirectory(at: traceDir, withIntermediateDirectories: true)
    var row = fields
    row["ts"] = ISO8601DateFormatter().string(from: Date())
    guard let data = try? JSONSerialization.data(withJSONObject: row),
          let line = String(data: data, encoding: .utf8) else { return }
    let path = traceDir.appendingPathComponent("dictation.jsonl")
    if let handle = try? FileHandle(forWritingTo: path) {
        handle.seekToEndOfFile()
        handle.write(Data((line + "\n").utf8))
        try? handle.close()
    } else {
        try? (line + "\n").write(to: path, atomically: true, encoding: .utf8)
    }
    print(line)
}

// MARK: - Accessibility helpers

func axTrusted() -> Bool {
    // prompt: true guides the user to System Settings when untrusted (needed
    // for the bundled helper copy, which has its own TCC identity).
    AXIsProcessTrustedWithOptions([kAXTrustedCheckOptionPrompt.takeUnretainedValue(): true] as CFDictionary)
}

func focusedElement() -> AXUIElement? {
    let system = AXUIElementCreateSystemWide()
    var value: CFTypeRef?
    guard AXUIElementCopyAttributeValue(system, kAXFocusedUIElementAttribute as CFString, &value) == .success,
          let v = value, CFGetTypeID(v) == AXUIElementGetTypeID() else { return nil }
    return (v as! AXUIElement)
}

func axValue(_ element: AXUIElement) -> String? {
    var value: CFTypeRef?
    guard AXUIElementCopyAttributeValue(element, kAXValueAttribute as CFString, &value) == .success else { return nil }
    return value as? String
}

func insertViaAX(_ text: String) -> Bool {
    guard let element = focusedElement() else { return false }
    return AXUIElementSetAttributeValue(element, kAXSelectedTextAttribute as CFString, text as CFString) == .success
}

func pasteViaClipboard(_ text: String) -> Bool {
    let pb = NSPasteboard.general
    let saved = pb.pasteboardItems?.compactMap { item -> [NSPasteboard.PasteboardType: Data] in
        var types: [NSPasteboard.PasteboardType: Data] = [:]
        for type in item.types { if let d = item.data(forType: type) { types[type] = d } }
        return types
    } ?? []
    pb.clearContents()
    pb.setString(text, forType: .string)
    let src = CGEventSource(stateID: .combinedSessionState)
    let down = CGEvent(keyboardEventSource: src, virtualKey: CGKeyCode(kVK_ANSI_V), keyDown: true)
    let up = CGEvent(keyboardEventSource: src, virtualKey: CGKeyCode(kVK_ANSI_V), keyDown: false)
    down?.flags = .maskCommand
    up?.flags = .maskCommand
    down?.post(tap: .cghidEventTap)
    up?.post(tap: .cghidEventTap)
    Thread.sleep(forTimeInterval: 0.25)
    let ok = pb.string(forType: .string) == text  // "pasteboard content was not updated" check
    pb.clearContents()
    for item in saved {
        let restore = NSPasteboardItem()
        for (type, data) in item { restore.setData(data, forType: type) }
        pb.writeObjects([restore])
    }
    return ok
}

func insertAndVerify(_ text: String) -> (path: String, verdict: String) {
    let before = focusedElement().flatMap(axValue)
    var path = "ax"
    var ok = insertViaAX(text)
    Thread.sleep(forTimeInterval: 0.15)
    var after = focusedElement().flatMap(axValue)
    var verified = after?.contains(text) ?? false
    // AX set can "succeed" yet insert nothing (web content); verify, then fall back.
    if !verified {
        path = "pasteboard"
        ok = pasteViaClipboard(text)
        Thread.sleep(forTimeInterval: 0.15)
        after = focusedElement().flatMap(axValue)
        verified = after?.contains(text) ?? false
    }
    let verdict = verified ? "verified_before_after" : (ok ? "unverified" : "failed")
    trace(["text": text, "lang": lang, "insert_path": path, "verdict": verdict,
           "before_len": before?.count ?? -1, "after_len": after?.count ?? -1,
           "ax_trusted": AXIsProcessTrusted(), "focused_element": focusedElement() != nil])
    return (path, verdict)
}

// MARK: - Audio capture

final class Recorder {
    private let engine = AVAudioEngine()
    private var samples: [Float] = []
    private let lock = NSLock()
    private(set) var running = false
    private static let levelLock = NSLock()
    private static var _level: Float = 0
    static var level: Float {
        levelLock.lock(); defer { levelLock.unlock() }
        return _level
    }
    private static func publish(_ v: Float) {
        levelLock.lock(); _level = v; levelLock.unlock()
    }

    func start() {
        guard !running else { return }
        trace(["event": "rec_start_begin"])
        let input = engine.inputNode
        let inFormat = input.outputFormat(forBus: 0)
        trace(["event": "rec_format", "sr": inFormat.sampleRate, "ch": inFormat.channelCount])
        samples = []
        // Direct resample: AVAudioConverter's per-callback input-block pattern
        // returned 0 frames here; deterministic decimation/interp is simpler.
        input.installTap(onBus: 0, bufferSize: 4096, format: inFormat) { [weak self] buffer, _ in
            guard let self, let ch = buffer.floatChannelData?[0] else { return }
            let n = Int(buffer.frameLength)
            let ratio = inFormat.sampleRate / 16000.0
            var out: [Float] = []
            out.reserveCapacity(Int(Double(n) / ratio) + 1)
            if abs(ratio - 3.0) < 0.01 {
                var i = 0
                while i + 2 < n {
                    out.append((ch[i] + ch[i + 1] + ch[i + 2]) / 3.0)
                    i += 3
                }
            } else {
                let count = Int(Double(n) / ratio)
                for j in 0..<count {
                    let pos = Double(j) * ratio
                    let i0 = Int(pos)
                    guard i0 + 1 < n else { break }
                    let frac = Float(pos - Double(i0))
                    out.append(ch[i0] * (1 - frac) + ch[i0 + 1] * frac)
                }
            }
            let rms = out.isEmpty ? 0 : (out.reduce(0) { $0 + $1 * $1 } / Float(out.count)).squareRoot()
            Recorder.publish(rms)
            self.lock.lock()
            self.samples.append(contentsOf: out)
            self.lock.unlock()
        }
        do { try engine.start(); running = true; trace(["event": "rec_started"]) } catch {
            trace(["event": "audio_start_failed", "error": "\(error)"])
        }
    }

    func stop() -> [Float] {
        guard running else { return [] }
        engine.inputNode.removeTap(onBus: 0)
        engine.stop()
        running = false
        lock.lock()
        let out = samples
        lock.unlock()
        trace(["event": "rec_stop", "samples": out.count])
        return out
    }
}

func wavData(_ samples: [Float]) -> Data {
    var data = Data()
    let n = samples.count
    func u32(_ v: UInt32) { withUnsafeBytes(of: v.littleEndian) { data.append(contentsOf: $0) } }
    func u16(_ v: UInt16) { withUnsafeBytes(of: v.littleEndian) { data.append(contentsOf: $0) } }
    data.append(contentsOf: Array("RIFF".utf8)); u32(UInt32(36 + n * 2))
    data.append(contentsOf: Array("WAVEfmt ".utf8)); u32(16); u16(1); u16(1)
    u32(16000); u32(32000); u16(2); u16(16)
    data.append(contentsOf: Array("data".utf8)); u32(UInt32(n * 2))
    for s in samples {
        let clamped = max(-1.0, min(1.0, s))
        withUnsafeBytes(of: Int16(clamped * 32767).littleEndian) { data.append(contentsOf: $0) }
    }
    return data
}

// MARK: - Local ASR via server

func transcribe(_ wav: Data) -> String? {
    let boundary = "----notetakerspike"
    var body = Data()
    body.append(Data("--\(boundary)\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.wav\"\r\nContent-Type: audio/wav\r\n\r\n".utf8))
    body.append(wav)
    body.append(Data("\r\n--\(boundary)\r\nContent-Disposition: form-data; name=\"lang\"\r\n\r\n\(lang)\r\n--\(boundary)--\r\n".utf8))
    var request = URLRequest(url: URL(string: serverURL + "/api/quick")!)
    request.httpMethod = "POST"
    request.setValue("multipart/form-data; boundary=\(boundary)", forHTTPHeaderField: "Content-Type")
    request.httpBody = body
    let sema = DispatchSemaphore(value: 0)
    var text: String?
    URLSession.shared.dataTask(with: request) { data, resp, err in
        if let data, let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            text = obj["text"] as? String
        }
        if text == nil {
            trace(["event": "asr_http_error", "status": (resp as? HTTPURLResponse)?.statusCode ?? -1,
                   "error": err?.localizedDescription ?? "", "body": String(data: data ?? Data(), encoding: .utf8)?.prefix(200).description ?? ""])
        }
        sema.signal()
    }.resume()
    _ = sema.wait(timeout: .now() + 60)
    return text
}

// Split long recordings at pauses into <= maxSeconds chunks: /api/quick caps at
// 20 s and the model degrades past ~30-45 s in a single pass.
func splitSamples(_ samples: [Float], maxSeconds: Double = 19.0) -> [[Float]] {
    let sr = 16000.0
    let total = Double(samples.count) / sr
    if total <= maxSeconds { return [samples] }
    let frame = 320  // 0.02 s
    let m = samples.count / frame
    var energy = [Float](repeating: 0, count: m)
    for f in 0..<m {
        var sum: Float = 0
        for i in (f * frame)..<((f + 1) * frame) { sum += samples[i] * samples[i] }
        energy[f] = (sum / Float(frame)).squareRoot()
    }
    let thr = max((energy.max() ?? 0) * 0.02, 0.0001)
    var cuts: [Double] = []
    var i = 0
    while i < m {
        if energy[i] < thr {
            var j = i
            while j < m && energy[j] < thr { j += 1 }
            if Double(j - i) * 0.02 >= 0.25 { cuts.append(Double(i + j) / 2 * 0.02) }
            i = j
        } else { i += 1 }
    }
    var pieces: [[Float]] = []
    var start = 0.0
    while total - start > maxSeconds {
        let limit = start + maxSeconds
        let cand = cuts.filter { $0 > start + 1.0 && $0 <= limit }
        let cut = cand.last ?? limit
        pieces.append(Array(samples[Int(start * sr)..<Int(cut * sr)]))
        start = cut
    }
    pieces.append(Array(samples[Int(start * sr)...]))
    return pieces.filter { $0.count >= 4800 }
}

// LLM cleanup (server decides if it's on). Any failure -> the exact recognized words.
func cleanup(_ text: String, app: String) -> (text: String, ms: Int) {
    var request = URLRequest(url: URL(string: serverURL + "/api/dictation/cleanup")!)
    request.httpMethod = "POST"
    request.setValue("application/json", forHTTPHeaderField: "Content-Type")
    request.httpBody = try? JSONSerialization.data(withJSONObject: ["text": text, "app": app])
    request.timeoutInterval = 20
    let sema = DispatchSemaphore(value: 0)
    var result = (text: text, ms: 0)
    URLSession.shared.dataTask(with: request) { data, _, err in
        if let data, let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           let cleaned = obj["text"] as? String, !cleaned.isEmpty {
            result = (cleaned, obj["ms"] as? Int ?? 0)
            if let e = obj["error"] as? String, !e.isEmpty { trace(["event": "cleanup_fallback", "error": e]) }
        } else {
            trace(["event": "cleanup_http_error", "error": err?.localizedDescription ?? ""])
        }
        sema.signal()
    }.resume()
    _ = sema.wait(timeout: .now() + 22)
    return result
}

/// Tell the app a dictation is being transcribed, so the Library shows it straight away.
func postDictationEvent(_ path: String, _ body: [String: Any] = [:]) {
    var r = URLRequest(url: URL(string: serverURL + path)!)
    r.httpMethod = "POST"
    r.setValue("application/json", forHTTPHeaderField: "Content-Type")
    r.httpBody = try? JSONSerialization.data(withJSONObject: body)
    r.timeoutInterval = 3
    URLSession.shared.dataTask(with: r).resume()
}

func postHistory(wav: Data, text: String, verdict: String, insertPath: String, asrMs: Int,
                 raw: String = "", app: String = "", cleanupMs: Int = 0, dictationID: String = "") {
    let boundary = "----notetakerhist"
    var body = Data()
    body.append(Data("--\(boundary)\r\nContent-Disposition: form-data; name=\"file\"; filename=\"d.wav\"\r\nContent-Type: audio/wav\r\n\r\n".utf8))
    body.append(wav)
    for (key, value) in [("lang", lang), ("text", text), ("verdict", verdict),
                         ("insert_path", insertPath), ("asr_ms", String(asrMs)),
                         ("source", "dictation"), ("raw", raw), ("app_name", app),
                         ("cleanup_ms", String(cleanupMs)), ("dictation_id", dictationID)] {
        body.append(Data("\r\n--\(boundary)\r\nContent-Disposition: form-data; name=\"\(key)\"\r\n\r\n\(value)".utf8))
    }
    body.append(Data("\r\n--\(boundary)--\r\n".utf8))
    var request = URLRequest(url: URL(string: serverURL + "/api/history")!)
    request.httpMethod = "POST"
    request.setValue("multipart/form-data; boundary=\(boundary)", forHTTPHeaderField: "Content-Type")
    request.httpBody = body
    let sema = DispatchSemaphore(value: 0)
    URLSession.shared.dataTask(with: request) { _, _, _ in sema.signal() }.resume()
    _ = sema.wait(timeout: .now() + 15)
}

/// The app with keyboard focus, i.e. where the text will be typed. Asks Accessibility, because
/// NSWorkspace.frontmostApplication goes stale off the main thread (it named "Code" for Slack).
func focusedAppName() -> String {
    var app: CFTypeRef?
    var pid: pid_t = 0
    if AXUIElementCopyAttributeValue(AXUIElementCreateSystemWide(), kAXFocusedApplicationAttribute as CFString, &app) == .success,
       let app, CFGetTypeID(app) == AXUIElementGetTypeID(), AXUIElementGetPid(app as! AXUIElement, &pid) == .success,
       let name = NSRunningApplication(processIdentifier: pid)?.localizedName {
        return name
    }
    return NSWorkspace.shared.frontmostApplication?.localizedName ?? ""
}

/// Returns a short message for the pill when the user needs to know something.
@discardableResult
func dictateOnce(recorder: Recorder) -> String? {
    // The pill never takes focus, so the focused app is still where the text will go.
    let targetApp = focusedAppName()
    let samples = recorder.stop()
    guard samples.count >= 8000 else {
        trace(["event": "too_short", "samples": samples.count])
        return nil
    }
    let rms = (samples.reduce(0) { $0 + $1 * $1 } / Float(samples.count)).squareRoot()
    guard rms >= 0.004 else {
        trace(["event": "silence_skipped", "samples": samples.count, "rms": rms])
        return nil
    }
    let wav = wavData(samples)
    let dictationID = String(UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased().prefix(12))
    postDictationEvent("/api/dictation/start", ["id": dictationID, "seconds": Double(samples.count) / 16000, "app": targetApp])
    let t0 = Date()
    let chunks = splitSamples(samples)
    let texts = chunks.compactMap { transcribe(wavData($0)) }.filter { !$0.isEmpty }
    let text = texts.joined(separator: " ")
    guard !text.isEmpty else {
        trace(["event": "asr_empty", "samples": samples.count, "chunks": chunks.count])
        postDictationEvent("/api/dictation/\(dictationID)/cancel")
        return "No speech recognized"
    }
    let asrMs = Int(Date().timeIntervalSince(t0) * 1000)
    let (final, cleanupMs) = cleanup(text, app: targetApp)
    let (path, verdict) = insertAndVerify(final)
    trace(["event": "dictation", "asr_ms": asrMs, "cleanup_ms": cleanupMs, "app": targetApp,
           "insert_path": path, "verdict": verdict, "text": final, "raw": text])
    postHistory(wav: wav, text: final, verdict: verdict, insertPath: path, asrMs: asrMs,
                raw: text, app: targetApp, cleanupMs: cleanupMs, dictationID: dictationID)
    // Typing couldn't be confirmed (some apps hide their text from Accessibility, or Kiroku isn't
    // allowed yet): leave the text on the clipboard so it's never lost, and say so.
    guard verdict != "verified_before_after" else { return nil }
    let pb = NSPasteboard.general
    pb.clearContents()
    pb.setString(final, forType: .string)
    return AXIsProcessTrusted() ? "Copied — press ⌘V if it didn't appear"
                                : "Copied — press ⌘V · allow Accessibility so Kiroku can type for you"
}

// MARK: - Modes

func check() {
    let trusted = axTrusted()
    let front = NSWorkspace.shared.frontmostApplication?.localizedName ?? "?"
    var server = "unreachable"
    let sema = DispatchSemaphore(value: 0)
    URLSession.shared.dataTask(with: URL(string: serverURL + "/api/health")!) { data, _, _ in
        if let data, let s = String(data: data, encoding: .utf8) { server = s }
        sema.signal()
    }.resume()
    _ = sema.wait(timeout: .now() + 5)
    print("accessibility_trusted=\(trusted) frontmost=\(front) server=\(server)")
    if !trusted {
        print("Grant Accessibility to this binary: System Settings > Privacy & Security > Accessibility > add \(CommandLine.arguments[0])")
    }
}

func selftest() {
    let tmp = FileManager.default.temporaryDirectory.appendingPathComponent("notetaker-spike.txt")
    try? "spike baseline\n".write(to: tmp, atomically: true, encoding: .utf8)
    let config = NSWorkspace.OpenConfiguration()
    let sema = DispatchSemaphore(value: 0)
    NSWorkspace.shared.openApplication(at: URL(fileURLWithPath: "/System/Applications/TextEdit.app"),
                                       configuration: config) { _, _ in sema.signal() }
    _ = sema.wait(timeout: .now() + 10)
    NSWorkspace.shared.open(tmp)
    Thread.sleep(forTimeInterval: 1.5)
    let marker = " [notetaker-spike-ok]"
    let (path, verdict) = insertAndVerify(marker)
    print("selftest insert_path=\(path) verdict=\(verdict) (doc left open for inspection: \(tmp.path))")
}

// MARK: - Hold-to-talk hotkey (Carbon: no event tap needed for registration)

let recorder = Recorder()
let nsApp = NSApplication.shared
nsApp.setActivationPolicy(.accessory)

// Menu-bar indicator: idle / listening / processing, always visible.
let statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
statusItem.button?.title = "🎙"
statusItem.button?.toolTip = "Kiroku"
// The app's window can be closed while Kiroku keeps running; this menu brings it back or quits.
final class AppMenu: NSObject {
    @objc func openApp() { post("/api/app/show") }
    @objc func quitApp() { post("/api/app/quit", orQuitSelf: true) }
    func post(_ path: String, orQuitSelf: Bool = false) {
        var r = URLRequest(url: URL(string: serverURL + path)!)
        r.httpMethod = "POST"
        r.timeoutInterval = 3
        URLSession.shared.dataTask(with: r) { _, _, err in  // app not reachable: at least stop the helper
            if err != nil && orQuitSelf { DispatchQueue.main.async { NSApp.terminate(nil) } }
        }.resume()
    }
}
let appMenu = AppMenu()
let statusMenu = NSMenu()
let openItem = NSMenuItem(title: "Open Kiroku", action: #selector(AppMenu.openApp), keyEquivalent: "o")
openItem.target = appMenu
statusMenu.addItem(openItem)
statusMenu.addItem(.separator())
statusMenu.addItem(NSMenuItem(title: "Dictate: hold ⌥Space (hold 3 s to keep listening, press again to stop)",
                              action: nil, keyEquivalent: ""))
statusMenu.addItem(.separator())
let quitItem = NSMenuItem(title: "Quit Kiroku", action: #selector(AppMenu.quitApp), keyEquivalent: "q")
quitItem.target = appMenu
statusMenu.addItem(quitItem)
statusItem.menu = statusMenu
func setStatus(_ emoji: String) { statusItem.button?.title = emoji }

// Floating pill: non-activating panel, visible only while active, live level meter.
final class PillView: NSView {
    var level: Float = 0
    var text: String = ""
    var processing = false
    override func draw(_ dirtyRect: NSRect) {
        let path = NSBezierPath(roundedRect: bounds, xRadius: 22, yRadius: 22)
        NSColor.black.withAlphaComponent(0.78).setFill()
        path.fill()
        let attrs: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 13, weight: .medium),
            .foregroundColor: NSColor.white,
        ]
        (text as NSString).draw(at: NSPoint(x: 16, y: 14), withAttributes: attrs)
        let bars = 10
        let x0 = bounds.width - 16 - CGFloat(bars) * 7
        for i in 0..<bars {
            let shape = 0.55 + 0.45 * sin(Double(i) * 1.7 + Date().timeIntervalSinceReferenceDate * 6)
            let h = 4 + CGFloat(min(1.0, level * 6)) * 24 * CGFloat(shape)
            let bar = NSBezierPath(roundedRect: NSRect(x: x0 + CGFloat(i) * 7, y: (bounds.height - h) / 2,
                                                      width: 4, height: h), xRadius: 2, yRadius: 2)
            (processing ? NSColor.systemOrange : NSColor.systemGreen).setFill()
            bar.fill()
        }
    }
}

let pillView = PillView(frame: NSRect(x: 0, y: 0, width: 340, height: 44))
let pillPanel: NSPanel = {
    let p = NSPanel(contentRect: pillView.frame, styleMask: [.borderless, .nonactivatingPanel],
                    backing: .buffered, defer: false)
    p.level = .floating
    p.isFloatingPanel = true
    p.hidesOnDeactivate = false
    p.ignoresMouseEvents = true
    p.backgroundColor = .clear
    p.isOpaque = false
    p.hasShadow = true
    p.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
    p.contentView = pillView
    return p
}()
func pillUpdate(_ text: String?, processing: Bool = false) {
    guard let text else {
        pillPanel.orderOut(nil)
        return
    }
    pillView.text = text
    pillView.processing = processing
    if let screen = NSScreen.main {
        let f = screen.visibleFrame
        pillPanel.setFrameOrigin(NSPoint(x: f.midX - 170, y: f.maxY - 70))
    }
    pillPanel.orderFrontRegardless()
}
Timer.scheduledTimer(withTimeInterval: 0.06, repeats: true) { _ in
    guard pillPanel.isVisible else { return }
    pillView.level = max(Recorder.level, pillView.level * 0.8)
    pillView.needsDisplay = true
}

// Persistent floating button: an original chibi mascot. Click = latch start, click again =
// stop + insert. 28 px idle, springs to 44 px on hover with manga speed lines. Draggable;
// position persisted. Non-activating so clicks never steal focus from the text field.
final class FloatButtonView: NSView {
    var state = "idle" { didSet { needsDisplay = true } }
    var onClick: (() -> Void)?
    private var dragOrigin: NSPoint?
    private var moved = false
    private var size: CGFloat = 28, target: CGFloat = 28, velocity: CGFloat = 0
    private var burst: CGFloat = 0      // speed-line burst, 1 -> 0 after hover starts
    private var blink: CGFloat = 0      // 1 = eyes closed
    private var tick = 0
    static let idleSize: CGFloat = 28, hoverSize: CGFloat = 44

    override init(frame: NSRect) {
        super.init(frame: frame)
        addTrackingArea(NSTrackingArea(rect: .zero, options: [.mouseEnteredAndExited, .activeAlways, .inVisibleRect],
                                       owner: self, userInfo: nil))
        Timer.scheduledTimer(withTimeInterval: 1.0 / 60, repeats: true) { [weak self] _ in self?.step() }
    }
    required init?(coder: NSCoder) { fatalError() }

    override func mouseEntered(with event: NSEvent) { target = Self.hoverSize; burst = 1; toolTip = "Click to dictate" }
    override func mouseExited(with event: NSEvent) { target = Self.idleSize }

    private func step() {
        // Spring toward the target size: a little overshoot reads as a "pop".
        let force = (target - size) * 0.22
        velocity = (velocity + force) * 0.72
        size += velocity
        burst = max(0, burst - 0.035)
        tick += 1
        if state == "idle" { blink = (tick % 240) < 7 ? 1 : 0 } else { blink = 0 }
        if abs(velocity) > 0.01 || burst > 0 || state != "idle" || tick % 240 < 8 { needsDisplay = true }
    }

    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
    override func mouseDown(with event: NSEvent) { dragOrigin = event.locationInWindow; moved = false }
    override func mouseDragged(with event: NSEvent) {
        guard let win = window, let start = dragOrigin else { return }
        let cur = event.locationInWindow
        let dx = cur.x - start.x, dy = cur.y - start.y
        if abs(dx) > 3 || abs(dy) > 3 { moved = true }
        if moved { var o = win.frame.origin; o.x += dx; o.y += dy; win.setFrameOrigin(o) }
    }
    override func mouseUp(with event: NSEvent) {
        if moved {
            if let win = window { keepOnScreen(win) }
            UserDefaults.standard.set(Double(window?.frame.origin.x ?? 0), forKey: "floatX")
            UserDefaults.standard.set(Double(window?.frame.origin.y ?? 0), forKey: "floatY")
        } else {
            onClick?()
        }
        dragOrigin = nil
    }

    override func draw(_ dirtyRect: NSRect) {
        let ink = NSColor(calibratedRed: 0.10, green: 0.09, blue: 0.08, alpha: 1)
        let paper = NSColor(calibratedRed: 0.98, green: 0.97, blue: 0.94, alpha: 1)
        let red = NSColor(calibratedRed: 0.82, green: 0.23, blue: 0.16, alpha: 1)
        let c = NSPoint(x: bounds.midX, y: bounds.midY)
        let r = size / 2
        let listening = state == "latched" || state == "holding" || state == "listening"
        let processing = state == "processing"

        // Manga speed lines: a burst on hover, a steady ring while listening.
        let lineAlpha = listening ? 0.55 : burst
        if lineAlpha > 0.01 {
            ink.withAlphaComponent(lineAlpha).setStroke()
            for i in 0..<16 {
                let a = CGFloat(i) / 16 * .pi * 2 + (listening ? CGFloat(tick) * 0.01 : 0)
                let inner = r + 3, outer = r + 3 + (i % 2 == 0 ? 7 : 4) * (listening ? 1 : burst)
                let path = NSBezierPath()
                path.move(to: NSPoint(x: c.x + cos(a) * inner, y: c.y + sin(a) * inner))
                path.line(to: NSPoint(x: c.x + cos(a) * outer, y: c.y + sin(a) * outer))
                path.lineWidth = 1.4
                path.stroke()
            }
        }
        // Face with ink outline and a hard offset shadow (manga panel style).
        let face = NSRect(x: c.x - r, y: c.y - r, width: r * 2, height: r * 2)
        ink.setFill(); NSBezierPath(ovalIn: face.offsetBy(dx: 1.5, dy: -1.5)).fill()
        (listening ? NSColor(calibratedRed: 1, green: 0.93, blue: 0.9, alpha: 1) : paper).setFill()
        let faceP = NSBezierPath(ovalIn: face); faceP.fill()
        ink.setStroke(); faceP.lineWidth = max(1.5, r * 0.09); faceP.stroke()
        // Red hanko headband.
        red.setFill()
        let band = NSBezierPath(rect: NSRect(x: c.x - r * 0.95, y: c.y + r * 0.42, width: r * 1.9, height: r * 0.2))
        NSGraphicsContext.saveGraphicsState(); faceP.addClip(); band.fill(); NSGraphicsContext.restoreGraphicsState()
        // Eyes.
        ink.setFill(); ink.setStroke()
        let ey = c.y + r * 0.08, ex = r * 0.36, es = max(1.6, r * 0.16)
        for sx in [-1.0, 1.0] as [CGFloat] {
            let ec = NSPoint(x: c.x + sx * ex, y: ey)
            if processing || blink > 0.5 {
                let l = NSBezierPath(); l.move(to: NSPoint(x: ec.x - es, y: ec.y)); l.line(to: NSPoint(x: ec.x + es, y: ec.y))
                l.lineWidth = max(1.2, r * 0.08); l.stroke()
            } else {
                NSBezierPath(ovalIn: NSRect(x: ec.x - es / 2, y: ec.y - es * 0.6, width: es, height: es * 1.2)).fill()
                paper.setFill()
                NSBezierPath(ovalIn: NSRect(x: ec.x - es * 0.1, y: ec.y, width: es * 0.35, height: es * 0.35)).fill()
                ink.setFill()
            }
        }
        // Blush.
        NSColor(calibratedRed: 0.95, green: 0.55, blue: 0.55, alpha: 0.55).setFill()
        for sx in [-1.0, 1.0] as [CGFloat] {
            NSBezierPath(ovalIn: NSRect(x: c.x + sx * r * 0.58 - r * 0.14, y: c.y - r * 0.2, width: r * 0.28, height: r * 0.14)).fill()
        }
        // Mouth: smile idle, opens with your voice while listening, small "o" while processing.
        let my = c.y - r * 0.3
        if listening {
            let open = max(0.12, min(1, CGFloat(Recorder.level) * 14)) * r * 0.32
            ink.setFill()
            NSBezierPath(ovalIn: NSRect(x: c.x - r * 0.16, y: my - open / 2, width: r * 0.32, height: max(2, open))).fill()
        } else if processing {
            NSBezierPath(ovalIn: NSRect(x: c.x - r * 0.07, y: my - r * 0.06, width: r * 0.14, height: r * 0.12)).stroke()
            // Sweat drop.
            NSColor(calibratedRed: 0.45, green: 0.7, blue: 0.95, alpha: 1).setFill()
            NSBezierPath(ovalIn: NSRect(x: c.x + r * 0.62, y: c.y + r * 0.1, width: r * 0.2, height: r * 0.28)).fill()
        } else {
            let smile = NSBezierPath()
            smile.appendArc(withCenter: NSPoint(x: c.x, y: my + r * 0.08), radius: r * 0.16, startAngle: 200, endAngle: 340)
            smile.lineWidth = max(1.2, r * 0.07); smile.stroke()
        }
    }
}

// Fixed 64 pt panel so the button can grow on hover without moving.
let floatView = FloatButtonView(frame: NSRect(x: 0, y: 0, width: 64, height: 64))
let floatPanel: NSPanel = {
    let p = NSPanel(contentRect: floatView.frame, styleMask: [.borderless, .nonactivatingPanel],
                    backing: .buffered, defer: false)
    p.level = .floating
    p.isFloatingPanel = true
    p.hidesOnDeactivate = false
    p.backgroundColor = .clear
    p.isOpaque = false
    p.hasShadow = false  // the mascot draws its own ink shadow
    p.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
    p.contentView = floatView
    p.ignoresMouseEvents = false
    return p
}()
floatView.onClick = {
    if dictationState == "idle" {
        recorder.start()
        dictationState = "latched"
        setStatus("🔴")
        pillUpdate("latched — click or hotkey to stop")
        floatView.state = "latched"
        trace(["event": "float_start"])
        print("latched via floating button; click again or press hotkey to stop")
    } else if dictationState == "latched" {
        trace(["event": "float_stop"])
        finalizeDictation()
    }
}
// Keep the floating face fully inside the visible area (never behind the Dock or menu bar).
func keepOnScreen(_ win: NSWindow) {
    let f = win.frame
    let screen = NSScreen.screens.first { $0.visibleFrame.intersects(f) } ?? NSScreen.main
    guard let v = screen?.visibleFrame else { return }
    let o = NSPoint(x: min(max(f.minX, v.minX + 8), v.maxX - f.width - 8),
                    y: min(max(f.minY, v.minY + 8), v.maxY - f.height - 8))
    if o != f.origin { win.setFrameOrigin(o) }
}
let floatX = UserDefaults.standard.object(forKey: "floatX") as? Double
    ?? Double((NSScreen.main?.visibleFrame.maxX ?? 1200) - 90)
let floatY = UserDefaults.standard.object(forKey: "floatY") as? Double
    ?? Double((NSScreen.main?.visibleFrame.minY ?? 0) + 120)
floatPanel.setFrameOrigin(NSPoint(x: floatX, y: floatY))
keepOnScreen(floatPanel)
floatPanel.orderFrontRegardless()
// Displays come and go (lid closed, monitor unplugged, Dock resized): pull the face back into view.
NotificationCenter.default.addObserver(forName: NSApplication.didChangeScreenParametersNotification, object: nil, queue: .main) { _ in
    keepOnScreen(floatPanel)
}

// Dictation state machine: idle -> holding -> (latched | processing) -> idle.
var dictationState = "idle"
var pressStart = Date()
let latchSeconds = Double(ProcessInfo.processInfo.environment["NOTETAKER_LATCH_SECONDS"] ?? "3") ?? 3.0
func finalizeDictation() {
    dictationState = "processing"
    setStatus("⏳")
    pillUpdate("transcribing…", processing: true)
    floatView.state = "processing"
    DispatchQueue.global().async {
        let notice = dictateOnce(recorder: recorder)
        DispatchQueue.main.async {
            dictationState = "idle"
            setStatus("🎙")
            floatView.state = "idle"
            if let notice {
                pillUpdate(notice)
                DispatchQueue.main.asyncAfter(deadline: .now() + 4) { if dictationState == "idle" { pillUpdate(nil) } }
            } else {
                pillUpdate(nil)
            }
        }
    }
}

var hotKeyRef: EventHotKeyRef?
let hotKeyID = EventHotKeyID(signature: OSType(0x4E544B52), id: 1)  // "NTKR"
var specs = [EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyPressed)),
             EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyReleased))]
InstallEventHandler(GetApplicationEventTarget(), { _, event, _ -> OSStatus in
    guard let event else { return noErr }
    let kind = GetEventKind(event)
    trace(["event": "hotkey", "kind": kind == UInt32(kEventHotKeyPressed) ? "pressed" : "released",
           "state": dictationState])
    if kind == UInt32(kEventHotKeyPressed) {
        if dictationState == "latched" {
            finalizeDictation()
        } else if dictationState == "idle" {
            recorder.start()
            pressStart = Date()
            dictationState = "holding"
            setStatus("🔴")
            pillUpdate("listening… release to insert")
            floatView.state = "holding"
            print("recording… release to dictate, or keep holding ≥3s to latch")
        }
    } else if kind == UInt32(kEventHotKeyReleased) {
        if dictationState == "holding" {
            let held = Date().timeIntervalSince(pressStart)
            if held >= latchSeconds {
                dictationState = "latched"
                trace(["event": "latched", "held_s": held])
                pillUpdate("latched — press hotkey to stop")
                floatView.state = "latched"
                print("latched: keep speaking; press the hotkey again to stop and insert")
            } else {
                finalizeDictation()
            }
        }
    }
    return noErr
}, 2, &specs, nil, nil)
let hotkeyChoice = ProcessInfo.processInfo.environment["NOTETAKER_HOTKEY"] ?? "option-space"
let (hkCode, hkMods): (UInt32, UInt32) = switch hotkeyChoice {
case "option-d": (UInt32(kVK_ANSI_D), UInt32(optionKey))
case "ctrl-option-space": (UInt32(kVK_Space), UInt32(controlKey | optionKey))
default: (UInt32(kVK_Space), UInt32(optionKey))
}
let regStatus = RegisterEventHotKey(hkCode, hkMods, hotKeyID, GetApplicationEventTarget(), 0, &hotKeyRef)
trace(["event": "hotkey_register", "choice": hotkeyChoice, "status": regStatus, "ref_nil": hotKeyRef == nil])

let args = CommandLine.arguments
if args.contains("--check") { check(); exit(0) }
if args.contains("--selftest") { selftest(); exit(0) }
if args.contains("--press") {
    // Self-test of event dispatch: post the hotkey chord to ourselves.
    DispatchQueue.global().async {
        Thread.sleep(forTimeInterval: 0.5)
        let src = CGEventSource(stateID: .combinedSessionState)
        let down = CGEvent(keyboardEventSource: src, virtualKey: CGKeyCode(kVK_Space), keyDown: true)
        let up = CGEvent(keyboardEventSource: src, virtualKey: CGKeyCode(kVK_Space), keyDown: false)
        down?.flags = .maskAlternate
        up?.flags = .maskAlternate
        down?.post(tap: .cghidEventTap)
        Thread.sleep(forTimeInterval: 1.2)  // < latch threshold: push-to-talk path
        up?.post(tap: .cghidEventTap)
        Thread.sleep(forTimeInterval: 2.0)
        exit(0)
    }
}
if !axTrusted() {
    print("Accessibility not trusted; run --check for instructions. Hotkey registered but insertion will fail safely.")
}
trace(["event": "helper_start", "ax_trusted": AXIsProcessTrusted(), "bundle": Bundle.main.bundlePath])
if !args.contains("--check") && !args.contains("--selftest") {
    let micSema = DispatchSemaphore(value: 0)
    AVCaptureDevice.requestAccess(for: .audio) { granted in
        trace(["event": "mic_permission", "granted": granted])
        micSema.signal()
    }
    _ = micSema.wait(timeout: .now() + 60)
}
print("NotetakerHelper running: hold <3s = push-to-talk, hold ≥3s = latch, press again = stop (lang=\(lang), server=\(serverURL)).")
// Quit when the parent Notetaker app goes away (Cmd+Q kills it without cleanup).
let startParent = getppid()
if startParent > 1 {
    Timer.scheduledTimer(withTimeInterval: 2, repeats: true) { _ in
        if getppid() != startParent { exit(0) }
    }
}
// NSApplication's run loop integrates the Carbon event dispatcher.
listenForCommands()  // meeting-start / meeting-stop from the Kiroku app
nsApp.run()
