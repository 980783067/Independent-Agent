from pc02_stage_recovery import stage_directory
"""Media operations for the existing Independent Agent queue."""
import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

from task_plans import MEDIA_BUILTINS

CHROME = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
MEDIA_TOOLS = ("node", "npm", "chrome", "python", "ffmpeg")


def recipes(runtime):
    path = runtime / "media" / "actions.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def media_command(root, execute, tool, args, *, cwd=None, timeout=45, extra_env=None):
    media = root / "media"
    toolchains = media / "toolchains"
    node = toolchains / "node" / "bin"
    python = toolchains / "voice" / "bin"
    ffmpeg = toolchains / "ffmpeg"
    tools = {
        "node": [str(node / "node")],
        "npm": [str(node / "node"), str(node / "npm")],
        "chrome": [str(CHROME)],
        "python": [str(python / "python")],
        "ffmpeg": [str(ffmpeg)],
    }

    env = {
        "PATH": os.pathsep.join((str(node), str(python), str(toolchains), "/usr/bin", "/bin")),
        "HOME": str(Path.home()),
        "TMPDIR": str(__import__("pc02_data_routing").temp_root()),
        "CHROME_BIN": str(CHROME),
        "FFMPEG_BINARY": str(ffmpeg),
        "PYTHONUNBUFFERED": "1",
        **(extra_env or {}),
    }
    return execute({"argv": tools[tool] + args, "cwd": str(cwd or media), "timeout": timeout}, environment=env)


@contextmanager
def render_directory(root):
    from pc02_data_routing import category
    with stage_directory(dir=category("renders"), prefix="blender-") as tmp:
        try:
            yield tmp
        except Exception as error:
            folder = Path(tmp)
            if (folder / "project.blend").exists() or any(folder.glob("frame_*.png")):
                recovery = root / "media" / "projects" / ("partial-" + folder.name)
                recovery.parent.mkdir(exist_ok=True, parents=True)
                folder.rename(recovery)
                raise RuntimeError(f"{error}，未完成工程已保存在 {recovery}") from error
            raise


def media_task(root, plan, execute, area, publish):
    media = root / "media"

    def call(tool, args, **options):
        return media_command(root, execute, tool, args, **options)

    def voice(text, target=None):
        args = ["-I", str(media / "media_voice.py"), text]
        if target is not None:
            args.append(str(target))
        output = call("python", args, timeout=240)
        return json.loads(output["stdout"])

    action = plan["action"]
    if action == "blender-render":
        from blender_scene import scene_data
        import hashlib
        data = scene_data(plan["text"])
        dest = area("outbox") / plan["filename"]
        project = dest.with_suffix(".blend")
        existing = "project" in data
        if existing:
            source = area("workspace") / data["project"]
            if source.resolve(strict=True) != source or not source.is_file():
                raise ValueError("工程必须是工作区内的普通文件")
        if os.path.lexists(dest) or (not existing and os.path.lexists(project)):
            raise ValueError("Blender 输出已存在，请更换文件名")
        binary = "/Applications/Blender.app/Contents/MacOS/Blender"
        if not os.access(binary, os.X_OK):
            raise ValueError("未找到 Blender 可执行文件")
        import time
        engine = data.get("engine","cycles")
        start = time.monotonic()
        with render_directory(root) as tmp:
            folder = Path(tmp)
            (folder / "scene.json").write_text(plan["text"] if existing else json.dumps(data))
            (folder / "output-name").write_text(dest.name)
            if engine == "webgpu":
                call("node", [str(media / "browser/media_gpu.mjs"),"--scene"],cwd=folder,timeout=1800)
            rendered = time.monotonic()
            execute({"argv": [binary, "-b", "--factory-startup", "--disable-autoexec",
                              "--python-exit-code", "1", "--python", str(root / "blender_scene.py"), "--", tmp],
                     "cwd": tmp, "timeout": 1800})
            if engine != "webgpu":
                rendered = time.monotonic()
            video = folder / "output.mp4"
            if len(list(folder.glob("frame_*.png"))) != data["frames"]:
                raise ValueError("Blender 渲染帧数不足")
            call("ffmpeg", ["-nostdin","-v","error","-xerror","-framerate",str(data["fps"]),
                            "-start_number","1","-i","frame_%04d.png","-c:v","libx264",
                            "-pix_fmt","yuv420p","-movflags","+faststart",str(video)], cwd=folder, timeout=300)
            call("ffmpeg", ["-nostdin","-v","error","-xerror","-i",str(video),"-f","null","-"],timeout=300)
            digest = hashlib.sha256()
            with video.open("rb") as stream:
                for block in iter(lambda: stream.read(1048576), b""):
                    digest.update(block)
            report = json.loads((folder / "render.json").read_text()) if existing else {}
            if not existing:
                publish(folder / "project.blend", project)
            try:
                publish(video, dest)
            except Exception:
                if not existing and project.samefile(folder / "project.blend"):
                    project.unlink()
                raise
            return {"area":"outbox", "file":dest.name, "project":data.get("project", project.name), **report,
                    "engine":engine, "render_seconds":round(rendered-start,3),
                    "total_seconds":round(time.monotonic()-start,3),
                    "bytes":dest.stat().st_size, "sha256":digest.hexdigest(),
                    **{k:data[k] for k in ("frames","fps","width","height")}}
    if action == "probe":
        node_info = call("node", ["-p", "JSON.stringify({version:process.version, arch:process.arch})"])
        npm_info = call("npm", ["--version"])
        gpu = call("node", [str(media / "browser" / "media_gpu.mjs")], timeout=60)
        ffmpeg_version = call("ffmpeg", ["-version"])["stdout"].splitlines()[0]
        call("ffmpeg", [
            "-hide_banner", "-v", "error", "-nostdin",
            "-f", "lavfi", "-i", "color=c=black:s=128x72:r=12",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
            "-t", "0.25", "-c:v", "libx264", "-c:a", "aac", "-f", "null", "-",
        ])
        return {
            "node": json.loads(node_info["stdout"]), "npm": npm_info["stdout"].strip(),
            "webgpu": json.loads(gpu["stdout"]), "kokoro": voice("你好，语音通道测试。"),
            "ffmpeg": {"version": ffmpeg_version, "h264_aac_encode": True},
        }

    if action in ("voice", "mux"):
        destination = area("outbox") / plan["filename"]
        if os.path.lexists(destination):
            raise ValueError(f"媒体输出已存在：{destination.name}")
        with stage_directory(dir=__import__("pc02_data_routing").temp_root(), prefix="media-") as directory:
            staged = Path(directory) / destination.name
            if action == "voice":
                info = voice(plan["text"], staged)
            else:
                inbox = area("inbox")
                video, audio = (inbox / plan[field] for field in ("video", "audio"))
                for source in (video, audio):
                    if source.is_symlink() or not source.is_file() or source.stat().st_nlink != 1:
                        raise ValueError(f"媒体输入须为收件箱中的普通文件：{source.name}")
                mux_tracks(call, video, audio, staged, shortest=True)
                info = {"video": video.name, "audio": audio.name}
            publish(staged, destination)
            return {**info, "file": destination.name, "bytes": destination.stat().st_size}

    recipe = recipes(root).get(action)
    if recipe is None:
        raise ValueError(f"PC-02 未登记媒体操作：{action}")
    if action in MEDIA_BUILTINS or not isinstance(recipe, dict):
        raise ValueError("本机媒体操作配置无效")
    tool, cwd, args = recipe["tool"], Path(recipe["cwd"]), recipe["args"]
    timeout = recipe.get("timeout", 300)
    if (tool not in MEDIA_TOOLS or not cwd.is_absolute() or not cwd.is_dir()
            or not isinstance(args, list) or any(not isinstance(arg, str) or "\0" in arg for arg in args)
            or type(timeout) is not int or not 1 <= timeout <= 1800):
        raise ValueError("本机媒体操作的程序、目录、参数或时限无效")
    return {"action": action, "tool": tool, **call(tool, args, cwd=cwd, timeout=timeout)}


def mux_tracks(call, video, audio, staged, *, shortest=False):
    call("ffmpeg", [
        "-hide_banner", "-v", "error", "-nostdin", "-xerror", "-n",
        "-protocol_whitelist", "file", "-f", "mov", "-enable_drefs", "0", "-i", str(video),
        "-protocol_whitelist", "file", "-f", "wav", "-i", str(audio),
        "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac",
        "-movflags", "+faststart", *(["-shortest"] if shortest else []), str(staged),
    ], timeout=1800)
