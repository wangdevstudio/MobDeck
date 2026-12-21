"""Drive an explicitly selected iPhone or iPad without replaying uncertain actions."""

from __future__ import annotations

import base64
import re

from mobdeck.core import Error
from mobdeck.runtime import device_lock
from mobdeck.xctest import request, session
from mobdeck.xctest.build import build, directory

from . import devices
from .media import deliver_png
from .targets import Outcome


def _unverified():
    return Error(
        "XCTEST_UNVERIFIED",
        "无法核对操作结果，请先检查手机画面，避免重复操作。",
        stage="verify",
        exit_code=7,
    )


def _report(result, report, steps, output):
    rows = report.get("results")
    failure = report.get("error")
    if "error" not in report or not isinstance(rows, list) or len(rows) > len(steps):
        raise _unverified()
    for index, row in enumerate(rows):
        action = steps[index]["action"]
        if not isinstance(row, dict) or row.get("action") != action:
            raise _unverified()
        if action == "screenshot":
            try:
                png = base64.b64decode(row.pop("pngBase64"), validate=True)
            except (TypeError, KeyError, ValueError) as exc:
                raise _unverified() from exc
            artifact = deliver_png(png, output)
            result.artifacts.append({**artifact, "target": result.target, "step": index})
            row["path"] = artifact["path"]
        if "pngBase64" in row or (action == "tree" and not isinstance(row.get("tree"), dict)):
            raise _unverified()
        result.data["results"].append(row)
    if failure is not None:
        if (
            not isinstance(failure, dict)
            or len(rows) >= len(steps)
            or failure.get("index") != len(rows)
            or not isinstance(failure.get("message"), str)
            or not failure["message"]
            or not isinstance(failure.get("code"), str)
            or not re.fullmatch("[A-Z][A-Z0-9_]*", failure["code"])
        ):
            raise _unverified()
        raise Error(
            failure["code"],
            f"第 {len(rows) + 1} 步，{failure['message']}",
            index=len(rows),
            action=steps[len(rows)]["action"],
        )
    if len(rows) != len(steps):
        raise _unverified()


def interact(result: Outcome, verb, steps, *, refs, app, output, team, runner_id, updates):
    request.validate(
        steps,
        app=app,
        output=output,
        team=team,
        runner_id=runner_id,
        control=verb in ("check", "status", "close"),
    )
    (device,) = devices.resolve("ios", refs, operation="ui")
    result.target = device.id
    with device_lock(device.id):
        root = directory(device)
        current = session.load(device, root)
        if verb in ("status", "close"):
            if verb == "close" and current:
                session.close(device, root, current)
                current = None
            return {"active": bool(current), "app_id": (current or {}).get("app_id")}
        mode = device.extra.get("developer_mode")
        if mode == "disabled" or isinstance(mode, dict) and "disabled" in mode:
            raise Error(
                "DEVELOPER_MODE_DISABLED",
                "请在设备的隐私与安全性设置中开启开发者模式。",
                stage="preflight",
                exit_code=4,
            )
        if current and (
            (team and team != current["team"]) or (runner_id and runner_id != current["runner_id"])
        ):
            raise devices.invalid("当前会话使用不同的 Runner，请先用 ui close 结束会话。")
        if verb == "check":
            _, signing = build(device, root, team=team, runner_id=runner_id, updates=updates)
            return {**signing, "built": True}
        app = app or (current or {}).get("app_id")
        if verb == "home" and not app:
            app = "com.apple.springboard"
        if not app:
            raise devices.invalid("请用 --app 指定 Bundle ID，或先用 ui open 启动 USB 会话。")
        plan = None
        if not current:
            plan, signing = build(device, root, team=team, runner_id=runner_id, updates=updates)
            devices.confirm_target(devices.FACTORIES["ios"](), device)
            if device.transport == "usb":
                current = session.start(device, root, plan, signing)
        report = session.execute(device, plan, current, app, steps)
        result.data = {"app_id": app, "transport": device.transport, "results": []}
        _report(result, report, steps, output)
        if current and current.get("app_id") != app:
            session.save(root, {**current, "app_id": app})
        return result.data
