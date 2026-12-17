"""Import authorized media projects, run their registered renderer, and publish results."""
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import time
import uuid
from pathlib import Path, PurePosixPath
from zipfile import BadZipFile, ZipFile

from task_plans import filename, DECODER
from media_runtime import mux_tracks
from media_acceptance import captions, inspect_video

MAX_ARCHIVE_BYTES = 4 * 1024**3
MAX_EXPANDED_BYTES = 12 * 1024**3
MAX_ARCHIVE_FILES = 100_000
BUFFER_SIZE = 1024 * 1024


def project_profiles(root):
    path = root / "media" / "projects.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def project_path(value):
    if not isinstance(value, str) or not value or "\\" in value or "\0" in value:
        raise ValueError("无效的工程内相对路径")
    parts = value.rstrip("/").split("/")
    if any(part in ("", ".", "..") or ":" in part for part in parts):
        raise ValueError("工程内路径超出授权目录")
    return PurePosixPath(*parts)


def regular_file(path):
    stream = os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb")
    metadata = os.fstat(stream.fileno())
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
        stream.close()
        raise ValueError(f"需要普通文件：{path.name}")
    return stream


def digest(stream):
    sha256 = hashlib.sha256()
    for block in iter(lambda: stream.read(BUFFER_SIZE), b""):
        sha256.update(block)
    return sha256.hexdigest()


def extract_package(stream, source, *, assets_only=False):
    try:
        with ZipFile(stream) as archive:
            entries = archive.infolist()
            if (not entries or len(entries) > MAX_ARCHIVE_FILES
                    or sum(item.file_size for item in entries) > MAX_EXPANDED_BYTES):
                raise ValueError("工程 ZIP 的条目数量或解压体积超出限制")
            if assets_only:
                names = {item.orig_filename for item in entries}
                required = {"video.mp4", "audio.wav", "project.json"}
                if (len(entries) != 4 or not required <= names
                        or names - required not in ({"subtitles.srt"}, {"subtitles.vtt"})):
                    raise ValueError("素材包仅允许根目录四个指定文件")
            files = 0
            for item in entries:
                relative = project_path(item.orig_filename)
                if item.orig_filename != item.filename or item.flag_bits & 1:
                    raise ValueError("工程 ZIP 包含无效名称或加密条目")
                kind = stat.S_IFMT(item.external_attr >> 16)
                if kind not in (0, stat.S_IFDIR if item.is_dir() else stat.S_IFREG):
                    raise ValueError(f"工程 ZIP 包含链接或特殊文件：{relative}")
                if relative.parts[0] == "__MACOSX" or relative.name == ".DS_Store":
                    continue
                target = source.joinpath(*relative.parts)
                if item.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(item) as data, target.open("xb") as output:
                    shutil.copyfileobj(data, output, BUFFER_SIZE)
                files += 1
            if not files:
                raise ValueError("工程 ZIP 内没有源码或资源")
            return files
    except (BadZipFile, NotImplementedError, FileExistsError) as error:
        raise ValueError(f"工程 ZIP 校验失败：{error}") from error


def import_project(profile, revision, inbox, project):
    archive_name = filename(profile["archive"], ".zip")
    if revision.is_symlink():
        raise ValueError("工程导入目录无效")
    if revision.is_dir():
        receipt = json.loads((revision / "import.json").read_text(encoding="utf-8"))
        return {**receipt, "already_imported": True}
    try:
        stream = regular_file(inbox / archive_name)
    except FileNotFoundError as error:
        raise ValueError(f"未找到工程包 {archive_name}，请放入 PC-02 的 Independent Agent 收件箱") from error
    with stream:
        if os.fstat(stream.fileno()).st_size > MAX_ARCHIVE_BYTES or digest(stream) != profile["sha256"]:
            raise ValueError("工程 ZIP 大小超出限制或 SHA-256 与本机授权清单不符")
        stream.seek(0)
        with tempfile.TemporaryDirectory(dir=revision.parent, prefix=".import-") as directory:
            staged = Path(directory) / "revision"
            source = staged / "source"
            source.mkdir(parents=True)
            count = extract_package(stream, source, assets_only=profile.get("engine") == "ffmpeg-mux")
            stream.seek(0)
            if digest(stream) != profile["sha256"]:
                raise ValueError("解压期间工程包发生变化")
            entry = (profile.get("renderer") or {}).get("entry")
            if entry:
                with regular_file(source.joinpath(*project_path(entry).parts)):
                    pass
            receipt = {
                "project": project, "archive": archive_name, "sha256": profile["sha256"],
                "files": count,
            }
            (staged / "import.json").write_text(json.dumps(receipt), encoding="utf-8")
            staged.rename(revision)
    return {**receipt, "already_imported": False}


def run_webgpu(profile, source, job, output, outbox, workspace, call):
    renderer = profile.get("renderer")
    if not renderer:
        raise ValueError("工程尚未在本机登记渲染入口")
    entry = project_path(renderer["entry"])
    args = renderer.get("args", [])
    timeout = renderer.get("timeout", 1800)
    if (not isinstance(args, list) or any(not isinstance(value, str) or "\0" in value for value in args)
            or type(timeout) is not int or not 1 <= timeout <= 3600):
        raise ValueError("本机渲染参数或超时配置无效")
    subtitles = filename(renderer.get("subtitles", "subtitles.srt"))
    if Path(subtitles).suffix.lower() not in (".srt", ".vtt") or Path(subtitles).name != subtitles:
        raise ValueError("字幕文件必须为 SRT 或 WebVTT")
    cwd = job / "source"
    shutil.copytree(source, cwd)
    script = cwd.joinpath(*entry.parts)
    with regular_file(script):
        pass
    audio = job / "audio"
    audio.mkdir()
    for item in profile.get("audio", []):
        name = filename(item, ".wav")
        with regular_file(outbox / name) as data, (audio / name).open("xb") as copy:
            shutil.copyfileobj(data, copy, BUFFER_SIZE)
    manifest = profile.get("audio_manifest")
    if manifest:
        name = filename(manifest, ".json")
        with regular_file(workspace / name) as data, (audio / name).open("xb") as copy:
            shutil.copyfileobj(data, copy, BUFFER_SIZE)
    env = {
        "PC02_PROJECT_DIR": str(cwd), "PC02_AUDIO_DIR": str(audio),
        "PC02_RESULT_DIR": str(output), "PC02_VIDEO_OUTPUT": str(output / "video.mp4"),
        "PC02_SUBTITLE_OUTPUT": str(output / subtitles),
        "PC02_GPU_REPORT": str(output / "gpu.json"),
    }
    arguments = [str(script), *(env.get(value, value) for value in args)]
    started = time.perf_counter()
    call("node", arguments, cwd=cwd, timeout=timeout, extra_env=env)
    elapsed = time.perf_counter() - started
    with regular_file(output / "gpu.json") as stream:
        evidence = json.loads(stream.read(64 * 1024))
    if not isinstance(evidence, dict) or evidence.get("backend") != "webgpu":
        raise ValueError("渲染器未报告 WebGPU 后端")
    return subtitles, evidence, elapsed


def render_project(project, profile, revision, outbox, workspace, call):
    source = revision / "source"
    if not source.is_dir() or source.is_symlink():
        raise ValueError(f"工程 {project} 尚未导入")
    result_id = uuid.uuid4().hex
    results = revision / "results"
    results.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=results, prefix=".render-") as directory:
        job = Path(directory)
        output = job / "result"
        output.mkdir()
        if profile.get("engine") == "ffmpeg-mux":
            subtitles = profile["subtitles"]
            for name, expected in profile["inputs"].items():
                with regular_file(source / name) as data:
                    if digest(data) != expected:
                        raise ValueError(f"登记素材已改变 {name}")
            started = time.perf_counter()
            mux_tracks(call, source / "video.mp4", source / "audio.wav", output / "video.mp4")
            shutil.copyfile(source / subtitles, output / subtitles)
            elapsed = time.perf_counter() - started
            evidence = None
        else:
            subtitles, evidence, elapsed = run_webgpu(profile, source, job, output, outbox, workspace, call)
        video = output / "video.mp4"
        transcript = output / subtitles
        checks = accept(output, subtitles, profile, call, evidence)
        report = {
            "project": project, "result_id": result_id, "archive_sha256": profile["sha256"],
            "render_seconds": round(elapsed, 3), "video_bytes": video.stat().st_size,
            "subtitles": subtitles, "video_stream": checks["video_stream"], "gpu": evidence,
            "engine": profile.get("engine", "webgpu"), "acceptance": checks,
        }
        # Publish only the declared deliverables, even if the renderer leaves temporary files.
        delivery = job / "delivery"
        delivery.mkdir()
        video.rename(delivery / video.name)
        transcript.rename(delivery / subtitles)
        (delivery / "performance.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        delivery.rename(results / result_id)
    return report


def export_result(project, revision, result_id, outbox, profile, call, verify=False):
    result = revision / "results" / result_id
    if result.is_symlink() or not result.is_dir():
        raise ValueError(f"工程 {project} 找不到已完成的渲染：{result_id}")
    with regular_file(result / "performance.json") as stream:
        report = json.load(stream)
    if (report.get("project"), report.get("result_id"), report.get("archive_sha256")) != (
            project, result_id, profile["sha256"]):
        raise ValueError("输出报告与工程或结果编号不符")
    subtitles = filename(report["subtitles"])
    filenames = ("video.mp4", subtitles, "performance.json")
    checks = report.get("acceptance")
    if verify or not checks:
        fresh = accept(result, subtitles, profile, call, report.get("gpu"))
        if checks and fresh["sha256"] != checks["sha256"]:
            raise ValueError("输出内容与验收记录不符")
        if verify:
            return {"project": project, "result_id": result_id, "acceptance": fresh}
        checks = fresh
    destination = outbox / f"{project}-{result_id}"
    if destination.is_symlink():
        raise ValueError("工程导出目录无效")
    with tempfile.TemporaryDirectory(dir=outbox, prefix=".export-") as directory:
        staged = Path(directory) / "delivery"
        staged.mkdir()
        artifacts = []
        for name in filenames:
            with regular_file(result / name) as stream:
                size = os.fstat(stream.fileno()).st_size
                sha256 = digest(stream)
                if name != "performance.json" and checks["sha256"][name] != sha256:
                    raise ValueError(f"验收后文件已改变 {name}")
                if destination.is_dir():
                    with regular_file(destination / name) as published:
                        if digest(published) != sha256:
                            raise ValueError(f"导出目录已存在不同文件：{name}")
                else:
                    stream.seek(0)
                    with (staged / name).open("xb") as output:
                        shutil.copyfileobj(stream, output, BUFFER_SIZE)
            artifacts.append({"name": name, "path": str(destination / name), "bytes": size, "sha256": sha256})
        if not destination.is_dir():
            staged.rename(destination)
    return {"project": project, "result_id": result_id, "artifacts": artifacts}


def background_delivery(project, profile, revision, outbox):
    """Reuse an accepted result, or let the registered publisher collect a legacy delivery."""
    results = revision / "results"
    if results.is_dir():
        for folder in sorted(results.iterdir(), key=lambda p: p.name):
            if not re.fullmatch(r"[a-f0-9]{32}", folder.name) or folder.is_symlink():
                continue
            with regular_file(folder / "performance.json") as stream:
                report = json.load(stream)
            checks = report.get("acceptance") or {}
            if not checks.get("passed"):
                continue
            if (report["archive_sha256"], report["project"], report["result_id"]) != (
                    profile["sha256"], project, folder.name):
                raise ValueError("已验收后台结果与工程不匹配")
            for name in ("video.mp4", filename(report["subtitles"])):
                with regular_file(folder / name) as stream:
                    if digest(stream) != checks["sha256"][name]:
                        raise ValueError("已验收后台结果发生变化")
            return dict(report, reused=True)
    delivery = outbox / project
    if not os.path.lexists(delivery):
        return None
    if delivery.is_symlink() or not delivery.is_dir():
        raise ValueError("后台交付路径异常")
    with regular_file(delivery / "performance.json") as stream:
        previous = json.loads(stream.read(65536))
    if previous.get("project") != project or previous.get("gpu", {}).get("backend") != "webgpu":
        raise ValueError("已有交付不属于该后台工程，拒绝覆盖")
    for name in ("video.mp4", filename(profile["renderer"].get("subtitles", "subtitles.srt"))):
        with regular_file(delivery / name):
            pass
    return {"publish_existing": True}


def project_task(root, plan, area, call, *, launch=None):
    project = plan["project"]
    if plan["kind"] == "register-project":
        return register(root, plan, area("inbox"), call)
    profile = project_profiles(root).get(project)
    if not isinstance(profile, dict):
        raise ValueError(f"工程 {project} 未在 PC-02 本机授权清单中登记")
    sha256 = profile.get("sha256")
    if not isinstance(sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", sha256):
        raise ValueError("本机工程授权缺少有效的 SHA-256")
    store = root / "media" / "projects" / project
    if store.parent.is_symlink() or store.is_symlink():
        raise ValueError("工程目录无效")
    store.mkdir(parents=True, exist_ok=True)
    revision = store / sha256
    if revision.is_symlink() or (revision / "results").is_symlink():
        raise ValueError("工程版本目录无效")
    if plan["kind"] == "media-job":
        import_project(profile, revision, area("inbox"), project)
    if plan["kind"] == "import-project":
        receipt = import_project(profile, revision, area("inbox"), project)
        return {**receipt, "renderer_configured": bool(profile.get("renderer") or profile.get("engine"))}
    if plan["kind"] in ("media-job", "render-project"):
        renderer = profile.get("renderer") or {}
        action = renderer.get("background_action")
        if action is not None:
            if launch is None or not isinstance(action, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", action):
                raise ValueError(f"工程 {project} 的本机后台渲染操作无效")
            source = revision / "source"
            if not source.is_dir():
                raise ValueError(f"工程 {project} 尚未导入")
            with regular_file(source.joinpath(*project_path(renderer["entry"]).parts)):
                pass
            existing = background_delivery(project, profile, revision, area("outbox"))
            if existing and existing.get("reused"):
                return existing
            if not existing:
                started = json.loads(launch(action)["stdout"])
                if (not isinstance(started, dict) or started.get("project") != project
                        or started.get("state") not in (
                            "submitted", "starting", "narration", "rendering", "muxing", "completed",
                        )):
                    raise ValueError(f"工程 {project} 未返回有效的后台渲染状态")
                if started["state"] != "completed":
                    return {**started, "background": True}
        return render_project(project, profile, revision, area("outbox"), area("workspace"), call)
    return export_result(project, revision, plan["result_id"], area("outbox"), profile, call,
                         verify=plan["kind"] == "verify-result")


def accept(folder, subtitles, profile, call, gpu=None):
    hashes = {}
    for name in ("video.mp4", subtitles):
        with regular_file(folder / name) as data:
            hashes[name] = digest(data)
    expected = profile.get("duration_s")
    if expected is None and gpu and gpu.get("totalFrames") and gpu.get("fps"):
        expected = gpu["totalFrames"] / gpu["fps"]
    checks = inspect_video(folder / "video.mp4", call, expected)
    with regular_file(folder / subtitles) as data:
        checks.update(captions(data, Path(subtitles).suffix.lower(), checks["duration_s"]))
    return dict(checks, passed=True, sha256=hashes)


def validate_assets(source, profile, call):
    names = {p.name for p in source.iterdir()}
    required = {"video.mp4", "audio.wav", "project.json"}
    if names - required not in ({"subtitles.srt"}, {"subtitles.vtt"}) or not required <= names:
        raise ValueError("工程根目录仅允许 video.mp4、audio.wav、project.json 和 subtitles.srt 或 subtitles.vtt")
    subtitles = (names - required).pop()
    with regular_file(source / "project.json") as stream:
        raw = stream.read(4097)
        if len(raw) > 4096:
            raise ValueError("工程清单过大")
        manifest = DECODER.decode(raw.decode("utf-8").strip())
    if not isinstance(manifest, dict) or set(manifest) != {"duration_s"}:
        raise ValueError("project.json 仅接受 duration_s")
    duration = manifest["duration_s"]
    if type(duration) not in (int, float) or not .25 <= duration <= 14400:
        raise ValueError("目标时长应在 0.25 到 14400 秒之间")
    with regular_file(source / subtitles) as stream:
        captions(stream, Path(subtitles).suffix, duration)
    hashes = {}
    for name in sorted(names):
        with regular_file(source / name) as data:
            hashes[name] = digest(data)
    call("ffmpeg", [
        "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file",
        "-f", "mov", "-enable_drefs", "0", "-i", str(source / "video.mp4"),
        "-protocol_whitelist", "file", "-f", "wav", "-i", str(source / "audio.wav"),
        "-map", "0:v:0", "-map", "1:a:0", "-t", "0.25", "-f", "null", "-",
    ], cwd=source, timeout=60)
    profile.update(engine="ffmpeg-mux", duration_s=duration, subtitles=subtitles, inputs=hashes)


def register(root, plan, inbox, call):
    media = root / "media"
    registry = media / "projects.json"
    stores = media / "projects"
    project = plan["project"]
    target = stores / project
    profile = {"engine": "ffmpeg-mux", "archive": plan["filename"], "sha256": plan["sha256"]}
    if stores.is_symlink() or registry.is_symlink():
        raise ValueError("工程登记目录无效")
    stores.mkdir(exist_ok=True)
    with (media / ".registration.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        profiles = project_profiles(root)
        if any(k.lower() == project.lower() for k in profiles) or os.path.lexists(target):
            raise ValueError("工程 ID 已占用，请使用新的 ID")
        with tempfile.TemporaryDirectory(dir=stores, prefix=".register-") as tmp:
            staging = Path(tmp) / "project"
            staging.mkdir()
            revision = staging / profile["sha256"]
            receipt = import_project(profile, revision, inbox, project)
            validate_assets(revision / "source", profile, call)
            profiles[project] = profile
            updated = Path(tmp) / "projects.json"
            with updated.open("x", encoding="utf-8") as data:
                os.fchmod(data.fileno(), 0o600)
                json.dump(profiles, data, ensure_ascii=False, indent=2)
                data.write("\n")
                data.flush()
                os.fsync(data.fileno())
            staging.rename(target)
            try:
                updated.replace(registry)
            except OSError:
                target.rename(staging)
                raise
    return dict(receipt, registered=True, engine=profile["engine"], duration_s=profile["duration_s"])
