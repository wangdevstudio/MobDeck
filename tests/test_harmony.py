"""HDC response fixtures. These tests never start HDC or touch a phone."""

import json
import subprocess
from pathlib import Path

import pytest

from mobdeck.core import Device, Error, Package
from mobdeck.platforms import harmony

PHONE = Device("harmony", "10.0.0.42:1099", model="demo", transport="network")
DRIVER = harmony.HarmonyDriver()
APP = "com.example.demo"
BUNDLE = (
    APP
    + ":\n"
    + json.dumps(
        {
            "name": APP,
            "appInfo": {"versionName": "1.2", "versionCode": 10},
            "hapModuleInfos": [{"mainElementName": "StartAbility", "moduleName": "entry"}],
        }
    )
)
INVENTORY = "ID: 100\n  com.example.other\n    com.example.demo\n"


@pytest.fixture
def stub(monkeypatch):
    def prepare(*responses):
        pending = iter(responses)
        calls = []

        def exec_fake(*args, **kw):
            calls.append(args)
            reply = next(pending)
            if callable(reply):
                reply = reply(*args)
            return subprocess.CompletedProcess(args, 0, reply.encode("utf-8"), b"")

        monkeypatch.setattr(harmony, "run", exec_fake)
        return calls

    return prepare


def test_devices(stub):
    calls = stub(
        "ABC USB Connected Test device hdc\n"
        "10.0.0.42:1099 TCP Connected phone hdc\n"
        "127.0.0.1:5555 TCP Ready localhost hdc\n"
        "XYZ USB Unauthorized phone hdc\n"
        "old USB Offline phone hdc",
        "X1",
        "Z1",
        "emulator",
    )
    usb, tcp, virtual, denied, offline = DRIVER.devices()
    assert calls[0] == ("hdc", "list", "targets", "-v")
    assert len(calls) == 4  # Do not query unauthorized or offline targets.
    assert usb.id == "harmony:ABC" and usb.name == "Test device" and usb.kind == "physical"
    assert tcp.id == PHONE.id and tcp.transport == "network"
    assert virtual.kind == "virtual"
    assert (denied.state, offline.state) == ("unauthorized", "offline")
    assert [call[2] for call in calls[1:]] == ["ABC", PHONE.native_id, "127.0.0.1:5555"]


def test_discovery_failure_is_not_empty(stub):
    stub("[Info]Server started\n[Empty]", "[Fail]Server not available", "unrecognized output")
    assert DRIVER.devices() == []
    for _ in range(2):
        with pytest.raises(Error):
            DRIVER.devices()


def test_info(stub, monkeypatch):
    calls = stub("HarmonyOS 6", "6.0.0", "20")
    info = DRIVER.info(PHONE)
    assert info["harmony_api"] == "6.0.0" and info["openharmony_api"] == "20"
    assert all(command[1:3] == ("-t", PHONE.native_id) for command in calls)
    monkeypatch.setattr(harmony, "find_tool", lambda tool: tool if tool == "hdc" else None)
    assert not DRIVER.capabilities()["record"] and DRIVER.capabilities()["screenshot"]


def test_installed_application(stub):
    stub(INVENTORY, BUNDLE, INVENTORY, "error: wrong parameters")
    assert DRIVER.app(PHONE, APP) == {
        "app_id": APP,
        "name": APP,
        "version": "1.2",
        "build": "10",
        "signing_id": "",
    }
    assert DRIVER.app(PHONE, "com.example.absent") is None
    with pytest.raises(Error):
        DRIVER.app(PHONE, APP)


@pytest.mark.parametrize("metadata", ["invalid", '{"name":"org.someone.else"}'])
def test_bad_bundle_info_fails(stub, metadata):
    stub(INVENTORY, metadata)
    with pytest.raises(Error, match="应用"):
        DRIVER.app(PHONE, APP)


def test_install_hap_without_granting_permissions(stub, tmp_path):
    calls = stub(
        "[Info]App install path:file msg:install bundle successfully.\nAppMod finish.",
        "[Fail]install bundle failed",
        "[Info]AppMod finish.",
    )
    package = Package(tmp_path / "demo space.hap", "hap", APP)
    DRIVER.install(PHONE, package)
    assert calls[0] == ("hdc", "-t", PHONE.native_id, "install", package.path.resolve())
    for _ in range(2):
        with pytest.raises(Error) as exc:
            DRIVER.install(PHONE, package)
        assert exc.value.code == "INSTALL_REJECTED"


def test_lifecycle(stub):
    calls = stub(
        BUNDLE,
        "start ability successfully.",
        "force stop process successfully.",
        "uninstall bundle successfully.",
    )
    DRIVER.launch(PHONE, APP)
    DRIVER.stop(PHONE, APP)
    DRIVER.uninstall(PHONE, APP)
    assert calls[1][-1] == f"aa start -b {APP} -a StartAbility -m entry"
    assert calls[2][-3:] == ("aa", "force-stop", APP)
    assert calls[3][-2:] == ("uninstall", APP)
    assert all(call[:3] == ("hdc", "-t", PHONE.native_id) for call in calls)


def test_explicit_ability(stub):
    calls = stub("start ability successfully.")
    DRIVER.launch_ability(PHONE, APP, "Inbox", "mail")
    assert calls[0][-1] == f"aa start -b {APP} -a Inbox -m mail"


def test_ambiguous_ability_does_not_launch(stub):
    modules = [{"mainElementName": ability} for ability in ("First", "Second")]
    calls = stub(json.dumps({"name": APP, "hapModuleInfos": modules}))
    with pytest.raises(Error) as exc:
        DRIVER.launch(PHONE, APP)
    assert exc.value.code == "ABILITY_REQUIRED"
    assert len(calls) == 1


@pytest.mark.parametrize("bad", ["abc;id", " -m test", "$(id)", "test\nnext", "x|y", "x.*", "-x"])
def test_untrusted_identifiers_never_reach_shell(stub, bad):
    calls = stub()
    with pytest.raises(Error):
        DRIVER.launch(PHONE, APP, bad)
    with pytest.raises(Error):
        DRIVER.stop(PHONE, bad)
    with pytest.raises(Error):
        DRIVER.launch_ability(PHONE, APP, "EntryAbility", bad)
    with pytest.raises(Error):
        DRIVER.apps(Device("harmony", bad))
    assert not calls


def test_logs_use_numeric_pid(stub):
    calls = stub("431", "older\nnewer", "1;id")
    assert DRIVER.logs(PHONE, APP, 1) == "newer"
    assert calls[1][-5:] == ("hilog", "-z", "1", "-P", "431")
    with pytest.raises(Error):
        DRIVER.logs(PHONE, APP, 1)
    assert len(calls) == 3


def test_screenshot_and_failed_pull_cleanup(stub, tmp_path):
    def pull(*args):
        args[-1].write_bytes(b"fake data")
        return "FileTransfer finish"

    calls = stub("", pull, "", "", "[Fail]file not found", "")
    DRIVER.screenshot(PHONE, tmp_path / "file.jpeg")
    with pytest.raises(Error, match="file not found"):
        DRIVER.screenshot(PHONE, tmp_path / "missing.jpeg")
    for i in (0, 3):
        remote = calls[i][-1]
        assert remote.startswith("/data/local/tmp/mobdeck-")
        assert calls[i + 1][-2] == remote
        assert calls[i + 2][-3:] == ("rm", "-f", remote)
    assert calls[0][-1] != calls[3][-1]


def test_record_cleans_up_and_encodes_with_timestamps(monkeypatch, tmp_path):
    monkeypatch.setattr(harmony, "find_tool", lambda tool: tool)
    now = [0.0]
    monkeypatch.setattr(harmony.time, "monotonic", lambda: now[0])
    files = []

    def capture(device, path):
        assert device is PHONE
        files.append(path)
        path.write_bytes(b"fixture")
        now[0] += 0.5

    def encode(*args, **kwargs):
        assert args[0] == "ffmpeg" and "-n" in args and "-an" in args
        manifest = Path(args[args.index("-i") + 1]).read_text()
        assert manifest.count("duration 0.500000") == 2
        assert args[-1] == tmp_path / "capture.mp4"

    monkeypatch.setattr(DRIVER, "screenshot", capture)
    monkeypatch.setattr(harmony, "run", encode)
    DRIVER.record(PHONE, tmp_path / "capture.mp4", 1)
    assert len(files) == 2
    assert all(not path.exists() for path in files)
