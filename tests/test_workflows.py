"""Exercise CLI selection and deployment with isolated, stateful test doubles."""

import json
from pathlib import Path

import pytest

from mobdeck.cli import main
from mobdeck.core import PLATFORMS, Device, Error, Package
from mobdeck.operations import deploy, devices
from mobdeck.packages import ipa

APP = "org.example.demo"
IDENTITY = f"TEAM.{APP}"


class FakeDriver:
    def __init__(self, platform):
        self.platform = platform
        self.connected = [Device(platform, "phone"), Device(platform, "sim", kind="virtual")]
        self.calls = []
        self.installed = {}
        self.fail = None
        self.scans = 0

    def devices(self):
        self.scans += 1
        return self.connected

    def app(self, device, app_id):
        return self.installed.get((device.id, app_id))

    def install(self, device, package):
        self.calls.append(("install", device.id, package.path.read_bytes()))
        if self.fail == device.id:
            raise Error("INSTALL_REJECTED", "Install failed.", stage="install")
        self.installed[device.id, package.app_id] = {
            "app_id": package.app_id,
            "build": package.build,
            "version": package.version,
            "signing_id": package.signing_id,
        }

    def launch(self, device, app_id, component=None):
        self.calls.append(("launch", device.id, app_id, component))

    def stop(self, device, app_id):
        self.calls.append(("stop", device.id, app_id))

    def uninstall(self, device, app_id):
        self.calls.append(("uninstall", device.id, app_id))
        self.installed.pop((device.id, app_id))


def _metadata(path):
    kind = path.suffix[1:].lower()
    return Package(path, kind, APP, "1.2", "12", signing_id=IDENTITY if kind == "ipa" else "")


@pytest.fixture
def drivers(monkeypatch):
    monkeypatch.setenv("MOBDECK_NO_AUTO_INSTALL", "1")
    monkeypatch.setattr(ipa, "certificates", lambda: [{"fingerprint": "test"}])
    backends = {name: FakeDriver(name) for name in PLATFORMS}
    monkeypatch.setattr(devices, "FACTORIES", {k: (lambda d=d: d) for k, d in backends.items()})
    for module in deploy.FORMATS.values():
        monkeypatch.setattr(module, "inspect", _metadata)

    def resign(path, udid, output, team=None, profiles=None):
        assert not output.exists()
        output.write_bytes(path.read_bytes() + b"-signed-for-" + udid.encode())
        return _metadata(output)

    def check_install(package, udid):
        if package.path.read_bytes() == b"broken":
            raise Error("PROFILE_MISSING", "Missing provisioning profile.", exit_code=5)

    monkeypatch.setattr(ipa, "resign", resign)
    monkeypatch.setattr(ipa, "check_install", check_install)
    return backends


@pytest.fixture
def cli(capsys, drivers):
    def invoke(*args, exit_code=0):
        actual = main([*map(str, args), "--json"])
        result = json.loads(capsys.readouterr().out)
        assert actual == exit_code, result
        assert result["status"] == ("error" if exit_code else "ok")
        return result

    return invoke


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "sample build.ipa"
    path.write_bytes(b"original")
    return path


@pytest.mark.parametrize(
    ("format_", "platform"), [("ipa", "ios"), ("apk", "android"), ("hap", "harmony")]
)
def test_direct_install_only_discovers_matching_platform(cli, drivers, tmp_path, format_, platform):
    path = tmp_path / f"demo.{format_}"
    path.write_bytes(b"original")
    result = cli("install", path)
    assert result["target"] == f"{platform}:phone"
    assert result["data"]["verified"] and not result["data"]["resigned"]
    assert drivers[platform].calls == [("install", result["target"], b"original")]
    assert all(not d.scans for k, d in drivers.items() if k != platform)


def test_selection_refuses_ambiguous_devices_before_resigning(cli, drivers, source):
    drivers["ios"].connected.append(Device("ios", "second"))
    result = cli("install", source, "--resign", exit_code=4)
    assert result["error"]["code"] == "DEVICE_AMBIGUOUS"
    assert set(result["error"]["candidates"]) == {"ios:phone", "ios:second"}
    assert not drivers["ios"].calls


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        ("offline", "DEVICE_OFFLINE"),
        ("unauthorized", "DEVICE_UNAUTHORIZED"),
    ],
)
def test_explicit_inactive_device_never_replaced_by_active_one(cli, drivers, source, state, reason):
    ios = drivers["ios"]
    ios.connected.append(Device("ios", "other", state=state))
    result = cli("install", source, "-d", "ios:other", exit_code=4)
    assert result["error"]["code"] == reason
    assert not ios.calls


def test_platform_conflict_stops_before_discovery(cli, drivers, source):
    result = cli("install", source, "-p", "android", "-d", "ios:phone", exit_code=2)
    assert result["error"]["code"] == "PACKAGE_PLATFORM_MISMATCH"
    assert not any(d.scans for d in drivers.values())


def test_invalid_signature_is_not_automatically_replaced(cli, drivers, source):
    source.write_bytes(b"broken")
    result = cli("install", source, exit_code=5)
    assert result["error"]["code"] == "PROFILE_MISSING"
    assert not drivers["ios"].calls
    assert source.read_bytes() == b"broken"


def test_resign_without_install_works_offline(cli, drivers, source):
    drivers["ios"].connected.clear()
    result = cli("ipa", "resign", source, "-d", "ios:offline-phone")
    dest = source.with_suffix(".signed.ipa")
    assert not drivers["ios"].scans
    assert not drivers["ios"].calls
    assert Path(result["artifacts"][0]["path"]) == dest
    assert dest.read_bytes() == b"original-signed-for-offline-phone"
    assert source.read_bytes() == b"original"


def test_explicit_resign_installs_the_saved_copy(cli, drivers, source, tmp_path):
    out = tmp_path / "copy.ipa"
    result = cli("install", source, "--resign", "-o", out)
    assert result["data"]["resigned"]
    assert result["target"] == "ios:phone"
    assert out.read_bytes() == b"original-signed-for-phone"
    assert source.read_bytes() == b"original"
    assert drivers["ios"].calls == [("install", "ios:phone", out.read_bytes())]


def test_existing_team_mismatch_blocks_install_without_uninstall(cli, drivers, source):
    ios = drivers["ios"]
    ios.installed["ios:phone", APP] = {"signing_id": "OTHER." + APP}
    result = cli("install", source, "--resign", exit_code=5)
    assert result["error"]["code"] == "SIGNING_ID_CONFLICT"
    assert not ios.calls


def test_preflight_batch_before_any_install(cli, drivers, source):
    result = cli("install", source, "-d", "ios:phone", "-d", "ios:missing", exit_code=4)
    assert result["error"]["code"] == "DEVICE_NOT_FOUND"
    assert not drivers["ios"].calls


def test_batch_stops_after_rejection_and_records_prior_success(cli, drivers, source):
    ios = drivers["ios"]
    ios.connected.extend([Device("ios", "second"), Device("ios", "third")])
    ios.fail = "ios:second"
    result = cli(
        "install",
        source,
        "--resign",
        "-d",
        "ios:phone",
        "-d",
        "ios:second",
        "-d",
        "ios:third",
        exit_code=6,
    )
    error = result["error"]
    assert error["code"] == "BATCH_STOPPED"
    assert error["failed_target"] == ios.fail
    assert error["pending"] == ["ios:third"]
    assert error["cause"]["code"] == "INSTALL_REJECTED"
    assert [r["target"] for r in result["data"]["results"]] == ["ios:phone"]
    assert ios.calls == [
        ("install", "ios:phone", b"original-signed-for-phone"),
        ("install", "ios:second", b"original-signed-for-second"),
    ]


def test_app_lifecycle_pins_network_target_and_requires_uninstall_confirmation(cli, drivers):
    android = drivers["android"]
    device = Device("android", "127.0.0.1:5555", transport="network")
    android.connected.append(device)
    android.installed[device.id, APP] = {"app_id": APP}
    args = [APP, "-d", device.id]
    cli("launch", *args, "--component", ".MainActivity")
    cli("stop", *args)
    assert cli("uninstall", *args, exit_code=2)["error"]["code"] == "CONFIRMATION_REQUIRED"
    assert android.app(device, APP)
    cli("uninstall", *args, "--yes")
    assert not android.app(device, APP)
    assert android.calls == [
        ("launch", device.id, APP, ".MainActivity"),
        ("stop", device.id, APP),
        ("uninstall", device.id, APP),
    ]


def test_non_batch_commands_refuse_multiple_device_flags(cli, drivers):
    ios = drivers["ios"]
    ios.connected.append(Device("ios", "second"))
    ios.installed["ios:second", APP] = {"app_id": APP}
    result = cli("uninstall", APP, "--yes", "-d", "ios:phone", "-d", "ios:second", exit_code=2)
    assert result["error"]["code"] == "INVALID_ARGUMENT"
    assert not ios.calls


def test_device_disappears_during_resign(cli, drivers, source, monkeypatch):
    ios = drivers["ios"]
    original_sign = ipa.resign

    def switch_devices(*args, **kwargs):
        output = original_sign(*args, **kwargs)
        ios.connected = [Device("ios", "unexpected")]
        return output

    monkeypatch.setattr(ipa, "resign", switch_devices)
    result = cli("install", source, "--resign", exit_code=4)
    assert result["error"]["code"] == "DEVICE_NOT_FOUND"
    assert not ios.calls


def test_conflicting_platform_flags_do_not_silently_choose_last(cli, drivers):
    result = cli("uninstall", APP, "-p", "android", "--platform", "ios", "--yes", exit_code=2)
    assert result["error"]["code"] == "INVALID_ARGUMENT"
    assert all(not driver.calls and not driver.scans for driver in drivers.values())
