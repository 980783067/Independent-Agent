import AppKit
import ApplicationServices

extension AXUIElement {
    func attribute<T>(_ name: String) -> T? {
        var result: CFTypeRef?
        guard AXUIElementCopyAttributeValue(self, name as CFString, &result) == .success else { return nil }
        return result as? T
    }

    func descendants() -> [AXUIElement] {
        var elements = [self]
        var index = 0
        while index < elements.count && index < 250 {
            let node = elements[index]
            elements.append(contentsOf: node.attribute(kAXChildrenAttribute) ?? [])
            index += 1
        }
        return Array(elements.prefix(250))
    }

    var documentURL: URL? {
        guard let address: String = attribute(kAXDocumentAttribute),
              let url = URL(string: address), url.isFileURL else { return nil }
        return url.standardizedFileURL.resolvingSymlinksInPath()
    }
}

func waitFor<T>(_ reason: String, attempts: Int = 50, body: () -> T?) async throws -> T {
    for _ in 0..<attempts {
        if let result = body() { return result }
        try await Task.sleep(for: .milliseconds(120))
    }
    throw Failure.message(reason)
}

private func sendTextEditKey(to pid: pid_t, key: CGKeyCode, unicode: String? = nil,
                             flags: CGEventFlags = []) throws {
    guard let down = CGEvent(keyboardEventSource: nil, virtualKey: key, keyDown: true),
          let up = CGEvent(keyboardEventSource: nil, virtualKey: key, keyDown: false) else {
        throw Failure.message("无法创建 TextEdit 输入事件")
    }
    for event in [down, up] {
        event.flags = flags
        if let unicode {
            let characters = Array(unicode.utf16)
            characters.withUnsafeBufferPointer { buffer in
                event.keyboardSetUnicodeString(stringLength: buffer.count, unicodeString: buffer.baseAddress)
            }
        }
        event.postToPid(pid)
    }
}

@MainActor
func editTextWithTextEdit(in directory: URL) async throws {
    let staging = directory.standardizedFileURL.resolvingSymlinksInPath()
    let allowedRoot = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Application Support/Independent Agent V1/tmp", isDirectory: true)
        .resolvingSymlinksInPath()
    guard staging.deletingLastPathComponent().path == allowedRoot.path, staging.lastPathComponent.hasPrefix("textedit-") else {
        throw Failure.message("TextEdit 只可处理 Independent Agent 创建的临时副本")
    }

    guard AXIsProcessTrusted() else { throw Failure.message("Independent Agent 的辅助功能授权未生效") }
    let document = staging.appendingPathComponent("document.txt")
    let originalData = try Data(contentsOf: document)
    let expectedData = try Data(contentsOf: staging.appendingPathComponent("expected.txt"))
    guard let original = String(data: originalData, encoding: .utf8),
          let expected = String(data: expectedData, encoding: .utf8) else {
        throw Failure.message("TextEdit 流程需要有效的 UTF-8 文本")
    }

    let configuration = NSWorkspace.OpenConfiguration()
    configuration.activates = false
    configuration.addsToRecentItems = false
    configuration.allowsRunningApplicationSubstitution = false
    configuration.promptsUserIfNeeded = false
    let textEdit = URL(fileURLWithPath: "/System/Applications/TextEdit.app", isDirectory: true)
    let application = try await NSWorkspace.shared.open([document], withApplicationAt: textEdit,
                                                        configuration: configuration)
    guard application.bundleIdentifier == "com.apple.TextEdit" else {
        throw Failure.message("打开文稿的应用与 TextEdit 不符")
    }
    let axApp = AXUIElementCreateApplication(application.processIdentifier)
    AXUIElementSetMessagingTimeout(axApp, 1.5)
    let window: AXUIElement = try await waitFor("未找到对应临时文稿的 TextEdit 窗口") {
        let windows: [AXUIElement] = axApp.attribute(kAXWindowsAttribute) ?? []
        return windows.first { $0.documentURL == document }
    }
    defer {
        if window.documentURL == document,
           let closeButton: AXUIElement = window.attribute(kAXCloseButtonAttribute) {
            AXUIElementPerformAction(closeButton, kAXPressAction as CFString)
        }
    }
    let editor: AXUIElement = try await waitFor("未找到与原文相符的可编辑文本框") {
        window.descendants().first { element in
            let role: String? = element.attribute(kAXRoleAttribute)
            let text: String? = element.attribute(kAXValueAttribute)
            var settable = DarwinBoolean(false)
            return role == kAXTextAreaRole && text == original
                && AXUIElementIsAttributeSettable(element, kAXValueAttribute as CFString, &settable) == .success
                && settable.boolValue
        }
    }
    let frontmost = NSWorkspace.shared.frontmostApplication
    defer {
        if let frontmost, frontmost.processIdentifier != application.processIdentifier,
           NSWorkspace.shared.frontmostApplication?.processIdentifier == application.processIdentifier {
            frontmost.activate()
        }
    }
    application.activate()
    AXUIElementPerformAction(window, kAXRaiseAction as CFString)
    AXUIElementSetAttributeValue(editor, kAXFocusedAttribute as CFString, kCFBooleanTrue)
    let _: AXUIElement = try await waitFor("输入前未能验证 TextEdit 文稿与编辑框焦点", attempts: 25) {
        guard let currentWindow: AXUIElement = axApp.attribute(kAXFocusedWindowAttribute),
              currentWindow.documentURL == document,
              let focus: AXUIElement = axApp.attribute(kAXFocusedUIElementAttribute),
              CFEqual(focus, editor) else { return nil }
        return focus
    }
    var beginning = CFRange(location: 0, length: 0)
    guard let selection = AXValueCreate(.cfRange, &beginning),
          AXUIElementSetAttributeValue(editor, kAXSelectedTextRangeAttribute as CFString, selection) == .success,
          expected.hasSuffix(original) else {
        throw Failure.message("未能将编辑位置锁定在临时文稿的开头")
    }
    // TextEdit must receive normal editing events so AppKit marks its document as changed.
    // Events go only to the verified application process and the selected staging document.
    guard document == (axApp.attribute(kAXFocusedWindowAttribute) as AXUIElement?)?.documentURL,
          let focus: AXUIElement = axApp.attribute(kAXFocusedUIElementAttribute), CFEqual(focus, editor) else {
        throw Failure.message("输入前目标焦点发生变化")
    }
    let prefix = expected.dropLast(original.count)
    for line in prefix.split(separator: "\n", omittingEmptySubsequences: false).dropLast() {
        let characters = Array(line)
        for offset in stride(from: 0, to: characters.count, by: 8) {
            let chunk = String(characters[offset..<min(offset + 8, characters.count)])
            try sendTextEditKey(to: application.processIdentifier, key: 0, unicode: chunk)
        }
        try sendTextEditKey(to: application.processIdentifier, key: 0x24)
    }
    let _: String = try await waitFor("TextEdit 编辑区域的内容未通过回读") {
        let current: String? = editor.attribute(kAXValueAttribute)
        return current == expected ? current : nil
    }
    guard document == (axApp.attribute(kAXFocusedWindowAttribute) as AXUIElement?)?.documentURL else {
        throw Failure.message("保存前 TextEdit 文稿路径发生变化")
    }
    try sendTextEditKey(to: application.processIdentifier, key: 1, flags: .maskCommand)
    let _: Data = try await waitFor("TextEdit 存储后的内容和预期不一致") {
        guard let data = try? Data(contentsOf: document), data == expectedData else { return nil }
        return data
    }
    print("已在 TextEdit 编辑、存储并验证临时文稿")
}
