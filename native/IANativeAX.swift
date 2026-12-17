import Foundation
import AppKit
import ApplicationServices
import CoreGraphics

// AX 原生候选：只允许显式 PID、窗口与唯一控件匹配，不使用失效的元素编号。
func axRead(_ el:AXUIElement,_ key:String)->CFTypeRef? {
    var v:CFTypeRef?
    return AXUIElementCopyAttributeValue(el,key as CFString,&v) == .success ? v : nil
}
func axString(_ el:AXUIElement,_ key:String)->String { axRead(el,key) as? String ?? "" }
func axElements(_ el:AXUIElement,_ key:String)->[AXUIElement] { axRead(el,key) as? [AXUIElement] ?? [] }
func axRect(_ el:AXUIElement)->CGRect? {
    guard let p=axRead(el,kAXPositionAttribute as String),let s=axRead(el,kAXSizeAttribute as String),
          CFGetTypeID(p)==AXValueGetTypeID(),CFGetTypeID(s)==AXValueGetTypeID() else{return nil}
    var point=CGPoint.zero,size=CGSize.zero
    guard AXValueGetValue(unsafeBitCast(p,to:AXValue.self),.cgPoint,&point),
          AXValueGetValue(unsafeBitCast(s,to:AXValue.self),.cgSize,&size) else{return nil}
    return CGRect(origin:point,size:size)
}
func axActions(_ el:AXUIElement)->[String] {
    var names:CFArray?
    guard AXUIElementCopyActionNames(el,&names) == .success else{return []}
    return names as? [String] ?? []
}
func axWindow(_ p:[String:Any]) throws -> AXUIElement {
    guard AXIsProcessTrusted() else{throw EngineFailure("ax_permission_required","需要辅助功能权限")}
    guard let pid=p["pid"] as? Int,pid>0,pid<=Int(Int32.max),let title=p["window_title"] as? String,!title.isEmpty,
          let app=NSRunningApplication(processIdentifier:pid_t(pid)), !app.isTerminated else{throw EngineFailure("invalid_parameter","需要有效 PID 与完整窗口标题")}
    if let bundle=p["app"] as? String,app.bundleIdentifier?.lowercased() != bundle.lowercased(){throw EngineFailure("target_mismatch","应用身份不匹配")}
    let root=AXUIElementCreateApplication(pid_t(pid))
    AXUIElementSetMessagingTimeout(root,0.5)
    let all=axElements(root,kAXWindowsAttribute as String)
    let windows=all.filter{axString($0,kAXTitleAttribute as String)==title}
    if let wid=p["window_id"] as? Int {
        let cg=try fastWindows(["pid":pid])
        guard let row=(cg["windows"] as? [[String:Any]])?.first(where:{$0["window_id"] as? Int==wid && $0["is_on_screen"] as? Bool==true}),let bounds=row["bounds"] as? [String:Any] else{throw EngineFailure("target_mismatch","窗口 ID 不匹配")}
        func num(_ k:String)->Double?{
            if let v=bounds[k] as? CGFloat{return Double(v)}
            return (bounds[k] as? NSNumber)?.doubleValue
        }
        guard let x=num("x"),let y=num("y"),let w=num("width"),let h=num("height") else{throw EngineFailure("invalid_geometry","窗口几何缺失")}
        let near=all.filter{el in
            guard let r=axRect(el) else{return false}
            return abs(r.minX-x)<=3 && abs(r.minY-y)<=3 && abs(r.width-w)<=3 && abs(r.height-h)<=3
        }
        guard near.count==1 else{throw EngineFailure("target_ambiguous","AX 与 CG 窗口几何未唯一匹配")}
        return near[0]
    }
    guard windows.count==1 else{throw EngineFailure("target_ambiguous","目标窗口不存在或不唯一")}
    return windows[0]
}
func axWalk(_ root:AXUIElement, limit:Int)->([AXUIElement],Bool) {
    var result=[AXUIElement](), queue=[(root,0)], i=0
    var seen=Set<AXUIElement>()
    let deadline=DispatchTime.now().uptimeNanoseconds+1_500_000_000
    while i<queue.count && result.count<limit && DispatchTime.now().uptimeNanoseconds<deadline {
        let (el,depth)=queue[i];i+=1
        guard seen.insert(el).inserted else{continue}
        result.append(el)
        if depth<16 {
            for child in axElements(el,kAXChildrenAttribute as String).prefix(limit) {
                if queue.count>=limit*3 {break}
                queue.append((child,depth+1))
            }
        }
    }
    return (result,i<queue.count)
}
func axInspect(_ p:[String:Any]) throws -> [String:Any] {
    let start=DispatchTime.now().uptimeNanoseconds
    let win=try axWindow(p)
    let (nodes,truncated)=axWalk(win,limit:max(1,min(p["limit"] as? Int ?? 160,300)))
    let rows=nodes.map{ el -> [String:Any] in
        let role=axString(el,kAXRoleAttribute as String),sub=axString(el,kAXSubroleAttribute as String)
        var r:[String:Any]=["role":role,"subrole":sub,"title":axString(el,kAXTitleAttribute as String),"description":axString(el,kAXDescriptionAttribute as String),"identifier":axString(el,kAXIdentifierAttribute as String),"actions":axActions(el)]
        // 不读取密码框内容，文本值只在显式请求时返回。
        if p["include_values"] as? Bool == true,["AXTextArea","AXTextField"].contains(role),sub != "AXSecureTextField"{
            r["value"]=String(axString(el,kAXValueAttribute as String).prefix(4096))
        }
        if let b=axRect(el){r["bounds"]=["x":b.minX,"y":b.minY,"width":b.width,"height":b.height]}
        return r
    }
    return ["elements":rows,"count":rows.count,"truncated":truncated,"verified":true,"backend":"Accessibility","duration_ms":Double(DispatchTime.now().uptimeNanoseconds-start)/1e6]
}
func axSelect(_ p:[String:Any]) throws -> AXUIElement {
    let win=try axWindow(p)
    guard let role=p["role"] as? String,!role.isEmpty else{throw EngineFailure("invalid_parameter","必须指定控件角色")}
    let (nodes,truncated)=axWalk(win,limit:300)
    guard !truncated else{throw EngineFailure("target_ambiguous","控件树不完整，拒绝操作")}
    let matches=nodes.filter{ el in
        if axString(el,kAXRoleAttribute as String) != role{return false}
        for (param,key) in [("subrole",kAXSubroleAttribute as String),("title",kAXTitleAttribute as String),("identifier",kAXIdentifierAttribute as String)]{
            if let value=p[param] as? String,axString(el,key) != value{return false}
        }
        return true
    }
    guard matches.count==1 else{throw EngineFailure("target_ambiguous","控件不唯一或不存在")}
    return matches[0]
}
func axPressNative(_ p:[String:Any]) throws -> [String:Any] {
    try fastInputGuard()
    let start=DispatchTime.now().uptimeNanoseconds
    let el=try axSelect(p)
    guard axActions(el).contains(kAXPressAction as String) else{throw EngineFailure("ax_action_unsupported","控件不支持 AXPress")}
    try fastInputGuard()
    let status=AXUIElementPerformAction(el,kAXPressAction as CFString)
    guard status == .success else{throw EngineFailure("ax_press_failed","AXPress 返回 \(status.rawValue)")}
    return ["dispatched":true,"verified":false,"backend":"AXPress","duration_ms":Double(DispatchTime.now().uptimeNanoseconds-start)/1e6]
}
func axSetNative(_ p:[String:Any]) throws -> [String:Any] {
    try fastInputGuard()
    let start=DispatchTime.now().uptimeNanoseconds
    guard let text=p["text"] as? String,text.utf8.count<=16384 else{throw EngineFailure("invalid_parameter","文本长度超限")}
    let el=try axSelect(p)
    let role=axString(el,kAXRoleAttribute as String),sub=axString(el,kAXSubroleAttribute as String)
    guard ["AXTextArea","AXTextField"].contains(role),sub != "AXSecureTextField" else{throw EngineFailure("ax_role_unsupported","拒绝非普通文本控件")}
    var settable:DarwinBoolean=false
    guard AXUIElementIsAttributeSettable(el,kAXValueAttribute as CFString,&settable) == .success,settable.boolValue else{throw EngineFailure("ax_value_readonly","控件值不可写")}
    try fastInputGuard()
    let status=AXUIElementSetAttributeValue(el,kAXValueAttribute as CFString,text as CFString)
    guard status == .success else{throw EngineFailure("ax_set_failed","AXValue 返回 \(status.rawValue)")}
    let matched=axString(el,kAXValueAttribute as String)==text
    return ["dispatched":true,"verified":matched,"backend":"AXValue","duration_ms":Double(DispatchTime.now().uptimeNanoseconds-start)/1e6]
}
