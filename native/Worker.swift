// Independent Agent Worker 原生入口。
// 兼容原有 --worker：启动 Python 本机队列执行器；
// 新增 --engine-daemon：以 Worker.app 的稳定 Bundle 身份常驻，提供受保护的
// 文件、命令与会话状态原生服务，避免 Python 平台二进制承担 TCC 权限。
import Foundation

@main
struct IndependentAgentWorkerMain {
    static func main() {
        setvbuf(stderr, nil, _IONBF, 0)
        umask(0o077)
        let arguments = Array(CommandLine.arguments.dropFirst())
        if arguments == ["--workspace-snapshot"] {
            if let data=try? JSONSerialization.data(withJSONObject:workspaceSnapshot()) {
                FileHandle.standardOutput.write(data);exit(0)
            }
            exit(1)
        }
        if arguments.first == "--engine-daemon" {
            do {
                try EngineDaemon.run(arguments: Array(arguments.dropFirst()))
            } catch {
                EngineLog("原生执行服务启动失败：\(error.localizedDescription)")
                exit(1)
            }
            return
        }
        if arguments == ["--worker"] {
            legacyWorker()
            return
        }
        // 无参数时保持原有行为：正常退出，避免 launchd 异常循环。
        exit(0)
    }

    private static func legacyWorker() {
        let runtime = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/Independent Agent V1", isDirectory: true)
        let worker = Process()
        worker.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        worker.arguments = [runtime.appendingPathComponent("agent").path, "local-worker"]
        worker.currentDirectoryURL = runtime
        worker.standardInput = FileHandle.nullDevice
        do {
            try worker.run()
            worker.waitUntilExit()
            exit(worker.terminationStatus)
        } catch {
            FileHandle.standardError.write(Data("本机任务服务未能启动：\(error)\n".utf8))
            exit(1)
        }
    }
}
