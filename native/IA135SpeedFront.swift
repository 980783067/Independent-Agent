import Foundation
import AppKit
import ApplicationServices
import CoreGraphics

// 直接读取系统当前焦点应用，而不是每次启动一个查询进程。
func iaSpeedFrontPID() throws -> Int {
 let system=AXUIElementCreateSystemWide()
 AXUIElementSetMessagingTimeout(system,0.25)
 var value:CFTypeRef?
 let status=AXUIElementCopyAttributeValue(system,kAXFocusedApplicationAttribute as CFString,&value)
 if status == .success,let obj=value,CFGetTypeID(obj)==AXUIElementGetTypeID(){
  let el=unsafeBitCast(obj,to:AXUIElement.self)
  var pid:pid_t=0
  if AXUIElementGetPid(el,&pid) == .success && pid>0{return Int(pid)}
 }
 // 无法取得实时 AX 焦点时，仍使用已经验收的独立查询。
 return try freshFrontPID()
}
