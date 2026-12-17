import AppKit
import ApplicationServices

struct DesktopWorkflow: Decodable {
    let application: String
    let steps: [Step]

    struct Step: Decodable {
        let action: String
        let identifier: String?
        let expected: String?
    }
}

private struct DesktopResult: Encodable {
    let application: String
    let window: String
    let completed: [String]
    let result: String?
}

@MainActor
func runDesktopWorkflow(_ file: URL) async throws {
    let request = try JSONDecoder().decode(DesktopWorkflow.self, from: Data(contentsOf: file))
    guard !request.steps.isEmpty, request.steps.count <= 48 else {
        throw Failure.message("桌面流程须包含 1 至 48 步")
    }
    let appPath: String
    let windowID: String
    switch request.application {
    case "com.apple.calculator":
        appPath = "/System/Applications/Calculator.app"
        windowID = "main"
    case "com.apple.finder":
        appPath = "/System/Library/CoreServices/Finder.app"
        windowID = ""
    default:
        throw Failure.message("该应用没有已授权的通用桌面操作")
    }
    let buttons: Set<String> = [
        "AllClear", "Delete", "Zero", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine",
        "Add", "Subtract", "Multiply", "Divide", "Decimal", "Equals", "Negate",
    ]
    for step in request.steps {
        switch (request.application, step.action) {
        case (_, "inspect"):
            break
        case ("com.apple.calculator", "press"):
            guard let selector = step.identifier, buttons.contains(selector) else {
                throw Failure.message("按键超出计算器工作流的授权范围")
            }
        case ("com.apple.calculator", "verify"):
            guard let expected = step.expected, !expected.isEmpty, expected.count <= 120 else {
                throw Failure.message("验证计算结果需要提供预期文本")
            }
        default:
            throw Failure.message("该应用不支持所请求的桌面操作")
        }
    }
    guard AXIsProcessTrusted() else { throw Failure.message("Independent Agent 的辅助功能授权未生效") }
    let config = NSWorkspace.OpenConfiguration()
    config.activates = false
    config.addsToRecentItems = false
    config.allowsRunningApplicationSubstitution = false
    config.promptsUserIfNeeded = false
    let app = try await NSWorkspace.shared.openApplication(at: URL(fileURLWithPath: appPath), configuration: config)
    guard app.bundleIdentifier == request.application else { throw Failure.message("返回的应用身份与任务不一致") }
    let axApp = AXUIElementCreateApplication(app.processIdentifier)
    AXUIElementSetMessagingTimeout(axApp, 1.5)
    let window: AXUIElement = try await waitFor("未找到已授权的应用主窗口") {
        if let main: AXUIElement = axApp.attribute(kAXMainWindowAttribute),
           windowID.isEmpty || (main.attribute(kAXIdentifierAttribute) as String?) == windowID {
            return main
        }
        let windows: [AXUIElement] = axApp.attribute(kAXWindowsAttribute) ?? []
        guard !windowID.isEmpty else { return nil }
        let matching = windows.filter { ($0.attribute(kAXIdentifierAttribute) as String?) == windowID }
        return matching.count == 1 ? matching.first : nil
    }
    let windowName: String = window.attribute(kAXTitleAttribute) ?? windowID
    var result: String?
    var completed: [String] = []
    for (index, step) in request.steps.enumerated() {
        switch step.action {
        case "inspect":
            completed.append("读取窗口")
        case "press":
            let identifier = step.identifier!
            let button: AXUIElement = try await waitFor("第 \(index + 1) 步未找到唯一的计算器控件 \(identifier)") {
                let matches = window.descendants().filter { element in
                    (element.attribute(kAXIdentifierAttribute) as String?) == identifier
                        && (element.attribute(kAXRoleAttribute) as String?) == kAXButtonRole
                }
                return matches.count == 1 ? matches.first : nil
            }
            let status = AXUIElementPerformAction(button, kAXPressAction as CFString)
            guard status == .success else {
                throw Failure.message("第 \(index + 1) 步计算器未接受 \(identifier)（\(status.rawValue)）")
            }
            completed.append(identifier)
            try await Task.sleep(for: .milliseconds(70))
        case "verify":
            let expected = step.expected!
            result = try await waitFor("第 \(index + 1) 步未能回读预期计算结果 \(expected)") {
                let values = window.descendants().filter {
                    let id: String = $0.attribute(kAXIdentifierAttribute) ?? ""
                    return id.hasPrefix("StandardInputView;value:")
                }
                guard values.count == 1, let input = values.first else { return nil }
                let value = input.descendants().compactMap { node -> String? in
                    guard (node.attribute(kAXRoleAttribute) as String?) == kAXStaticTextRole else { return nil }
                    return node.attribute(kAXValueAttribute)
                }.first
                let normalized = value?.filter { !$0.isWhitespace && $0 != "," }.replacingOccurrences(of: "−", with: "-")
                return normalized == expected ? value : nil
            }
            completed.append("校验计算器结果")
        default:
            throw Failure.message("未知桌面操作")
        }
    }
    let execution = DesktopResult(application: request.application, window: windowName, completed: completed, result: result)
    print(String(decoding: try JSONEncoder().encode(execution), as: UTF8.self))
}
