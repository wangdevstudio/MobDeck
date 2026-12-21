"""Real CLI parsing and device selection with isolated XCTest/UI transport doubles."""

import base64
import io
import json
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator

from mobdeck.cli import main
from mobdeck.core import Device, Error
from mobdeck.operations import devices, ui
from mobdeck.xctest import session

APP = "org.example.Demo"
PHONE = Device("ios", "USB-123")
TEAM = "ABCD123456"
SIGNING = {"team": TEAM, "runner_id": "org.example.Tests"}
SCHEMA = Path(__file__).parents[1] / "contracts/v1/result.schema.json"
VALIDATOR = Draft202012Validator(json.loads(SCHEMA.read_text()))
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000020000000108020000007b40e8dd"
    "0000000b49444154789c636000030000070001b286acf40000000049454e44ae426082"
)


@pytest.fixture
def cli(tmp_path, monkeypatch, capsys):
    state = SimpleNamespace(
        connected=[PHONE], scans=0, builds=[], commands=[], reply=None, alive=False, launches=0
    )
    monkeypatch.setenv("MOBDECK_NO_AUTO_INSTALL", "1")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ui, "directory", lambda d: tmp_path)

    def scan():
        state.scans += 1
        return state.connected

    def build(device, root, **kwargs):
        state.builds.append((device.id, kwargs))
        return root / "plan.xctestrun", SIGNING

    def start(device, root, plan, signing):
        state.launches += 1
        state.alive = True
        record = {**signing, "token": "private-token", "port": 50000}
        session.save(root, record)
        return record

    def exchange(udid, port, request, *, timeout):
        assert udid == PHONE.native_id and port == 50000 and request["token"] == "private-token"
        if not state.alive:
            raise Error("XCTEST_NOT_READY", "expired")
        if request["command"] == "stop":
            state.alive = False
        if request["command"] != "execute":
            return {"ok": True}
        state.commands.append(request)
        if isinstance(state.reply, Error):
            raise state.reply
        if state.reply is not None:
            return state.reply
        results = []
        for step in request["steps"]:
            action = step["action"]
            row = {"action": action}
            if action == "tree":
                row["tree"] = {"type": "application", "children": []}
            elif action == "screenshot":
                row["pngBase64"] = base64.b64encode(PNG).decode()
            elif action in ("state", "activate", "launch"):
                row["state"] = "foreground"
            results.append(row)
        return {"results": results, "error": None}

    monkeypatch.setitem(devices.FACTORIES, "ios", lambda: SimpleNamespace(devices=scan))
    monkeypatch.setattr(ui, "build", build)
    monkeypatch.setattr(session, "start", start)
    monkeypatch.setattr(session.usb, "exchange", exchange)

    def invoke(*args, stdin="", code=0):
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
        rc = main(["ui", *map(str, args), "--json"])
        captured = capsys.readouterr()
        assert rc == code, captured
        assert "private-token" not in captured.out + captured.err
        result = json.loads(captured.out)
        VALIDATOR.validate(result)
        return result

    state.invoke = invoke
    return state


def test_usb_session_reuse_and_close(cli):
    run = cli.invoke
    assert run("status")["data"]["active"] is False
    assert run("check", "--team", TEAM)["data"]["built"]
    assert not cli.launches and not cli.commands
    assert run("open", APP, "-d", PHONE.id)["target"] == PHONE.id
    assert run("status")["data"] == {"active": True, "app_id": APP}
    assert run("tree")["data"]["results"][0]["tree"]["type"] == "application"
    run("tap", "--label", "Search", "--kind", "searchField")
    run("type", "--id", "query", "--stdin", stdin="中文\n")
    assert cli.commands[-1]["steps"] == [{"action": "type", "id": "query", "text": "中文\n"}]
    assert cli.commands[-2]["steps"] == [{"action": "tap", "label": "Search", "kind": "searchField"}]
    assert all(item["app"] == APP for item in cli.commands)
    assert cli.launches == 1 and len(cli.builds) == 2
    assert not run("close")["data"]["active"]
    assert not cli.alive and not run("status")["data"]["active"]
    assert run("tree", code=2)["error"]["code"] == "INVALID_ARGUMENT"


def test_expired_session_does_not_guess_foreground_app(cli):
    cli.invoke("open", APP)
    cli.alive = False
    cli.invoke("tap", "--point", 10, 20, code=2)
    assert len(cli.commands) == 1
    cli.invoke("tree", "--app", APP)
    assert cli.launches == 2


def test_failure_preserves_completed_steps_and_binding(cli):
    cli.invoke("open", APP)
    cli.reply = {
        "results": [{"action": "state", "state": "background"}],
        "error": {"index": 1, "code": "APP_NOT_FOREGROUND", "message": "目标不在前台"},
    }
    result = cli.invoke(
        "script",
        "-",
        "--app",
        "org.other",
        code=6,
        stdin='[{"action":"state"},{"action":"tree"},{"action":"terminate"}]',
    )
    assert result["error"]["action"] == "tree"
    assert len(result["data"]["results"]) == 1
    assert cli.invoke("status")["data"]["app_id"] == APP


@pytest.mark.parametrize(
    "reply",
    [
        {"results": [], "error": None},
        {"results": [{"action": "press"}], "error": None},
        {"results": [], "error": {"index": 1, "code": "INVALID", "message": "error"}},
        Error("XCTEST_UNVERIFIED", "lost reply", exit_code=7),
    ],
)
def test_no_retry_on_uncertain_outcome(cli, reply):
    cli.reply = reply
    result = cli.invoke("tap", "--id", "submit", "--app", APP, code=7)
    assert result["error"]["code"] == "XCTEST_UNVERIFIED" and len(cli.commands) == 1


@pytest.mark.parametrize(
    "args,expected",
    [
        (["double-tap", "--point", "1.5", "2"], {"action": "doubleTap", "x": 1.5, "y": 2}),
        (["press", "--label", "长按"], {"action": "press", "label": "长按", "duration": 1}),
        (
            ["swipe", "--direction", "up", "--id", "list"],
            {"action": "swipe", "direction": "up", "id": "list"},
        ),
        (
            ["swipe", "--from", "1", "2", "--to", "3", "4"],
            {"action": "swipe", "x": 1, "y": 2, "toX": 3, "toY": 4, "duration": 0.1},
        ),
        (
            ["wait", "--label", "ok", "--absent"],
            {"action": "wait", "label": "ok", "timeout": 10, "absent": True},
        ),
    ],
)
def test_single_steps_match_script_protocol(cli, args, expected):
    result = cli.invoke(*args, "--app", APP, "--activate")
    assert result["operation"] == "ui " + args[0]
    assert cli.commands[0]["steps"] == [{"action": "activate"}, expected]


@pytest.mark.parametrize(
    "args",
    [
        ["open", "-bad"],
        ["tree", "--team", "BAD"],
        ["tap", "--point", "inf", "1"],
        ["type", "--label", "field", "--text", ""],
        ["press", "--id", "a", "--duration", "nan"],
        ["swipe", "--from", "1", "2"],
        ["swipe", "--direction", "up", "--duration", "1"],
        ["tap", "--point", "1", "2", "--kind", "button"],
        ["tree", "--app", "../bad"],
        ["tree", "-d", "android:USB-123"],
        ["tree", "-p", "android"],
        ["home", "-d", PHONE.id, "-d", "ios:OTHER"],
        ["wait", "--id", "item", "--seconds", "121"],
        ["screenshot", "-o", "test.jpg"],
    ],
)
def test_invalid_input_rejected_before_discovery(cli, args):
    cli.invoke(*args, code=2)
    assert cli.scans == 0


@pytest.mark.parametrize(
    "script",
    [
        "[]",
        "{}",
        '[{"action":"home","action":"terminate"}]',
        '[{"action":"tap","id":"a","label":"b"}]',
        '[{"action":"tap","x":true,"y":0}]',
        '[{"action":"home"},{"action":"swipe","x":0}]',
        '[{"action":"type","id":"a","kind":[],"text":"a"}]',
        json.dumps([{"action": "state"}] * 51),
    ],
)
def test_script_validation_is_all_or_nothing(cli, script):
    cli.invoke("script", "-", "--app", APP, stdin=script, code=2)
    assert cli.scans == 0


def test_png_artifact_no_clobber(cli, tmp_path):
    path = tmp_path / "截图.png"
    result = cli.invoke("screenshot", "--app", APP, "-o", path)
    assert result["artifacts"][0]["width"] == 2
    assert "pngBase64" not in str(result) and path.read_bytes() == PNG
    assert cli.invoke("screenshot", "-o", path, code=2)["error"]["code"] == "OUTPUT_EXISTS"
    assert len(cli.commands) == 1


def test_only_selected_physical_phone_and_developer_mode(cli):
    other = Device("ios", "other")
    cli.connected.append(other)
    assert cli.invoke("open", APP, code=4)["error"]["code"] == "DEVICE_AMBIGUOUS"
    cli.connected[0] = replace(PHONE, extra={"developer_mode": {"disabled": {}}})
    failure = cli.invoke("open", APP, "-d", PHONE.id, code=4)
    assert failure["error"]["code"] == "DEVELOPER_MODE_DISABLED"
    assert not cli.builds and not cli.commands


def test_network_never_starts_usb_server(cli, monkeypatch):
    cli.connected = [replace(PHONE, transport="network")]
    cli.invoke("state", code=2)

    def oneshot(device, plan, current, app, steps):
        assert plan.name == "plan.xctestrun" and current is None and app == APP
        return {"results": [{"action": "state", "state": "foreground"}], "error": None}

    monkeypatch.setattr(session, "execute", oneshot)
    assert cli.invoke("state", "--app", APP)["data"]["transport"] == "network"
    assert not cli.launches


def test_interactive_tree_condenses_anonymous_wrappers_and_reports_clipping(cli, capsys):
    node = {
        "type": "button",
        "label": "Search",
        "identifier": "searchButton",
        "frame": {"x": 4, "y": 8, "width": 30, "height": 40},
    }
    tree = {"type": "other", "children": [node]}
    cli.reply = {"results": [{"action": "tree", "tree": tree, "truncated": True}], "error": None}
    assert main(["ui", "tree", "--app", APP]) == 0
    printed = capsys.readouterr().out
    assert "button  id='searchButton'  label='Search'" in printed
    assert "30.0×40.0 pt" in printed and "已截断" in printed and "other" not in printed


def test_start_failure_shows_device_prompt_without_leaking_token(tmp_path, monkeypatch):
    def spawn(args, stdin, stdout, stderr):
        stdout.write(b"Timed out while enabling automation mode.")
        return SimpleNamespace(stdin=io.BytesIO(), poll=lambda: 65)

    monkeypatch.setattr(session.runtime, "_spawn", spawn)
    with pytest.raises(Error) as exc:
        session.start(PHONE, tmp_path, tmp_path / "plan.xctestrun", SIGNING)
    assert exc.value.code == "UI_AUTOMATION_TIMEOUT"
    assert not (tmp_path / "session.json").exists()


def test_network_timeout_does_not_resend(tmp_path, monkeypatch):
    import plistlib

    plan = tmp_path / "template.xctestrun"
    plan.write_bytes(plistlib.dumps({"MobDeckUITests": {}}))
    attempts = []

    def timeout(*args, **kwargs):
        attempts.append(args)
        request = plistlib.loads(Path(args[3]).read_bytes())["MobDeckUITests"]["EnvironmentVariables"]
        decoded = json.loads(base64.b64decode(request["MOBDECK_REQUEST"]))
        assert decoded == {"app": APP, "steps": [{"action": "tap", "label": "确认"}]}
        raise Error("TOOL_TIMEOUT", "timeout")

    monkeypatch.setattr(session.runtime, "run", timeout)
    with pytest.raises(Error) as exc:
        session.execute(
            replace(PHONE, transport="network"), plan, None, APP, [{"action": "tap", "label": "确认"}]
        )
    assert exc.value.code == "XCTEST_UNVERIFIED" and len(attempts) == 1
    assert list(tmp_path.iterdir()) == [plan]
