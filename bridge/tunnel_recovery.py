"""Inspect or restart the existing Command Hub client via its fixed launchd job."""
import json
import os
import re
import subprocess
import time
from pathlib import Path


LABEL = "local.pc02.command-hub.tunnel"
TUNNEL_ID = "tunnel_6ac68e0b915481918e23f82727cc0d47"
STATE_PARTS = ("network", "command-hub")
RESTART_TIMEOUT = 45
MAX_POLL_AGE = 120


def launchctl(*args):
    return subprocess.run(["/bin/launchctl", *args], timeout=10, capture_output=True, text=True)


def control_plane_poll(binary, health, pid):
    try:
        result = subprocess.run([
            str(binary), "health", "--json", "--url-file", str(health), "--pid", str(pid),
            "--require-control-plane-poll",
        ], timeout=4, capture_output=True, text=True)
        poll = json.loads(result.stdout).get("control_plane_poll", {}).get("value")
    except (subprocess.TimeoutExpired, ValueError):
        return None
    if result.returncode == 0 and type(poll) is int and 0 <= int(time.time()) - poll <= MAX_POLL_AGE:
        return poll
    return None


def inspect(root, target):
    service = launchctl("print", target)
    match = re.search(r"^\s*pid = (\d+)$", service.stdout, re.MULTILINE)
    pid = int(match.group(1)) if match else None
    binary = root.parent / "PC02SecureMCP/bin/tunnel-client"
    health = root.joinpath(*STATE_PARTS, "health.url")
    poll = control_plane_poll(binary, health, pid) if pid else None
    return {"tunnel_id": TUNNEL_ID, "service": LABEL, "loaded": service.returncode == 0,
            "pid": pid, "connected": poll is not None, "last_control_plane_poll": poll}


def command_hub(root, *, restart=False):
    home = Path.home()
    domain = f"gui/{os.getuid()}"
    target = f"{domain}/{LABEL}"
    before = inspect(root, target)
    if not restart:
        return before

    if before["loaded"]:
        action = launchctl("kickstart", "-k", target)
    else:
        plist = home / "Library/LaunchAgents" / f"{LABEL}.plist"
        action = launchctl("bootstrap", domain, str(plist))
    if action.returncode and (before["loaded"] or launchctl("print", target).returncode):
        raise RuntimeError(action.stderr.strip() or f"启动隧道服务失败（退出码 {action.returncode}）")

    deadline = time.monotonic() + RESTART_TIMEOUT
    while time.monotonic() < deadline:
        current = inspect(root, target)
        if current["connected"] and current["pid"] != before["pid"]:
            return {**current, "previous_pid": before["pid"]}
        time.sleep(1)
    raise RuntimeError("已请求启动 Command Hub 隧道，45 秒内未确认新进程完成控制面轮询")
