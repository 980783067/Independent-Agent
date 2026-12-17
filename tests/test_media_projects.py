import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile, ZipInfo

from media_projects import project_task
from task_plans import PlanError, validate


class ProjectTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for segment in ("media", "workspace/inbox", "workspace/outbox"):
            (self.root / segment).mkdir(parents=True)

    def area(self, name):
        return self.root / "workspace" / ("" if name == "workspace" else name)

    def package(self, extra=None):
        path = self.area("inbox") / "fixture.zip"
        with ZipFile(path, mode="w") as archive:
            archive.writestr("src/render.mjs", "")
            if extra:
                archive.writestr(extra, "escape")
        (self.root / "media/projects.json").write_text(json.dumps({
            "fixture": {
                "archive": path.name,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "renderer": {"entry": "src/render.mjs"},
            },
        }))
        return path

    def run_task(self, kind, call=None, *, launch=None, **options):
        plan = validate({"kind": kind, "project": "fixture", **options})
        return project_task(self.root, plan, self.area, call, launch=launch)

    def test_project_path_and_options_are_validated_before_execution(self):
        bad = (
            {"kind": "import-project", "project": "../fixture"},
            {"kind": "render-project", "project": "fixture", "args": ["--anything"]},
            {"kind": "export-result", "project": "fixture", "result_id": "/tmp/no"},
        )
        for plan in bad:
            with self.subTest(plan=plan), self.assertRaises(PlanError):
                validate(plan)

    def test_import_rejects_escape_links_and_package_replacement(self):
        link = ZipInfo("src/link")
        link.create_system = 3
        link.external_attr = 0o120777 << 16
        for entry in ("../../outside", link):
            self.package(entry)
            with self.assertRaises(ValueError):
                self.run_task("import-project")
        path = self.package()
        path.write_bytes(b"unapproved replacement")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            self.run_task("import-project")
        self.assertFalse((self.root / "outside").exists())

    def test_import_render_and_export_are_transactional(self):
        def simulate_renderer(tool, args, **options):
            if tool == "ffmpeg":
                Path(args[-1]).write_text("#tb 0: 1/25\n#tb 1: 1/25\n0,0,0,1,6\n1,0,0,1,6\n")
                return {"stderr": "Stream #0:0: Video: fixture, 1280x720"}
            env = options["extra_env"]
            self.assertTrue(Path(args[0]).is_relative_to(options["cwd"]))
            Path(env["PC02_VIDEO_OUTPUT"]).write_bytes(b"fixture mp4 placeholder")
            Path(env["PC02_SUBTITLE_OUTPUT"]).write_text("1\n00:00:00,000 --> 00:00:00,040\nOK")
            Path(env["PC02_GPU_REPORT"]).write_text('{"backend":"webgpu","adapter":"fixture"}')

        self.package()
        self.assertFalse(self.run_task("import-project")["already_imported"])
        self.assertTrue(self.run_task("import-project")["already_imported"])
        performance = self.run_task("render-project", simulate_renderer)
        result_id = performance["result_id"]
        export = self.run_task("export-result", result_id=result_id)
        self.assertEqual(3, len(export["artifacts"]))
        for file in export["artifacts"]:
            self.assertEqual(file["sha256"], hashlib.sha256(Path(file["path"]).read_bytes()).hexdigest())
        self.assertEqual(export, self.run_task("export-result", result_id=result_id))

    def test_background_project_starts_then_publishes_with_same_task(self):
        def launch(action):
            self.assertEqual("fixture-start", action)
            return {"stdout": json.dumps({"project": "fixture", "state": next(states)})}

        def publish(tool, args, **options):
            if tool == "ffmpeg":
                Path(args[-1]).write_text("#tb 0: 1/25\n#tb 1: 1/25\n0,0,0,1,6\n1,0,0,1,6\n")
                return {"stderr": "Stream #0:0: Video: fixture, 1280x720"}
            env = options["extra_env"]
            Path(env["PC02_VIDEO_OUTPUT"]).write_bytes(b"fixture video")
            Path(env["PC02_SUBTITLE_OUTPUT"]).write_text("1\n00:00:00,000 --> 00:00:00,040\nOK")
            Path(env["PC02_GPU_REPORT"]).write_text('{"backend":"webgpu"}')

        self.package()
        profiles = self.root / "media/projects.json"
        config = json.loads(profiles.read_text())
        config["fixture"]["renderer"]["background_action"] = "fixture-start"
        profiles.write_text(json.dumps(config))
        states = iter(("submitted", "rendering", "completed"))

        with self.assertRaisesRegex(ValueError, "尚未导入"):
            self.run_task("render-project", launch=launch)
        self.run_task("import-project")
        submitted = self.run_task("render-project", launch=launch)
        running = self.run_task("render-project", launch=launch)
        self.assertEqual({"project": "fixture", "state": "submitted", "background": True}, submitted)
        self.assertEqual({"project": "fixture", "state": "rendering", "background": True}, running)
        finished = self.run_task("render-project", publish, launch=launch)
        self.assertEqual(3, len(self.run_task("export-result", result_id=finished["result_id"])["artifacts"]))
        reused = self.run_task("media-job", launch=launch)
        self.assertTrue(reused["reused"])
        self.assertEqual(finished["result_id"], reused["result_id"])


if __name__ == "__main__":
    unittest.main()
