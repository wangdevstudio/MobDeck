"""Exercise both installers in isolation. Never start curl, sudo, brew or launchd."""

import hashlib
import io
import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mobdeck import runtime
from mobdeck.core import Error
from mobdeck.platforms import ios_dependencies as deps

SCRIPT = b"# fake installer; never executed"


@pytest.fixture
def machine(tmp_path, monkeypatch):
    for key in tuple(os.environ):
        if key.startswith("MOBDECK_"):
            monkeypatch.delenv(key)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("Unexpected real subprocess"))
    monkeypatch.setattr(deps, "_BREW_SHA256", hashlib.sha256(SCRIPT).hexdigest())
    tools = {}
    calls = []
    package = tmp_path / "Managed signed package.pkg"
    package.write_bytes(b"managed package")

    def run(*args, **kwargs):
        calls.append(args)
        if args[0] == "/usr/bin/curl":
            assert args[-1] == deps._BREW_URL and "=https" in args
            return subprocess.CompletedProcess(args, 0, SCRIPT)
        if args[0] == "/opt/homebrew/bin/brew":
            assert args[1:3] == ("install", "--formula")
            if "libimobiledevice" in args:
                tools.update(idevice_id="ok", ideviceinfo="ok", idevicesyslog="ok")
            if "ideviceinstaller" in args:
                tools["ideviceinstaller"] = "ok"
        return subprocess.CompletedProcess(args, 0)

    def installer(*args):
        calls.append(args)
        if args[0] == "/bin/bash":
            assert args[1].read_bytes() == SCRIPT
            tools["brew"] = "/opt/homebrew/bin/brew"
        else:
            assert args[:3] == ("/usr/bin/sudo", "/usr/sbin/installer", "-pkg")
            assert args[3] != package and args[3].read_bytes() == package.read_bytes()
            assert args[3] == calls[-2][-1] == calls[-3][-1]
            tools.update(idevice_id="ok", ideviceinfo="ok")
        return 0

    monkeypatch.setattr(deps, "find_tool", tools.get)
    monkeypatch.setattr(deps, "run", run)
    monkeypatch.setattr(deps, "run_installer", installer)
    return SimpleNamespace(tools=tools, calls=calls, package=package)


def test_first_install_bootstraps_brew_and_reuses_it(machine):
    deps.ensure("install")
    deps.ensure("apps")
    assert [args[0] for args in machine.calls] == [
        "/usr/bin/curl",
        "/bin/bash",
        "/opt/homebrew/bin/brew",
    ]
    assert machine.calls[-1][3:] == ("libimobiledevice", "ideviceinstaller")
    assert not machine.calls[1][1].exists()


def test_native_first_without_homebrew(machine, monkeypatch):
    monkeypatch.setenv("MOBDECK_LIBIMOBILEDEVICE_PKG", str(machine.package))
    deps.ensure("info")
    assert [cmd[0] for cmd in machine.calls] == ["/usr/sbin/pkgutil", "/usr/sbin/spctl", "/usr/bin/sudo"]
    assert not machine.calls[-1][3].exists()
    assert machine.package.exists()
    deps.ensure("apps")
    assert machine.calls[-1][3:] == ("ideviceinstaller",)


@pytest.mark.parametrize("failed", ["/usr/sbin/pkgutil", "/usr/sbin/spctl"])
def test_rejected_pkg_never_runs_or_falls_through(machine, monkeypatch, failed):
    monkeypatch.setenv("MOBDECK_LIBIMOBILEDEVICE_PKG", str(machine.package))
    original = deps.run

    def check(*args, **kwargs):
        result = original(*args, **kwargs)
        result.returncode = int(args[0] == failed)
        return result

    monkeypatch.setattr(deps, "run", check)
    with pytest.raises(Error) as exc:
        deps.ensure("devices")
    assert exc.value.code == "PKG_UNTRUSTED"
    assert machine.calls[-1][0] == failed
    assert all(c[0] in {"/usr/sbin/pkgutil", "/usr/sbin/spctl"} for c in machine.calls)


@pytest.mark.parametrize("rc,code", [(0, "HOMEBREW_INTEGRITY_FAILED"), (22, "HOMEBREW_DOWNLOAD_FAILED")])
def test_bad_download_does_not_execute(machine, monkeypatch, rc, code):
    monkeypatch.setattr(deps, "run", Mock(return_value=subprocess.CompletedProcess([], rc, b"invalid")))
    with pytest.raises(Error) as exc:
        deps.ensure("devices")
    assert (exc.value.code, exc.value.exit_code) == (code, 3)
    assert not machine.calls


@pytest.mark.parametrize("rc", [0, 1])
def test_installer_exit_code_alone_does_not_prove_brew_exists(machine, monkeypatch, rc):
    monkeypatch.setattr(deps, "run_installer", Mock(return_value=rc))
    with pytest.raises(Error) as exc:
        deps.ensure("apps")
    assert exc.value.code == "HOMEBREW_INSTALL_FAILED"
    assert len(machine.calls) == 1


def test_bad_tool_override_does_not_install_unrelated_software(machine, monkeypatch):
    monkeypatch.setenv("MOBDECK_IDEVICE_ID", "/missing")
    with pytest.raises(Error, match="MOBDECK_IDEVICE_ID"):
        deps.ensure("devices")
    assert not machine.calls


def test_noninteractive_installer_cannot_consume_input(machine, monkeypatch):
    run = Mock(return_value=subprocess.CompletedProcess([], 1))
    monkeypatch.setattr(sys, "stdin", io.StringIO("unrelated input"))
    monkeypatch.setattr(runtime, "run", run)
    assert runtime.run_installer("/usr/bin/sudo", "/usr/sbin/installer") == 1
    assert run.call_args.args == ("/usr/bin/sudo", "-n", "/usr/sbin/installer")
    assert run.call_args.kwargs["env"]["NONINTERACTIVE"] == "1"
    assert not sys.stdin.tell()


def test_authorization_uses_terminal_without_forwarding_signing_secrets(machine, monkeypatch):
    tty = Mock()
    tty.isatty.return_value = True
    monkeypatch.setattr(sys, "stdin", tty)
    monkeypatch.setattr(sys, "stderr", tty)
    monkeypatch.setenv("MOBDECK_STORE_PASS", "placeholder")
    monkeypatch.setenv("MOBDECK_KEY_PASS", "placeholder")
    launch = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(subprocess, "run", launch)
    assert runtime.run_installer("/bin/bash", "fake-installer") == 0
    options = launch.call_args.kwargs
    assert options["stdout"] == options["stderr"] == tty
    assert not {"MOBDECK_STORE_PASS", "MOBDECK_KEY_PASS"}.intersection(options["env"])
    assert "input" not in options and "stdin" not in options
