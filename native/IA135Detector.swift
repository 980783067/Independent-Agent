import Foundation
import CoreGraphics
import CoreML
struct IA135Box {
 let rect:CGRect
 let score:Double
}
func ia135IoU(_ a:CGRect,_ b:CGRect)->Double{
 let r=a.intersection(b);if r.isNull || r.isEmpty{return 0}
 let i=r.width*r.height
 let u=a.width*a.height+b.width*b.height-i
 return u>0 ? Double(i/u):0
}
func ia135NMS(_ input:[IA135Box],threshold:Double=0.1,maxCount:Int=300)->[IA135Box]{
 var result=[IA135Box]()
 for b in input.sorted(by:{$0.score>$1.score}){
  if !result.contains(where:{ia135IoU($0.rect,b.rect)>threshold}){
   result.append(b);if result.count>=maxCount{break}
  }
 }
 return result
}
// 按模型配置的网格顺序与 stride 还原 LTRB 距离，并反转 letterbox。
func ia135Decode(_ values:(Int,Int)->Double,imageWidth:Int,imageHeight:Int,n:Int=640,threshold:Double=0.25)->[IA135Box]{
 let scale=min(Double(n)/Double(imageWidth),Double(n)/Double(imageHeight))
 let w=Int(Double(imageWidth)*scale),h=Int(Double(imageHeight)*scale)
 let left=Double((n-w)/2),top=Double((n-h)/2)
 let sx=Double(w)/Double(imageWidth),sy=Double(h)/Double(imageHeight)
 let image=CGRect(x:0,y:0,width:imageWidth,height:imageHeight)
 var boxes=[IA135Box](),offset=0
 for stride in [8,16,32]{
  let g=n/stride,d=Double(stride)
  for y in 0..<g{for x in 0..<g{
   let i=offset+y*g+x
   let logit=values(0,i)
   guard logit.isFinite else{continue}
   let score=1/(1+exp(-logit))
   guard score>=threshold else{continue}
   let l=values(1,i),t=values(2,i),r=values(3,i),b=values(4,i)
   guard [l,t,r,b].allSatisfy({$0.isFinite && $0>=0}) else{continue}
   let cx=(Double(x)+0.5)*d,cy=(Double(y)+0.5)*d
   let x0=(cx-l*d-left)/sx,y0=(cy-t*d-top)/sy
   let x1=(cx+r*d-left)/sx,y1=(cy+b*d-top)/sy
   let rect=CGRect(x:x0,y:y0,width:x1-x0,height:y1-y0).intersection(image)
   if !rect.isNull,rect.width>=2,rect.height>=2{boxes.append(IA135Box(rect:rect,score:score))}
  }}
  offset+=g*g
 }
 return ia135NMS(boxes)
}
final class IA135Detector {
 private let model:MLModel
 init(url:URL)throws{
  let cfg=MLModelConfiguration();cfg.computeUnits = .cpuAndNeuralEngine;cfg.functionName="detect_640"
  model=try MLModel(contentsOf:url,configuration:cfg)
 }
 func detect(_ image:CGImage,threshold:Double=0.25)throws->[String:Any]{
  let start=DispatchTime.now().uptimeNanoseconds
  let n=640,s=min(Double(n)/Double(image.width),Double(n)/Double(image.height))
  let w=Int(Double(image.width)*s),h=Int(Double(image.height)*s),left=(n-w)/2,top=(n-h)/2
  guard let ctx=CGContext(data:nil,width:n,height:n,bitsPerComponent:8,bytesPerRow:n*4,space:CGColorSpaceCreateDeviceRGB(),bitmapInfo:CGImageAlphaInfo.premultipliedLast.rawValue) else{throw NSError(domain:"IA135Image",code:1)}
  ctx.setFillColor(red:114.0/255,green:114.0/255,blue:114.0/255,alpha:1);ctx.fill(CGRect(x:0,y:0,width:n,height:n))
  ctx.interpolationQuality = .high;ctx.draw(image,in:CGRect(x:left,y:n-top-h,width:w,height:h))
  let arr=try MLMultiArray(shape:[1,3,640,640],dataType:.float16)
  let px=ctx.data!.assumingMemoryBound(to:UInt8.self),ptr=arr.dataPointer.assumingMemoryBound(to:Float16.self),st=arr.strides.map{$0.intValue}
  for c in 0..<3{for y in 0..<n{for x in 0..<n{ptr[c*st[1]+y*st[2]+x*st[3]]=Float16(Float(px[(y*n+x)*4+c])/255)}}}
  let f=try MLDictionaryFeatureProvider(dictionary:["image":MLFeatureValue(multiArray:arr)])
  let t=DispatchTime.now().uptimeNanoseconds
  let p=try model.prediction(from:f)
  let inf=Double(DispatchTime.now().uptimeNanoseconds-t)/1e6
  guard let a=p.featureValue(for:"predictions")?.multiArrayValue,a.shape.map({$0.intValue})==[1,5,8400] else{throw NSError(domain:"IA135Tensor",code:1)}
  let boxes=ia135Decode({c,i in a[[0,NSNumber(value:c),NSNumber(value:i)]].doubleValue},imageWidth:image.width,imageHeight:image.height,threshold:threshold)
  return ["boxes":boxes.map{["x":Double($0.rect.minX),"y":Double($0.rect.minY),"width":Double($0.rect.width),"height":Double($0.rect.height),"confidence":$0.score]},"inference_ms":inf,"total_ms":Double(DispatchTime.now().uptimeNanoseconds-start)/1e6,"width":image.width,"height":image.height,"threshold":threshold,"coordinate_space":"image_pixels_top_left"]
 }
}
