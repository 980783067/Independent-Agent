import Foundation
import Vision
import CoreML
import CoreVideo
import CoreGraphics

// 只在当前帧变化区域上执行 OCR。区域由 Metal 当前帧坐标产生，保留统一的全图像素坐标。
func iaPixelROI(_ buffer:CVPixelBuffer, bounds:CGRect, query:String) throws -> [String:Any] {
    let w=Double(CVPixelBufferGetWidth(buffer)),h=Double(CVPixelBufferGetHeight(buffer))
    let region=bounds.insetBy(dx:-16,dy:-16).intersection(CGRect(x:0,y:0,width:w,height:h))
    guard !region.isEmpty else {return ["status":"no_changed_region","verified":false]}
    let req=VNRecognizeTextRequest()
    req.recognitionLevel = .fast
    req.recognitionLanguages=["en-US","zh-Hans"]
    req.usesLanguageCorrection=false
    req.regionOfInterest=CGRect(x:region.minX/w,y:1-region.maxY/h,width:region.width/w,height:region.height/h)
    let start=DispatchTime.now().uptimeNanoseconds
    try VNImageRequestHandler(cvPixelBuffer:buffer,orientation:.up,options:[:]).perform([req])
    let rows=(req.results ?? []).compactMap { obs -> [String:Any]? in
        guard let c=obs.topCandidates(1).first else{return nil}
        let b=obs.boundingBox
        return ["text":c.string,"confidence":Double(c.confidence),"x":(req.regionOfInterest.minX+b.minX*req.regionOfInterest.width)*w,"y":(1-req.regionOfInterest.minY-b.maxY*req.regionOfInterest.height)*h,"width":b.width*req.regionOfInterest.width*w,"height":b.height*req.regionOfInterest.height*h]
    }
    return ["backend":"Vision CVPixelBuffer","elements":rows,"matches":rows.filter{!query.isEmpty && ($0["text"] as? String ?? "").localizedCaseInsensitiveContains(query)},"png_roundtrip":false,"duration_ms":Double(DispatchTime.now().uptimeNanoseconds-start)/1e6,"verified":true]
}

// Core ML 接口只接受已编译的本地模型；无权重时明确报告不可用，不伪造检测结果。
final class IAElementDetector {
    private let model:VNCoreMLModel
    init(compiledURL:URL) throws {
        let cfg=MLModelConfiguration();cfg.computeUnits = .all
        model=try VNCoreMLModel(for:MLModel(contentsOf:compiledURL,configuration:cfg))
    }
    func detect(_ buffer:CVPixelBuffer, roi:CGRect) throws -> [[String:Any]] {
        let req=VNCoreMLRequest(model:model)
        req.regionOfInterest=roi
        req.imageCropAndScaleOption = .scaleFit
        try VNImageRequestHandler(cvPixelBuffer:buffer,orientation:.up,options:[:]).perform([req])
        guard let observations=req.results as? [VNRecognizedObjectObservation] else {throw EngineFailure("invalid_model_output","模型必须输出界面目标检测框")}
        return observations.compactMap { o in
            guard let label=o.labels.first else{return nil}
            let b=o.boundingBox
            return ["label":label.identifier,"confidence":Double(label.confidence),"normalized_box":["x":b.minX,"y":1-b.maxY,"width":b.width,"height":b.height]]
        }
    }
}
