"""Run the real CLI against a private bin directory, without SDKs or admin access."""

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from mobdeck import runtime
from mobdeck.cli import main
from mobdeck.core import Package
from mobdeck.operations import devices
from mobdeck.packages import ipa
from mobdeck.platforms import ios, ios_dependencies


@pytest.fixture
def cli(tmp_path, monkeypatch, capfd):
    for key in tuple(os.environ):
        if key.startswith("MOBDECK_"):
            monkeypatch.delenv(key)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("MOBDECK_STORE_PASS", "test-store")
    monkeypatch.setenv("MOBDECK_KEY_PASS", "test-key")
    monkeypatch.chdir(tmp_path)
    # Only expose this fake brew. A successful installation makes the requested
    # executables visible for subsequent lookups in the same CLI invocation.
    brew = tmp_path / "brew"
    brew.write_text(
        """#!/bin/sh
set -eu
test -z "${MOBDECK_STORE_PASS-}${MOBDECK_KEY_PASS-}"
case "${0##*/}" in
  brew)
    echo "$*" >> brew.calls
    echo 'package manager output'
    test "$1" = install
    shift
    for formula in "$@"; do
      case "$formula" in
        --formula) ;;
        libimobiledevice)
          for tool in idevice_id ideviceinfo idevicesyslog; do /bin/ln -s "$0" "$tool"; done ;;
        ideviceinstaller) /bin/ln -s "$0" ideviceinstaller ;;
        *) exit 42 ;;
      esac
    done ;;
  idevice_id)
    case "$1" in
      -l) echo TEST123 ;;
      -n) ;;
      *) exit 42 ;;
    esac ;;
  ideviceinstaller)
    echo "$*" >> installer.calls
    test "$*" = '-u TEST123 list --xml'
    echo '<plist><array><dict><key>CFBundleIdentifier</key><string>dev.mobdeck.demo</string></dict></array></plist>' ;;
esac
"""
    )
    brew.chmod(0o700)

    def lookup(name):
        candidate = tmp_path / name
        return str(candidate) if candidate.parent == tmp_path and candidate.is_file() else None

    for module in (runtime, ios, devices, ios_dependencies):
        monkeypatch.setattr(module, "find_tool", lookup)
    monkeypatch.setattr(
        ios_dependencies,
        "_install_brew",
        lambda: pytest.fail("Brew already supplied by test"),
    )
    monkeypatch.setattr(ipa, "certificates", lambda: [])
    popen = subprocess.Popen

    def sandbox(args, *a, **kwargs):
        assert Path(args[0]).resolve() == brew.resolve(), "Unexpected external process in CLI test"
        return popen(args, *a, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", sandbox)

    def invoke(*args, code=0):
        rc = main([*args, "--json"])
        captured = capfd.readouterr()
        result = json.loads(captured.out)
        assert rc == code, (result, captured.err)
        return result

    return invoke


def test_install_only_missing_tools_and_reuse_in_same_and_later_commands(cli, tmp_path):
    calls = tmp_path / "brew.calls"
    listed = cli("devices", "-p", "ios")
    assert listed["data"]["devices"][0]["id"] == "ios:TEST123"
    assert calls.read_text().splitlines() == ["install --formula libimobiledevice"]
    for selector in [("-p", "ios"), ("-d", "ios:TEST123")]:
        apps = cli("apps", *selector)
        assert apps["data"]["apps"][0]["app_id"] == "dev.mobdeck.demo"
    assert calls.read_text().splitlines() == [
        "install --formula libimobiledevice",
        "install --formula ideviceinstaller",
    ]


def test_first_app_lookup_installs_both_formulas_once(cli, tmp_path):
    applications = cli("apps", "-d", "ios:TEST123")
    assert applications["target"] == "ios:TEST123"
    assert (tmp_path / "brew.calls").read_text().splitlines() == [
        "install --formula libimobiledevice ideviceinstaller"
    ]


def test_brew_success_without_tools_blocks_command(cli, tmp_path):
    (tmp_path / "brew").write_text("#!/bin/sh\necho 'success'\n")
    failure = cli("apps", "-p", "ios", code=3)["error"]
    assert failure["code"] == "DEPENDENCY_INSTALL_FAILED"
    assert failure["missing"] == ["idevice_id", "ideviceinstaller"]
    assert not (tmp_path / "installer.calls").exists()


def test_read_only_ios_diagnostics_report_missing_signing_material(cli, tmp_path):
    doctor = cli("doctor", "-p", "ios")
    ios_info = doctor["data"]["platforms"]["ios"]
    assert ios_info["development_identities"] == 0
    assert "Apple Development" in " ".join(ios_info["guidance"])
    identities = cli("ios", "certificates")
    assert identities["data"]["certificates"] == []
    assert "Apple Development" in identities["data"]["guidance"]
    profiles = cli("ios", "profiles")
    assert profiles["data"]["profiles"] == []
    assert "mobdeck ipa plan" in profiles["data"]["guidance"]
    assert not (tmp_path / "brew.calls").exists()


@pytest.mark.usefixtures("cli")
@pytest.mark.parametrize("args", [("doctor", "-p", "ios"), ("ios", "certificates")])
def test_interactive_output_explains_how_to_create_an_identity(args, capfd):
    assert main(args) == 0
    captured = capfd.readouterr()
    text = captured.out + captured.err
    assert "Apple Development" in text and "Manage Certificates" in text


@pytest.mark.parametrize(
    "args,code",
    [
        (["devices"], 3),
        (["devices", "-p", "android"], 3),
        (["devices", "-p", "harmony"], 3),
        (["install", "missing.ipa"], 2),
        (["info", "-d", "android:TEST", "-p", "ios"], 2),
        (["uninstall", "dev.mobdeck.demo", "-p", "ios"], 2),
    ],
)
def test_unrelated_or_invalid_commands_never_install(cli, tmp_path, args, code):
    assert cli(*args, code=code)["status"] == "error"
    assert not (tmp_path / "brew.calls").exists()


def test_explicit_opt_out(cli, tmp_path, monkeypatch):
    monkeypatch.setenv("MOBDECK_NO_AUTO_INSTALL", "1")
    ios_info = cli("doctor", "-p", "ios")["data"]["platforms"]["ios"]
    assert not ios_info["auto_install"]
    assert "自动安装已关闭" in " ".join(ios_info["guidance"])
    assert cli("devices", "-p", "ios", code=3)["status"] == "error"
    assert not (tmp_path / "brew.calls").exists()


def test_missing_identity_blocks_resigning_before_device_writes(cli, tmp_path, monkeypatch):
    (tmp_path / "Demo.ipa").write_bytes(b"test")
    bundle = SimpleNamespace(
        package=lambda path: Package(path, "ipa", "dev.mobdeck.demo", build="1"),
        require_unencrypted=lambda: None,
        targets={"main": SimpleNamespace(bid="dev.mobdeck.demo", entitlements={})},
    )
    monkeypatch.setattr(ipa, "unpack", lambda path, root: root)
    monkeypatch.setattr(ipa, "analyze", lambda root: bundle)
    # A plan without -d is also read-only, even when discovery tools are missing.
    assert cli("ipa", "plan", "Demo.ipa", code=5)["error"]["code"] == "CERTIFICATE_MISSING"
    assert not (tmp_path / "brew.calls").exists()
    for action in ("plan", "resign"):
        error = cli("ipa", action, "Demo.ipa", "-d", "ios:TEST123", code=5)["error"]
        assert error["code"] == "CERTIFICATE_MISSING"
        assert not (tmp_path / "brew.calls").exists()
    result = cli("install", "Demo.ipa", "--resign", "-o", "signed.ipa", code=5)
    assert result["error"]["code"] == "CERTIFICATE_MISSING"
    assert "Manage Certificates" in result["error"]["message"]
    assert not (tmp_path / "signed.ipa").exists()
    assert not (tmp_path / "installer.calls").exists()
    assert not (tmp_path / "brew.calls").exists()
