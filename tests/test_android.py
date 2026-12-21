"""Contract checks for ADB targeting and parser behavior, no devices required."""

from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest

from mobdeck.core import Device, Error, Package
from mobdeck.platforms import android

PHONE = Device("android", "192.0.2.12:5555", transport="network")
PREFIX = ("adb", "-s", PHONE.native_id)
DRIVER = android.AndroidDriver()


def result(out=b"", status=0, err=b""):
    if isinstance(out, str):
        out = out.encode()
    return CompletedProcess([], status, out, err)


@pytest.fixture
def adb(monkeypatch):
    runner = Mock()
    monkeypatch.setattr(android, "run", runner)
    return runner


def test_android_devices(adb):
    adb.return_value = result(
        "List of devices attached\n"
        "TEST01     device usb:3-1 product:pixel model:Pixel_Pro device:pixel transport_id:12\n"
        "TEST02     unauthorized usb:2-3 transport_id:18\n"
        "emulator-5554 device product:sdk_gphone64_arm64 model:sdk_gphone64_arm64 device:emu64a\n"
        "192.0.2.12:5555 offline transport_id:3\n"
        "adb-ABC-qwe._adb-tls-connect._tcp. device product:pixel transport_id:5\n"
        "TEST03     no permissions (missing udev rules?)\n\n"
    )
    usb, denied, emulator, offline, wifi, limited = DRIVER.devices()
    assert usb.model == "Pixel Pro"
    assert usb.transport == "usb"
    assert usb.state == "connected"
    assert denied.state == limited.state == "unauthorized"
    assert emulator.kind == "virtual"
    assert offline.id == "android:192.0.2.12:5555"
    assert offline.state == "offline"
    assert wifi.transport == offline.transport == "network"
    adb.assert_called_once_with("adb", "devices", "-l")


def test_android_discovery_empty_and_unparseable(adb):
    adb.return_value = result("List of devices attached\r\n\r\n")
    assert DRIVER.devices() == []
    adb.return_value = result("adb server version mismatch")
    with pytest.raises(Error) as error:
        DRIVER.devices()
    assert error.value.code == "DEVICE_LIST_INVALID"


def test_android_apps_and_version_lookup(adb):
    multiple = result("package:org.demo.dev versionCode:21\npackage:org.demo versionCode:5\n")
    adb.side_effect = [
        multiple,
        result("package:org.demo.dev versionCode:21\n"),
        multiple,
        result("    versionName=3.9.1\n"),
    ]
    assert len(DRIVER.apps(PHONE)) == 2
    assert DRIVER.app(PHONE, "org.demo") is None
    assert DRIVER.app(PHONE, "org.demo") == {
        "app_id": "org.demo",
        "name": "",
        "build": "5",
        "version": "3.9.1",
        "signing_id": "",
    }
    assert all(call.args[:3] == PREFIX for call in adb.call_args_list)


def test_android_install_preserves_paths_and_requires_positive_receipt(adb, tmp_path):
    package = Package(tmp_path / "Build 42.apk", "apk", "org.demo")
    adb.return_value = result("Performing Streamed Install\nSuccess\n")
    DRIVER.install(PHONE, package)
    assert adb.call_args.args == (*PREFIX, "install", "-r", "--user", "current", str(package.path))
    adb.return_value = result("Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE]\n")
    with pytest.raises(Error) as error:
        DRIVER.install(PHONE, package)
    assert error.value.code == "INSTALL_REJECTED"
    assert adb.call_count == 2  # no uninstall/reinstall on signature conflict


def test_android_launch_stop_uninstall_target_the_same_device(adb):
    adb.side_effect = [result("Status: ok\n"), result(), result("Success")]
    DRIVER.launch(PHONE, "org.demo", component=".App$Main")
    assert adb.call_args.args[-1] == "'org.demo/.App$Main'"
    DRIVER.stop(PHONE, "org.demo")
    DRIVER.uninstall(PHONE, "org.demo")
    assert all(c.args[:3] == PREFIX for c in adb.call_args_list)
    assert adb.call_args.args[3:] == ("uninstall", "--user", "current", "org.demo")


def test_android_launch_error_with_status_zero(adb):
    adb.return_value = result("Starting Intent\nError: Activity not started.\n")
    with pytest.raises(Error) as error:
        DRIVER.launch(PHONE, "org.demo")
    assert error.value.code == "LAUNCH_FAILED"


@pytest.mark.parametrize("bad", ["org.demo;whoami", "org.demo \n", "x&&id", "-W", "", "ab/c"])
def test_android_rejects_unsafe_remote_arguments_before_running_adb(adb, bad):
    with pytest.raises(Error):
        DRIVER.stop(PHONE, bad)
    with pytest.raises(Error):
        DRIVER.launch(PHONE, "org.demo", bad)
    adb.assert_not_called()


def test_android_screenshot_preserves_binary(adb, tmp_path):
    path = tmp_path / "image.png"
    png = b"\x89PNG\r\n\x1a\n\x00\xff\r\n"
    adb.return_value = result(png)
    DRIVER.screenshot(PHONE, path)
    assert path.read_bytes() == png
    adb.assert_called_once_with(*PREFIX, "exec-out", "screencap", "-p")
    adb.return_value = result("Capture failed.")
    with pytest.raises(Error):
        DRIVER.screenshot(PHONE, path)
    assert path.read_bytes() == png


def test_android_record_cleans_up_on_pull_failure(adb, tmp_path):
    adb.side_effect = [result(), Error("PULL_FAILED", "offline"), result()]
    with pytest.raises(Error) as error:
        DRIVER.record(PHONE, tmp_path / "out.mp4", duration=5)
    assert error.value.code == "PULL_FAILED"
    start, pull, cleanup = adb.call_args_list
    remote = start.args[-1]
    assert remote.startswith("/data/local/tmp/mobdeck-") and remote.endswith(".mp4")
    assert pull.args[:5] == (*PREFIX, "pull", remote)
    assert cleanup.args == (*PREFIX, "shell", "rm", "-f", remote)


def test_android_logs_no_fallback_when_pid_is_ambiguous(adb):
    adb.return_value = result("123 456\n")
    with pytest.raises(Error) as error:
        DRIVER.logs(PHONE, "org.demo", 2)
    assert error.value.code == "APP_PROCESS_UNAVAILABLE"
    assert adb.call_count == 1
    adb.side_effect = [result("999\n"), result("header\nline 1\nline 2\n")]
    assert DRIVER.logs(PHONE, "org.demo", 2) == "line 1\nline 2"
    assert "--pid=999" in adb.call_args.args


def test_android_runtime_with_fake_executable(tmp_path, monkeypatch):
    # Real subprocess path, including a space. Never connect to the local adb server.
    stub = tmp_path / "fake adb"
    stub.write_text("""#!/bin/sh
set -eu
if [ "$1" = devices ]; then
    printf 'List of devices attached\\n192.0.2.12:5555 device model:Device_Test\\n'
    exit 0
fi
[ "$1" = -s ] && [ "$2" = "192.0.2.12:5555" ] || exit 1
shift 2
case "$1" in
    install) [ "$5" = "$EXPECTED_APK" ] || exit 2; echo Success ;;
    shell)
        case "$2" in
            getprop) [ "$3" != ro.product.model ] || echo 'Device Test' ;;
            pm) echo 'package:org.demo versionCode:15' ;;
            dumpsys) echo '  versionName=2.1.1' ;;
            *) exit 3 ;;
        esac ;;
    *) exit 4 ;;
esac
""")
    stub.chmod(0o700)
    package = Package(tmp_path / "demo build.apk", "apk", "org.demo")
    monkeypatch.setenv("MOBDECK_ADB", str(stub))
    monkeypatch.setenv("EXPECTED_APK", str(package.path.resolve()))
    assert DRIVER.capabilities()["install"]
    (phone,) = DRIVER.devices()
    assert DRIVER.info(phone)["model"] == "Device Test"
    DRIVER.install(phone, package)
    assert DRIVER.app(phone, package.app_id)["build"] == "15"


def test_android_permissions_distinguish_runtime_users_and_install_overrides(adb):
    adb.side_effect = [
        result("10\n"),
        result("""Packages:
  Package [org.demo] (abcd):
    requested permissions:
      android.permission.INTERNET
      android.permission.CAMERA
      android.permission.RECORD_AUDIO
    install permissions:
      android.permission.INTERNET: granted=true
      android.permission.INTERNET: granted=false, flags=[ USER_SET ], userId=10
    User 0: installed=true
      runtime permissions:
        android.permission.CAMERA: granted=true
    User 10: installed=true
      runtime permissions:
        android.permission.CAMERA: granted=false, flags=[ USER_SET ]
        android.permission.RECORD_AUDIO: granted=true
Hidden system packages:
  Package [org.demo] (old):
    requested permissions:
      org.demo.OLD
"""),
    ]
    info = DRIVER.permissions(PHONE, "org.demo")
    assert info["user_id"] == 10
    assert info["requested"] == [
        "android.permission.CAMERA",
        "android.permission.INTERNET",
        "android.permission.RECORD_AUDIO",
    ]
    assert info["granted"] == ["android.permission.RECORD_AUDIO"]
    assert adb.call_args.args == (*PREFIX, "shell", "dumpsys", "package", "org.demo")


def test_android_permissions_missing_package_or_unsafe_input(adb):
    with pytest.raises(Error):
        DRIVER.permissions(PHONE, "org.demo;id")
    adb.assert_not_called()
    adb.side_effect = [result("0"), result("Unable to find package: org.demo")]
    with pytest.raises(Error) as error:
        DRIVER.permissions(PHONE, "org.demo")
    assert error.value.code == "APP_NOT_FOUND"


def test_android_foreground_activity_prefers_top_resumed_over_stale_tasks(adb):
    adb.return_value = result("""ACTIVITY MANAGER ACTIVITIES (dumpsys activity activities)
    mResumedActivity: ActivityRecord{1a u0 org.old/.Launcher t20}
    topResumedActivity=ActivityRecord{9b u10 org.demo/.Main$Inner t25}
""")
    assert DRIVER.activity(PHONE) == {
        "app_id": "org.demo",
        "component": "org.demo/.Main$Inner",
        "activity": "org.demo.Main$Inner",
    }
    assert adb.call_args.args == (*PREFIX, "shell", "dumpsys", "activity", "activities")


def test_android_foreground_activity_handles_legacy_and_unavailable(adb):
    adb.return_value = result("mResumedActivity: ActivityRecord{e4d5 u0 org.demo/org.demo.Main t5}")
    assert DRIVER.activity(PHONE)["activity"] == "org.demo.Main"
    adb.return_value = result("mResumedActivity: null\nTaskRecord{org.old/.Hidden}")
    with pytest.raises(Error) as error:
        DRIVER.activity(PHONE)
    assert error.value.code == "ACTIVITY_UNAVAILABLE"
