import Foundation
import AppKit
import ApplicationServices
import CoreGraphics

// 应用枚举仅返回进程身份与前台状态，不启动子进程。
func nativeAppList(_ p:[String:Any]) -> [String:Any] {
    let started=DispatchTime.now().uptimeNanoseconds
    let front=NSWorkspace.shared.frontmostApplication?.processIdentifier
    let rows:[[String:Any]]=NSWorkspace.shared.runningApplications.filter{$0.activationPolicy == .regular && !$0.isTerminated}.map{a in
        ["pid":Int(a.processIdentifier),"bundle_id":a.bundleIdentifier ?? "","name":a.localizedName ?? "","frontmost":a.processIdentifier==front,"hidden":a.isHidden]
    }
    return ["apps":rows,"count":rows.count,"verified":true,"backend":"NSWorkspace","duration_ms":Double(DispatchTime.now().uptimeNanoseconds-started)/1e6]
}
// 仅激活已运行且明确匹配身份的应用，不启动任意程序。
func nativeAppActivate(_ p:[String:Any]) throws -> [String:Any] {
    try fastInputGuard()
    guard let pid=p["pid"] as? Int,pid>0,pid<=Int(Int32.max),let bundle=p["app"] as? String,
          let a=NSRunningApplication(processIdentifier:pid_t(pid)),a.bundleIdentifier==bundle,!a.isTerminated else{throw EngineFailure("target_mismatch","应用身份不匹配")}
    let started=DispatchTime.now().uptimeNanoseconds
    let accepted=a.activate(options:[])
    for _ in 0..<20 {
        if (try freshFrontPID())==pid{return ["verified":true,"backend":"NSWorkspace","duration_ms":Double(DispatchTime.now().uptimeNanoseconds-started)/1e6]}
        usleep(20000)
    }
    return ["verified":false,"dispatched":accepted,"backend":"NSWorkspace"]
}
// 原生窗口位置写入及回读；不支持关闭窗口等不可逆操作。
func nativeWindowPosition(_ p:[String:Any]) throws -> [String:Any] {
    try fastInputGuard()
    let win=try axWindow(p)
    guard let old=axRect(win),let x=p["x"] as? Double,let y=p["y"] as? Double,x.isFinite,y.isFinite,
          abs(x-old.minX)<=500,abs(y-old.minY)<=500 else{throw EngineFailure("invalid_parameter","窗口坐标无效或位移超过本阶段限值")}
    var point=CGPoint(x:x,y:y)
    guard let value=AXValueCreate(.cgPoint,&point) else{throw EngineFailure("invalid_parameter","无法构造窗口坐标")}
    try fastInputGuard()
    let started=DispatchTime.now().uptimeNanoseconds
    let status=AXUIElementSetAttributeValue(win,kAXPositionAttribute as CFString,value)
    guard status == .success else{throw EngineFailure("ax_position_failed","窗口移动失败：\(status.rawValue)")}
    var after=axRect(win) ?? old
    for _ in 0..<10 {
        if abs(after.minX-x)<=2 && abs(after.minY-y)<=2 {break}
        usleep(20000);after=axRect(win) ?? after
    }
    return ["verified":abs(after.minX-x)<=2 && abs(after.minY-y)<=2,"backend":"AXPosition","before":["x":old.minX,"y":old.minY],"after":["x":after.minX,"y":after.minY],"duration_ms":Double(DispatchTime.now().uptimeNanoseconds-started)/1e6]
}
// 剪贴板验收使用隔离命名板，绝不覆盖用户正在使用的系统剪贴板。
func nativeClipboardQA(_ p:[String:Any]) throws -> [String:Any] {
    guard let text=p["text"] as? String,text.utf8.count<=4096 else{throw EngineFailure("invalid_parameter","验收文本过长")}
    let started=DispatchTime.now().uptimeNanoseconds
    let board=NSPasteboard(name:NSPasteboard.Name("local.pc02.qa."+UUID().uuidString))
    defer{board.releaseGlobally()}
    board.clearContents()
    guard board.setString(text,forType:.string) else{throw EngineFailure("clipboard_write_failed","命名剪贴板写入失败")}
    return ["verified":board.string(forType:.string)==text,"backend":"NSPasteboard","scope":"isolated_test","duration_ms":Double(DispatchTime.now().uptimeNanoseconds-started)/1e6]
}
func nativeClipboardStatus() -> [String:Any] {
    let board=NSPasteboard.general
    return ["change_count":board.changeCount,"has_text":board.types?.contains(.string) ?? false,"verified":true,"backend":"NSPasteboard","scope":"metadata_only"]
}
