import json
import shutil
from subprocess import CompletedProcess
from zipfile import ZipFile

import pytest

from mobdeck.core import Error
from mobdeck.packages import hap


def _hap(tmp_path, minimum=12, kind="entry"):
    path = tmp_path / "foo demo.hap"
    with ZipFile(path, "w") as archive:
        archive.writestr(
            "module.json",
            json.dumps(
                {
                    "app": {
                        "bundleName": "org.example.demo",
                        "versionCode": 42,
                        "versionName": "2.0.0",
                        "minAPIVersion": minimum,
                    },
                    "module": {"type": kind, "name": "entry"},
                }
            ),
        )
    return path


def test_stage_hap(tmp_path):
    package = hap.inspect(_hap(tmp_path))
    assert package.platform == "harmony"
    assert package.app_id == "org.example.demo"
    assert (package.build, package.version) == ("42", "2.0.0")
    assert package.extra == {"module": "entry", "module_type": "entry", "min_api": 12}


def test_fa_hap(tmp_path):
    path = tmp_path / "old.hap"
    with ZipFile(path, "w") as archive:
        archive.writestr(
            "config.json",
            json.dumps(
                {
                    "app": {
                        "bundleName": "org.example.legacy",
                        "version": {"code": 117, "name": "1.1.7"},
                        "apiVersion": {"compatible": 8},
                    },
                    "module": {"distro": {"moduleName": "main", "moduleType": "entry"}},
                }
            ),
        )
    package = hap.inspect(path)
    assert package.app_id == "org.example.legacy"
    assert package.build == "117"
    assert package.extra["min_api"] == 8


@pytest.mark.parametrize("payload", ["[]", '{"app":1,"app":2}', "invalid"])
def test_invalid_metadata(tmp_path, payload):
    path = tmp_path / "bad.hap"
    with ZipFile(path, "w") as archive:
        archive.writestr("module.json", payload)
    with pytest.raises(Error):
        hap.inspect(path)


@pytest.mark.parametrize("kind", ["shared", "malformed"])
def test_invalid_module_type(tmp_path, kind):
    with pytest.raises(Error):
        hap.inspect(_hap(tmp_path, kind=kind))


@pytest.mark.parametrize("verify_ok", [True, False])
def test_local_signing_no_password_in_process_args(tmp_path, monkeypatch, verify_ok):
    path = _hap(tmp_path)
    output = tmp_path / "signed.hap"
    inputs = {
        "keystore": tmp_path / "example.p12",
        "profile": tmp_path / "example.p7b",
        "cert": tmp_path / "example.cer",
    }
    for file in inputs.values():
        file.touch()
    monkeypatch.setenv("MOBDECK_STORE_PASS", "our secret")
    monkeypatch.setenv("MOBDECK_KEY_PASS", 'se"cret')
    monkeypatch.setattr(hap, "find_tool", lambda _: "test.jar")
    calls = []

    def stub(*args, **kw):
        calls.append(args)
        assert "our secret" not in str(args) and 'se"cret' not in str(args)
        if args[1] == "@/dev/stdin":
            assert b'"our secret"' in kw["input"]
            assert b'"se\\"cret"' in kw["input"]
            shutil.copyfile(path, output)
        elif verify_ok:
            args[args.index("-outCertChain") + 1].write_bytes(b"cert")
            args[args.index("-outProfile") + 1].write_bytes(b"profile")
        return CompletedProcess(args, 0, b"", b"our secret")

    monkeypatch.setattr(hap, "run", stub)
    if verify_ok:
        result = hap.sign(path, output, alias="release", **inputs)
        assert result.app_id == "org.example.demo"
    else:
        with pytest.raises(Error) as error:
            hap.sign(path, output, alias="release", **inputs)
        assert error.value.code == "SIGNATURE_INVALID" and "our secret" not in str(error.value)
    assert len(calls) == 2 and "verify-app" in calls[1]
