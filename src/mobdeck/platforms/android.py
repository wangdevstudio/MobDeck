"""Android device operations. ADB serials are opaque, including host:port targets."""

from __future__ import annotations

import re
import shlex
import uuid
from pathlib import Path

from mobdeck.core import Device, Error, Package
from mobdeck.runtime import find_tool, run

_PACKAGE = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)*")
_ACTIVITY = re.compile(r"\.?[A-Za-z_$][A-Za-z0-9_$]*(?:\.[A-Za-z_$][A-Za-z0-9_$]*)*")
_FAILURE = re.compile(
    r"^\s*(?:Failure\b|Error\b|Exception\b|Security exception|java\.lang\.|adb: error:)",
    re.IGNORECASE | re.MULTILINE,
)


def _package(value: str) -> str:
    if not _PACKAGE.fullmatch(value):
        raise Error("INVALID_APP_ID", "无效的 Android 应用 ID。", stage="input", exit_code=2)
    return value


def _adb(device: Device, *args, **kwargs):
    # A serial is exactly one local argv element. It never enters the remote shell.
    return run("adb", "-s", device.native_id, *args, **kwargs)


def _checked(proc, code: str, *, success: bool = False) -> str:
    """Some Android versions print PM/AM failures while returning exit status 0."""
    text = proc.stdout.decode(errors="replace").strip()
    combined = (text + "\n" + proc.stderr.decode(errors="replace")).strip()
    if (
        proc.returncode
        or _FAILURE.search(combined)
        or (success and "Success" not in combined.splitlines())
    ):
        raise Error(code, combined[-1000:] or "ADB 未返回成功状态。")
    return text


def _shell(device: Device, *args: str, code: str = "DEVICE_COMMAND_FAILED", **kwargs) -> str:
    # The ADB client joins shell arguments with spaces before sending them to sh.
    result = _adb(device, "shell", *map(shlex.quote, args), check=False, **kwargs)
    return _checked(result, code)


def _parse_devices(text: str) -> list[Device]:
    header = "List of devices attached"
    if header not in text:
        raise Error("DEVICE_LIST_INVALID", "无法解析 adb devices 输出。", stage="discover")
    devices = []
    for line in text.partition(header)[2].splitlines():
        if not line.strip():
            continue
        fields = line.split()
        if len(fields) < 2:
            raise Error("DEVICE_LIST_INVALID", "ADB 设备记录不完整。", stage="discover")
        serial, state = fields[:2]
        meta = dict(pair.split(":", 1) for pair in fields[2:] if ":" in pair)
        status = {
            "device": "connected",
            "unauthorized": "unauthorized",
            "offline": "offline",
            "no": "unauthorized",
            "authorizing": "unauthorized",
        }.get(state, "unknown")
        model = meta.get("model", "").replace("_", " ")
        virtual = serial.startswith("emulator-") or meta.get("device", "").startswith(
            ("emulator_", "emu64", "generic_x86", "generic_arm64")
        )
        network = ":" in serial or "_adb-tls-connect._tcp" in serial
        devices.append(
            Device(
                "android",
                serial,
                state=status,
                name=model or meta.get("device", ""),
                model=model,
                kind="virtual" if virtual else "physical",
                transport="network" if network else ("unknown" if virtual else "usb"),
                extra={"adb_state": state, "product": meta.get("product", "")},
            )
        )
    return devices


def _packages(text: str) -> list[dict]:
    apps = []
    for line in text.splitlines():
        if not line.strip():
            continue
        match = re.fullmatch(r"package:([\w.]+)(?:\s+versionCode:(\d+))?", line.strip())
        if not match:
            raise Error("APP_LIST_INVALID", "无法解析 Android 软件包列表。")
        apps.append(
            {"app_id": match[1], "name": "", "version": "", "build": match[2] or "", "signing_id": ""}
        )
    return apps


def _permissions(dump: str, app_id: str, user_id: int) -> dict:
    """Read the installed package's grants, ignoring other profiles and old system copies."""
    header = re.search(rf"(?m)^[ \t]*Package \[{re.escape(app_id)}\].*$", dump)
    if not header:
        raise Error("APP_NOT_FOUND", f"未找到应用 {app_id} 的软件包记录。")
    requested = set()
    grants = {}
    section = ""
    user = None
    found_user = False
    for raw in dump[header.end() :].splitlines():
        line = raw.strip()
        if not line:
            continue
        if not raw[0].isspace() or line.startswith("Package ["):
            break
        match = re.match(r"User (\d+):", line)
        if match:
            user = int(match[1])
            if user == user_id:
                found_user = "installed=false" not in line
            section = ""
        elif line in {"requested permissions:", "install permissions:", "runtime permissions:"}:
            section = line
        elif section == "requested permissions:" and re.fullmatch(r"[\w.$-]+", line):
            requested.add(line)
        elif section in {"install permissions:", "runtime permissions:"}:
            permission = re.match(r"([\w.$-]+):\s*granted=(true|false)\b", line)
            if not permission:
                section = ""
                continue
            # Android prints install-time overrides inline and runtime grants under User N.
            override = re.search(r"\buserId=(\d+)\b", line)
            owner = int(override[1]) if override else user
            if owner is None or owner == user_id:
                grants[permission[1]] = permission[2] == "true"
        else:
            section = ""
    if user is not None and not found_user:
        raise Error("APP_NOT_FOUND", f"当前 Android 用户未安装 {app_id}。")
    return {
        "app_id": app_id,
        "user_id": user_id,
        "requested": sorted(requested),
        "granted": sorted(name for name, allowed in grants.items() if allowed),
    }


class AndroidDriver:
    platform = "android"
    image_ext = ".png"
    video_ext = ".mp4"

    def capabilities(self) -> dict[str, bool]:
        available = bool(find_tool("adb"))
        return dict.fromkeys(
            (
                "devices",
                "info",
                "apps",
                "install",
                "launch",
                "stop",
                "uninstall",
                "screenshot",
                "record",
                "logs",
                "permissions",
                "activity",
            ),
            available,
        )

    def devices(self) -> list[Device]:
        result = run("adb", "devices", "-l")
        return _parse_devices(result.stdout.decode(errors="replace"))

    def info(self, device: Device) -> dict:
        props = {
            "model": "ro.product.model",
            "manufacturer": "ro.product.manufacturer",
            "os_version": "ro.build.version.release",
            "api_level": "ro.build.version.sdk",
            "abi": "ro.product.cpu.abi",
            "security_patch": "ro.build.version.security_patch",
        }
        return {key: _shell(device, "getprop", prop) for key, prop in props.items()}

    def apps(self, device: Device) -> list[dict]:
        text = _shell(device, "pm", "list", "packages", "--user", "current", "--show-versioncode")
        return _packages(text)

    def permissions(self, device: Device, app_id: str) -> dict:
        _package(app_id)
        user = _shell(device, "am", "get-current-user")
        if not re.fullmatch(r"[0-9]+", user):
            raise Error("USER_UNKNOWN", "无法确定当前 Android 用户。")
        return _permissions(_shell(device, "dumpsys", "package", app_id), app_id, int(user))

    def activity(self, device: Device) -> dict:
        dump = _shell(device, "dumpsys", "activity", "activities")
        # Prefer the top-resumed activity on multi-window Android releases.
        for field in ("topResumedActivity", "mResumedActivity", "ResumedActivity"):
            match = re.search(rf"(?m)^[ \t]*{field}[ \t]*[:=].*?\b([\w.]+)/([\w.$]+)(?=[\s}}])", dump)
            if match:
                app_id, activity = match.groups()
                return {
                    "app_id": app_id,
                    "activity": app_id + activity if activity.startswith(".") else activity,
                    "component": f"{app_id}/{activity}",
                }
        raise Error("ACTIVITY_UNAVAILABLE", "设备没有报告当前前台 Activity。")

    def app(self, device: Device, app_id: str) -> dict | None:
        # pm's optional filter is a substring match. Never select the first partial hit.
        text = _shell(
            device, "pm", "list", "packages", "--user", "current", "--show-versioncode", _package(app_id)
        )
        item = next((p for p in _packages(text) if p["app_id"] == app_id), None)
        if item is None:
            return None
        dump = _shell(device, "dumpsys", "package", app_id)
        match = re.search(r"^\s*versionName=(.*)$", dump, re.MULTILINE)
        if match:
            item["version"] = match[1].strip()
        return item

    def install(self, device: Device, package: Package) -> None:
        if package.format != "apk":
            raise Error(
                "PACKAGE_PLATFORM_MISMATCH", "Android 安装需要 APK。", stage="input", exit_code=2
            )
        _package(package.app_id)
        proc = _adb(
            device,
            "install",
            "-r",
            "--user",
            "current",
            str(package.path.resolve()),
            check=False,
            timeout=900,
        )
        _checked(proc, "INSTALL_REJECTED", success=True)

    def uninstall(self, device: Device, app_id: str) -> None:
        result = _adb(device, "uninstall", "--user", "current", _package(app_id), check=False)
        _checked(result, "UNINSTALL_REJECTED", success=True)

    def launch(self, device: Device, app_id: str, component: str | None = None) -> None:
        _package(app_id)
        if component is None:
            args = (
                "-a",
                "android.intent.action.MAIN",
                "-c",
                "android.intent.category.LAUNCHER",
                "-p",
                app_id,
            )
        else:
            activity = component.removeprefix(app_id + "/")
            if not _ACTIVITY.fullmatch(activity):
                raise Error(
                    "INVALID_COMPONENT",
                    "Activity 格式错误或组件不属于目标应用。",
                    stage="input",
                    exit_code=2,
                )
            args = ("-n", f"{app_id}/{activity}")
        response = _shell(device, "am", "start", "-W", "--user", "current", *args, code="LAUNCH_FAILED")
        status = re.search(r"^Status:\s*(\S+)", response, re.MULTILINE)
        if status and status[1] != "ok":
            raise Error("LAUNCH_FAILED", f"Android 启动状态为 {status[1]}。")

    def stop(self, device: Device, app_id: str) -> None:
        _shell(device, "am", "force-stop", "--user", "current", _package(app_id), code="STOP_FAILED")

    def screenshot(self, device: Device, output: Path) -> None:
        data = _adb(device, "exec-out", "screencap", "-p").stdout
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise Error("CAPTURE_FAILED", "screencap 未返回 PNG 数据。")
        output.write_bytes(data)

    def record(self, device: Device, output: Path, duration: int) -> None:
        if not 1 <= duration <= 180:
            raise Error("INVALID_DURATION", "Android 录屏支持 1 到 180 秒。", stage="input", exit_code=2)
        remote = f"/data/local/tmp/mobdeck-{uuid.uuid4().hex}.mp4"
        try:
            _shell(
                device,
                "screenrecord",
                "--time-limit",
                str(duration),
                remote,
                timeout=duration + 30,
                code="RECORD_FAILED",
            )
            _adb(device, "pull", remote, str(output.resolve()), timeout=180)
        finally:
            # Never mask the original recording failure if the transport went away.
            try:
                _adb(device, "shell", "rm", "-f", remote, check=False, timeout=10)
            except Error:
                pass

    def logs(self, device: Device, app_id: str | None, lines: int) -> str:
        if lines <= 0:
            raise Error("INVALID_LINES", "日志行数必须为正整数。", stage="input", exit_code=2)
        args = ["logcat", "-d", "-v", "threadtime", "-t", str(lines)]
        if app_id:
            pid = _adb(device, "shell", "pidof", _package(app_id), check=False)
            number = pid.stdout.strip()
            if pid.returncode or not re.fullmatch(rb"[1-9]\d*", number):
                raise Error("APP_PROCESS_UNAVAILABLE", "无法确定唯一的应用主进程，请确认应用正在运行。")
            args.append("--pid=" + number.decode())
        text = _adb(device, *args).stdout.decode(errors="replace")
        return "\n".join(text.splitlines()[-lines:])
