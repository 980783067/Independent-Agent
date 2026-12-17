#!/usr/bin/python3
"""Authenticated, scope-limited task ingress for the existing PC-02 V1 executor.

This process is transport/control glue only. It does not implement desktop
automation: every task is submitted to the existing mcp_bridge.py interface.
Bind it only to the WireGuard address (127.0.0.1); never forward this port
directly to the public Internet without a TLS-terminating authenticated relay.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import shlex
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from collections import defaultdict, deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

os.umask(0o077)

SERVICE = "pc02-standby-mac-ingress"
VERSION = "1.1"
DEVICE = "PC-02"
DEFAULT_PORT = 8797
MAX_BODY = 120 * 1024
MAX_ATTEMPTS_PER_MINUTE = 8
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{16,100}$")
JOB_ID_RE = re.compile(r"^[a-f0-9]{32}$")

# Deliberately excludes raw shell, codex, javascript, software installation,
# cleanup, system settings, media/rendering and tunnel restart.
STRUCTURED_TASK_KINDS = frozenset(
    {
        "calculator",
        "calculator_to_textedit",
        "textedit",
        "write-text",
        "read-text",
        "copy-file",
        "list-files",
        "upload-file",
        "desktop-flow",
        "desktop",
        "computer",
    }
)
# Narrow, parameter-validated desktop primitives implemented by the original
# V1 DIRECT shell executor with existing system/project binaries.
DESKTOP_TASK_KINDS = frozenset({"screenshot", "mouse-click", "mouse-drag", "keyboard-text"})
ALLOWED_TASK_KINDS = STRUCTURED_TASK_KINDS | DESKTOP_TASK_KINDS
MOUSE_TARGET_APPS = frozenset({"com.apple.calculator", "com.apple.TextEdit", "com.apple.finder"})
PEEKABOO = (Path.home() / "Library/Application Support/Independent Agent V1/workspace/"
            "visual-tools-1215/peek-staging/peekaboo-macos-arm64/peekaboo")


class BridgeError(Exception):
    """The existing MCP bridge rejected a request or was unavailable."""

    def __init__(self, message: str, *, rejected: bool = False):
        super().__init__(message)
        self.rejected = rejected


def iso_now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def atomic_json(path: Path, value: Any) -> None:
    temporary = path.with_name(path.name + "." + secrets.token_hex(6) + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def canonical_task_digest(task: dict[str, Any]) -> str:
    raw = json.dumps(task, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def is_screenshot_entry(entry: Any) -> bool:
    return isinstance(entry, dict) and (
        entry.get("kind") == "screenshot"
        or (entry.get("kind") == "computer" and entry.get("action") == "screenshot")
    )


def call_v1(bridge: Path, tool: str, arguments: dict[str, Any], *, timeout: float = 30.0) -> dict[str, Any]:
    """Exchange one JSON-RPC tools/call with the original V1 stdio bridge."""
    messages = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": SERVICE, "version": VERSION},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
    ]
    payload = "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in messages)
    environment = os.environ.copy()
    environment.setdefault("HOME", str(Path.home()))
    try:
        completed = subprocess.run(
            ["/usr/bin/python3", str(bridge), "--chatgpt"],
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(bridge.parent),
            env=environment,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise BridgeError("original V1 bridge unavailable: " + type(error).__name__) from error
    responses = []
    for line in completed.stdout.splitlines():
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(message, dict) and message.get("id") == 2:
            responses.append(message)
    if not responses:
        detail = completed.stderr.strip().splitlines()[-1:] or ["no response"]
        raise BridgeError("original V1 bridge returned no tools/call response: " + detail[0][:160])
    response = responses[0]
    if "error" in response:
        message = (response.get("error") or {}).get("message", "JSON-RPC error")
        raise BridgeError(str(message)[:300], rejected=True)
    result = response.get("result") or {}
    content = result.get("content") or []
    text = content[0].get("text", "") if content and isinstance(content[0], dict) else ""
    if result.get("isError"):
        raise BridgeError(text[:300] or "V1 bridge rejected the request", rejected=True)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as error:
        raise BridgeError("V1 bridge returned non-JSON content") from error
    if not isinstance(parsed, dict):
        raise BridgeError("V1 bridge returned an unexpected payload")
    return parsed


class GatewayState:
    def __init__(self, state_dir: Path):
        self.state_dir = state_dir
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.control_path = state_dir / "control.json"
        self.requests_path = state_dir / "requests.json"
        self.audit_path = state_dir / "audit.log"
        self.health_path = state_dir / "health.json"
        self.screenshot_dir = state_dir / "artifacts" / "screenshots"
        self.screenshot_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.screenshot_dir, 0o700)
        self.lock = threading.RLock()
        self.started_at = time.time()
        self.last_heartbeat_at: float | None = None
        self.control = self._load_control()
        self.requests = self._load_requests()

    def screenshot_path(self, request_id: str) -> Path:
        if not REQUEST_ID_RE.fullmatch(request_id):
            raise ValueError("invalid screenshot request id")
        return self.screenshot_dir / (request_id + ".png")

    def translate_task(self, request_id: str, task: dict[str, Any]) -> dict[str, Any]:
        """Translate a narrow desktop primitive to the original V1 shell task.

        Raw shell remains rejected by the HTTP layer. Only fixed command shapes
        built here, with validated integer geometry and safe request IDs, reach
        the already-authorized V1 DIRECT shell executor.
        """
        kind = task.get("kind")
        if kind == "computer":
            action = task.get("action")
            if not isinstance(action, str) or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", action):
                raise ValueError("invalid computer action")
            translated = json.loads(json.dumps(task, ensure_ascii=False))
            if set(translated) - {"kind", "action", "params", "timeout_s"}:
                raise ValueError("computer accepts kind, action, optional params and timeout_s")
            params = translated.get("params", {})
            if not isinstance(params, dict):
                raise ValueError("computer params must be an object")
            if action == "screenshot":
                if "path" in params:
                    raise ValueError("screenshot path is managed by the authenticated gateway")
                params = dict(params)
                params["path"] = str(self.screenshot_path(request_id))
                translated["params"] = params
            return translated
        if kind == "screenshot":
            if not {"kind"} <= set(task) <= {"kind", "window_id"}:
                raise ValueError("screenshot accepts kind and optional integer window_id")
            params: dict[str, Any] = {"path": str(self.screenshot_path(request_id))}
            if "window_id" in task:
                window_id = task["window_id"]
                if type(window_id) is not int or not 1 <= window_id <= 1_000_000:
                    raise ValueError("screenshot window_id out of range")
                params["window_id"] = window_id
            return {"kind": "computer", "action": "screenshot", "params": params, "timeout_s": 30}
        if kind in STRUCTURED_TASK_KINDS:
            return task
        if kind == "keyboard-text":
            w,t=task.get("window_id"),task.get("text")
            if set(task)!={"kind","window_id","text"} or type(w) is not int or not 1<=w<=999999 or not isinstance(t,str) or not 1<=len(t)<=120 or not t.isprintable() or chr(92) in t:
                raise ValueError("invalid keyboard-text")
            return {"kind": "computer", "action": "type", "params": {
                "window_id": w, "text": t, "clear": True, "method": "auto"}, "timeout_s": 30}
        if kind in ("mouse-click", "mouse-drag"):
            if not PEEKABOO.is_file() or not os.access(PEEKABOO, os.X_OK):
                raise ValueError("existing peekaboo helper is unavailable")
            tool = shlex.quote(str(PEEKABOO))
            target_app = task.get("app")
            if target_app is not None and target_app not in MOUSE_TARGET_APPS:
                raise ValueError("mouse target app is not allowlisted")
            app_flag = (" --app " + shlex.quote(target_app)) if target_app else ""
            if kind == "mouse-click":
                if not {"kind", "x", "y"} <= set(task) <= {"kind", "x", "y", "app"}:
                    raise ValueError("mouse-click requires x, y and optional allowlisted app")
                x, y = task.get("x"), task.get("y")
                if type(x) is not int or type(y) is not int or not (0 <= x <= 10000 and 0 <= y <= 10000):
                    raise ValueError("mouse-click coordinates out of range")
                params = {"x": x, "y": y, "foreground": True}
                if target_app:
                    params["app"] = target_app
                return {"kind": "computer", "action": "click", "params": params, "timeout_s": 25}
            else:
                if not {"kind", "from", "to"} <= set(task) <= {"kind", "from", "to", "duration_ms", "app"}:
                    raise ValueError("mouse-drag accepts kind, from, to, optional duration_ms and allowlisted app")
                start, end = task.get("from"), task.get("to")
                duration = task.get("duration_ms", 800)
                if (not isinstance(start, list) or not isinstance(end, list) or len(start) != 2 or len(end) != 2
                        or any(type(value) is not int or not 0 <= value <= 10000 for value in start + end)):
                    raise ValueError("mouse-drag endpoints must be [x, y] integer pairs")
                if type(duration) is not int or not 200 <= duration <= 5000:
                    raise ValueError("mouse-drag duration_ms must be 200..5000")
                params = {"from": start, "to": end, "duration_ms": duration}
                if target_app:
                    params["app"] = target_app
                return {"kind": "computer", "action": "drag", "params": params, "timeout_s": 25}
        raise ValueError("unsupported task kind")

    def request_for_job(self, job_id: str) -> dict[str, Any] | None:
        for request_id, entry in self.requests.items():
            if isinstance(entry, dict) and entry.get("job_id") == job_id:
                return {"request_id": request_id, **entry}
        return None

    def _load_control(self) -> dict[str, Any]:
        default = {
            "manual_takeover": False,
            "emergency_stop": False,
            "reason": "",
            "updated_at": None,
        }
        try:
            value = json.loads(self.control_path.read_text(encoding="utf-8"))
            if isinstance(value, dict):
                for key in ("manual_takeover", "emergency_stop"):
                    default[key] = bool(value.get(key, False))
                default["reason"] = str(value.get("reason", ""))[:200]
                default["updated_at"] = value.get("updated_at")
        except (FileNotFoundError, OSError, ValueError):
            pass
        return default

    def _load_requests(self) -> dict[str, Any]:
        try:
            value = json.loads(self.requests_path.read_text(encoding="utf-8"))
            if isinstance(value, dict):
                return value
        except (FileNotFoundError, OSError, ValueError):
            pass
        return {}

    def audit(self, event: str, **fields: Any) -> None:
        record = {"at": iso_now(), "timestamp": time.time(), "event": event}
        for key, value in fields.items():
            if value is not None:
                record[key] = str(value)[:300] if not isinstance(value, (int, float, bool)) else value
        line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
        with self.lock:
            fd = os.open(self.audit_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, line.encode("utf-8"))
            finally:
                os.close(fd)

    def accepting(self) -> tuple[bool, str]:
        if self.control["emergency_stop"]:
            return False, "emergency_stop"
        if self.control["manual_takeover"]:
            return False, "manual_takeover"
        return True, "accepting"

    def save_control(self) -> None:
        atomic_json(self.control_path, self.control)

    def change_control(self, action: str, reason: str) -> dict[str, Any]:
        with self.lock:
            if action in ("takeover", "pause"):
                self.control["manual_takeover"] = True
            elif action in ("release", "resume"):
                self.control["manual_takeover"] = False
            elif action == "estop":
                self.control["emergency_stop"] = True
            elif action == "reset_estop":
                self.control["emergency_stop"] = False
            else:
                raise ValueError("unsupported control action")
            self.control["reason"] = reason
            self.control["updated_at"] = iso_now()
            self.save_control()
            self.audit("control." + action, reason=reason, manual_takeover=self.control["manual_takeover"],
                       emergency_stop=self.control["emergency_stop"])
            return dict(self.control)

    def health(self, extra: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            self.last_heartbeat_at = time.time()
            accepting, reason = self.accepting()
            result = {
                "ok": True,
                "service": SERVICE,
                "version": VERSION,
                "device": DEVICE,
                "pid": os.getpid(),
                "time": iso_now(),
                "heartbeat_at": self.last_heartbeat_at,
                "uptime_s": round(time.time() - self.started_at, 3),
                "accepting": accepting,
                "state_reason": reason,
                "manual_takeover": self.control["manual_takeover"],
                "emergency_stop": self.control["emergency_stop"],
                "control_reason": self.control["reason"],
                "control_updated_at": self.control["updated_at"],
                "allowed_task_kinds": sorted(ALLOWED_TASK_KINDS),
                "submission_count": len(self.requests),
                **extra,
            }
            try:
                atomic_json(self.health_path, result)
            except OSError:
                pass
            return result

    def submit(self, bridge: Path, request_id: str, task: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        digest = canonical_task_digest(task)
        kind = task.get("kind")
        with self.lock:
            accepting, reason = self.accepting()
            if not accepting:
                self.audit("task.blocked", request_id=request_id, kind=kind, outcome=reason)
                return 423, {"error": "not_accepting_tasks", "state": reason}
            previous = self.requests.get(request_id)
            if isinstance(previous, dict):
                if previous.get("task_sha256") != digest:
                    self.audit("task.conflict", request_id=request_id, kind=kind, outcome="digest_mismatch")
                    return 409, {"error": "request_id_conflict", "request_id": request_id}
                job_id = previous.get("job_id")
                if not isinstance(job_id, str) or not JOB_ID_RE.fullmatch(job_id):
                    return 500, {"error": "corrupt_request_index"}
                try:
                    current = call_v1(bridge, "pc02_job_status", {"job_id": job_id})
                except BridgeError as error:
                    self.audit("task.status_error", request_id=request_id, job_id=job_id, error=str(error))
                    return 502, {"error": "executor_status_unavailable"}
                self.audit("task.duplicate", request_id=request_id, job_id=job_id, kind=kind,
                           outcome=current.get("status"))
                duplicate_payload = {"device": DEVICE, "request_id": request_id, "job_id": job_id,
                                     "duplicate": True, **current}
                if kind == "screenshot" or (kind == "computer" and task.get("action") == "screenshot"):
                    duplicate_payload["artifact_path"] = "/v1/artifacts/screenshots/" + request_id + ".png"
                return 200, duplicate_payload
            try:
                translated = self.translate_task(request_id, task)
            except ValueError as error:
                self.audit("task.invalid_desktop_parameters", request_id=request_id, kind=kind, error=str(error))
                return 400, {"error": "invalid_task_parameters", "detail": str(error)}
            try:
                result = call_v1(bridge, "submit_pc02_task", {"request_id": request_id, "task": translated})
            except BridgeError as error:
                code = 400 if error.rejected else 502
                self.audit("task.rejected" if error.rejected else "task.executor_error", request_id=request_id,
                           kind=kind, error=str(error))
                return code, {"error": "task_rejected" if error.rejected else "executor_unavailable", "detail": str(error)}
            job_id = result.get("job_id")
            if not isinstance(job_id, str) or not JOB_ID_RE.fullmatch(job_id):
                self.audit("task.bad_receipt", request_id=request_id, kind=kind, outcome="invalid_job_id")
                return 502, {"error": "invalid_executor_receipt"}
            self.requests[request_id] = {
                "job_id": job_id,
                "task_sha256": digest,
                "kind": kind,
                "action": task.get("action") if kind == "computer" else None,
                "submitted_at": time.time(),
            }
            atomic_json(self.requests_path, self.requests)
            self.audit("task.submitted", request_id=request_id, job_id=job_id, kind=kind,
                       outcome=result.get("status"))
            accepted = {"device": DEVICE, "request_id": request_id, "duplicate": False, **result}
            if kind == "screenshot" or (kind == "computer" and task.get("action") == "screenshot"):
                accepted["artifact_path"] = "/v1/artifacts/screenshots/" + request_id + ".png"
            return 202, accepted


class BridgeHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], handler: type, *, bridge: Path, gateway: GatewayState,
                 token: str, bind_host: str):
        self.bridge = bridge
        self.gateway = gateway
        self.auth_token = token
        self.bind_host = bind_host
        self.auth_lock = threading.Lock()
        self.failed_attempts: dict[str, deque[float]] = defaultdict(deque)
        super().__init__(address, handler)


class Handler(BaseHTTPRequestHandler):
    server_version = "pc02-standby/1.0"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    @property
    def app(self) -> BridgeHTTPServer:
        return self.server  # type: ignore[return-value]

    def log_message(self, fmt: str, *args: Any) -> None:
        # Never use the default access log: request lines can contain job IDs.
        return

    def _send(self, status: int, value: dict[str, Any], *, headers: dict[str, str] | None = None) -> None:
        raw = (json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        self._send_bytes(status, raw, "application/json; charset=utf-8", headers=headers)

    def _send_bytes(self, status: int, raw: bytes, content_type: str, *,
                    headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        if headers:
            for key, item in headers.items():
                self.send_header(key, item)
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass
        self.close_connection = True

    def _error(self, status: int, code: str, *, headers: dict[str, str] | None = None, **extra: Any) -> None:
        self._send(status, {"ok": False, "error": code, **extra}, headers=headers)

    def _authorized(self) -> bool:
        peer = self.client_address[0] if self.client_address else "unknown"
        now = time.time()
        with self.app.auth_lock:
            recent = self.app.failed_attempts[peer]
            while recent and now - recent[0] > 60:
                recent.popleft()
            if len(recent) >= MAX_ATTEMPTS_PER_MINUTE:
                self.app.gateway.audit("auth.rate_limited", remote=peer)
                self._error(429, "auth_rate_limited", headers={"Retry-After": "60"})
                return False
        authorization = self.headers.get("Authorization", "")
        supplied = authorization[7:] if authorization.startswith("Bearer ") else ""
        valid = bool(supplied) and hmac.compare_digest(supplied.encode("utf-8"), self.app.auth_token.encode("utf-8"))
        if not valid:
            with self.app.auth_lock:
                self.app.failed_attempts[peer].append(now)
            self.app.gateway.audit("auth.failed", remote=peer)
            self._error(401, "unauthorized", headers={"WWW-Authenticate": "Bearer"})
            return False
        with self.app.auth_lock:
            self.app.failed_attempts[peer].clear()
        return True

    def _read_json(self) -> dict[str, Any] | None:
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            self._error(411, "content_length_required")
            return None
        try:
            length = int(length_header)
        except ValueError:
            self._error(400, "invalid_content_length")
            return None
        if length < 0 or length > MAX_BODY:
            self._error(413, "request_too_large", max_bytes=MAX_BODY)
            return None
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            self._error(415, "application_json_required")
            return None
        raw = self.rfile.read(length)
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._error(400, "invalid_json")
            return None
        if not isinstance(value, dict):
            self._error(400, "json_object_required")
            return None
        return value

    def do_GET(self) -> None:
        path = urllib.parse.urlsplit(self.path).path.rstrip("/") or "/"
        if path == "/healthz" and not self.headers.get("Authorization"):
            # Liveness contains no control data and requires no authentication.
            self._send(200, {"ok": True, "service": SERVICE})
            return
        if not self._authorized():
            return
        if path == "/v1/health":
            extra = {"wireguard_bind": self.app.bind_host, "port": self.app.server_address[1],
                     "transport": "WireGuard-only bind; bearer token required"}
            self._send(200, self.app.gateway.health(extra))
            return
        artifact = re.fullmatch(r"/v1/artifacts/screenshots/([A-Za-z0-9_-]{16,100})\.png", path)
        if artifact:
            request_id = artifact.group(1)
            with self.app.gateway.lock:
                entry = self.app.gateway.requests.get(request_id)
            if not is_screenshot_entry(entry):
                self._error(404, "artifact_not_found")
                return
            candidate = self.app.gateway.screenshot_path(request_id)
            try:
                metadata = candidate.lstat()
                if not candidate.is_file() or candidate.is_symlink() or metadata.st_size > 32 * 1024 * 1024:
                    raise FileNotFoundError
                raw = candidate.read_bytes()
            except OSError:
                self._error(404, "artifact_not_ready")
                return
            self._send_bytes(200, raw, "image/png")
            return
        match = re.fullmatch(r"/v1/tasks/([^/]+)", path)
        if match:
            job_id = urllib.parse.unquote(match.group(1))
            if not JOB_ID_RE.fullmatch(job_id):
                self._error(400, "invalid_job_id")
                return
            try:
                status = call_v1(self.app.bridge, "pc02_job_status", {"job_id": job_id})
            except BridgeError as error:
                self._error(502, "executor_status_unavailable", detail=str(error))
                return
            with self.app.gateway.lock:
                entry = self.app.gateway.request_for_job(job_id)
            if is_screenshot_entry(entry):
                status["artifact_path"] = "/v1/artifacts/screenshots/" + entry["request_id"] + ".png"
            code = 404 if status.get("status") == "not_found" else 200
            self._send(code, {"ok": code == 200, "device": DEVICE, "job_id": job_id, **status})
            return
        if path == "/v1/tasks":
            self._error(405, "method_not_allowed")
            return
        self._error(404, "not_found")

    def do_POST(self) -> None:
        path = urllib.parse.urlsplit(self.path).path.rstrip("/") or "/"
        if not self._authorized():
            return
        cancel_match = re.fullmatch(r"/v1/tasks/([a-f0-9]{32})/cancel", path)
        if cancel_match:
            job_id = cancel_match.group(1)
            with self.app.gateway.lock:
                entry = self.app.gateway.request_for_job(job_id)
            if entry is None:
                self._error(404, "task_not_found")
                return
            try:
                cancelled = call_v1(self.app.bridge, "pc02_cancel_job", {"job_id": job_id})
            except BridgeError as error:
                self._error(502, "executor_unavailable", detail=str(error))
                return
            self.app.gateway.audit("task.cancel_requested", request_id=entry.get("request_id"),
                                   job_id=job_id, kind=entry.get("kind"))
            self._send(200, {"ok": True, "device": DEVICE, "job_id": job_id,
                             "cancel_requested": True,
                             "detail": cancelled})
            return
        if path == "/v1/tasks":
            body = self._read_json()
            if body is None:
                return
            if set(body) != {"request_id", "task"}:
                self._error(400, "task_requires_request_id_and_task")
                return
            request_id, task = body.get("request_id"), body.get("task")
            if not isinstance(request_id, str) or not REQUEST_ID_RE.fullmatch(request_id):
                self._error(400, "invalid_request_id")
                return
            idem = self.headers.get("Idempotency-Key")
            if idem is not None and not hmac.compare_digest(idem, request_id):
                self._error(400, "idempotency_key_mismatch")
                return
            if not isinstance(task, dict):
                self._error(400, "task_object_required")
                return
            kind = task.get("kind")
            if not isinstance(kind, str) or kind not in ALLOWED_TASK_KINDS:
                self.app.gateway.audit("task.out_of_scope", request_id=request_id, kind=kind)
                self._error(403, "task_kind_out_of_scope", allowed=sorted(ALLOWED_TASK_KINDS))
                return
            code, result = self.app.gateway.submit(self.app.bridge, request_id, task)
            self._send(code, result)
            return
        if path == "/v1/control":
            body = self._read_json()
            if body is None:
                return
            if set(body) - {"action", "reason"} or not isinstance(body.get("action"), str):
                self._error(400, "control_requires_action")
                return
            reason = body.get("reason", "")
            if not isinstance(reason, str) or len(reason) > 200 or any(ord(c) < 32 for c in reason):
                self._error(400, "invalid_reason")
                return
            try:
                control = self.app.gateway.change_control(body["action"], reason)
            except ValueError as error:
                self._error(400, str(error))
                return
            accepting, state_reason = self.app.gateway.accepting()
            self._send(200, {"ok": True, "accepting": accepting, "state_reason": state_reason, **control})
            return
        self._error(404, "not_found")


def load_or_create_token(path: Path) -> str:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        token = secrets.token_urlsafe(32)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(token + "\n")
        return token
    if not path.is_file() or path.is_symlink() or (metadata.st_mode & 0o077):
        raise RuntimeError("token file must be a regular file readable only by owner (mode 600)")
    token = path.read_text(encoding="utf-8").strip()
    if len(token) < 32:
        raise RuntimeError("existing token is shorter than 32 characters")
    return token


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default=os.environ.get("PC02_STANDBY_HOST", "127.0.0.1"),
                        help="bind address; default: loopback only")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PC02_STANDBY_PORT", str(DEFAULT_PORT))))
    parser.add_argument("--state-dir", type=Path,
                        default=Path.home() / "Library/Application Support/Independent Agent Standby/bridge")
    parser.add_argument("--token-file", type=Path, default=None)
    parser.add_argument("--v1-bridge", type=Path,
                        default=Path.home() / "Library/Application Support/Independent Agent V1/mcp_bridge.py")
    parser.add_argument("--print-token-file", action="store_true", help="print only the token file path, never the token")
    args = parser.parse_args()
    token_file = args.token_file or (args.state_dir / "ingress.token")
    if not args.v1_bridge.is_file():
        print("original V1 mcp_bridge.py not found", file=sys.stderr)
        return 2
    if args.host not in ("127.0.0.1", "::1", "localhost"):
        print("refusing non-private bind address: use 127.0.0.1 or loopback for isolated tests", file=sys.stderr)
        return 2
    token = load_or_create_token(token_file)
    gateway = GatewayState(args.state_dir)
    try:
        server = BridgeHTTPServer((args.host, args.port), Handler, bridge=args.v1_bridge, gateway=gateway,
                                  token=token, bind_host=args.host)
    except OSError as error:
        print("cannot bind %s:%s: %s" % (args.host, args.port, error), file=sys.stderr)
        return 1
    atomic_json(args.state_dir / "server.json", {
        "service": SERVICE, "version": VERSION, "pid": os.getpid(), "host": args.host,
        "port": server.server_address[1], "started_at": iso_now(), "token_file": str(token_file),
    })
    if args.print_token_file:
        print(token_file)
    print("%s %s listening on %s:%s" % (SERVICE, VERSION, args.host, server.server_address[1]), flush=True)
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        gateway.audit("service.stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
