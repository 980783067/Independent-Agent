import Foundation
import AppKit
import ScreenCaptureKit
import CoreMedia
import CoreVideo
import Metal
import IOSurface

// 原生帧流验收：IOSurface -> CVMetalTexture -> Metal，保留前一帧，仅回读变化计数。
final class StreamDiffProbe: NSObject, SCStreamOutput {
    let device:MTLDevice
    let commands:MTLCommandQueue
    let kernel:MTLComputePipelineState
    let counter:MTLBuffer
    var cache:CVMetalTextureCache!
    var previous:(CVPixelBuffer,CVMetalTexture,MTLTexture)?
    var frames=0, pairs=0, surfaceFrames=0, failures=0
    var baseline:MTLTexture?, unionMask:MTLBuffer?
    var unionCount=0, peakBaseline=0, minX=Int.max,minY=Int.max,maxX = -1,maxY = -1
    var lastPairIndex=0
    var currentROI:CGRect?
    var currentROIFrame=0
    var lastChangedFrame=0
    var lastUncertainFrame=0
    var times=[Double](),changes=[Int](),frameTimes=[Double]()
    let frameQueue=DispatchQueue(label:"pc02.stream.probe.frames")
    init(probeDevice:MTLDevice) throws {
        device=probeDevice
        guard let q=device.makeCommandQueue() else{throw EngineFailure("metal_unavailable","GPU 命令队列创建失败")}
        commands=q
        let source="""
        #include <metal_stdlib>
        using namespace metal;
        kernel void diff(texture2d<float,access::read> a [[texture(0)]],
                         texture2d<float,access::read> b [[texture(1)]],
                         texture2d<float,access::read> base [[texture(2)]],
                         device atomic_uint *count [[buffer(0)]],
                         device uint *mask [[buffer(1)]],
                         uint2 p [[thread_position_in_grid]]) {
           if(p.x>=a.get_width() || p.y>=a.get_height())return;
           float3 d=abs(a.read(p).rgb-b.read(p).rgb);
           float3 v=abs(base.read(p).rgb-b.read(p).rgb);
           if(max(d.x,max(d.y,d.z))>8.0/255.0) atomic_fetch_add_explicit(count,1u,memory_order_relaxed);
           if(max(v.x,max(v.y,v.z))>8.0/255.0) {
               atomic_fetch_add_explicit(count+1,1u,memory_order_relaxed);
               uint i=p.y*a.get_width()+p.x;
               if(mask[i]==0){mask[i]=1;atomic_fetch_add_explicit(count+2,1u,memory_order_relaxed);}
               atomic_fetch_min_explicit(count+3,p.x,memory_order_relaxed);
               atomic_fetch_min_explicit(count+4,p.y,memory_order_relaxed);
               atomic_fetch_max_explicit(count+5,p.x,memory_order_relaxed);
               atomic_fetch_max_explicit(count+6,p.y,memory_order_relaxed);
           }
        }
        """
        let library=try device.makeLibrary(source:source,options:nil)
        guard let fn=library.makeFunction(name:"diff"),let count=device.makeBuffer(length:28,options:.storageModeShared) else{throw EngineFailure("metal_unavailable","GPU 资源创建失败")}
        kernel=try device.makeComputePipelineState(function:fn)
        counter=count
        super.init()
        guard CVMetalTextureCacheCreate(kCFAllocatorDefault,nil,device,nil,&cache)==kCVReturnSuccess, cache != nil else{throw EngineFailure("metal_unavailable","纹理缓存创建失败")}
    }
    func stream(_ stream:SCStream,didOutputSampleBuffer sampleBuffer:CMSampleBuffer,of type:SCStreamOutputType) {
        guard type == .screen,CMSampleBufferIsValid(sampleBuffer),
              let buffer=CMSampleBufferGetImageBuffer(sampleBuffer) else{return}
        guard let attachments=CMSampleBufferGetSampleAttachmentsArray(sampleBuffer,createIfNecessary:false) as? [[SCStreamFrameInfo:Any]],
              let raw=attachments.first?[.status] as? Int,
              SCFrameStatus(rawValue:raw) == .complete else{return}
        frames+=1
        currentROI=nil
        frameTimes.append(Double(DispatchTime.now().uptimeNanoseconds)/1e9)
        guard CVPixelBufferGetIOSurface(buffer) != nil else{failures+=1;lastUncertainFrame=frames;return}
        surfaceFrames+=1
        let width=CVPixelBufferGetWidth(buffer),height=CVPixelBufferGetHeight(buffer)
        var cv:CVMetalTexture?
        guard CVMetalTextureCacheCreateTextureFromImage(kCFAllocatorDefault,cache,buffer,nil,.bgra8Unorm,width,height,0,&cv)==kCVReturnSuccess,
              let cv=cv,let texture=CVMetalTextureGetTexture(cv) else{failures+=1;lastUncertainFrame=frames;return}
        defer{previous=(buffer,cv,texture)}
        // 基准帧由 GPU blit 保存至私有纹理，不占用采集队列的 IOSurface。
        if baseline==nil {
            let desc=MTLTextureDescriptor.texture2DDescriptor(pixelFormat:.bgra8Unorm,width:width,height:height,mipmapped:false)
            desc.storageMode = .private;desc.usage = [.shaderRead]
            guard let base=device.makeTexture(descriptor:desc),let mask=device.makeBuffer(length:width*height*4,options:.storageModePrivate),
                  let c=commands.makeCommandBuffer(),let blit=c.makeBlitCommandEncoder() else{failures+=1;lastUncertainFrame=frames;return}
            blit.copy(from:texture,sourceSlice:0,sourceLevel:0,sourceOrigin:MTLOrigin(),sourceSize:MTLSize(width:width,height:height,depth:1),to:base,destinationSlice:0,destinationLevel:0,destinationOrigin:MTLOrigin())
            blit.fill(buffer:mask,range:0..<mask.length,value:0);blit.endEncoding();c.commit();c.waitUntilCompleted()
            guard c.status == .completed else{failures+=1;lastUncertainFrame=frames;return}
            baseline=base;unionMask=mask;return
        }
        guard let base=baseline,let mask=unionMask,let old=previous,old.2.width==width,old.2.height==height,base.width==width,base.height==height else{failures+=1;lastUncertainFrame=frames;return}
        let start=DispatchTime.now().uptimeNanoseconds
        let stats=counter.contents().bindMemory(to:UInt32.self,capacity:7)
        for i in 0..<7 {stats[i]=0}
        stats[3]=UInt32.max;stats[4]=UInt32.max
        guard let command=commands.makeCommandBuffer(),let enc=command.makeComputeCommandEncoder() else{failures+=1;lastUncertainFrame=frames;return}
        enc.setComputePipelineState(kernel);enc.setTexture(old.2,index:0);enc.setTexture(texture,index:1);enc.setBuffer(counter,offset:0,index:0);enc.setTexture(base,index:2);enc.setBuffer(mask,offset:0,index:1)
        enc.dispatchThreads(MTLSize(width:width,height:height,depth:1),threadsPerThreadgroup:MTLSize(width:16,height:16,depth:1))
        enc.endEncoding();command.commit();command.waitUntilCompleted()
        guard command.status == .completed else{failures+=1;lastUncertainFrame=frames;return}
        pairs+=1;times.append(Double(DispatchTime.now().uptimeNanoseconds-start)/1e6)
        changes.append(Int(stats[0]))
        if stats[0]>0{lastChangedFrame=frames}
        peakBaseline=max(peakBaseline,Int(stats[1]));unionCount+=Int(stats[2])
        if stats[1]>0 {
            currentROI=CGRect(x:Int(stats[3]),y:Int(stats[4]),width:Int(stats[5]-stats[3]+1),height:Int(stats[6]-stats[4]+1));currentROIFrame=frames
            minX=min(minX,Int(stats[3]));minY=min(minY,Int(stats[4]))
            maxX=max(maxX,Int(stats[5]));maxY=max(maxY,Int(stats[6]))
        }
    }
    // 停止采集后仅使用与变化区域对应的同一帧；识别不阻塞采集回调。
    func visionResult(query:String) throws -> [String:Any] {
        let snapshot:(CVPixelBuffer,CGRect,Int)?=frameQueue.sync {
            guard let frame=previous?.0,let roi=currentROI,currentROIFrame==frames else{return nil}
            return (frame,roi,currentROIFrame)
        }
        guard let (frame,roi,index)=snapshot else{return ["status":"no_changed_region","verified":false]}
        var result=try iaPixelROI(frame,bounds:roi,query:query)
        result["frame_index"]=index;result["same_frame"]=true
        return result
    }
    // 自适应依据最近采样区间的运动量；变化小降频，变化活跃升频。
    func desiredFPS(current:Int)->Int {
        frameQueue.sync {
            let recent=changes.dropFirst(lastPairIndex)
            lastPairIndex=changes.count
            guard let base=baseline else{return current}
            let ratio=Double(recent.max() ?? 0)/Double(base.width*base.height)
            if ratio>0.00015{return 60}
            if ratio>0.000015{return 30}
            return 15
        }
    }
    func result(seconds:Double)->[String:Any] {
        frameQueue.sync {
            let sorted=times.sorted()
            var left=0,peak=0
            for right in frameTimes.indices {
                while left<right && frameTimes[right]-frameTimes[left]>=1.0 {left+=1}
                peak=max(peak,right-left+1)
            }
            return ["backend":"ScreenCaptureKit+Metal","gpu":device.name,"frames":frames,"iosurface_frames":surfaceFrames,
                    "gpu_pairs":pairs,"failures":failures,"elapsed_s":seconds,"complete_frame_rate":Double(frames)/max(seconds,0.001),
                    "median_gpu_wall_ms":sorted.isEmpty ? 0:sorted[sorted.count/2],"max_changed_pixels":changes.max() ?? 0,
                    "peak_complete_frames_per_1s":peak,"peak_baseline_changed_pixels":peakBaseline,"union_changed_pixels":unionCount,
                    "change_bounds":maxX>=0 ? ["x":minX,"y":minY,"width":maxX-minX+1,"height":maxY-minY+1] : [:],"cpu_pixel_copy":false,"verified":pairs>0 && failures==0 && surfaceFrames==frames]
        }
    }
}
private let streamProbeLock=NSLock()
func streamProbe(_ p:[String:Any]) throws -> [String:Any] {
    guard streamProbeLock.try() else{throw EngineFailure("stream_busy","已有采集验收任务运行")}
    defer{streamProbeLock.unlock()}
    guard CGPreflightScreenCaptureAccess() else{throw EngineFailure("screen_capture_permission_required","帧流需要屏幕录制授权")}
    guard let wid=p["window_id"] as? Int,wid>0,let pid=p["pid"] as? Int,pid>0 else{throw EngineFailure("invalid_parameter","需要明确窗口及进程")}
    let duration=max(1,min(p["seconds"] as? Int ?? 3,5))
    let sem=DispatchSemaphore(value:0)
    final class Box:@unchecked Sendable{var value:[String:Any]?;var error:Error?}
    let box=Box()
    Task.detached {
        defer{sem.signal()}
        do{
            let share=try await SCShareableContent.excludingDesktopWindows(false,onScreenWindowsOnly:true)
            guard let win=share.windows.first(where:{Int($0.windowID)==wid && Int($0.owningApplication?.processID ?? 0)==pid}) else{throw EngineFailure("window_not_found","窗口身份不匹配")}
            guard let gpu=MTLCreateSystemDefaultDevice() else{throw EngineFailure("metal_unavailable","没有 Metal GPU")}
            let output=try StreamDiffProbe(probeDevice:gpu),cfg=SCStreamConfiguration()
            let scale=min(1.0,640/max(win.frame.width,win.frame.height))
            cfg.width=max(2,Int(win.frame.width*scale));cfg.height=max(2,Int(win.frame.height*scale))
            cfg.pixelFormat=kCVPixelFormatType_32BGRA;cfg.queueDepth=3;cfg.showsCursor=false
            let adaptive=p["adaptive"] as? Bool == true
            var fps=adaptive ? 30 : max(15,min(p["fps"] as? Int ?? 30,60))
            cfg.minimumFrameInterval=CMTime(value:1,timescale:Int32(fps))
            let stream=SCStream(filter:SCContentFilter(desktopIndependentWindow:win),configuration:cfg,delegate:nil)
            try stream.addStreamOutput(output,type:.screen,sampleHandlerQueue:output.frameQueue)
            try await stream.startCapture()
            let start=DispatchTime.now().uptimeNanoseconds
            var schedule=[fps]
            for _ in 0..<(duration*2) {
                try await Task.sleep(nanoseconds:500_000_000)
                if adaptive {
                    let next=output.desiredFPS(current:fps)
                    if next != fps {
                        cfg.minimumFrameInterval=CMTime(value:1,timescale:Int32(next))
                        try await stream.updateConfiguration(cfg)
                        fps=next;schedule.append(fps)
                    }
                }
            }
            try await stream.stopCapture()
            var r=output.result(seconds:Double(DispatchTime.now().uptimeNanoseconds-start)/1e9)
            r["width"]=cfg.width;r["height"]=cfg.height;r["window_id"]=wid;r["requested_fps"]=fps;r["adaptive"]=adaptive;r["fps_schedule"]=schedule
            if let query=p["vision_query"] as? String {
                r["vision"]=try output.visionResult(query:query)
            }
            box.value=r
        }catch{box.error=error}
    }
    guard sem.wait(timeout:.now()+12) == .success else{throw EngineFailure("stream_timeout","原生帧流验收超时")}
    if let error=box.error{throw error}
    guard let result=box.value else{throw EngineFailure("stream_failed","帧流没有结果")}
    return result
}
