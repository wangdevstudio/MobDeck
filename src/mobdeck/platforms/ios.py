"""iOS physical devices via libimobiledevice and Apple's CoreDevice CLI."""

from __future__ import annotations

import json
import plistlib
import re
from dataclasses import replace
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from urllib.parse import unquote, urlsplit
from xml.parsers.expat import ExpatError

from mobdeck import xctest
from mobdeck.core import Device, Error, Package
from mobdeck.runtime import capture_stream, find_tool, run


def _unsupported(message: str) -> Error:
    return Error("CAPABILITY_UNAVAILABLE", message, stage="preflight", exit_code=3)


def _invalid(tool: str) -> Error:
    return Error("INVALID_TOOL_OUTPUT", f"无法识别 {tool} 返回的数据。", stage="parse")


def _bundle_id(value: str) -> str:
    # devicectl process launch also accepts paths. Only accept the app-ID API here.
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", value):
        raise Error("INVALID_APP_ID", "无效的 iOS Bundle ID。", stage="input", exit_code=2)
    return value


def _plist(data: bytes, tool: str):
    try:
        return plistlib.loads(data)
    except (ValueError, plistlib.InvalidFileException, TypeError, ExpatError) as exc:
        raise _invalid(tool) from exc


def _devicectl(*args: str, timeout: int = 30) -> dict:
    # Older Xcodes do not implement --json-output -. Use a private result file.
    with TemporaryDirectory(prefix="mobdeck-coredevice-") as directory:
        output = Path(directory) / "result.json"
        run("xcrun", "devicectl", *args, "--json-output", output, timeout=timeout)
        try:
            payload = json.loads(output.read_bytes())
            if payload.get("error") or payload.get("info", {}).get("outcome") == "failed":
                raise Error("DEVICE_QUERY_FAILED", "CoreDevice 无法完成设备查询。")
            if not isinstance(payload.get("result"), dict):
                raise _invalid("devicectl")
            return payload["result"]
        except (ValueError, OSError, AttributeError) as exc:
            raise _invalid("devicectl") from exc


def _rows(result: dict, field: str) -> list[dict]:
    rows = result.get(field)
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise _invalid("devicectl")
    return rows


def _hardware(row: dict) -> dict:
    props = row.get("properties") or {}
    return {**(row.get("hardwareProperties") or {}), **(props.get("hardware") or {})}


def _device(row: dict) -> Device | None:
    """Read the v5 layout and the legacy layout without exposing raw device records."""
    props = row.get("properties") or {}
    hw = _hardware(row)
    state = {**(row.get("deviceProperties") or {}), **(props.get("state") or {})}
    connection = {**(row.get("connectionProperties") or {}), **(props.get("connection") or {})}
    uid = hw.get("udid")
    if not uid or hw.get("platform") not in ("iOS", "iPadOS"):
        return None  # Never substitute a CoreDevice UUID for a provisioning UDID.
    if hw.get("reality") == "simulated" or row.get("visibilityClass") == "simulators":
        return None
    version = (props.get("software") or {}).get("osVersionNumber") or state.get("osVersionNumber")
    if isinstance(version, dict):
        version = version.get("stringValue")
    transport = {"wired": "usb", "wireless": "network"}.get(connection.get("transportType"), "unknown")
    link = connection.get("state") or connection.get("tunnelState")
    status = "connected" if link == "connected" else "offline"
    if connection.get("pairingState") in ("unpaired", "pairing", "pairingDenied"):
        status = "unauthorized"
    extra = {
        "coredevice_id": row.get("identifier"),
        "pairing": connection.get("pairingState"),
        "product_type": hw.get("productType"),
        "developer_mode": state.get("developerModeStatus")
        or (props.get("security") or {}).get("developerModeStatus"),
    }
    return Device(
        "ios",
        uid,
        state=status,
        name=state.get("name") or "",
        model=hw.get("marketingName") or hw.get("productType") or hw.get("deviceType") or "",
        os_version=version or "",
        transport=transport,
        extra={k: v for k, v in extra.items() if v is not None},
    )


def _mux(device: Device) -> list[str]:
    args = ["-u", device.native_id]
    if device.transport == "network":
        args.append("-n")
    return args


def _summary(entry: dict) -> dict:
    return {
        "app_id": entry["CFBundleIdentifier"],
        "name": entry.get("CFBundleDisplayName") or entry.get("CFBundleName") or "",
        "version": str(entry.get("CFBundleShortVersionString") or ""),
        "build": str(entry.get("CFBundleVersion") or ""),
        "signing_id": (entry.get("Entitlements") or {}).get("application-identifier") or "",
    }


def _device_path(value: str) -> PurePosixPath:
    # devicectl uses file:////private/var/... while installation_proxy can report /var/...
    path = unquote(urlsplit(value).path) if value.startswith("file:") else value
    return PurePosixPath("/" + path.lstrip("/").removeprefix("private/"))


class IOSDriver:
    platform = "ios"
    image_ext = ".png"
    video_ext = ".mp4"

    def __init__(self):
        self._probes: dict[tuple, bool] = {}

    def _supports(self, *parts: str) -> bool:
        if parts not in self._probes:
            try:
                self._probes[parts] = bool(find_tool("xcrun")) and (
                    run("xcrun", "devicectl", *parts, "--help", timeout=5, check=False).returncode == 0
                )
            except Error:
                self._probes[parts] = False
        return self._probes[parts]

    def capabilities(self) -> dict[str, bool]:
        discover = bool(find_tool("idevice_id")) or self._supports("list", "devices")
        installer = bool(find_tool("ideviceinstaller"))
        return {
            "devices": discover,
            "info": bool(find_tool("ideviceinfo")) or self._supports("device", "info", "details"),
            "apps": installer,
            "install": installer,
            "uninstall": installer,
            "launch": self._supports("device", "process", "launch"),
            "stop": self._supports("device", "process", "terminate"),
            "screenshot": self._supports("device", "capture", "screenshot"),
            "record": self._supports("device", "capture", "screen-record"),
            "logs": bool(find_tool("idevicesyslog")),
            "ui": discover
            and bool(find_tool("xcrun") and find_tool("xcodebuild"))
            and xctest.available(),
        }

    def devices(self) -> list[Device]:
        # Unlike CoreDevice's inventory, usbmuxd lists reachable transports. Prefer USB
        # if Wi-Fi sync advertises the same UDID, and never return a simulator as a real phone.
        live = {}
        has_mux = bool(find_tool("idevice_id"))
        if has_mux:
            for option, transport in (("-l", "usb"), ("-n", "network")):
                output = run("idevice_id", option, timeout=10).stdout.decode(errors="replace")
                for raw in output.splitlines():
                    uid = raw.strip()
                    if not uid:
                        continue
                    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", uid):
                        raise _invalid("idevice_id")
                    live.setdefault(uid.casefold(), Device("ios", uid, transport=transport))

        if self._supports("list", "devices"):
            try:
                rows = _rows(_devicectl("list", "devices", timeout=15), "devices")
            except Error:
                if not has_mux:
                    raise
                rows = []
            for row in rows:
                device = _device(row)
                if not device:
                    # usbmuxd also serves other Apple platforms, e.g. a tethered Apple TV.
                    hw = _hardware(row)
                    if hw.get("platform") and hw["platform"] not in ("iOS", "iPadOS"):
                        live.pop(str(hw.get("udid") or "").casefold(), None)
                    continue
                key = device.native_id.casefold()
                if key in live:
                    state = "unauthorized" if device.state == "unauthorized" else "connected"
                    live[key] = replace(device, state=state, transport=live[key].transport)
                elif not has_mux or device.state == "connected":
                    live[key] = device
        elif not has_mux:
            raise _unsupported("列出 iOS 设备需要 libimobiledevice 或带有 devicectl 的 Xcode。")
        return list(live.values())

    def info(self, device: Device) -> dict:
        if self._supports("device", "info", "details"):
            try:
                result = _devicectl("device", "info", "details", "--device", device.native_id)
                current = _device(result.get("device") or result)
                if current and current.native_id.casefold() == device.native_id.casefold():
                    return replace(current, transport=device.transport, state=device.state).as_dict()
            except Error:
                if not find_tool("ideviceinfo"):
                    raise
        if not find_tool("ideviceinfo"):
            raise _unsupported("无法读取 iOS 详情，请安装 libimobiledevice 或更新 Xcode。")
        data = _plist(run("ideviceinfo", *_mux(device), "-s", "-x").stdout, "ideviceinfo")
        if not isinstance(data, dict):
            raise _invalid("ideviceinfo")
        return replace(
            device,
            name=data.get("DeviceName") or device.name,
            model=data.get("ProductType") or device.model,
            os_version=data.get("ProductVersion") or device.os_version,
        ).as_dict()

    def _entries(self, device: Device, app_id: str | None = None) -> list[dict]:
        filters = ["--all", "-b", _bundle_id(app_id)] if app_id is not None else []
        proc = run("ideviceinstaller", *_mux(device), "list", *filters, "--xml")
        records = _plist(proc.stdout, "ideviceinstaller")
        if not isinstance(records, list) or not all(
            isinstance(entry, dict) and entry.get("CFBundleIdentifier") for entry in records
        ):
            raise _invalid("ideviceinstaller")
        return [r for r in records if not app_id or r["CFBundleIdentifier"] == app_id]

    def apps(self, device: Device) -> list[dict]:
        return [_summary(r) for r in self._entries(device)]

    def app(self, device: Device, app_id: str) -> dict | None:
        entries = self._entries(device, app_id)
        return _summary(entries[0]) if entries else None

    def install(self, device: Device, package: Package) -> None:
        if package.format != "ipa":
            raise Error("PACKAGE_PLATFORM_MISMATCH", "iOS 安装需要 IPA。", stage="input", exit_code=2)
        _bundle_id(package.app_id)
        result = run(
            "ideviceinstaller",
            *_mux(device),
            "install",
            package.path.resolve(),
            check=False,
            timeout=900,
        )
        lines = (result.stderr + b"\n" + result.stdout).decode(errors="replace").splitlines()
        errors = [s for s in lines if s.strip().startswith("ERROR:") or "Install failed" in s]
        if result.returncode or errors:
            detail = (errors or lines or ["iOS 拒绝安装 IPA。"])[-1]
            raise Error("INSTALL_REJECTED", detail[:1000], stage="install")

    def uninstall(self, device: Device, app_id: str) -> None:
        run("ideviceinstaller", *_mux(device), "uninstall", _bundle_id(app_id))

    def launch(self, device: Device, app_id: str, component: str | None = None) -> None:
        _bundle_id(app_id)
        if component:
            raise Error("INVALID_ARGUMENT", "iOS 启动只接受 Bundle ID。", stage="input", exit_code=2)
        if not self._supports("device", "process", "launch"):
            raise _unsupported("iOS 启动需要 Xcode devicectl device process launch。")
        run("xcrun", "devicectl", "device", "process", "launch", "--device", device.native_id, app_id)

    def stop(self, device: Device, app_id: str) -> None:
        _bundle_id(app_id)
        if not self._supports("device", "process", "terminate"):
            raise _unsupported("停止 iOS 应用需要 Xcode devicectl device process terminate。")
        target = ["--device", device.native_id]
        apps = _rows(_devicectl("device", "info", "apps", *target, "--include-default-apps"), "apps")
        app = next((a for a in apps if a.get("bundleIdentifier") == app_id), None)
        if not app:
            raise Error("APP_NOT_FOUND", f"未找到 {app_id}。")
        if not app.get("url") or _device_path(app["url"]).suffix != ".app":
            raise _invalid("devicectl")
        bundle = _device_path(app["url"])
        processes = _rows(_devicectl("device", "info", "processes", *target), "runningProcesses")
        pids = []
        for process in processes:
            executable = process.get("executable")
            if isinstance(executable, dict):
                executable = executable.get("path")
            if executable and _device_path(executable).parent == bundle:
                pids.append(process.get("processIdentifier"))
        if not pids:
            raise Error("APP_NOT_RUNNING", f"未找到 {app_id} 的运行进程。")
        if len(pids) != 1 or not isinstance(pids[0], int) or pids[0] <= 1:
            raise Error("AMBIGUOUS_PROCESS", "无法确定唯一的应用进程，已停止操作。")
        run("xcrun", "devicectl", "device", "process", "terminate", *target, "--pid", str(pids[0]))

    def _capture(self, device: Device, action: str, output: Path, duration: int = 0) -> None:
        if not self._supports("device", "capture", action):
            raise _unsupported(f"当前 Xcode 不支持 devicectl device capture {action}。")
        options = ["--duration", str(duration)] if duration else []
        run(
            "xcrun",
            "devicectl",
            "device",
            "capture",
            action,
            "--device",
            device.native_id,
            "--destination",
            output.resolve(),
            *options,
            timeout=duration + 30,
        )

    def screenshot(self, device: Device, output: Path) -> None:
        self._capture(device, "screenshot", output)

    def record(self, device: Device, output: Path, duration: int) -> None:
        self._capture(device, "screen-record", output, duration)

    def logs(self, device: Device, app_id: str | None, lines: int) -> str:
        args = ["idevicesyslog", *_mux(device), "--no-colors", "--exit"]
        if app_id:
            entries = self._entries(device, app_id)
            if not entries:
                raise Error("APP_NOT_FOUND", f"未找到 {app_id}。")
            executable = entries[0].get("CFBundleExecutable")
            if not executable or "|" in executable or executable.startswith("-"):
                raise _unsupported("无法从 Bundle ID 唯一确定日志进程。")
            args.extend(["-p", executable])
        output = capture_stream(*args, seconds=3)
        return "\n".join(output.splitlines()[-lines:])
