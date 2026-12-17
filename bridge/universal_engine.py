#!/usr/bin/python3
"""Independent Agent 通用电脑执行引擎。

本模块是 V1 任务队列的统一执行层：受保护文件与命令交给独立签名的原生
Worker 服务，桌面界面优先使用现有 Peekaboo 原生 AX/Vision/输入后端。
每个动作都返回真实后端反馈与可核验的结果；不会用固定应用脚本代替通用能力。
"""
from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import hmac
import json
import os
import platform
import re
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

ENGINE_VERSION = "1.3.2"
ROOT = Path(os.environ.get("PC02_ENGINE_ROOT", str(Path(__file__).resolve().parent))).resolve()
RUN = ROOT / "run"
WORKSPACE = ROOT / "workspace"
INBOX = WORKSPACE / "inbox"
OUTBOX = WORKSPACE / "outbox"
ARTIFACTS = ROOT / "engine-artifacts"
PROGRESS = ROOT / "progress"
CANCEL = ROOT / "cancel"
CONFIRM = ROOT / "confirmations"
STANDBY = ROOT.parent / "Independent Agent Standby"
STANDBY_BRIDGE = STANDBY / "bridge"
PEEKABOO = (WORKSPACE / "visual-tools-1215/peek-staging/peekaboo-macos-arm64/peekaboo")
DESKTOP_LOCK = Path.home() / ".local/state/desktop-control/input.lock"
NATIVE_SERVICE = "local.pc02.independent-agent.engine"
MAX_NATIVE_REQUEST = 16 * 1024 * 1024
DEFAULT_TIMEOUT_S = 300
MAX_TIMEOUT_S = 3600
MAX_SEQUENCE_STEPS = 256
USER_IDLE_THRESHOLD = 0.75
AGENT_INPUT_GRACE = 2.5

DESKTOP_INPUT_ACTIONS = frozenset({
    "click", "drag", "scroll", "move", "type", "press", "paste", "clipboard.set",
    "app.launch", "app.activate", "app.quit",
    "window.move", "window.resize", "window.minimize", "window.restore",
    "window.maximize", "window.focus", "window.close",
})
DESKTOP_READ_ACTIONS = frozenset({
    "observe", "ui.find", "screenshot", "apps.list", "windows.list", "window.info",
    "clipboard.get", "permissions.status", "session.status",
})
PERMISSION_SETTINGS = {
    "full_disk_access": "Privacy_AllFiles",
    "accessibility": "Privacy_Accessibility",
    "screen_capture": "Privacy_ScreenCapture",
    "input_monitoring": "Privacy_ListenEvent",
    "automation": "Privacy_Automation",
}
SENSITIVE_EXACT = frozenset({
    "tcc.db", "master.passwd", "shadow", "cookies", "login data", "web data",
    "key4.db", "logins.json", "cookies.sqlite",
})
SENSITIVE_DIRS = (
    "/library/application support/com.apple.tcc",
    str(Path.home() / "Library/Keychains").lower(),
    "/library/keychains",
)


def iso_now(epoch: Optional[float] = None) -> str:
    value = datetime.fromtimestamp(epoch if epoch is not None else time.time(), timezone.utc).astimezone()
    return value.isoformat(timespec="milliseconds")


def round_ms(seconds: float) -> float:
    return round(seconds * 1000.0, 3)


class EngineError(RuntimeError):
    """带稳定错误码与可选结构化细节的引擎错误。"""

    def __init__(self, code: str, message: str, *, details: Any = None, status: str = "failed"):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details
        self.status = status


class TaskCancelled(EngineError):
    def __init__(self, message: str = "任务已按用户请求取消"):
        super().__init__("task_cancelled", message, status="cancelled")


class TaskTimeout(EngineError):
    def __init__(self, message: str = "任务超过总时限，已停止继续执行"):
        super().__init__("task_timeout", message, status="failed")


def _json_safe(value: Any, *, limit: Optional[int] = None) -> Any:
    """移除不可序列化对象，并按需限制字符串长度用于回执摘要。"""
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        if isinstance(value, str) and limit is not None and len(value) > limit:
            return value[:limit] + f"…（共 {len(value)} 字符）"
        return value
    if isinstance(value, dict):
        return {
            str(key): _json_safe(item, limit=limit)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_json_safe(item, limit=limit) for item in value]
    return str(value)


def atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    temporary = path.with_name(path.name + "." + secrets.token_hex(5) + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(_json_safe(value), stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, ValueError):
        return default


def audit_event(event: str, **fields: Any) -> None:
    record = {"at": iso_now(), "event": event, "pid": os.getpid()}
    for key, value in fields.items():
        if value is not None:
            record[key] = value
    path = ROOT / "logs/universal-engine.jsonl"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(descriptor, (json.dumps(_json_safe(record, limit=1000), ensure_ascii=False, sort_keys=True) + "\n").encode())
        finally:
            os.close(descriptor)
    except OSError:
        pass


def progress_path(job_id: str) -> Path:
    return PROGRESS / (job_id + ".json")


def write_progress(job_id: str, **updates: Any) -> None:
    value = read_json(progress_path(job_id), {})
    if not isinstance(value, dict):
        value = {}
    value.update(updates)
    value["job_id"] = job_id
    value["updated_at"] = iso_now()
    try:
        atomic_json(progress_path(job_id), value)
    except OSError:
        pass


def progress_snapshot(job_id: str) -> Optional[Dict[str, Any]]:
    if not re.fullmatch(r"[0-9a-f]{32}", job_id or ""):
        return None
    value = read_json(progress_path(job_id), None)
    return value if isinstance(value, dict) else None


def cancel_file(job_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", job_id or ""):
        raise EngineError("invalid_job_id", "取消文件需要 32 位小写十六进制任务编号")
    return CANCEL / (job_id + ".flag")


def request_cancel(job_id: str, reason: str = "用户请求取消任务") -> Dict[str, Any]:
    path = cancel_file(job_id)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload = {"job_id": job_id, "requested_at": iso_now(), "reason": reason[:300]}
    atomic_json(path, payload)
    audit_event("task.cancel_requested", job_id=job_id)
    return {"ok": True, "job_id": job_id, "cancel_requested": True, **payload}


def _safe_job_id(value: Any) -> str:
    if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value):
        return value
    return secrets.token_hex(16)


def _native_socket() -> Path:
    return Path(os.environ.get("PC02_NATIVE_SOCKET", str(RUN / "native-engine.sock")))


def _native_token_path() -> Path:
    return Path(os.environ.get("PC02_NATIVE_TOKEN_FILE", str(RUN / "native-engine.token")))


def _kickstart_native() -> None:
    if os.environ.get("PC02_NATIVE_SOCKET"):
        return
    domain = f"gui/{os.getuid()}"
    result = subprocess.run(
        ["/bin/launchctl", "kickstart", "-k", f"{domain}/{NATIVE_SERVICE}"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
    )
    if result.returncode == 0:
        return
    plist = Path.home() / "Library/LaunchAgents" / f"{NATIVE_SERVICE}.plist"
    if plist.is_file():
        try:
            subprocess.run(
                ["/bin/launchctl", "bootstrap", domain, str(plist)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            pass


# 任务级连接复用；不在响应丢失后自动重放可能有副作用的操作。
_native_local = threading.local()

def _native_close():
    conn = getattr(_native_local, "conn", None)
    _native_local.conn = None
    _native_local.token = None
    if conn is not None:
        conn.close()

def native_call(method, params=None, *, timeout=30.0):
    reuse = getattr(_native_local, "active", False)
    try:
        conn = getattr(_native_local, "conn", None)
        if conn is None:
            for attempt in range(2):
                conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    token = _native_token_path().read_text(encoding="utf-8").strip()
                    conn.settimeout(timeout)
                    conn.connect(str(_native_socket()))
                    _native_local.conn, _native_local.token = conn, token
                    break
                except (FileNotFoundError, ConnectionRefusedError) as error:
                    conn.close()
                    if attempt == 0 and not os.environ.get("PC02_NATIVE_SOCKET"):
                        _kickstart_native()
                        time.sleep(0.35)
                    else:
                        raise EngineError("native_service_unavailable", str(error)) from error
                except OSError:
                    conn.close()
                    raise
        conn.settimeout(timeout)
        rid = secrets.token_hex(8)
        payload = (json.dumps({"id":rid,"token":_native_local.token,"method":method,"params":params or {}},ensure_ascii=False,separators=(",",":"))+"\n").encode()
        if len(payload)>MAX_NATIVE_REQUEST:
            raise EngineError("request_too_large","原生请求超限")
        conn.sendall(payload)
        data = bytearray()
        while True:
            chunk = conn.recv(1024*1024)
            if not chunk:
                raise ConnectionError("响应前连接关闭；不自动重放")
            data.extend(chunk)
            if len(data)>64*1024*1024:
                raise EngineError("response_too_large","原生响应超限")
            if b"\n" in chunk: break
        response = json.loads(bytes(data).split(b"\n",1)[0])
        if not isinstance(response,dict) or response.get("id")!=rid:
            raise EngineError("native_protocol_error","响应编号不匹配")
        if not response.get("ok"):
            err=response.get("error") or {}
            raise EngineError(str(err.get("code") or "native_error"),str(err.get("message") or "原生操作失败"))
        result=response.get("result")
        if not isinstance(result,dict):
            raise EngineError("native_protocol_error","无效响应结构")
        return result
    except socket.timeout as error:
        _native_close()
        raise EngineError("native_timeout",f"原生调用 {method} 超时；不自动重放") from error
    except (OSError,ValueError) as error:
        _native_close()
        raise EngineError("native_service_unavailable",f"{error}；不自动重放") from error
    except EngineError:
        _native_close()
        raise
    finally:
        if not reuse: _native_close()


def peekaboo_json(arguments: List[str], *, timeout: float = 30.0, allow_unverified: bool = False) -> Dict[str, Any]:
    if getattr(_native_local,"native_only",False):
        raise EngineError("native_only_unsupported","仅原生模式拒绝调用 Peekaboo")
    if not PEEKABOO.is_file() or not os.access(PEEKABOO, os.X_OK):
        raise EngineError("desktop_backend_unavailable", "现有 Peekaboo 原生桌面助手不可用")
    command = [str(PEEKABOO)] + arguments + ["--json"]
    try:
        completed = subprocess.run(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout, cwd=str(ROOT),
        )
    except subprocess.TimeoutExpired as error:
        raise EngineError("desktop_backend_timeout", f"桌面操作 {arguments[:2]} 超时") from error
    stdout = completed.stdout.decode("utf-8", errors="replace").strip()
    stderr = completed.stderr.decode("utf-8", errors="replace").strip()
    parsed: Any = None
    if stdout:
        try:
            parsed = json.loads(stdout)
        except ValueError:
            for line in reversed(stdout.splitlines()):
                try:
                    parsed = json.loads(line)
                    break
                except ValueError:
                    continue
    if not isinstance(parsed, dict):
        detail = (stderr or stdout or f"退出码 {completed.returncode}")[-1000:]
        raise EngineError("desktop_backend_failed", f"桌面后端未返回 JSON：{detail}")
    if not parsed.get("success"):
        error = parsed.get("error") or {}
        outcome = parsed.get("outcome") or {}
        dispatched = bool(
            (isinstance(error, dict) and error.get("mutation_dispatched"))
            or (isinstance(outcome, dict) and outcome.get("mutation_dispatched"))
        )
        if allow_unverified and dispatched:
            parsed["_dispatched_unverified"] = True
            return parsed
        message = error.get("message") if isinstance(error, dict) else str(error)
        code = error.get("code") if isinstance(error, dict) else None
        raise EngineError(
            "desktop_backend_failed",
            f"桌面后端失败（{code or 'unknown'}）：{message or '无详细信息'}",
            details={"backend_error": error, "returncode": completed.returncode},
        )
    return parsed


def _brief_backend(raw: Dict[str, Any]) -> Dict[str, Any]:
    result: Dict[str, Any] = {"success": bool(raw.get("success")), "effect": raw.get("effect")}
    if raw.get("_dispatched_unverified"):
        result["dispatched_unverified"] = True
    for key in ("error", "message", "target_receipt", "target_identity"):
        if raw.get(key) is not None:
            result[key] = raw[key]
    outcome = raw.get("outcome")
    if isinstance(outcome, dict):
        keep = ("route", "effect", "state", "dispatch_state", "delivery_mode", "delivery_mechanism",
                "evidence", "escalation", "retry_safe", "requires_fresh_observation", "dispatch_safe")
        result["outcome"] = {key: outcome[key] for key in keep if key in outcome}
    data = raw.get("data")
    if isinstance(data, dict):
        summary: Dict[str, Any] = {}
        for key in ("executionTime", "literalCharactersTyped", "totalCharacters", "specialKeyPresses",
                    "typedText", "targetWindowID", "targetPID", "windowID", "window_id",
                    "application", "bundle_id", "action", "direction", "bounds", "text", "uti",
                    "size", "count", "apps", "windows"):
            if key in data and (key == "bounds" or not isinstance(data[key], (dict, list))):
                summary[key] = data[key]
        if summary:
            result["data"] = _json_safe(summary, limit=2000)
    return _json_safe(result, limit=4000)


class JobContext:
    def __init__(self, job_id: str, timeout_s: int, action: str):
        self.job_id = _safe_job_id(job_id)
        self.started = time.monotonic()
        self.deadline = self.started + timeout_s
        self.action = action
        self.sequence = 0
        self.artifact_dir = ARTIFACTS / self.job_id
        self.lease_held = False
        self.step_results: List[Dict[str, Any]] = []
        self.window_cache = {}

    def next_name(self, prefix: str) -> str:
        self.sequence += 1
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", prefix)[:40] or "artifact"
        return f"{self.sequence:03d}-{safe}"

    def artifact_path(self, prefix: str, suffix: str = ".png") -> Path:
        self.artifact_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.artifact_dir, 0o700)
        return self.artifact_dir / (self.next_name(prefix) + suffix)

    def remaining_seconds(self) -> float:
        return self.deadline - time.monotonic()


def _check_limits(ctx: JobContext, *, check_cancel_only: bool = False) -> None:
    if cancel_file(ctx.job_id).exists():
        raise TaskCancelled()
    if not check_cancel_only and ctx.remaining_seconds() <= 0:
        raise TaskTimeout()


def _remaining_ms(ctx: JobContext, requested: Optional[int] = None, *, default: int = 60000) -> int:
    remaining = int(max(0.0, ctx.remaining_seconds()) * 1000)
    if remaining <= 0:
        raise TaskTimeout()
    value = requested if isinstance(requested, int) and requested > 0 else default
    return max(50, min(value, remaining, 3_600_000))


def _control_state() -> Dict[str, Any]:
    engine = read_json(RUN / "control.json", {})
    standby = read_json(STANDBY_BRIDGE / "control.json", {})
    engine = engine if isinstance(engine, dict) else {}
    standby = standby if isinstance(standby, dict) else {}
    manual = bool(engine.get("manual_takeover")) or bool(standby.get("manual_takeover"))
    emergency = bool(engine.get("emergency_stop")) or bool(standby.get("emergency_stop"))
    reasons = []
    if engine.get("reason"):
        reasons.append("engine:" + str(engine["reason"]))
    if standby.get("reason"):
        reasons.append("standby:" + str(standby["reason"]))
    return {
        "manual_takeover": manual,
        "emergency_stop": emergency,
        "accepting_input": not manual and not emergency,
        "reason": " | ".join(reasons)[:500],
        "engine_control": engine,
        "standby_control": standby,
    }


def set_control(action: str, reason: str = "") -> Dict[str, Any]:
    state = read_json(RUN / "control.json", {})
    state = state if isinstance(state, dict) else {}
    state.setdefault("manual_takeover", False)
    state.setdefault("emergency_stop", False)
    if action == "takeover":
        state["manual_takeover"] = True
    elif action == "release":
        state["manual_takeover"] = False
    elif action == "estop":
        state["emergency_stop"] = True
    elif action == "reset_estop":
        state["emergency_stop"] = False
    elif action in ("status", "get"):
        return _control_state()
    else:
        raise EngineError("invalid_parameter", f"未知控制动作：{action}")
    state["reason"] = str(reason)[:300]
    state["updated_at"] = iso_now()
    atomic_json(RUN / "control.json", state)
    audit_event("control." + action, reason=state["reason"],
                manual_takeover=state["manual_takeover"], emergency_stop=state["emergency_stop"])
    return _control_state()


@contextlib.contextmanager
def desktop_input_lock(timeout_s: float = 1.5):
    DESKTOP_LOCK.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(DESKTOP_LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    deadline = time.monotonic() + timeout_s
    try:
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise EngineError("desktop_input_busy", "共享鼠标键盘正由其他执行器占用，未抢占输入")
                time.sleep(0.05)
        yield
    finally:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def _mark_agent_input() -> None:
    atomic_json(RUN / "last-agent-input.json", {"epoch": time.time(), "at": iso_now(), "job_id": None})


def _last_agent_input_epoch() -> float:
    value = read_json(RUN / "last-agent-input.json", {})
    try:
        return float(value.get("epoch", 0.0))
    except (AttributeError, TypeError, ValueError):
        return 0.0


def _session_status() -> Dict[str, Any]:
    return native_call("session.status", timeout=5)


def _require_gui(ctx: JobContext) -> Dict[str, Any]:
    session = _session_status()
    if not session.get("gui_session_available", False):
        raise EngineError(
            "gui_session_locked", "当前图形会话已锁屏或不可用；未绕过锁屏进行桌面操作",
            details=session,
        )
    return session


def _input_gate(ctx: JobContext) -> Dict[str, Any]:
    """桌面输入前检查会话语义、人工接管、急停及近期真实 HID 活动。"""
    session = _require_gui(ctx)
    control = _control_state()
    if control["emergency_stop"]:
        raise EngineError("emergency_stop", "急停已启用，拒绝桌面输入", details=control)
    if control["manual_takeover"]:
        raise EngineError("manual_takeover", "用户已接管输入，拒绝抢占鼠标键盘", details=control)
    idle = session.get("hid_idle_seconds")
    last = _last_agent_input_epoch()
    if isinstance(idle, (int, float)) and time.time() - last > AGENT_INPUT_GRACE and idle < USER_IDLE_THRESHOLD:
        raise EngineError(
            "user_input_active",
            f"检测到用户刚操作鼠标或键盘（HID 空闲 {idle:.3f}s），暂不抢占控制权",
            details={"hid_idle_seconds": idle, "threshold_seconds": USER_IDLE_THRESHOLD},
        )
    _mark_agent_input()
    return session


def _known_sensitive(path: str) -> bool:
    lowered = path.rstrip("/").lower()
    base = os.path.basename(lowered)
    if base in SENSITIVE_EXACT:
        return True
    if any(lowered == directory or lowered.startswith(directory + "/") for directory in SENSITIVE_DIRS):
        return True
    if "/.ssh/" in lowered:
        if base.startswith("id_") and not base.endswith(".pub"):
            return True
        if base in ("authorized_keys", "known_hosts", "config"):
            return False
    if "/library/keychains/" in lowered or base.endswith(".keychain-db"):
        return True
    if base.endswith(".keychain"):
        return True
    return False


def _normalize_path(raw: Any, *, must_exist: bool = False) -> str:
    if not isinstance(raw, str) or not raw or "\0" in raw:
        raise EngineError("invalid_path", "路径必须是非空字符串且不能包含 NUL")
    expanded = os.path.expanduser(raw)
    if not os.path.isabs(expanded):
        raise EngineError("invalid_path", "路径必须是绝对路径或 ~ 开头的用户路径")
    resolved = os.path.realpath(expanded)
    if must_exist and not os.path.lexists(resolved):
        raise EngineError("not_found", f"路径不存在：{resolved}")
    return resolved


def _check_read_path(raw: Any, *, must_exist: bool = False) -> str:
    path = _normalize_path(raw, must_exist=must_exist)
    for candidate in {path, os.path.expanduser(str(raw))}:
        if _known_sensitive(os.path.realpath(candidate)):
            raise EngineError("sensitive_path_blocked", "该路径属于凭据、TCC 数据库、密钥或浏览器秘密存储，普通任务不返回其内容")
    return path


def _allowed_write_roots() -> List[str]:
    home = os.path.realpath(str(Path.home()))
    return [home, "/Applications", "/Users/Shared", "/private/tmp", "/Volumes"]


def _check_write_path(raw: Any, *, must_exist: bool = False) -> str:
    path = _check_read_path(raw, must_exist=must_exist)
    roots = _allowed_write_roots()
    if not any(path == root or path.startswith(root.rstrip("/") + "/") for root in roots):
        raise EngineError("path_outside_write_scope", f"写入、移动或删除被限制在用户可写数据区域内：{path}")
    return path


def _ensure_protected_targets_intact(paths: Iterable[str]) -> None:
    protected = {
        os.path.realpath(str(Path.home())),
        os.path.realpath(str(ROOT)),
        "/Applications", "/System", "/Library", "/Users", "/",
    }
    for path in paths:
        if path in protected:
            raise EngineError("protected_path_blocked", f"拒绝将系统、引擎或用户根目录作为删除目标：{path}")


def _fingerprint_confirmation(action: str, params: Dict[str, Any], targets: List[str]) -> str:
    clean = {key: value for key, value in params.items() if key != "confirm_token"}
    raw = json.dumps({"action": action, "params": clean, "targets": targets}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _require_confirmation(action: str, params: Dict[str, Any], targets: List[str]) -> Dict[str, Any]:
    fingerprint = _fingerprint_confirmation(action, params, targets)
    supplied = params.get("confirm_token")
    if isinstance(supplied, str) and re.fullmatch(r"[a-f0-9]{32}", supplied):
        path = CONFIRM / (supplied + ".json")
        record = read_json(path)
        if isinstance(record, dict):
            expires = float(record.get("expires_epoch", 0))
            if record.get("used"):
                raise EngineError("confirmation_used", "该二次确认令牌已使用，不能重放")
            if record.get("fingerprint") != fingerprint:
                raise EngineError("confirmation_mismatch", "二次确认令牌与本次操作目标不一致")
            if expires < time.time():
                raise EngineError("confirmation_expired", "二次确认令牌已过期，请重新发起并核验目标")
            return {"token": supplied, "path": path, "record": record}
    token = secrets.token_hex(16)
    expires = time.time() + 120
    record = {
        "action": action, "fingerprint": fingerprint, "targets": targets,
        "created_at": iso_now(), "expires_at": iso_now(expires), "expires_epoch": expires,
        "used": False, "requested_by_job": None,
    }
    atomic_json(CONFIRM / (token + ".json"), record)
    raise EngineError(
        "confirmation_required",
        "该高风险操作需要用户明确确认；尚未执行任何删除",
        details={
            "confirmation_required": True,
            "confirmation_token": token,
            "expires_at": record["expires_at"],
            "targets": targets,
            "instruction": "核对目标后，在 120 秒内用新的 request_id 重试相同动作并在 params 中附上 confirm_token。",
        },
    )


def _consume_confirmation(confirmation: Dict[str, Any], job_id: str) -> None:
    record = confirmation["record"]
    record["used"] = True
    record["used_at"] = iso_now()
    record["used_by_job"] = job_id
    atomic_json(confirmation["path"], record)


def _native_file_stat(path: str, *, sha256: bool = False) -> Dict[str, Any]:
    return native_call("fs.stat", {"path": path, "sha256": sha256})


def _fs_list(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    path = _check_read_path(params.get("path", str(Path.home())))
    try:
        result = native_call("fs.list", {
            "path": path, "limit": int(params.get("limit", 500)),
            "include_hidden": bool(params.get("include_hidden", True)),
        })
    except EngineError as error:
        trash = os.path.realpath(str(Path.home() / ".Trash"))
        if path != trash:
            raise
        # 尚未授予完全磁盘访问时，通过已存在的 Finder 官方自动化接口只读枚举废纸篓。
        names = _finder_trash_names()
        entries = [{
            "name": name, "path": os.path.join(trash, name), "type": "trash_item",
            "size": None, "metadata_source": "finder_automation_fallback",
        } for name in names[:max(1, min(int(params.get("limit", 500)), 5000))]]
        result = {"path": trash, "entries": entries, "count": len(entries), "omitted": max(0, len(names) - len(entries)),
                  "access_fallback": "finder_automation", "native_error": error.code}
    result["verified"] = isinstance(result.get("entries"), list)
    return result


def _finder_trash_names() -> List[str]:
    """借助 Finder 的官方脚本接口枚举废纸篓；无需也不修改 TCC 数据库。"""
    script = (
        'set AppleScript\'s text item delimiters to (ASCII character 30)\n'
        'tell application "Finder" to set itemNames to name of every item of trash\n'
        'return itemNames as text'
    )
    result = _exec(JobContext(secrets.token_hex(16), 20, "finder_trash_list"),
                   {"language": "applescript", "script": script})
    text = result.get("stdout", "").rstrip("\n")
    if not text:
        return []
    return [name for name in text.split("\x1e") if name]


def _fs_stat(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    path = _check_read_path(params.get("path"), must_exist=False)
    result = native_call("fs.stat", {"path": path, "sha256": bool(params.get("sha256", False))})
    result["verified"] = bool(result.get("exists"))
    return result


def _fs_read(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    path = _check_read_path(params.get("path"), must_exist=True)
    offset = max(0, int(params.get("offset", 0)))
    length = max(1, min(int(params.get("length", 1024 * 1024)), 4 * 1024 * 1024))
    result = native_call("fs.read", {"path": path, "offset": offset, "length": length})
    raw = base64.b64decode(result.pop("data_base64"))
    expected_hash = result.get("sha256_chunk")
    actual_hash = hashlib.sha256(raw).hexdigest()
    if expected_hash != actual_hash:
        raise EngineError("read_verification_failed", "原生服务返回的读取结果未通过哈希自检")
    encoding = params.get("encoding", "auto")
    text_valid = True
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text_valid = False
        text = None
    if encoding == "base64":
        result["data_base64"] = base64.b64encode(raw).decode("ascii")
    elif encoding == "text" or (encoding == "auto" and text_valid):
        if not text_valid:
            raise EngineError("not_utf8_text", "文件片段不是有效 UTF-8 文本；请指定 encoding=base64")
        result["text"] = text
    elif encoding == "auto":
        if params.get("include_base64", False):
            result["data_base64"] = base64.b64encode(raw).decode("ascii")
        else:
            raise EngineError("binary_content", "文件为二进制；请指定 encoding=base64 以明确返回 Base64")
    else:
        raise EngineError("invalid_parameter", "encoding 支持 auto、text 或 base64")
    result["bytes_read"] = len(raw)
    result["sha256"] = actual_hash
    result["truncated"] = not bool(result.get("eof"))
    result["verified"] = True
    return result


def _decode_write_payload(params: Dict[str, Any]) -> bytes:
    if "text" in params:
        if not isinstance(params["text"], str):
            raise EngineError("invalid_parameter", "text 必须是字符串")
        data = params["text"].encode("utf-8")
    elif "data_base64" in params:
        if not isinstance(params["data_base64"], str):
            raise EngineError("invalid_parameter", "data_base64 必须是字符串")
        try:
            data = base64.b64decode(params["data_base64"], validate=True)
        except Exception as error:
            raise EngineError("invalid_base64", "data_base64 不是有效的 Base64") from error
    else:
        raise EngineError("invalid_parameter", "写入需要 text 或 data_base64")
    if len(data) > 4 * 1024 * 1024:
        raise EngineError("payload_too_large", "单次写入上限为 4 MiB（受 MCP 输入上限时需分块）")
    return data


def _fs_write(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    path = _check_write_path(params.get("path"))
    data = _decode_write_payload(params)
    overwrite = bool(params.get("overwrite", False))
    mode = int(params.get("mode", 0o600))
    if not 0 <= mode <= 0o777:
        raise EngineError("invalid_parameter", "mode 必须是 0 到 0777 的八进制整数值")
    native = native_call("fs.write", {
        "path": path, "data_base64": base64.b64encode(data).decode("ascii"),
        "overwrite": overwrite, "create_parents": bool(params.get("create_parents", True)), "mode": mode,
    })
    after = _native_file_stat(path, sha256=True)
    expected = hashlib.sha256(data).hexdigest()
    if not after.get("exists") or after.get("size") != len(data) or after.get("sha256") != expected:
        raise EngineError("write_verification_failed", "写入后的大小或 SHA-256 与提交内容不一致", details={"expected_sha256": expected, "after": after})
    return {
        "path": path, "bytes": len(data), "sha256": expected, "overwrite": overwrite,
        "stat": after, "native": native.get("stat"), "verified": True,
    }


def _fs_mkdir(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    path = _check_write_path(params.get("path"))
    result = native_call("fs.mkdir", {"path": path, "recursive": bool(params.get("recursive", True))})
    if result.get("type") != "directory":
        raise EngineError("mkdir_verification_failed", "创建后未发现目录")
    result["verified"] = True
    return result


def _fs_copy(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    source = _check_read_path(params.get("source"), must_exist=True)
    destination = _check_write_path(params.get("destination"))
    overwrite = bool(params.get("overwrite", False))
    recursive = bool(params.get("recursive", False))
    source_stat = _native_file_stat(source, sha256=(not os.path.isdir(source)))
    result = native_call("fs.copy", {
        "source": source, "destination": destination, "overwrite": overwrite, "recursive": recursive,
    })
    dest_stat = _native_file_stat(destination, sha256=(source_stat.get("type") == "file"))
    if not dest_stat.get("exists"):
        raise EngineError("copy_verification_failed", "复制后目标不存在")
    if source_stat.get("type") == "file":
        if dest_stat.get("sha256") != source_stat.get("sha256"):
            raise EngineError("copy_verification_failed", "复制后目标的 SHA-256 与源文件不一致")
    result.update({"source": source, "destination": destination, "verified": True})
    return result


def _fs_move(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    source = _check_read_path(params.get("source"), must_exist=True)
    _check_write_path(source)
    destination = _check_write_path(params.get("destination"))
    overwrite = bool(params.get("overwrite", False))
    source_stat = _native_file_stat(source, sha256=(not os.path.isdir(source)))
    native = native_call("fs.move", {"source": source, "destination": destination, "overwrite": overwrite})
    dest_stat = _native_file_stat(destination, sha256=(source_stat.get("type") == "file"))
    if os.path.lexists(source):
        raise EngineError("move_verification_failed", "移动后源路径仍然存在")
    if not dest_stat.get("exists"):
        raise EngineError("move_verification_failed", "移动后目标不存在")
    if source_stat.get("type") == "file" and dest_stat.get("sha256") != source_stat.get("sha256"):
        raise EngineError("move_verification_failed", "移动后目标的 SHA-256 与原来的源文件不一致")
    return {"source": source, "destination": destination, "source_sha256": source_stat.get("sha256"), "destination_stat": dest_stat, "native": native, "verified": True}


def _fs_trash(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    source = _check_write_path(params.get("path"), must_exist=True)
    source_stat = _native_file_stat(source, sha256=(not os.path.isdir(source)))
    result = native_call("fs.trash", {"path": source})
    if result.get("source_exists") is not False or result.get("trash_exists") is not True:
        raise EngineError("trash_verification_failed", "移到废纸篓后未确认源消失和目标存在", details=result)
    return {**result, "source": source, "sha256": source_stat.get("sha256"), "verified": True}


def _fs_delete(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    path = _check_write_path(params.get("path"), must_exist=True)
    _ensure_protected_targets_intact([path])
    confirmation = _require_confirmation("fs.delete", params, [path])
    info = _native_file_stat(path)
    result = native_call("fs.delete", {"path": path, "recursive": bool(params.get("recursive", False))})
    _consume_confirmation(confirmation, ctx.job_id)
    if os.path.lexists(path):
        raise EngineError("delete_verification_failed", "删除调用后路径仍然存在")
    return {"path": path, "deleted": True, "previous": info, "native": result, "confirmation_used": True, "verified": True}


def _fs_empty_trash(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    trash = os.path.realpath(str(Path.home() / ".Trash"))
    _ensure_protected_targets_intact([trash])
    confirmation = _require_confirmation("fs.empty_trash", params, [trash])
    names_before = _finder_trash_names()
    if names_before:
        # 清空废纸篓是不可恢复的高风险操作，必须已有精确确认令牌；使用 Finder 官方服务执行。
        _exec(ctx, {"language": "applescript", "script": 'tell application "Finder" to empty trash',
                    "timeout_ms": 60000})
    _consume_confirmation(confirmation, ctx.job_id)
    remaining = _finder_trash_names()
    if remaining:
        raise EngineError("trash_empty_incomplete", "废纸篓未完全清空", details={"remaining": remaining[:20]})
    return {"trash": trash, "removed_count": len(names_before), "remaining_count": 0,
            "method": "finder_automation_fallback", "verified": True}


def _fs_search(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    root = _check_read_path(params.get("root", str(Path.home())))
    query = params.get("query")
    if not isinstance(query, str) or not query or len(query) > 200:
        raise EngineError("invalid_parameter", "搜索需要 1 至 200 字符的 query")
    result = native_call("fs.search", {
        "root": root, "query": query,
        "max_results": int(params.get("max_results", 100)),
        "include_hidden": bool(params.get("include_hidden", False)),
        "include_packages": bool(params.get("include_packages", False)),
        "timeout_ms": int(params.get("timeout_ms", 8000)),
    }, timeout=30)
    result["verified"] = isinstance(result.get("results"), list)
    return result


def _fs_du(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    path = _check_read_path(params.get("path"), must_exist=True)
    result = native_call("fs.du", {"path": path, "timeout_ms": int(params.get("timeout_ms", 15000))}, timeout=45)
    result["verified"] = not bool(result.get("truncated"))
    return result


def _fs_helper(ctx: JobContext, params: Dict[str, Any], method: str) -> Dict[str, Any]:
    if method == "fs.list":
        return _fs_list(ctx, params)
    if method == "fs.stat":
        return _fs_stat(ctx, params)
    if method == "fs.read":
        return _fs_read(ctx, params)
    if method == "fs.write":
        return _fs_write(ctx, params)
    if method == "fs.mkdir":
        return _fs_mkdir(ctx, params)
    if method == "fs.copy":
        return _fs_copy(ctx, params)
    if method == "fs.move":
        return _fs_move(ctx, params)
    if method == "fs.trash":
        return _fs_trash(ctx, params)
    if method == "fs.delete":
        return _fs_delete(ctx, params)
    if method == "fs.empty_trash":
        return _fs_empty_trash(ctx, params)
    if method == "fs.search":
        return _fs_search(ctx, params)
    if method == "fs.du":
        return _fs_du(ctx, params)
    raise EngineError("unknown_action", f"未知文件动作：{method}")


def _exec(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    language = params.get("language", "shell")
    if language == "javascript":
        code = params.get("code")
        if not isinstance(code, str) or not code.strip() or len(code.encode("utf-8")) > 16384:
            raise EngineError("invalid_parameter", "JavaScript 需要 1 至 16384 字节的 code")
        runner = ROOT / "javascript-runner"
        try:
            completed = subprocess.run(
                [str(runner)], input=code.encode("utf-8"), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=min(6, max(0.1, ctx.remaining_seconds())),
            )
        except subprocess.TimeoutExpired as error:
            raise EngineError("command_timeout", "JavaScript 超过 5 秒已终止") from error
        if completed.returncode != 0:
            raise EngineError("command_failed", f"JavaScript 退出码 {completed.returncode}", details={"stderr": completed.stderr.decode("utf-8", errors="replace")[:4000]})
        try:
            evaluated = json.loads(completed.stdout.decode("utf-8"))
            return {"language": "javascript", "value": evaluated.get("value"),
                    "logs": evaluated.get("logs", []), "verified": True}
        except ValueError as error:
            raise EngineError("command_failed", "JavaScript 结果不是有效 JSON") from error
    if language == "applescript":
        script = params.get("script")
        if not isinstance(script, str) or not script.strip() or len(script.encode("utf-8")) > 32768:
            raise EngineError("invalid_parameter", "AppleScript 需要 1 至 32768 字节的 script")
        argv = ["/usr/bin/osascript", "-e", script]
        cwd = str(Path.home())
        max_output = 65536
    elif language in ("shell", "zsh", "bash"):
        cwd = params.get("cwd", str(WORKSPACE))
        if not isinstance(cwd, str) or not os.path.isabs(cwd) or not os.path.isdir(cwd):
            raise EngineError("invalid_cwd", "cwd 必须是已有绝对目录")
        max_output = max(1024, min(int(params.get("max_output", 65536)), 262144))
        if isinstance(params.get("argv"), list):
            argv = params["argv"]
            if not argv or len(argv) > 128 or any(not isinstance(item, str) or "\0" in item for item in argv):
                raise EngineError("invalid_parameter", "argv 必须是非空字符串数组")
        elif isinstance(params.get("command"), str) and params["command"].strip():
            command = params["command"]
            if len(command.encode("utf-8")) > 65536 or "\0" in command:
                raise EngineError("invalid_parameter", "command 长度或内容无效")
            argv = ["/bin/zsh", "-f", "-c", command]
        else:
            raise EngineError("invalid_parameter", "shell 执行需要 command 或 argv")
    else:
        raise EngineError("invalid_parameter", "language 仅支持 shell、applescript、javascript")
    timeout_ms = _remaining_ms(ctx, params.get("timeout_ms"), default=60000)
    cancel = str(cancel_file(ctx.job_id))
    result = native_call("shell.run", {
        "argv": argv, "cwd": cwd, "timeout_ms": timeout_ms,
        "max_output": max_output if language in ("shell", "zsh", "bash") else 65536,
        "cancel_file": cancel,
    }, timeout=timeout_ms / 1000.0 + 7)
    result["language"] = language
    if result.get("cancelled"):
        raise TaskCancelled()
    if result.get("launch_error"):
        raise EngineError("command_launch_failed", str(result["launch_error"]), details=result)
    if result.get("timed_out"):
        raise TaskTimeout("命令超过指定时限，原生服务已终止其进程")
    if result.get("exit_code") != 0:
        raise EngineError("command_failed", f"命令退出码 {result.get('exit_code')}", details=result)
    result["verified"] = True
    return result


def _apps_list(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    raw = peekaboo_json(["app", "list"], timeout=15)
    apps = (raw.get("data") or {}).get("apps") or []
    return {"success": True, "apps": apps, "count": len(apps), "verified": True}


def _app_rows() -> List[Dict[str, Any]]:
    raw = peekaboo_json(["app", "list"], timeout=15)
    return (raw.get("data") or {}).get("apps") or []


def _find_apps(identifier: Optional[str], bundle_id: Optional[str] = None) -> List[Dict[str, Any]]:
    rows = _app_rows()
    if bundle_id:
        return [row for row in rows if str(row.get("bundle_id")) == bundle_id]
    if identifier:
        lowered = identifier.casefold()
        return [
            row for row in rows
            if lowered in {str(row.get("bundle_id", "")).casefold(), str(row.get("name", "")).casefold()}
        ]
    return []


def _app_launch(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    _input_gate(ctx)
    bundle_id = params.get("bundle_id")
    app = params.get("app")
    path = params.get("path")
    extra_args = params.get("args") or params.get("extra_args")
    if bundle_id is not None and not isinstance(bundle_id, str):
        raise EngineError("invalid_parameter", "bundle_id 必须是字符串")
    if app is not None and not isinstance(app, str):
        raise EngineError("invalid_parameter", "app 必须是应用名或 Bundle ID")
    if not bundle_id and not app and not path:
        raise EngineError("invalid_parameter", "app.launch 需要 app、bundle_id 或 path")
    if extra_args is not None and (not isinstance(extra_args, list) or any(not isinstance(x, str) or "\0" in x for x in extra_args)):
        raise EngineError("invalid_parameter", "args 必须是字符串数组")
    before = _app_rows()
    before_pids = {row.get("pid") for row in before}
    foreground = bool(params.get("foreground", True))
    wait_ms = max(100, min(int(params.get("wait_ms", 5000)), 30000))
    if extra_args is not None or params.get("new_instance") or params.get("path"):
        target = path or app or bundle_id
        if not isinstance(target, str) or not target:
            raise EngineError("invalid_parameter", "新实例启动需要应用路径、名称或 Bundle ID")
        argv = ["/usr/bin/open", "-na", target]
        if bundle_id and not path and not app:
            argv = ["/usr/bin/open", "-na", "-b", bundle_id]
        if extra_args:
            argv += ["--args"] + list(extra_args)
        native = _exec(ctx, {"argv": argv, "cwd": str(Path.home()), "timeout_ms": 15000})
        method = "launchservices"
    else:
        arguments = ["app", "launch"]
        if bundle_id:
            arguments += ["--bundle-id", bundle_id]
        else:
            arguments += [app]
        if foreground:
            arguments += ["--foreground"]
        if params.get("wait_ready", True):
            arguments += ["--wait-ready"]
        raw = peekaboo_json(arguments, timeout=30)
        native = _brief_backend(raw)
        method = "peekaboo_app_launch"
    deadline = time.monotonic() + wait_ms / 1000.0
    matches: List[Dict[str, Any]] = []
    while True:
        if bundle_id:
            matches = [row for row in _app_rows() if row.get("bundle_id") == bundle_id or row.get("name") == app or row.get("name") == bundle_id]
        else:
            matches = [row for row in _app_rows() if row.get("name") in {app, path} or row.get("bundle_id") in {app, bundle_id}]
            if not matches and extra_args is not None:
                matches = [row for row in _app_rows() if row.get("pid") not in before_pids]
        if matches:
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(0.15)
    if not matches:
        raise EngineError("app_launch_unverified", "启动后未在运行应用清单中发现目标", details={"app": app, "bundle_id": bundle_id})
    new_pids = sorted(row.get("pid") for row in matches if row.get("pid") not in before_pids)
    result = {
        "method": method, "app": app, "bundle_id": bundle_id,
        "running": matches, "new_pids": new_pids, "native": native, "verified": True,
    }
    return _json_safe(result, limit=2500)


def _app_activate(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    _input_gate(ctx)
    target = params.get("app") or params.get("bundle_id")
    if not isinstance(target, str) or not target:
        raise EngineError("invalid_parameter", "app.activate 需要 app 或 bundle_id")
    raw = peekaboo_json(["app", "switch", "--to", target, "--foreground"], timeout=20)
    deadline = time.monotonic() + 3
    matches: List[Dict[str, Any]] = []
    while time.monotonic() < deadline:
        matches = _find_apps(target if not params.get("bundle_id") else None, params.get("bundle_id"))
        if any(row.get("is_active") for row in matches):
            break
        time.sleep(0.15)
    active = any(row.get("is_active") for row in matches)
    if not active:
        raise EngineError("app_activate_unverified", "激活后应用未报告为前台", details={"matches": matches, "native": _brief_backend(raw)})
    return {"app": target, "active": True, "matches": matches, "native": _brief_backend(raw), "verified": True}


def _app_quit(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    _input_gate(ctx)
    target = params.get("app") or params.get("bundle_id")
    pid = params.get("pid")
    if not target and not isinstance(pid, int):
        raise EngineError("invalid_parameter", "app.quit 需要 app、bundle_id 或 pid")
    arguments = ["app", "quit"]
    if pid:
        arguments += ["--pid", str(pid)]
    else:
        arguments += ["--app", str(target)]
    if params.get("force"):
        arguments += ["--force"]
    raw = peekaboo_json(arguments, timeout=20)
    deadline = time.monotonic() + 3
    remaining_matches: List[Dict[str, Any]] = []
    while time.monotonic() < deadline:
        if pid:
            remaining_matches = [row for row in _app_rows() if row.get("pid") == pid]
        else:
            remaining_matches = _find_apps(target if not params.get("bundle_id") else None, params.get("bundle_id"))
        if not remaining_matches:
            break
        time.sleep(0.2)
    if remaining_matches:
        raise EngineError("app_quit_unverified", "退出请求后应用仍在运行", details={"remaining": remaining_matches, "native": _brief_backend(raw)})
    return {"app": target, "pid": pid, "quit": True, "native": _brief_backend(raw), "verified": True}


def _target_args(params: Dict[str, Any]) -> List[str]:
    args: List[str] = []
    if params.get("pid") is not None:
        args += ["--pid", str(int(params["pid"]))]
    elif params.get("window_id") is not None:
        args += ["--window-id", str(int(params["window_id"]))]
    elif params.get("app"):
        args += ["--app", str(params["app"])]
    if params.get("window_title"):
        args += ["--window-title", str(params["window_title"])]
    if params.get("window_index") is not None:
        args += ["--window-index", str(int(params["window_index"]))]
    return args


def _lsappinfo_front_pid() -> Optional[int]:
    """用轻量系统工具读取真正的前台应用 PID，避免每次点击启动 Peekaboo 枚举。"""
    try:
        front = subprocess.run(["/usr/bin/lsappinfo", "front"], stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=2)
        asn = next((line.strip() for line in front.stdout.splitlines() if line.strip().startswith("ASN:")), None)
        if not asn:
            return None
        info = subprocess.run(["/usr/bin/lsappinfo", "info", "-only", "pid", asn], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=2)
        match = re.search(r"pid = (\d+)", info.stdout)
        return int(match.group(1)) if match else None
    except (OSError, subprocess.SubprocessError):
        return None


def _lsappinfo_pids_for_bundle(bundle_id: str) -> Optional[List[int]]:
    """查询指定 Bundle ID 当前所有进程 PID；仅在命令可用且有结果时返回列表。"""
    try:
        found = subprocess.run(["/usr/bin/lsappinfo", "find", "bundleid=" + bundle_id], stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=2)
        if found.returncode != 0:
            return None
        pids: List[int] = []
        for line in found.stdout.splitlines():
            asn = line.strip()
            if not asn.startswith("ASN:"):
                continue
            info = subprocess.run(["/usr/bin/lsappinfo", "info", "-only", "pid", asn], stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=2)
            match = re.search(r"pid = (\d+)", info.stdout)
            if match:
                pids.append(int(match.group(1)))
        return pids
    except (OSError, subprocess.SubprocessError):
        return None


def _target_window_is_front(params: Dict[str, Any]) -> bool:
    """快速核对显式目标窗口仍是键窗口；避免全局鼠标事件落入用户当前前台的其他窗口。"""
    app = params.get("app") or params.get("bundle_id")
    pid = int(params["pid"]) if params.get("pid") is not None else None
    wid = int(params["window_id"]) if params.get("window_id") is not None else None
    if not app and pid is None and wid is None:
        return True
    # Peekaboo 的窗口清单 is_key 是该应用内部的键窗口，不代表应用处于系统前台；
    # 必须同时确认所属应用 is_active，否则全局事件会落到用户刚切换到的其他应用。
    if pid is not None:
        front_pid = _lsappinfo_front_pid()
        if front_pid is not None:
            owner_active = front_pid == pid
        else:
            try:
                owner_active = any(row.get("pid") == pid and row.get("is_active") for row in _app_rows())
            except EngineError:
                return False
    elif app:
        front_pid = _lsappinfo_front_pid() if "." in str(app) else None
        pids_for_app = _lsappinfo_pids_for_bundle(str(app)) if front_pid is not None else None
        if front_pid is not None and pids_for_app:
            owner_active = front_pid in pids_for_app
        else:
            try:
                owner_active = any(
                    (str(row.get("bundle_id", "")) == str(app) or str(row.get("name", "")) == str(app))
                    and row.get("is_active") for row in _app_rows()
                )
            except EngineError:
                return False
    else:
        owner_active = True
    if not owner_active:
        return False
    try:
        if app and pid is None:
            rows = _windows_for_app(str(app))
        elif pid is not None:
            rows = _windows_for_pid(pid)
        else:
            return False
    except EngineError:
        return False
    if wid is not None:
        row = next((item for item in rows if int(item.get("window_id", -1)) == wid), None)
        return bool(row and (row.get("is_key") or row.get("is_frontmost")))
    return any(item.get("is_key") or item.get("is_frontmost") for item in rows if item.get("is_on_screen") is not False)


def _normalize_app_for_window(app: Any, window_id: Any) -> Tuple[Optional[str], Optional[int]]:
    app_value = str(app) if isinstance(app, str) and app else None
    wid = int(window_id) if isinstance(window_id, int) else None
    return app_value, wid


def _windows_for_app(app: str) -> List[Dict[str, Any]]:
    raw = peekaboo_json(["window", "list", "--app", app], timeout=20)
    return (raw.get("data") or {}).get("windows") or []


def _windows_for_pid(pid: int) -> List[Dict[str, Any]]:
    raw = peekaboo_json(["window", "list", "--pid", str(int(pid))], timeout=20)
    return (raw.get("data") or {}).get("windows") or []


def _select_window(app: Optional[str], window_id: Optional[int], pid: Optional[int] = None) -> Dict[str, Any]:
    if app or pid is not None:
        rows = _windows_for_pid(int(pid)) if pid is not None else _windows_for_app(str(app))
        identity = {"app": app} if app else {"pid": int(pid)}
        if window_id is not None:
            matches = [row for row in rows if int(row.get("window_id", -1)) == window_id]
            if len(matches) == 1:
                return {**matches[0], **identity}
            raise EngineError("window_not_found", f"未找到窗口 {window_id}", details={"windows": rows[:10]})
        candidates = [
            row for row in rows
            if row.get("layer", 0) == 0 and row.get("is_on_screen") is not False
        ]
        if len(candidates) == 1:
            return {**candidates[0], **identity}
        if not candidates:
            raise EngineError("window_not_found", "应用当前没有层 0 可见窗口", details={"windows": rows[:10]})
        raise EngineError("window_ambiguous", "应用有多个候选窗口；请明确提供 window_id", details={"windows": candidates[:10]})
    if window_id is None:
        raise EngineError("invalid_parameter", "需要 app、pid 或 window_id")
    raw = peekaboo_json(["see", "--window-id", str(window_id), "--no-elements", "--timeout", "10s", "--path",
                         str(ROOT / "tmp" / ("window-probe-" + secrets.token_hex(4) + ".png"))], timeout=20)
    path = (raw.get("data") or {}).get("files", [{}])[0].get("path")
    if path:
        try:
            Path(path).unlink()
        except OSError:
            pass
    observation = ((raw.get("data") or {}).get("observations") or [{}])[0]
    bounds = (observation.get("coordinates") or {}).get("logical_bounds")
    title = ((raw.get("data") or {}).get("files") or [{}])[0].get("window_title")
    if not bounds or len(bounds) != 2:
        raise EngineError("window_unobservable", "无法读取窗口位置")
    return {
        "window_id": window_id, "window_title": title or "",
        "bounds": {"x": bounds[0][0], "y": bounds[0][1], "width": bounds[0][2], "height": bounds[0][3]},
        "is_on_screen": None, "app": None,
    }


def _window_bounds(row: Dict[str, Any]) -> Tuple[float, float, float, float]:
    bounds = row.get("bounds") or {}
    return (float(bounds.get("x", 0)), float(bounds.get("y", 0)), float(bounds.get("width", 0)), float(bounds.get("height", 0)))


def _windows_list(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    if params.get("pid") is not None:
        pid = int(params["pid"])
        rows = _windows_for_pid(pid)
        for row in rows:
            row.setdefault("pid", pid)
        return {"pid": pid, "windows": rows, "count": len(rows), "verified": True}
    if params.get("app") or params.get("bundle_id"):
        app = params.get("bundle_id") or params.get("app")
        rows = _windows_for_app(str(app))
        return {"app": app, "windows": rows, "count": len(rows), "verified": True}
    rows: List[Dict[str, Any]] = []
    errors: List[Dict[str, str]] = []
    for running in _app_rows():
        app_id = running.get("bundle_id")
        pid = running.get("pid")
        try:
            if isinstance(app_id, str) and app_id and app_id != "unknown":
                items = _windows_for_app(app_id)
            elif isinstance(pid, int):
                items = _windows_for_pid(pid)
            else:
                continue
            for item in items:
                rows.append({**item, "app": app_id, "pid": pid, "app_name": running.get("name")})
        except EngineError as error:
            errors.append({"app": app_id, "error": str(error)})
    return {"windows": rows, "count": len(rows), "errors": errors, "verified": True}


def _window_info(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    app, wid = _normalize_app_for_window(params.get("app"), params.get("window_id"))
    pid = int(params["pid"]) if params.get("pid") is not None else None
    if (app or pid is not None) and wid is None:
        rows = _windows_for_pid(pid) if pid is not None else _windows_for_app(app)
        candidates = [row for row in rows if row.get("layer", 0) == 0 and row.get("is_on_screen") is not False]
        if len(candidates) == 1:
            wid = int(candidates[0]["window_id"])
        elif params.get("window_title"):
            matches = [row for row in rows if row.get("window_title") == params.get("window_title")]
            if len(matches) == 1:
                wid = int(matches[0]["window_id"])
    row = _select_window(app, wid, pid)
    return {**row, "verified": True}


def _window_action(ctx: JobContext, action: str, params: Dict[str, Any]) -> Dict[str, Any]:
    _input_gate(ctx)
    app, wid = _normalize_app_for_window(params.get("app"), params.get("window_id"))
    pid = int(params["pid"]) if params.get("pid") is not None else None
    try:
        target = _select_window(app, wid, pid)
    except EngineError:
        # 已最小化的窗口可能不再出现在窗口清单中，恢复动作仍可按已知 window_id 派发后核验。
        if action == "window.restore" and wid is not None:
            target = {"window_id": wid, "app": app, "bounds": {}, "window_title": params.get("window_title", "")}
        else:
            raise
    wid = int(target["window_id"])
    app = target.get("app") or app
    pid = target.get("pid") or pid
    before = target
    common = ["window", action.removeprefix("window.")]
    if app:
        common += ["--app", app]
    elif pid is not None:
        common += ["--pid", str(pid)]
    common += ["--window-id", str(wid)]
    if action == "window.move":
        bx, by, bw, bh = _window_bounds(before)
        if "x" in params or "y" in params:
            x = int(params.get("x", bx))
            y = int(params.get("y", by))
        elif "dx" in params or "dy" in params:
            x = int(round(bx + float(params.get("dx", 0))))
            y = int(round(by + float(params.get("dy", 0))))
        else:
            raise EngineError("invalid_parameter", "window.move 需要 x/y 或 dx/dy")
        raw = peekaboo_json(common + ["--x", str(x), "--y", str(y)], timeout=15)
        expected = {"x": x, "y": y, "width": bw, "height": bh}
        verification = "bounds"
    elif action == "window.resize":
        bx, by, bw, bh = _window_bounds(before)
        width = int(params.get("width", bw))
        height = int(params.get("height", bh))
        if width < 100 or height < 80 or width > 10000 or height > 10000:
            raise EngineError("invalid_parameter", "窗口尺寸超出合理范围")
        raw = peekaboo_json(common + ["--width", str(width), "--height", str(height)], timeout=15)
        expected = {"x": bx, "y": by, "width": width, "height": height}
        verification = "bounds"
    elif action in ("window.minimize", "window.restore", "window.maximize", "window.close"):
        raw = peekaboo_json(common + (["--foreground"] if action == "window.close" and params.get("foreground") else []),
                            timeout=15, allow_unverified=action != "window.minimize")
        expected = None
        verification = "backend_and_state"
    elif action == "window.focus":
        raw = peekaboo_json(common + ["--verify"], timeout=15)
        expected = None
        verification = "backend_and_state"
    else:
        raise EngineError("unknown_action", f"未知窗口动作：{action}")
    time.sleep(0.25)
    after: Optional[Dict[str, Any]] = None
    try:
        if app or pid is not None:
            rows = _windows_for_pid(pid) if pid is not None and not app else _windows_for_app(app)
            matches = [row for row in rows if int(row.get("window_id", -1)) == wid]
            after = {**matches[0], "app": app, "pid": pid} if matches else None
        else:
            after = _select_window(None, wid)
    except EngineError:
        after = None
    verified = False
    if action in ("window.move", "window.resize") and expected and after:
        ax, ay, aw, ah = _window_bounds(after)
        verified = abs(ax - expected["x"]) <= 2 and abs(ay - expected["y"]) <= 2 and abs(aw - expected["width"]) <= 2 and abs(ah - expected["height"]) <= 2
    elif action == "window.close":
        verified = after is None
    elif action == "window.minimize" and after is not None:
        verified = after.get("is_on_screen") is False
    elif action == "window.restore" and after is not None:
        verified = after.get("is_on_screen") is not False
    elif action == "window.focus" and after is not None:
        verified = bool(after.get("is_key") or after.get("is_frontmost"))
    elif action == "window.maximize" and after is not None:
        # 不同应用对最大化的 AX 报告不完全一致，以实际尺寸增大作为补充证据。
        _, _, bw0, bh0 = _window_bounds(before)
        _, _, bw1, bh1 = _window_bounds(after)
        verified = bw1 >= bw0 and bh1 >= bh0
    if not verified:
        # 个别应用的最小化/聚焦状态不会立即出现在窗口清单；使用后端确认仅作一次重读，不伪报成功。
        time.sleep(0.35)
        try:
            if app or pid is not None:
                rows = _windows_for_pid(pid) if pid is not None and not app else _windows_for_app(app)
                matches = [row for row in rows if int(row.get("window_id", -1)) == wid]
                after = {**matches[0], "app": app, "pid": pid} if matches else None
            else:
                after = _select_window(None, wid)
        except EngineError:
            after = None
        if action in ("window.move", "window.resize") and expected and after:
            ax, ay, aw, ah = _window_bounds(after)
            verified = abs(ax - expected["x"]) <= 2 and abs(ay - expected["y"]) <= 2 and abs(aw - expected["width"]) <= 2 and abs(ah - expected["height"]) <= 2
        elif action == "window.close":
            verified = after is None
        elif action == "window.minimize" and after is not None:
            verified = after.get("is_on_screen") is False
        elif action == "window.restore" and after is not None:
            verified = after.get("is_on_screen") is not False
        elif action == "window.focus" and after is not None:
            verified = bool(after.get("is_key") or after.get("is_frontmost"))
    if not verified:
        raise EngineError(
            "window_action_unverified", f"{action} 后未观察到目标状态",
            details={"before": before, "after": after, "expected": expected, "backend": _brief_backend(raw)},
        )
    return {
        "action": action, "window_id": wid, "app": app, "before": before, "after": after,
        "expected": expected, "verification": verification, "native": _brief_backend(raw), "verified": True,
    }


def _observe_raw(ctx: JobContext, params: Dict[str, Any], *, retain: bool, prefix: str = "observe") -> Tuple[Dict[str, Any], Path]:
    arguments = ["see", "--timeout", str(params.get("timeout", "15s"))]
    if params.get("window_id") is not None:
        arguments += ["--window-id", str(int(params["window_id"]))]
    elif params.get("app"):
        arguments += ["--app", str(params["app"])]
    else:
        arguments += ["--mode", str(params.get("mode", "frontmost"))]
    if params.get("window_title"):
        arguments += ["--window-title", str(params["window_title"])]
    if params.get("window_index") is not None:
        arguments += ["--window-index", str(int(params["window_index"]))]
    if params.get("mode") and (params.get("window_id") is not None or params.get("app")):
        arguments += ["--mode", str(params["mode"])]
    if params.get("ocr"):
        arguments += ["--ocr"]
    no_elements = bool(params.get("no_elements", False))
    if no_elements:
        arguments += ["--no-elements"]
    else:
        arguments += ["--max-elements", str(max(1, min(int(params.get("max_elements", 80)), 300)))]
        arguments += ["--depth", str(max(1, min(int(params.get("depth", 12)), 30)))]
        if params.get("tree"):
            arguments += ["--tree"]
    path = (ctx.artifact_path(prefix) if retain else (ROOT / "tmp" / ("engine-see-" + secrets.token_hex(5) + ".png")))
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    arguments += ["--format", str(params.get("format", "png")), "--path", str(path)]
    raw = peekaboo_json(arguments, timeout=min(45, max(5, ctx.remaining_seconds() + 1)))
    return raw, path


def _compact_element(element: Dict[str, Any]) -> Dict[str, Any]:
    output: Dict[str, Any] = {}
    for key in ("id", "ax_role", "role", "role_description", "title", "label", "value", "description", "identifier",
                "is_actionable", "is_enabled", "is_selected", "bounds", "help", "selected_text_range", "confidence"):
        if key in element:
            value = element[key]
            if isinstance(value, str) and len(value) > 8000:
                output[key] = value[:8000]
                output[key + "_truncated"] = True
            else:
                output[key] = value
    for key, value in element.items():
        if key not in output and key not in ("id",):
            if isinstance(value, (str, int, float, bool)) and any(token in key.lower() for token in ("ocr", "text", "confidence")):
                output[key] = value if not isinstance(value, str) or len(value) <= 8000 else value[:8000]
    return output


def _observe_public(raw: Dict[str, Any], path: Optional[Path], params: Dict[str, Any]) -> Dict[str, Any]:
    data = raw.get("data") or {}
    elements = data.get("ui_elements") or []
    context = data.get("coordinate_context") or {}
    logical_bounds = context.get("logical_bounds")
    compact_elements = [_compact_element(item) for item in elements if isinstance(item, dict)]
    result: Dict[str, Any] = {
        "success": True,
        "snapshot_id": data.get("snapshot_id"),
        "window_title": data.get("window_title"),
        "application_name": data.get("application_name"),
        "is_dialog": data.get("is_dialog"),
        "element_count": data.get("element_count"),
        "interactable_count": data.get("interactable_count"),
        "returned_elements": len(elements),
        "elements": compact_elements,
        "target": raw.get("target_receipt"),
        "coordinate_context": {
            "logical_space": context.get("logical_space", "global_display_points"),
            "logical_bounds": logical_bounds,
            "window": context.get("window"),
            "origin": context.get("origin"),
        },
        "focused_element": data.get("focused_element"),
        "truncation": data.get("truncation"),
        "ocr_requested": bool(params.get("ocr")),
        "observed_at": iso_now(),
        "verified": True,
    }
    ocr_elements = [item for item in compact_elements if item.get("description") == "ocr" or str(item.get("id", "")).startswith("ocr_")]
    if ocr_elements:
        result["ocr_elements"] = len(ocr_elements)
        result["ocr_text"] = "\n".join(str(item.get("label", item.get("value", ""))) for item in ocr_elements)
    for key in ("ocr_text", "recognized_text"):
        if data.get(key) is not None:
            result[key] = data[key]
    if path is not None and path.exists():
        result["screenshot_path"] = str(path)
        result["screenshot_bytes"] = path.stat().st_size
    return _json_safe(result, limit=12000)


def _observe(ctx: JobContext, params: Dict[str, Any], *, retain: Optional[bool] = None, prefix: str = "observe") -> Dict[str, Any]:
    _require_gui(ctx)
    if retain is None:
        retain = bool(params.get("screenshot", True))
    raw, path = _observe_raw(ctx, params, retain=retain, prefix=prefix)
    try:
        result = _observe_public(raw, path if retain else None, params)
    finally:
        if not retain:
            try:
                path.unlink()
            except OSError:
                pass
    return result


def _ui_find(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    query = params.get("query")
    if not isinstance(query, str) or not query.strip():
        raise EngineError("invalid_parameter", "ui.find 需要非空 query")
    role = params.get("role")
    only_actionable = bool(params.get("only_actionable", False))
    observe_params = {key: value for key, value in params.items() if key not in {"query", "role", "only_actionable", "max_results"}}
    observe_params["max_elements"] = min(300, max(80, int(params.get("max_elements", 160))))
    observed = _observe(ctx, observe_params, retain=False, prefix="find")
    terms = [item.casefold() for item in query.split() if item.strip()]
    matches: List[Dict[str, Any]] = []
    for element in observed.get("elements") or []:
        haystack = " ".join(str(element.get(key, "")) for key in ("title", "label", "value", "description", "role_description", "identifier", "help")).casefold()
        if any(term not in haystack for term in terms):
            continue
        if role and str(element.get("ax_role") or element.get("role") or "").casefold() != str(role).casefold():
            continue
        if only_actionable and not element.get("is_actionable"):
            continue
        matches.append(element)
        if len(matches) >= int(params.get("max_results", 30)):
            break
    observed["matches"] = matches
    observed["match_count"] = len(matches)
    observed["query"] = query
    return observed


def _native_screenshot(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    # 原生截图显式启用；保留原有截图路径，不在失败后盲目重试。
    _require_gui(ctx)
    side=params.get("max_side",1920)
    if type(side) is not int or not 160<=side<=1920:
        raise EngineError("invalid_parameter","max_side 必须为 160 至 1920 的整数")
    q={"max_side":side}
    for k in ("window_id","screen_index"):
        if k in params:
            if type(params[k]) is not int or params[k] < (1 if k=="window_id" else 0):
                raise EngineError("invalid_parameter",k+" 无效")
            q[k]=params[k]
    if "window_id" in q and "screen_index" in q:
        raise EngineError("invalid_parameter","只允许一个截图目标")
    if params.get("path"):
        path=Path(_check_write_path(params["path"]))
        if path.suffix.lower()!=".png":
            raise EngineError("invalid_parameter","截图文件必须以 .png 结尾")
    else:
        path=ctx.artifact_path("screenshot")
    r=native_call("fast.capture",q,timeout=min(15,max(1,ctx.remaining_seconds())))
    try:
        data=base64.b64decode(r["png_base64"],validate=True)
        if len(data)<24 or len(data)>8*1024*1024 or data[:8]!=b"\x89PNG\r\n\x1a\n":
            raise ValueError("PNG 不合法")
        width,height=struct.unpack(">II",data[16:24])
        if not (0<width<=side and 0<height<=side) or (width,height)!=(r["width"],r["height"]) or len(data)!=r["bytes"]:
            raise ValueError("PNG 尺寸或长度不匹配")
    except (KeyError,ValueError,TypeError,struct.error) as error:
        raise EngineError("screenshot_invalid",str(error))
    path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    import tempfile
    fd,tmp=tempfile.mkstemp(prefix=".native-",dir=str(path.parent))
    try:
        with os.fdopen(fd,"wb") as f:f.write(data)
        os.replace(tmp,path)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)
    return {"artifact_path":str(path),"bytes":len(data),"sha256":hashlib.sha256(data).hexdigest(),
            "width":width,"height":height,"mime_type":"image/png","window_id":q.get("window_id"),
            "screen_index":None if "window_id" in q else q.get("screen_index",0),
            "captured_at":iso_now(),"backend":"ScreenCaptureKit","native_duration_ms":r.get("duration_ms"),"verified":True}

def _screenshot(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    _require_gui(ctx)
    custom_path = params.get("path")
    if custom_path:
        path = Path(_check_write_path(custom_path))
        if path.suffix.lower() != ".png":
            raise EngineError("invalid_parameter", "截图文件必须以 .png 结尾")
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    else:
        path = ctx.artifact_path("screenshot")
    arguments = ["see"]
    if params.get("window_id") is not None:
        arguments += ["--mode", "window", "--window-id", str(int(params["window_id"]))]
    else:
        arguments += ["--mode", "screen", "--screen-index", str(int(params.get("screen_index", 0)))]
    arguments += ["--no-elements", "--format", "png", "--path", str(path), "--timeout", str(params.get("timeout", "15s"))]
    raw = peekaboo_json(arguments, timeout=min(25, max(5, ctx.remaining_seconds() + 1)))
    if not path.is_file():
        raise EngineError("screenshot_failed", "截图后端未写出文件")
    data = path.read_bytes()
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n":
        raise EngineError("screenshot_invalid", "截图输出不是有效 PNG")
    width, height = struct.unpack(">II", data[16:24])
    if width <= 0 or height <= 0:
        raise EngineError("screenshot_invalid", "截图尺寸无效")
    return {
        "artifact_path": str(path), "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
        "width": width, "height": height, "mime_type": "image/png",
        "window_id": params.get("window_id"), "screen_index": None if params.get("window_id") is not None else int(params.get("screen_index", 0)),
        "captured_at": iso_now(), "backend": "peekaboo_screen_capture",
        "verified": True,
    }


# 无阻塞通知：没有监听者、队列满或禁用时，直接丢弃视觉事件。
def _visual_notify(params=None, *, kind="target", point=None):
    try:
        p=params or {}
        event={"kind":kind,"ts":time.time()}
        for key in ("app","pid","window_id"):
            if p.get(key) is not None: event[key]=p[key]
        if kind!="hide" and not any(k in event for k in ("app","pid","window_id")):
            return False
        if point is not None: event.update(x=point[0],y=point[1])
        with socket.socket(socket.AF_UNIX,socket.SOCK_DGRAM) as sock:
            sock.setblocking(False)
            sock.sendto(json.dumps(event,separators=(",",":")).encode(),str(RUN/"visual-overlay.sock"))
        return True
    except (OSError,ValueError,TypeError):
        return False

def _click(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    _input_gate(ctx)
    args = ["click"]
    method = "coordinate_click"
    if params.get("on"):
        if not params.get("snapshot"):
            raise EngineError("invalid_parameter", "按元素点击需要当前页面的 fresh snapshot")
        args += ["--on", str(params["on"]), "--snapshot", str(params["snapshot"])]
        method = "accessibility_click"
        if params.get("foreground"):
            args += ["--foreground"]
    elif "x" in params and "y" in params:
        x, y = int(params["x"]), int(params["y"])
        if not (0 <= x <= 10000 and 0 <= y <= 10000):
            raise EngineError("invalid_parameter", "点击坐标超出范围")
        target_keys = {k: params.get(k) for k in ("app", "pid", "window_id", "window_title", "window_index")}
        has_target = any(params.get(k) is not None for k in ("app", "pid", "window_id", "window_title", "window_index"))
        # 目标已确认是键窗口时用纯全局指针事件（约 0.8 秒/次），否则先解析并聚焦；
        # 避免在连续点击中重复焦点等待，同时保持不误点其他窗口的安全前提。
        if has_target and not _target_window_is_front(params):
            _focus_window_for_input(ctx, params)
            # 自绘/浏览器窗口完成前台切换后再派发全局点击，防止激活期的第一次点击被吞。
            for _ in range(8):
                if _target_window_is_front(params):
                    break
                time.sleep(0.05)
            time.sleep(0.15)
        elif not has_target:
            pass
        # Blender 等自绘窗口依赖真实指针先移动到目标；仅派发点击会忽略首次命中。
        peekaboo_json(["move", "--at", f"{x},{y}", "--global", "--foreground"],
                      timeout=min(10, max(3, ctx.remaining_seconds() + 1)))
        time.sleep(0.08)
        args += ["--at", f"{x},{y}", "--global", "--foreground"]
    else:
        raise EngineError("invalid_parameter", "click 需要 x/y 或 on+snapshot")
    button = str(params.get("button", "left")).lower()
    if button == "right":
        args += ["--right"]
    elif button == "middle":
        args += ["--middle"]
    elif button != "left":
        raise EngineError("invalid_parameter", "button 仅支持 left、right、middle")
    count = int(params.get("count", 1))
    if count == 2:
        args += ["--double"]
    elif count == 3:
        args += ["--triple"]
    elif count != 1:
        raise EngineError("invalid_parameter", "count 仅支持 1、2、3")
    if params.get("modifiers"):
        args += ["--modifiers", str(params["modifiers"])]
    _visual_notify(params,point=(x,y) if method=="coordinate_click" else None)
    raw = peekaboo_json(args, timeout=min(20, max(5, ctx.remaining_seconds() + 1)))
    _mark_agent_input()
    result = _brief_backend(raw)
    effect_confirmed = result.get("effect") == "confirmed"
    result.update({
        "method": method, "button": button, "count": count,
        "point": [int(params["x"]), int(params["y"])] if "x" in params and "y" in params else None,
        "target": {key: params.get(key) for key in ("app", "window_id") if params.get(key) is not None},
        "acted_at": iso_now(), "dispatched": True, "verified": effect_confirmed,
        "verification": "backend_confirmed" if effect_confirmed else "dispatched_unverified",
    })
    return _json_safe(result, limit=5000)


def _drag(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    _input_gate(ctx)
    start, end = params.get("from"), params.get("to")
    if (not isinstance(start, list) or not isinstance(end, list) or len(start) != 2 or len(end) != 2
            or any(not isinstance(v, (int, float)) for v in start + end)):
        raise EngineError("invalid_parameter", "drag 需要 from=[x,y] 与 to=[x,y]")
    duration_ms = max(100, min(int(params.get("duration_ms", 600)), 10000))
    args = ["drag", "--from", f"{int(start[0])},{int(start[1])}", "--to", f"{int(end[0])},{int(end[1])}",
            "--duration", f"{duration_ms}ms", "--foreground"]
    args += _target_args({k: params.get(k) for k in ("app", "pid", "window_id", "window_title", "window_index")})
    if params.get("modifiers"):
        args += ["--modifiers", str(params["modifiers"])]
    _visual_notify(params)
    raw = peekaboo_json(args, timeout=min(20, max(5, ctx.remaining_seconds() + 2)))
    _mark_agent_input()
    result = _brief_backend(raw)
    effect_confirmed = result.get("effect") == "confirmed"
    result.update({"method": "foreground_drag_events", "from": start, "to": end, "duration_ms": duration_ms,
                   "acted_at": iso_now(), "dispatched": True, "verified": effect_confirmed,
                   "verification": "backend_confirmed" if effect_confirmed else "dispatched_unverified"})
    return _json_safe(result, limit=5000)


def _scroll(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    _input_gate(ctx)
    direction = str(params.get("direction", "down")).lower()
    if direction not in ("up", "down", "left", "right"):
        raise EngineError("invalid_parameter", "direction 支持 up、down、left、right")
    amount = max(1, min(int(params.get("amount", 3)), 100))
    args = ["scroll", "--direction", direction, "--amount", str(amount), "--foreground"]
    args += _target_args({k: params.get(k) for k in ("app", "pid", "window_id", "window_title", "window_index")})
    raw = peekaboo_json(args, timeout=min(20, max(5, ctx.remaining_seconds() + 1)))
    _mark_agent_input()
    result = _brief_backend(raw)
    effect_confirmed = result.get("effect") == "confirmed"
    result.update({"method": "foreground_scroll", "direction": direction, "amount": amount, "acted_at": iso_now(),
                   "dispatched": True, "verified": effect_confirmed,
                   "verification": "backend_confirmed" if effect_confirmed else "dispatched_unverified"})
    return _json_safe(result, limit=5000)


def _press(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    _input_gate(ctx)
    keys = params.get("keys", params.get("key"))
    if isinstance(keys, str):
        key_list = keys.split()
    elif isinstance(keys, list) and keys and all(isinstance(item, str) and item for item in keys):
        key_list = keys
    else:
        raise EngineError("invalid_parameter", "press 需要 keys 字符串或字符串数组")
    args = ["press"] + key_list
    target_keys = ("app", "pid", "window_id", "window_title", "window_index")
    if params.get("snapshot") and not params.get("foreground", False):
        args += ["--snapshot", str(params["snapshot"])]
    else:
        # 全局快捷键前先解析并聚焦明确目标窗口，避免把按键发到用户当前前台的其他应用。
        focus = _focus_window_for_input(ctx, params)
        args += ["--foreground"]
    if params.get("delay_ms") is not None:
        args += ["--delay", f"{int(params['delay_ms'])}ms"]
    raw = peekaboo_json(args, timeout=min(25, max(5, ctx.remaining_seconds() + 1)))
    _mark_agent_input()
    result = _brief_backend(raw)
    effect_confirmed = result.get("effect") == "confirmed"
    result.update({"method": "foreground_key_events" if "--foreground" in args else "background_key_events",
                   "keys": key_list, "acted_at": iso_now(), "dispatched": True, "verified": effect_confirmed,
                   "verification": "backend_confirmed" if effect_confirmed else "dispatched_unverified"})
    return _json_safe(result, limit=5000)


def _focus_window_for_input(ctx: JobContext, params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """在发送全局按键前按新鲜窗口清单解析并验证目标窗口已获得焦点。"""
    app, wid = _normalize_app_for_window(params.get("app") or params.get("bundle_id"), params.get("window_id"))
    pid = int(params["pid"]) if params.get("pid") is not None else None
    if not app and wid is None and pid is None:
        return None
    target = _select_window(app, wid, pid)
    wid = int(target["window_id"])
    app = target.get("app") or app
    pid = target.get("pid") or pid
    args = ["window", "focus"]
    if app:
        args += ["--app", app]
    elif pid is not None:
        args += ["--pid", str(pid)]
    args += ["--window-id", str(wid), "--verify"]
    raw = peekaboo_json(args, timeout=min(15, max(5, ctx.remaining_seconds() + 1)))
    return {"window_id": wid, "app": app, "target": target, "native": _brief_backend(raw)}


def _type(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    _input_gate(ctx)
    text = params.get("text")
    if not isinstance(text, str) or not text or len(text.encode("utf-8")) > 65536 or "\0" in text:
        raise EngineError("invalid_parameter", "type 需要 1 至 65536 字节的 text")
    method = str(params.get("method", "auto")).lower()
    if method not in ("auto", "background", "foreground", "keyboard"):
        raise EngineError("invalid_parameter", "method 支持 auto、background、foreground、keyboard")
    snapshot = params.get("snapshot")
    window_id = params.get("window_id")
    app = params.get("app") or params.get("bundle_id")
    target_keys = ("app", "pid", "window_id", "window_title", "window_index")
    clear = bool(params.get("clear", False))
    verify = params.get("verify", True)
    attempted: List[Dict[str, Any]] = []
    chosen = "foreground" if method in ("foreground", "keyboard") else "background"
    delivery = "accessibility_value" if chosen == "background" else "cghid_unicode_keyboard_events"
    errors: List[str] = []
    for attempt in range(2 if method == "auto" else 1):
        _check_limits(ctx)
        try:
            if chosen == "background":
                if not app and window_id is None and not snapshot:
                    raise EngineError("invalid_parameter", "后台输入需要 app、window_id 或 snapshot")
                if not snapshot:
                    observed = _observe(ctx, {
                        "app": app, "window_id": window_id, "window_title": params.get("window_title"),
                        "window_index": params.get("window_index"),
                        "screenshot": False, "max_elements": 120,
                    }, retain=False, prefix="type-target")
                    snapshot = observed.get("snapshot_id")
                if not snapshot:
                    raise EngineError("snapshot_unavailable", "无法取得用于输入验证的新鲜控件快照")
                args = ["type", "--text", text, "--snapshot", str(snapshot)]
                if clear:
                    args += ["--clear"]
                raw = peekaboo_json(args, timeout=min(30, max(5, ctx.remaining_seconds() + 2)))
                if raw.get("effect") != "confirmed" and not params.get("accept_unverified", False):
                    raise EngineError("type_unverified", "后台输入未被控件报告为已变化", details=_brief_backend(raw))
            else:
                # 前台键入使用 Worker 原生 CGEvent Unicode 事件，避免 CLI 逐字合成对中英文混排的丢字。
                focus = _focus_window_for_input(ctx, params)
                if focus:
                    window_id = focus["window_id"]
                    app = focus.get("app") or app
                _visual_notify({**params,"app":app,"window_id":window_id})
                strict_focus = params.get("require_editable_focus")
                if strict_focus is None:
                    strict_focus = method == "auto"
                if strict_focus:
                    focus_check = _observe(ctx, {
                        "app": app, "window_id": window_id, "screenshot": False, "max_elements": 120,
                    }, retain=False, prefix="type-focus-check")
                    focused = focus_check.get("focused_element") or {}
                    role = focused.get("role") or focused.get("ax_role")
                    focused_window = focused.get("windowID", focused.get("window_id"))
                    if role not in ("AXTextField", "AXTextArea", "AXSearchField", "AXComboBox"):
                        raise EngineError(
                            "no_editable_focus",
                            "目标窗口内没有可验证的文本焦点，拒绝向不确定焦点键入",
                            details={"focused_element": focused, "window_id": window_id},
                        )
                    if window_id is not None and focused_window is not None and int(focused_window) != int(window_id):
                        raise EngineError(
                            "no_editable_focus",
                            "文本焦点属于其他窗口，拒绝向错误目标输入",
                            details={"focused_element": focused, "window_id": window_id},
                        )
                if clear:
                    peekaboo_json(["press", "cmd+a", "Delete", "--foreground"], timeout=min(12, max(5, ctx.remaining_seconds() + 1)))
                    time.sleep(0.06)
                try:
                    raw = native_call("input.type", {
                        "text": text,
                        # 自绘界面（如 Blender）对单个多字符 Unicode 事件只取一个字符；
                        # 默认逐字符派发并留出处理间隔，避免中英文混排/长命令丢字。
                        "interval_ms": max(0, min(int(params.get("interval_ms", 18)), 500)),
                        "chunk_size": max(1, min(int(params.get("chunk_size", 1)), 20)),
                    }, timeout=min(30, max(5, ctx.remaining_seconds() + 2)))
                    raw.update({"success": True, "effect": "dispatched", "focus": focus})
                    delivery = "cghid_unicode_keyboard_events"
                except EngineError as native_error:
                    if native_error.code != "not_authorized":
                        raise
                    # Worker 尚未获辅助功能授权时，使用已授权 Peekaboo 的真实 Cmd+V 键盘事件；
                    # 原剪贴板由后端恢复，随后仍由本引擎重新观察目标控件验证文本。
                    raw = dict(peekaboo_json(["paste", "--text", text, "--foreground", "--restore-delay", "350ms"],
                                             timeout=min(30, max(5, ctx.remaining_seconds() + 2)),
                                             allow_unverified=True))
                    raw.update({"success": True, "effect": "dispatched", "focus": focus,
                                "native_input_error": native_error.code})
                    delivery = "peekaboo_foreground_clipboard_paste_fallback"
            _mark_agent_input()
            brief = _brief_backend(raw)
            verification: Dict[str, Any] = {"verified": None}
            if verify:
                observed_after = _observe(ctx, {
                    "app": app, "window_id": window_id, "window_title": params.get("window_title"),
                    "window_index": params.get("window_index"),
                    "screenshot": False, "max_elements": 120,
                }, retain=False, prefix="type-verify")
                matched: Optional[Dict[str, Any]] = None
                for element in observed_after.get("elements") or []:
                    value = element.get("value")
                    if not isinstance(value, str):
                        continue
                    if (text in value) if not clear else (value == text):
                        matched = element
                        break
                if matched is None:
                    raise EngineError("type_unverified", "输入后重新观察未能在目标控件读到预期文本",
                                      details={"method": chosen, "expected_text_length": len(text), "observed_snapshot": observed_after.get("snapshot_id")})
                verification = {"verified": True, "matched_element_id": matched.get("id"), "after_value": matched.get("value"),
                                "exact_match": matched.get("value") == text}
            result = brief
            result.update({"method": delivery, "dispatched": True,
                           "requested_method": method, "text_length": len(text), "clear": clear,
                           "verification": verification, "verified": bool(verification.get("verified")) if verify else None,
                           "acted_at": iso_now()})
            return _json_safe(result, limit=8000)
        except EngineError as error:
            attempted.append({"method": chosen, "error": str(error)})
            errors.append(str(error))
            details = error.details if isinstance(error.details, dict) else {}
            backend = details.get("backend_error") if isinstance(details.get("backend_error"), dict) else {}
            dispatched = bool(backend.get("mutation_dispatched") or details.get("mutation_dispatched") or error.code == "type_unverified")
            if method == "auto" and attempt == 0 and chosen == "background" and not dispatched:
                chosen = "foreground"
                delivery = "cghid_unicode_keyboard_events"
                continue
            raise EngineError(error.code, error.message, details={"attempts": attempted, **(error.details if isinstance(error.details, dict) else {})}) from error
    raise EngineError("type_failed", "无法通过可用输入路径完成键入", details={"attempted": attempted})


def _paste(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    _input_gate(ctx)
    text = params.get("text")
    if text is not None and (not isinstance(text, str) or len(text.encode("utf-8")) > 1024 * 1024):
        raise EngineError("invalid_parameter", "paste 的 text 必须是不超过 1 MiB 的字符串")
    target_keys = ("app", "pid", "window_id", "window_title", "window_index")
    args = ["paste"]
    if text is not None:
        args += ["--text", text]
    if params.get("foreground", False):
        args += ["--foreground"]
    restore_delay = int(params.get("restore_delay_ms", 300))
    if not 0 <= restore_delay <= 10000:
        raise EngineError("invalid_parameter", "restore_delay_ms 须在 0 至 10000 之间")
    args += ["--restore-delay", f"{restore_delay}ms"]
    args += _target_args({k: params.get(k) for k in target_keys})
    raw = peekaboo_json(args, timeout=min(35, max(5, ctx.remaining_seconds() + 2)), allow_unverified=True)
    _mark_agent_input()
    result = _brief_backend(raw)
    dispatched = bool(raw.get("_dispatched_unverified") or raw.get("success")
                      or (raw.get("outcome") or {}).get("mutation_dispatched"))
    has_target = any(params.get(key) is not None for key in target_keys)
    want_verify = bool(params.get("verify", text is not None and has_target))
    if want_verify and text is not None:
        time.sleep(0.12)
        observed = _observe(ctx, {**{k: params.get(k) for k in target_keys if params.get(k) is not None},
                                 "screenshot": False, "max_elements": 120}, retain=False, prefix="paste-verify")
        matched = next((e for e in observed.get("elements") or [] if isinstance(e.get("value"), str) and text in e["value"]), None)
        if matched is None:
            raise EngineError("paste_unverified", "粘贴后未在目标控件读到预期文本；后端报告已派发，禁止盲目重试",
                              details={"dispatched": dispatched, "backend": result})
        verification = {"verified": True, "matched_element_id": matched.get("id"), "after_value": matched.get("value")}
        verified: Optional[bool] = True
    else:
        verification = {"verified": None, "reason": "未请求文本回读"}
        verified = True if result.get("effect") == "confirmed" else None
    result.update({"method": "clipboard_paste_foreground" if params.get("foreground", False) else "targeted_clipboard_paste",
                   "text_length": len(text) if text is not None else None, "acted_at": iso_now(),
                   "dispatched": dispatched, "verification": verification, "verified": verified})
    return _json_safe(result, limit=8000)


def _clipboard_get(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    raw = peekaboo_json(["clipboard", "get"], timeout=10)
    data = raw.get("data") or {}
    text = data.get("text", "")
    return {"text": text, "text_length": len(text) if isinstance(text, str) else None,
            "uti": data.get("uti"), "size": data.get("size"), "verified": True}


def _clipboard_set(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    _input_gate(ctx)
    text = params.get("text")
    if not isinstance(text, str) or len(text.encode("utf-8")) > 1024 * 1024:
        raise EngineError("invalid_parameter", "clipboard.set 需要不超过 1 MiB 的 text")
    raw = peekaboo_json(["clipboard", "set", "--text", text, "--verify"], timeout=15)
    _mark_agent_input()
    data = raw.get("data") or {}
    result = _brief_backend(raw)
    result.update({"text_length": len(text), "verified": True, "uti": data.get("uti"), "size": data.get("size")})
    return _json_safe(result, limit=3000)


def _permissions_status(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    native = native_call("permissions", {"probe": bool(params.get("probe", True))}, timeout=20)
    backend: Any = None
    try:
        raw = peekaboo_json(["permissions"], timeout=10)
        backend = raw.get("data") if isinstance(raw.get("data"), (str, dict)) else raw.get("data")
    except EngineError as error:
        backend = {"error": str(error)}
    capture={"native_worker_claimed":native.get("screen_capture"),"functional":None,"backend":None,"scope":"current_execution_path","native_worker_functional":None}
    if params.get("probe",True):
        try:
            shot=_screenshot(ctx,{"screen_index":0})
            capture.update(functional=True,backend=shot.get("backend"),probe_time=iso_now(),width=shot["width"],height=shot["height"])
            Path(shot["artifact_path"]).unlink(missing_ok=True)
        except EngineError as error:
            capture.update(functional=False,error_code=error.code,error=error.message,probe_time=iso_now())
    result = {"native_worker": native, "desktop_backend": backend, "screen_capture_status":capture, "verified": True}
    return _json_safe(result, limit=12000)


def _permissions_request(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    kind = str(params.get("kind", "all"))
    result = native_call("request_permissions", {"kind": kind}, timeout=10)
    return _json_safe(result, limit=8000)


def _permissions_open_settings(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    name = str(params.get("permission", "full_disk_access"))
    anchor = PERMISSION_SETTINGS.get(name)
    if not anchor:
        raise EngineError("invalid_parameter", f"permission 仅支持 {sorted(PERMISSION_SETTINGS)}")
    url = "x-apple.systempreferences:com.apple.preference.security?" + anchor
    result = _exec(ctx, {"argv": ["/usr/bin/open", url], "cwd": str(Path.home()), "timeout_ms": 10000})
    return {"opened": True, "permission": name, "url": url, "stdout": result.get("stdout", ""), "verified": True}


def _system_info(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    memory_total = None
    page_size = os.sysconf("SC_PAGE_SIZE")
    page_count = os.sysconf("SC_PHYS_PAGES")
    if page_size > 0 and page_count > 0:
        memory_total = page_size * page_count
    disk = shutil.disk_usage("/System/Volumes/Data")
    native = native_call("hello", timeout=5)
    session = native_call("session.status", timeout=5)
    return {
        "engine_version": ENGINE_VERSION, "native_worker": native,
        "macos": platform.mac_ver()[0], "architecture": platform.machine(),
        "machine": platform.node(), "python": platform.python_version(),
        "cpu_count": os.cpu_count(), "memory_total_bytes": memory_total,
        "disk": {"total": disk.total, "used": disk.used, "free": disk.free},
        "session": session, "control": _control_state(), "peekaboo_available": PEEKABOO.is_file(),
        "verified": True,
    }


def _wait(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    ms = int(params.get("ms", params.get("duration_ms", 1000)))
    if not 1 <= ms <= 600000:
        raise EngineError("invalid_parameter", "wait 的 ms 范围是 1 至 600000")
    deadline = time.monotonic() + ms / 1000.0
    while time.monotonic() < deadline:
        _check_limits(ctx)
        time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
    _check_limits(ctx)
    return {"waited_ms": ms, "verified": True}


def _needs_lease(action: str, params: Optional[Dict[str, Any]] = None) -> bool:
    if action in ("ax.press","ax.set","native.window.position","native.shortcut","native.click") or action in DESKTOP_INPUT_ACTIONS:
        return True
    if action == "sequence":
        steps = (params or {}).get("steps")
        return isinstance(steps, list) and any(
            isinstance(step, dict) and _needs_lease(str(step.get("action", "")), step.get("params"))
            for step in steps
        )
    return False


def _dispatch(ctx: JobContext, action: str, params: Dict[str, Any], *, inner: bool = False) -> Dict[str, Any]:
    if not isinstance(action, str) or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", action):
        raise EngineError("unknown_action", "action 必须是 1 至 64 字符的小写标识")
    if not isinstance(params, dict):
        raise EngineError("invalid_parameter", "params 必须是 JSON 对象")
    # 除窗口查询与无副作用的状态查询之外，一律使窗口缓存失效。
    if action not in ("windows.list", "control.status", "session.status", "sequence"):
        ctx.window_cache.clear()
    if action.startswith("fs."):
        return _fs_helper(ctx, params, action)
    if action in ("exec", "shell.run"):
        return _exec(ctx, params)
    if action == "system.info":
        return _system_info(ctx, params)
    if action == "session.status":
        return {**_session_status(), "verified": True}
    if action == "permissions.status":
        return _permissions_status(ctx, params)
    if action == "permissions.request":
        return _permissions_request(ctx, params)
    if action == "permissions.open_settings":
        return _permissions_open_settings(ctx, params)
    if action == "visual.status":
        mode=read_json(RUN/"visual-overlay-mode.json",{})
        return {"enabled":mode.get("enabled",True) if isinstance(mode,dict) else True,
                "socket_exists":(RUN/"visual-overlay.sock").exists(),"verified":True}
    if action == "visual.set":
        enabled=params.get("enabled")
        if type(enabled) is not bool:
            raise EngineError("invalid_parameter","enabled 必须是布尔值")
        atomic_json(RUN/"visual-overlay-mode.json",{"enabled":enabled})
        if not enabled: _visual_notify(kind="hide")
        return {"enabled":enabled,"verified":read_json(RUN/"visual-overlay-mode.json",{}).get("enabled") is enabled}
    if action == "control.status":
        return {**_control_state(), "verified": True}
    if action in ("control.takeover", "control.release", "control.estop", "control.reset_estop"):
        state=set_control(action.split(".", 1)[1], str(params.get("reason", "")))
        if not state["accepting_input"]: _visual_notify(kind="hide")
        return {**state,"verified":True}
    if action == "apps.list" and (params.get("native") is True or getattr(_native_local,"native_only",False)):
        age=params.get("max_age_ms",0)
        if type(age) is not int or not 0<=age<=150:raise EngineError("invalid_parameter","max_age_ms 必须为 0 至 150")
        r=native_call("native.apps",{"max_age_ms":age},timeout=5)
        return {**r,"success":True,"apps":[{**a,"is_active":a["frontmost"]} for a in r["apps"]]}
    if action == "clipboard.status":
        return native_call("native.clipboard.status",{},timeout=5)
    if action == "app.activate" and (params.get("native") is True or getattr(_native_local,"native_only",False)):
        _input_gate(ctx)
        target=params.get("bundle_id") or params.get("app")
        if not isinstance(target,str) or not target:raise EngineError("invalid_parameter","需要应用标识")
        rows=native_call("native.apps",{},timeout=5)["apps"]
        matches=[a for a in rows if target.casefold() in (a["bundle_id"].casefold(),a["name"].casefold()) and (params.get("pid") is None or params["pid"]==a["pid"])]
        if len(matches)!=1:raise EngineError("target_ambiguous","应用不唯一或未运行")
        a=matches[0]
        r=native_call("native.app.activate",{"pid":a["pid"],"app":a["bundle_id"]},timeout=8)
        return {**r,"app":target,"running":matches}
    if action in ("vision.observe","fusion.observe"):
        _require_gui(ctx)
        q=dict(params)
        if any(type(q.get(k)) is not int or q[k]<=0 for k in ("pid","window_id")):
            raise EngineError("invalid_parameter","需要 PID 与窗口 ID")
        return native_call(action,q,timeout=min(60,max(1,ctx.remaining_seconds())))
    if action == "native.click":
        _input_gate(ctx)
        if not ctx.lease_held:
            raise EngineError("desktop_input_busy","未取得桌面输入锁")
        q={k:params.get(k) for k in ("pid","window_id","x","y")}
        if any(type(q[k]) is not int or q[k]<=0 for k in ("pid","window_id")) or any(type(q[k]) not in (int,float) for k in ("x","y")):
            raise EngineError("invalid_parameter","需要明确窗口及点击坐标")
        r=native_call("native.click",q,timeout=min(10,max(1,ctx.remaining_seconds())))
        _mark_agent_input()
        return r
    if action == "visual.stream_probe":
        _require_gui(ctx)
        q={k:params.get(k) for k in ("pid","window_id")}
        if any(type(v) is not int or v<=0 for v in q.values()):
            raise EngineError("invalid_parameter","需要明确窗口及 PID")
        for k,default,lo,hi in (("seconds",3,1,5),("fps",30,15,60)):
            v=params.get(k,default)
            if type(v) is not int or not lo<=v<=hi:
                raise EngineError("invalid_parameter",k+" 超出验收范围")
            q[k]=v
        adaptive=params.get("adaptive",False)
        if type(adaptive) is not bool:raise EngineError("invalid_parameter","adaptive 必须为布尔值")
        q["adaptive"]=adaptive
        return native_call("stream.probe",q,timeout=min(16,max(1,ctx.remaining_seconds())))
    if action == "native.shortcut":
        _input_gate(ctx)
        if not ctx.lease_held:raise EngineError("desktop_input_busy","未取得输入锁")
        if params.get("shortcut")!="cmd+a" or type(params.get("pid")) is not int or not isinstance(params.get("window_title"),str):
            raise EngineError("invalid_parameter","当前仅验收了普通文本控件全选，需明确 PID 和窗口标题")
        r=native_call("qa.shortcut",params,timeout=min(10,max(1,ctx.remaining_seconds())))
        _mark_agent_input()
        return r
    if action == "native.window.position":
        _input_gate(ctx)
        if not ctx.lease_held:raise EngineError("desktop_input_busy","未取得输入锁")
        q=dict(params)
        if type(q.get("pid")) is not int or not isinstance(q.get("window_title"),str) or not q["window_title"]:
            raise EngineError("invalid_parameter","需要 PID 与完整窗口标题")
        _visual_notify(q)
        return native_call("native.window.position",q,timeout=8)
    if action == "apps.list":
        return _apps_list(ctx, params)
    if action == "app.launch":
        return _app_launch(ctx, params)
    if action == "app.activate":
        return _app_activate(ctx, params)
    if action == "app.quit":
        return _app_quit(ctx, params)
    if action == "windows.list" and params.get("geometry_only") is True:
        # 原生只读几何查询，保留旧的完整 AX 窗口信息路径。
        q={k:params[k] for k in ("pid","app") if params.get(k) is not None}
        if "app" not in q and params.get("bundle_id"):q["app"]=params["bundle_id"]
        if "pid" in q:
            if type(q["pid"]) is not int or q["pid"]<=0:raise EngineError("invalid_parameter","pid 无效")
        if "app" in q and (not isinstance(q["app"],str) or not q["app"]):raise EngineError("invalid_parameter","app 无效")
        return native_call("fast.windows",q,timeout=5)
    if action == "windows.list":
        # 缓存只适用于显式请求，默认仍然实时获取；绝不作为输入定位的依据。
        age = params.get("max_age_ms", 0)
        if type(age) is not int or not 0 <= age <= 2000:
            raise EngineError("invalid_parameter", "max_age_ms 必须是 0 至 2000 的整数")
        query = {k:v for k,v in params.items() if k != "max_age_ms"}
        key = json.dumps(query, sort_keys=True, ensure_ascii=False)
        cached = ctx.window_cache.get(key)
        now = time.monotonic()
        if age and cached and (now-cached[0])*1000 <= age:
            return {**cached[1], "cached": True, "cache_age_ms": round_ms(now-cached[0])}
        fresh = _windows_list(ctx, query)
        if fresh.get("verified") is True and not fresh.get("errors"):
            ctx.window_cache[key] = (time.monotonic(), fresh)
        return {**fresh, "cached": False, "cache_age_ms": 0}
    if action == "window.info":
        return _window_info(ctx, params)
    if action.startswith("window."):
        return _window_action(ctx, action, params)
    if action == "observe":
        return _observe(ctx, params)
    if action == "ui.find":
        return _ui_find(ctx, params)
    if action in ("ax.inspect","ax.press","ax.set"):
        _require_gui(ctx)
        if action!="ax.inspect":
            _input_gate(ctx)
            if not ctx.lease_held:
                raise EngineError("desktop_input_busy","未取得桌面输入锁")
        q=dict(params)
        if type(q.get("pid")) is not int or q["pid"]<=0 or not isinstance(q.get("window_title"),str) or not q["window_title"]:
            raise EngineError("invalid_parameter","必须指定 PID 与完整窗口标题")
        if action!="ax.inspect":
            _visual_notify(q)
        r=native_call(action,q,timeout=min(12,max(1,ctx.remaining_seconds())))
        if action!="ax.inspect":_mark_agent_input()
        return r
    if action == "screenshot" and (params.get("native") is True or (getattr(_native_local,"native_only",False) and params.get("native") is not False)):
        return _native_screenshot(ctx,params)
    if action == "screenshot":
        return _screenshot(ctx, params)
    if action == "click":
        return _click(ctx, params)
    if action == "drag":
        return _drag(ctx, params)
    if action == "scroll":
        return _scroll(ctx, params)
    if action == "move":
        _input_gate(ctx)
        at = params.get("at") or [params.get("x"), params.get("y")]
        if not isinstance(at, (list, tuple)) or len(at) != 2 or any(not isinstance(v, (int, float)) for v in at):
            raise EngineError("invalid_parameter", "move 需要 at=[x,y] 或 x/y")
        args = ["move", "--at", f"{int(at[0])},{int(at[1])}", "--global", "--foreground"] + _target_args({k: params.get(k) for k in ("app", "pid", "window_id", "window_title", "window_index")})
        raw = peekaboo_json(args, timeout=15)
        _mark_agent_input()
        result = _brief_backend(raw)
        effect_confirmed = result.get("effect") == "confirmed"
        result.update({"point": [int(at[0]), int(at[1])], "dispatched": True,
                       "verified": effect_confirmed,
                       "verification": "backend_confirmed" if effect_confirmed else "dispatched_unverified"})
        return result
    if action == "type":
        return _type(ctx, params)
    if action == "press":
        return _press(ctx, params)
    if action == "paste":
        return _paste(ctx, params)
    if action == "clipboard.get":
        return _clipboard_get(ctx, params)
    if action == "clipboard.set":
        return _clipboard_set(ctx, params)
    if action == "wait":
        return _wait(ctx, params)
    if action == "sequence":
        return _sequence(ctx, params)
    raise EngineError("unknown_action", f"未知通用电脑动作：{action}")


def _expect_matches(actual: Any, expected: Any, path: str = "$") -> Optional[str]:
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return f"{path} 期望对象，实际为 {type(actual).__name__}"
        for key, value in expected.items():
            if key not in actual:
                return f"{path}.{key} 不存在"
            error = _expect_matches(actual[key], value, f"{path}.{key}")
            if error:
                return error
        return None
    if isinstance(expected, list):
        if not isinstance(actual, list) or len(actual) != len(expected):
            return f"{path} 数组长度或类型不匹配"
        for index, (left, right) in enumerate(zip(actual, expected)):
            error = _expect_matches(left, right, f"{path}[{index}]")
            if error:
                return error
        return None
    if actual != expected:
        return f"{path} 期望 {expected!r}，实际 {actual!r}"
    return None


def _sequence(ctx: JobContext, params: Dict[str, Any]) -> Dict[str, Any]:
    steps = params.get("steps")
    if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_SEQUENCE_STEPS:
        raise EngineError("invalid_parameter", f"sequence 需要 1 至 {MAX_SEQUENCE_STEPS} 个步骤")
    results: List[Dict[str, Any]] = []
    all_verified = True
    for index, step in enumerate(steps):
        if not isinstance(step, dict) or not isinstance(step.get("action"), str) or not step["action"]:
            raise EngineError("invalid_parameter", f"第 {index + 1} 步缺少 action")
        if set(step) - {"action", "params", "expect", "label"}:
            raise EngineError("invalid_parameter", f"第 {index + 1} 步含有未支持字段")
        if step["action"] == "sequence":
            raise EngineError("invalid_parameter", "不支持嵌套 sequence")
        step_params = step.get("params") or {}
        if not isinstance(step_params, dict):
            raise EngineError("invalid_parameter", f"第 {index + 1} 步 params 必须是对象")
        _check_limits(ctx)
        label = str(step.get("label", step["action"]))[:100]
        write_progress(ctx.job_id, state="running", action=ctx.action, phase="sequence",
                       completed_steps=index, total_steps=len(steps), current_step=index + 1,
                       current_action=step["action"], current_label=label)
        step_started = time.monotonic()
        try:
            step_result = _dispatch(ctx, step["action"], step_params, inner=True)
            if step.get("expect") is not None:
                mismatch = _expect_matches(step_result, step["expect"])
                if mismatch:
                    raise EngineError("expectation_failed", f"第 {index + 1} 步结果不符合预期：{mismatch}", details={"step": index + 1, "expected": step["expect"]})
        except EngineError as error:
            summary = {"index": index + 1, "label": label, "action": step["action"], "ok": False,
                       "error_code": error.code, "error": error.message, "duration_ms": round_ms(time.monotonic() - step_started)}
            if error.details is not None:
                summary["details"] = _json_safe(error.details, limit=1200)
            results.append(summary)
            write_progress(ctx.job_id, state="failed", phase="sequence", completed_steps=index,
                           total_steps=len(steps), failed_step=index + 1, last_error=error.message,
                           last_error_code=error.code)
            raise EngineError(error.code, f"序列第 {index + 1} 步（{label}）失败：{error.message}",
                              status=error.status,
                              details={"completed_steps": index, "total_steps": len(steps), "failed_step": index + 1,
                                       "cause_details": error.details, "step_results": results[-20:]}) from error
        all_verified = all_verified and step_result.get("verified") is True
        summary = _json_safe(step_result, limit=4000)
        results.append({"index": index + 1, "label": label, "action": step["action"], "ok": True,
                        "duration_ms": round_ms(time.monotonic() - step_started), "result": summary})
        write_progress(ctx.job_id, state="running", phase="sequence",
                       completed_steps=index + 1, total_steps=len(steps),
                       last_action=step["action"], last_ok=True,
                       last_duration_ms=results[-1]["duration_ms"])
    return {"sequence": True, "total_steps": len(steps), "completed_steps": len(steps),
            "steps": results, "verified": all_verified}


def _run_impl(plan: Dict[str, Any], *, job_id: Optional[str] = None) -> Dict[str, Any]:
    if not isinstance(plan, dict) or plan.get("kind") != "computer":
        raise EngineError("invalid_plan", "通用引擎需要 kind=computer")
    action = plan.get("action")
    params = plan.get("params") or {}
    if not isinstance(action, str) or not isinstance(params, dict):
        raise EngineError("invalid_plan", "computer 任务需要 action 与 params 对象")
    timeout_s = plan.get("timeout_s", DEFAULT_TIMEOUT_S)
    if type(timeout_s) is not int or not 1 <= timeout_s <= MAX_TIMEOUT_S:
        raise EngineError("invalid_parameter", "timeout_s 必须是 1 至 3600 的整数")
    ctx = JobContext(str(job_id) if job_id else "", timeout_s, action)
    started = time.monotonic()
    write_progress(ctx.job_id, state="running", action=action, phase="start",
                   completed_steps=0, total_steps=len(params.get("steps") or []) if action == "sequence" else 1,
                   started_at=iso_now())
    audit_event("task.start", job_id=ctx.job_id, action=action)
    try:
        _check_limits(ctx)
        lease = desktop_input_lock() if _needs_lease(action, params) else contextlib.nullcontext()
        with lease:
            ctx.lease_held = _needs_lease(action, params)
            result = _dispatch(ctx, action, params)
        duration_ms = round_ms(time.monotonic() - started)
        write_progress(ctx.job_id, state="succeeded", action=action, completed_steps=len(params.get("steps") or []) if action == "sequence" else 1,
                       total_steps=len(params.get("steps") or []) if action == "sequence" else 1,
                       duration_ms=duration_ms, finished_at=iso_now())
        audit_event("task.finish", job_id=ctx.job_id, action=action, outcome="succeeded", duration_ms=duration_ms)
        if not isinstance(result, dict):
            result = {"result": result}
        result.setdefault("verified", True)
        result["_engine"] = {"version": ENGINE_VERSION, "job_id": ctx.job_id, "action": action, "duration_ms": duration_ms}
        return result
    except EngineError as error:
        duration_ms = round_ms(time.monotonic() - started)
        write_progress(ctx.job_id, state=error.status, action=action, last_error=error.message,
                       last_error_code=error.code, duration_ms=duration_ms, finished_at=iso_now())
        audit_event("task.finish", job_id=ctx.job_id, action=action, outcome=error.status,
                    error_code=error.code, duration_ms=duration_ms)
        raise
    except Exception as error:
        duration_ms = round_ms(time.monotonic() - started)
        wrapped = EngineError("engine_internal_error", f"通用引擎内部错误：{type(error).__name__}: {error}")
        write_progress(ctx.job_id, state="failed", action=action, last_error=wrapped.message,
                       last_error_code=wrapped.code, duration_ms=duration_ms, finished_at=iso_now())
        audit_event("task.finish", job_id=ctx.job_id, action=action, outcome="failed",
                    error_code=wrapped.code, duration_ms=duration_ms)
        raise wrapped from error


def run(plan, *, job_id=None):
    _native_local.active = True
    mode=(plan.get("params") or {}).get("backend_mode","compatible") if isinstance(plan,dict) else "compatible"
    _native_local.native_only = mode=="native_only"
    try:
        return _run_impl(plan, job_id=job_id)
    finally:
        _native_close()
        _native_local.active = False
        _native_local.native_only = False

def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print("用法：universal_engine.py '<kind=computer JSON>' [job_id]", file=sys.stderr)
        return 64
    try:
        plan = json.loads(args[0])
    except ValueError as error:
        print(f"JSON 无效：{error}", file=sys.stderr)
        return 64
    try:
        result = run(plan, job_id=args[1] if len(args) > 1 else None)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except EngineError as error:
        print(json.dumps({"ok": False, "error_code": error.code, "error": error.message,
                          "status": error.status, "details": error.details}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
