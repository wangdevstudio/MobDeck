"""Prepare only the macOS utilities required for an iOS device operation."""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from mobdeck.core import Error
from mobdeck.runtime import device_lock, find_tool, run, run_installer

# Pin and review the upstream installer before changing either value.
_BREW_REV = "6e00322e1cb8d4a9f048a35857771ab8a3f4eb00"
_BREW_URL = f"https://raw.githubusercontent.com/Homebrew/install/{_BREW_REV}/install.sh"
_BREW_SHA256 = "1a3e980f037257256f665a6dd3a67091d6f760e62459ea73c1bbd2e454c6530b"
_FORMULAE = {
    "idevice_id": "libimobiledevice",
    "ideviceinfo": "libimobiledevice",
    "idevicesyslog": "libimobiledevice",
    "ideviceinstaller": "ideviceinstaller",
}
_EXTRA = {
    "info": ("ideviceinfo",),
    "pairing": ("ideviceinfo",),
    "logs": ("idevicesyslog",),
    "app_logs": ("idevicesyslog", "ideviceinstaller"),
    "apps": ("ideviceinstaller",),
    "install": ("ideviceinstaller",),
    "uninstall": ("ideviceinstaller",),
}


def _failure(code: str, message: str, **details) -> Error:
    return Error(code, message, stage="dependencies", exit_code=3, **details)


def _notice(message: str):
    print(f"MobDeck · {message}", file=sys.stderr, flush=True)


def _install_brew() -> str:
    _notice("未找到 Homebrew，正在下载并校验官方安装脚本。系统可能请求管理员授权。")
    result = run(
        "/usr/bin/curl",
        "-q",
        "--proto",
        "=https",
        "--fail",
        "--silent",
        "--show-error",
        "--max-time",
        "90",
        "--max-filesize",
        "1048576",
        _BREW_URL,
        check=False,
        timeout=100,
    )
    if result.returncode:
        raise _failure(
            "HOMEBREW_DOWNLOAD_FAILED",
            "无法下载 Homebrew 官方安装脚本，请检查网络或访问 https://brew.sh/ 。",
        )
    if hashlib.sha256(result.stdout).hexdigest() != _BREW_SHA256:
        raise _failure(
            "HOMEBREW_INTEGRITY_FAILED", "Homebrew 脚本校验不通过，已停止。请检查网络与 MobDeck 版本。"
        )
    with TemporaryDirectory(prefix="mobdeck-brew-") as temp:
        script = Path(temp) / "install.sh"
        script.write_bytes(result.stdout)
        status = run_installer("/bin/bash", script)
    brew = find_tool("brew")
    if status or not brew:
        raise _failure(
            "HOMEBREW_INSTALL_FAILED",
            "Homebrew 未安装完成。请在 macOS 终端重跑原命令并按系统提示授权，或按 https://brew.sh/ 安装后重试。",
        )
    return brew


def _install_pkg(formula: str, source: Path):
    # Only an operator-supplied, signed installer is eligible. Check and install the same private copy.
    if not source.is_absolute() or source.suffix != ".pkg" or not source.is_file():
        raise _failure("PKG_INVALID", f"请为 {formula} 指定可信、已签名的 .pkg 文件绝对路径。")
    with TemporaryDirectory(prefix="mobdeck-pkg-") as temp:
        package = Path(temp) / f"{formula}.pkg"
        shutil.copyfile(source, package)
        for check in (
            ("/usr/sbin/pkgutil", "--check-signature"),
            ("/usr/sbin/spctl", "--assess", "--type", "install"),
        ):
            if run(*check, package, check=False).returncode:
                raise _failure(
                    "PKG_UNTRUSTED", f"{formula} 安装包未通过 macOS 签名或安装策略检查，已停止。"
                )
        _notice(f"正在通过 macOS 安装 {formula}，系统可能请求管理员授权。")
        if run_installer("/usr/bin/sudo", "/usr/sbin/installer", "-pkg", package, "-target", "/"):
            raise _failure("PKG_INSTALL_FAILED", f"{formula} 安装失败，请在终端检查安装包和管理员授权。")


def _missing(tools):
    return [name for name in tools if not find_tool(name)]


def _prepare(tools):
    missing = _missing(tools)
    if not missing:
        return
    for tool in missing:
        key = "MOBDECK_" + tool.upper()
        if os.environ.get(key):
            raise _failure(
                "TOOL_MISSING", f"请更正或取消 {key}，当前路径没有可执行的 {tool}。", tool=tool
            )
    brew = find_tool("brew")
    formulae = list(dict.fromkeys(_FORMULAE[name] for name in missing))
    for formula in formulae:
        configured = os.environ.get(f"MOBDECK_{formula.upper()}_PKG")
        if configured and any(_FORMULAE[name] == formula for name in _missing(tools)):
            _install_pkg(formula, Path(configured).expanduser())
            if any(_FORMULAE[name] == formula for name in _missing(tools)):
                raise _failure(
                    "PKG_INSTALL_FAILED", f"安装后仍找不到 {formula} 的命令，请检查安装包和 PATH。"
                )

    missing = _missing(tools)
    if not missing:
        return
    if not brew:
        if os.environ.get("MOBDECK_BREW"):
            raise _failure("TOOL_MISSING", "请更正或取消 MOBDECK_BREW，当前路径没有可执行的 brew。")
        brew = _install_brew()
    formulae = list(dict.fromkeys(_FORMULAE[name] for name in missing))
    command = "brew install " + " ".join(formulae)
    _notice(f"正在补齐 iOS 依赖，执行 {command}。")
    result = run(
        brew,
        "install",
        "--formula",
        *formulae,
        timeout=1200,
        check=False,
        env={
            "HOMEBREW_NO_AUTO_UPDATE": "1",
            "HOMEBREW_NO_INSTALL_CLEANUP": "1",
            "HOMEBREW_NO_INSTALL_UPGRADE": "1",
        },
    )
    absent = _missing(tools)
    if result.returncode or absent:
        raise _failure(
            "DEPENDENCY_INSTALL_FAILED",
            f"未能补齐 iOS 依赖，请在终端运行 {command} 并用 mobdeck doctor -p ios 检查工具路径。",
            missing=absent,
            command=command,
            returncode=result.returncode,
        )


def enabled() -> bool:
    disabled = os.getenv("MOBDECK_NO_AUTO_INSTALL", "").lower() in {"1", "true", "yes"}
    return sys.platform == "darwin" and not disabled


def guidance(tools: dict) -> list[str]:
    missing = [name for name in _FORMULAE if not tools[name]["path"]]
    if not missing:
        return []
    overrides = ["MOBDECK_" + name.upper() for name in missing if os.getenv("MOBDECK_" + name.upper())]
    if overrides:
        return ["请更正或取消无效的工具路径设置 " + "、".join(overrides) + "。"]
    if not enabled():
        return ["自动安装已关闭。请自行准备缺失工具 " + "、".join(missing) + "。"]
    return [
        "使用 iOS 真机命令时将按需补齐 "
        + "、".join(missing)
        + "。优先使用指定的 macOS 安装包，否则会使用或安装 Homebrew。"
        "可设置 MOBDECK_NO_AUTO_INSTALL=1 禁用。"
    ]


def ensure(operation: str):
    """Run once before scoped discovery, never inside an install/retry loop."""
    if not enabled():
        return
    tools = ("idevice_id", *_EXTRA.get(operation, ()))
    if not _missing(tools):
        return
    try:
        # Separate processes should never launch competing Homebrew bootstraps.
        with device_lock("bootstrap:ios"):
            _prepare(tools)
    except Error as exc:
        if exc.code == "DEVICE_BUSY":
            raise _failure(
                "DEPENDENCY_BUSY", "另一个 MobDeck 进程正在安装依赖，请稍后重试。", retryable=True
            ) from exc
        if exc.code == "TOOL_TIMEOUT":
            raise _failure("TOOL_TIMEOUT", "依赖安装超时，请用 mobdeck doctor -p ios 复查。") from exc
        raise
    except OSError as exc:
        raise _failure(
            "DEPENDENCY_INSTALL_FAILED", "无法运行依赖安装程序，请检查文件与安装权限。"
        ) from exc
