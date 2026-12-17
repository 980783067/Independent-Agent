// Independent Agent 原生执行服务。
// 该进程由 launchd 直接运行 Worker.app 的 Mach-O 入口，因此 TCC 责任进程是
// Worker.app 本身，而不是系统 Python 平台二进制。服务只监听当前用户私有
// Unix 域套接字，校验对端 UID 与共享令牌，不开放网络端口。
import Foundation
import Darwin
import CryptoKit
import Security
import ApplicationServices
import CoreGraphics
import IOKit

let engineVersion = "1.3.6"

struct EngineFailure: Error, LocalizedError {
    let code: String
    let message: String
    var errorDescription: String? { message }

    init(_ code: String, _ message: String) {
        self.code = code
        self.message = message
    }
}

func EngineLog(_ message: String) {
    let formatter = ISO8601DateFormatter()
    formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
    let line = "\(formatter.string(from: Date())) native-engine pid=\(getpid()) \(message)\n"
    FileHandle.standardError.write(Data(line.utf8))
}

func roundMillis(_ value: Double) -> Double {
    return (value * 1000).rounded() / 1000
}

func isoTimestamp(_ seconds: TimeInterval) -> String {
    let formatter = ISO8601DateFormatter()
    formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
    return formatter.string(from: Date(timeIntervalSince1970: seconds))
}

func errorMessage(_ error: Error) -> String {
    if let failure = error as? EngineFailure {
        return failure.message
    }
    let ns = error as NSError
    if let underlying = ns.userInfo[NSUnderlyingErrorKey] as? NSError {
        return "\(ns.localizedDescription)（\(underlying.localizedDescription)）"
    }
    return ns.localizedDescription
}

func stringParameter(_ params: [String: Any], _ key: String) throws -> String {
    guard let value = params[key] as? String, !value.isEmpty else {
        throw EngineFailure("invalid_parameter", "缺少字符串参数 \(key)")
    }
    return value
}

func optionalString(_ params: [String: Any], _ key: String) -> String? {
    return params[key] as? String
}

func intParameter(_ params: [String: Any], _ key: String, default fallback: Int? = nil) throws -> Int {
    if let value = params[key] as? Int {
        return value
    }
    if let value = params[key] as? NSNumber {
        let integer = value.intValue
        if NSNumber(value: integer) == value {
            return integer
        }
    }
    if let fallback {
        return fallback
    }
    throw EngineFailure("invalid_parameter", "缺少整数参数 \(key)")
}

func boolParameter(_ params: [String: Any], _ key: String, default fallback: Bool = false) -> Bool {
    if let value = params[key] as? Bool {
        return value
    }
    if let value = params[key] as? NSNumber {
        return value.boolValue
    }
    return fallback
}

func checkedPath(_ raw: Any?) throws -> String {
    guard let path = raw as? String, !path.isEmpty, path.hasPrefix("/"), !path.contains("\0") else {
        throw EngineFailure("invalid_path", "路径必须是非空绝对路径且不能包含 NUL")
    }
    return path
}

func lstatInfo(_ path: String) throws -> (mode: mode_t, size: Int64, allocated: Int64, mtime: TimeInterval, inode: UInt64) {
    var metadata = stat()
    let result = path.withCString { lstat($0, &metadata) }
    if result != 0 {
        let code = errno
        throw EngineFailure("fs_error", "无法读取路径信息（errno \(code)）：\(path)")
    }
    let modified = TimeInterval(metadata.st_mtimespec.tv_sec) + TimeInterval(metadata.st_mtimespec.tv_nsec) / 1_000_000_000
    return (metadata.st_mode, Int64(metadata.st_size), Int64(metadata.st_blocks) * 512, modified, UInt64(metadata.st_ino))
}

func modeType(_ mode: mode_t) -> String {
    switch mode & mode_t(S_IFMT) {
    case mode_t(S_IFREG): return "file"
    case mode_t(S_IFDIR): return "directory"
    case mode_t(S_IFLNK): return "symlink"
    case mode_t(S_IFSOCK): return "socket"
    case mode_t(S_IFIFO): return "fifo"
    case mode_t(S_IFCHR), mode_t(S_IFBLK): return "device"
    default: return "other"
    }
}

func statDictionary(_ path: String, includeHash: Bool = false) throws -> [String: Any] {
    var exists = false
    var information: [String: Any] = ["path": path, "exists": false]
    do {
        let item = try lstatInfo(path)
        exists = true
        let type = modeType(item.mode)
        information = [
            "path": path,
            "exists": true,
            "type": type,
            "size": item.size,
            "allocated_size": item.allocated,
            "mode": String(format: "%04o", item.mode & 0o7777),
            "mode_bits": Int(item.mode & 0o7777),
            "inode": item.inode,
            "modified_at": isoTimestamp(item.mtime),
            "modified_epoch": item.mtime,
        ]
        if let resolved = realPath(path) {
            information["resolved_path"] = resolved
        }
        if type == "symlink", let link = try? FileManager.default.destinationOfSymbolicLink(atPath: path) {
            information["link_target"] = link
        }
        if includeHash && type == "file" {
            information["sha256"] = try hashFile(path)
        }
    } catch {
        if !exists {
            return information
        }
        throw error
    }
    return information
}

func realPath(_ path: String) -> String? {
    guard let pointer = realpath(path, nil) else { return nil }
    defer { free(pointer) }
    return String(cString: pointer)
}

func hashFile(_ path: String) throws -> String {
    let descriptor = open(path, O_RDONLY | O_NOFOLLOW)
    if descriptor < 0 {
        throw EngineFailure("fs_error", "无法打开文件哈希（errno \(errno)）：\(path)")
    }
    defer { close(descriptor) }
    var metadata = stat()
    if fstat(descriptor, &metadata) != 0 || (metadata.st_mode & mode_t(S_IFMT)) != mode_t(S_IFREG) {
        throw EngineFailure("not_regular_file", "只能对普通文件计算哈希")
    }
    var hasher = SHA256()
    let bufferSize = 1024 * 1024
    let buffer = UnsafeMutableRawPointer.allocate(byteCount: bufferSize, alignment: MemoryLayout<UInt8>.alignment)
    defer { buffer.deallocate() }
    while true {
        let count = read(descriptor, buffer, bufferSize)
        if count < 0 {
            if errno == EINTR { continue }
            throw EngineFailure("fs_error", "读取文件哈希失败（errno \(errno)）")
        }
        if count == 0 { break }
        hasher.update(data: Data(bytes: buffer, count: count))
    }
    return hasher.finalize().map { String(format: "%02x", $0) }.joined()
}

func directoryAccess(path: String) -> [String: Any] {
    let directory = opendir(path)
    if directory == nil {
        let code = errno
        return [
            "path": path,
            "accessible": false,
            "errno": Int(code),
            "error": String(cString: strerror(code)),
        ]
    }
    closedir(directory)
    return ["path": path, "accessible": true, "errno": 0]
}

func hidIdleSeconds() -> Double? {
    let service = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("IOHIDSystem"))
    if service == 0 { return nil }
    defer { IOObjectRelease(service) }
    guard let value = IORegistryEntryCreateCFProperty(
        service, "HIDIdleTime" as CFString, kCFAllocatorDefault, 0
    )?.takeRetainedValue() as? NSNumber else { return nil }
    return Double(value.uint64Value) / 1_000_000_000.0
}

@_silgen_name("CGSessionCopyCurrentDictionary")
func copyCurrentCGSessionDictionary() -> CFDictionary?

func sessionStatus() -> [String: Any] {
    let dictionary = copyCurrentCGSessionDictionary() as? [String: Any] ?? [:]
    let locked = dictionary["CGSSessionScreenIsLocked"] as? Bool ?? false
    let onConsole = dictionary["kCGSSessionOnConsoleKey"] as? Bool ?? false
    let loginDone = dictionary["kCGSessionLoginDoneKey"] as? Bool ?? false
    let user = dictionary["kCGSSessionUserNameKey"] as? String ?? ""
    var output: [String: Any] = [
        "screen_locked": locked,
        "on_console": onConsole,
        "login_done": loginDone,
        "gui_session_available": !locked && onConsole && loginDone,
        "session_user": user,
    ]
    if let idle = hidIdleSeconds() {
        output["hid_idle_seconds"] = roundMillis(idle)
    }
    return output
}

func permissionsSnapshot(probe: Bool) -> [String: Any] {
    var output: [String: Any] = [
        "accessibility": AXIsProcessTrusted(),
        "screen_capture": CGPreflightScreenCaptureAccess(),
        "input_monitoring": CGPreflightListenEventAccess(),
        "event_posting": CGPreflightPostEventAccess(),
        "session": sessionStatus(),
        "identity": [
            "bundle_identifier": Bundle.main.bundleIdentifier ?? "",
            "executable": CommandLine.arguments[0],
            "pid": getpid(),
            "uid": getuid(),
        ],
    ]
    if probe {
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        let paths = [
            ("documents", home + "/Documents"),
            ("desktop", home + "/Desktop"),
            ("downloads", home + "/Downloads"),
            ("trash", home + "/.Trash"),
        ]
        var directories: [String: Any] = [:]
        var allReadable = true
        for (name, path) in paths {
            let item = directoryAccess(path: path)
            directories[name] = item
            if !(item["accessible"] as? Bool ?? false) {
                allReadable = false
            }
        }
        output["directories"] = directories
        output["protected_directories_readable"] = allReadable
    }
    return output
}

func requestPermissions(_ params: [String: Any]) -> [String: Any] {
    let before = permissionsSnapshot(probe: false)
    let kind = optionalString(params, "kind") ?? "all"
    if kind == "accessibility" || kind == "all" {
        let options = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary
        _ = AXIsProcessTrustedWithOptions(options)
    }
    if kind == "screen_capture" || kind == "all" {
        _ = CGRequestScreenCaptureAccess()
    }
    if kind == "input_monitoring" || kind == "all" {
        _ = CGRequestListenEventAccess()
    }
    if kind == "event_posting" || kind == "all" {
        _ = CGRequestPostEventAccess()
    }
    return ["before": before, "after": permissionsSnapshot(probe: false), "requested": kind]
}

func listDirectory(_ params: [String: Any]) throws -> [String: Any] {
    let path = try checkedPath(params["path"])
    let limit = max(1, min(try intParameter(params, "limit", default: 1000), 5000))
    let includeHidden = boolParameter(params, "include_hidden", default: true)
    let names = try FileManager.default.contentsOfDirectory(atPath: path)
    var entries: [[String: Any]] = []
    var omitted = 0
    for name in names.sorted() {
        if !includeHidden && name.hasPrefix(".") { continue }
        if entries.count >= limit {
            omitted += 1
            continue
        }
        let full = path.hasSuffix("/") ? path + name : path + "/" + name
        var entry: [String: Any] = ["name": name, "path": full]
        do {
            let item = try lstatInfo(full)
            entry["type"] = modeType(item.mode)
            entry["size"] = item.size
            entry["allocated_size"] = item.allocated
            entry["mode"] = String(format: "%04o", item.mode & 0o7777)
            entry["modified_at"] = isoTimestamp(item.mtime)
            entry["modified_epoch"] = item.mtime
            if entry["type"] as? String == "symlink",
               let link = try? FileManager.default.destinationOfSymbolicLink(atPath: full) {
                entry["link_target"] = link
            }
        } catch {
            entry["error"] = errorMessage(error)
        }
        entries.append(entry)
    }
    return ["path": path, "entries": entries, "count": entries.count, "omitted": omitted]
}

func readFile(_ params: [String: Any]) throws -> [String: Any] {
    let path = try checkedPath(params["path"])
    let offset = max(0, try intParameter(params, "offset", default: 0))
    let length = max(1, min(try intParameter(params, "length", default: 1024 * 1024), 4 * 1024 * 1024))
    let descriptor = open(path, O_RDONLY | O_NOFOLLOW)
    if descriptor < 0 {
        let code = errno
        throw EngineFailure("fs_error", "无法打开文件（errno \(code)）：\(path)")
    }
    defer { close(descriptor) }
    var metadata = stat()
    if fstat(descriptor, &metadata) != 0 {
        throw EngineFailure("fs_error", "无法读取文件元数据（errno \(errno)）")
    }
    if (metadata.st_mode & mode_t(S_IFMT)) != mode_t(S_IFREG) {
        throw EngineFailure("not_regular_file", "读取操作只接受普通文件")
    }
    if lseek(descriptor, off_t(offset), SEEK_SET) < 0 {
        throw EngineFailure("fs_error", "无法定位文件偏移（errno \(errno)）")
    }
    var data = Data()
    var remaining = length
    let chunkSize = 256 * 1024
    while remaining > 0 {
        let wanted = min(remaining, chunkSize)
        var chunk = [UInt8](repeating: 0, count: wanted)
        let count = chunk.withUnsafeMutableBytes { buffer -> Int in
            return Darwin.read(descriptor, buffer.baseAddress, wanted)
        }
        if count < 0 {
            if errno == EINTR { continue }
            throw EngineFailure("fs_error", "读取文件失败（errno \(errno)）")
        }
        if count == 0 { break }
        data.append(contentsOf: chunk[0..<count])
        remaining -= count
    }
    let total = Int64(metadata.st_size)
    let digest = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    let mtime = TimeInterval(metadata.st_mtimespec.tv_sec) + TimeInterval(metadata.st_mtimespec.tv_nsec) / 1_000_000_000
    var result: [String: Any] = [
        "path": path,
        "offset": offset,
        "length": data.count,
        "total_size": total,
        "sha256_chunk": digest,
        "modified_epoch": mtime,
        "data_base64": data.base64EncodedString(),
        "eof": Int64(offset + data.count) >= total,
    ]
    if let text = String(data: data, encoding: .utf8), data.count <= 4 * 1024 * 1024 {
        result["text"] = text
        result["encoding"] = "utf-8"
    } else {
        result["encoding"] = "binary"
    }
    return result
}

func writeFile(_ params: [String: Any]) throws -> [String: Any] {
    let path = try checkedPath(params["path"])
    guard let encoded = params["data_base64"] as? String, let data = Data(base64Encoded: encoded) else {
        throw EngineFailure("invalid_parameter", "写入需要有效的 data_base64")
    }
    let overwrite = boolParameter(params, "overwrite", default: false)
    let createParents = boolParameter(params, "create_parents", default: true)
    let desiredMode = try intParameter(params, "mode", default: 0o600)
    let url = URL(fileURLWithPath: path)
    let parent = url.deletingLastPathComponent()
    if createParents {
        try FileManager.default.createDirectory(at: parent, withIntermediateDirectories: true)
    }
    var existing = stat()
    let exists = lstat(path, &existing) == 0
    if exists {
        let type = modeType(existing.st_mode)
        if type == "directory" || type == "symlink" || type == "socket" || type == "fifo" || type == "device" {
            throw EngineFailure("unsafe_destination", "拒绝覆盖非常规文件或符号链接：\(path)")
        }
        if !overwrite {
            throw EngineFailure("already_exists", "目标已存在；覆盖需要 overwrite=true")
        }
    }
    let temporary = parent.appendingPathComponent(".ia-engine-write-\(UUID().uuidString)")
    let descriptor = open(temporary.path, O_WRONLY | O_CREAT | O_EXCL, 0o600)
    if descriptor < 0 {
        throw EngineFailure("fs_error", "无法创建临时文件（errno \(errno)）：\(temporary.path)")
    }
    var keepTemporary = true
    var descriptorOpen = true
    defer {
        if descriptorOpen { close(descriptor) }
        if keepTemporary { unlink(temporary.path) }
    }
    var written = 0
    while written < data.count {
        let count = data.withUnsafeBytes { raw -> Int in
            let base = raw.baseAddress!.advanced(by: written)
            return Darwin.write(descriptor, base, data.count - written)
        }
        if count < 0 {
            if errno == EINTR { continue }
            throw EngineFailure("fs_error", "写入失败（errno \(errno)）")
        }
        written += count
    }
    if fsync(descriptor) != 0 {
        throw EngineFailure("fs_error", "写入后同步失败（errno \(errno)）")
    }
    let mode = mode_t(max(0, min(desiredMode, 0o777)))
    if fchmod(descriptor, mode) != 0 {
        throw EngineFailure("fs_error", "设置文件权限失败（errno \(errno)）")
    }
    if close(descriptor) != 0 {
        throw EngineFailure("fs_error", "关闭文件失败（errno \(errno)）")
    }
    descriptorOpen = false
    if exists {
        if rename(temporary.path, path) != 0 {
            throw EngineFailure("fs_error", "替换目标失败（errno \(errno)）")
        }
    } else {
        // rename 在同一目录内是原子的；目标存在与否已在上方校验。
        if rename(temporary.path, path) != 0 {
            throw EngineFailure("fs_error", "发布目标失败（errno \(errno)）")
        }
    }
    keepTemporary = false
    let digest = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    return ["path": path, "bytes": data.count, "sha256": digest, "stat": try statDictionary(path)]
}

func makeDirectory(_ params: [String: Any]) throws -> [String: Any] {
    let path = try checkedPath(params["path"])
    let recursive = boolParameter(params, "recursive", default: true)
    try FileManager.default.createDirectory(
        at: URL(fileURLWithPath: path), withIntermediateDirectories: recursive,
        attributes: [.posixPermissions: 0o700]
    )
    return try statDictionary(path)
}

func copyPath(_ params: [String: Any]) throws -> [String: Any] {
    let source = try checkedPath(params["source"])
    let destination = try checkedPath(params["destination"])
    let overwrite = boolParameter(params, "overwrite", default: false)
    let recursive = boolParameter(params, "recursive", default: false)
    let sourceInfo = try statDictionary(source)
    if !(sourceInfo["exists"] as? Bool ?? false) {
        throw EngineFailure("not_found", "源路径不存在")
    }
    if sourceInfo["type"] as? String == "directory" && !recursive {
        throw EngineFailure("recursive_required", "复制目录需要 recursive=true")
    }
    if sourceInfo["type"] as? String == "symlink" {
        throw EngineFailure("unsafe_source", "拒绝复制符号链接")
    }
    var targetInfo = stat()
    let targetExists = lstat(destination, &targetInfo) == 0
    if targetExists {
        if !overwrite {
            throw EngineFailure("already_exists", "复制目标已存在")
        }
        try FileManager.default.removeItem(atPath: destination)
    }
    try FileManager.default.copyItem(atPath: source, toPath: destination)
    var output: [String: Any] = ["source": source, "destination": destination]
    if let destinationInfo = try? statDictionary(destination) {
        output["destination_stat"] = destinationInfo
    }
    if let sourceInfo = try? statDictionary(source, includeHash: true),
       let destinationInfo = try? statDictionary(destination, includeHash: true) {
        output["source_sha256"] = sourceInfo["sha256"]
        output["destination_sha256"] = destinationInfo["sha256"]
    }
    return output
}

func movePath(_ params: [String: Any]) throws -> [String: Any] {
    let source = try checkedPath(params["source"])
    let destination = try checkedPath(params["destination"])
    let overwrite = boolParameter(params, "overwrite", default: false)
    var targetInfo = stat()
    if lstat(destination, &targetInfo) == 0 {
        if !overwrite {
            throw EngineFailure("already_exists", "移动目标已存在")
        }
        if modeType(targetInfo.st_mode) == "directory" {
            throw EngineFailure("unsafe_destination", "拒绝自动覆盖目标目录")
        }
        try FileManager.default.removeItem(atPath: destination)
    }
    try FileManager.default.moveItem(atPath: source, toPath: destination)
    return ["source": source, "destination": destination, "destination_stat": try statDictionary(destination)]
}

func trashPath(_ params: [String: Any]) throws -> [String: Any] {
    let path = try checkedPath(params["path"])
    var trashed: NSURL?
    try FileManager.default.trashItem(at: URL(fileURLWithPath: path), resultingItemURL: &trashed)
    let destination = (trashed as URL?)?.path ?? ""
    return [
        "source": path,
        "trashed_path": destination,
        "source_exists": FileManager.default.fileExists(atPath: path),
        "trash_exists": destination.isEmpty ? false : FileManager.default.fileExists(atPath: destination),
    ]
}

func deletePath(_ params: [String: Any]) throws -> [String: Any] {
    let path = try checkedPath(params["path"])
    let recursive = boolParameter(params, "recursive", default: false)
    let info = try statDictionary(path)
    if !(info["exists"] as? Bool ?? false) {
        throw EngineFailure("not_found", "删除目标不存在")
    }
    if info["type"] as? String == "directory" && !recursive {
        throw EngineFailure("recursive_required", "永久删除目录需要 recursive=true")
    }
    try FileManager.default.removeItem(atPath: path)
    return ["path": path, "deleted": !FileManager.default.fileExists(atPath: path), "previous": info]
}

func searchFiles(_ params: [String: Any]) throws -> [String: Any] {
    let root = try checkedPath(params["root"])
    let query = try stringParameter(params, "query")
    let maxResults = max(1, min(try intParameter(params, "max_results", default: 100), 200))
    let includeHidden = boolParameter(params, "include_hidden", default: false)
    let includePackages = boolParameter(params, "include_packages", default: false)
    let timeoutMs = max(100, min(try intParameter(params, "timeout_ms", default: 8000), 60000))
    var options: FileManager.DirectoryEnumerationOptions = includeHidden ? [] : [.skipsHiddenFiles]
    if !includePackages { options.insert(.skipsPackageDescendants) }
    let deadline = Date().addingTimeInterval(Double(timeoutMs) / 1000.0)
    guard let enumerator = FileManager.default.enumerator(
        at: URL(fileURLWithPath: root), includingPropertiesForKeys: [.isDirectoryKey, .fileSizeKey],
        options: options, errorHandler: { _, _ in return true }
    ) else {
        throw EngineFailure("fs_error", "无法遍历搜索根目录：\(root)")
    }
    var matches: [[String: Any]] = []
    var visited = 0
    var timedOut = false
    for case let url as URL in enumerator {
        visited += 1
        if visited % 256 == 0 && Date() >= deadline {
            timedOut = true
            break
        }
        if url.lastPathComponent.localizedCaseInsensitiveContains(query) {
            var item: [String: Any] = ["path": url.path, "name": url.lastPathComponent]
            if let values = try? url.resourceValues(forKeys: [.isDirectoryKey, .fileSizeKey]) {
                item["type"] = values.isDirectory == true ? "directory" : "file"
                if let size = values.fileSize { item["size"] = size }
            }
            matches.append(item)
            if matches.count >= maxResults { break }
        }
    }
    return [
        "root": root, "query": query, "results": matches, "count": matches.count,
        "visited": visited, "truncated": matches.count >= maxResults, "timed_out": timedOut,
    ]
}

func diskUsage(_ params: [String: Any]) throws -> [String: Any] {
    let root = try checkedPath(params["path"])
    let timeoutMs = max(200, min(try intParameter(params, "timeout_ms", default: 15000), 120000))
    let deadline = Date().addingTimeInterval(Double(timeoutMs) / 1000.0)
    let enumerator = FileManager.default.enumerator(
        at: URL(fileURLWithPath: root),
        includingPropertiesForKeys: [.isRegularFileKey, .isDirectoryKey, .isSymbolicLinkKey, .fileSizeKey, .fileAllocatedSizeKey, .totalFileAllocatedSizeKey],
        options: [], errorHandler: { _, _ in return true }
    )
    var files = 0
    var directories = 0
    var symlinks = 0
    var logical: Int64 = 0
    var allocated: Int64 = 0
    var visited = 0
    var timedOut = false
    if let rootValues = try? URL(fileURLWithPath: root).resourceValues(forKeys: [.isDirectoryKey, .isRegularFileKey, .fileSizeKey, .totalFileAllocatedSizeKey]) {
        if rootValues.isDirectory == true { directories += 1 }
        if rootValues.isRegularFile == true {
            files += 1
            logical += Int64(rootValues.fileSize ?? 0)
            allocated += Int64(rootValues.totalFileAllocatedSize ?? 0)
        }
    }
    if let enumerator {
        for case let url as URL in enumerator {
            visited += 1
            if visited % 256 == 0 && Date() >= deadline {
                timedOut = true
                break
            }
            guard let values = try? url.resourceValues(forKeys: [.isRegularFileKey, .isDirectoryKey, .isSymbolicLinkKey, .fileSizeKey, .totalFileAllocatedSizeKey]) else { continue }
            if values.isSymbolicLink == true { symlinks += 1 }
            if values.isDirectory == true { directories += 1 }
            if values.isRegularFile == true {
                files += 1
                logical += Int64(values.fileSize ?? 0)
                allocated += Int64(values.totalFileAllocatedSize ?? 0)
            }
        }
    }
    return [
        "path": root, "logical_bytes": logical, "allocated_bytes": allocated,
        "files": files, "directories": directories, "symlinks": symlinks,
        "visited": visited, "truncated": timedOut,
    ]
}

func readPrefix(path: String, maxBytes: Int) -> (Data, Int64) {
    guard let handle = try? FileHandle(forReadingFrom: URL(fileURLWithPath: path)) else {
        return (Data(), 0)
    }
    defer { try? handle.close() }
    let total = (try? handle.seekToEnd()) ?? 0
    try? handle.seek(toOffset: 0)
    let prefix = (try? handle.read(upToCount: maxBytes)) ?? Data()
    return (prefix, Int64(total))
}

func runShell(_ params: [String: Any]) throws -> [String: Any] {
    guard let argv = params["argv"] as? [String], !argv.isEmpty, argv.allSatisfy({ !$0.contains("\0") }) else {
        throw EngineFailure("invalid_parameter", "shell.run 需要非空字符串数组 argv")
    }
    let cwd = optionalString(params, "cwd") ?? FileManager.default.homeDirectoryForCurrentUser.path
    var isDirectory: ObjCBool = false
    guard cwd.hasPrefix("/"), FileManager.default.fileExists(atPath: cwd, isDirectory: &isDirectory), isDirectory.boolValue else {
        throw EngineFailure("invalid_cwd", "工作目录不存在或不是绝对目录：\(cwd)")
    }
    let timeoutMs = max(100, min(try intParameter(params, "timeout_ms", default: 60000), 3600000))
    let maxOutput = max(1024, min(try intParameter(params, "max_output", default: 65536), 262144))
    let cancelFile = optionalString(params, "cancel_file")
    let root = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Application Support/Independent Agent V1")
    let temporaryDirectory = root.appendingPathComponent("tmp/native-shell-\(UUID().uuidString)")
    try FileManager.default.createDirectory(at: temporaryDirectory, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
    defer { try? FileManager.default.removeItem(at: temporaryDirectory) }
    let stdoutPath = temporaryDirectory.appendingPathComponent("stdout").path
    let stderrPath = temporaryDirectory.appendingPathComponent("stderr").path
    FileManager.default.createFile(atPath: stdoutPath, contents: nil, attributes: [.posixPermissions: 0o600])
    FileManager.default.createFile(atPath: stderrPath, contents: nil, attributes: [.posixPermissions: 0o600])
    let outputHandle = try FileHandle(forWritingTo: URL(fileURLWithPath: stdoutPath))
    let errorHandle = try FileHandle(forWritingTo: URL(fileURLWithPath: stderrPath))
    defer {
        try? outputHandle.close()
        try? errorHandle.close()
    }
    let process = Process()
    process.executableURL = URL(fileURLWithPath: argv[0])
    process.arguments = Array(argv.dropFirst())
    process.currentDirectoryURL = URL(fileURLWithPath: cwd)
    var environment = ProcessInfo.processInfo.environment
    environment["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    environment["HOME"] = FileManager.default.homeDirectoryForCurrentUser.path
    environment["LANG"] = environment["LANG"] ?? "en_US.UTF-8"
    environment["TMPDIR"] = root.appendingPathComponent("tmp").path
    process.environment = environment
    process.standardInput = FileHandle.nullDevice
    process.standardOutput = outputHandle
    process.standardError = errorHandle
    let started = Date()
    var timedOut = false
    var cancelled = false
    var launchError: String?
    do {
        try process.run()
        let deadline = started.addingTimeInterval(Double(timeoutMs) / 1000.0)
        while process.isRunning && Date() < deadline {
            if let cancelFile, FileManager.default.fileExists(atPath: cancelFile) {
                cancelled = true
                break
            }
            usleep(20_000)
        }
        if process.isRunning {
            if !cancelled { timedOut = true }
            process.terminate()
            for _ in 0..<25 {
                if !process.isRunning { break }
                usleep(20_000)
            }
            if process.isRunning {
                kill(process.processIdentifier, SIGKILL)
            }
        }
        process.waitUntilExit()
    } catch {
        launchError = error.localizedDescription
    }
    try? outputHandle.synchronize()
    try? errorHandle.synchronize()
    try? outputHandle.close()
    try? errorHandle.close()
    let (stdoutData, stdoutTotal) = readPrefix(path: stdoutPath, maxBytes: maxOutput)
    let (stderrData, stderrTotal) = readPrefix(path: stderrPath, maxBytes: maxOutput)
    var result: [String: Any] = [
        "argv": argv,
        "cwd": cwd,
        "stdout": String(decoding: stdoutData, as: UTF8.self),
        "stderr": String(decoding: stderrData, as: UTF8.self),
        "stdout_bytes": stdoutTotal,
        "stderr_bytes": stderrTotal,
        "stdout_truncated": stdoutTotal > Int64(stdoutData.count),
        "stderr_truncated": stderrTotal > Int64(stderrData.count),
        "timed_out": timedOut,
        "cancelled": cancelled,
        "duration_ms": roundMillis(Date().timeIntervalSince(started) * 1000),
        "exit_code": Int(process.terminationStatus),
    ]
    if !timedOut && process.terminationReason == .uncaughtSignal {
        result["signal"] = Int(process.terminationStatus)
    }
    if let launchError { result["launch_error"] = launchError }
    return result
}

func postKeyCode(_ keyCode: CGKeyCode, source: CGEventSource) {
    if let down = CGEvent(keyboardEventSource: source, virtualKey: keyCode, keyDown: true) {
        down.flags = []
        down.post(tap: .cghidEventTap)
    }
    usleep(8_000)
    if let up = CGEvent(keyboardEventSource: source, virtualKey: keyCode, keyDown: false) {
        up.flags = []
        up.post(tap: .cghidEventTap)
    }
}

func typeUnicodeText(_ params: [String: Any]) throws -> [String: Any] {
    guard let text = params["text"] as? String, !text.isEmpty, text.utf8.count <= 65536, !text.contains("\0") else {
        throw EngineFailure("invalid_parameter", "input.type 需要 1 至 65536 字节的 text")
    }
    guard CGPreflightPostEventAccess() || AXIsProcessTrusted() else {
        throw EngineFailure("not_authorized", "Worker.app 尚未获得辅助功能或事件合成权限")
    }
    let intervalMs = max(0, min(try intParameter(params, "interval_ms", default: 10), 500))
    let chunkSize = max(1, min(try intParameter(params, "chunk_size", default: 8), 20))
    let started = Date()
    let source = CGEventSource(stateID: .hidSystemState)
    var pending: [UniChar] = []
    var chunks = 0
    var typedUnits = 0
    var specialKeys = 0

    func flush() {
        guard !pending.isEmpty, let source else { return }
        let units = pending
        pending.removeAll(keepingCapacity: true)
        if let down = CGEvent(keyboardEventSource: source, virtualKey: 0, keyDown: true) {
            down.flags = []
            down.keyboardSetUnicodeString(stringLength: units.count, unicodeString: units)
            down.post(tap: .cghidEventTap)
        }
        usleep(5_000)
        if let up = CGEvent(keyboardEventSource: source, virtualKey: 0, keyDown: false) {
            up.flags = []
            up.keyboardSetUnicodeString(stringLength: units.count, unicodeString: units)
            up.post(tap: .cghidEventTap)
        }
        chunks += 1
        typedUnits += units.count
        if intervalMs > 0 { usleep(UInt32(intervalMs) * 1000) }
    }

    for character in text {
        if character == "\n" || character == "\r" {
            flush()
            if let source {
                postKeyCode(36, source: source)
                specialKeys += 1
                if intervalMs > 0 { usleep(UInt32(intervalMs) * 1000) }
            }
        } else if character == "\t" {
            flush()
            if let source {
                postKeyCode(48, source: source)
                specialKeys += 1
                if intervalMs > 0 { usleep(UInt32(intervalMs) * 1000) }
            }
        } else if character == "\u{8}" {
            flush()
            if let source {
                postKeyCode(51, source: source)
                specialKeys += 1
                if intervalMs > 0 { usleep(UInt32(intervalMs) * 1000) }
            }
        } else {
            pending.append(contentsOf: String(character).utf16)
            if pending.count >= chunkSize { flush() }
        }
    }
    flush()
    return [
        "method": "cghid_unicode_keyboard_events",
        "requested_characters": text.count,
        "typed_utf16_units": typedUnits,
        "chunks": chunks,
        "special_keys": specialKeys,
        "interval_ms": intervalMs,
        "chunk_size": chunkSize,
        "duration_ms": roundMillis(Date().timeIntervalSince(started) * 1000),
        "event_posting_authorized": true,
    ]
}

func dispatchMethod(_ method: String, _ params: [String: Any]) throws -> Any {
    switch method {
    case "ping":
        return ["pong": true, "time": isoTimestamp(Date().timeIntervalSince1970)]
    case "hello":
        return [
            "service": "pc02-native-engine", "version": engineVersion,
            "pid": getpid(), "uid": getuid(),
            "bundle_identifier": Bundle.main.bundleIdentifier ?? "",
            "executable": CommandLine.arguments[0],
            "capabilities": [
                "fs": ["list", "stat", "read", "hash", "write", "mkdir", "copy", "move", "trash", "delete", "search", "du"],
                "shell": true, "permissions": true, "session": true, "input": ["type_unicode"],
            ],
        ]
    case "permissions":
        return permissionsSnapshot(probe: boolParameter(params, "probe", default: false))
    case "request_permissions":
        return requestPermissions(params)
    case "session.status":
        return sessionStatus()
    case "fs.list":
        return try listDirectory(params)
    case "fs.stat":
        return try statDictionary(try checkedPath(params["path"]), includeHash: boolParameter(params, "sha256", default: false))
    case "fs.read":
        return try readFile(params)
    case "fs.hash":
        let path = try checkedPath(params["path"])
        return ["path": path, "sha256": try hashFile(path)]
    case "fs.write":
        return try writeFile(params)
    case "fs.mkdir":
        return try makeDirectory(params)
    case "fs.copy":
        return try copyPath(params)
    case "fs.move":
        return try movePath(params)
    case "fs.trash":
        return try trashPath(params)
    case "fs.delete":
        return try deletePath(params)
    case "fs.search":
        return try searchFiles(params)
    case "fs.du":
        return try diskUsage(params)
    case "shell.run":
        return try runShell(params)
    case "input.type":
        return try typeUnicodeText(params)
    case "fast.windows":
        return try fastWindows(params)
    case "qa.shortcut":
        return try qaShortcut(params)
    case "native.apps":
        return try freshAppList(params)
    case "native.app.activate":
        return try nativeAppActivate(params)
    case "native.window.position":
        return try nativeWindowPosition(params)
    case "native.clipboard.status":
        return nativeClipboardStatus()
    case "ax.inspect":
        return try axInspect(params)
    case "ax.press":
        return try axPressNative(params)
    case "ax.set":
        return try axSetNative(params)
    case "stream.probe":
        return try streamProbe(params)
    case "qa.speed.batch":
        return try qaSpeedBatch135(params)
    case "qa.visual.batch":
        return try qaVisualBatch134(params)
    case "native.click":
        return try iaNativeClick134(params)
    case "fusion.observe":
        var q=params;q["fusion135"]=true
        return try iaVisionObserve(q)
    case "vision.observe":
        return try iaVisionObserve(params)
    case "fast.capture":
        return try fastCapture(params)

    default:
        throw EngineFailure("unknown_method", "未知原生方法：\(method)")
    }
}

func makeResponse(id: Any, ok: Bool, result: Any? = nil, error: [String: Any]? = nil) -> Data {
    var object: [String: Any] = ["id": id, "ok": ok]
    if let result { object["result"] = result }
    if let error { object["error"] = error }
    if let data = try? JSONSerialization.data(withJSONObject: object, options: []) {
        var line = data
        line.append(10)
        return line
    }
    return Data("{\"ok\":false,\"error\":{\"code\":\"serialization_error\",\"message\":\"原生服务响应编码失败\"}}\n".utf8)
}

final class EngineDaemon {
    private let root: URL
    private let socketPath: String
    private let token: String
    private let tokenPath: String
    private let lockDescriptor: Int32
    private let workers = DispatchQueue(label: "pc02.native.engine.connections", qos: .userInitiated, attributes: .concurrent)

    private init(root: URL, socketPath: String, tokenPath: String, token: String, lockDescriptor: Int32) {
        self.root = root
        self.socketPath = socketPath
        self.tokenPath = tokenPath
        self.token = token
        self.lockDescriptor = lockDescriptor
    }

    static func run(arguments: [String]) throws {
        signal(SIGPIPE, SIG_IGN)
        let home = FileManager.default.homeDirectoryForCurrentUser
        let root = home.appendingPathComponent("Library/Application Support/Independent Agent V1", isDirectory: true)
        let runDirectory = root.appendingPathComponent("run", isDirectory: true)
        try FileManager.default.createDirectory(at: runDirectory, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        chmod(runDirectory.path, 0o700)
        var socketPath = runDirectory.appendingPathComponent("native-engine.sock").path
        var tokenPath = runDirectory.appendingPathComponent("native-engine.token").path
        var index = 0
        while index < arguments.count {
            if arguments[index] == "--socket", index + 1 < arguments.count { socketPath = arguments[index + 1]; index += 2; continue }
            if arguments[index] == "--token-file", index + 1 < arguments.count { tokenPath = arguments[index + 1]; index += 2; continue }
            index += 1
        }
        guard socketPath.utf8.count < MemoryLayout.size(ofValue: sockaddr_un().sun_path) else {
            throw EngineFailure("socket_path_too_long", "Unix 套接字路径超过系统上限")
        }
        let lockPath = socketPath == runDirectory.appendingPathComponent("native-engine.sock").path ? runDirectory.appendingPathComponent("native-engine.lock").path : socketPath + ".lock"
        let lockDescriptor = open(lockPath, O_RDWR | O_CREAT | O_NOFOLLOW, 0o600)
        if lockDescriptor < 0 { throw EngineFailure("lock_failed", "无法打开原生服务单实例锁") }
        if flock(lockDescriptor, LOCK_EX | LOCK_NB) != 0 {
            close(lockDescriptor)
            EngineLog("已有原生服务实例持有锁，退出")
            return
        }
        var token = ""
        if let existing = try? String(contentsOfFile: tokenPath, encoding: .utf8).trimmingCharacters(in: .whitespacesAndNewlines),
           existing.count >= 48 {
            token = existing
        } else {
            var random = [UInt8](repeating: 0, count: 32)
            let status = SecRandomCopyBytes(kSecRandomDefault, random.count, &random)
            guard status == errSecSuccess else { throw EngineFailure("token_failed", "无法生成原生服务令牌") }
            token = random.map { String(format: "%02x", $0) }.joined()
            try Data((token + "\n").utf8).write(to: URL(fileURLWithPath: tokenPath), options: [.atomic])
            chmod(tokenPath, 0o600)
        }
        let daemon = EngineDaemon(root: root, socketPath: socketPath, tokenPath: tokenPath, token: token, lockDescriptor: lockDescriptor)
        try daemon.serve()
    }

    private func serve() throws {
        unlink(socketPath)
        let descriptor = socket(AF_UNIX, SOCK_STREAM, 0)
        if descriptor < 0 { throw EngineFailure("socket_failed", "无法创建原生服务套接字（errno \(errno)）") }
        defer { close(descriptor); unlink(socketPath); close(lockDescriptor) }
        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        let pathBytes = Array(socketPath.utf8)
        withUnsafeMutableBytes(of: &address.sun_path) { destination in
            for (offset, byte) in pathBytes.enumerated() where offset < destination.count - 1 {
                destination[offset] = byte
            }
        }
        let length = socklen_t(MemoryLayout<sockaddr_un>.size)
        let bindResult = withUnsafePointer(to: &address) { pointer -> Int32 in
            return pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) { socketPointer in
                return bind(descriptor, socketPointer, length)
            }
        }
        if bindResult != 0 { throw EngineFailure("bind_failed", "无法绑定原生服务套接字（errno \(errno)）") }
        chmod(socketPath, 0o600)
        if listen(descriptor, 32) != 0 { throw EngineFailure("listen_failed", "无法监听原生服务套接字（errno \(errno)）") }
        EngineLog("原生执行服务已启动 socket=\(socketPath) uid=\(getuid()) version=\(engineVersion)")
        while true {
            var peerAddress = sockaddr_un()
            var peerLength = socklen_t(MemoryLayout<sockaddr_un>.size)
            let client = withUnsafeMutablePointer(to: &peerAddress) { pointer -> Int32 in
                return pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) { socketPointer in
                    return accept(descriptor, socketPointer, &peerLength)
                }
            }
            if client < 0 {
                if errno == EINTR { continue }
                EngineLog("accept 失败（errno \(errno)）")
                break
            }
            var peerUID: uid_t = 0
            var peerGID: gid_t = 0
            if getpeereid(client, &peerUID, &peerGID) != 0 || peerUID != getuid() {
                EngineLog("拒绝非同 UID 的本地连接")
                close(client)
                continue
            }
            workers.async { [weak self] in
                self?.handleConnection(client)
            }
        }
    }

    private func handleConnection(_ descriptor: Int32) {
        defer { close(descriptor) }
        var buffer = Data()
        let maximumRequest = 16 * 1024 * 1024
        while true {
            var chunk = [UInt8](repeating: 0, count: 65536)
            let count = recv(descriptor, &chunk, chunk.count, 0)
            if count < 0 {
                if errno == EINTR { continue }
                break
            }
            if count == 0 { break }
            buffer.append(contentsOf: chunk[0..<count])
            if buffer.count > maximumRequest {
                let response = makeResponse(id: NSNull(), ok: false, error: ["code": "request_too_large", "message": "请求超过 16 MiB"])
                _ = response.withUnsafeBytes { send(descriptor, $0.baseAddress, response.count, 0) }
                break
            }
            while let newline = buffer.firstIndex(of: 10) {
                let line = buffer.subdata(in: 0..<newline)
                buffer.removeSubrange(0...newline)
                if line.isEmpty { continue }
                let response = process(line: line)
                let sent = response.withUnsafeBytes { raw -> Bool in
                    var offset = 0
                    while offset < response.count {
                        let written = send(descriptor, raw.baseAddress!.advanced(by: offset), response.count - offset, 0)
                        if written <= 0 {
                            if errno == EINTR { continue }
                            return false
                        }
                        offset += written
                    }
                    return true
                }
                if !sent { return }
            }
        }
    }

    private func process(line: Data) -> Data {
        guard let request = try? JSONSerialization.jsonObject(with: line) as? [String: Any] else {
            return makeResponse(id: NSNull(), ok: false, error: ["code": "invalid_json", "message": "请求必须是 JSON 对象"])
        }
        let id = request["id"] ?? NSNull()
        guard let supplied = request["token"] as? String, supplied == token else {
            return makeResponse(id: id, ok: false, error: ["code": "unauthorized", "message": "本地令牌无效"])
        }
        guard let method = request["method"] as? String else {
            return makeResponse(id: id, ok: false, error: ["code": "invalid_request", "message": "缺少 method"])
        }
        let params = request["params"] as? [String: Any] ?? [:]
        do {
            let result = try dispatchMethod(method, params)
            return makeResponse(id: id, ok: true, result: result)
        } catch {
            EngineLog("方法 \(method) 失败：\(errorMessage(error))")
            return makeResponse(
                id: id, ok: false,
                error: ["code": (error as? EngineFailure)?.code ?? "engine_error", "message": errorMessage(error)]
            )
        }
    }
}
