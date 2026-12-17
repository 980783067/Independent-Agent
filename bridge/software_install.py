"""Install macOS applications through the Independent Agent task queue."""

import ctypes
import hashlib
import os
import plistlib
import shutil
import stat
import tempfile
import time
from pathlib import Path


BREW_PATHS = (Path("/opt/homebrew/bin/brew"), Path("/usr/local/bin/brew"))
MAX_DOWNLOAD = 4 * 1024 ** 3
INSTALLER = "/usr/sbin/installer"


def homebrew():
    return next((path for path in BREW_PATHS if path.is_file() and os.access(path, os.X_OK)), None)


def install_brew(plan, staging, run):
    brew = homebrew()
    if brew is None:
        raise ValueError("PC-02 当前没有可用的 Homebrew。可提交官网安装包，或先安装 Homebrew。")
    mode = "--cask" if plan.get("cask") else "--formula"
    package = plan["package"]
    env = ["/usr/bin/env", "HOMEBREW_NO_INSTALL_UPGRADE=1", "NONINTERACTIVE=1", str(brew)]
    output = run([*env, "install", mode, package], staging, 1200)
    installed = run([*env, "list", mode, "--versions", package], staging, 90)
    if not installed:
        raise RuntimeError("Homebrew 结束后未查到所请求的软件包")
    return {"method": "homebrew", "package": package, "installed": installed, "output": output}


def bundle_metadata(bundle):
    info = bundle / "Contents/Info.plist"
    if bundle.resolve() not in info.resolve().parents:
        raise ValueError("App 的 Info.plist 须位于 App 内部")
    with info.open("rb") as stream:
        metadata = plistlib.load(stream)
    bundle_id = metadata.get("CFBundleIdentifier")
    executable = metadata.get("CFBundleExecutable")
    if (not isinstance(bundle_id, str) or not bundle_id or not isinstance(executable, str)
            or executable in ("", ".", "..") or Path(executable).name != executable):
        raise ValueError("App 缺少有效的 bundle ID 或可执行文件名称")
    binary = bundle / "Contents/MacOS" / executable
    if bundle.resolve() not in binary.resolve().parents or not binary.is_file() or not os.access(binary, os.X_OK):
        raise ValueError("App 内没有可执行的主程序")
    return {
        "bundle_id": bundle_id,
        "version": str(metadata.get("CFBundleShortVersionString", metadata.get("CFBundleVersion", ""))),
    }


def publish_app(source, destination):
    rename_exclusive = ctypes.CDLL(None, use_errno=True).renamex_np
    rename_exclusive.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
    rename_exclusive.restype = ctypes.c_int
    rename_excl = 0x00000004  # RENAME_EXCL on Darwin
    if rename_exclusive(os.fsencode(source), os.fsencode(destination), rename_excl) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(destination))


def install_app(source, scope, downloaded, run):
    applications = Path("/Applications") if scope == "system" else Path.home() / "Applications"
    if scope == "user":
        applications.mkdir(mode=0o700, exist_ok=True)
    if applications.is_symlink() or not applications.is_dir():
        raise ValueError("安装目标须为实际的 Applications 目录")
    destination = applications / source.name
    if os.path.lexists(destination):
        raise FileExistsError(f"目标已存在，未覆盖：{destination}")
    with tempfile.TemporaryDirectory(prefix=".independent-install-", dir=applications) as staging:
        copied = Path(staging) / source.name
        run(["/usr/bin/ditto", str(source), str(copied)], staging, 600)
        metadata = bundle_metadata(copied)
        run(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(copied)], staging)
        if downloaded:
            run(["/usr/sbin/spctl", "--assess", "--type", "execute", str(copied)], staging)
            run(["/usr/bin/xattr", "-w", "com.apple.quarantine",
                 f"0081;{int(time.time()):x};Independent Agent;", str(copied)], staging)
        publish_app(copied, destination)
    return {"method": "app", "path": str(destination), "scope": scope, **metadata}


def install_pkg(source, scope, downloaded, staging, run):
    if downloaded or scope == "system":
        run(["/usr/sbin/spctl", "--assess", "--type", "install", str(source)], staging)
    command = [INSTALLER, "-pkg", str(source), "-target", "CurrentUserHomeDirectory" if scope == "user" else "/"]
    if scope == "system" and os.geteuid() != 0:
        command = ["/usr/bin/sudo", "-n", *command]
    try:
        output = run(command, staging, 1200)
    except RuntimeError as error:
        if scope == "system" and str(error).startswith("sudo:"):
            raise RuntimeError(f"系统级安装需要 macOS 管理员授权。{error}") from error
        if scope == "user":
            raise RuntimeError(f"Installer 未能将此安装包安装到当前用户目录。{error}") from error
        raise
    return {"method": "pkg", "package": source.name, "scope": scope, "output": output}


def archive_item(root, name):
    children = [path for path in root.iterdir() if not path.name.startswith((".", "__MACOSX"))]
    candidates = [path for path in children if not path.is_symlink()]
    for folder in candidates[:]:
        if folder.is_dir() and folder.suffix.lower() != ".app":
            candidates.extend(path for path in folder.iterdir() if not path.is_symlink())
    items = [path for path in candidates if (path.suffix.lower() == ".app" and path.is_dir())
             or (path.suffix.lower() == ".pkg" and path.is_file())]
    if name is not None:
        items = [path for path in items if path.name == name]
    if len(items) != 1:
        raise ValueError("安装介质须有唯一的 .app 或 .pkg，可用 item 指定文件名")
    return items[0]


def install_item(item, scope, downloaded, staging, run):
    if item.suffix.lower() == ".app":
        return install_app(item, scope, downloaded, run)
    return install_pkg(item, scope, downloaded, staging, run)


def stage_package(path, inbox, plan, staging, run):
    downloaded = "url" in plan
    if downloaded:
        run(["/usr/bin/curl", "-q", "--fail", "--silent", "--show-error", "--location",
             "--globoff", "--proto", "=https", "--proto-redir", "=https", "--max-redirs", "10",
             "--connect-timeout", "20", "--max-time", "600", "--max-filesize", str(MAX_DOWNLOAD),
             "--output", str(path), "--", plan["url"]], staging, 610)
    else:
        with os.fdopen(os.open(inbox / path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
            metadata = os.fstat(source.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                raise ValueError("inbox 安装包须为普通文件")
            with path.open("xb") as target:
                shutil.copyfileobj(source, target, 1024 * 1024)
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    sha256 = digest.hexdigest()
    if "sha256" in plan and plan["sha256"].lower() != sha256:
        raise ValueError("安装文件的 SHA-256 与给定值不一致")
    return sha256


def install_software(plan, inbox, temporary_root, run):
    from pc02_data_routing import install_stage_root, record_install
    from pc02_stage_recovery import stage_directory
    with stage_directory(prefix="software-", dir=install_stage_root()) as directory:
        staging = Path(directory)
        if "package" in plan:
            return install_brew(plan, staging, run)

        path = staging / plan["filename"]
        scope = plan.get("scope", "user")
        downloaded = "url" in plan
        suffix = path.suffix.lower()
        if suffix == ".app":
            source = inbox / path.name
            if source.is_symlink() or not source.is_dir():
                raise ValueError("inbox 中须有实际的 .app 应用目录")
            return install_app(source, scope, False, run)

        sha256 = stage_package(path, inbox, plan, staging, run)
        if suffix == ".pkg":
            result = {**install_pkg(path, scope, downloaded, staging, run), "sha256": sha256}
            record_install(plan, staging, result, sha256)
            return result

        content = staging / "content"
        content.mkdir()
        if suffix == ".zip":
            run(["/usr/bin/tar", "-xf", str(path), "--no-same-permissions", "-C", str(content)], staging, 600)
            item = archive_item(content, plan.get("item"))
        else:
            try:
                run(["/usr/bin/hdiutil", "attach", "-readonly", "-nobrowse", "-noautoopen", "-mountpoint",
                     str(content), str(path)], staging, 180)
                selected = archive_item(content, plan.get("item"))
                item = staging / "selected" / selected.name
                item.parent.mkdir()
                run(["/usr/bin/ditto", str(selected), str(item)], staging, 600)
            finally:
                if content.is_mount():
                    try:
                        run(["/usr/bin/hdiutil", "detach", str(content)], staging, 90)
                    except RuntimeError:
                        if content.is_mount():
                            run(["/usr/bin/hdiutil", "detach", "-force", str(content)], staging, 90)
        result = install_item(item, scope, downloaded, staging, run)
        record_install(plan, staging, result, sha256)
        return {**result, "sha256": sha256}
