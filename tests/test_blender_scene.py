import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from blender_scene import EXAMPLE, scene_data
from media_runtime import media_task
from task_plans import PlanError, validate


class BlenderTests(unittest.TestCase):
    def project_plan(self, **changes):
        data = dict(engine="eevee", project="codex-media/job-example/output/ramp.blend",
                    frame_start=31, frame_end=33)
        data.update(changes)
        return validate(dict(kind="media-run", action="blender-render", filename="clip.mp4",
                             text=json.dumps(data)))

    def test_project_range(self):
        data = scene_data(self.project_plan()["text"])
        self.assertEqual((data["frames"], data["width"], data["height"], data["fps"]),
                         (3, 1080, 1920, 30))

    def test_project_limits(self):
        for changes in [dict(project="/tmp/file.blend"), dict(project="outbox/../file.blend"),
                        dict(project="inbox/file.blend"), dict(engine="webgpu"), dict(objects=[]),
                        dict(frame_start=True), dict(frame_end=30), dict(frame_end=272)]:
            with self.subTest(changes=changes), self.assertRaises(PlanError):
                self.project_plan(**changes)

    def test_project_symlink(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "outbox").mkdir()
            (root / "private.blend").touch()
            (root / "outbox/file.blend").symlink_to(root / "private.blend")
            execute = Mock()
            with self.assertRaisesRegex(ValueError, "普通文件"):
                media_task(root, self.project_plan(project="outbox/file.blend"), execute,
                           lambda area: root if area == "workspace" else root / area, Mock())
            execute.assert_not_called()

    def plan(self, **changes):
        return validate(dict(kind="media-run", action="blender-render", filename="test.mp4",
                             text=json.dumps({**EXAMPLE, **changes})))

    def test_valid(self):
        self.assertEqual(self.plan()["action"], "blender-render")

    def test_invalid(self):
        for changes in [dict(width=321),dict(frames=True),dict(frames=1801),dict(script="test"),
                        dict(objects=[{"shape":"cube","end":[0,0,float("nan")]}]),
                        dict(objects=[{"shape":"script"}]),dict(objects=[])]:
            with self.subTest(changes=changes), self.assertRaises(PlanError):
                self.plan(**changes)

    def test_no_overwrite(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            execute = Mock()
            for name in ("test.blend","test.mp4"):
                existing = root / name
                existing.touch()
                with self.assertRaisesRegex(ValueError,"已存在"):
                    media_task(root,self.plan(),execute,lambda _:root,Mock())
                existing.unlink()
            execute.assert_not_called()
