import Foundation
import AppKit
import Vision
import ImageIO
import CoreML
import Metal

// OCR 输出统一采用左上角原点的截图像素坐标，避免将 Vision 的归一化坐标直接作为鼠标坐标。
func iaRecognize(_ image: CGImage, query: String, accurate: Bool, roi: CGRect = CGRect(x:0,y:0,width:1,height:1)) throws -> [String:Any] {
    let start=DispatchTime.now().uptimeNanoseconds
    let req=VNRecognizeTextRequest()
    req.recognitionLevel=accurate ? .accurate : .fast
    req.recognitionLanguages=["zh-Hans","en-US"]
    req.usesLanguageCorrection=accurate
    req.regionOfInterest=roi
    try VNImageRequestHandler(cgImage:image,orientation:.up,options:[:]).perform([req])
    let w=Double(image.width),h=Double(image.height)
    let rows=(req.results ?? []).compactMap { observation -> [String:Any]? in
        guard let c=observation.topCandidates(1).first else{return nil}
        let b=observation.boundingBox
        return ["text":c.string,"confidence":Double(c.confidence),"x":(roi.minX+b.minX*roi.width)*w,"y":(1-roi.minY-b.maxY*roi.height)*h,"width":b.width*roi.width*w,"height":b.height*roi.height*h]
    }
    let needle=query.trimmingCharacters(in:.whitespacesAndNewlines)
    let hits=needle.isEmpty ? [] : rows.filter { ($0["text"] as? String ?? "").localizedCaseInsensitiveContains(needle) }
    return ["backend":"Apple Vision","width":image.width,"height":image.height,"elements":rows,"matches":hits,"ambiguous":hits.count>1,"unique_match":hits.count==1,"duration_ms":Double(DispatchTime.now().uptimeNanoseconds-start)/1e6]
}

// 只读候选动作：不发送任何鼠标事件，不将 OCR 成功误判为操作成功。
func iaVisionObserve(_ p:[String:Any]) throws -> [String:Any] {
    guard let pid=p["pid"] as? Int,pid>0,let wid=p["window_id"] as? Int,wid>0 else{throw EngineFailure("invalid_parameter","需要 PID 和窗口 ID")}
    let first=try fastWindows(["pid":pid])
    guard let before=(first["windows"] as? [[String:Any]])?.first(where:{$0["window_id"] as? Int==wid && $0["is_on_screen"] as? Bool==true}) else{throw EngineFailure("target_mismatch","窗口身份不匹配")}
    let (img,captureMS)=try iaCaptureImage(p)
    let second=try fastWindows(["pid":pid])
    guard let after=(second["windows"] as? [[String:Any]])?.first(where:{$0["window_id"] as? Int==wid && $0["is_on_screen"] as? Bool==true}) else{throw EngineFailure("stale_window","采集期间窗口关闭")}
    func bounds(_ row:[String:Any])throws->[String:Double]{
        guard let d=row["bounds"] as? [String:Any] else{throw EngineFailure("invalid_geometry","窗口几何缺失")}
        var r=[String:Double]()
        for k in ["x","y","width","height"]{
            if let v=d[k] as? CGFloat {r[k]=Double(v)}
            else if let v=d[k] as? NSNumber{r[k]=v.doubleValue}
            else{throw EngineFailure("invalid_geometry","窗口几何数值类型异常 "+k)}
        }
        return r
    }
    let b=try bounds(before),c=try bounds(after)
    guard b==c else{throw EngineFailure("stale_window","采集前后窗口几何不同 "+String(describing:b)+" -> "+String(describing:c))}
    var roi=CGRect(x:0,y:0,width:1,height:1)
    if let r=p["roi"] as? [String:Double] {
        guard let x=r["x"],let y=r["y"],let w=r["width"],let h=r["height"],[x,y,w,h].allSatisfy({$0.isFinite}),x>=0,y>=0,w>0,h>0,x+w<=1,y+h<=1 else{throw EngineFailure("invalid_roi","局部区域必须为左上角原点归一化坐标")}
        roi=CGRect(x:x,y:1-y-h,width:w,height:h)
    }
    var out:[String:Any]
    if p["crop_ocr"] as? Bool == true {
        out=try iaCropRecognize(img,query:p["query"] as? String ?? "",roi:roi)
    }else{
        out=try iaRecognize(img,query:p["query"] as? String ?? "",accurate:p["accurate"] as? Bool ?? true,roi:roi)
    }
    out["capture_ms"]=captureMS;out["png_roundtrip"]=false;out["verified"]=true;out["action_dispatched"]=false
    out["coordinate_space"]="image_pixels_top_left"
    out["window_id"]=wid;out["pid"]=pid;out["window_bounds"]=c
    if let title=after["window_title"] as? String,!title.isEmpty{
        do {
            let ax=try axInspect(["pid":pid,"window_id":wid,"window_title":title,"limit":160])
            out["accessibility"]=ax
        }catch{out["accessibility_status"]="unavailable"}
    }
    if p["fusion135"] as? Bool == true {out=try ia135Fuse(img:img,observed:out,query:p["query"] as? String ?? "")}
    return out
}

// 物理裁剪顶部工具栏，以原始像素及单词边界框定位，不依赖整屏缩放。
func iaCropRecognize(_ img:CGImage,query:String,roi:CGRect)throws->[String:Any]{
    let start=DispatchTime.now().uptimeNanoseconds
    let w=Double(img.width),h=Double(img.height)
    let r=CGRect(x:roi.minX*w,y:(1-roi.maxY)*h,width:roi.width*w,height:roi.height*h).integral.intersection(CGRect(x:0,y:0,width:w,height:h))
    guard let crop=img.cropping(to:r),r.width>=1,r.height>=1 else{throw EngineFailure("invalid_roi","裁剪失败")}
    let scale=min(3.0,4096.0/max(r.width,r.height))
    guard let ctx=CGContext(data:nil,width:Int(r.width*scale),height:Int(r.height*scale),bitsPerComponent:8,bytesPerRow:0,space:CGColorSpaceCreateDeviceRGB(),bitmapInfo:CGImageAlphaInfo.premultipliedLast.rawValue) else{throw EngineFailure("image_context","图像上下文失败")}
    ctx.interpolationQuality = .high
    ctx.draw(crop,in:CGRect(x:0,y:0,width:ctx.width,height:ctx.height))
    guard let enlarged=ctx.makeImage() else{throw EngineFailure("image_context","放大失败")}
    let req=VNRecognizeTextRequest()
    req.recognitionLevel = .fast
    req.recognitionLanguages=["en-US"]
    req.usesLanguageCorrection=false
    try VNImageRequestHandler(cgImage:enlarged,orientation:.up,options:[:]).perform([req])
    var rows=[[String:Any]](),hits=[[String:Any]]()
    func item(_ text:String,_ confidence:Float,_ b:CGRect)->[String:Any]{
        ["text":text,"confidence":Double(confidence),"x":r.minX+b.minX*r.width,"y":r.minY+(1-b.maxY)*r.height,"width":b.width*r.width,"height":b.height*r.height]
    }
    let target=query.trimmingCharacters(in:.whitespacesAndNewlines)
    for o in req.results ?? []{
        guard let c=o.topCandidates(1).first else{continue}
        rows.append(item(c.string,c.confidence,o.boundingBox))
        guard !target.isEmpty else{continue}
        var startIndex=c.string.startIndex
        while startIndex<c.string.endIndex,let range=c.string.range(of:target,options:[.caseInsensitive],range:startIndex..<c.string.endIndex){
            let before=range.lowerBound==c.string.startIndex || !c.string[c.string.index(before:range.lowerBound)].isLetter
            let after=range.upperBound==c.string.endIndex || !c.string[range.upperBound].isLetter
            if before && after,let b=try? c.boundingBox(for:range){hits.append(item(String(c.string[range]),c.confidence,b.boundingBox))}
            startIndex=range.upperBound
        }
    }
    return ["backend":"Apple Vision cropped native pixels","width":img.width,"height":img.height,"elements":rows,"matches":hits,"unique_match":hits.count==1,"ambiguous":hits.count>1,"duration_ms":Double(DispatchTime.now().uptimeNanoseconds-start)/1e6,"crop_scale":scale]
}
