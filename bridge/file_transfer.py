"""Receive authorized file inputs into the local workspace inbox."""
import base64
import binascii
import hashlib
import http.client
import os
import re
import tempfile
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

MAX_UPLOAD = 256 * 1024**2
MAX_INLINE = 64 * 1024
BLOCK_SIZE = 256 * 1024
DOWNLOAD_SECONDS = 240
SOURCE_FIELDS = ("file", "url", "data_base64")


def checked_url(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 8192 or not value.isascii() or any(
        ord(character) <= 32 or ord(character) >= 127 or character == "\\" for character in value
    ):
        raise ValueError("文件下载地址格式无效")
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        port = parsed.port
    except ValueError as error:
        raise ValueError("文件下载地址格式无效") from error
    approved_host = host == "cdn.openai.com" or host.endswith(".oaiusercontent.com")
    if host == "oaisdmntprcentralus.blob.core.windows.net":
        query = parse_qs(parsed.query)
        approved_host = bool(query.get("sig") and "r" in query.get("sp", [""])[0])
    elif host in ("chatgpt.com", "chat.openai.com") and parsed.path == "/backend-api/estuary/content":
        query = parse_qs(parsed.query)
        approved_host = bool(query.get("id") and query.get("sig"))
    if (parsed.scheme != "https" or not parsed.path or parsed.username is not None
            or parsed.password is not None or port not in (None, 443) or parsed.fragment
            or not approved_host):
        description = host if re.fullmatch(r"[a-z0-9.-]{1,253}", host) else "无 HTTPS 主机"
        raise ValueError(f"文件下载不接受该 OpenAI 文件地址来源（{description}）")
    return value


class FileRedirects(HTTPRedirectHandler):
    max_redirections = 4
    max_repeats = 1

    def redirect_request(self, request, fp, code, message, headers, target):
        return super().redirect_request(request, fp, code, message, headers, checked_url(target))


def decode_inline(value):
    if not isinstance(value, str) or len(value) > (MAX_INLINE + 2) // 3 * 4:
        raise ValueError("内联文件超过允许大小")
    try:
        data = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error) as error:
        raise ValueError("内联文件须为标准 Base64") from error
    if len(data) > MAX_INLINE:
        raise ValueError("内联文件超过允许大小")
    return data


def attachment_field(file, key, alternate):
    return file.get(key, file.get(alternate))


def validate_upload(plan, validate_name):
    sources = set(SOURCE_FIELDS) & plan.keys()
    if len(sources) != 1:
        raise ValueError("上传任务需要一个文件引用、下载地址或 Base64 数据")
    name = plan.get("filename")
    if "file" in plan:
        file = plan["file"]
        if not isinstance(file, dict):
            raise ValueError("ChatGPT 传入的文件引用不是对象")
        file_id = attachment_field(file, "file_id", "fileId")
        url = attachment_field(file, "download_url", "downloadUrl")
        if not isinstance(file_id, str) or not 1 <= len(file_id) <= 4096 or any(ord(c) < 32 for c in file_id):
            raise ValueError("ChatGPT 文件引用缺少有效的 file_id 或 fileId")
        if not isinstance(url, str) or not url:
            raise ValueError("ChatGPT 文件引用缺少 download_url 或 downloadUrl")
        checked_url(url)
        if name is None:
            name = attachment_field(file, "file_name", "fileName")
    elif "url" in plan:
        checked_url(plan["url"])
    else:
        decode_inline(plan["data_base64"])
    validate_name(name)
    if "sha256" in plan and (not isinstance(plan["sha256"], str) or not re.fullmatch(r"[a-f0-9]{64}", plan["sha256"])):
        raise ValueError("文件 SHA-256 须为 64 位小写十六进制")
    if "size" in plan and (type(plan["size"]) is not int or not 0 <= plan["size"] <= MAX_UPLOAD):
        raise ValueError("文件大小超出允许范围")


def download_file(url, limit, write):
    opener = build_opener(ProxyHandler({}), FileRedirects())
    deadline = time.monotonic() + DOWNLOAD_SECONDS
    try:
        with opener.open(Request(checked_url(url), headers={"Accept-Encoding": "identity"}), timeout=15) as response:
            if response.status != 200 or response.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise ValueError("文件来源未返回完整的原始文件")
            value = response.headers.get("Content-Length")
            expected = None
            if value is not None:
                if not value.isdecimal() or int(value) > limit:
                    raise ValueError("文件来源声明的大小超出允许范围")
                expected = int(value)
            received = 0
            while True:
                if time.monotonic() >= deadline:
                    raise ValueError("获取远程文件超时")
                block = response.read1(BLOCK_SIZE)
                if not block:
                    break
                write(block)
                received += len(block)
            if expected is not None and received != expected:
                raise ValueError("收到的文件字节数与来源声明不符")
    except HTTPError as error:
        raise ValueError(f"文件来源返回 HTTP {error.code}，如链接已过期请重新选择文件") from None
    except (URLError, http.client.HTTPException, TimeoutError) as error:
        raise ValueError("无法下载文件，请检查链接有效期和 PC-02 网络") from None


def transfer_file(root, plan, inbox, publish):
    file = plan.get("file", {})
    name = plan.get("filename") or attachment_field(file, "file_name", "fileName")
    destination = inbox / name
    if os.path.lexists(destination):
        raise ValueError(f"收件箱已存在同名文件：{name}")
    limit = plan.get("size", MAX_UPLOAD)
    checksum = hashlib.sha256()
    size = 0
    with tempfile.TemporaryDirectory(dir=root / "tmp", prefix="incoming-") as temp:
        staged = Path(temp) / "file"
        with staged.open("xb") as target:
            def write(chunk):
                nonlocal size
                size += len(chunk)
                if size > limit:
                    raise ValueError("文件超过声明大小或上传上限")
                target.write(chunk)
                checksum.update(chunk)

            if "data_base64" in plan:
                write(decode_inline(plan["data_base64"]))
            else:
                url = plan.get("url") or attachment_field(file, "download_url", "downloadUrl")
                download_file(url, limit, write)
            sha256 = checksum.hexdigest()
            if "size" in plan and size != plan["size"]:
                raise ValueError("实际文件大小与声明不符")
            if "sha256" in plan and sha256 != plan["sha256"]:
                raise ValueError("收到的文件 SHA-256 与声明不符")
            target.flush()
            os.fsync(target.fileno())
        publish(staged, destination)
    return {"file": name, "area": "inbox", "bytes": size, "sha256": sha256}
