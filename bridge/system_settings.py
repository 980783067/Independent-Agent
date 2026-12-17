"""Use PC-02's installed privileged helper for supported macOS settings."""

import re
import stat
from ipaddress import ip_address
from pathlib import Path

from task_plans import POWER_TIMERS, SYSTEM_ACTIONS, valid_ip

HELPER = Path("/Library/PrivilegedHelperTools/local.pc02.independent-agent.system-settings")
WRITE_ACTIONS = {
    "dns-set": "dns-get", "dns-clear": "dns-get", "proxy-set": "proxy-get",
    "proxy-state": "proxy-get", "power-set": "power-get",
}


def helper_installed():
    try:
        info = HELPER.lstat()
    except OSError:
        return False
    return (stat.S_ISREG(info.st_mode) and info.st_uid == 0
            and bool(info.st_mode & stat.S_IXUSR) and not info.st_mode & (stat.S_IWGRP | stat.S_IWOTH))


def parse_settings(action, output):
    if action == "network-services":
        return {"services": [{"name": line.removeprefix("*"), "enabled": not line.startswith("*")}
                             for line in output.splitlines() if line and not line.startswith("An asterisk ")]}
    if action == "dns-get":
        if output.startswith("There aren't any DNS Servers set on "):
            return {"servers": []}
        servers = output.splitlines()
        if servers and all(map(valid_ip, servers)):
            return {"servers": [str(ip_address(value)) for value in servers]}
    if action == "proxy-get":
        fields = dict(line.split(":", 1) for line in output.splitlines() if ":" in line)
        enabled = fields.get("Enabled", "").strip()
        port = fields.get("Port", "").strip()
        authenticated = fields.get("Authenticated Proxy Enabled", "").strip()
        if enabled in ("Yes", "No") and "Server" in fields and port.isascii() and port.isdecimal():
            return {"enabled": enabled == "Yes", "host": fields["Server"].strip(), "port": int(port),
                    "authenticated": authenticated == "1"}
    if action == "power-get":
        profiles = {}
        for line in output.splitlines():
            if line.endswith(":"):
                profiles[line[:-1]] = {}
            elif profiles:
                setting = re.fullmatch(r"\s*(\w+)\s+(\d+)\s*", line)
                if setting and setting[1] in POWER_TIMERS:
                    profiles[next(reversed(profiles))][setting[1]] = int(setting[2])
        if profiles and all(profiles.values()):
            return {"profiles": profiles}
    raise RuntimeError(f"macOS 对 {action} 返回了无法核对的设置")


def normalize_host(host):
    return str(ip_address(host)) if valid_ip(host) else host.rstrip(".").casefold()


def matches_request(action, plan, settings):
    if action in ("dns-set", "dns-clear"):
        return settings["servers"] == [str(ip_address(value)) for value in plan.get("servers", [])]
    if action == "proxy-set":
        return normalize_host(settings["host"]) == normalize_host(plan["host"]) and settings["port"] == plan["port"]
    if action == "proxy-state":
        return settings["enabled"] == plan["enabled"]
    return all(profile.get(plan["timer"]) == plan["minutes"] for profile in settings["profiles"].values())


def system_settings(plan, working_dir, run):
    if not helper_installed():
        raise RuntimeError("找不到已安装的 PC-02 管理员设置辅助程序")

    def call(action, **overrides):
        fields = {**plan, **overrides}
        arguments = []
        for field in SYSTEM_ACTIONS[action]:
            value = fields[field]
            if field == "servers":
                arguments.extend(str(ip_address(address)) for address in value)
            elif field == "enabled":
                arguments.append("on" if value else "off")
            else:
                arguments.append(str(value))
        try:
            return run(["/usr/bin/sudo", "-n", str(HELPER), action, *arguments], working_dir, 30)
        except RuntimeError as error:
            if str(error).startswith("sudo:"):
                raise RuntimeError(f"PC-02 管理员设置调用未获授权。{error}") from error
            raise

    action = plan["action"]
    result = {"action": action, **{key: plan[key] for key in ("service", "protocol", "timer") if key in plan}}
    if action not in WRITE_ACTIONS:
        return {**result, "settings": parse_settings(action, call(action))}
    read_action = WRITE_ACTIONS[action]
    previous = parse_settings(read_action, call(read_action))
    if matches_request(action, plan, previous):
        return {**result, "changed": False, "settings": previous}
    if action == "proxy-set" and previous["authenticated"]:
        raise ValueError("已启用需要认证的代理。当前维护通道只能配置无需认证的代理。")
    call(action)
    if action == "proxy-set" and not previous["enabled"]:
        # macOS enables the proxy when an address is written through networksetup.
        call("proxy-state", enabled=False)
    current = parse_settings(read_action, call(read_action))
    if not matches_request(action, plan, current) or (action == "proxy-set" and current["enabled"] != previous["enabled"]):
        raise RuntimeError(f"{action} 写入后的 macOS 设置与请求不一致。读回值 {current}")
    return {**result, "changed": True, "previous": previous, "settings": current}
