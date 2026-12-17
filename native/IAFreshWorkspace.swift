import Foundation
import AppKit

// 独立进程获得新鲜系统应用清单，仅输出进程元数据。
func workspaceSnapshot() -> [String:Any] {
    let front=NSWorkspace.shared.frontmostApplication?.processIdentifier ?? 0
    let rows:[[String:Any]]=NSWorkspace.shared.runningApplications.filter{!$0.isTerminated}.map{a in
        ["pid":Int(a.processIdentifier),"bundle_id":a.bundleIdentifier ?? "","name":a.localizedName ?? "",
         "frontmost":a.processIdentifier==front,"hidden":a.isHidden,"regular":a.activationPolicy == .regular]
    }
    return ["apps":rows,"front_pid":Int(front)]
}
func freshWorkspace() throws -> [String:Any] {
    let p=Process(),pipe=Pipe()
    p.executableURL=URL(fileURLWithPath:CommandLine.arguments[0])
    p.arguments=["--workspace-snapshot"]
    p.standardInput=FileHandle.nullDevice;p.standardOutput=pipe;p.standardError=FileHandle.nullDevice
    try p.run()
    DispatchQueue.global().asyncAfter(deadline:.now()+2) {if p.isRunning{p.terminate()}}
    let data=pipe.fileHandleForReading.readDataToEndOfFile()
    p.waitUntilExit()
    guard p.terminationStatus==0,data.count<=1024*1024,
          let result=try JSONSerialization.jsonObject(with:data) as? [String:Any],
          result["apps"] is [[String:Any]],result["front_pid"] is Int else{
        throw EngineFailure("workspace_refresh_failed","实时应用状态查询失败，拒绝使用旧缓存")
    }
    return result
}
func freshFrontPID() throws -> Int {
    guard let pid=try freshWorkspace()["front_pid"] as? Int,pid>0 else{throw EngineFailure("workspace_refresh_failed","无法确认前台进程")}
    return pid
}
private let snapshotLock=NSLock()
private var lastSnapshot:([String:Any],UInt64)?
func freshAppList(_ p:[String:Any]) throws -> [String:Any] {
    let t=DispatchTime.now().uptimeNanoseconds
    let maxAge=max(0,min(p["max_age_ms"] as? Int ?? 0,150))
    snapshotLock.lock();defer{snapshotLock.unlock()}
    let snap:[String:Any]
    var cached=false
    var age=0.0
    if maxAge>0,let last=lastSnapshot, t>=last.1,Double(t-last.1)/1e6<=Double(maxAge) {
        snap=last.0;cached=true;age=Double(t-last.1)/1e6
    } else {
        snap=try freshWorkspace()
        lastSnapshot=(snap,DispatchTime.now().uptimeNanoseconds)
    }
    let rows=(snap["apps"] as? [[String:Any]] ?? []).filter{$0["regular"] as? Bool == true}
    return ["apps":rows,"count":rows.count,"backend":"NSWorkspace","fresh":!cached,"cached":cached,"cache_age_ms":age,"verified":true,"duration_ms":Double(DispatchTime.now().uptimeNanoseconds-t)/1e6]
}
