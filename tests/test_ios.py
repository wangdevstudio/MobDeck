"""No physical devices required. Emulate the two tool families' wire formats."""

import json
import plistlib
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from mobdeck.core import Device, Error, Package
from mobdeck.platforms import ios

DEVICE = Device("ios", "UDI001")
APP = {
    "CFBundleIdentifier": "org.sample.demo",
    "CFBundleName": "Demo",
    "CFBundleExecutable": "Demo",
    "CFBundleShortVersionString": "2.1",
    "CFBundleVersion": "20",
    "Entitlements": {"application-identifier": "TEAM.org.sample.demo"},
}


def core_record(uid, state="connected", pairing="paired"):
    return {
        "identifier": "CORE-" + uid,
        "properties": {
            "hardware": {"platform": "iOS", "udid": uid, "marketingName": "iPhone"},
            "connection": {"state": state, "pairingState": pairing, "transportType": "wireless"},
            "software": {"osVersionNumber": {"stringValue": "27.2"}},
            "state": {"name": "Test phone"},
        },
    }


@pytest.fixture
def tools(monkeypatch):
    calls, replies = [], {}

    def run(*args, **kwargs):
        args = tuple(map(str, args))
        calls.append(args)
        key = args[: args.index("--json-output")] if "--json-output" in args else args
        if key[-1] == "--help":
            return CompletedProcess(args, replies.get(key, 0), b"", b"")
        value = replies[key]
        if isinstance(value, Exception):
            raise value
        if isinstance(value, CompletedProcess):
            return value
        if "--json-output" in args:
            Path(args[-1]).write_text(json.dumps({"result": value}))
            value = b"human output is ignored"
        return CompletedProcess(args, 0, value, b"")

    monkeypatch.setattr(ios, "run", run)
    monkeypatch.setattr(ios, "find_tool", lambda name: "/mock/" + name)
    return calls, replies


def test_device_dedup_prefers_usb_keeps_network_and_rejects_stale_or_simulator(tools):
    _, replies = tools
    replies["idevice_id", "-l"] = b"UDI001\nUDI003\nOTHER\n"
    replies["idevice_id", "-n"] = b"UDI001\nUDI002\n"
    replies["xcrun", "devicectl", "list", "devices"] = {
        "devices": [
            core_record("UDI001"),
            core_record("UDI002"),
            core_record("UDI003", "disconnected", "unpaired"),
            core_record("OLD", "disconnected"),
            dict(core_record("SIM"), visibilityClass="simulators"),
            core_record(""),
            {"hardwareProperties": {"platform": "tvOS", "udid": "OTHER"}},
        ]
    }
    devices = {d.native_id: d for d in ios.IOSDriver().devices()}
    assert set(devices) == {"UDI001", "UDI002", "UDI003"}
    assert devices["UDI001"].transport == "usb"
    assert devices["UDI001"].extra["coredevice_id"] == "CORE-UDI001"
    assert devices["UDI001"].os_version == "27.2"
    assert devices["UDI002"].transport == "network"
    assert devices["UDI003"].state == "unauthorized"


def test_legacy_devicectl_details_are_scoped_and_filtered(tools):
    _, replies = tools
    replies["xcrun", "devicectl", "device", "info", "details", "--device", "UDI001"] = {
        "hardwareProperties": {
            "platform": "iOS",
            "udid": "UDI001",
            "productType": "iPhone13,1",
            "serialNumber": "sensitive",
        },
        "deviceProperties": {
            "name": "Test phone",
            "osVersionNumber": "18.1",
            "developerModeStatus": "enabled",
        },
        "connectionProperties": {"tunnelState": "connected", "transportType": "wired"},
    }
    data = ios.IOSDriver().info(DEVICE)
    assert data["os_version"] == "18.1"
    assert data["model"] == "iPhone13,1"
    assert data["extra"]["developer_mode"] == "enabled"
    assert "sensitive" not in str(data)


def test_no_xcode_can_still_list_and_read_info(tools, monkeypatch):
    _, replies = tools
    monkeypatch.setattr(ios, "find_tool", lambda name: name if name != "xcrun" else None)
    replies["idevice_id", "-l"] = b"UDI001\n"
    replies["idevice_id", "-n"] = b""
    replies["ideviceinfo", "-u", "UDI001", "-s", "-x"] = plistlib.dumps({"ProductVersion": "17.2"})
    driver = ios.IOSDriver()
    assert driver.devices() == [DEVICE]
    assert driver.info(DEVICE)["os_version"] == "17.2"
    assert not driver.capabilities()["screenshot"]


def test_install_target_version_and_identity_not_taken_from_other_app(tools, tmp_path):
    _, replies = tools
    driver = ios.IOSDriver()
    network = Device("ios", "UDI002", transport="network")
    base = ("ideviceinstaller", "-u", "UDI002", "-n")
    package = Package(tmp_path / "A B.ipa", "ipa", "org.sample.demo")
    replies[*base, "install", str(package.path.resolve())] = b"Install: Complete"
    driver.install(network, package)
    replies[*base, "list", "--all", "-b", package.app_id, "--xml"] = plistlib.dumps(
        [
            dict(APP, CFBundleIdentifier="org.other.app", CFBundleVersion="99"),
            APP,
        ]
    )
    assert driver.app(network, package.app_id) == {
        "app_id": package.app_id,
        "name": "Demo",
        "version": "2.1",
        "build": "20",
        "signing_id": "TEAM.org.sample.demo",
    }


def test_failure_on_zero_exit_install_error(tools, tmp_path):
    _, replies = tools
    package = Package(tmp_path / "broken.ipa", "ipa", "org.sample.demo")
    replies["ideviceinstaller", "-u", "UDI001", "install", str(package.path.resolve())] = (
        b"Install: VerifyingApplication (40%)ERROR: Install failed. ApplicationVerificationFailed"
    )
    with pytest.raises(Error, match="ApplicationVerificationFailed") as exc:
        ios.IOSDriver().install(DEVICE, package)
    assert exc.value.code == "INSTALL_REJECTED"


def test_stop_matches_full_install_url_and_skips_extensions(tools):
    calls, replies = tools
    base = ("xcrun", "devicectl", "device", "info")
    target = ("--device", "UDI001")
    replies[*base, "apps", *target, "--include-default-apps"] = {
        "apps": [
            {"bundleIdentifier": "org.example.test", "url": "file:///var/MINE/Test%20Name.app/"},
        ]
    }
    replies[*base, "processes", *target] = {
        "runningProcesses": [
            {"processIdentifier": 2, "executable": "file:///var/OTHER/Test%20Name.app/Test"},
            {
                "processIdentifier": 5,
                "executable": "file:///var/MINE/Test%20Name.app/Widgets.appex/Test",
            },
            {"processIdentifier": 7, "executable": "file:////private/var/MINE/Test%20Name.app/Test"},
        ]
    }
    stop = ("xcrun", "devicectl", "device", "process", "terminate", *target, "--pid", "7")
    replies[stop] = b""
    ios.IOSDriver().stop(DEVICE, "org.example.test")
    assert calls[-1] == stop


def test_capture_requires_individual_tool_support(tools, tmp_path):
    calls, replies = tools
    prefix = ("xcrun", "devicectl", "device", "capture")
    replies[*prefix, "screenshot", "--help"] = 64
    output = tmp_path / "screen.mp4"
    replies[
        *prefix,
        "screen-record",
        "--device",
        "UDI001",
        "--destination",
        str(output.resolve()),
        "--duration",
        "3",
    ] = b""
    driver = ios.IOSDriver()
    with pytest.raises(Error) as exc:
        driver.screenshot(DEVICE, tmp_path / "screen.png")
    assert exc.value.code == "CAPABILITY_UNAVAILABLE"
    driver.record(DEVICE, output, 3)
    assert calls[-1][-2:] == ("--duration", "3")


def test_app_filter_uses_executable_not_bundle_id(tools, monkeypatch):
    _, replies = tools
    replies["ideviceinstaller", "-u", "UDI001", "list", "--all", "-b", "org.sample.demo", "--xml"] = (
        plistlib.dumps([APP])
    )

    def stream(*args, seconds):
        assert args[-2:] == ("-p", "Demo")
        assert seconds == 3
        return "first\nsecond\n"

    monkeypatch.setattr(ios, "capture_stream", stream)
    assert ios.IOSDriver().logs(DEVICE, "org.sample.demo", 1) == "second"


def test_never_launch_paths_or_options(tools):
    calls, _ = tools
    for app in ("--help", "/var/private/app", ""):
        with pytest.raises(Error) as exc:
            ios.IOSDriver().launch(DEVICE, app)
        assert exc.value.code == "INVALID_APP_ID"
    assert not calls


def test_incomplete_app_records_are_not_treated_as_absent(tools):
    _, replies = tools
    replies["ideviceinstaller", "-u", "UDI001", "list", "--all", "-b", "org.sample.demo", "--xml"] = (
        b'<?xml version="1.0"?><plist version="1.0">'
    )
    with pytest.raises(Error) as exc:
        ios.IOSDriver().app(DEVICE, "org.sample.demo")
    assert exc.value.code == "INVALID_TOOL_OUTPUT"


def test_list_nonzero_with_invalid_udid_does_not_silently_pick_a_target(tools):
    _, replies = tools
    replies["idevice_id", "-l"] = b"ERROR: Access denied.\n"
    with pytest.raises(Error) as exc:
        ios.IOSDriver().devices()
    assert exc.value.code == "INVALID_TOOL_OUTPUT"
