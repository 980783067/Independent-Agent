"""Validate the tasks accepted from a chat client or a language model."""
import json
import re
import unicodedata
from ipaddress import ip_address
from pathlib import PurePath
from urllib.parse import urlsplit

from file_transfer import validate_upload

MAX_TEXT = 256 * 1024
MAX_CHAT_TEXT = 8192
MAX_JAVASCRIPT = 16_384
MEDIA_BUILTINS = {"blender-render": ("text", "filename"), "probe": (), "voice": ("text", "filename"), "mux": ("video", "audio", "filename")}
PROJECT_KINDS = ("register-project", "media-job", "verify-result", "import-project", "render-project", "export-result")
AREAS = ("workspace", "inbox", "outbox")
SYSTEM_ACTIONS = {
    "network-services": (),
    "dns-get": ("service",),
    "dns-set": ("service", "servers"),
    "dns-clear": ("service",),
    "proxy-get": ("service", "protocol"),
    "proxy-set": ("service", "protocol", "host", "port"),
    "proxy-state": ("service", "protocol", "enabled"),
    "power-get": (),
    "power-set": ("timer", "minutes"),
}
POWER_TIMERS = ("displaysleep", "sleep", "disksleep")
KINDS = {
    "calculator": (("left", "operator", "right"), ()),
    "calculator_to_textedit": (("left", "operator", "right"), ("output",)),
    "textedit": (("filename",), ()),
    "list-files": ((), ("area",)),
    "read-text": (("filename",), ("area",)),
    "write-text": (("filename", "text"), ("area",)),
    "copy-file": (("filename", "destination"), ("area", "destination_area")),
    "install-software": ((), ("filename", "url", "sha256", "item", "package", "cask", "scope")),
    "system-settings": (("action",), tuple(dict.fromkeys(field for args in SYSTEM_ACTIONS.values() for field in args))),
    "cleanup-scan": ((), ()),
    "cleanup-quarantine": (("candidate", "sha256"), ()),
    "cleanup-restore": (("quarantine_id",), ()),
    "cleanup-maintenance": (("snapshot",), ()),
    "swift-compile": (("filename",), ()),
    "metal": ((), ()),
    "render-sample": (("filename",), ()),
    "desktop": ((), ()),
    "desktop-flow": (("flow",), ()),
    "tunnel-status": ((), ()),
    "tunnel-restart": ((), ()),
    "codex": (("text",), ("action",)),
    "javascript": (("code",), ()),
    "media-run": (("action",), ("text", "filename", "video", "audio")),
    "upload-file": ((), ("file", "url", "data_base64", "filename", "sha256", "size")),
    "register-project": (("project", "filename", "sha256"), ()),
    "media-job": (("project",), ()),
    "verify-result": (("project", "result_id"), ()),
    "import-project": (("project",), ()),
    "render-project": (("project",), ()),
    "export-result": (("project", "result_id"), ()),
    "workflow": (("steps",), ()),
    # 通用电脑执行引擎：具体动作与参数由 universal_engine 做二级校验。
    "computer": (("action",), ("params", "timeout_s")),
}

CALCULATOR_BUTTONS = {
    "AllClear", "Delete", "Zero", "One", "Two", "Three", "Four", "Five", "Six",
    "Seven", "Eight", "Nine", "Add", "Subtract", "Multiply", "Divide", "Decimal",
    "Equals", "Negate",
}
INSTALL_SUFFIXES = (".app", ".dmg", ".zip", ".pkg")


class PlanError(ValueError):
    """A plan that cannot be accepted by the executor."""


def filename(value, suffix=None):
    if (not isinstance(value, str) or not 1 <= len(value) <= 120 or not value[0].isalnum()
            or value[-1].isspace() or len(value.encode("utf-8")) > 240
            or not all(character.isalnum() or character in " ._-" for character in value)):
        raise PlanError("文件名须为工作区内的单个名称，可用字母、数字、空格、点、下划线和连字符")
    if suffix and PurePath(value).suffix.lower() != suffix:
        raise PlanError(f"文件扩展名须为 {suffix}")
    return value


def validate_desktop(flow):
    if not isinstance(flow, dict) or set(flow) != {"application", "steps"}:
        raise PlanError("桌面流程需要 application 和 steps")
    app, steps = flow["application"], flow["steps"]
    if app not in ("com.apple.calculator", "com.apple.finder"):
        raise PlanError("桌面流程当前支持计算器和访达")
    if not isinstance(steps, list) or not 1 <= len(steps) <= 48:
        raise PlanError("桌面流程需要 1 至 48 步")
    for step in steps:
        if not isinstance(step, dict):
            raise PlanError("桌面步骤须为对象")
        action = step.get("action")
        if action == "inspect" and set(step) == {"action"}:
            continue
        if app == "com.apple.calculator":
            if (action == "press" and set(step) == {"action", "identifier"} and
                    isinstance(step["identifier"], str) and step["identifier"] in CALCULATOR_BUTTONS):
                continue
            if (action == "verify" and set(step) == {"action", "expected"} and
                    isinstance(step["expected"], str) and 1 <= len(step["expected"]) <= 120):
                continue
        raise PlanError("桌面步骤或控件超出应用支持范围")


def validate_install(plan):
    if "package" in plan:
        if set(plan) - {"kind", "package", "cask"}:
            raise PlanError("Homebrew 安装只接受 package 和可选的 cask")
        package = plan["package"]
        if (not isinstance(package, str) or len(package) > 160 or not re.fullmatch(
                r"(?:[a-zA-Z0-9][a-zA-Z0-9_-]*/[a-zA-Z0-9][a-zA-Z0-9_-]*/)?[a-zA-Z0-9][a-zA-Z0-9._+@-]*", package)):
            raise PlanError("Homebrew 包名应为现有名称或 owner/tap/name")
        if "cask" in plan and type(plan["cask"]) is not bool:
            raise PlanError("cask 须为布尔值")
        return

    if "filename" not in plan or "cask" in plan:
        raise PlanError("安装需要 inbox 中的 filename、HTTPS 下载的 filename 和 url，或 Homebrew 的 package")
    suffix = PurePath(filename(plan["filename"])).suffix.lower()
    if suffix not in INSTALL_SUFFIXES:
        raise PlanError("安装文件须为 .app、.zip、.dmg 或 .pkg")
    if plan.get("scope", "user") not in ("user", "system"):
        raise PlanError("安装范围 scope 须为 user 或 system")
    if "url" in plan:
        url = plan["url"]
        if (not isinstance(url, str) or not 1 <= len(url) <= 8192 or "\\" in url
                or any(ord(char) <= 32 or ord(char) == 127 for char in url)):
            raise PlanError("下载地址须为有效的 HTTPS URL")
        try:
            parsed = urlsplit(url)
            valid = parsed.scheme == "https" and parsed.hostname and not (
                parsed.username is not None or parsed.password is not None or parsed.fragment)
            _ = parsed.port
        except ValueError:
            valid = False
        if not valid or suffix == ".app":
            raise PlanError("URL 须为不带凭据的 HTTPS .zip、.dmg 或 .pkg 下载地址")
    if "sha256" in plan:
        digest = plan["sha256"]
        if suffix == ".app" or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            raise PlanError("sha256 须为安装文件的 64 位十六进制校验值")
    if "item" in plan:
        item_suffix = PurePath(filename(plan["item"])).suffix.lower()
        if suffix not in (".dmg", ".zip") or item_suffix not in (".app", ".pkg"):
            raise PlanError("仅可用 item 指定压缩包或磁盘映像中的 .app 或 .pkg 名称")


def valid_ip(value):
    if not isinstance(value, str) or len(value) > 45 or "%" in value:
        return False
    try:
        ip_address(value)
    except ValueError:
        return False
    return True


def validate_system_settings(plan):
    action = plan["action"]
    if not isinstance(action, str) or action not in SYSTEM_ACTIONS:
        raise PlanError("未知的系统设置操作")
    if set(plan) != {"kind", "action", *SYSTEM_ACTIONS[action]}:
        raise PlanError(f"{action} 的参数须为 {', '.join(SYSTEM_ACTIONS[action]) or '无'}")
    if "service" in plan:
        name = plan["service"]
        if (not isinstance(name, str) or not name or name.startswith("-")
                or any(unicodedata.category(char) in ("Cc", "Cf", "Cs") for char in name)
                or len(name.encode("utf-8")) > 255):
            raise PlanError("网络服务名称无效")
    if action == "dns-set":
        servers = plan["servers"]
        if not isinstance(servers, list) or not 1 <= len(servers) <= 6 or not all(map(valid_ip, servers)):
            raise PlanError("DNS 需要 1 至 6 个 IPv4 或 IPv6 地址")
        if len({ip_address(value) for value in servers}) != len(servers):
            raise PlanError("DNS 地址不能重复")
    if "protocol" in plan and plan["protocol"] not in ("http", "https"):
        raise PlanError("代理协议须为 http 或 https")
    if action == "proxy-set":
        host = plan["host"]
        if not isinstance(host, str) or not 1 <= len(host) <= 254:
            raise PlanError("代理地址须为主机名或 IP 地址")
        hostname = host[:-1] if host.endswith(".") else host
        if not valid_ip(host) and (len(hostname) > 253 or not all(
                re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                for label in hostname.split("."))):
            raise PlanError("代理地址须为主机名或 IP 地址")
        if type(plan["port"]) is not int or not 1 <= plan["port"] <= 65535:
            raise PlanError("代理端口须为 1 至 65535 的整数")
    if action == "proxy-state" and type(plan["enabled"]) is not bool:
        raise PlanError("代理开关 enabled 须为布尔值")
    if action == "power-set":
        if plan["timer"] not in POWER_TIMERS:
            raise PlanError("睡眠设置须为 displaysleep、sleep 或 disksleep")
        if type(plan["minutes"]) is not int or not 0 <= plan["minutes"] <= 1440:
            raise PlanError("睡眠时间须为 0 至 1440 的整数分钟")


def validate(plan, *, allow_workflow=True, allow_unsupported=False):
    if not isinstance(plan, dict) or not isinstance(plan.get("kind"), str):
        raise PlanError("任务必须是含 kind 字段的 JSON 对象")
    kind = plan["kind"]
    if kind == "unsupported" and allow_unsupported and set(plan) == {"kind"}:
        return plan
    if kind not in KINDS or (kind == "workflow" and not allow_workflow):
        raise PlanError("任务类型不在当前支持范围内")
    required, optional = KINDS[kind]
    fields = set(plan) - {"kind"}
    if not set(required) <= fields <= set(required) | set(optional):
        raise PlanError(f"{kind} 的必填字段或可选字段不匹配")
    if kind == "install-software":
        validate_install(plan)
    if kind == "system-settings":
        validate_system_settings(plan)
    if kind == "cleanup-quarantine":
        candidate, digest = plan["candidate"], plan["sha256"]
        if (not isinstance(candidate, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ()_.-]{0,115}\.dmg", candidate, re.IGNORECASE)
                or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)):
            raise PlanError("隔离需要扫描返回的 .dmg 文件名和 SHA-256")
    if kind == "cleanup-restore":
        identifier = plan["quarantine_id"]
        if not isinstance(identifier, str) or not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", identifier):
            raise PlanError("恢复需要 SmartCleaner 隔离编号")
    if kind == "cleanup-maintenance":
        snapshot = plan["snapshot"]
        if not isinstance(snapshot, str) or not re.fullmatch(r"[a-f0-9]{64}", snapshot):
            raise PlanError("缓存和临时文件清理需要扫描回执中的 snapshot")
    if "filename" in plan:
        filename(plan["filename"], {"textedit": ".txt", "swift-compile": ".swift", "render-sample": ".mp4"}.get(kind))
    if "destination" in plan:
        filename(plan["destination"])
    if "output" in plan:
        filename(plan["output"], ".txt")
    for key in ("area", "destination_area"):
        if key in plan and plan[key] not in AREAS:
            raise PlanError("目录须为 workspace、inbox 或 outbox")
    if kind == "write-text":
        body = plan["text"]
        if not isinstance(body, str) or len(body.encode("utf-8")) > MAX_CHAT_TEXT:
            raise PlanError(f"结构化写入接收不超过 {MAX_CHAT_TEXT} 字节的 UTF-8 文本")
    if kind == "upload-file":
        try:
            validate_upload(plan, filename)
        except ValueError as error:
            raise PlanError(str(error)) from error
    if kind in PROJECT_KINDS:
        project = plan["project"]
        if not isinstance(project, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", project):
            raise PlanError("需要本机登记的工程 ID")
        if kind == "register-project":
            filename(plan["filename"], ".zip")
            if not isinstance(plan["sha256"], str) or not re.fullmatch(r"[a-f0-9]{64}", plan["sha256"]):
                raise PlanError("工程需要 64 位小写 SHA-256")
        if kind in ("export-result", "verify-result"):
            result_id = plan["result_id"]
            if not isinstance(result_id, str) or not re.fullmatch(r"[a-f0-9]{32}", result_id):
                raise PlanError("需要 render-project 返回的结果 ID")
    if kind == "media-run":
        action = plan["action"]
        if not isinstance(action, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", action):
            raise PlanError("媒体操作名格式无效")
        if fields != {"action", *MEDIA_BUILTINS.get(action, ())}:
            raise PlanError("媒体操作参数不匹配")
        if action == "blender-render":
            from blender_scene import scene_data
            filename(plan["filename"], ".mp4")
            try:
                scene_data(plan["text"])
            except (ValueError, RecursionError) as error:
                raise PlanError(f"Blender 场景无效：{error}") from error
        if action == "voice":
            voice_text = plan["text"]
            if not isinstance(voice_text, str) or not voice_text.strip() or not 1 <= len(voice_text) <= 2000 or "\0" in voice_text:
                raise PlanError("语音文本须为 1 至 2000 字符")
            filename(plan["filename"], ".wav")
        if action == "mux":
            filename(plan["video"], ".mp4")
            filename(plan["audio"], ".wav")
            filename(plan["filename"], ".mp4")
    if kind == "codex":
        if "action" in plan and plan["action"] != "media-workspace":
            raise PlanError("Codex 可选操作仅支持 media-workspace")
        prompt = plan["text"]
        if (not allow_workflow or not isinstance(prompt, str) or not prompt.strip()
                or len(prompt.encode()) > 12000 or "\0" in prompt):
            raise PlanError("Codex 仅支持独立任务，提示词须为 1 至 12000 字节")
    if kind == "javascript":
        code = plan["code"]
        if not isinstance(code, str) or not code.strip() or len(code.encode("utf-8")) > MAX_JAVASCRIPT:
            raise PlanError(f"JavaScript 源码须为 1 至 {MAX_JAVASCRIPT} 字节的 UTF-8 文本")
    if kind in ("calculator", "calculator_to_textedit"):
        left, right, symbol = plan["left"], plan["right"], plan["operator"]
        if any(type(value) is not int or abs(value) > 999_999 for value in (left, right)):
            raise PlanError("计算操作数须为绝对值不超过 999999 的整数")
        if symbol not in ("+", "-", "*", "/") or (symbol == "/" and (right == 0 or left % right)):
            raise PlanError("计算器支持整数加、减、乘和整除，除数须非零")
    if kind == "desktop-flow":
        validate_desktop(plan["flow"])
    if kind == "computer":
        action = plan["action"]
        if not isinstance(action, str) or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", action):
            raise PlanError("computer 的 action 须为 1 至 64 字符的小写动作标识")
        params = plan.get("params", {})
        if not isinstance(params, dict):
            raise PlanError("computer 的 params 须为 JSON 对象")
        try:
            serialized = json.dumps(params, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError) as error:
            raise PlanError("computer 的 params 无法序列化") from error
        if len(serialized.encode("utf-8")) > 110_000:
            raise PlanError("computer 的 params 超过 110000 字节；大文件请使用现有 upload_file 或分块读取")
        if "timeout_s" in plan:
            timeout = plan["timeout_s"]
            if type(timeout) is not int or not 1 <= timeout <= 3600:
                raise PlanError("computer 的 timeout_s 须为 1 至 3600 的整数")
    if kind == "workflow":
        steps = plan["steps"]
        if not isinstance(steps, list) or not 1 <= len(steps) <= 8:
            raise PlanError("工作流需要 1 至 8 个步骤")
        for step in steps:
            validate(step, allow_workflow=False)
    return plan


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise PlanError("计划包含重复的 JSON 字段")
        result[key] = value
    return result


def reject_constant(_value):
    raise PlanError("计划中的数字必须是有效 JSON 值")


DECODER = json.JSONDecoder(object_pairs_hook=unique_keys, parse_constant=reject_constant)


def load_direct(value):
    try:
        return validate(DECODER.decode(value.strip()))
    except json.JSONDecodeError as error:
        raise PlanError("结构化任务 JSON 格式无效") from error


def validate_model_object(plan):
    if isinstance(plan, dict) and set(plan) == {"plan_json"}:
        if not isinstance(plan["plan_json"], str):
            raise PlanError("Hermes 传输封装缺少计划文本")
        try:
            plan = DECODER.decode(plan["plan_json"].strip())
        except json.JSONDecodeError as error:
            raise PlanError("Hermes 封装中的计划 JSON 无效") from error
    return validate(plan, allow_unsupported=True)


def model_plan(content):
    if isinstance(content, list):
        content = "\n".join(part.get("text", "") for part in content
                            if isinstance(part, dict) and part.get("type") in ("text", "output_text")
                            and isinstance(part.get("text"), str))
    if not isinstance(content, str) or len(content) > 32_768:
        raise PlanError("Hermes 回复为空或超出计划长度")
    body = re.sub(r"<think\b[^>]*>.*?</think\s*>", "", content, flags=re.I | re.S).strip()
    if not body or re.search(r"</?think\b", body, flags=re.I):
        raise PlanError("Hermes 回复为空或推理区未闭合")
    if body.startswith(("{", "[")):
        try:
            return validate_model_object(DECODER.decode(body))
        except json.JSONDecodeError as error:
            raise PlanError("Hermes 计划 JSON 不完整或含额外内容") from error
    blocks = re.findall(r"(?ims)^\s*```(?:json)?[ \t]*\r?\n(.*?)^\s*```[ \t]*$", body)
    unboxed = re.sub(r"(?ims)^\s*```[^\n]*\n.*?^\s*```[ \t]*$", "", body)
    candidates = []
    try:
        for block in blocks:
            candidates.append(DECODER.decode(block.strip()))
        position = 0
        start_object = re.compile(r"(?m)^[ \t]*(?=\{|\[)")
        while match := start_object.search(unboxed, position):
            start = match.end()
            plan, position = DECODER.raw_decode(unboxed, start)
            end = unboxed.find("\n", position)
            if unboxed[position:end if end >= 0 else len(unboxed)].strip():
                raise PlanError("同一行包含计划之外的内容")
            candidates.append(plan)
    except json.JSONDecodeError as error:
        raise PlanError("Hermes 计划 JSON 不完整或格式无效") from error
    if len(candidates) != 1:
        raise PlanError("Hermes 回复需要恰好一个任务对象")
    return validate_model_object(candidates[0])
