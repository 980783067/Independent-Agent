// V1.3.3 原生接口：候选版，沿用已存在的同 UID、令牌校验。
import Foundation
import AppKit
import CoreGraphics
import ScreenCaptureKit
import ImageIO
import UniformTypeIdentifiers

func fastWindows(_ p:[String:Any]) throws -> [String:Any] {
    let start=DispatchTime.now().uptimeNanoseconds
    let requestedPID=p["pid"] as? Int
    let requestedApp=p["app"] as? String
    let apps=(try freshWorkspace()["apps"] as? [[String:Any]]) ?? []
    let byPID=Dictionary(uniqueKeysWithValues:apps.compactMap{a in (a["pid"] as? Int).map{($0,a)}})
    guard let rows=CGWindowListCopyWindowInfo([.optionAll,.excludeDesktopElements],kCGNullWindowID) as? [[String:Any]] else {
        throw EngineFailure("window_enumeration_failed","原生窗口列表不可用")
    }
    let out:[[String:Any]]=rows.compactMap{ row in
        guard let pid=row[kCGWindowOwnerPID as String] as? Int,
              let wid=row[kCGWindowNumber as String] as? Int,
              let layer=row[kCGWindowLayer as String] as? Int,layer==0,
              let bounds=row[kCGWindowBounds as String] as? [String:Any],
              let rect=CGRect(dictionaryRepresentation:bounds as CFDictionary),rect.width>1,rect.height>1 else{return nil}
        let app=byPID[pid]
        if let requestedPID=requestedPID,requestedPID != pid{return nil}
        if let requestedApp=requestedApp,requestedApp.lowercased() != (app?["bundle_id"] as? String)?.lowercased() && requestedApp.lowercased() != (app?["name"] as? String)?.lowercased(){return nil}
        return ["window_id":wid,"pid":pid,"app":app?["bundle_id"] as? String ?? "",
                "app_name":app?["name"] as? String ?? "",
                "window_title":row[kCGWindowName as String] as? String ?? "",
                "layer":layer,"is_on_screen":row[kCGWindowIsOnscreen as String] as? Bool ?? false,
                "bounds":["x":rect.minX,"y":rect.minY,"width":rect.width,"height":rect.height],
                "observation_capability":"geometry_only"]
    }
    return ["windows":out,"count":out.count,"verified":true,"backend":"coregraphics","duration_ms":Double(DispatchTime.now().uptimeNanoseconds-start)/1e6]
}

func fastInputGuard() throws {
    let session=sessionStatus()
    guard session["gui_session_available"] as? Bool == true, session["screen_locked"] as? Bool == false else {
        throw EngineFailure("gui_session_locked","图形会话不可用")
    }
    guard AXIsProcessTrusted(),CGPreflightPostEventAccess() else{throw EngineFailure("input_permission_required","需要事件合成授权")}
    let home=FileManager.default.homeDirectoryForCurrentUser.path
    for path in [home+"/Library/Application Support/Independent Agent V1/run/control.json",home+"/Library/Application Support/Independent Agent Standby/bridge/control.json"] {
        if let data=FileManager.default.contents(atPath:path),
           let s=try? JSONSerialization.jsonObject(with:data) as? [String:Any] {
            if s["manual_takeover"] as? Bool == true || s["emergency_stop"] as? Bool == true {
                throw EngineFailure("manual_takeover","用户接管或急停已启用")
            }
        }
    }
    guard let idle=session["hid_idle_seconds"] as? Double,idle>=0.75 else {
        throw EngineFailure("user_input_active","检测到近期输入，拒绝原生点击")
    }
}
// 只支持单次左键，必须明确窗口、前台进程、实际命中窗口；复杂动作仍走原有路径。
func fastClick(_ p:[String:Any]) throws -> [String:Any] {
    try fastInputGuard()
    guard let x=p["x"] as? Double,let y=p["y"] as? Double,x.isFinite,y.isFinite,
          let wid=p["window_id"] as? Int,let pid=p["pid"] as? Int,
          (try freshFrontPID()) == pid else {
        throw EngineFailure("target_mismatch","必须明确当前前台窗口及进程")
    }
    let point=CGPoint(x:x,y:y)
    guard let rows=CGWindowListCopyWindowInfo([.optionOnScreenOnly,.excludeDesktopElements],kCGNullWindowID) as? [[String:Any]],
          let hit=rows.first(where:{r in
            guard r[kCGWindowLayer as String] as? Int == 0,
                  let b=r[kCGWindowBounds as String] as? [String:Any],
                  let rect=CGRect(dictionaryRepresentation:b as CFDictionary) else{return false}
            return rect.contains(point)
          }),hit[kCGWindowNumber as String] as? Int == wid,hit[kCGWindowOwnerPID as String] as? Int == pid else {
        throw EngineFailure("target_occluded","目标窗口不是该坐标处的最上层普通窗口")
    }
    let start=DispatchTime.now().uptimeNanoseconds
    guard let source=CGEventSource(stateID:.hidSystemState),
          let down=CGEvent(mouseEventSource:source,mouseType:.leftMouseDown,mouseCursorPosition:point,mouseButton:.left),
          let up=CGEvent(mouseEventSource:source,mouseType:.leftMouseUp,mouseCursorPosition:point,mouseButton:.left) else {
        throw EngineFailure("event_creation_failed","无法构造鼠标事件")
    }
    down.post(tap:.cghidEventTap);up.post(tap:.cghidEventTap)
    return ["dispatched":true,"verified":false,"verification":"requires_application_state_readback","duration_ms":Double(DispatchTime.now().uptimeNanoseconds-start)/1e6]
}

// 使用实际截图验证能力，不以预检布尔值代替采集。限制输出尺寸，防止大对象占满通道。
@available(macOS 14.0,*)
func iaCaptureImage(_ p:[String:Any]) throws -> (CGImage,Double) {
    guard CGPreflightScreenCaptureAccess() else {throw EngineFailure("screen_capture_permission_required","候选 Worker 未获屏幕录制授权")}
    let start=DispatchTime.now().uptimeNanoseconds
    let sem=DispatchSemaphore(value:0)
    final class Box:@unchecked Sendable {var value:CGImage?;var error:Error?}
    let box=Box()
    Task.detached {
        defer{sem.signal()}
        do {
            let share=try await SCShareableContent.excludingDesktopWindows(false,onScreenWindowsOnly:true)
            let filter:SCContentFilter
            var width:Int,height:Int
            if let wid=p["window_id"] as? Int {
                guard let win=share.windows.first(where:{Int($0.windowID)==wid}) else {throw EngineFailure("window_not_found","截图目标不可用")}
                filter=SCContentFilter(desktopIndependentWindow:win)
                width=Int(win.frame.width);height=Int(win.frame.height)
            }else{
                let index=p["screen_index"] as? Int ?? 0
                guard index>=0,index<share.displays.count else{throw EngineFailure("display_not_found","屏幕编号无效")}
                let display=share.displays[index]
                filter=SCContentFilter(display:display,excludingWindows:[])
                width=display.width;height=display.height
            }
            let original=p["native_pixels"] as? Bool == true
            let pixelScale=original ? Double(filter.pointPixelScale) : 1.0
            let maxSide=original ? 4096 : max(160,min(p["max_side"] as? Int ?? 1280,1920))
            let scale=min(pixelScale,Double(maxSide)/Double(max(width,height)))
            let cfg=SCStreamConfiguration()
            cfg.width=max(1,Int(Double(width)*scale));cfg.height=max(1,Int(Double(height)*scale));cfg.showsCursor=false
            if p["window_id"] != nil {cfg.ignoreShadowsSingleWindow=true}
            let image=try await SCScreenshotManager.captureImage(contentFilter:filter,configuration:cfg)
            box.value=image
        }catch{box.error=error}
    }
    guard sem.wait(timeout:.now()+12) == .success else{throw EngineFailure("capture_timeout","原生截图超时")}
    if let err=box.error{throw err}
    guard let value=box.value else{throw EngineFailure("capture_failed","截图没有结果")}
    return (value,Double(DispatchTime.now().uptimeNanoseconds-start)/1e6)
}


@available(macOS 14.0,*)
func fastCapture(_ p:[String:Any]) throws -> [String:Any] {
    let start=DispatchTime.now().uptimeNanoseconds
    let (image,_)=try iaCaptureImage(p)
    let data=NSMutableData()
    guard let dest=CGImageDestinationCreateWithData(data,UTType.png.identifier as CFString,1,nil) else {throw EngineFailure("encode_failed","PNG编码失败")}
    CGImageDestinationAddImage(dest,image,nil)
    guard CGImageDestinationFinalize(dest),data.length>24,data.length<=8*1024*1024 else {throw EngineFailure("encode_failed","PNG编码异常或超限")}
    return ["verified":true,"backend":"ScreenCaptureKit","width":image.width,"height":image.height,"bytes":data.length,"png_base64":(data as Data).base64EncodedString(),"duration_ms":Double(DispatchTime.now().uptimeNanoseconds-start)/1e6]
}

// 候选事件路径：仅向已确认的前台进程投递，避免把快捷键发送给其他应用。
func qaEventTarget(_ p:[String:Any]) throws -> (pid_t,AXUIElement) {
    try fastInputGuard()
    guard let pid=p["pid"] as? Int,pid>0,pid<=Int(Int32.max),
          (try freshFrontPID()) == pid else{
        throw EngineFailure("target_mismatch","目标不是当前前台进程")
    }
    let window=try axWindow(p)
    let app=AXUIElementCreateApplication(pid_t(pid))
    guard let focused=axRead(app,kAXFocusedWindowAttribute as String),
          CFEqual(focused,window) else{throw EngineFailure("target_mismatch","焦点窗口与指定窗口不一致")}
    return (pid_t(pid),window)
}
func qaShortcut(_ p:[String:Any]) throws -> [String:Any] {
    let (pid,_)=try qaEventTarget(p)
    guard p["shortcut"] as? String == "cmd+a",
          let source=CGEventSource(stateID:.hidSystemState),
          let down=CGEvent(keyboardEventSource:source,virtualKey:0,keyDown:true),
          let up=CGEvent(keyboardEventSource:source,virtualKey:0,keyDown:false) else{
        throw EngineFailure("invalid_parameter","验收版仅允许全选快捷键")
    }
    let app=AXUIElementCreateApplication(pid)
    guard let focused=axRead(app,kAXFocusedUIElementAttribute as String),CFGetTypeID(focused)==AXUIElementGetTypeID() else{throw EngineFailure("no_editable_focus","没有文本焦点")}
    let el=unsafeBitCast(focused,to:AXUIElement.self)
    guard ["AXTextArea","AXTextField"].contains(axString(el,kAXRoleAttribute as String)),axString(el,kAXSubroleAttribute as String) != "AXSecureTextField" else{throw EngineFailure("no_editable_focus","仅普通文本控件")}
    try fastInputGuard()
    let start=DispatchTime.now().uptimeNanoseconds
    down.flags = .maskCommand;up.flags = .maskCommand
    down.postToPid(pid);usleep(30000);up.postToPid(pid)
    usleep(70000)
    let selected=axString(el,kAXSelectedTextAttribute as String)
    let value=axString(el,kAXValueAttribute as String)
    return ["dispatched":true,"verified":!value.isEmpty && selected==value,"backend":"CGEvent.postToPid","duration_ms":Double(DispatchTime.now().uptimeNanoseconds-start)/1e6]
}
// 仅支持明确窗口中的单次左键，检查全局坐标是否实际命中目标。
func qaPointClick(_ p:[String:Any]) throws -> [String:Any] {
    let (pid,win)=try qaEventTarget(p)
    guard let x=p["x"] as? Double,let y=p["y"] as? Double,x.isFinite,y.isFinite,let rect=axRect(win),rect.contains(CGPoint(x:x,y:y)),
          let wid=p["window_id"] as? Int else{throw EngineFailure("invalid_parameter","点击坐标不在目标窗口")}
    let point=CGPoint(x:x,y:y)
    guard let rows=CGWindowListCopyWindowInfo([.optionOnScreenOnly,.excludeDesktopElements],kCGNullWindowID) as? [[String:Any]],
          let hit=rows.first(where:{r in
            guard r[kCGWindowLayer as String] as? Int == 0,let b=r[kCGWindowBounds as String] as? [String:Any],let rect=CGRect(dictionaryRepresentation:b as CFDictionary) else{return false}
            return rect.contains(point)
          }),hit[kCGWindowNumber as String] as? Int == wid,hit[kCGWindowOwnerPID as String] as? Int == Int(pid) else{throw EngineFailure("target_occluded","点击目标被遮挡")}
    guard let source=CGEventSource(stateID:.hidSystemState),
          let down=CGEvent(mouseEventSource:source,mouseType:.leftMouseDown,mouseCursorPosition:point,mouseButton:.left),
          let up=CGEvent(mouseEventSource:source,mouseType:.leftMouseUp,mouseCursorPosition:point,mouseButton:.left) else{throw EngineFailure("event_creation_failed","鼠标事件构造失败")}
    try fastInputGuard()
    let start=DispatchTime.now().uptimeNanoseconds
    down.setIntegerValueField(.mouseEventClickState,value:1);up.setIntegerValueField(.mouseEventClickState,value:1)
    down.postToPid(pid);usleep(40000);up.postToPid(pid)
    return ["dispatched":true,"verified":false,"backend":"CGEvent.postToPid","duration_ms":Double(DispatchTime.now().uptimeNanoseconds-start)/1e6]
}
