#!/usr/bin/python3
"""Scope-limited stdio MCP entry point for the Independent Agent queue."""
import fcntl
import hashlib
import importlib.machinery
import json
import os
import re
import sys
import time
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

from file_transfer import MAX_INLINE, MAX_UPLOAD
from media_projects import project_profiles
from media_runtime import MEDIA_TOOLS, recipes
from software_install import homebrew
from system_settings import helper_installed
from task_plans import DECODER, AREAS, INSTALL_SUFFIXES, KINDS, MAX_JAVASCRIPT, MEDIA_BUILTINS, POWER_TIMERS, SYSTEM_ACTIONS, validate
import universal_engine

RUNTIME = Path(__file__).resolve().parent
loader = importlib.machinery.SourceFileLoader("independent_queue", str(RUNTIME / "agent"))
agent = module_from_spec(spec_from_loader(loader.name, loader))
loader.exec_module(agent)
INDEX = RUNTIME / "chat-jobs"
INDEX_LIMIT = 4096
INPUT_LIMIT = 131_072
VERSION = "1.3.0"
DIRECT = sys.argv[1:] == ["--chatgpt"]
if DIRECT:
    import mp4_return

GOAL = {
    "type": "object",
    "properties": {
        "goal": {"type": "string", "maxLength": 1000, "description": "The task explicitly requested by the user, or a serialized JSON task with kind and validated task fields."},
        "request_id": {"type": "string", "minLength": 16, "maxLength": 100,
                       "description": "Client-generated identifier. Reuse it when retrying the same request."},
    },
    "required": ["goal", "request_id"], "additionalProperties": False,
}
JOB = {"type": "object", "properties": {"job_id": {"type": "string", "pattern": "^[a-f0-9]{32}$"}},
       "required": ["job_id"], "additionalProperties": False}
OPENAI_FILE = {
    "type": "object",
    "properties": {
        "download_url": {"type": "string"}, "file_id": {"type": "string"},
        "mime_type": {"type": "string"}, "file_name": {"type": "string"},
    },
    "required": ["download_url", "file_id"],
    "additionalProperties": False,
}
UPLOAD_OPTIONS = {
    "filename": {"type": "string", "description": "Optional single destination name in the PC-02 inbox."},
    "sha256": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
    "size": {"type": "integer", "minimum": 0, "maximum": MAX_UPLOAD},
}
UPLOAD = {
    "type": "object",
    "properties": {"file": OPENAI_FILE, **UPLOAD_OPTIONS, "request_id": GOAL["properties"]["request_id"]},
    "required": ["file", "request_id"],
    "additionalProperties": False,
}
STRUCTURED = {
    "type": "object",
    "properties": {
        "request_id": GOAL["properties"]["request_id"],
        "task": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": list(KINDS)},
                "left": {"type": "integer"}, "right": {"type": "integer"},
                "operator": {"type": "string", "enum": ["+", "-", "*", "/"]},
                "filename": {"type": "string"}, "output": {"type": "string"},
                "destination": {"type": "string"}, "text": {"type": "string"},
                "url": {"type": "string"}, "sha256": {"type": "string"}, "item": {"type": "string"},
                "candidate": {"type": "string"}, "quarantine_id": {"type": "string"},
                "snapshot": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
                "package": {"type": "string"}, "cask": {"type": "boolean"},
                "scope": {"type": "string", "enum": ["user", "system"]},
                "action": {"type": "string", "description": "A system-settings action or a media-run action from pc02_capabilities."},
                "video": {"type": "string"}, "audio": {"type": "string"},
                "file": OPENAI_FILE, "data_base64": {"type": "string", "maxLength": (MAX_INLINE + 2) // 3 * 4},
                "size": UPLOAD_OPTIONS["size"],
                "project": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"},
                "result_id": {"type": "string", "pattern": "^[a-f0-9]{32}$"},
                "service": {"type": "string"}, "servers": {"type": "array", "items": {"type": "string"}},
                "protocol": {"type": "string", "enum": ["http", "https"]},
                "host": {"type": "string"}, "port": {"type": "integer"}, "enabled": {"type": "boolean"},
                "timer": {"type": "string", "enum": list(POWER_TIMERS)}, "minutes": {"type": "integer"},
                "area": {"type": "string", "enum": list(AREAS)},
                "destination_area": {"type": "string", "enum": list(AREAS)},
                "flow": {"type": "object"},
                "code": {"type": "string", "maxLength": MAX_JAVASCRIPT},
                "steps": {"type": "array", "minItems": 1, "maxItems": 8, "items": {"type": "object"}},
                "params": {"type": "object", "description": "kind=computer 的动作参数；由统一执行引擎做二级校验。"},
                "timeout_s": {"type": "integer", "minimum": 1, "maximum": 3600},
            },
            "required": ["kind"], "additionalProperties": False,
        },
    },
    "required": ["request_id", "task"], "additionalProperties": False,
}
COMPUTER = {
    "type": "object",
    "properties": {
        "request_id": GOAL["properties"]["request_id"],
        "action": {"type": "string", "pattern": "^[a-z][a-z0-9_.-]{0,63}$",
                   "description": "通用动作，例如 fs.read、observe、click、type、press、window.move、sequence。"},
        "params": {"type": "object", "description": "动作参数，详见 pc02_capabilities 的 universal_engine。"},
        "timeout_s": {"type": "integer", "minimum": 1, "maximum": 3600,
                      "description": "整个任务的总时限（秒），默认 300。"},
    },
    "required": ["request_id", "action"], "additionalProperties": False,
}
CONTROL = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["status", "takeover", "release", "estop", "reset_estop"]},
        "reason": {"type": "string", "maxLength": 200},
    },
    "required": ["action"], "additionalProperties": False,
}
ARTIFACT = {
    "type": "object",
    "properties": {
        "job_id": JOB["properties"]["job_id"],
        "index": {"type": "integer", "minimum": 0, "maximum": 255,
                  "description": "任务回执中第几个 PNG 截图产物，默认 0。"},
    },
    "required": ["job_id"], "additionalProperties": False,
}
TOOLS = [
    {"name": "upload_file", "title": "Upload file to PC-02",
     "description": "Transfer one ChatGPT-authorized attachment or available generated file to the PC-02 inbox. Accepts binary files such as ZIP when ChatGPT provides a file reference. Returns a job ID. Poll pc02_job_status for the verified byte count and SHA-256 before importing.",
     "inputSchema": UPLOAD, "_meta": {"openai/fileParams": ["file"]},
     "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True}},
    {"name": "submit_pc02_job", "description": "Queue a user-requested job on PC-02's Independent Agent. Accepts natural language or JSON. Call pc02_capabilities for file cleanup, software installation and system settings. Returns a job ID for polling.",
     "inputSchema": GOAL, "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True}},
    {"name": "submit_pc02_task", "description": "Queue a validated structured job directly on PC-02. Supports explicit Codex CLI requests (kind codex, text prompt), Command Hub tunnel diagnostics and restart, isolated JavaScript, and other Independent Agent tasks. Call pc02_capabilities and poll the job ID.",
     "inputSchema": STRUCTURED, "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True}},
    {"name": "pc02_job_status", "description": "Read PC-02 progress and receipt for a job submitted through this connector. Poll with the ID from submit_pc02_job. Report finished work only after the receipt succeeds.",
     "inputSchema": JOB, "annotations": {"readOnlyHint": True, "openWorldHint": False}},
    {"name": "pc02_capabilities", "description": "Identify the local Mac and list tasks supported by Independent Agent.",
      "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
      "annotations": {"readOnlyHint": True, "openWorldHint": False}},
    {"name": "pc02_computer", "title": "PC-02 通用电脑执行引擎",
     "description": "提交一个经过校验的通用电脑任务并立即返回 job_id。动作包括：system.info；permissions.status/request/open_settings；session.status；fs.list/stat/read/write/mkdir/copy/move/trash/delete/empty_trash/search/du；exec（shell、AppleScript、JavaScript）；observe/ui.find（实时 AX+Vision OCR）；screenshot；click/drag/scroll/move；type/press/paste；clipboard.get/set；apps.list；app.launch/activate/quit；windows.list/window.action；wait；control.*；sequence（多步闭环）。提交后用 pc02_job_status 轮询，progress 显示步骤进度；取消用 pc02_cancel_job。截图用 pc02_get_artifact 回传。始终以回执中的 verified 与真实结果为准，不重复提交已完成的 request_id。",
     "inputSchema": COMPUTER,
     "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": True}},
    {"name": "pc02_cancel_job", "title": "取消 PC-02 任务",
     "description": "请求取消已提交的通用电脑任务；任务在步骤边界或原生命令轮询点停止，最终状态以 pc02_job_status 为准。",
     "inputSchema": JOB, "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True}},
    {"name": "pc02_control", "title": "PC-02 人工接管与急停",
     "description": "立即设置 PC-02 通用引擎的人工接管/释放/急停/复位状态，或查询状态。接管或急停时桌面输入类动作会被拒绝。",
     "inputSchema": CONTROL, "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True}},
    {"name": "pc02_get_artifact", "title": "读取 PC-02 截图产物",
     "description": "从已成功完成的通用任务回执中读取第一张/指定序号的 PNG 截图，作为 MCP image 内容返回并附带 SHA-256 元数据。",
     "inputSchema": ARTIFACT, "annotations": {"readOnlyHint": True, "openWorldHint": False}},
]


if DIRECT and agent.shell_enabled():
    props = next(t for t in TOOLS if t["name"] == "submit_pc02_task")["inputSchema"]["properties"]["task"]["properties"]
    props["kind"]["enum"].append("shell")
    props.update(quick={"type":"boolean"}, command={"type":"string","maxLength":32768}, cwd={"type":"string"},
                 timeout={"type":"integer","minimum":1,"maximum":3600})
    GOAL["properties"]["goal"]["maxLength"] = 65536
    for t in TOOLS:
        if t["name"] in ("submit_pc02_job", "submit_pc02_task"):
            t["annotations"]["destructiveHint"] = True
            t["description"] += ' For user-authorized Mac terminal or Python execution use {"kind":"shell","command":"pwd"}. Runs as Mac user with write access. See pc02_capabilities.'

if DIRECT:
    TOOLS.extend(mp4_return.TOOLS)


def chat_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{32}", value):
        raise ValueError("任务 ID 格式无效")
    return value


def with_progress(result, job_id):
    """为状态查询附加通用引擎的实时步骤进度，不修改磁盘回执。"""
    if isinstance(result, dict) and "progress" not in result:
        progress = universal_engine.progress_snapshot(job_id)
        if progress is not None:
            result = dict(result)
            result["progress"] = progress
    return result


def receipt_state(job_id):
    name = chat_id(job_id) + ".json"
    if not (INDEX / name).is_file():
        return {"id": job_id, "status": "not_found"}
    receipt = agent.RECEIPTS / name
    try:
        data = json.loads(agent.read_text(receipt, agent.MAX_REQUEST))
    except FileNotFoundError:
        for directory, state in ((agent.QUICK_PENDING, "queued"), (agent.QUICK_RUNNING, "running"), (agent.LOCAL_PENDING, "queued"), (agent.LOCAL_RUNNING, "running"), (agent.PENDING, "queued"), (agent.RUNNING, "running")):
            if (directory / name).is_file():
                status = {"id": job_id, "status": state}
                if directory in (agent.LOCAL_PENDING, agent.QUICK_PENDING):
                    jobs = agent.pending_jobs(directory)
                    if directory / name in jobs:
                        status.update(queue=directory.name, position=jobs.index(directory / name)+1,
                                      waiting_seconds=max(0,int(time.time()-json.loads((INDEX / name).read_text())["created_at"])))
                if state == "running":
                    try:
                        plan = json.loads((directory / name).read_text()).get("plan",{})
                        if plan.get("action") == "blender-render":
                            for marker in (RUNTIME / "tmp").glob("blender-*/output-name"):
                                if marker.read_text() == plan["filename"]:
                                    from blender_scene import scene_data
                                    status.update(frames_done=len(list(marker.parent.glob("frame_*.png"))),
                                                  frames_total=scene_data(plan["text"])["frames"])
                    except (OSError, ValueError, KeyError):
                        pass
                return with_progress(status, job_id)
        if receipt.is_file():
            return with_progress(json.loads(agent.read_text(receipt, agent.MAX_REQUEST)), job_id)
        marker = json.loads(agent.read_text(INDEX / name, INDEX_LIMIT))
        return with_progress({"id": job_id, "status": "queued" if time.time() - marker["created_at"] < 30 else "interrupted"}, job_id)
    return with_progress(data, job_id)


def explicit_plan(plan):
    if DIRECT and isinstance(plan, dict) and plan.get("kind") == "shell":
        agent.shell_request(plan)
        return plan
    return validate(plan)


def submit(args, *, structured=False):
    expected = "task" if structured else "goal"
    if set(args) != {expected, "request_id"}:
        raise ValueError(f"提交需要 {expected} 和 request_id")
    request_id = args["request_id"]
    if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,100}", request_id):
        raise ValueError("请求 ID 须为 16 至 100 个字母、数字、连字符或下划线")
    if structured:
        plan = explicit_plan(args["task"])
        canonical = json.dumps(plan, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(("structured:" + canonical).encode()).hexdigest()
        request = {"operation": "task", "plan": plan, "trigger": "chatgpt"}
    else:
        goal = args["goal"]
        if not isinstance(goal, str) or not goal.strip() or len(goal.encode()) > 65536:
            raise ValueError("任务为空或超过 65536 字节")
        parsed = explicit_plan(DECODER.decode(goal.strip())) if goal.lstrip().startswith(("{", "[")) else None
        if len(goal.encode()) > 1500 and (parsed or {}).get("kind") != "shell":
            raise ValueError("普通任务上限为 1500 字节")
        digest = hashlib.sha256(goal.encode()).hexdigest()
        if parsed is not None:
            request = {"operation": "task", "plan": parsed, "trigger": "chatgpt"}
        else:
            request = {"operation": "automate", "text": goal, "trigger": "chatgpt"}
    codex = request.get("plan", {}).get("kind") == "codex"
    plan = request.get("plan",{})
    fast = (plan.get("kind") == "media-run" and plan.get("action") == "blender-render"
            and json.loads(plan["text"]).get("engine") in ("eevee","webgpu"))
    shell = plan.get("kind") == "shell"
    if shell:
        request["operation"] = "remote-shell"
    if fast:
        request["operation"] = "fast-render"
    if codex:
        request["operation"] = "codex"
    job_id = hashlib.sha256(f"pc02-chat-v1:{request_id}".encode()).hexdigest()[:32]
    name = job_id + ".json"
    marker = INDEX / name
    with (INDEX / "submission.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            record = json.loads(agent.read_text(marker, INDEX_LIMIT))
        except FileNotFoundError:
            record = {"goal_sha256": digest, "created_at": time.time()}
            agent.save_json(marker, record)
        if record["goal_sha256"] != digest:
            raise ValueError("同一个请求 ID 已用于其他任务")
        if not record.get("delivered"):
            known = any((directory / name).is_file() for directory in (agent.PENDING, agent.RUNNING, agent.LOCAL_PENDING, agent.LOCAL_RUNNING, agent.QUICK_PENDING, agent.QUICK_RUNNING, agent.RECEIPTS))
            if not known:
                if shell and plan.get("quick"):
                    agent.enqueue(job_id, request, agent.QUICK_PENDING)
                elif codex or fast or shell:
                    agent.enqueue(job_id, request, agent.LOCAL_PENDING)
                else:
                    agent.enqueue(job_id, request)
            record["delivered"] = True
            agent.save_json(marker, record)
    return {"device": "PC-02", "job_id": job_id, **receipt_state(job_id)}


def tool(method, args):
    if not isinstance(args, dict):
        raise ValueError("参数须为 JSON 对象")
    if method == "pc02_computer":
        if not {"request_id", "action"} <= set(args) <= {"request_id", "action", "params", "timeout_s"}:
            raise ValueError("pc02_computer 需要 request_id、action，可选 params 与 timeout_s")
        task = {"kind": "computer", "action": args["action"]}
        if "params" in args:
            task["params"] = args["params"]
        if "timeout_s" in args:
            task["timeout_s"] = args["timeout_s"]
        return submit({"task": task, "request_id": args["request_id"]}, structured=True)
    if method == "pc02_cancel_job":
        if set(args) != {"job_id"}:
            raise ValueError("pc02_cancel_job 只接受 job_id")
        job_id = chat_id(args["job_id"])
        if not (INDEX / (job_id + ".json")).is_file():
            raise ValueError("未找到由当前入口提交的任务编号")
        return universal_engine.request_cancel(job_id, "远程智能体请求取消")
    if method == "pc02_control":
        if not {"action"} <= set(args) <= {"action", "reason"} or not isinstance(args["action"], str):
            raise ValueError("pc02_control 需要 action 与可选的 reason")
        action = args["action"]
        reason = args.get("reason", "")
        if not isinstance(reason, str) or len(reason) > 200:
            raise ValueError("reason 必须是不超过 200 字符的字符串")
        if action == "status":
            return {"ok": True, **universal_engine._control_state()}
        return {"ok": True, **universal_engine.set_control(action, reason)}
    if method == "upload_file":
        if not {"file", "request_id"} <= args.keys() <= UPLOAD["properties"].keys():
            raise ValueError("上传需要 ChatGPT 文件引用和 request_id")
        plan = {"kind": "upload-file", **{key: value for key, value in args.items() if key != "request_id"}}
        return submit({"task": plan, "request_id": args["request_id"]}, structured=True)
    if method == "submit_pc02_job":
        return submit(args)
    if method == "submit_pc02_task":
        return submit(args, structured=True)
    if method == "pc02_job_status" and set(args) == {"job_id"}:
        return receipt_state(args["job_id"])
    if method == "pc02_capabilities" and not args:
        import plistlib
        app = Path("/Applications/Blender.app/Contents")
        blender = {"installed": os.access(app / "MacOS/Blender", os.X_OK)}
        from blender_scene import EXAMPLE, SHAPES
        blender.update(shapes=SHAPES, example={"kind":"media-run","action":"blender-render",
                       "filename":"demo.mp4","text":json.dumps(EXAMPLE)},
                       usage="Use engine webgpu for fast previews, eevee for HD, cycles (default) for ray tracing. Explicit webgpu/eevee use separate worker. Read render_seconds and total_seconds. Submit scene JSON as text. Optional camera,target,samples. Per object location,end,scale,rotation,spin are XYZ triples (angles in degrees). Unique filename. MP4 + blend in outbox.")
        blender["existing_project"] = {
            "usage": "blender-render text JSON: existing self-contained 30fps .blend in outbox/ or codex-media/job-…/output/. Eevee Metal 1080x1920, inclusive 1–241 frames per job, baked rigid bodies only. No scripts, compositor or sequencer. New MP4 filename.",
            "example": {"engine":"eevee","project":"outbox/example.blend","frame_start":1,"frame_end":30}}
        if blender["installed"]:
            try:
                with (app / "Info.plist").open("rb") as file:
                    blender["version"] = plistlib.load(file).get("CFBundleShortVersionString")
            except (OSError, ValueError, plistlib.InvalidFileException):
                blender["version"] = None
        projects = project_profiles(RUNTIME)
        tasks = {k: {"required":r,"optional":o} for k,(r,o) in KINDS.items()}
        if DIRECT and agent.shell_enabled():
            tasks["shell"] = {"required":["command"],"optional":["cwd","timeout","quick"]}
        return {
            "local_time": time.strftime("%Y-%m-%d %H:%M:%S %z"), "blender": blender,
            "device": "PC-02", "runner": f"Independent Agent V{VERSION} task engine",
            "structured_submission": "Use submit_pc02_task if available, or pass serialized JSON to the existing submit_pc02_job.goal.",
            "tasks": tasks,
            "areas": AREAS, "max_workflow_steps": 8,
            "tunnel_recovery": {"status": "tunnel-status", "restart": "tunnel-restart",
                                "target": "Command Hub", "verification": "A recent OpenAI control-plane poll from the client"},
            **({"shell": {"enabled": True, "example": {"kind":"shell","command":"pwd && python3 -V","timeout":10,"quick":True},
                "usage":"Use submit_pc02_job.goal serialized JSON even if task enum is stale. Explicit user-authorized commands only. Noninteractive zsh as Mac user, unrestricted by workspace. Optional absolute cwd, default agent workspace. Timeout 1-3600s default 300. For independent checks set quick=true (separate serial queue, 1-30s default 30, concurrent with normal jobs). Poll job for stdout/stderr (64 KiB each), exit_code, timed_out. Avoid secrets.",
                "torch_python": str(RUNTIME / "media/toolchains/voice-3.12/bin/python") if (RUNTIME / "media/toolchains/voice-3.12/bin/python").is_file() else None}}
                if "shell" in tasks else {}),
            "codex": {"installed": os.access(agent.CODEX, os.X_OK),
                      "example": {"kind": "codex", "text": "只回复 PC02_OK"},
                      "usage": "Only when explicitly requested. Use submit_pc02_job.goal with serialized example JSON if the task enum is stale. Poll pc02_job_status for result.text.",
                      "mode": "Default read-only without shell. For explicitly requested media work use action media-workspace. Uses signed-in quota.",
                      "media_example": {"kind":"codex","action":"media-workspace","text":"使用 Shell 调用 Blender、node 和 ffmpeg，在当前目录创建工程并记录性能。"},
                      "media_limits": "New persistent workspace per job, workspace-write shell, network disabled, 900s. Use serialized JSON if enum is stale.",
                      "timeout_seconds": 180, "max_prompt_bytes": 12000},
            "javascript": {"kind": "javascript", "runtime": "macOS JavaScriptCore", "timeout_seconds": 5,
                           "max_source_bytes": MAX_JAVASCRIPT, "result": "Last script value as JSON, plus console logs",
                           "environment": "Standard JavaScript with console.log/warn/error. Host APIs are unavailable."},
            "universal_engine": {
                "version": universal_engine.ENGINE_VERSION,
                "tool": "pc02_computer",
                "submission": {"tool": "pc02_computer", "args": {"request_id": "唯一请求 ID", "action": "动作名", "params": {}, "timeout_s": 300}},
                "structured_fallback": {"kind": "computer", "action": "动作名", "params": {}, "timeout_s": 300},
                "actions": [
                    "system.info", "session.status", "permissions.status", "permissions.request", "permissions.open_settings",
                    "fs.list", "fs.stat", "fs.read", "fs.write", "fs.mkdir", "fs.copy", "fs.move", "fs.trash",
                    "fs.delete", "fs.empty_trash", "fs.search", "fs.du", "exec",
                    "apps.list", "app.launch", "app.activate", "app.quit", "windows.list", "window.info",
                    "window.move", "window.resize", "window.minimize", "window.restore", "window.maximize", "window.focus", "window.close",
                    "observe", "ui.find", "screenshot", "click", "drag", "scroll", "move", "type", "press", "paste",
                    "clipboard.get", "clipboard.set", "wait", "sequence", "control.status",
                    "control.takeover", "control.release", "control.estop", "control.reset_estop",
                ],
                "execution_priority": "软件官方 API/CLI → macOS 原生 API → Accessibility → Vision/OCR → 鼠标键盘事件；桌面后端为现有签名 Peekaboo。",
                "result_contract": "仅以 job status=succeeded 且 result.verified=true 判成功；每次动作返回真实后端反馈。sequence 在第 1 个失败步骤停止并报告 completed_steps、failed_step 与 error_code。",
                "policies": {
                    "one_request_id_one_task": "相同 request_id、相同内容返回同一任务；内容不同报冲突。",
                    "cancel": "pc02_cancel_job；步骤边界和原生命令轮询点协作取消，最终状态 cancelled。",
                    "control": "pc02_control 立即人工接管、释放、急停或复位；桌面输入同时受真实 HID 活动和共享输入锁保护。",
                    "confirmation": "fs.delete 和 fs.empty_trash 首次返回 confirmation_required（任务失败、未删除）；核对 targets 后 120 秒内用新 request_id 重试并附 params.confirm_token。",
                    "sensitive_paths": "TCC.db、钥匙串、SSH 私钥和浏览器秘密数据库禁止普通读取；系统/引擎/用户根目录禁止删除。",
                    "locked_gui": "图形会话锁定时桌面动作返回 gui_session_locked；文件与程序化命令仍可在后台运行。",
                },
                "tips": {
                    "observe": "observe 或 ui.find 返回 snapshot_id、紧凑元素表和截图路径；随后的 click(on+snapshot) 或 type(snapshot) 使用同一新鲜快照，避免过期坐标。",
                    "coordinates": "坐标是全局逻辑点（top-left）；先 windows.list/window.info 或 observe 核验目标和边界，前台输入会先检查人工接管。",
                    "files": "fs.read 默认最多 1 MiB 片段并返回 sha256；fs.write 用 text 或 data_base64，写入后自动复核 SHA-256。",
                    "ocr": "observe 传 ocr=true 时使用本机 Vision OCR；需要按文字查找时用 ui.find(query=...)。",
                    "sequence": {"params": {"steps": [{"action": "动作", "params": {}, "label": "说明", "expect": {"verified": True}}]}, "limits": "1 至 256 步；只支持单层，嵌套工作流用旧 workflow。"},
                    "screenshot_return": "pc02_computer(action=screenshot) 完成后用 pc02_get_artifact(job_id) 取回 PNG。",
                },
            },
            "media": {
                "kind": "media-run", "tools": MEDIA_TOOLS,
                "actions": {action: {"required": fields} for action, fields in MEDIA_BUILTINS.items()},
                "local_actions": sorted(recipes(RUNTIME)),
                "inputs": "mux reads an MP4 and a WAV named in inbox",
                "outputs": "voice writes a Mandarin Kokoro WAV; mux writes an MP4 to outbox",
                "description": "probe verifies Node/npm, hardware Chrome/Three.js WebGPU, Kokoro Mandarin and FFmpeg.",
            },
            **({"mp4_return": {"tool": "return_mp4", "area": "outbox", "max_bytes": mp4_return.LIMIT,
                                "legacy": "For MCP binary clients, submit_pc02_job goal JSON kind return-mp4 + filename, optional sha256. Returns embedded resource synchronously. Repeat with revision, sha256 and offset for remaining chunks and verify full SHA-256.",
                                "usage": "Pass filename and optional receipt sha256. Click the ChatGPT widget to verify and upload. Require fileId for upload confirmation."}} if DIRECT else {}),
            "file_transfer": {
                "tool": "upload_file", "kind": "upload-file", "area": "inbox",
                "max_bytes": MAX_UPLOAD, "max_inline_bytes": MAX_INLINE,
                "sources": ["ChatGPT file reference", "OpenAI CDN HTTPS URL", "Base64"],
                "legacy": "If upload_file is unavailable, submit a JSON upload-file task with a URL or small Base64 payload whose JSON fits the connector goal limit.",
                "receipt": "Poll pc02_job_status for original file byte count and SHA-256.",
            },
            "media_projects": {
                "projects": sorted(projects),
                "background_projects": sorted(
                    name for name, profile in projects.items()
                    if (profile.get("renderer") or {}).get("background_action")
                ),
                "register": {"kind": "register-project", "input": "New project ID, inbox ZIP filename and sha256. Root files only: video.mp4, audio.wav, subtitles.srt or subtitles.vtt, project.json with duration_s (seconds). No scripts."},
                "job": {"kind": "media-job", "input": "Registered project ID. Import, dispatch FFmpeg or local WebGPU renderer, check and publish. Poll background jobs like render-project."},
                "verify": {"kind": "verify-result", "input": "project and result_id. Full decode, short side >=720, fps >=23.5, black/freeze, duration, captions, AV timestamps, SHA-256."},
                "import": {"kind": "import-project", "input": "Registered ZIP in workspace/inbox with pinned SHA-256"},
                "render": {"kind": "render-project", "input": "Use the exact imported project ID",
                           "background": "Starts or reports the registered background job. Repeat the task with "
                                         "a new request_id after completion to receive an exportable result_id."},
                "export": {"kind": "export-result", "input": "Project ID and result_id from a successful render",
                           "outputs": "MP4, SRT or WebVTT, and performance.json in workspace/outbox; returns local paths and hashes"},
            },
            "file_cleanup": {
                "engine": "SmartCleaner V1.1",
                "scan": "cleanup-scan reports disk space, eligible Downloads installers, and a snapshot of eligible cache and temporary directories.",
                "quarantine": "After the user chooses a candidate, submit cleanup-quarantine with its exact candidate name and SHA-256 from the scan. The file is moved to recoverable quarantine.",
                "maintenance": "For a user-requested safe cleanup, run cleanup-scan, then submit cleanup-maintenance with the returned maintenance.snapshot. The agent rechecks the allowlisted directories and moves eligible ones to recoverable quarantine.",
                "restore": "Submit cleanup-restore with a quarantine_id from the scan or quarantine receipt. An existing destination is never overwritten.",
                "permanent_delete": False,
            },
            "software_installation": {
                "kind": "install-software", "file_types": INSTALL_SUFFIXES,
                "sources": {"inbox": ["filename"], "https": ["filename", "url"], "homebrew": ["package"]},
                "homebrew_available": homebrew() is not None,
                "default_scope": "user",
                "system_pkg_requires_macos_admin_authorization": True,
                "description": "Submit a local inbox filename, an official HTTPS download URL and installer filename, or a Homebrew package name. Use structured JSON when the source is known. A .zip or .dmg can contain an .app or .pkg. Optional fields include item within the archive, sha256 for the installer file, and scope user/system. Homebrew uses cask=true for casks.",
            },
            "admin_maintenance": {
                "kind": "system-settings", "helper_installed": helper_installed(),
                "actions": {action: {"required": fields} for action, fields in SYSTEM_ACTIONS.items()},
                "proxy_protocols": ["http", "https"], "power_timers": POWER_TIMERS,
                "description": "Use network-services for the exact service names. Read and set DNS, unauthenticated HTTP/HTTPS proxy addresses, proxy enable/disable, and sleep timers in minutes. Write receipts read back actual settings. Approval for system-level .pkg installation is separate.",
            },
            "examples": [{"kind": "calculator", "left": 12, "operator": "+", "right": 34},
                         {"kind": "tunnel-restart"}, {"kind": "javascript", "code": "[12, 34].reduce((a, b) => a + b)"},
                         {"kind": "media-run", "action": "probe"}, {"kind": "cleanup-scan"},
                         {"kind": "read-text", "filename": "result.txt", "area": "outbox"},
                         {"kind": "install-software", "filename": "Example.dmg"},
                         {"kind": "system-settings", "action": "power-get"},
                         {"kind": "workflow", "steps": [{"kind": "metal"}, {"kind": "desktop"}]}],
            "operations": ["工作区列出、读取、新建和复制文件", "计算器和 TextEdit",
                           "Swift 编译", "Metal 验证", "H.264 样片", "桌面诊断与受支持的桌面流程",
                           "顺序工作流", "可恢复文件清理", "软件安装", "管理员维护（DNS、代理、睡眠设置）",
                           "Command Hub 隧道状态和重启", "执行独立 JavaScript", "媒体制作工具和硬件 WebGPU", "导入、渲染和导出本机已授权媒体工程"],
            "records": "仅允许查询由当前连接器提交的任务",
        }
    raise ValueError("未知工具或参数不完整")


def artifact_result(arguments):
    """返回已完成任务中的 PNG 截图内容；只允许读取引擎自己的产物目录。"""
    if not isinstance(arguments, dict) or not {"job_id"} <= set(arguments) <= {"job_id", "index"}:
        raise ValueError("pc02_get_artifact 需要 job_id 与可选 index")
    job_id = chat_id(arguments["job_id"])
    index = arguments.get("index", 0)
    if type(index) is not int or not 0 <= index <= 255:
        raise ValueError("index 须为 0 至 255 的整数")
    receipt = agent.RECEIPTS / (job_id + ".json")
    if not receipt.is_file():
        raise ValueError("任务尚未完成或编号不存在")
    data = json.loads(agent.read_text(receipt, agent.MAX_REQUEST))
    if data.get("status") != "succeeded":
        raise ValueError("任务未成功，不能读取其截图")
    candidates = []

    def collect(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key in ("artifact_path", "screenshot_path") and isinstance(item, str) and item.lower().endswith(".png"):
                    if item not in candidates:
                        candidates.append(item)
                else:
                    collect(item)
        elif isinstance(value, list):
            for item in value:
                collect(item)

    collect(data.get("result"))
    if index >= len(candidates):
        raise ValueError("该任务没有对应序号的 PNG 截图产物")
    candidate = Path(candidates[index]).resolve()
    engine_root = (RUNTIME / "engine-artifacts" / job_id).resolve()
    standby_root = (RUNTIME.parent / "Independent Agent Standby/bridge/artifacts/screenshots").resolve()
    if not (str(candidate).startswith(str(engine_root) + "/") or str(candidate).startswith(str(standby_root) + "/")):
        raise ValueError("拒绝读取任务产物目录之外的路径")
    if not candidate.is_file() or candidate.is_symlink():
        raise ValueError("截图文件不存在或不是普通文件")
    raw = candidate.read_bytes()
    if not raw.startswith(b"\x89PNG\r\n\x1a\n") or len(raw) > 16 * 1024 * 1024:
        raise ValueError("截图不是有效 PNG 或超过 16 MiB")
    import base64
    metadata = {"job_id": job_id, "index": index, "path": str(candidate), "bytes": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(), "mime_type": "image/png"}
    return {"content": [
        {"type": "image", "data": base64.b64encode(raw).decode("ascii"), "mimeType": "image/png"},
        {"type": "text", "text": json.dumps(metadata, ensure_ascii=False)},
    ]}


def respond(message):
    if not isinstance(message, dict) or "id" not in message:
        return None
    request_id = message["id"]
    method = message.get("method")
    params = message.get("params") or {}
    response = {"jsonrpc": "2.0", "id": request_id}
    if method == "initialize":
        requested = params.get("protocolVersion")
        protocol = requested if requested in {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"} else "2025-06-18"
        result = {"protocolVersion": protocol, "capabilities": {"tools": {}},
                  "serverInfo": {"name": "pc02-independent-agent", "version": VERSION}}
        if DIRECT:
            result["capabilities"]["resources"] = {}
    elif DIRECT and method == "resources/list":
        result = {"resources": [mp4_return.RESOURCE]}
    elif DIRECT and method == "resources/templates/list":
        result = {"resourceTemplates": []}
    elif DIRECT and method == "resources/read":
        if params.get("uri") not in (mp4_return.URI, "ui://pc02/mp4-v1.html"):
            return {**response, "error": {"code": -32002, "message": "Unknown resource"}}
        result = {"contents": [{**mp4_return.resource(), "uri": params["uri"]}]}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        try:
            if DIRECT and params.get("name") == "submit_pc02_job":
                binary = mp4_return.compatibility(agent.WORKSPACE, params.get("arguments"))
                if binary is not None:
                    return {**response, "result": binary}
            if DIRECT and params.get("name") in ("return_mp4", "read_mp4_chunk"):
                result = mp4_return.read(agent.WORKSPACE, params["name"], params.get("arguments"))
            elif params.get("name") == "pc02_get_artifact":
                result = artifact_result(params.get("arguments", {}))
            else:
                result = {"content": [{"type": "text", "text": json.dumps(
                    tool(params.get("name"), params.get("arguments", {})), ensure_ascii=False)}]}
        except (ValueError, TypeError, KeyError, OSError, universal_engine.EngineError) as error:
            result = {"isError": True, "content": [{"type": "text", "text": str(error)}]}
    else:
        return {**response, "error": {"code": -32601, "message": "Method not found"}}
    return {**response, "result": result}


def main():
    os.umask(0o077)
    INDEX.mkdir(mode=0o700, exist_ok=True)
    stream = sys.stdin.buffer
    while line := stream.readline(INPUT_LIMIT + 1):
        try:
            if len(line) > INPUT_LIMIT:
                while line and not line.endswith(b"\n"):
                    line = stream.readline(INPUT_LIMIT + 1)
                raise ValueError("Request too large")
            response = respond(json.loads(line))
        except (ValueError, AttributeError, TypeError):
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}
        if response is not None:
            print(json.dumps(response, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
