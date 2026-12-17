import AppKit
import AVFoundation
import CoreMedia
import Metal
import ScreenCaptureKit
import UniformTypeIdentifiers

func settings(_ section: String) {
    if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?\(section)") {
        NSWorkspace.shared.open(url)
    }
}

func requestAccessibility() -> Bool {
    AXIsProcessTrustedWithOptions(
        [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary
    )
}

func finderVersion() throws -> String {
    let script = NSAppleScript(source: "tell application id \"com.apple.finder\" to get version")
    var details: NSDictionary?
    guard let version = script?.executeAndReturnError(&details).stringValue else {
        throw Failure.message("Finder 自动化请求失败（\(details?[NSAppleScript.errorNumber] ?? "未知错误")）")
    }
    return version
}

enum Failure: Error {
    case message(String)
}

func verifyMetal() throws -> String {
    guard let device = MTLCreateSystemDefaultDevice(), let queue = device.makeCommandQueue(),
          let buffer = device.makeBuffer(length: 4, options: .storageModeShared),
          let command = queue.makeCommandBuffer(), let encoder = command.makeComputeCommandEncoder() else {
        throw Failure.message("Metal 资源不可用")
    }
    let shader = """
    #include <metal_stdlib>
    using namespace metal;
    kernel void check(device uint *output [[buffer(0)]]) { output[0] = 12u * 3u + 10u; }
    """
    let library = try device.makeLibrary(source: shader, options: nil)
    guard let kernel = library.makeFunction(name: "check") else {
        throw Failure.message("Metal 内核不可用")
    }
    encoder.setComputePipelineState(try device.makeComputePipelineState(function: kernel))
    encoder.setBuffer(buffer, offset: 0, index: 0)
    let one = MTLSize(width: 1, height: 1, depth: 1)
    encoder.dispatchThreads(one, threadsPerThreadgroup: one)
    encoder.endEncoding()
    command.commit()
    command.waitUntilCompleted()
    guard command.status == .completed, buffer.contents().load(as: UInt32.self) == 46 else {
        throw Failure.message("Metal 计算校验失败")
    }
    return "\(device.name): 46"
}

func renderSample(to url: URL) async throws {
    let width = 320, height = 180
    let writer = try AVAssetWriter(outputURL: url, fileType: .mp4)
    let input = AVAssetWriterInput(mediaType: .video, outputSettings: [
        AVVideoCodecKey: AVVideoCodecType.h264, AVVideoWidthKey: width, AVVideoHeightKey: height
    ])
    let adaptor = AVAssetWriterInputPixelBufferAdaptor(assetWriterInput: input, sourcePixelBufferAttributes: [
        kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA,
        kCVPixelBufferWidthKey as String: width, kCVPixelBufferHeightKey as String: height
    ])
    guard writer.canAdd(input) else { throw Failure.message("无法添加 H.264 视频轨") }
    writer.add(input)
    guard writer.startWriting() else { throw writer.error ?? Failure.message("无法开始编码") }
    writer.startSession(atSourceTime: .zero)
    for index in 0..<24 {
        while !input.isReadyForMoreMediaData {
            guard writer.status == .writing else { throw writer.error ?? Failure.message("编码中断") }
            try await Task.sleep(nanoseconds: 5_000_000)
        }
        var pixel: CVPixelBuffer?
        guard let pool = adaptor.pixelBufferPool,
              CVPixelBufferPoolCreatePixelBuffer(nil, pool, &pixel) == kCVReturnSuccess,
              let pixel else { throw Failure.message("无法分配视频帧") }
        CVPixelBufferLockBaseAddress(pixel, [])
        if let bytes = CVPixelBufferGetBaseAddress(pixel) {
            for row in 0..<height {
                let colors = bytes.advanced(by: row * CVPixelBufferGetBytesPerRow(pixel))
                    .assumingMemoryBound(to: UInt32.self)
                for column in 0..<width {
                    let highlight = column >= index * 10 && column < index * 10 + 70
                    colors[column] = highlight ? 0xFF66CCAA : 0xFF203751
                }
            }
        }
        CVPixelBufferUnlockBaseAddress(pixel, [])
        guard adaptor.append(pixel, withPresentationTime: CMTime(value: Int64(index), timescale: 24)) else {
            throw writer.error ?? Failure.message("无法写入视频帧")
        }
    }
    input.markAsFinished()
    await writer.finishWriting()
    guard writer.status == .completed else { throw writer.error ?? Failure.message("视频编码失败") }
    let video = AVURLAsset(url: url)
    let tracks = try await video.loadTracks(withMediaType: .video)
    let duration = try await video.load(.duration).seconds
    guard tracks.count == 1, abs(duration - 1) < 0.05 else { throw Failure.message("视频回读校验失败") }
}

@available(macOS 14.0, *)
func verifyScreen() async throws -> String {
    guard CGPreflightScreenCaptureAccess() else { throw Failure.message("系统尚未授予屏幕录制权限") }
    let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
    guard let display = content.displays.first else { throw Failure.message("未检测到活动显示器") }
    let filter = SCContentFilter(display: display, excludingWindows: [])
    let config = SCStreamConfiguration()
    config.width = 64
    config.height = 64
    let image = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: config)
    return "已捕获 \(image.width)×\(image.height) 验证帧（仅内存）"
}

@MainActor
final class AuthorizationWindow: NSObject, NSApplicationDelegate {
    private var window: NSWindow?
    private let status = NSTextField(wrappingLabelWithString: "")
    private let goal = NSTextField(string: "")

    func applicationDidFinishLaunching(_ notification: Notification) {
        let app = NSApplication.shared
        app.setActivationPolicy(.regular)
        let stack = NSStackView()
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 13
        stack.translatesAutoresizingMaskIntoConstraints = false
        let title = NSTextField(labelWithString: "Independent Agent V1.1")
        title.font = .systemFont(ofSize: 25, weight: .semibold)
        let actions: [(String, Selector)] = [
            ("辅助功能设置", #selector(accessibility)),
            ("屏幕与系统音频录制设置", #selector(screen)),
            ("请求 Finder 自动化并验证", #selector(automation)),
            ("打开自动化设置", #selector(automationSettings)),
            ("打开 WireGuard", #selector(wireGuard)),
            ("刷新权限状态", #selector(refresh))
        ]
        stack.addArrangedSubview(title)
        goal.placeholderString = "例如：用计算器算 123 × 456"
        goal.widthAnchor.constraint(equalToConstant: 425).isActive = true
        stack.addArrangedSubview(goal)
        stack.addArrangedSubview(NSButton(title: "用现有 Hermes 模型解析并执行", target: self,
                                          action: #selector(submitGoal)))
        for (label, action) in actions {
            stack.addArrangedSubview(NSButton(title: label, target: self, action: action))
        }
        stack.addArrangedSubview(status)
        status.preferredMaxLayoutWidth = 450
        let content = NSView()
        content.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: content.leadingAnchor, constant: 26),
            stack.trailingAnchor.constraint(equalTo: content.trailingAnchor, constant: -26),
            stack.topAnchor.constraint(equalTo: content.topAnchor, constant: 24),
            stack.bottomAnchor.constraint(lessThanOrEqualTo: content.bottomAnchor, constant: -20)
        ])
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 500, height: 430),
                              styleMask: [.titled, .closable, .miniaturizable], backing: .buffered, defer: false)
        window.title = "Independent Agent 授权"
        window.contentView = content
        window.center()
        window.makeKeyAndOrderFront(nil)
        app.activate(ignoringOtherApps: true)
        self.window = window
        refresh()
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    @objc private func submitGoal() {
        let text = goal.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty, text.utf8.count <= 1500 else {
            status.stringValue = "请输入不超过 1500 字节的任务文字。"
            return
        }
        let entry = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/Independent Agent V1/agent")
        let task = Process()
        task.executableURL = entry
        task.arguments = ["submit", "automate", "--text", text]
        let output = Pipe()
        task.standardOutput = output
        task.terminationHandler = { process in
            let response = String(decoding: output.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
                .trimmingCharacters(in: .whitespacesAndNewlines)
            let accepted = process.terminationStatus == 0
            Task { @MainActor in
                self.status.stringValue = accepted ? "已进入后台队列：\(response)" : "提交失败，请核对后台服务。"
            }
        }
        do {
            try task.run()
            status.stringValue = "正在提交后台任务。"
        } catch {
            status.stringValue = "本机任务入口暂不可用。"
        }
    }

    @objc private func accessibility() {
        _ = requestAccessibility()
        settings("Privacy_Accessibility")
    }

    @objc private func screen() {
        if !CGPreflightScreenCaptureAccess() { _ = CGRequestScreenCaptureAccess() }
        settings("Privacy_ScreenCapture")
    }

    @objc private func automation() {
        Task.detached { @MainActor in
            do { self.status.stringValue = "Finder Apple Events 已通过（\(try finderVersion())）" }
            catch { self.status.stringValue = String(describing: error) }
        }
    }

    @objc private func automationSettings() { settings("Privacy_Automation") }

    @objc private func wireGuard() {
        let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: "com.wireguard.macos")
            ?? URL(string: "macappstore://apps.apple.com/app/id1451685025")
        if let url { NSWorkspace.shared.open(url) }
    }

    @objc private func refresh() {
        status.stringValue = """
        辅助功能：\(AXIsProcessTrusted() ? "已授权" : "待授权")
        屏幕录制：\(CGPreflightScreenCaptureAccess() ? "已授权" : "待授权")
        系统授权开关生效后可刷新，必要时重新打开本应用。
        """
    }
}

@main
struct Agent {
    @MainActor static func main() async {
        let args = Array(CommandLine.arguments.dropFirst())
        guard let action = args.first else {
            let app = NSApplication.shared
            let delegate = AuthorizationWindow()
            app.delegate = delegate
            withExtendedLifetime(delegate) { app.run() }
            return
        }
        do {
            switch action {
            case "metal":
                print(try verifyMetal())
            case "render":
                guard args.count == 2 else { throw Failure.message("缺少视频输出路径") }
                try await renderSample(to: URL(fileURLWithPath: args[1]))
                print("H.264 回读通过")
            case "desktop-flow":
                guard args.count == 2 else { throw Failure.message("缺少桌面流程文件") }
                try await runDesktopWorkflow(URL(fileURLWithPath: args[1]))
            case "textedit":
                guard args.count == 2 else { throw Failure.message("缺少 TextEdit 临时工作目录") }
                try await editTextWithTextEdit(in: URL(fileURLWithPath: args[1], isDirectory: true))
            case "desktop":
                print("accessibility=\(AXIsProcessTrusted()) screen=\(CGPreflightScreenCaptureAccess())")
                guard AXIsProcessTrusted() else { throw Failure.message("系统尚未授予辅助功能权限") }
                guard let finder = NSRunningApplication.runningApplications(withBundleIdentifier: "com.apple.finder").first else {
                    throw Failure.message("Finder 未运行")
                }
                let element = AXUIElementCreateApplication(finder.processIdentifier)
                var title: CFTypeRef?
                guard AXUIElementCopyAttributeValue(element, kAXTitleAttribute as CFString, &title) == .success else {
                    throw Failure.message("无法读取 Finder 辅助功能属性")
                }
                print("AX 已读取 Finder 应用标题")
                if #available(macOS 14.0, *) { print(try await verifyScreen()) }
            default:
                throw Failure.message("未知操作")
            }
        } catch {
            let message: String
            if case Failure.message(let description) = error {
                message = description
            } else {
                message = String(describing: error)
            }
            FileHandle.standardError.write(Data("\(message)\n".utf8))
            exit(1)
        }
    }
}
