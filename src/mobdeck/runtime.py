"""Local tool discovery, managed subprocesses and no-clobber file delivery."""

from __future__ import annotations

import contextlib
import contextvars
import fcntl
import hashlib
import os
import re
import selectors
import shutil
import signal
import subprocess as sp
import sys
import tempfile
import time
from pathlib import Path

from .core import Error

timeout_override = contextvars.ContextVar("mobdeck_timeout", default=None)
_DEVECO = Path("/Applications/DevEco-Studio.app/Contents")


def _roots(*keys):
    return [Path(os.environ[k]).expanduser() for k in keys if os.environ.get(k)]


def _locations(name):
    key = "MOBDECK_" + re.sub("[^A-Z0-9]", "_", name.upper())
    if os.environ.get(key):
        yield Path(os.environ[key]).expanduser()
        return
    if name == "java":
        for base in _roots("JAVA_HOME") + [_DEVECO / "jbr/Contents/Home"]:
            yield base / "bin/java"
    if name in ("hdc", "hap-sign-tool.jar"):
        suffix = "hdc" if name == "hdc" else "lib/hap-sign-tool.jar"
        for base in _roots(
            "HDC_SDK_PATH", "DEVECO_SDK_HOME", "HARMONYOS_COMMAND_LINE_TOOLS", "OHOS_SDK_HOME"
        ):
            for sub in (
                "",
                "toolchains",
                "openharmony/toolchains",
                "default/openharmony/toolchains",
                "sdk/default/openharmony/toolchains",
            ):
                yield base / sub / suffix
    android = _roots("ANDROID_SDK_ROOT", "ANDROID_HOME")
    for base in android:
        yield from _android_tools(base, name)
    found = shutil.which(name)
    if found:
        yield Path(found)
    if name in ("hdc", "hap-sign-tool.jar"):
        yield _DEVECO / "sdk/default/openharmony/toolchains" / suffix
    for base in (Path.home() / "Library/Android/sdk", Path.home() / "Android/Sdk"):
        yield from _android_tools(base, name)
    for folder in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"):
        yield Path(folder) / name
    if name in ("idevice_id", "ideviceinfo", "idevicesyslog", "ideviceinstaller"):
        yield Path("/opt/local/bin") / name
        yield Path.home() / ".local/bin" / name


def _android_tools(base, name):
    if name == "adb":
        yield base / "platform-tools/adb"
    if name in ("apksigner", "zipalign", "aapt", "aapt2"):
        yield from sorted(
            base.glob(f"build-tools/*/{name}"),
            key=lambda p: tuple(map(int, re.findall(r"\d+", p.parent.name))),
            reverse=True,
        )


def find_tool(name: str) -> str | None:
    name = str(name)
    choices = [Path(name)] if "/" in name else _locations(name)
    for candidate in choices:
        if candidate.is_file() and os.access(candidate, os.R_OK if name.endswith(".jar") else os.X_OK):
            return str(candidate.absolute())
    return None


def _child_env(env=None):
    # Never forward signing passwords to discovery, device or unrelated SDK subprocesses.
    child_env = {
        k: v for k, v in os.environ.items() if k not in ("MOBDECK_STORE_PASS", "MOBDECK_KEY_PASS")
    }
    child_env.update(env or {})
    return child_env


def _spawn(args, env=None, **kwargs):
    executable = find_tool(str(args[0]))
    if not executable:
        raise Error(
            "TOOL_MISSING",
            f"找不到工具 {args[0]}，请运行 mobdeck doctor。",
            exit_code=3,
            stage="dependencies",
            tool=str(args[0]),
        )
    return sp.Popen(
        [executable, *map(str, args[1:])], env=_child_env(env), start_new_session=True, **kwargs
    )


def run_installer(*args: str | Path) -> int:
    """Leave OS authorization to the installer on a real terminal. Never pipe passwords."""
    if not (sys.stdin and sys.stdin.isatty() and sys.stderr and sys.stderr.isatty()):
        if args[0] == "/usr/bin/sudo":
            args = (args[0], "-n", *args[1:])
        return run(*args, env={"NONINTERACTIVE": "1"}, timeout=1200, check=False).returncode
    # Keep the controlling terminal for sudo and reserve stdout for the CLI result.
    try:
        return sp.run(
            list(map(str, args)),
            stdout=sys.stderr,
            stderr=sys.stderr,
            env=_child_env(),
            timeout=timeout_override.get() or 1200,
            check=False,
        ).returncode
    except sp.TimeoutExpired:
        raise Error("TOOL_TIMEOUT", "安装程序执行超时。", stage="dependencies", exit_code=3) from None


def _stop(proc):
    if proc.poll() is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=1)
        except sp.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()


def redact(text: str) -> str:
    for key in ("MOBDECK_STORE_PASS", "MOBDECK_KEY_PASS"):
        value = os.environ.get(key)
        if value:
            text = text.replace(value, "***")
    return text


def run(*args, check=True, timeout=None, input=None, env=None) -> sp.CompletedProcess:
    limit = timeout_override.get() or timeout or 90
    with _spawn(
        args, env, stdin=sp.PIPE if input is not None else sp.DEVNULL, stdout=sp.PIPE, stderr=sp.PIPE
    ) as proc:
        try:
            out, err = proc.communicate(input, timeout=limit)
        except sp.TimeoutExpired:
            raise Error(
                "TOOL_TIMEOUT", f"{args[0]} 执行超时（{limit} 秒）", stage="execute", tool=str(args[0])
            ) from None
        finally:
            _stop(proc)
    if proc.returncode and check:
        summary = redact((err or out).decode(errors="replace").strip())[-1200:]
        raise Error(
            "TOOL_FAILED",
            f"{args[0]} 返回 {proc.returncode}，{summary or '没有诊断信息'}",
            tool=str(args[0]),
            returncode=proc.returncode,
        )
    return sp.CompletedProcess(proc.args, proc.returncode, out, err)


def capture_stream(*args, seconds: float, limit: int = 1_000_000) -> str:
    """Read a bounded log tail without mixing diagnostic output into the data."""
    deadline = time.monotonic() + min(seconds, timeout_override.get() or seconds)
    data, diagnostics = bytearray(), bytearray()
    with (
        _spawn(args, stdin=sp.DEVNULL, stdout=sp.PIPE, stderr=sp.PIPE) as proc,
        selectors.DefaultSelector() as selector,
    ):
        selector.register(proc.stdout, selectors.EVENT_READ, data)
        selector.register(proc.stderr, selectors.EVENT_READ, diagnostics)
        try:
            while selector.get_map() and time.monotonic() < deadline:
                for key, _ in selector.select(max(0, deadline - time.monotonic())):
                    block = os.read(key.fd, 65536)
                    if not block:
                        selector.unregister(key.fd)
                    else:
                        key.data.extend(block)
                        del key.data[:-limit]
            if not selector.get_map():
                with contextlib.suppress(sp.TimeoutExpired):
                    proc.wait(timeout=0.2)
            if proc.poll() not in (None, 0):
                raise Error(
                    "LOG_FAILED",
                    redact(diagnostics.decode(errors="replace")[-800:]) or "读取设备日志失败",
                )
        finally:
            _stop(proc)
    return data.decode(errors="replace")


def check_output(output: Path) -> Path:
    dest = output.expanduser().absolute()
    if dest.exists() or dest.is_symlink():
        raise Error("OUTPUT_EXISTS", f"拒绝覆盖已有路径 {dest}", stage="output", exit_code=2)
    if not dest.parent.is_dir():
        raise Error(
            "OUTPUT_DIRECTORY_MISSING", f"输出目录不存在 {dest.parent}", stage="output", exit_code=2
        )
    return dest


def publish(source: Path, output: Path) -> Path:
    dest = check_output(output)
    with tempfile.NamedTemporaryFile(dir=dest.parent, prefix=".mobdeck-") as tmp:
        with source.open("rb") as src:
            shutil.copyfileobj(src, tmp)
        tmp.flush()
        os.fsync(tmp.fileno())
        try:
            os.link(tmp.name, dest)
        except FileExistsError:
            raise Error(
                "OUTPUT_EXISTS", f"拒绝覆盖已有路径 {dest}", stage="output", exit_code=2
            ) from None
    return dest


@contextlib.contextmanager
def device_lock(ref: str):
    key = hashlib.sha256(ref.encode()).hexdigest()
    base = Path(tempfile.gettempdir()) / f"mobdeck-locks-{os.getuid()}"
    base.mkdir(mode=0o700, exist_ok=True)
    if base.is_symlink() or base.stat().st_uid != os.getuid() or base.stat().st_mode & 0o077:
        raise Error("LOCK_UNSAFE", "设备锁目录所有者或访问权限异常")
    with (base / key).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Error(
                "DEVICE_BUSY",
                "该设备正由另一个 MobDeck 操作使用",
                stage="select",
                exit_code=4,
                retryable=True,
            ) from None
        yield
