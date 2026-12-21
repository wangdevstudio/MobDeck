"""Check the public JSON contract at the process boundary with no real devices."""

import json
import os
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

import pytest
from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = json.loads((ROOT / "contracts/v1/result.schema.json").read_text())
VALIDATOR = Draft202012Validator(SCHEMA)


@pytest.fixture
def cli(tmp_path):
    # Override even installed Xcode/HDC backends so the aggregate query is isolated.
    absent = str(tmp_path / "absent")
    adb = tmp_path / "fake adb"
    # Two black pixels. Keep stdout binary for the capture call.
    (tmp_path / "sample.png").write_bytes(
        bytes.fromhex(
            "89504e470d0a1a0a0000000d49484452000000020000000108020000007b40e8dd"
            "0000000b49444154789c636000030000070001b286acf40000000049454e44ae426082"
        )
    )
    adb.write_text(
        """#!/bin/sh
case "$*" in
  version) echo 'Android Debug Bridge version 1.0.41' ;;
  '-s USB123 exec-out screencap -p') cat sample.png ;;
  'devices -l')
    echo 'diagnostic from adb' >&2
    echo 'List of devices attached'
    echo 'USB123 device model:Demo_Phone transport_id:1'
    echo '127.0.0.1:5555 device model:Test_Phone transport_id:2'
    echo 'emulator-5554 device model:Virtual transport_id:3'
    ;;
  *) exit 42 ;;
esac
"""
    )
    adb.chmod(0o700)
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "src"),
        "MOBDECK_ADB": str(adb),
        "MOBDECK_HDC": absent,
        "MOBDECK_IDEVICE_ID": absent,
        "MOBDECK_XCRUN": absent,
    }

    def invoke(*args, exit_code=0):
        result = subprocess.run(
            [sys.executable, "-m", "mobdeck", *args],
            cwd=tmp_path,
            check=False,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert result.returncode == exit_code, (result.stdout, result.stderr)
        payload = json.loads(result.stdout)
        VALIDATOR.validate(payload)
        assert (payload["status"] == "error") == bool(exit_code)
        return payload

    return invoke


def test_schema_rejects_contradictory_status_and_broken_artifacts():
    Draft202012Validator.check_schema(SCHEMA)
    result = {
        "schema_version": 1,
        "operation": "screenshot",
        "status": "ok",
        "target": "android:USB123",
        "data": {},
        "warnings": [],
        "error": None,
        "artifacts": [{"path": "/tmp/a.png", "media_type": "image/png", "bytes": 42}],
    }
    VALIDATOR.validate(result)
    assert not VALIDATOR.is_valid({**result, "status": "error"})
    assert not VALIDATOR.is_valid({**result, "artifacts": [{"path": "/tmp/a.png"}]})
    assert not VALIDATOR.is_valid({**result, "status": "partial", "warnings": [{}]})
    assert not VALIDATOR.is_valid({**result, "schema_version": 2})


def test_json_device_discovery(cli):
    result = cli("--json", "devices", "-p", "android", "--verbose")
    assert result["operation"] == "devices"
    assert result["status"] == "ok"
    assert result["data"]["coverage"] == {"android": "ok"}
    assert {item["id"] for item in result["data"]["devices"]} == {
        "android:USB123",
        "android:127.0.0.1:5555",
    }


def test_json_partial_discovery(cli):
    result = cli("devices", "--json")
    assert result["status"] == "partial"
    assert result["data"]["coverage"] == {"android": "ok", "ios": "failed", "harmony": "failed"}
    assert {w["platform"] for w in result["warnings"]} == {"ios", "harmony"}


def test_json_tool_probe(cli):
    result = cli("doctor", "-p", "android", "--json")
    assert result["data"]["platforms"]["android"]["tools"]["adb"]["version"].endswith("1.0.41")


def test_json_capture_returns_file_without_binary_stdout(cli, tmp_path):
    path = tmp_path / "手机 截图.png"
    result = cli("screenshot", "-d", "android:USB123", "-o", path, "--json")
    (artifact,) = result["artifacts"]
    assert result["target"] == "android:USB123"
    assert Path(artifact["path"]).samefile(path)
    assert artifact["media_type"] == "image/png"
    assert artifact["bytes"] == path.stat().st_size
    assert path.read_bytes() == (tmp_path / "sample.png").read_bytes()


def test_json_failed_batch_keeps_completed_artifacts(cli):
    result = cli(
        "screenshot", "-d", "android:USB123", "-d", "android:127.0.0.1:5555", "--json", exit_code=6
    )
    assert result["error"]["code"] == "BATCH_STOPPED"
    assert result["error"]["failed_target"] == "android:127.0.0.1:5555"
    (artifact,) = result["artifacts"]
    assert artifact["target"] == "android:USB123"
    assert Path(artifact["path"]).is_file()


@pytest.mark.parametrize(
    "args,exit_code,error_code",
    [
        (["uninstall", "org.example.demo"], 2, "CONFIRMATION_REQUIRED"),
        (["install"], 2, "INVALID_ARGUMENT"),
        (["ipa", "inspect", "absent.ipa"], 2, "INPUT_MISSING"),
        (["info", "-p", "android"], 4, "DEVICE_AMBIGUOUS"),
        (["info", "-d", "android:BAD", "-p", "ios"], 2, "DEVICE_PLATFORM_MISMATCH"),
    ],
)
def test_json_errors(cli, args, exit_code, error_code):
    result = cli(*args, "--json", exit_code=exit_code)
    assert result["error"]["code"] == error_code


def test_json_inspect_and_conflicting_target(cli, tmp_path):
    path = tmp_path / "测试 app.hap"
    manifest = {
        "app": {"bundleName": "org.example.demo", "versionCode": 42, "versionName": "4.2"},
        "module": {"type": "entry", "name": "entry"},
    }
    with ZipFile(path, "w") as archive:
        archive.writestr("module.json", json.dumps(manifest))
    result = cli("hap", "inspect", path, "--json")
    assert result["operation"] == "hap inspect"
    assert result["data"]["app_id"] == "org.example.demo"
    assert result["data"]["build"] == "42"
    mismatch = cli("install", path, "-d", "android:USB123", "--json", exit_code=2)
    assert mismatch["error"]["code"] == "PACKAGE_PLATFORM_MISMATCH"
