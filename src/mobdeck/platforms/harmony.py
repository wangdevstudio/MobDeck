"""HarmonyOS NEXT devices reachable through an existing HDC connection."""

from __future__ import annotations

import json
import re
import secrets
import tempfile
import time
from dataclasses import replace
from pathlib import Path

from mobdeck.core import Device, Error, Package
from mobdeck.runtime import find_tool, run

_BUNDLE = re.compile(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+")
_SYMBOL = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_CONNECT_KEY = re.compile(r"[A-Za-z0-9_:\[][A-Za-z0-9_.:%\[\]-]*")
_FAILURE = re.compile(r"(?im)^\s*(?:\[(?:fail|error)\]|error:|failed to |/system/bin/sh:)")
_STATES = {
    "connected": "connected",
    "ready": "connected",
    "offline": "offline",
    "unauthorized": "unauthorized",
    "unknown": "unknown",
}


def _valid(value: str, pattern: re.Pattern = _SYMBOL) -> str:
    # hdc shell evaluates its arguments on the device even if the host process
    # was started with shell=False. Only validated names can reach that shell.
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise Error("INVALID_ARGUMENT", "鸿蒙应用、模块或设备标识无效。", stage="input", exit_code=2)
    return value


def _hdc(
    *args: str | Path, code: str = "HDC_FAILED", success: str | None = None, timeout: float | None = None
) -> str:
    result = run("hdc", *args, check=False, timeout=timeout)
    stdout = result.stdout.decode(errors="replace").strip()
    stderr = result.stderr.decode(errors="replace").strip()
    combined = f"{stdout}\n{stderr}".strip()
    # hdc may report a failed remote action with a zero process exit code.
    if (
        result.returncode
        or _FAILURE.search(combined)
        or (success and not re.search(success, combined, re.IGNORECASE))
    ):
        detail = combined[-500:] or f"hdc 返回码 {result.returncode}，没有收到操作确认"
        raise Error(code, detail, stage="hdc")
    return stdout


def _target(device: Device, *args: str | Path, **kwargs) -> str:
    key = _valid(device.native_id, _CONNECT_KEY)
    if key.lower() in ("any", "all") or device.platform != "harmony":
        raise Error("INVALID_ARGUMENT", "请指定鸿蒙设备的完整连接标识。", stage="select", exit_code=2)
    return _hdc("-t", key, *args, **kwargs)


def _param(device: Device, field: str) -> str:
    value = _target(device, "shell", "param", "get", field)
    return "" if value.lower().startswith(("get parameter failed", "parameter not found")) else value


def _parse_devices(output: str) -> list[Device]:
    lines = [s.strip() for s in output.splitlines() if s.strip() and not s.lstrip().startswith("[Info]")]
    if lines == ["[Empty]"]:
        return []
    devices = []
    for line in lines:
        items = line.split()
        if len(items) < 3 or items[2].lower() not in _STATES:
            raise Error("HDC_OUTPUT_INVALID", "无法解析 hdc list targets -v 输出。", stage="discover")
        key, mode, state, *name = items
        transport = {"USB": "usb", "TCP": "network"}.get(mode.upper(), "unknown")
        if name and name[-1].lower() in {"hdc", "hdc_ext"}:
            name.pop()
        devices.append(
            Device(
                "harmony",
                _valid(key, _CONNECT_KEY),
                state=_STATES[state.lower()],
                name=" ".join(name),
                transport=transport,
                kind="unknown",
            )
        )
    if not devices:
        raise Error("HDC_OUTPUT_INVALID", "hdc 未返回设备状态。", stage="discover")
    return devices


def _bundle_info(device: Device, app_id: str) -> dict:
    raw = _target(device, "shell", "bm", "dump", "-n", _valid(app_id, _BUNDLE))
    try:
        # Bundle Manager commonly prints "bundle.name:" above the JSON object.
        info = json.loads(raw[raw.index("{") :])
    except ValueError as exc:
        raise Error("HDC_OUTPUT_INVALID", "无法解析 bm dump -n 的应用信息。", stage="query") from exc
    if not isinstance(info, dict):
        raise Error("HDC_OUTPUT_INVALID", "应用信息格式无效。", stage="query")
    details = info.get("applicationInfo") or info.get("appInfo") or {}
    if not isinstance(details, dict):
        raise Error("HDC_OUTPUT_INVALID", "应用信息格式无效。", stage="query")
    if (info.get("bundleName") or info.get("name") or details.get("bundleName")) != app_id:
        raise Error("HDC_OUTPUT_INVALID", "设备返回的应用标识与目标不一致。", stage="query")
    return {**details, **info}


def _entry(info: dict) -> tuple[str, str | None]:
    items = info.get("hapModuleInfos", [])
    if not isinstance(items, list):
        raise Error("HDC_OUTPUT_INVALID", "应用模块列表格式无效。", stage="query")
    modules = [m for m in items if isinstance(m, dict) and m.get("mainElementName")]
    entry = [
        m
        for m in modules
        if m.get("isEntry") is True
        or (m.get("moduleName") and m["moduleName"] == info.get("entryModuleName"))
    ]
    choices = entry or modules
    if len(choices) != 1:
        raise Error(
            "ABILITY_REQUIRED",
            "无法唯一确定入口 Ability，请显式指定 Ability 和模块。",
            stage="select",
            exit_code=4,
        )
    return choices[0]["mainElementName"], choices[0].get("moduleName") or None


class HarmonyDriver:
    platform = "harmony"
    image_ext = ".jpeg"
    video_ext = ".mp4"

    def capabilities(self) -> dict[str, bool]:
        present = bool(find_tool("hdc"))
        actions = (
            "devices",
            "info",
            "apps",
            "install",
            "launch",
            "stop",
            "uninstall",
            "screenshot",
            "logs",
        )
        return {**dict.fromkeys(actions, present), "record": present and bool(find_tool("ffmpeg"))}

    def devices(self) -> list[Device]:
        items = _parse_devices(_hdc("list", "targets", "-v"))
        for index, device in enumerate(items):
            if device.state == "connected":
                model = _param(device, "const.product.model")
                if model:
                    kind = "virtual" if model.lower() == "emulator" else "physical"
                    items[index] = replace(device, model=model, kind=kind)
        return items

    def info(self, device: Device) -> dict:
        return {
            **device.as_dict(),
            "model": device.model or _param(device, "const.product.model"),
            "os_version": _param(device, "const.product.software.version"),
            "harmony_api": _param(device, "const.product.os.dist.apiname"),
            "openharmony_api": _param(device, "const.ohos.apiversion"),
            "record_mode": "定时截图，使用本机 FFmpeg 编码无声 MP4，帧率取决于设备连接速度。",
        }

    def apps(self, device: Device) -> list[dict]:
        raw = _target(device, "shell", "bm", "dump", "-a")
        ids = sorted({s.strip() for s in raw.splitlines() if _BUNDLE.fullmatch(s.strip())})
        # Even a fresh phone has system bundles. Never treat an unrecognized
        # inventory as proof that a particular application is absent.
        if not ids:
            raise Error("HDC_OUTPUT_INVALID", "无法确认已安装应用列表。", stage="query")
        return [
            {"app_id": key, "name": key, "version": "", "build": "", "signing_id": ""} for key in ids
        ]

    def app(self, device: Device, app_id: str) -> dict | None:
        _valid(app_id, _BUNDLE)
        if not any(row["app_id"] == app_id for row in self.apps(device)):
            return None
        info = _bundle_info(device, app_id)
        return {
            "app_id": app_id,
            "name": str(info.get("label") or app_id),
            "version": str(info.get("versionName", "")),
            "build": str(info.get("versionCode", "")),
            "signing_id": "",
        }

    def install(self, device: Device, package: Package) -> None:
        if package.format != "hap":
            raise Error(
                "PACKAGE_PLATFORM_MISMATCH", "鸿蒙端需要 HAP 安装包。", stage="input", exit_code=2
            )
        _target(
            device,
            "install",
            package.path.resolve(),
            code="INSTALL_REJECTED",
            success=r"\binstall bundle successfully\b",
            timeout=300,
        )

    def launch(self, device: Device, app_id: str, component: str | None = None) -> None:
        ability, module = (component, None) if component else _entry(_bundle_info(device, app_id))
        self.launch_ability(device, app_id, ability, module)

    def launch_ability(
        self, device: Device, app_id: str, ability: str, module: str | None = None
    ) -> None:
        args = ["aa", "start", "-b", _valid(app_id, _BUNDLE), "-a", _valid(ability)]
        if module is not None:
            args.extend(["-m", _valid(module)])
        _target(
            device,
            "shell",
            " ".join(args),
            code="LAUNCH_FAILED",
            success=r"\bstart ability successfully\b",
        )

    def stop(self, device: Device, app_id: str) -> None:
        _target(
            device,
            "shell",
            "aa",
            "force-stop",
            _valid(app_id, _BUNDLE),
            code="STOP_FAILED",
            success=r"\bforce stop process successfully\b",
        )

    def uninstall(self, device: Device, app_id: str) -> None:
        _target(
            device,
            "uninstall",
            _valid(app_id, _BUNDLE),
            code="UNINSTALL_FAILED",
            success=r"\buninstall bundle successfully\b",
        )

    def logs(self, device: Device, app_id: str | None, lines: int) -> str:
        # The tail operation (-z) already runs in non-blocking mode.
        args = ["hilog", "-z", str(int(lines))]
        if app_id is not None:
            pid = _target(device, "shell", "pidof", _valid(app_id, _BUNDLE))
            if not re.fullmatch("[0-9]+", pid):
                raise Error(
                    "APP_PID_UNAVAILABLE", "无法确定应用主进程 PID，请先启动目标应用。", stage="query"
                )
            args.extend(["-P", pid])
        out = _target(device, "shell", *args, code="LOGS_FAILED")
        return "\n".join(out.splitlines()[-lines:])

    def screenshot(self, device: Device, output: Path) -> None:
        remote = f"/data/local/tmp/mobdeck-{secrets.token_hex(12)}.jpeg"
        try:
            _target(device, "shell", "snapshot_display", "-f", remote, code="CAPTURE_FAILED")
            _target(device, "file", "recv", remote, output.resolve(), code="CAPTURE_FAILED")
            if not output.is_file() or not output.stat().st_size:
                raise Error("CAPTURE_FAILED", "设备未传回截图。", stage="capture")
        finally:
            _target(device, "shell", "rm", "-f", remote, code="CLEANUP_FAILED")

    def record(self, device: Device, output: Path, duration: int) -> None:
        # HDC has no portable screenrecord subcommand. Sample without toggling
        # the system recorder or accessing the user's media library.
        if not find_tool("ffmpeg"):
            raise Error("TOOL_MISSING", "鸿蒙录屏需要本机 FFmpeg。", stage="preflight", exit_code=3)
        if duration < 1:
            raise Error("INVALID_ARGUMENT", "录制时长应大于零。", stage="input", exit_code=2)
        with tempfile.TemporaryDirectory(prefix="mobdeck-harmony-") as temp:
            root = Path(temp)
            manifest = root / "frames.ffconcat"
            frames = []
            start = time.monotonic()
            while not frames or time.monotonic() - start < duration:
                frame = root / f"frame-{len(frames)}.jpeg"
                before = time.monotonic()
                self.screenshot(device, frame)
                remaining = min(0.2, duration - (before - start)) - (time.monotonic() - before)
                if remaining > 0:
                    time.sleep(remaining)
                frames.append((frame.name, time.monotonic() - before))
            entries = [f"file {name}\nduration {span:.6f}" for name, span in frames]
            # concat uses the next timestamp to determine the last frame's duration.
            manifest.write_text("\n".join(entries) + f"\nfile {frames[-1][0]}\n", encoding="ascii")
            run(
                "ffmpeg",
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-n",
                "-f",
                "concat",
                "-safe",
                "1",
                "-i",
                manifest,
                "-t",
                str(duration),
                "-an",
                "-vf",
                "fps=5,pad=ceil(iw/2)*2:ceil(ih/2)*2",
                "-pix_fmt",
                "yuv420p",
                "-c:v",
                "libx264",
                "-movflags",
                "+faststart",
                output,
                timeout=max(90, duration * 2),
            )
