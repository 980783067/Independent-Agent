"""Declarative Blender scenes. Only this installed script runs inside Blender."""
import json
import math
import re
import sys
from pathlib import Path

SHAPES = ("cube", "sphere", "torus", "cylinder", "cone", "plane")
EXAMPLE = {"width": 320, "height": 240, "fps": 12, "frames": 12,
           "objects": [{"shape": "cube", "color": "#25B6CD", "spin": [0, 0, 90]}]}


def scene_data(text):
    if not isinstance(text, str) or len(text.encode()) > 32768:
        raise ValueError("Blender 场景须为不超过 32 KiB 的 JSON 文本")
    data = json.loads(text)
    def check(value, keys):
        if not isinstance(value, dict) or value.keys() - set(keys.split()):
            raise ValueError("Blender 场景字段无效")
    def vector(v, low=-100, high=100):
        if not isinstance(v, list) or len(v) != 3 or not all(
                type(n) in (float, int) and low <= n <= high for n in v):
            raise ValueError("Blender 三维向量无效")
    if isinstance(data, dict) and "project" in data:
        check(data, "project engine frame_start frame_end samples")
        if data.get("engine") != "eevee":
            raise ValueError("已有工程仅支持 eevee")
        if not isinstance(data["project"], str) or not re.fullmatch(
                r"(?:outbox|codex-media/job-[\w-]+/output)/[\w-][\w. -]*\.blend", data["project"]):
            raise ValueError("仅允许工作区 outbox 或 codex-media/job-…/output 下的工程")
        start, end = data.get("frame_start"), data.get("frame_end")
        if not (type(start) is type(end) is int and 1 <= start <= end <= 1048574
                and end - start < 241):
            raise ValueError("须指定正整数起止帧，单段最多 241 帧")
        if "samples" in data and not (type(data["samples"]) is int and 1 <= data["samples"] <= 32):
            raise ValueError("采样数须为 1 至 32")
        return dict(data, frames=end-start+1, width=1080, height=1920, fps=30)
    check(data, "width height fps frames objects camera target samples engine")
    if data.get("engine","cycles") not in ("cycles","eevee","webgpu"):
        raise ValueError("引擎须为 cycles、eevee 或 webgpu")
    for key, default, low, high in (("width",640,64,1920), ("height",360,64,1920),
                                    ("fps",24,1,60), ("frames",24,1,1800), ("samples",4,1,32)):
        n = data.setdefault(key, default)
        if type(n) != int or not low <= n <= high or (key in ("width","height") and n % 2):
            raise ValueError("Blender 参数超出范围或尺寸非偶数 " + key)
    if data["width"] * data["height"] * data["frames"] > 500000000:
        raise ValueError("单段超过 5 亿像素，请分段渲染")
    vector(data.setdefault("camera", [5,-8,4]))
    vector(data.setdefault("target", [0,0,0]))
    if data["camera"] == data["target"]:
        raise ValueError("相机位置与目标重合")
    if not isinstance(data.get("objects"), list) or not 1 <= len(data["objects"]) <= 64:
        raise ValueError("场景需要 1 至 64 个物体")
    for obj in data["objects"]:
        check(obj, "shape color location end scale rotation spin")
        if obj.get("shape") not in SHAPES or not re.fullmatch("#[0-9a-fA-F]{6}", str(obj.get("color","#FFFFFF"))):
            raise ValueError("Blender 形状或颜色无效")
        vector(obj.get("scale",[1]*3), .001, 50)
        for key in ("location","end","rotation","spin"):
            if key in obj:
                vector(obj[key], -3600, 3600) if key in ("rotation","spin") else vector(obj[key])
    return data


def render_project(folder, data):
    import bpy
    import gpu
    source = Path(__file__).resolve().parent / "workspace" / data["project"]
    if source.resolve(strict=True) != source or not source.is_file():
        raise ValueError("工程必须是工作区内的普通文件")
    if "FINISHED" not in bpy.ops.wm.open_mainfile(filepath=str(source), load_ui=False, use_scripts=False):
        raise ValueError("无法加载工程")
    scene = bpy.context.scene
    start, end = data["frame_start"], data["frame_end"]
    if not scene.camera or not scene.frame_start <= start <= end <= scene.frame_end:
        raise ValueError("工程缺少相机或指定帧超出工程范围")
    world = scene.rigidbody_world
    if world:
        cache = world.point_cache
        if not cache.is_baked or not cache.frame_start <= start <= end <= cache.frame_end:
            raise ValueError("刚体缓存未烘焙或未覆盖所选范围")
    settings = scene.render
    if settings.fps / settings.fps_base != data["fps"]:
        raise ValueError("工程不是 30 FPS，拒绝改变动画及物理时间")
    settings.engine = "BLENDER_EEVEE"
    settings.use_compositing = settings.use_sequencer = settings.use_multiview = False
    settings.use_border = False
    settings.resolution_x, settings.resolution_y, settings.resolution_percentage = 1080, 1920, 100
    settings.image_settings.file_format = "PNG"
    settings.use_file_extension = True
    if "samples" in data:
        scene.eevee.taa_render_samples = data["samples"]
    gpu.init()
    backend = gpu.platform.backend_type_get()
    if backend != "METAL":
        raise RuntimeError("未启用 Metal")
    for index, frame in enumerate(range(start, end+1), 1):
        scene.frame_set(frame)
        settings.filepath = str(folder / f"frame_{index:04d}.png")
        if "FINISHED" not in bpy.ops.render.render(write_still=True):
            raise RuntimeError(f"第 {frame} 帧渲染失败")
    report = dict(backend=backend, frame_start=start, frame_end=end,
                  rigid_body_baked=world.point_cache.is_baked if world else None,
                  materials=len(bpy.data.materials), lights=len(bpy.data.lights))
    (folder / "render.json").write_text(json.dumps(report))


def render(folder):
    import bpy
    from mathutils import Vector
    d = scene_data((folder / "scene.json").read_text())
    if "project" in d:
        return render_project(folder, d)
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    r = scene.render
    r.engine = "BLENDER_EEVEE" if d.get("engine") == "eevee" else "CYCLES"
    if r.engine == "BLENDER_EEVEE":
        scene.eevee.taa_render_samples = d["samples"]
    scene.cycles.samples = d["samples"]
    scene.cycles.max_bounces = 3
    scene.cycles.use_denoising = True
    r.resolution_x, r.resolution_y, r.resolution_percentage = d["width"], d["height"], 100
    r.fps, scene.frame_end = d["fps"], d["frames"]
    r.image_settings.file_format = "PNG"
    r.filepath = "//frame_"
    scene.world = bpy.data.worlds.new("Studio")
    scene.world.color = (.14,.17,.23)
    bpy.ops.object.camera_add(location=d["camera"])
    cam = scene.camera = bpy.context.object
    cam.rotation_euler = (Vector(d["target"]) - cam.location).to_track_quat("-Z","Y").to_euler()
    for pos, power in [((-3,-4,6),850), ((4,2,5),600)]:
        bpy.ops.object.light_add(type="AREA", location=pos)
        light = bpy.context.object
        light.rotation_euler = (-light.location).to_track_quat("-Z","Y").to_euler()
        light.data.energy, light.data.size = power, 5
    bpy.context.preferences.edit.keyframe_new_interpolation_type = "LINEAR"
    for spec in d["objects"]:
        shape = spec["shape"]
        primitive = "uv_sphere" if shape == "sphere" else shape
        getattr(bpy.ops.mesh, "primitive_" + primitive + "_add")()
        obj = bpy.context.object
        if shape in ("sphere","torus"):
            bpy.ops.object.shade_smooth()
        obj.scale = spec.get("scale",[1]*3)
        mat = bpy.data.materials.new(shape)
        rgb = bytes.fromhex(spec.get("color","#25B6CD")[1:])
        mat.diffuse_color = tuple((v/255)**2.2 for v in rgb) + (1,)
        if not mat.node_tree:
            mat.use_nodes = True
        shader = next(n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
        shader.inputs["Base Color"].default_value = mat.diffuse_color
        obj.data.materials.append(mat)
        loc, rot = spec.get("location",[0]*3), spec.get("rotation",[0]*3)
        for frame in sorted({1,scene.frame_end}):
            obj.location = loc if frame == 1 else spec.get("end",loc)
            obj.rotation_euler = [math.radians(a + (b if frame > 1 else 0))
                                  for a,b in zip(rot,spec.get("spin",[0]*3))]
            for key in ("location","rotation_euler"):
                obj.keyframe_insert(data_path=key,frame=frame)
    scene.frame_set(1)
    bpy.ops.wm.save_as_mainfile(filepath=str(folder / "project.blend"))
    if d.get("engine") != "webgpu":
        bpy.ops.render.render(animation=True)


if __name__ == "__main__":
    render(Path(sys.argv[-1]))
