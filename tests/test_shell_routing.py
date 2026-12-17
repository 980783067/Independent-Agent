import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


class ShellRouting(unittest.TestCase):
    def test_live_stdio_and_workers(self):
        with tempfile.TemporaryDirectory() as home:
            root = Path(home) / "Library/Application Support/Independent Agent V1"
            src = Path(__file__).resolve().parents[1] / "src"
            for sub in ("workspace", "tmp", "receipts", "local-pending", "local-running",
                        "quick-pending", "quick-running"):
                (root / sub).mkdir(parents=True)
            for path in src.glob("*.py"):
                shutil.copyfile(path, root / ("agent" if path.name == "agent.py" else path.name))
            flag = root / "remote-shell.enabled"
            flag.touch()

            def run(*args, data=""):
                return subprocess.check_output(
                    ["/usr/bin/python3", *args], cwd=root, text=True, input=data,
                    env=dict(os.environ, HOME=home, PYTHONPATH=""), timeout=12)

            def call(name, **args):
                msg = dict(jsonrpc="2.0", id=1, method="tools/call",
                           params=dict(name=name, arguments=args))
                result = json.loads(run("mcp_bridge.py", "--chatgpt", data=json.dumps(msg)+"\n"))["result"]
                self.assertFalse(result.get("isError"), result)
                return json.loads(result["content"][0]["text"])

            def send(key, quick=False):
                return call("submit_pc02_job", request_id="routing-fixture-"+key,
                            goal=json.dumps(dict(kind="shell", command="echo "+key+" >> record",
                                                 quick=quick, timeout=5)))
            first = send("first")
            self.assertEqual(first["queue"], "local-pending")
            self.assertEqual(send("second")["position"], 2)
            self.assertEqual(send("fast", True)["queue"], "quick-pending")
            run("agent", "quick-worker")
            log = root / "workspace/record"
            self.assertEqual(log.read_text(), "fast\n")
            run("agent", "local-worker")
            self.assertEqual(send("first")["status"], "succeeded")
            self.assertEqual(log.read_text(), "fast\nfirst\nsecond\n")
            self.assertFalse(list((root/"local-pending").iterdir()))
            blocked = send("blocked", True)
            flag.unlink()
            run("agent", "quick-worker")
            self.assertEqual(call("pc02_job_status", job_id=blocked["id"])["status"], "failed")
            self.assertNotIn("blocked", log.read_text())
