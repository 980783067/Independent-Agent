import hashlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

from media_projects import project_task
from media_acceptance import captions, inspect_video
from task_plans import validate

FF = Path.home() / "Library/Application Support/Independent Agent V1/media/toolchains/ffmpeg"
SRT = "1\n00:00:00,000 --> 00:00:00,900\n测试\n"


def call(tool, args, **opts):
    assert tool == "ffmpeg"
    proc = subprocess.run([str(FF), *args], capture_output=True, text=True, timeout=30)
    if proc.returncode:
        raise ValueError(proc.stderr[-500:])
    return {"stderr": proc.stderr}


class Validation(unittest.TestCase):
    def test_captions(self):
        for raw in ("", SRT * 2, SRT.replace("900", "999"), SRT.replace("测试", "")):
            with self.assertRaises(ValueError):
                captions(io.BytesIO(raw.encode()), ".srt", .82)
        self.assertEqual(1, captions(io.BytesIO(b"WEBVTT\n\n00:00.000 --> 00:01.000\nOK"), ".vtt", 1)["cues"])

    def test_scope(self):
        base = dict(kind="register-project", project="demo", filename="a.zip", sha256="a"*64)
        for kwargs in (dict(entry="run"), dict(sha256="x"), dict(filename="../a.zip"),dict(project="a/b")):
            with self.assertRaises(ValueError):
                validate({**base, **kwargs})


@unittest.skipUnless(FF.exists(), "PC-02 FFmpeg unavailable")
class RealMedia(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for d in ("media", "inbox", "outbox"):
            (self.root / d).mkdir()
        self.archive = self.root / "inbox/test.zip"

    def make(self, audio=1, duration=1, extra=False):
        call("ffmpeg", ["-f","lavfi","-i","testsrc2=s=1280x720:r=25:d=1",
                        "-f","lavfi","-i",f"sine=d={audio}", "-map","0:v","-c:v","libx264",
                        "-preset","ultrafast",str(self.root/"video.mp4"),"-map","1:a",str(self.root/"audio.wav")])
        with ZipFile(self.archive, "w") as z:
            for name in ("video.mp4", "audio.wav"):
                z.write(self.root/name, name)
            z.writestr("project.json",json.dumps({"duration_s":duration}))
            z.writestr("subtitles.srt",SRT)
            if extra:
                z.writestr("script.js","")
        return dict(filename="test.zip", sha256=hashlib.sha256(self.archive.read_bytes()).hexdigest())

    def task(self, kind, **args):
        return project_task(self.root, validate(dict(kind=kind, project="demo", **args)), lambda n:self.root/n, call)

    def test_round_trip(self):
        data = self.make()
        self.task("register-project", **data)
        with self.assertRaises(ValueError):
            self.task("register-project", **data)
        report = self.task("media-job")
        self.assertEqual(report["acceptance"]["frames"], 25)
        rid = report["result_id"]
        self.assertTrue(self.task("verify-result", result_id=rid)["acceptance"]["passed"])
        self.assertEqual(3, len(self.task("export-result", result_id=rid)["artifacts"]))
        next(self.root.glob("media/projects/*/*/results/*/subtitles.srt")).write_text("changed")
        with self.assertRaisesRegex(ValueError,"改变"):
            self.task("export-result", result_id=rid)

    def test_wrong_duration(self):
        self.task("register-project", **self.make(duration=3))
        with self.assertRaisesRegex(ValueError,"时长"):
            self.task("media-job")

    def test_sync(self):
        self.task("register-project", **self.make(audio=.5))
        with self.assertRaisesRegex(ValueError,"偏差"):
            self.task("media-job")
        self.assertFalse(list(self.root.glob("media/projects/*/*/results/*")))

    def test_extra_file(self):
        with self.assertRaises(ValueError):
            self.task("register-project", **self.make(extra=True))
        self.assertFalse((self.root/"media/projects.json").exists())

    def test_black_and_corruption(self):
        path = self.root/"black.mp4"
        call("ffmpeg", ["-f","lavfi","-i","color=black:s=1280x720:d=3","-f","lavfi","-i","sine=d=3",str(path)])
        with self.assertRaisesRegex(ValueError,"黑屏"):
            inspect_video(path, call)
        path.write_bytes(path.read_bytes()[:1000])
        with self.assertRaises(ValueError):
            inspect_video(path, call)
