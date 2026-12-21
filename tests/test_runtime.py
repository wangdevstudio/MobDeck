"""No real devices or key material. Exercise the OS boundaries with isolated processes."""

import os
import sys
from pathlib import Path

import pytest

from mobdeck.core import Error
from mobdeck.runtime import capture_stream, device_lock, find_tool, publish, run


def test_publish_no_clobber_or_symlink(tmp_path):
    path1 = tmp_path / "source"
    path1.write_text("one")
    dest = tmp_path / "新 文件"
    assert publish(path1, dest) == dest
    path1.write_text("two")
    with pytest.raises(Error, match="拒绝覆盖"):
        publish(path1, dest)
    link = tmp_path / "dangling"
    link.symlink_to(tmp_path / "no-such-file")
    with pytest.raises(Error, match="拒绝覆盖"):
        publish(path1, link)
    assert dest.read_text() == "one"
    assert dest.stat().st_mode & 0o077 == 0
    assert not list(tmp_path.glob(".mobdeck-*"))


def test_tool_override_and_sdk_precedence(tmp_path, monkeypatch):
    monkeypatch.setenv("ANDROID_SDK_ROOT", str(tmp_path))
    monkeypatch.delenv("MOBDECK_ADB", raising=False)
    executable = tmp_path / "platform-tools" / "adb"
    executable.parent.mkdir()
    executable.touch(mode=0o700)
    assert find_tool("adb") == str(executable)
    monkeypatch.setenv("MOBDECK_ADB", str(tmp_path / "nonexistent"))
    assert find_tool("adb") is None


def test_credentials_filtered_unless_explicit(monkeypatch):
    monkeypatch.setenv("MOBDECK_STORE_PASS", "dummy")
    args = [sys.executable, "-c", "import os; print(os.environ.get('MOBDECK_STORE_PASS'))"]
    assert run(*args).stdout.strip() == b"None"
    assert run(*args, env={"MOBDECK_STORE_PASS": "specific"}).stdout.strip() == b"specific"
    with pytest.raises(Error) as err:
        run(sys.executable, "-c", "import sys;sys.exit('reason dummy')")
    assert "dummy" not in str(err.value)


def test_timeout_and_log_limit():
    with pytest.raises(Error) as err:
        run(sys.executable, "-c", "import time;time.sleep(5)", timeout=0.05)
    assert err.value.code == "TOOL_TIMEOUT"
    assert capture_stream(sys.executable, "-c", "print('abcdefgh')", seconds=2, limit=4) == "fgh\n"


def test_concurrent_installs_refused(tmp_path, monkeypatch):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    with device_lock("ios:A"), device_lock("ios:B"), pytest.raises(Error) as err:
        with device_lock("ios:A"):
            pytest.fail("same-device lock acquired twice")
    assert err.value.code == "DEVICE_BUSY"
    with device_lock("ios:A"):
        assert os.path.isdir(Path(tmp_path) / f"mobdeck-locks-{os.getuid()}")
