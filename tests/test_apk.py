import shutil
from struct import pack
from subprocess import CompletedProcess
from zipfile import ZipFile

import pytest

from mobdeck.core import Error
from mobdeck.packages import apk

NO_ID = 0xFFFFFFFF


def _compiled_manifest(utf8=True, split=""):
    """A binary Android XML document with a string pool and typed manifest fields."""
    strings = [
        "manifest",
        "package",
        "org.example.notes",
        "versionName",
        "2.4.0",
        "versionCode",
        "http://schemas.android.com/apk/res/android",
        split,
        "feature",
    ]
    offsets = bytearray()
    pool = bytearray()
    for value in strings:
        offsets += pack("<I", len(pool))
        if utf8:
            pool += bytes([len(value), len(value)]) + value.encode() + b"\0"
        else:
            pool += pack("<H", len(value)) + value.encode("utf-16-le") + b"\0\0"
    pool += b"\0" * (-len(pool) % 4)
    start = 28 + len(offsets)
    content = (
        pack("<HH6I", 1, 28, start + len(pool), len(strings), 0, 0x100 if utf8 else 0, start, 0)
        + offsets
        + pool
    )
    fields = [(NO_ID, 1, 3, 2), (6, 3, 3, 4), (6, 5, 16, 42)]
    if split:
        fields.append((NO_ID if split == "split" else 6, 7, 3, 8))
    content += pack(
        "<HH5I6H", 0x102, 16, 36 + len(fields) * 20, 1, NO_ID, NO_ID, 0, 20, 20, len(fields), 0, 0, 0
    )
    for namespace, name, kind, data in fields:
        content += pack("<IIIHBBI", namespace, name, NO_ID, 8, 0, kind, data)
    content += pack("<HH5I", 0x103, 16, 24, 1, NO_ID, NO_ID, 0)
    return pack("<HHI", 3, 8, 8 + len(content)) + content


def _apk(tmp_path, data):
    path = tmp_path / "test app.apk"
    with ZipFile(path, "w") as archive:
        archive.writestr("AndroidManifest.xml", data)
    return path


@pytest.mark.parametrize("utf8", [True, False])
def test_binary_manifest(tmp_path, utf8):
    package = apk.inspect(_apk(tmp_path, _compiled_manifest(utf8)))
    assert package.app_id == "org.example.notes"
    assert (package.version, package.build) == ("2.4.0", "42")
    assert package.platform == "android"


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"<manifest/>",
        _compiled_manifest()[:-6],
        _compiled_manifest(split="split"),
        _compiled_manifest(split="requiredSplitTypes"),
    ],
)
def test_rejects_bad_and_split_packages(tmp_path, data):
    with pytest.raises(Error) as error:
        apk.inspect(_apk(tmp_path, data))
    assert error.value.exit_code == 5


@pytest.mark.parametrize("bad_path", ["../foo", "module.json", "Payload/Foo.app/Info.plist"])
def test_rejects_ambiguous_or_unsafe_archives(tmp_path, bad_path):
    path = _apk(tmp_path, _compiled_manifest())
    with ZipFile(path, "a") as archive:
        archive.writestr(bad_path, "x")
    with pytest.raises(Error):
        apk.inspect(path)


def test_sign_forwards_password_by_env_and_verifies(tmp_path, monkeypatch):
    path = _apk(tmp_path, _compiled_manifest())
    keystore = tmp_path / "local.jks"
    keystore.touch()
    out = tmp_path / "result.apk"
    monkeypatch.setenv("MOBDECK_STORE_PASS", "store-secret")
    monkeypatch.delenv("MOBDECK_KEY_PASS", raising=False)
    seen = []

    def stub(*args, **kw):
        assert "store-secret" not in str(args)
        seen.append(args[1])
        if args[1] == "sign":
            assert kw["env"]["MOBDECK_KEY_PASS"] == "store-secret"
            shutil.copyfile(args[-1], args[args.index("--out") + 1])
        return CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(apk, "run", stub)
    assert apk.sign(path, out, keystore=keystore, alias="demo").app_id == "org.example.notes"
    assert seen == ["sign", "verify"]
    with pytest.raises(Error, match="尚不存在"):
        apk.sign(path, out, keystore=keystore, alias="demo")
