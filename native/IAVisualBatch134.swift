import Foundation
import AppKit
import ApplicationServices
import ScreenCaptureKit
import CoreMedia
import CoreVideo
import Metal
import Vision
import CoreML
private let batchLock=NSLock()
private func qe(_ c:String)->EngineFailure{EngineFailure(c,c)}
private func gate134(_ pid:Int,_ wid:Int,_ pt:CGPoint)throws{
guard AXIsProcessTrusted(),CGPreflightPostEventAccess(),try iaSpeedFrontPID()==pid else{throw qe("front_or_permission")}
for rel in ["Independent Agent V1/run/control.json","Independent Agent Standby/bridge/control.json"]{
let u=FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Application Support/"+rel)
guard let d=try? Data(contentsOf:u),let r=try? JSONSerialization.jsonObject(with:d) as? [String:Any],r["manual_takeover"] as? Bool == false,r["emergency_stop"] as? Bool == false else{throw qe("control_blocked")}
}
guard let rows=CGWindowListCopyWindowInfo([.optionOnScreenOnly,.excludeDesktopElements],kCGNullWindowID) as? [[String:Any]],let hit=rows.first(where:{r in
guard r[kCGWindowLayer as String] as? Int==0,let b=r[kCGWindowBounds as String] as? [String:Any],let rect=CGRect(dictionaryRepresentation:b as CFDictionary) else{return false}
return rect.contains(pt)
}),hit[kCGWindowNumber as String] as? Int==wid,hit[kCGWindowOwnerPID as String] as? Int==pid else{throw qe("target_occluded")}
}
func click134(_ pid:Int,_ wid:Int,_ pt:CGPoint)throws->Double{
try fastInputGuard();try gate134(pid,wid,pt)
guard let src=CGEventSource(stateID:.hidSystemState),let move=CGEvent(mouseEventSource:src,mouseType:.mouseMoved,mouseCursorPosition:pt,mouseButton:.left),let d=CGEvent(mouseEventSource:src,mouseType:.leftMouseDown,mouseCursorPosition:pt,mouseButton:.left),let u=CGEvent(mouseEventSource:src,mouseType:.leftMouseUp,mouseCursorPosition:pt,mouseButton:.left) else{throw qe("event_creation")}
let t=DispatchTime.now().uptimeNanoseconds
// 已在目标处时无需重复移动；移动时保持此前验收的稳定等待。
if let pos=CGEvent(source:nil)?.location,hypot(pos.x-pt.x,pos.y-pt.y)<2 {
    try gate134(pid,wid,pt)
}else{
    guard CGWarpMouseCursorPosition(pt) == .success else{throw qe("warp")}
    move.post(tap:.cghidEventTap);usleep(120000);try gate134(pid,wid,pt)
}
guard let p=CGEvent(source:nil)?.location,hypot(p.x-pt.x,p.y-pt.y)<3 else{throw qe("pointer_changed")}
d.setIntegerValueField(.mouseEventClickState,value:1);u.setIntegerValueField(.mouseEventClickState,value:1)
d.post(tap:.cghidEventTap);usleep(50000);u.post(tap:.cghidEventTap)
return Double(DispatchTime.now().uptimeNanoseconds-t)/1e6
}
func click135Measured(_ pid:Int,_ wid:Int,_ pt:CGPoint)throws->[String:Double]{
let all=DispatchTime.now().uptimeNanoseconds
func ms(_ from:UInt64)->Double{Double(DispatchTime.now().uptimeNanoseconds-from)/1e6}
var metrics=[String:Double]()
try fastInputGuard();metrics["guard_ms"]=ms(all)
let g1=DispatchTime.now().uptimeNanoseconds
try gate134(pid,wid,pt);metrics["gate1_ms"]=ms(g1)
guard let src=CGEventSource(stateID:.hidSystemState),let move=CGEvent(mouseEventSource:src,mouseType:.mouseMoved,mouseCursorPosition:pt,mouseButton:.left),let d=CGEvent(mouseEventSource:src,mouseType:.leftMouseDown,mouseCursorPosition:pt,mouseButton:.left),let u=CGEvent(mouseEventSource:src,mouseType:.leftMouseUp,mouseCursorPosition:pt,mouseButton:.left) else{throw qe("event_creation")}
let t=DispatchTime.now().uptimeNanoseconds
var moved=false
// 已在目标处时无需重复移动；移动时保持此前验收的稳定等待。
if let pos=CGEvent(source:nil)?.location,hypot(pos.x-pt.x,pos.y-pt.y)<2 {
    let g2=DispatchTime.now().uptimeNanoseconds;try gate134(pid,wid,pt);metrics["gate2_ms"]=ms(g2)
}else{
    guard CGWarpMouseCursorPosition(pt) == .success else{throw qe("warp")}
    move.post(tap:.cghidEventTap);moved=true
    // 候选值：缩短稳定等待，但不跳过第二次实时焦点、命中窗口和控制状态检查。
    usleep(25000)
    metrics["move_ms"]=ms(t)
    let g2=DispatchTime.now().uptimeNanoseconds;try gate134(pid,wid,pt);metrics["gate2_ms"]=ms(g2)
}
guard let p=CGEvent(source:nil)?.location,hypot(p.x-pt.x,p.y-pt.y)<3 else{throw qe("pointer_changed")}
d.setIntegerValueField(.mouseEventClickState,value:1);u.setIntegerValueField(.mouseEventClickState,value:1)
let sent=DispatchTime.now().uptimeNanoseconds
d.post(tap:.cghidEventTap);usleep(20000);u.post(tap:.cghidEventTap)
metrics["send_ms"]=ms(sent)
metrics["native_ms"]=ms(t);metrics["total_ms"]=ms(all);metrics["moved"]=moved ? 1:0;return metrics
}
func click135Origin(_ pid:Int,_ wid:Int,_ pt:CGPoint,_ monitor:IA135OriginMonitor)throws->[String:Double]{
let all=DispatchTime.now().uptimeNanoseconds
func ms(_ from:UInt64)->Double{Double(DispatchTime.now().uptimeNanoseconds-from)/1e6}
var metrics=[String:Double]()
try monitor.check();try fastInputGuard();metrics["guard_ms"]=ms(all)
let g1=DispatchTime.now().uptimeNanoseconds
try gate134(pid,wid,pt);metrics["gate1_ms"]=ms(g1)
guard let src=CGEventSource(stateID:.hidSystemState),let move=CGEvent(mouseEventSource:src,mouseType:.mouseMoved,mouseCursorPosition:pt,mouseButton:.left),let d=CGEvent(mouseEventSource:src,mouseType:.leftMouseDown,mouseCursorPosition:pt,mouseButton:.left),let u=CGEvent(mouseEventSource:src,mouseType:.leftMouseUp,mouseCursorPosition:pt,mouseButton:.left) else{throw qe("event_creation")}
let t=DispatchTime.now().uptimeNanoseconds
var moved=false
// 已在目标处时无需重复移动；移动时保持此前验收的稳定等待。
if let pos=CGEvent(source:nil)?.location,hypot(pos.x-pt.x,pos.y-pt.y)<2 {
    let g2=DispatchTime.now().uptimeNanoseconds;try gate134(pid,wid,pt);metrics["gate2_ms"]=ms(g2)
}else{
    guard CGWarpMouseCursorPosition(pt) == .success else{throw qe("warp")}
    let token=try monitor.send(move,.mouseMoved);try monitor.confirm(token);moved=true
    // 候选值：缩短稳定等待，但不跳过第二次实时焦点、命中窗口和控制状态检查。
    usleep(NSRunningApplication(processIdentifier:pid_t(pid))?.bundleIdentifier=="org.blenderfoundation.blender" ? 120000 : 25000)
    metrics["move_ms"]=ms(t)
    let g2=DispatchTime.now().uptimeNanoseconds;try gate134(pid,wid,pt);metrics["gate2_ms"]=ms(g2)
}
guard let p=CGEvent(source:nil)?.location,hypot(p.x-pt.x,p.y-pt.y)<3 else{throw qe("pointer_changed")}
d.setIntegerValueField(.mouseEventClickState,value:1);u.setIntegerValueField(.mouseEventClickState,value:1)
let sent=DispatchTime.now().uptimeNanoseconds
try monitor.check();try gate134(pid,wid,pt);try monitor.check()
var needsRelease=false
defer{if needsRelease{_ = try? monitor.send(u,.leftMouseUp,release:true)}}
let down=try monitor.send(d,.leftMouseDown);needsRelease=true
try monitor.confirm(down);usleep(NSRunningApplication(processIdentifier:pid_t(pid))?.bundleIdentifier=="org.blenderfoundation.blender" ? 50000 : 20000)
let up=try monitor.send(u,.leftMouseUp,release:true);needsRelease=false
try monitor.confirm(up)
metrics["send_ms"]=ms(sent)
metrics["native_ms"]=ms(t);metrics["total_ms"]=ms(all);metrics["moved"]=moved ? 1:0;return metrics
}
private func classify134(_ m:MLModel,_ b:CVPixelBuffer,_ x:Int,_ y:Int)throws->String{
CVPixelBufferLockBaseAddress(b,.readOnly);defer{CVPixelBufferUnlockBaseAddress(b,.readOnly)}
guard let p=CVPixelBufferGetBaseAddress(b),x>=0,y>=0,x<CVPixelBufferGetWidth(b),y<CVPixelBufferGetHeight(b) else{throw qe("sample_outside")}
let v=p.assumingMemoryBound(to:UInt8.self),n=y*CVPixelBufferGetBytesPerRow(b)+4*x
let f=try MLDictionaryFeatureProvider(dictionary:["r":Double(v[n+2])/255,"g":Double(v[n+1])/255,"b":Double(v[n])/255])
return try m.prediction(from:f).featureValue(for:"kind")?.stringValue ?? ""
}
@available(macOS 14.0,*)
func qaVisualBatch134(_ p:[String:Any])throws->[String:Any]{
guard batchLock.try() else{throw qe("qa_busy")};defer{batchLock.unlock()}
guard let pid=p["pid"] as? Int,let wid=p["window_id"] as? Int,let n=p["count"] as? Int,(1...100).contains(n),NSRunningApplication(processIdentifier:pid_t(pid))?.bundleIdentifier=="local.pc02.visual.batch.fixture" else{throw qe("fixture_only")}
guard CGPreflightScreenCaptureAccess() else{throw qe("screen_capture_permission_required")}
let sem=DispatchSemaphore(value:0)
final class Box:@unchecked Sendable{var r:[String:Any]?}
let box=Box()
Task.detached{
var stream:SCStream?,probe:StreamDiffProbe?,done=0
var cycles=[Double](),ocrs=[Double](),sends=[Double](),err=""
let begin=DispatchTime.now().uptimeNanoseconds,deadline=begin+UInt64(200_000_000_000)
do{
let url=FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Application Support/Independent Agent V1/workspace/IA-V134-LoopQA/UIElement.mlmodelc")
let model=try MLModel(contentsOf:url,configuration:MLModelConfiguration())
let share=try await SCShareableContent.excludingDesktopWindows(false,onScreenWindowsOnly:true)
guard let win=share.windows.first(where:{Int($0.windowID)==wid && Int($0.owningApplication?.processID ?? 0)==pid}),let gpu=MTLCreateSystemDefaultDevice() else{throw qe("target_missing")}
let out=try StreamDiffProbe(probeDevice:gpu);probe=out
let cfg=SCStreamConfiguration();cfg.width=Int(win.frame.width);cfg.height=Int(win.frame.height);cfg.pixelFormat=kCVPixelFormatType_32BGRA;cfg.queueDepth=3;cfg.showsCursor=false;cfg.ignoreShadowsSingleWindow=true;cfg.minimumFrameInterval=CMTime(value:1,timescale:30)
let st=SCStream(filter:SCContentFilter(desktopIndependentWindow:win),configuration:cfg,delegate:nil);stream=st
try st.addStreamOutput(out,type:.screen,sampleHandlerQueue:out.frameQueue);try await st.startCapture()
func identify(_ i:Int,_ after:Int)async throws->(Int,[String:Any]){
let until=min(deadline,DispatchTime.now().uptimeNanoseconds+8_000_000_000),target=String(format:"ACTION %03d",i)
var last=after
while DispatchTime.now().uptimeNanoseconds<until{
if let snap=out.frameQueue.sync(execute:{()->(CVPixelBuffer,CGRect,Int)? in
guard let b=out.previous?.0,out.frames>last else{return nil}
return(b,out.currentROI ?? CGRect(x:0,y:0,width:CVPixelBufferGetWidth(b),height:CVPixelBufferGetHeight(b)),out.frames)
}){
last=snap.2;let t=DispatchTime.now().uptimeNanoseconds
let full=CGRect(x:0,y:0,width:CVPixelBufferGetWidth(snap.0),height:CVPixelBufferGetHeight(snap.0))
var r=try iaPixelROI(snap.0,bounds:snap.1,query:target)
if (r["matches"] as? [[String:Any]])?.count != 1{r=try iaPixelROI(snap.0,bounds:full,query:target)}
if let h=r["matches"] as? [[String:Any]],h.count==1,let x=h[0]["x"] as? Double,let y=h[0]["y"] as? Double,let w=h[0]["width"] as? Double{
ocrs.append(Double(DispatchTime.now().uptimeNanoseconds-t)/1e6)
guard try classify134(model,snap.0,Int(x+w/2),Int(y-8))=="button" else{throw qe("model_rejected")}
return(snap.2,h[0])
}
}
try await Task.sleep(nanoseconds:40000000)
}
throw qe("vision_state_timeout")
}
var state=try await identify(0,0)
for i in 0..<n{
let t=DispatchTime.now().uptimeNanoseconds
try await Task.sleep(nanoseconds:800000000)
guard DispatchTime.now().uptimeNanoseconds<deadline,let x=state.1["x"] as? Double,let y=state.1["y"] as? Double,let w=state.1["width"] as? Double,let h=state.1["height"] as? Double else{throw qe("deadline_or_coordinates")}
sends.append(try click134(pid,wid,CGPoint(x:win.frame.minX+x+w/2,y:win.frame.minY+y+h/2)))
state=try await identify(i+1,state.0);done+=1;cycles.append(Double(DispatchTime.now().uptimeNanoseconds-t)/1e6)
}
}catch{err=String(describing:error)}
if let st=stream{try? await st.stopCapture()}
let elapsed=Double(DispatchTime.now().uptimeNanoseconds-begin)/1e9
func med(_ a:[Double])->Double?{let s=a.sorted();return s.isEmpty ? nil:s[s.count/2]}
var r:[String:Any]=["requested":n,"completed":done,"verified":done==n && err.isEmpty,"error":err,"elapsed_s":elapsed,"single_stream":true,"png_roundtrip":false]
r["median_ocr_ms"]=med(ocrs);r["median_click_ms"]=med(sends);r["median_cycle_ms"]=med(cycles)
if let q=probe{r["stream"]=q.result(seconds:elapsed)}
box.r=r;sem.signal()
}
guard sem.wait(timeout:.now()+215) == .success,let r=box.r else{throw qe("batch_timeout")}
return r
}

// 明确目标窗口及坐标的单次动作。不能将事件发送当作业务结果。
func iaNativeClick134(_ p:[String:Any])throws->[String:Any]{
 guard let pid=p["pid"] as? Int,pid>0,let wid=p["window_id"] as? Int,wid>0,let x=p["x"] as? Double,let y=p["y"] as? Double,x.isFinite,y.isFinite else{throw qe("invalid_target")}
 try fastInputGuard()
 let monitor=IA135OriginMonitor()
 defer{monitor.close()}
 try monitor.start()
 let t=try click135Origin(pid,wid,CGPoint(x:x,y:y),monitor)
 try monitor.check()
 let r=monitor.report()
 return ["dispatched":true,"verified":false,"verification":"requires_state_readback","duration_ms":t["total_ms"] ?? 0,"backend":"CoreGraphics+OriginMonitor","origin":r]
}

import CoreImage
@available(macOS 14.0,*)
func qaSpeedBatch135(_ p:[String:Any])throws->[String:Any]{
guard batchLock.try() else{throw qe("qa_busy")};defer{batchLock.unlock()}
guard let pid=p["pid"] as? Int,let wid=p["window_id"] as? Int,let n=p["count"] as? Int,(1...100).contains(n),NSRunningApplication(processIdentifier:pid_t(pid))?.bundleIdentifier=="local.pc02.visual.batch.fixture" else{throw qe("fixture_only")}
guard CGPreflightScreenCaptureAccess() else{throw qe("screen_capture_permission_required")}
let sem=DispatchSemaphore(value:0)
final class Box:@unchecked Sendable{var r:[String:Any]?}
let box=Box()
Task.detached{
var stream:SCStream?,probe:StreamDiffProbe?,done=0
let monitor=IA135OriginMonitor()
var cycles=[Double](),ocrs=[Double](),sends=[Double](),postTimes=[Double](),detectMetrics=[Double](),roiCount=0,fullCount=0,err=""
var breakdown=[[String:Double]](),reused=0,revalidated=0
let begin=DispatchTime.now().uptimeNanoseconds,deadline=begin+UInt64(200_000_000_000)
do{
let url=URL(fileURLWithPath:CommandLine.arguments[0]).deletingLastPathComponent().deletingLastPathComponent().appendingPathComponent("Resources/IconDetectV3.mlmodelc")
let model=try IA135Detector(url:url)
let ci=CIContext(options:[.cacheIntermediates:false])
var detects=[Double](),roiHits=0,fullHits=0

let share=try await SCShareableContent.excludingDesktopWindows(false,onScreenWindowsOnly:true)
guard let win=share.windows.first(where:{Int($0.windowID)==wid && Int($0.owningApplication?.processID ?? 0)==pid}),let gpu=MTLCreateSystemDefaultDevice() else{throw qe("target_missing")}
let out=try StreamDiffProbe(probeDevice:gpu);probe=out
let cfg=SCStreamConfiguration();cfg.width=Int(win.frame.width);cfg.height=Int(win.frame.height);cfg.pixelFormat=kCVPixelFormatType_32BGRA;cfg.queueDepth=3;cfg.showsCursor=false;cfg.ignoreShadowsSingleWindow=true;cfg.minimumFrameInterval=CMTime(value:1,timescale:30)
let st=SCStream(filter:SCContentFilter(desktopIndependentWindow:win),configuration:cfg,delegate:nil);stream=st
try st.addStreamOutput(out,type:.screen,sampleHandlerQueue:out.frameQueue);try await st.startCapture();try fastInputGuard();try monitor.start()
func identify(_ i:Int,_ after:Int)async throws->(Int,[String:Any]){
let until=min(deadline,DispatchTime.now().uptimeNanoseconds+8_000_000_000),target=String(format:"ACTION %03d",i)
var last=after
while DispatchTime.now().uptimeNanoseconds<until{
try monitor.check()
if let snap=out.frameQueue.sync(execute:{()->(CVPixelBuffer,CGRect,Int)? in
guard let b=out.previous?.0,out.frames>last else{return nil}
return(b,out.currentROI ?? CGRect(x:0,y:0,width:CVPixelBufferGetWidth(b),height:CVPixelBufferGetHeight(b)),out.frames)
}){
last=snap.2;let t=DispatchTime.now().uptimeNanoseconds
let full=CGRect(x:0,y:0,width:CVPixelBufferGetWidth(snap.0),height:CVPixelBufferGetHeight(snap.0))
var r=try iaPixelROI(snap.0,bounds:snap.1,query:target)
if (r["matches"] as? [[String:Any]])?.count != 1{r=try iaPixelROI(snap.0,bounds:full,query:target);fullHits+=1}else{roiHits+=1}
if let h=r["matches"] as? [[String:Any]],h.count==1,let x=h[0]["x"] as? Double,let y=h[0]["y"] as? Double,let w=h[0]["width"] as? Double{
ocrs.append(Double(DispatchTime.now().uptimeNanoseconds-t)/1e6)
guard let hgt=h[0]["height"] as? Double else{throw qe("invalid_ocr_box")}
let center=CGPoint(x:x+w/2,y:y+hgt/2)
let im=CIImage(cvPixelBuffer:snap.0)
guard let cg=ci.createCGImage(im,from:im.extent) else{throw qe("image_conversion")}
let detection=try model.detect(cg)
if let dt=detection["total_ms"] as? Double{detects.append(dt)}
let boxes=detection["boxes"] as? [[String:Double]] ?? []
guard boxes.contains(where:{b in
 guard let bx=b["x"],let by=b["y"],let bw=b["width"],let bh=b["height"] else{return false}
 return CGRect(x:bx,y:by,width:bw,height:bh).contains(center) && bw*bh<Double(full.width*full.height)*0.75
}) else{throw qe("model_rejected")}
guard (h[0]["text"] as? String ?? "").trimmingCharacters(in:.whitespacesAndNewlines)==target else{throw qe("ambiguous_text")}
return(snap.2,h[0])
}
}
try await Task.sleep(nanoseconds:40000000)
}
throw qe("vision_state_timeout")
}
var state=try await identify(0,0)
for i in 0..<n{
let t=DispatchTime.now().uptimeNanoseconds
// 不再固定等待850ms；持续检查实时 HID 空闲值，原750ms安全门不变。
while true{
 try monitor.check()
 let ss=sessionStatus()
 guard ss["gui_session_available"] as? Bool==true,ss["screen_locked"] as? Bool==false,DispatchTime.now().uptimeNanoseconds<deadline else{throw qe("session_or_deadline")}
 if let idle=ss["hid_idle_seconds"] as? Double,idle>=0.75{break}
 try await Task.sleep(nanoseconds:10_000_000)
}
// 如果等待期间出现新帧，重新识别最新画面，防止使用过期坐标。
let freshness=out.frameQueue.sync{(out.frames,out.lastChangedFrame,out.lastUncertainFrame)}
if freshness.0>state.0{
 if freshness.1<=state.0 && freshness.2<=state.0 {
  // 只复用同一窗口且差分连续为零的视觉证据，仍检查几何和实时输入门。
  state=(freshness.0,state.1);reused+=1
 }else{
  state=try await identify(i,state.0);revalidated+=1
 }
}
let rows=try fastWindows(["pid":pid])
guard let rw=(rows["windows"] as? [[String:Any]])?.first(where:{$0["window_id"] as? Int==wid && $0["is_on_screen"] as? Bool==true}),let d=rw["bounds"] as? [String:Any] else{throw qe("stale_window")}
func num(_ k:String)->Double?{if let v=d[k] as? CGFloat{return Double(v)};return (d[k] as? NSNumber)?.doubleValue}
guard num("x")==Double(win.frame.minX),num("y")==Double(win.frame.minY),num("width")==Double(win.frame.width),num("height")==Double(win.frame.height) else{throw qe("geometry_changed")}
guard DispatchTime.now().uptimeNanoseconds<deadline,let x=state.1["x"] as? Double,let y=state.1["y"] as? Double,let w=state.1["width"] as? Double,let h=state.1["height"] as? Double else{throw qe("deadline_or_coordinates")}
try monitor.check()
let m=try click135Origin(pid,wid,CGPoint(x:win.frame.minX+x+w/2,y:win.frame.minY+y+h/2),monitor)
sends.append(m["native_ms"]!);breakdown.append(m)
let dispatched=DispatchTime.now().uptimeNanoseconds

state=try await identify(i+1,state.0)
postTimes.append(Double(DispatchTime.now().uptimeNanoseconds-dispatched)/1e6)
done+=1;cycles.append(Double(DispatchTime.now().uptimeNanoseconds-t)/1e6)
detectMetrics=detects;roiCount=roiHits;fullCount=fullHits
}
}catch{err=String(describing:error)}
let origin=monitor.report();monitor.close()
if let st=stream{try? await st.stopCapture()}
let elapsed=Double(DispatchTime.now().uptimeNanoseconds-begin)/1e9
func med(_ a:[Double])->Double?{let s=a.sorted();return s.isEmpty ? nil:s[s.count/2]}
var r:[String:Any]=["requested":n,"completed":done,"verified":done==n && err.isEmpty,"error":err,"elapsed_s":elapsed,"single_stream":true,"png_roundtrip":false]
r["click_breakdown"]=breakdown;r["unchanged_frame_reuses"]=reused;r["changed_frame_revalidations"]=revalidated;r["model_runs"]=detectMetrics.count;r["median_total_click_ms"]=med(breakdown.compactMap{$0["total_ms"]});r["median_post_verify_ms"]=med(postTimes);r["median_detector_ms"]=med(detectMetrics);r["roi_hits"]=roiCount;r["full_fallbacks"]=fullCount;r["input_guard_seconds"]=0.75;r["origin"]=origin;r["median_ocr_ms"]=med(ocrs);r["median_click_ms"]=med(sends);r["median_cycle_ms"]=med(cycles)
if let q=probe{r["stream"]=q.result(seconds:elapsed)}
box.r=r;sem.signal()
}
guard sem.wait(timeout:.now()+215) == .success,let r=box.r else{throw qe("batch_timeout")}
return r
}
