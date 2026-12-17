import Foundation
import CoreGraphics
import ApplicationServices
import IOKit.hid

// 限定隔离验收：只统计来源和类别，不读取或保存键值、文字或坐标。
final class IA135OriginMonitor: @unchecked Sendable {
 private let lock=NSLock()
 private let started=DispatchSemaphore(value:0),finished=DispatchSemaphore(value:0)
 private var halt=false,ready=false,closing=false
 private var why="",heartbeat:UInt64=0
 private var pending:[Int64:CGEventType]=[:],acked=Set<Int64>()
 private var own=0,unknown=0,hardware=0,devices=0,issued=0
 private var tap:CFMachPort?
 private func latch(_ reason:String){
  if !halt {halt=true;why=reason}
 }
 func receive(_ type:CGEventType,_ event:CGEvent){
  lock.lock();defer{lock.unlock()}
  if type == .tapDisabledByTimeout || type == .tapDisabledByUserInput {latch("event_tap_disabled");return}
  let marker=event.getIntegerValueField(.eventSourceUserData)
  let pid=event.getIntegerValueField(.eventSourceUnixProcessID)
  if let expected=pending[marker],expected==type,pid==Int64(getpid()){
   pending.removeValue(forKey:marker);acked.insert(marker);own+=1
  }else{unknown+=1;latch("unknown_input")}
 }
 func physical(_ result:IOReturn){
  lock.lock();defer{lock.unlock()}
  if result==kIOReturnSuccess{hardware+=1;latch("physical_input")}
  else{latch("hid_callback_error")}
 }
 func start()throws{
  Thread.detachNewThread{self.loop()}
  guard started.wait(timeout:.now()+3) == .success else{throw EngineFailure("monitor_start_timeout","输入监测启动超时")}
  try check()
 }
 private func loop(){
  defer{finished.signal()}
  let ctx=Unmanaged.passUnretained(self).toOpaque()
  let types:[CGEventType]=[.mouseMoved,.leftMouseDown,.leftMouseUp,.rightMouseDown,.rightMouseUp,.otherMouseDown,.otherMouseUp,.leftMouseDragged,.rightMouseDragged,.otherMouseDragged,.scrollWheel,.keyDown,.keyUp,.flagsChanged]
  let mask=types.reduce(CGEventMask(0)){$0 | (CGEventMask(1)<<$1.rawValue)}
  guard CGPreflightListenEventAccess(),let t=CGEvent.tapCreate(tap:.cgSessionEventTap,place:.headInsertEventTap,options:.listenOnly,eventsOfInterest:mask,callback:{_,type,event,c in
   if let c=c{Unmanaged<IA135OriginMonitor>.fromOpaque(c).takeUnretainedValue().receive(type,event)}
   return Unmanaged.passUnretained(event)
  },userInfo:ctx),let rl=CFRunLoopGetCurrent(),let source=CFMachPortCreateRunLoopSource(kCFAllocatorDefault,t,0) else{
   lock.lock();latch("tap_unavailable");lock.unlock();started.signal();return
  }
  CFRunLoopAddSource(rl,source,.defaultMode);CGEvent.tapEnable(tap:t,enable:true)
  let mgr=IOHIDManagerCreate(kCFAllocatorDefault,0)
  IOHIDManagerSetDeviceMatchingMultiple(mgr,[[kIOHIDDeviceUsagePageKey:1,kIOHIDDeviceUsageKey:2],[kIOHIDDeviceUsagePageKey:1,kIOHIDDeviceUsageKey:6],[kIOHIDDeviceUsagePageKey:1,kIOHIDDeviceUsageKey:7]] as CFArray)
  IOHIDManagerRegisterInputValueCallback(mgr,{c,result,_,_ in
   if let c=c{Unmanaged<IA135OriginMonitor>.fromOpaque(c).takeUnretainedValue().physical(result)}
  },ctx)
  IOHIDManagerScheduleWithRunLoop(mgr,rl,CFRunLoopMode.defaultMode.rawValue)
  let opened=IOHIDManagerOpen(mgr,0)
  let initial=(IOHIDManagerCopyDevices(mgr) as? Set<IOHIDDevice>) ?? []
  defer{
   IOHIDManagerUnscheduleFromRunLoop(mgr,rl,CFRunLoopMode.defaultMode.rawValue);IOHIDManagerClose(mgr,0)
   CGEvent.tapEnable(tap:t,enable:false);CFRunLoopRemoveSource(rl,source,.defaultMode);CFMachPortInvalidate(t)
   lock.lock();tap=nil;ready=false;lock.unlock()
  }
  lock.lock()
  tap=t;devices=initial.count;heartbeat=DispatchTime.now().uptimeNanoseconds
  if opened != kIOReturnSuccess || initial.isEmpty{latch("hid_unavailable")}
  ready=true;lock.unlock();started.signal()
  while true {
   _=CFRunLoopRunInMode(.defaultMode,0.01,false)
   let current=(IOHIDManagerCopyDevices(mgr) as? Set<IOHIDDevice>) ?? []
   lock.lock()
   if current != initial {latch("hid_device_set_changed")}
   if !CGEvent.tapIsEnabled(tap:t){latch("tap_not_enabled")}
   heartbeat=DispatchTime.now().uptimeNanoseconds
   let done=closing;lock.unlock()
   if done{break}
  }
 }
 func check()throws{
  lock.lock();defer{lock.unlock()}
  let now=DispatchTime.now().uptimeNanoseconds
  if !ready || heartbeat==0 || now-heartbeat>250_000_000 || !CGPreflightListenEventAccess(){latch("monitor_unhealthy")}
  if halt{throw EngineFailure("origin_stop",why)}
 }
 // 只允许已登记的同进程、同类型、一次性标记；必须收到独立监听回执。
 func send(_ event:CGEvent,_ type:CGEventType,release:Bool=false)throws->Int64{
  if !release {try check()}
  lock.lock()
  if halt && !release {let r=why;lock.unlock();throw EngineFailure("origin_stop",r)}
  if !pending.isEmpty && !release {latch("pending_event");lock.unlock();throw EngineFailure("origin_stop","pending_event")}
  var token=Int64.random(in:1...Int64.max)
  while pending[token] != nil || acked.contains(token){token=Int64.random(in:1...Int64.max)}
  pending[token]=type;issued+=1;lock.unlock()
  event.setIntegerValueField(.eventSourceUserData,value:token);event.post(tap:.cghidEventTap)
  return token
 }
 func confirm(_ token:Int64)throws{
  let end=DispatchTime.now().uptimeNanoseconds+250_000_000
  while DispatchTime.now().uptimeNanoseconds<end{
   try check()
   lock.lock();let ok=acked.remove(token) != nil;lock.unlock()
   if ok{return}
   Thread.sleep(forTimeInterval:0.002)
  }
  lock.lock();latch("event_ack_timeout");lock.unlock()
  throw EngineFailure("origin_stop","event_ack_timeout")
 }
 func close(){
  lock.lock();closing=true;lock.unlock();_ = finished.wait(timeout:.now()+2)
 }
 func report()->[String:Any]{
  lock.lock();defer{lock.unlock()}
  return ["issued":issued,"own_confirmed":own,"unknown":unknown,"hardware_callbacks":hardware,"devices":devices,"latched":halt,"reason":why,"pending":pending.count,"privacy":"counts_only"]
 }
}
