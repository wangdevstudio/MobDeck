"""One short-lived authenticated XCUITest session per physical device."""

from __future__ import annotations

import base64
import json
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from mobdeck import runtime
from mobdeck.core import Device, Error

from . import usb
from .host import invocation
from .oneshot import read_report


def _call(device, session, command, *, timeout=5, **params):
    return usb.exchange(
        device.native_id,
        session["port"],
        {"token": session["token"], "command": command, **params},
        timeout=runtime.timeout_override.get() or timeout,
    )


def _ping(device, session):
    try:
        reply = _call(device, session, "ping", timeout=2)
    except Error as exc:
        if exc.code == "XCTEST_NOT_READY":
            return False
        raise
    if reply.get("ok") is not True:
        raise Error("XCTEST_INVALID_SESSION", "无法确认 MobDeck 调试会话。", stage="connect")
    return True


def load(device: Device, root: Path) -> dict | None:
    path = root / "session.json"
    if not path.exists():
        return None
    if device.transport != "usb":
        raise Error(
            "DEVICE_CHANGED",
            "此设备有 USB 会话记录，请重新连接 USB 并用 ui close 结束会话。",
            stage="select",
            exit_code=4,
        )
    try:
        session = json.loads(path.read_bytes())
        if not all(isinstance(session[k], str) for k in ("team", "runner_id", "token")):
            raise ValueError
        if _ping(device, session):
            return session
    except FileNotFoundError:
        return None
    except (KeyError, TypeError, ValueError):
        pass
    path.unlink(missing_ok=True)
    return None


def save(root: Path, session: dict):
    with tempfile.NamedTemporaryFile(dir=root, delete=False) as fp:
        fp.write(json.dumps(session).encode())
    Path(fp.name).replace(root / "session.json")


def close(device, root, session):
    if _call(device, session, "stop").get("ok") is not True:
        raise Error("XCTEST_UNVERIFIED", "无法核实会话是否已结束。", stage="verify", exit_code=7)
    (root / "session.json").unlink(missing_ok=True)


def start(device: Device, root: Path, plan: Path, signing: dict) -> dict:
    session = {**signing, "port": 49152 + secrets.randbelow(16384), "token": secrets.token_hex(32)}
    config = {
        "state": str(root / "session.json"),
        "plan": str(plan),
        "udid": device.native_id,
        "environment": {"MOBDECK_TOKEN": session["token"], "MOBDECK_PORT": str(session["port"])},
        "executable": runtime.find_tool("xcodebuild"),
    }
    with tempfile.TemporaryFile() as log:
        proc = runtime._spawn(
            [sys.executable, "-I", Path(__file__).with_name("host.py")],
            stdin=subprocess.PIPE,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            with proc.stdin:
                proc.stdin.write(json.dumps(config).encode())
            deadline = time.monotonic() + (runtime.timeout_override.get() or 90)
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    log.seek(max(0, log.tell() - 1500))
                    detail = runtime.redact(log.read().decode(errors="replace")).replace(
                        session["token"], "***"
                    )
                    if "enabling automation mode" in detail.lower():
                        raise Error(
                            "UI_AUTOMATION_TIMEOUT",
                            "请保持手机解锁亮屏，在设备上允许 UI 自动化，并检查设置中的开发者选项。",
                            stage="connect",
                            exit_code=4,
                        )
                    raise Error(
                        "XCTEST_START_FAILED",
                        f"Runner 启动失败，请解锁设备并检查开发者模式。{detail}",
                        stage="connect",
                    )
                if _ping(device, session):
                    save(root, session)
                    return session
                time.sleep(0.25)
            raise Error(
                "XCTEST_START_TIMEOUT",
                "Runner 启动超时，请解锁设备、确认允许 UI 自动化并检查 USB。",
                stage="connect",
            )
        except BaseException:
            runtime._stop(proc)
            raise


def execute(device, plan, session, app, steps) -> dict:
    # Never retry an interaction after sending it. A missing reply could mean it ran.
    timeout = 60 + sum(step.get("timeout", 0) + step.get("duration", 0) + 5 for step in steps)
    if session:
        return _call(device, session, "execute", timeout=timeout, app=app, steps=steps)
    # Network-paired devices run one isolated XCTest. No phone-side LAN listener.
    request = json.dumps({"app": app, "steps": steps}, ensure_ascii=False).encode()
    env = {"MOBDECK_REQUEST": base64.b64encode(request).decode()}
    with tempfile.TemporaryDirectory(prefix="mobdeck-ui-") as temp:
        work = Path(temp)
        bundle = work / "result.xcresult"
        with invocation(plan, device.native_id, env, bundle) as args:
            try:
                proc = runtime.run("xcodebuild", *args, timeout=timeout + 90, check=False)
            except Error as exc:
                if exc.code != "TOOL_TIMEOUT":
                    raise
                raise Error(
                    "XCTEST_UNVERIFIED",
                    "执行超时，请先核对手机画面，避免重复操作。",
                    stage="verify",
                    exit_code=7,
                ) from exc
        report = read_report(bundle, work)
        if proc.returncode and not report.get("error"):
            raise Error(
                "XCTEST_UNVERIFIED", "Xcode 异常退出，请核对设备状态。", stage="verify", exit_code=7
            )
        return report
