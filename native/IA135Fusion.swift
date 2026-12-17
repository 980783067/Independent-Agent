import Foundation
import CoreGraphics
import CoreML
private let ia135ModelLock=NSLock()
private var ia135Resident:IA135Detector?
private func ia135Rect(_ d:[String:Any])->CGRect?{
 func num(_ k:String)->Double?{
  if let n=d[k] as? Double{return n}
  if let n=d[k] as? CGFloat{return Double(n)}
  return (d[k] as? NSNumber)?.doubleValue
 }
 guard let x=num("x"),let y=num("y"),let w=num("width"),let h=num("height"),[x,y,w,h].allSatisfy({$0.isFinite}),w>0,h>0 else{return nil}
 return CGRect(x:x,y:y,width:w,height:h)
}
// 所有视觉坐标统一为截图左上角像素。AX 全局坐标仅转换为关联证据，不自动点击。
func ia135Fuse(img:CGImage,observed:[String:Any],query:String)throws->[String:Any]{
 ia135ModelLock.lock();defer{ia135ModelLock.unlock()}
 let t=DispatchTime.now().uptimeNanoseconds
 if ia135Resident==nil{
  let url=URL(fileURLWithPath:CommandLine.arguments[0]).deletingLastPathComponent().deletingLastPathComponent().appendingPathComponent("Resources/IconDetectV3.mlmodelc")
  ia135Resident=try IA135Detector(url:url)
 }
 let ready=DispatchTime.now().uptimeNanoseconds
 let det=try ia135Resident!.detect(img)
 let boxes=det["boxes"] as? [[String:Any]] ?? []
 let ocr=observed["elements"] as? [[String:Any]] ?? []
 let ax=observed["accessibility"] as? [String:Any]
 let elements=ax?["elements"] as? [[String:Any]] ?? []
 guard let geom=observed["window_bounds"] as? [String:Any],let win=ia135Rect(geom) else{throw EngineFailure("invalid_geometry","融合窗口坐标缺失")}
 let sx=Double(img.width)/win.width,sy=Double(img.height)/win.height
 var targets=[[String:Any]]()
 for item in ocr{
  guard let text=item["text"] as? String,let r=ia135Rect(item) else{continue}
  let center=CGPoint(x:r.midX,y:r.midY)
  let containing=boxes.compactMap{v->([String:Any],CGRect)? in
   guard let q=ia135Rect(v),q.contains(center),q.width*q.height<CGFloat(img.width*img.height)*0.75 else{return nil}
   return(v,q)
  }.sorted{$0.1.width*$0.1.height<$1.1.width*$1.1.height}
  let axMatches=elements.filter{v in
   guard let bounds=v["bounds"] as? [String:Any],let q=ia135Rect(bounds) else{return false}
   let p=CGRect(x:(q.minX-win.minX)*sx,y:(q.minY-win.minY)*sy,width:q.width*sx,height:q.height*sy)
   let names=[v["title"],v["description"],v["identifier"]].compactMap{$0 as? String}
   return p.contains(center) && names.contains(where:{$0.trimmingCharacters(in:.whitespacesAndNewlines).caseInsensitiveCompare(text.trimmingCharacters(in:.whitespacesAndNewlines)) == .orderedSame})
  }
  var v=item
  v["sources"]=["ocr"]+(containing.isEmpty ? []:["coreml"])+(axMatches.isEmpty ? []:["ax"])
  if let first=containing.first{v["detector_box"]=first.0}
  v["ax_matches"]=axMatches
  // 仅证据融合；动作需经过唯一目标、前置条件及输入保护。
  targets.append(v)
 }
 let needle=query.trimmingCharacters(in:.whitespacesAndNewlines)
 let matched=targets.filter{!needle.isEmpty && ($0["text"] as? String ?? "").trimmingCharacters(in:.whitespacesAndNewlines).caseInsensitiveCompare(needle) == .orderedSame}
 var result=observed
 result["detector"]=det;result["fused_elements"]=targets;result["fused_matches"]=matched
 result["fusion_unique"]=matched.count==1;result["model_load_ms"]=Double(ready-t)/1e6
 result["fusion_ms"]=Double(DispatchTime.now().uptimeNanoseconds-ready)/1e6
 result["action_dispatched"]=false
 return result
}
