"""Platform routing is an intersection of constraints, never a fallback."""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path

from mobdeck.core import PLATFORMS, Device, Driver, Error
from mobdeck.platforms import ios_dependencies
from mobdeck.platforms.android import AndroidDriver
from mobdeck.platforms.harmony import HarmonyDriver
from mobdeck.platforms.ios import IOSDriver
from mobdeck.runtime import find_tool, run

FACTORIES = {"ios": IOSDriver, "android": AndroidDriver, "harmony": HarmonyDriver}
TOOLS = {
    "ios": [
        "idevice_id",
        "ideviceinstaller",
        "ideviceinfo",
        "idevicesyslog",
        "xcrun",
        "xcodebuild",
        "security",
        "codesign",
        "otool",
        "brew",
    ],
    "android": ["adb", "apksigner", "zipalign"],
    "harmony": ["hdc", "java", "hap-sign-tool.jar", "ffmpeg"],
}
VERSIONS = {
    "ideviceinstaller": ["--version"],
    "idevice_id": ["--version"],
    "xcrun": ["devicectl", "--version"],
    "xcodebuild": ["-version"],
    "adb": ["version"],
    "hdc": ["-v"],
    "ffmpeg": ["-version"],
}


def invalid(message, code="INVALID_ARGUMENT"):
    return Error(code, message, stage="input", exit_code=2)


def scope(platform=None, ref=None, package_platform=None) -> str | None:
    target = None
    if ref is not None:
        target, _, native = ref.partition(":")
        if (
            target not in PLATFORMS
            or not re.fullmatch(r"[^\s\x00-\x1f\x7f]+", native)
            or native.startswith("-")
        ):
            raise invalid("请使用 devices 返回的完整设备引用，如 ios:UDID。")
    if len({p for p in (platform, target, package_platform) if p}) > 1:
        raise invalid(
            "安装包、指定平台和目标设备的约束不一致。",
            "PACKAGE_PLATFORM_MISMATCH" if package_platform else "DEVICE_PLATFORM_MISMATCH",
        )
    return target or platform or package_platform


def _parallel(platforms, job):
    with ThreadPoolExecutor(max_workers=len(platforms)) as pool:
        futures = {p: pool.submit(copy_context().run, job, p) for p in platforms}
        for p, future in futures.items():
            try:
                yield p, future.result(), None
            except (Error, OSError) as exc:
                error = (
                    exc if isinstance(exc, Error) else Error("TOOL_FAILED", str(exc), stage="discover")
                )
                yield p, None, error


def inventory(platform=None, *, operation="devices"):
    # Aggregate discovery and diagnostic plans must not provision unrelated tools.
    if platform == "ios" and operation != "plan":
        ios_dependencies.ensure(operation)
    devices, warnings, coverage = [], [], {}
    failures = []
    for p, rows, error in _parallel(
        [platform] if platform else PLATFORMS, lambda p: FACTORIES[p]().devices()
    ):
        if error:
            coverage[p] = "failed"
            failures.append(error)
            warnings.append(dict(platform=p, **error.as_dict()))
        else:
            coverage[p] = "ok"
            devices.extend(d for d in rows if d.kind != "virtual")
    if platform and failures:
        raise failures[0]
    if "ok" not in coverage.values():
        raise Error(
            "DISCOVERY_FAILED",
            "无法查询任何平台，请运行 mobdeck doctor。",
            exit_code=3,
            stage="discover",
            causes=warnings,
        )
    return devices, coverage, warnings


def resolve(
    platform=None, refs=None, package_platform=None, *, allow_partial=False, operation="devices"
) -> list[Device]:
    refs = refs or []
    if len(refs) != len(set(refs)):
        raise invalid("同一设备不能重复指定。")
    scopes = [scope(platform, ref, package_platform) for ref in refs or [None]]
    if len(set(scopes)) > 1:
        # Only explicitly selected platforms participate in a batch.
        devices = [d for p in dict.fromkeys(scopes) for d in inventory(p, operation=operation)[0]]
        warnings = []
    else:
        devices, _, warnings = inventory(scopes[0], operation=operation)
    if not refs and warnings and not allow_partial:
        raise Error(
            "DISCOVERY_INCOMPLETE",
            "部分平台无法查询，请用 -p 或 -d 明确目标。",
            stage="select",
            exit_code=4,
            causes=warnings,
        )
    if refs:
        return [require_one(devices, ref) for ref in refs]
    selected = require_one(devices)
    if not scopes[0] and selected.platform == "ios":
        ios_dependencies.ensure(operation)
    return [selected]


def require_one(devices: list[Device], ref=None) -> Device:
    matches = [d for d in devices if (not ref or d.id == ref) and d.kind != "virtual"]
    online = [d for d in matches if d.state == "connected" and d.kind == "physical"]
    if len(online) == 1:
        return online[0]
    if len(online) > 1:
        raise Error(
            "DEVICE_AMBIGUOUS",
            "有多台匹配设备，请使用 -d 指定。",
            stage="select",
            exit_code=4,
            candidates=[d.id for d in online],
        )
    for state, code, message in (
        ("unauthorized", "DEVICE_UNAUTHORIZED", "请解锁手机并授权这台电脑。"),
        ("offline", "DEVICE_OFFLINE", "目标设备离线。"),
    ):
        if any(d.state == state for d in matches):
            raise Error(code, message, stage="select", exit_code=4)
    raise Error(
        "DEVICE_NOT_FOUND",
        "没有找到匹配的在线真机，请检查连接或运行 mobdeck devices。",
        stage="select",
        exit_code=4,
    )


def confirm_target(driver: Driver, device: Device):
    current = require_one(driver.devices(), device.id)
    if current.transport != device.transport or (
        current.model and device.model and current.model != device.model
    ):
        raise Error("DEVICE_CHANGED", "设备信息已变化，请重新选择目标。", stage="select", exit_code=4)


def _diagnose(platform):
    tools = {}
    for name in TOOLS[platform]:
        path = find_tool(name)
        entry = {"path": path, "version": None}
        if path and name in VERSIONS:
            try:
                result = run(path, *VERSIONS[name], check=False, timeout=6)
                output = (result.stdout or result.stderr).decode(errors="replace").strip()
                if not result.returncode and output:
                    entry["version"] = output.splitlines()[0][:130]
            except Error as exc:
                entry["error"] = exc.code
        tools[name] = entry
    caps = FACTORIES[platform]().capabilities()
    item = {"tools": tools, "capabilities": caps}
    if platform == "ios":
        from mobdeck.packages import ipa

        try:
            item["development_identities"] = len(ipa.certificates())
        except Error:
            item["development_identities"] = None
        folders = [
            "Developer/Xcode/UserData/Provisioning Profiles",
            "MobileDevice/Provisioning Profiles",
        ]
        item["local_profiles"] = sum(
            1 for d in folders for _ in (Path.home() / "Library" / d).glob("*.mobileprovision")
        )
        guidance = ios_dependencies.guidance(tools)
        if not caps.get("ui"):
            from mobdeck.xctest import SETUP

            guidance.append(SETUP)
        item["auto_install"] = ios_dependencies.enabled()
        if item["development_identities"] == 0:
            guidance.append(ipa.CERTIFICATE_HELP)
        elif item["development_identities"] is None:
            guidance.append("未能读取钥匙串，请运行 mobdeck ios certificates 查看原因。")
        if not item["local_profiles"]:
            guidance.append(ipa.PROFILE_HELP)
        item["guidance"] = guidance
    return item


def doctor(platform=None):
    results, warnings = {}, []
    for p, item, error in _parallel([platform] if platform else PLATFORMS, _diagnose):
        if error:
            warnings.append({"platform": p, **error.as_dict()})
        else:
            results[p] = item
            if not item["capabilities"]["devices"]:
                warnings.append({"platform": p, "code": "TOOL_MISSING", "message": "缺少真机发现工具。"})
    return {"platforms": results}, warnings
