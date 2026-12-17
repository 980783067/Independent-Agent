#!/usr/bin/python3
"""Local job queue for the signed Independent Agent app."""
import argparse
import fcntl
import hashlib
import json
import operator
import os
import re
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path

from file_transfer import transfer_file
from pc02_stage_recovery import begin_job, stage_directory
from pc02_data_routing import temp_root as data_temp_root, record_job as data_record_job
from media_projects import project_task
from media_runtime import media_command, media_task, recipes
from software_install import install_software
from system_settings import system_settings
from task_plans import AREAS, MAX_TEXT, MEDIA_BUILTINS, PROJECT_KINDS, filename, load_direct, validate
from tunnel_recovery import command_hub
import universal_engine

ROOT = Path.home() / "Library/Application Support/Independent Agent V1"
APP = Path.home() / "Applications/Independent Agent.app/Contents/MacOS/IndependentAgent"
CLEANER_NODE = "/Applications/ChatGPT.app/Contents/Resources/node"
PENDING = ROOT / "pending"
RUNNING = ROOT / "running"
QUICK_PENDING = ROOT / "quick-pending"
QUICK_RUNNING = ROOT / "quick-running"
LOCAL_PENDING = ROOT / "local-pending"
LOCAL_RUNNING = ROOT / "local-running"
RECEIPTS = ROOT / "receipts"
WORKSPACE = ROOT / "workspace"
INBOX = WORKSPACE / "inbox"
OUTBOX = WORKSPACE / "outbox"
SCHEDULE = ROOT / "textedit-schedule.json"
DAILY_INPUT = "daily.txt"
DEFAULT_TIME = "09:00"
OPERATIONS = ("write-text", "read-text", "swift-compile", "metal", "render-sample", "desktop", "textedit", "desktop-flow", "automate", "task")
MAX_REQUEST = MAX_TEXT * 7
LOCAL_OUTPUT_LIMIT = 64 * 1024
LOCAL_TIMEOUT = 300
MAX_LOCAL_TIMEOUT = 3600


def replace_file(path, data):
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def save_json(path, payload):
    replace_file(path, (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode())


def file_path(name):
    return WORKSPACE / filename(name)


def workspace_area(area):
    if area not in AREAS:
        raise ValueError("未知工作区目录")
    folder = {"workspace": WORKSPACE, "inbox": INBOX, "outbox": OUTBOX}[area]
    if WORKSPACE.is_symlink() or folder.is_symlink() or not folder.is_dir():
        raise ValueError("工作区及收件箱、结果目录须为实际目录")
    return folder


def publish_file(source, destination):
    try:
        os.link(source, destination, follow_symlinks=False)
    except FileExistsError as error:
        raise ValueError(f"目标文件已存在：{destination.name}") from error


def create_file(destination, data):
    fd, staged = tempfile.mkstemp(dir=destination.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        publish_file(staged, destination)
    finally:
        Path(staged).unlink(missing_ok=True)


def read_bytes(path, limit=MAX_TEXT):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise ValueError("只允许工作区中的普通文件")
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError(f"文件超出 {limit} 字节")
        return data


def read_text(path, limit=MAX_TEXT):
    return read_bytes(path, limit).decode("utf-8")


def run(args, cwd, timeout=90, *, input_data=None):
    with tempfile.TemporaryFile() as output:
        result = subprocess.run(
            args, cwd=cwd, timeout=timeout, stdin=subprocess.DEVNULL if input_data is None else None,
            input=input_data,
            stdout=output, stderr=subprocess.STDOUT,
            env={"PATH": "/usr/bin:/bin", "HOME": str(Path.home()), "TMPDIR": str(data_temp_root())},
        )
        output.seek(0)
        message = output.read(12_000).decode("utf-8", errors="replace").strip()
        if result.returncode:
            raise RuntimeError(message or f"退出码 {result.returncode}")
        return message


class LocalCommandError(RuntimeError):
    def __init__(self, message, result):
        super().__init__(message)
        self.result = result


def run_local_command(request, *, environment=None):
    args, cwd, timeout = request["argv"], request["cwd"], request["timeout"]
    if (not isinstance(args, list) or not args or not args[0]
            or any(not isinstance(arg, str) or "\0" in arg for arg in args)
            or not isinstance(cwd, str) or not Path(cwd).is_absolute()
            or type(timeout) is not int or not 1 <= timeout <= MAX_LOCAL_TIMEOUT):
        raise ValueError("本机命令的程序、目录或超时参数无效")

    if environment is None:
        environment = os.environ.copy()
        environment["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        environment["HOME"] = str(Path.home())
        environment.setdefault("TMPDIR", str(data_temp_root()))
    deadline = time.monotonic() + timeout
    output = {name: bytearray() for name in ("stdout", "stderr")}
    truncated = dict.fromkeys(output, False)
    timed_out = False
    with selectors.DefaultSelector() as selector, subprocess.Popen(
        args, cwd=cwd, env=environment, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
    ) as process:
        try:
            for name in output:
                selector.register(getattr(process, name), selectors.EVENT_READ, name)
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(args, timeout)
                for key, _ in selector.select(remaining):
                    name = key.data
                    chunk = os.read(key.fd, 8192)
                    if chunk:
                        available = LOCAL_OUTPUT_LIMIT - len(output[name])
                        output[name].extend(chunk[:available])
                        truncated[name] |= len(chunk) > available
                    else:
                        selector.unregister(key.fileobj)
            process.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            if process.returncode is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()

    result = {name: data.decode("utf-8", errors="replace") for name, data in output.items()}
    result.update(exit_code=process.returncode, timed_out=timed_out, truncated=truncated, cwd=cwd)
    if timed_out:
        raise LocalCommandError(f"本机命令超过 {timeout} 秒，已终止命令进程组", result)
    if process.returncode:
        raise LocalCommandError(f"本机命令退出码 {process.returncode}", result)
    return result


def shell_enabled():
    return (ROOT / "remote-shell.enabled").is_file()


def shell_request(plan):
    if not shell_enabled():
        raise ValueError("远程终端未启用")
    if plan.get("kind") != "shell" or set(plan) - {"kind", "command", "cwd", "timeout", "quick"}:
        raise ValueError("shell 仅接受 command、cwd、timeout 和 quick")
    command = plan.get("command")
    cwd = plan.get("cwd", str(WORKSPACE))
    quick = plan.get("quick", False)
    if type(quick) is not bool:
        raise ValueError("quick 须为布尔值")
    timeout = plan.get("timeout", 30 if quick else LOCAL_TIMEOUT)
    if quick and (type(timeout) is not int or not 1 <= timeout <= 30):
        raise ValueError("快速任务限时 1 至 30 秒")
    if (not isinstance(command, str) or not command.strip() or "\0" in command
            or len(command.encode()) > 32768):
        raise ValueError("command 须为 1 至 32768 字节的命令")
    if (not isinstance(cwd, str) or "\0" in cwd or not Path(cwd).is_absolute()
            or len(cwd.encode()) > 1024):
        raise ValueError("cwd 须为绝对路径")
    if type(timeout) is not int or not 1 <= timeout <= MAX_LOCAL_TIMEOUT:
        raise ValueError("timeout 须为 1 至 3600 秒的整数")
    return dict(argv=["/bin/zsh", "-f", "-c", command], cwd=cwd, timeout=timeout)


def local_command_receipt(request, job_id, trigger):
    receipt = {"id": job_id, "trigger": trigger}
    try:
        try:
            receipt.update(status="succeeded", result=run_native_command(request))
        except universal_engine.EngineError as error:
            # 原生服务异常时保留旧的同用户命令回退路径；系统权限仍由 macOS 约束。
            if error.code == "native_service_unavailable":
                receipt.update(status="succeeded", result=run_local_command(request))
            else:
                raise
    except LocalCommandError as error:
        receipt.update(status="failed", error=str(error), result=error.result)
    except (OSError, ValueError) as error:
        receipt.update(status="failed", error=str(error))
    except KeyboardInterrupt:
        receipt.update(status="interrupted")
    receipt["finished_at"] = time.time()
    return receipt


def run_native_command(request):
    """在 Worker.app 的 TCC 身份下执行命令，并保持原有 shell 回执字段。"""
    timeout = request["timeout"]
    raw = universal_engine.native_call("shell.run", {
        "argv": request["argv"], "cwd": request["cwd"],
        "timeout_ms": timeout * 1000, "max_output": LOCAL_OUTPUT_LIMIT,
    }, timeout=timeout + 7)
    result = {
        "stdout": raw.get("stdout", ""),
        "stderr": raw.get("stderr", ""),
        "exit_code": raw.get("exit_code", 0),
        "timed_out": bool(raw.get("timed_out")),
        "truncated": {
            "stdout": bool(raw.get("stdout_truncated")),
            "stderr": bool(raw.get("stderr_truncated")),
        },
        "cwd": request["cwd"],
    }
    if result["timed_out"]:
        raise LocalCommandError(f"本机命令超过 {timeout} 秒，已终止命令进程组", result)
    if result["exit_code"] != 0:
        raise LocalCommandError(f"本机命令退出码 {result['exit_code']}", result)
    return result


def textedit_input(name):
    path = INBOX / file_path(name).name
    if path.suffix.lower() != ".txt":
        raise ValueError("TextEdit 工作流接受 .txt 文件")
    if INBOX.is_symlink() or OUTBOX.is_symlink():
        raise ValueError("TextEdit 的收件箱和结果目录须为实际目录")
    return path


def run_textedit(request):
    source = textedit_input(request["filename"])
    original = read_bytes(source)
    source_digest = hashlib.sha256(original).hexdigest()
    if request.get("source_sha256", source_digest) != source_digest:
        raise ValueError("输入文件在入队后发生变化，请提交当前版本")
    body = original.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    job_id = request["id"]
    if request.get("trigger") == "schedule":
        name = f"daily.{request['local_date']}.txt"
    else:
        name = f"{source.stem[:65]}.{job_id}.txt"
    return {"source": f"inbox/{source.name}", **publish_textedit(body, name)}


def publish_textedit(body, name):
    destination = OUTBOX / file_path(name).name
    if OUTBOX.is_symlink() or destination.suffix.lower() != ".txt":
        raise ValueError("TextEdit 结果须为 outbox 中的 .txt 文件")
    expected = ("已由 Independent Agent 处理\n\n" + body).encode("utf-8")
    # The signed native executor accepts TextEdit scratch copies only under V1/tmp.
    native_tmp = ROOT / "tmp"
    native_tmp.mkdir(mode=0o700, exist_ok=True)
    with stage_directory(prefix="textedit-", dir=native_tmp) as staging:
        stage = Path(staging)
        document = stage / "document.txt"
        document.write_bytes(body.encode("utf-8"))
        (stage / "expected.txt").write_bytes(expected)
        result = run([str(APP), "textedit", staging], WORKSPACE, 45)
        saved = read_bytes(document, MAX_TEXT + 128)
        if saved != expected:
            raise RuntimeError("TextEdit 已保存的文件未通过独立回读验证")
        publish_file(document, destination)
        document.unlink()
    return {
        "output_file": f"outbox/{name}",
        "bytes": len(saved),
        "sha256": hashlib.sha256(saved).hexdigest(),
        "application": "com.apple.TextEdit",
        "verification": result,
    }


def native_desktop_flow(flow):
    with stage_directory(prefix="desktop-flow-", dir=data_temp_root()) as staging:
        plan = Path(staging) / "workflow.json"
        save_json(plan, flow)
        return json.loads(run([str(APP), "desktop-flow", str(plan)], WORKSPACE, 60))


def calculator_display(value):
    if isinstance(value, str):
        return "".join(char for char in value if not char.isspace() and char != ",").replace("−", "-")
    return None


def run_desktop_flow(flow):
    # The native desktop app can omit a readback during a repaint. Verify each
    # checkpoint in its own segment so later actions cannot run on a missing value.
    steps = flow["steps"]
    if not any(step.get("action") == "verify" for step in steps):
        return native_desktop_flow(flow)
    segments = []
    start = 0
    for index, step in enumerate(steps):
        if step.get("action") == "verify":
            segments.append(steps[start:index + 1])
            start = index + 1
    if start < len(steps):
        segments.append(steps[start:])
    combined = {"completed": []}
    for segment in segments:
        executed = native_desktop_flow({**flow, "steps": segment})
        combined["application"] = executed["application"]
        combined["window"] = executed["window"]
        combined["completed"].extend(executed["completed"])
        if segment[-1]["action"] != "verify":
            continue
        expected = calculator_display(segment[-1]["expected"])
        readback = executed.get("result")
        for _ in range(5):
            if calculator_display(readback) == expected:
                break
            time.sleep(0.15)
            observed = native_desktop_flow({**flow, "steps": segment[-1:]})
            readback = observed.get("result")
        if calculator_display(readback) != expected:
            raise RuntimeError("计算器回执缺少实际读回值，或读回值与预期不一致")
        combined["result"] = readback
    return combined


def plan_goal(goal):
    if not isinstance(goal, str) or not goal.strip() or len(goal.encode("utf-8")) > 1500:
        raise ValueError("请输入长度不超过 1500 字节的任务文字")
    hermes = Path.home() / ".hermes"
    interpreters = sorted(hermes.glob("tools/python-*/bin/python3"), reverse=True)
    source = hermes / "hermes-agent"
    if not interpreters or not (source / "hermes_cli").is_dir():
        raise RuntimeError("没有找到已配置的 Hermes 运行环境")
    boot = (
        "import os,runpy,sys; sys.path.insert(0,sys.argv.pop(1)); "
        "import hermes_bootstrap; planner=sys.argv.pop(1); "
        "sys.path.insert(0,os.path.dirname(planner)); sys.argv[0]=planner; runpy.run_path(planner,run_name='__main__')"
    )
    with stage_directory(prefix="goal-", dir=data_temp_root()) as staging:
        note = Path(staging) / "goal.txt"
        output = Path(staging) / "plan.json"
        note.write_text(goal, encoding="utf-8")
        run([str(interpreters[0]), "-I", "-c", boot, str(source), str(ROOT / "planner.py"), str(note), str(output)],
            WORKSPACE, 60)
        return validate(json.loads(read_text(output, 65_536)), allow_unsupported=True)


def explicit_plan(goal):
    # Keep local recognition for simple requests that can be mapped without inference.
    if re.search(r"不要|不必|别执行|仅解释|模拟|取消|if\b|unless\b|do not|don't|hypothetic", goal, re.I):
        return None
    filenames = list(dict.fromkeys(re.findall(r"(?<![A-Za-z0-9_.-])([A-Za-z0-9][A-Za-z0-9_.-]{0,110}\.txt)\b", goal, re.I)))
    expressions = re.findall(
        r"(?<![0-9])(-?[0-9]{1,6})\s*(\*|×|x|/|÷|\+|−|-|times|divided by|plus|minus)\s*(-?[0-9]{1,6})(?![0-9])",
        goal,
        re.I,
    )
    if len(expressions) == 1 and re.search(r"calculator|计算器", goal, re.I):
        left, symbol, right = expressions[0]
        symbols = {"×": "*", "x": "*", "times": "*", "÷": "/", "divided by": "/", "−": "-",
                   "minus": "-", "plus": "+"}
        task = {"kind": "calculator", "left": int(left), "operator": symbols.get(symbol.lower(), symbol), "right": int(right)}
        if re.search(r"textedit|文本编辑", goal, re.I) and re.search(r"save|write|保存|另存|写入", goal, re.I):
            if len(filenames) > 1:
                return None
            task["kind"] = "calculator_to_textedit"
            if filenames:
                task["output"] = filenames[0]
        return task
    if (not expressions and len(filenames) == 1 and re.search(r"textedit|文本编辑", goal, re.I)
            and re.search(r"处理|process", goal, re.I)):
        return {"kind": "textedit", "filename": filenames[0]}
    return None


def automate(request):
    goal = request["text"]
    if not isinstance(goal, str) or not goal.strip() or len(goal.encode("utf-8")) > 1500:
        raise ValueError("请输入长度不超过 1500 字节的任务文字")
    if goal.lstrip().startswith(("{", "[")):
        request["planner"] = "direct"
        return execute_plan(load_direct(goal), request)
    plan = explicit_plan(goal)
    if plan is None:
        request["planner"] = "hermes"
        plan = plan_goal(goal)
    else:
        request["planner"] = "local_rule"
    if plan["kind"] == "unsupported":
        raise ValueError("任务超出当前独立代理支持的操作")
    return execute_plan(validate(plan), request)


def calculate(plan, request):
    output_name = None
    if plan["kind"] == "calculator_to_textedit":
        output_name = file_path(plan.get("output", f"calculator.{request['id']}.txt")).name
        if Path(output_name).suffix.lower() != ".txt":
            raise ValueError("计算结果名称须以 .txt 结尾")
    left, right, symbol = plan["left"], plan["right"], plan["operator"]
    operations = {
        "+": ("Add", operator.add), "-": ("Subtract", operator.sub),
        "*": ("Multiply", operator.mul), "/": ("Divide", operator.floordiv),
    }
    button, operation = operations[symbol]
    digits = ("Zero", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine")
    press = ["AllClear"]
    for number, following in ((left, button), (right, "Equals")):
        press.extend(digits[int(digit)] for digit in str(abs(number)))
        if number < 0:
            press.append("Negate")
        press.append(following)
    steps = [
        *({"action": "press", "identifier": key} for key in press),
        {"action": "verify", "expected": str(operation(left, right))},
    ]
    flow = {"application": "com.apple.calculator", "steps": steps}
    try:
        calculated = run_desktop_flow(flow)
    except RuntimeError as error:
        if "第 1 步未找到唯一的计算器控件 AllClear" not in str(error):
            raise
        # Some Calculator layouts omit All Clear when the display is already zero.
        # This retry verifies zero before sending any key to the app.
        calculated = run_desktop_flow({
            **flow, "steps": [{"action": "verify", "expected": "0"}, *steps[1:]],
        })
    if output_name is None:
        return calculated
    equation = f"{left} {symbol} {right} = {calculated['result']}\n"
    return {"calculator": calculated, "textedit": publish_textedit(equation, output_name)}


class WorkflowError(ValueError):
    def __init__(self, step, completed, error):
        super().__init__(f"工作流第 {step} 步失败：{error}")
        self.completed = completed


def execute_plan(plan, request):
    kind = plan["kind"]
    if kind == "computer":
        return universal_engine.run(plan, job_id=request.get("id"))
    if kind in ("calculator", "calculator_to_textedit"):
        return calculate(plan, request)
    if kind == "desktop-flow":
        return run_desktop_flow(plan["flow"])
    if kind == "install-software":
        return install_software(plan, workspace_area("inbox"), data_temp_root(), run)
    if kind == "system-settings":
        return system_settings(plan, data_temp_root(), run)
    if kind in ("tunnel-status", "tunnel-restart"):
        return command_hub(ROOT, restart=kind == "tunnel-restart")
    if kind == "upload-file":
        return transfer_file(ROOT, plan, workspace_area("inbox"), publish_file)
    if kind in PROJECT_KINDS:
        try:
            return project_task(
                ROOT, plan, workspace_area,
                lambda tool, args, **options: media_command(ROOT, run_local_command, tool, args, **options),
                launch=lambda action: submit_media_recipe({"kind": "media-run", "action": action}),
            )
        except LocalCommandError as error:
            raise media_command_error(kind, error) from error
    if kind == "media-run":
        if plan["action"] in MEDIA_BUILTINS:
            return execute_media(plan)
        return submit_media_recipe(plan)
    if kind == "codex":
        raise ValueError("请通过 Independent Agent 显式提交 Codex 任务")
    if kind == "javascript":
        try:
            output = run([str(ROOT / "javascript-runner")], ROOT, 5, input_data=plan["code"].encode("utf-8"))
        except subprocess.TimeoutExpired as error:
            raise RuntimeError("JavaScript 超过 5 秒，已结束执行") from error
        return json.loads(output)
    if kind in ("cleanup-scan", "cleanup-quarantine", "cleanup-restore", "cleanup-maintenance"):
        return json.loads(run(
            [CLEANER_NODE, str(ROOT / "file_cleanup.mjs"), json.dumps(plan, ensure_ascii=False)],
            ROOT, 180,
        ))
    if kind == "workflow":
        completed = []
        for index, step in enumerate(plan["steps"], 1):
            try:
                sub_request = {**request, "id": f"{request['id']}-{index}"}
                result = execute_plan(step, sub_request)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                raise WorkflowError(index, completed, error) from error
            completed.append({"kind": step["kind"], "result": result})
        return {"steps": completed}
    if kind in ("metal", "desktop"):
        return execute({"operation": kind})
    if kind in ("swift-compile", "render-sample"):
        workspace_area("workspace")
        return execute({"operation": kind, "filename": plan["filename"], "create_only": True})
    if kind == "textedit":
        return run_textedit({**request, "filename": plan["filename"]})
    return execute_file_plan(plan)


def execute_file_plan(plan):
    kind = plan["kind"]
    area = plan.get("area", "workspace")
    directory = workspace_area(area)
    if kind == "list-files":
        files = []
        omitted = False
        for path in sorted(directory.iterdir(), key=lambda item: item.name):
            metadata = path.lstat()
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                continue
            if len(files) == 100:
                omitted = True
                break
            files.append({"file": path.name, "bytes": metadata.st_size})
        return {"area": area, "files": files, "truncated": omitted}

    file = directory / plan["filename"]
    if kind == "write-text":
        data = plan["text"].encode("utf-8")
        create_file(file, data)
        return {"area": area, "file": file.name, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    if kind == "read-text":
        data = read_bytes(file)
        data.decode("utf-8")
        return {"area": area, "file": file.name, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                "text": data[:8192].decode("utf-8", errors="ignore"), "truncated": len(data) > 8192}
    if kind == "copy-file":
        target_area = plan.get("destination_area", "workspace")
        destination = workspace_area(target_area) / plan["destination"]
        data = read_bytes(file, 64 * 1024 * 1024)
        create_file(destination, data)
        return {"source_area": area, "source": file.name, "area": target_area, "file": destination.name,
                "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    raise ValueError("未知工作区文件操作")


def enqueue(job_id, request, pending=PENDING):
    staged = ROOT / "tmp" / (job_id + ".json")
    save_json(staged, request)
    os.replace(staged, pending / staged.name)


def schedule_time():
    try:
        value = json.loads(read_text(SCHEDULE, 1024))["at"]
    except FileNotFoundError:
        return DEFAULT_TIME
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
        raise ValueError("定时时间须为 24 小时制 HH:MM")
    return value


def schedule_workflows():
    if INBOX.is_symlink() or OUTBOX.is_symlink():
        raise ValueError("TextEdit 的收件箱和结果目录须为实际目录")
    now = datetime.now()
    for source in sorted(INBOX.iterdir()):
        try:
            textedit_input(source.name)
            metadata = source.lstat()
        except (OSError, ValueError):
            continue
        if not stat.S_ISREG(metadata.st_mode) or time.time() - metadata.st_mtime < 1:
            continue
        daily = source.name == DAILY_INPUT
        date = now.date().isoformat()
        if daily and now.strftime("%H:%M") < schedule_time():
            continue
        try:
            fingerprint = hashlib.sha256(read_bytes(source)).hexdigest()
        except (OSError, ValueError):
            fingerprint = f"{metadata.st_size}:{metadata.st_mtime_ns}"
        key = f"daily:{date}" if daily else f"inbox:{source.name}:{fingerprint}"
        job_id = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
        entry = job_id + ".json"
        if any((folder / entry).exists() for folder in (RECEIPTS, RUNNING, PENDING)):
            continue
        enqueue(job_id, {
            "operation": "textedit",
            "filename": source.name,
            "trigger": "schedule" if daily else "file",
            "local_date": date,
            "source_sha256": fingerprint,
        })


def execute(request):
    operation = request["operation"]
    if operation not in OPERATIONS:
        raise ValueError("不支持的操作")
    if operation == "automate":
        return automate(request)
    if operation == "task":
        request["planner"] = "direct"
        return execute_plan(validate(request["plan"]), request)
    if operation == "desktop-flow":
        return run_desktop_flow(json.loads(read_text(file_path(request["filename"]), 24_000)))
    if operation == "textedit":
        return run_textedit(request)
    if operation == "write-text":
        path = file_path(request["filename"])
        data = request["text"].encode("utf-8")
        if len(data) > MAX_TEXT:
            raise ValueError("文本超出 256 KiB")
        replace_file(path, data)
        return {"file": path.name, "bytes": len(data)}
    if operation == "read-text":
        path = file_path(request["filename"])
        return {"file": path.name, "text": read_text(path)}
    if operation in ("metal", "desktop"):
        return {"output": run([str(APP), operation], WORKSPACE, 30)}
    with stage_directory(dir=data_temp_root()) as staging:
        stage = Path(staging)
        if operation == "swift-compile":
            path = file_path(request["filename"])
            if path.suffix.lower() != ".swift":
                raise ValueError("源文件扩展名须为 .swift")
            source = stage / "main.swift"
            source.write_text(read_text(path), encoding="utf-8")
            artifact = stage / "program"
            output = run(["/usr/bin/swiftc", "-target", "arm64-apple-macos14.0",
                          "-module-cache-path", str(stage / "module-cache"),
                          "-o", str(artifact), str(source)], stage)
            destination = path.with_suffix(".bin")
        else:
            destination = file_path(request["filename"])
            if destination.suffix.lower() != ".mp4":
                raise ValueError("视频扩展名须为 .mp4")
            artifact = stage / "video.mp4"
            output = run([str(APP), "render", str(artifact)], stage, 45)
        size = artifact.stat().st_size
        if request.get("create_only"):
            publish_file(artifact, destination)
        else:
            os.replace(artifact, destination)
        return {"file": destination.name, "bytes": size, "output": output}


def media_command_error(action, error):
    diagnostic = error.result["stderr"].strip().splitlines()
    detail = diagnostic[-1][-500:] if diagnostic else ""
    message = f"{action}：{error}"
    if detail:
        message += f"（{detail}）"
    return RuntimeError(message)


def execute_media(plan):
    try:
        return media_task(ROOT, plan, run_local_command, workspace_area, publish_file)
    except LocalCommandError as error:
        raise media_command_error(plan["action"], error) from error


def submit_media_recipe(plan):
    action = plan["action"]
    recipe = recipes(ROOT).get(action)
    if not isinstance(recipe, dict):
        raise ValueError(f"PC-02 未登记媒体操作：{action}")
    timeout = recipe.get("timeout", 300)
    if type(timeout) is not int or not 1 <= timeout <= 1800:
        raise ValueError("本机媒体操作的时限无效")
    job_id = uuid.uuid4().hex
    start_by = time.time() + 30
    enqueue(job_id, {"operation": "media-recipe", "plan": plan, "start_by": start_by}, LOCAL_PENDING)
    receipt = RECEIPTS / f"{job_id}.json"
    deadline = time.monotonic() + timeout + 60
    while time.monotonic() < deadline:
        try:
            result = json.loads(read_text(receipt, MAX_REQUEST))
        except FileNotFoundError:
            time.sleep(0.2)
            continue
        if result["status"] != "succeeded":
            raise RuntimeError(result.get("error", "签名 Worker 中的媒体操作已中断"))
        return result["result"]
    raise RuntimeError(f"签名 Worker 未及时返回媒体操作回执：{job_id}")


CODEX = Path.home() / ".local/bin/codex"


def stage_final_mp4(cwd):
    """Export only the current job's designated final file, without granting sandbox writes."""
    from contextlib import ExitStack
    from mp4_return import LIMIT
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    with ExitStack() as stack:
        def directory(path, parent=None):
            fd = os.open(path, flags, dir_fd=parent)
            stack.callback(os.close, fd)
            return fd

        workspace = directory(ROOT / "workspace")
        base = directory("codex-media", workspace)
        job = directory(Path(cwd).name, base)
        try:
            output = directory("output", job)
            fd = os.open("final.mp4", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=output)
        except FileNotFoundError:
            return {}
        src = stack.enter_context(os.fdopen(fd, "rb"))
        before = os.fstat(fd)
        if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                or not 16 <= before.st_size <= LIMIT or src.read(8)[4:] != b"ftyp"):
            raise ValueError("成片必须为不超过 256 MiB 的普通 MP4")
        src.seek(0)
        dest = directory("outbox", workspace)
        name = filename(Path(cwd).name + "-final.mp4", ".mp4")
        tmp = "." + uuid.uuid4().hex
        handle = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dest)
        try:
            digest = hashlib.sha256()
            with os.fdopen(handle, "wb") as stream:
                remaining = before.st_size
                while remaining:
                    data = src.read(min(remaining, 1024**2))
                    if not data:
                        raise ValueError("复制期间成片被截断")
                    digest.update(data)
                    stream.write(data)
                    remaining -= len(data)
            after = os.fstat(fd)
            if after.st_ctime_ns != before.st_ctime_ns or after.st_size != before.st_size:
                raise ValueError("复制期间成片发生变化")
            os.link(tmp, name, src_dir_fd=dest, dst_dir_fd=dest)
        finally:
            os.unlink(tmp, dir_fd=dest)
        return {"return_mp4": {"filename": name, "sha256": digest.hexdigest()},
                "mp4_bytes": before.st_size}


def run_codex(plan):
    prompt = validate(plan)["text"]
    media = plan.get("action") == "media-workspace"
    timeout = 900 if media else 180
    with stage_directory(dir=data_temp_root()) as folder:
        output = Path(folder) / "answer.txt"
        cwd = folder
        path = "/usr/bin:/bin:/usr/sbin:/sbin"
        if media:
            base = ROOT / "workspace" / "codex-media"
            base.mkdir(mode=0o700, exist_ok=True)
            if base.resolve() != base:
                raise ValueError("媒体工作目录不可为符号链接")
            cwd = tempfile.mkdtemp(prefix="job-", dir=base)
            tools = ROOT / "media/toolchains"
            path = os.pathsep.join([str(tools / "node/bin"),str(tools),
                                    "/Applications/Blender.app/Contents/MacOS",path])
            prompt = ("仅在当前独立工程目录工作。可以使用 Shell 调用 Blender、node、ffmpeg。"
                      "禁止联网、访问凭据和其他工程，禁止修改系统配置。输出使用相对路径。需要回传的最终视频请保存到 output/final.mp4，任务结束后代理自动复制到 outbox。\n" + prompt)
        cmd = [str(CODEX), "exec", "--ignore-user-config", "--ignore-rules",
               "--ephemeral", "--skip-git-repo-check", "--sandbox", "workspace-write" if media else "read-only",
               "-c", 'approval_policy="never"', "-c", 'web_search="disabled"',
               "--disable", "apps", "--enable" if media else "--disable", "shell_tool", "--disable", "multi_agent",
               "--disable", "in_app_browser", "--output-last-message", str(output), "-"]
        env = {"HOME": str(Path.home()), "PATH": path, "LANG": "en_US.UTF-8", "TMPDIR": folder}
        if media:
            cmd[2:2] = ["-c","sandbox_workspace_write.network_access=false",
                        "-c","sandbox_workspace_write.exclude_slash_tmp=true",
                        "-c","sandbox_workspace_write.exclude_tmpdir_env_var=true",
                        "-c",'shell_environment_policy.inherit="all"']
            env["TMPDIR"] = cwd
        with subprocess.Popen(cmd, cwd=cwd, env=env, start_new_session=True,
                              stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE) as proc:
            try:
                _, errors = proc.communicate(prompt.encode(), timeout=timeout)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
                raise RuntimeError(f"Codex 运行超过 {timeout} 秒") from None
            if proc.returncode or not output.is_file():
                reason = "请检查本机登录" if b"401" in errors else "请检查网络和用量"
                raise RuntimeError(f"Codex 运行失败 ({proc.returncode})，{reason}")
        answer = read_text(output, 1048576).strip()
        if not answer:
            raise RuntimeError("Codex 未返回文本")
        delivery = {}
        if media:
            try:
                delivery = stage_final_mp4(cwd)
            except (OSError, ValueError) as exc:
                delivery = {"mp4_export_error": str(exc)}
        return {"engine": "codex exec", **delivery, **({"workspace": str(cwd),
                "files": sorted(p.name for p in Path(cwd).iterdir() if not p.is_symlink() and p.is_file())[:40]}
                if media else {}), "text": answer[:12000], "truncated": len(answer) > 12000}


def pending_jobs(directory):
    jobs = []
    for path in directory.glob("*.json"):
        if re.fullmatch(r"[0-9a-f]{32}", path.stem):
            try:
                jobs.append((path.stat().st_mtime_ns, path))
            except FileNotFoundError:
                continue
    return [path for _, path in sorted(jobs)]


def process_queue(pending_directory, running_directory, *, local=False):
    # launchd starts a single worker for this label. A prior interrupted job
    # receives a terminal receipt so a write is never replayed automatically.
    for job in running_directory.glob("*.json"):
        receipt = RECEIPTS / job.name
        if not receipt.exists():
            save_json(receipt, {"id": job.stem, "status": "interrupted", "finished_at": time.time()})
        job.unlink()
    if not local:
        try:
            schedule_workflows()
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"TextEdit 定时扫描失败：{error}", file=sys.stderr)
    for pending in pending_jobs(pending_directory):
        job = running_directory / pending.name
        try:
            pending.rename(job)
        except FileNotFoundError:
            continue
        receipt = {}
        request = {}
        begin_job(job.stem)
        try:
            if (ROOT / "cancel" / (job.stem + ".flag")).exists():
                raise universal_engine.TaskCancelled()
            request = json.loads(read_text(job, MAX_REQUEST))
            if pending_directory == QUICK_PENDING and (
                    request.get("operation") != "remote-shell" or request["plan"].get("quick") is not True):
                raise ValueError("快速队列仅接受显式 quick Shell")
            if request.get("operation") == "local-exec":
                # The original queue may still contain a job created before this upgrade.
                receipt = local_command_receipt(request, job.stem, "local-cli")
            elif local and request.get("operation") == "remote-shell":
                receipt = local_command_receipt(shell_request(request["plan"]), job.stem, "chatgpt-shell")
            elif local and request.get("operation") == "fast-render":
                plan = validate(request["plan"])
                if plan["kind"] != "media-run" or plan["action"] != "blender-render" or json.loads(plan["text"]).get("engine") not in ("eevee","webgpu"):
                    raise ValueError("快速渲染仅接受 Eevee 或 WebGPU")
                receipt.update(trigger="chatgpt-render",status="succeeded",result=execute_media(plan))
            elif local and request.get("operation") == "codex" and request["plan"]["kind"] == "codex":
                receipt.update(trigger="chatgpt-codex", status="succeeded", result=run_codex(request["plan"]))
            elif local:
                if request.get("operation") != "media-recipe":
                    raise ValueError("不支持的本机 Worker 任务")
                plan = validate(request["plan"])
                if plan["kind"] != "media-run" or plan["action"] in MEDIA_BUILTINS:
                    raise ValueError("签名 Worker 只接受本机已登记的媒体操作")
                if time.time() > request["start_by"]:
                    raise ValueError("媒体操作在签名 Worker 开始前已超过排队时限")
                receipt.update(trigger="media-recipe", status="succeeded", result=execute_media(plan))
            else:
                if request.get("operation") in ("textedit", "desktop-flow", "automate", "task"):
                    receipt["trigger"] = request.get("trigger", "manual")
                request["id"] = job.stem
                receipt.update(status="succeeded", result=execute(request))
        except Exception as error:
            receipt.update(status=getattr(error, "status", "failed"), error=str(error))
            error_code = getattr(error, "code", None)
            if error_code:
                receipt["error_code"] = error_code
            details = getattr(error, "details", None)
            if details is not None:
                receipt["error_details"] = universal_engine._json_safe(details, limit=12000)
            if isinstance(error, WorkflowError):
                receipt["completed_steps"] = error.completed
        if isinstance(request, dict) and request.get("planner"):
            receipt["planner"] = request["planner"]
        receipt.update(id=job.stem, finished_at=time.time())
        progress = universal_engine.progress_snapshot(job.stem)
        if progress is not None:
            receipt["progress"] = progress
        save_json(RECEIPTS / job.name, receipt)
        data_record_job(job.stem, request, receipt)
        try:
            (ROOT / "cancel" / (job.stem + ".flag")).unlink()
        except FileNotFoundError:
            pass
        job.unlink()


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("worker")
    commands.add_parser("local-worker")
    commands.add_parser("quick-worker")
    commands.add_parser("workspace")
    schedule = commands.add_parser("schedule")
    schedule.add_argument("--at")
    submit = commands.add_parser("submit")
    submit.add_argument("operation", choices=OPERATIONS)
    submit.add_argument("--file", dest="filename")
    submit.add_argument("--text")
    submit.add_argument("--wait", action="store_true")
    local = commands.add_parser("exec", help="以当前 macOS 用户权限运行本机命令")
    local.add_argument("--cwd", type=Path, help="工作目录，默认当前目录")
    local.add_argument("--timeout", type=int, default=LOCAL_TIMEOUT, help="运行超时，单位秒")
    local_mode = local.add_mutually_exclusive_group()
    local_mode.add_argument("--wait", action="store_true", help="入队并等待回执")
    local_mode.add_argument("--foreground", action="store_true", help="从当前会话运行并等待回执")
    local.add_argument("argv", nargs=argparse.REMAINDER, help="-- 程序 [参数 …]")
    status = commands.add_parser("status")
    status.add_argument("id")
    args = parser.parse_args()
    if args.command in ("worker", "local-worker", "quick-worker"):
        local_queue = args.command != "worker"
        pending_directory, running_directory = (LOCAL_PENDING, LOCAL_RUNNING) if local_queue else (PENDING, RUNNING)
        if args.command == "quick-worker":
            pending_directory, running_directory = QUICK_PENDING, QUICK_RUNNING
        with (ROOT / f"{args.command}.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 0
            process_queue(pending_directory, running_directory, local=local_queue)
        return 0
    if args.command == "workspace":
        print(WORKSPACE)
        return 0
    if args.command == "schedule":
        if args.at:
            if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", args.at):
                parser.error("--at 需要 24 小时制 HH:MM")
            save_json(SCHEDULE, {"at": args.at})
        print(schedule_time())
        return 0
    wait_seconds = 0
    if args.command == "exec":
        argv = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
        if not argv or not argv[0]:
            local.error("请用 -- 指定程序与参数")
        if not 1 <= args.timeout <= MAX_LOCAL_TIMEOUT:
            local.error(f"--timeout 需要 1 至 {MAX_LOCAL_TIMEOUT} 秒")
        cwd = (args.cwd or Path.cwd()).expanduser().resolve(strict=True)
        if not cwd.is_dir():
            local.error("--cwd 需要一个实际目录")
        job_id = uuid.uuid4().hex
        payload = {"operation": "local-exec", "argv": argv, "cwd": str(cwd), "timeout": args.timeout}
        if args.foreground:
            receipt = local_command_receipt(payload, job_id, "local-foreground")
            save_json(RECEIPTS / (job_id + ".json"), receipt)
            print(json.dumps(receipt, indent=2, ensure_ascii=False))
            return {"succeeded": 0, "failed": 1, "interrupted": 130}[receipt["status"]]
        enqueue(job_id, payload, LOCAL_PENDING)
        if not args.wait:
            print(job_id)
            return 0
        wait_seconds = args.timeout + 30
    elif args.command == "submit":
        job_id = uuid.uuid4().hex
        payload = {"operation": args.operation}
        if args.operation in ("write-text", "read-text", "swift-compile", "render-sample", "desktop-flow"):
            payload["filename"] = file_path(args.filename).name
        if args.operation == "textedit":
            payload["filename"] = textedit_input(args.filename).name
            payload["trigger"] = "manual"
        if args.operation == "task":
            if args.text is None:
                parser.error("task 需要 --text JSON")
            payload["plan"] = load_direct(args.text)
        if args.operation in ("write-text", "automate"):
            if args.text is None:
                parser.error(f"{args.operation} 需要 --text")
            payload["text"] = args.text
        enqueue(job_id, payload)
        if not args.wait:
            print(job_id)
            return 0
        wait_seconds = 100
    else:
        job_id = args.id
        if not re.fullmatch(r"[0-9a-f]{32}", job_id):
            parser.error("任务 ID 须为 32 位十六进制")
    receipt = RECEIPTS / (job_id + ".json")
    deadline = time.monotonic() + wait_seconds
    while not receipt.exists() and time.monotonic() < deadline:
        time.sleep(0.2)
    if receipt.exists():
        data = json.loads(receipt.read_text(encoding="utf-8"))
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0 if data["status"] == "succeeded" else 1
    queued = any((directory / receipt.name).exists() for directory in (PENDING, RUNNING, LOCAL_PENDING, LOCAL_RUNNING, QUICK_PENDING, QUICK_RUNNING))
    print(json.dumps({"id": job_id, "status": "pending" if queued else "unknown"}))
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError) as error:
        sys.exit(str(error))
