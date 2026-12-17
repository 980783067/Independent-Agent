"""Read-only MP4 transport for the direct ChatGPT connector."""
import base64
import hashlib
import json
import os
import re
import stat
from pathlib import Path

from task_plans import filename

LIMIT = 256 * 1024**2
CHUNK = 96 * 1024
URI = "ui://pc02/mp4-v2.html"
RESOURCE = {"uri": URI, "name": "PC-02 MP4", "mimeType": "text/html;profile=mcp-app"}
FIELDS = {"filename": {"type": "string", "maxLength": 120},
          "sha256": {"type": "string", "pattern": "^[0-9a-fA-F]{64}$"}}


def descriptor(name, description, fields, required, meta):
    return dict(name=name, description=description, inputSchema=dict(
        type="object", properties=fields, required=required, additionalProperties=False),
        annotations=dict(readOnlyHint=True, destructiveHint=False, openWorldHint=False),
        _meta=meta)


TOOLS = [
    descriptor("return_mp4", "Return a requested outbox MP4 unchanged to ChatGPT. Pass receipt sha256 when known. The user can receive, verify, play and optionally upload in widget V2. A manifest is not an upload receipt.",
               FIELDS, ["filename"], {"ui": {"resourceUri": URI}, "openai/outputTemplate": URI,
                                      "openai/widgetAccessible": True}),
    descriptor("read_mp4_chunk", "Read a verified MP4 segment for the attachment widget.",
               {**FIELDS, "offset": {"type": "integer", "minimum": 0}, "revision": {"type": "string"}},
               ["filename", "sha256", "offset", "revision"],
               {"ui": {"visibility": ["app"]}, "openai/visibility": "private", "openai/widgetAccessible": True})
]


def resource():
    return {**RESOURCE, "text": Path(__file__).with_name("mp4_return.html").read_text()}


def read(workspace, method, args):
    first = method == "return_mp4"
    if not isinstance(args, dict) or (set(args) not in ({"filename"}, set(FIELDS)) if first
                                     else set(args) != set(TOOLS[1]["inputSchema"]["required"])):
        raise ValueError("回传参数无效")
    name = filename(args["filename"], ".mp4")
    expected = args.get("sha256")
    if "sha256" in args and (not isinstance(expected, str) or not re.fullmatch("[a-fA-F0-9]{64}", expected)):
        raise ValueError("SHA-256 格式错误")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    root = os.open(workspace, flags)
    try:
        folder = os.open("outbox", flags, dir_fd=root)
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        finally:
            os.close(folder)
    finally:
        os.close(root)
    with os.fdopen(fd, "rb") as stream:
        def version():
            s = os.fstat(fd)
            if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1 or not 16 <= s.st_size <= LIMIT:
                raise ValueError("仅支持不超过 256 MiB 的普通 MP4 文件")
            return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns

        stamp = version()
        size = stamp[2]
        if stream.read(8)[4:] != b"ftyp":
            raise ValueError("缺少 MP4 ftyp 文件头")
        offset = args.get("offset", 0)
        if type(offset) is not int or not 0 <= offset < size or offset % CHUNK:
            raise ValueError("分块偏移无效")
        if first:
            stream.seek(0)
            digest = hashlib.sha256()
            for _ in range(0, size, 1024**2):
                digest.update(stream.read(1024**2))
            sha = digest.hexdigest()
            if expected and sha != expected.lower():
                raise ValueError("SHA-256 不匹配，已停止回传")
        else:
            sha = expected.lower()
        revision = hashlib.sha256(repr((name, stamp, sha)).encode()).hexdigest()
        if not first and args["revision"] != revision:
            raise ValueError("文件已变更，请重新发起回传")
        stream.seek(offset)
        data = stream.read(CHUNK)
        if version() != stamp or len(data) != min(CHUNK, size - offset):
            raise ValueError("回传期间文件发生变更")
    info = dict(filename=name, size=size, sha256=sha, offset=offset, revision=revision,
                mime_type="video/mp4", chunk_size=CHUNK, status="source_ready")
    return {"structuredContent": info, "content": [{"type": "text", "text": json.dumps(info, ensure_ascii=False)}],
            "_meta": {"mp4": base64.b64encode(data).decode("ascii")}}


def compatibility(workspace, args):
    """Explicit synchronous binary response for older MCP clients."""
    if not isinstance(args, dict) or not isinstance(args.get("goal"), str):
        return None
    goal = args["goal"]
    if not goal.lstrip().startswith("{") or len(goal.encode()) > 1500:
        return None
    try:
        plan = json.loads(goal)
    except ValueError:
        return None
    if not isinstance(plan, dict) or plan.pop("kind", None) != "return-mp4":
        return None
    if (set(args) != {"goal", "request_id"} or not isinstance(args["request_id"], str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{16,100}", args["request_id"])):
        raise ValueError("请求 ID 无效")
    method = "read_mp4_chunk" if "revision" in plan else "return_mp4"
    result = read(workspace, method, plan)
    info = result["structuredContent"]
    whole = info["size"] <= CHUNK
    suffix = ".mp4" if whole else ".part"
    result["content"].append({"type": "resource", "resource": {
        "uri": f"pc02://outbox/{info['sha256']}/{info['offset']}{suffix}",
        "mimeType": "video/mp4" if whole else "application/octet-stream",
        "blob": result.pop("_meta")["mp4"]}})
    return result
