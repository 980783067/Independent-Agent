#!/usr/bin/python3
"""Client for the PC-02 authenticated standby ingress.

The bearer token is read from a mode-600 file and is never accepted on the
command line or printed. The default URL is the Mac's WireGuard address.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_URL = os.environ.get("PC02_STANDBY_URL", "")
DEFAULT_TOKEN = Path.home() / "Library/Application Support/Independent Agent Standby/bridge/ingress.token"
TERMINAL = {"succeeded", "failed", "interrupted", "cancelled", "not_found"}


def request(base: str, token: str, method: str, path: str, body: dict[str, Any] | None = None,
            *, idempotency_key: str | None = None, timeout: float = 35.0) -> tuple[int, dict[str, Any]]:
    raw = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {"Authorization": "Bearer " + token, "Accept": "application/json"}
    if raw is not None:
        headers["Content-Type"] = "application/json"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    req = urllib.request.Request(base.rstrip("/") + path, data=raw, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        try:
            payload = json.loads(error.read().decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            payload = {"error": "http_error", "status": error.code}
        return error.code, payload


def emit(status: int, payload: dict[str, Any], *, quiet: bool = False) -> None:
    if not quiet:
        print(json.dumps({"http_status": status, **payload}, ensure_ascii=False, indent=2, sort_keys=True))
    sys.stdout.flush()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--token-file", type=Path, default=DEFAULT_TOKEN)
    parser.add_argument("--timeout", type=float, default=35.0)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("health", help="heartbeat and capability/state check")
    submit = sub.add_parser("submit", help="submit one allowlisted structured V1 task")
    submit.add_argument("--request-id", help="idempotency key (16-100 letters/digits/_/-); generated if omitted")
    task_input = submit.add_mutually_exclusive_group(required=True)
    task_input.add_argument("--task-file", type=Path)
    task_input.add_argument("--task-json")
    submit.add_argument("--wait", action="store_true")
    submit.add_argument("--wait-timeout", type=float, default=90.0)
    status = sub.add_parser("status", help="query a job ID")
    status.add_argument("job_id")
    control = sub.add_parser("control", help="operator takeover/emergency controls")
    control.add_argument("action", choices=["takeover", "release", "estop", "reset_estop"])
    control.add_argument("--reason", default="")
    cancel = sub.add_parser("cancel", help="request cancellation of a running universal task")
    cancel.add_argument("job_id")
    shot = sub.add_parser("download-screenshot", help="download an authenticated screenshot artifact")
    shot.add_argument("--request-id", required=True)
    shot.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    try:
        metadata = args.token_file.lstat()
        if not args.token_file.is_file() or args.token_file.is_symlink() or (metadata.st_mode & 0o077):
            print("client: token file must be a regular owner-only file (mode 600)", file=sys.stderr)
            return 2
        token = args.token_file.read_text(encoding="utf-8").strip()
    except OSError as error:
        print("client: cannot read token file: " + type(error).__name__, file=sys.stderr)
        return 2
    if len(token) < 32:
        print("client: token file is invalid", file=sys.stderr)
        return 2
    try:
        if args.command == "health":
            code, payload = request(args.url, token, "GET", "/v1/health", timeout=args.timeout)
            emit(code, payload)
            return 0 if code == 200 else 1
        if args.command == "status":
            code, payload = request(args.url, token, "GET", "/v1/tasks/" + args.job_id, timeout=args.timeout)
            emit(code, payload)
            return 0 if code == 200 else 1
        if args.command == "control":
            body = {"action": args.action, "reason": args.reason}
            code, payload = request(args.url, token, "POST", "/v1/control", body, timeout=args.timeout)
            emit(code, payload)
            return 0 if code == 200 else 1
        if args.command == "cancel":
            code, payload = request(args.url, token, "POST", "/v1/tasks/" + args.job_id + "/cancel",
                                    timeout=args.timeout)
            emit(code, payload)
            return 0 if code == 200 else 1
        if args.command == "download-screenshot":
            if not args.request_id.isascii() or not all(c.isalnum() or c in "_-" for c in args.request_id):
                print("client: invalid request id", file=sys.stderr)
                return 2
            req = urllib.request.Request(
                args.url.rstrip("/") + "/v1/artifacts/screenshots/" + args.request_id + ".png",
                headers={"Authorization": "Bearer " + token, "Accept": "image/png"}, method="GET")
            try:
                with urllib.request.urlopen(req, timeout=args.timeout) as response:
                    raw = response.read()
                    if response.status != 200 or response.headers.get_content_type() != "image/png":
                        raise OSError("unexpected artifact response")
            except urllib.error.HTTPError as error:
                print(json.dumps({"ok": False, "http_status": error.code, "error": "artifact_download_failed"}))
                return 1
            if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
                print(json.dumps({"ok": False, "error": "not_a_png"}))
                return 1
            args.output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with args.output.open("wb") as stream:
                stream.write(raw)
            os.chmod(args.output, 0o600)
            emit(200, {"ok": True, "request_id": args.request_id, "output": str(args.output),
                       "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})
            return 0
        request_id = args.request_id or ("standby-" + time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(4))
        if args.task_file:
            raw_task = args.task_file.read_text(encoding="utf-8")
        else:
            raw_task = args.task_json
        try:
            task = json.loads(raw_task)
        except json.JSONDecodeError:
            print("client: task is not valid JSON", file=sys.stderr)
            return 2
        body = {"request_id": request_id, "task": task}
        code, payload = request(args.url, token, "POST", "/v1/tasks", body,
                                idempotency_key=request_id, timeout=args.timeout)
        if not args.wait or code not in (200, 202):
            emit(code, {**payload, "request_id": payload.get("request_id", request_id)})
            return 0 if code in (200, 202) else 1
        job_id = payload.get("job_id")
        if not isinstance(job_id, str):
            emit(code, payload)
            return 1
        deadline = time.monotonic() + args.wait_timeout
        while time.monotonic() < deadline:
            status_code, current = request(args.url, token, "GET", "/v1/tasks/" + job_id, timeout=args.timeout)
            if status_code == 200 and current.get("status") in TERMINAL:
                emit(status_code, {"request_id": request_id, "submitted_with": code,
                                   "accepted_status": payload.get("status"), **current})
                return 0 if current.get("status") == "succeeded" else 1
            time.sleep(0.5)
        emit(504, {"error": "wait_timeout", "request_id": request_id, "job_id": job_id,
                   "last_status": current.get("status") if "current" in locals() else None})
        return 1
    except urllib.error.URLError as error:
        print(json.dumps({"ok": False, "error": "connection_failed", "detail": str(error.reason)[:160]}, ensure_ascii=False))
        return 1
    except (OSError, TimeoutError) as error:
        print(json.dumps({"ok": False, "error": "client_io_error", "detail": type(error).__name__}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
