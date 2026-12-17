"""Technical acceptance of the delivered MP4 and sidecar, using the installed FFmpeg."""
import re
import tempfile
from fractions import Fraction
from pathlib import Path

STAMP = r"(?:(?:\d{2,}):)?[0-5]\d:[0-5]\d[.,]\d{3}"


def seconds(stamp):
    value = 0
    for part in stamp.replace(",", ".").split(":"):
        value = value * 60 + float(part)
    return value


def captions(stream, suffix, duration):
    raw = stream.read(8 * 1024**2 + 1)
    if len(raw) > 8 * 1024**2 or b"\0" in raw:
        raise ValueError("字幕超出 8 MiB 或含空字符")
    blocks = re.split(r"\n[ \t]*\n+", raw.decode("utf-8-sig").replace("\r\n", "\n").strip())
    vtt = suffix == ".vtt"
    if vtt and not re.fullmatch(r"WEBVTT(?:[ \t][^\n]*)?", blocks.pop(0)):
        raise ValueError("WebVTT 文件头错误")
    count = 0
    last = 0
    for block in blocks:
        lines = block.splitlines()
        if vtt and re.match(r"^(NOTE|STYLE|REGION)(?:\s|$)", block):
            continue
        if lines and "-->" not in lines[0] and (vtt or lines[0].isdigit()):
            lines.pop(0)
        match = re.fullmatch(rf"({STAMP})\s+-->\s+({STAMP})" + (r"(?:[ \t]+.*)?" if vtt else ""), lines[0].strip() if lines else "")
        if not match or not "".join(lines[1:]).strip() or any("-->" in s for s in lines[1:]):
            raise ValueError(f"字幕第 {count+1} 段格式或正文错误")
        start, end = map(seconds, match.groups())
        if start < last - .001 or end <= start or end > duration + .1:
            raise ValueError(f"字幕第 {count+1} 段时间倒序、重叠或越界")
        count += 1
        last = end
    if not count:
        raise ValueError("字幕没有有效内容")
    return {"cues": count, "last_end_s": round(last, 3)}


def timelines(path):
    tracks = [{}, {}]
    with path.open() as stream:
        for line in stream:
            if line.startswith("#tb "):
                index, base = line[4:].split(":")
                tracks[int(index)]["base"] = float(Fraction(base.strip()))
            elif not line.startswith("#"):
                index, _, pts, length, *_ = line.split(",")
                track = tracks[int(index)]
                start = int(pts) * track["base"]
                end = start + int(length) * track["base"]
                if end <= start or abs(start - track.get("end", start)) > .15:
                    raise ValueError("音视频时间戳中断或异常")
                track.setdefault("start", start)
                track.update(end=end, frames=track.get("frames", 0)+1)
    if any(not t.get("frames") for t in tracks):
        raise ValueError("缺少可解码的画面或音频")
    return tracks


def inspect_video(video, call, expected=None):
    with tempfile.TemporaryDirectory(dir=video.parent) as tmp:
        log = Path(tmp) / "frames.txt"
        result = call("ffmpeg", [
            "-nostdin", "-hide_banner", "-nostats", "-xerror", "-copyts",
            "-protocol_whitelist", "file", "-f", "mov", "-enable_drefs", "0", "-i", str(video),
            "-map", "0:v:0", "-map", "0:a:0", "-fps_mode", "passthrough",
            "-vf", "scale=320:-2,blackdetect=d=2,freezedetect=d=5,scale=2:2",
            "-f", "framecrc", str(log),
        ], cwd=video.parent, timeout=3600)
        v, a = timelines(log)
    diagnostic = result["stderr"]
    stream = next((s.strip() for s in diagnostic.splitlines() if "Video:" in s), "")
    dims = re.search(r"\b(\d{2,5})x(\d{2,5})\b", stream)
    if not dims or "attached pic" in stream:
        raise ValueError("无法识别视频尺寸或仅有封面")
    width, height = map(int, dims.groups())
    duration = v["end"] - v["start"]
    fps = v["frames"] / duration
    start_delta, end_delta = (abs(v[k]-a[k]) for k in ("start", "end"))
    if min(width, height) < 720 or fps < 23.5:
        raise ValueError(f"画质未达标 {width}x{height}，{fps:.2f} fps")
    if "black_duration:" in diagnostic:
        raise ValueError("检测到连续黑屏至少 2 秒")
    if expected is not None and abs(duration-expected) > .25:
        raise ValueError(f"时长不符，实测 {duration:.3f} 秒，目标 {expected} 秒")
    if max(start_delta, end_delta) > .15:
        raise ValueError(f"音画起止偏差超限 {start_delta:.3f}/{end_delta:.3f} 秒")
    if result.get("truncated", {}).get("stderr"):
        raise ValueError("验收日志超限，无法确认检测完整性")
    return dict(video_stream=stream, width=width, height=height, fps=round(fps, 3),
                duration_s=round(duration, 4), expected_s=expected, frames=v["frames"],
                av_start_ms=round(start_delta*1000), av_end_ms=round(end_delta*1000),
                warnings=["检测到至少 5 秒静帧，请复核"] if "freeze_start:" in diagnostic else [])
