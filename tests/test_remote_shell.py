import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import agent
from task_plans import validate, PlanError


class RemoteShellTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        override = patch.object(agent, "ROOT", self.root)
        override.start()
        self.addCleanup(override.stop)
        self.flag = self.root / "remote-shell.enabled"
        self.flag.touch()
        self.plan = dict(kind="shell", command="pwd", cwd=str(self.root))

    def test_disabled(self):
        self.flag.unlink()
        with self.assertRaises(ValueError):
            agent.shell_request(self.plan)

    def test_explicit_only(self):
        for plan in (self.plan, dict(kind="workflow", steps=[self.plan])):
            with self.assertRaises(PlanError):
                validate(plan, allow_unsupported=True)

    def test_invalid(self):
        for args in [dict(timeout=v) for v in (True, 0, 3601)] + [
                dict(command=" "), dict(command="a\0b"), dict(cwd="."), dict(argv=[])]:
            with self.assertRaises(ValueError):
                agent.shell_request({**self.plan, **args})

    def execute(self, cmd):
        req = agent.shell_request(dict(self.plan, command=cmd, timeout=1))
        return agent.local_command_receipt(req, "test", "chatgpt-shell")

    def test_failure(self):
        data = self.execute("printf ok > probe && cat probe; printf err >&2; exit 7")
        self.assertEqual(data["status"], "failed")
        result = data["result"]
        self.assertEqual((result["stdout"], result["stderr"], result["exit_code"]), ("ok","err",7))

    def test_timeout(self):
        self.assertTrue(self.execute("sleep 4")["result"]["timed_out"])

    def test_quick_limits(self):
        self.assertEqual(agent.shell_request(dict(self.plan, quick=True))["timeout"], 30)
        for args in [dict(quick=1), dict(quick=True, timeout=31)]:
            with self.assertRaises(ValueError):
                agent.shell_request(dict(self.plan, **args))

    def test_queue_order(self):
        import os
        files = [self.root / (c*32 + ".json") for c in "fa"]
        for i, path in enumerate(files):
            path.touch()
            os.utime(path, (100+i, 100+i))
        self.assertEqual(agent.pending_jobs(self.root), files)
