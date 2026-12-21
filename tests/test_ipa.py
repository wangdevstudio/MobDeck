"""Exercise the IPA pipeline without devices, Apple accounts or private keys."""

import hashlib
import json
import plistlib
import subprocess
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from mobdeck.cli import main
from mobdeck.core import Error
from mobdeck.packages import ipa
from mobdeck.packages.ipa import bundle, provisioning
from mobdeck.packages.ipa.provisioning import APP_ID, GROUPS, TEAM

BID = "dev.mobdeck.demo"
DEVICE = "DEVICE-E"
CERT = b"fake development certificate"
SHA = hashlib.sha1(CERT).hexdigest().upper()


def make_profile(path, team="DEMO", pattern="*", devices=(DEVICE,), cert=CERT, days=10):
    now = datetime.now()
    data = {
        "Name": path.stem,
        "TeamIdentifier": [team],
        "ApplicationIdentifierPrefix": ["PREFIX"],
        "Platform": ["iOS"],
        "CreationDate": now - timedelta(days=2),
        "ExpirationDate": now + timedelta(days=days),
        "ProvisionedDevices": devices,
        "DeveloperCertificates": [cert],
        "Entitlements": {APP_ID: f"PREFIX.{pattern}", TEAM: team, GROUPS: ["PREFIX.*"]},
    }
    path.write_bytes(plistlib.dumps(data))
    return path


def make_ipa(path, executable="Demo", platform="iPhoneOS", nested=False):
    def add(folder, bid, binary):
        archive.writestr(
            folder + "/Info.plist",
            plistlib.dumps(
                {
                    "CFBundleIdentifier": bid,
                    "CFBundleVersion": "12",
                    "CFBundleShortVersionString": "1.2",
                    "CFBundleSupportedPlatforms": [platform],
                    "CFBundleExecutable": binary,
                }
            ),
        )
        archive.writestr(folder + "/Demo", b"test Mach-O placeholder")

    app = "Payload/Mob Deck.app"
    with zipfile.ZipFile(path, "w") as archive:
        add(app, BID, executable)
        if nested:
            ext = app + "/PlugIns/Share.appex"
            add(ext, BID + ".share", "Demo")
            add(ext + "/Frameworks/F.framework", "dev.mobdeck.framework", "Demo")
            archive.writestr(app + "/Frameworks/libSwift.dylib", b"test")
    return path


@pytest.fixture
def tools(monkeypatch):
    signed = []
    state = {
        "encrypted": False,
        "signed": signed,
        "verify": True,
        "old": {},
        "identities": f'1) {SHA} "Apple Development: Demo"',
    }

    def run(cmd, *args, **kwargs):
        def output(value=b"", code=0):
            return subprocess.CompletedProcess([cmd, *args], code, value, b"")

        if cmd == "/usr/bin/security":
            if args[0] == "find-identity":
                return output(state["identities"].encode())
            assert args[0] == "cms"
            return output(args[-1].read_bytes())
        if cmd == "/usr/bin/otool":
            return output(b"Load command 0\ncryptid " + (b"1" if state["encrypted"] else b"0"))
        assert cmd == "/usr/bin/codesign"
        item = args[-1]
        sidecar = item / "test.plist"
        if args[0] == "-d":
            return output(sidecar.read_bytes() if sidecar.exists() else plistlib.dumps(state["old"]))
        if args[0] == "--verify":
            return output(code=0 if state["verify"] else 1)
        assert args[:3] == ("--force", "--sign", SHA)
        signed.append(item.name)
        if item.suffix in (".app", ".appex"):
            assert (item / "embedded.mobileprovision").is_file()
            assert "--generate-entitlement-der" in args
            sidecar.write_bytes(Path(args[args.index("--entitlements") + 1]).read_bytes())
        else:
            assert "--entitlements" not in args
        return output()

    for module in (ipa, provisioning, bundle):
        monkeypatch.setattr(module, "run", run)
    return state


@pytest.mark.parametrize(
    "identities", ["0 valid identities found", f'1) {SHA} "Apple Distribution: Demo"']
)
def test_missing_development_identity_guides_recovery(tmp_path, tools, capsys, identities):
    source = make_ipa(tmp_path / "Demo.ipa")
    profile = make_profile(tmp_path / "test.mobileprovision")
    tools["identities"] = identities
    args = [str(source), "-d", f"ios:{DEVICE}", "--profile", str(profile)]
    assert main(["ipa", "plan", *args, "--json"]) == 5
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "CERTIFICATE_MISSING"
    assert error["stage"] == "plan"
    assert error["message"] == ipa.CERTIFICATE_HELP
    assert main(["ipa", "resign", *args]) == 5
    message = capsys.readouterr().err
    for step in (
        "Manage Certificates",
        "Apple Development",
        ".p12",
        "私钥",
        "mobdeck ios certificates",
        "mobdeck ipa plan",
        "mobdeck install",
    ):
        assert step in message
    assert not tools["signed"]
    assert not (tmp_path / "Demo.signed.ipa").exists()


def test_direct_preflight_needs_no_local_signing_identity(tmp_path, tools):
    source = make_ipa(tmp_path / "Demo.ipa")
    profile = make_profile(tmp_path / "test.mobileprovision")
    with zipfile.ZipFile(source, "a") as archive:
        archive.write(profile, "Payload/Mob Deck.app/embedded.mobileprovision")
    tools["old"] = {APP_ID: f"PREFIX.{BID}", GROUPS: [f"PREFIX.{BID}"], TEAM: "DEMO"}
    tools["identities"] = "0 valid identities found"
    ipa.check_install(ipa.inspect(source), DEVICE)
    assert not tools["signed"]


def test_missing_profiles_guides_recovery(tmp_path, tools, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    source = make_ipa(tmp_path / "Demo.ipa")
    with pytest.raises(Error) as failure:
        ipa.plan(source, DEVICE)
    assert failure.value.code == "PROFILE_MISSING"
    assert str(failure.value) == ipa.PROFILE_HELP
    assert "App ID" in ipa.PROFILE_HELP and "UDID" in ipa.PROFILE_HELP
    assert "开发证书" in ipa.PROFILE_HELP and "mobdeck ios profiles" in ipa.PROFILE_HELP
    assert not tools["signed"]


def test_signing_with_wildcard_and_exact_profiles(tmp_path, tools):
    original = make_ipa(tmp_path / "original.ipa", nested=True)
    source = original.read_bytes()
    profiles = [
        make_profile(tmp_path / "wild.mobileprovision"),
        make_profile(tmp_path / "exact.mobileprovision", pattern=BID),
    ]
    inspected = ipa.inspect(original)
    assert inspected.app_id == BID
    assert {"PROFILE_MISSING", "APPLICATION_IDENTIFIER_MISSING", "ENTITLEMENTS_MISSING"}.issubset(
        inspected.extra["issues"]
    )
    with pytest.raises(Error) as failure:
        ipa.check_install(inspected, DEVICE)
    assert failure.value.code == "PROFILE_MISSING"

    plan = ipa.plan(original, DEVICE, profiles=profiles)
    assert plan["team"] == "DEMO"
    assert plan["signing_id"] == f"PREFIX.{BID}"
    assert [item["profile"]["name"] for item in plan["components"]] == ["exact", "wild"]
    assert DEVICE not in json.dumps(plan)
    assert not tools["signed"]
    output = tmp_path / "fixed.ipa"
    signed = ipa.resign(original, DEVICE, output, profiles=profiles)
    assert signed == ipa.inspect(output)
    assert signed.signing_id == f"PREFIX.{BID}"
    assert signed.extra["issues"] == []
    assert original.read_bytes() == source
    assert tools["signed"][0] == "F.framework"
    assert tools["signed"][-1] == "Mob Deck.app"
    ipa.check_install(signed, DEVICE)
    with pytest.raises(Error) as failure:
        ipa.check_install(signed, "ANOTHER")
    assert failure.value.code == "PROFILE_DEVICE_MISMATCH"

    with pytest.raises(Error) as failure:
        ipa.resign(original, DEVICE, original, profiles=profiles)
    assert failure.value.code == "OUTPUT_EXISTS"
    assert original.read_bytes() == source


@pytest.mark.parametrize(
    ("override", "expected"),
    [
        ({"cert": b"missing"}, "PROFILE_CERTIFICATE_MISMATCH"),
        ({"days": -1}, "PROFILE_EXPIRED"),
        ({"devices": ["OTHER"]}, "PROFILE_DEVICE_MISMATCH"),
        ({"pattern": "dev.other"}, "PROFILE_MISSING"),
    ],
)
def test_plan_rejects_incompatible_profiles(tmp_path, tools, override, expected):
    app = make_ipa(tmp_path / "demo.ipa")
    profile = make_profile(tmp_path / "profile.mobileprovision", **override)
    with pytest.raises(Error) as failure:
        ipa.plan(app, DEVICE, profiles=[profile])
    assert failure.value.code == expected
    assert failure.value.exit_code == 5
    assert "mobdeck ipa plan" in str(failure.value)
    assert "mobdeck ios profiles" in str(failure.value)
    assert not tools["signed"]


def test_plan_rejects_multiple_teams_and_accepts_explicit_team(tmp_path, tools):
    app = make_ipa(tmp_path / "demo.ipa")
    profiles = [make_profile(tmp_path / name, team=name) for name in ("A", "B")]
    with pytest.raises(Error) as failure:
        ipa.plan(app, DEVICE, profiles=profiles)
    assert failure.value.code == "TEAM_AMBIGUOUS"
    assert ipa.plan(app, DEVICE, team="B", profiles=profiles)["team"] == "B"


@pytest.mark.parametrize(
    "required",
    [
        {"aps-environment": "production"},
        {APP_ID: f"OLD.{BID}", GROUPS: ["OLD.shared"]},
    ],
)
def test_plan_preserves_required_capabilities(tmp_path, tools, required):
    app = make_ipa(tmp_path / "demo.ipa")
    profile = make_profile(tmp_path / "dev")
    tools["old"] = required
    with pytest.raises(Error) as failure:
        ipa.plan(app, DEVICE, profiles=[profile])
    assert failure.value.code == "ENTITLEMENT_MISMATCH"
    assert failure.value.details["conflicts"][0]["key"] in required
    assert not tools["signed"]


def test_encrypted_ipa_inspectable_but_rejected_for_install_and_resign(tmp_path, tools):
    original = make_ipa(tmp_path / "sealed.ipa")
    tools["encrypted"] = True
    package = ipa.inspect(original)
    assert package.extra["encrypted"] is True
    with pytest.raises(Error) as failure:
        ipa.check_install(package, DEVICE)
    assert failure.value.code == "IPA_ENCRYPTED"
    with pytest.raises(Error) as failure:
        ipa.resign(original, DEVICE, tmp_path / "out.ipa")
    assert failure.value.code == "IPA_ENCRYPTED"
    assert not tools["signed"]
    assert not (tmp_path / "out.ipa").exists()


def test_verify_failure_never_publishes_a_signed_package(tmp_path, tools):
    original = make_ipa(tmp_path / "demo.ipa")
    profile = make_profile(tmp_path / "profile")
    tools["verify"] = False
    with pytest.raises(Error) as failure:
        ipa.resign(original, DEVICE, tmp_path / "out.ipa", profiles=[profile])
    assert failure.value.code == "SIGNATURE_INVALID"
    assert not (tmp_path / "out.ipa").exists()


@pytest.mark.parametrize("params", [{"platform": "iPhoneSimulator"}, {"executable": "../../other"}])
def test_bad_bundle_metadata(tmp_path, tools, params):
    original = make_ipa(tmp_path / "bad.ipa", **params)
    with pytest.raises(Error) as failure:
        ipa.inspect(original)
    assert failure.value.exit_code == 5
    assert not tools["signed"]


def test_original_keychain_scope_migrates_but_debug_permission_does_not(tmp_path, tools):
    source = make_ipa(tmp_path / "source.ipa")
    tools["old"] = {
        APP_ID: f"OLD.{BID}",
        GROUPS: [f"OLD.{BID}"],
        TEAM: "PREVIOUS",
        "get-task-allow": True,
    }
    profile = make_profile(tmp_path / "new-team.mobileprovision")
    output = tmp_path / "new.ipa"
    ipa.resign(source, DEVICE, output, profiles=[profile])
    with zipfile.ZipFile(output) as z:
        signed = plistlib.loads(z.read("Payload/Mob Deck.app/test.plist"))
    assert signed == {APP_ID: f"PREFIX.{BID}", GROUPS: [f"PREFIX.{BID}"], TEAM: "DEMO"}


def test_explicit_invalid_profile_fails_without_falling_back(tmp_path, tools):
    source = make_ipa(tmp_path / "source.ipa")
    broken = tmp_path / "broken.mobileprovision"
    broken.write_bytes(b"invalid")
    with pytest.raises(Error) as failure:
        ipa.plan(source, DEVICE, profiles=[broken])
    assert failure.value.code == "PROFILE_INVALID"
    assert not tools["signed"]


def test_shared_group_wildcard_valid_for_direct_install_but_not_for_new_signature(tmp_path, tools):
    source = make_ipa(tmp_path / "source.ipa")
    profile = make_profile(tmp_path / "profile")
    with zipfile.ZipFile(source, "a") as z:
        z.write(profile, "Payload/Mob Deck.app/embedded.mobileprovision")
    app_id = f"PREFIX.{BID}"
    tools["old"] = {APP_ID: app_id, GROUPS: [app_id, "PREFIX.shared"], TEAM: "DEMO"}

    ipa.check_install(ipa.inspect(source), DEVICE)
    with pytest.raises(Error) as failure:
        ipa.resign(source, DEVICE, tmp_path / "output.ipa", profiles=[profile])
    assert failure.value.code == "ENTITLEMENT_MISMATCH"
    assert failure.value.details["conflicts"] == [{"app_id": BID, "key": GROUPS}]
    assert not tools["signed"]

    data = plistlib.loads(profile.read_bytes())
    data["Entitlements"][GROUPS].append("PREFIX.shared")
    profile.write_bytes(plistlib.dumps(data))
    signed = ipa.resign(source, DEVICE, tmp_path / "signed.ipa", profiles=[profile])
    with zipfile.ZipFile(signed.path) as z:
        assert plistlib.loads(z.read("Payload/Mob Deck.app/test.plist")) == tools["old"]
    ipa.check_install(signed, DEVICE)


@pytest.mark.parametrize(
    ("key", "value", "denied"),
    [
        (GROUPS, ["PREFIX.shared"], ["OTHER.*"]),
        ("aps-environment", "production", "development"),
        (provisioning.APP_GROUPS, ["group.example", "group.shared"], ["group.example"]),
        ("com.apple.developer.associated-domains", ["applinks:example.com"], None),
    ],
)
def test_preflight_rejects_mismatch_but_allows_compatible_repair(tmp_path, tools, key, value, denied):
    source = make_ipa(tmp_path / "source.ipa")
    profile = make_profile(tmp_path / "profile")
    data = plistlib.loads(profile.read_bytes())
    if denied is not None:
        data["Entitlements"][key] = denied
    with zipfile.ZipFile(source, "a") as z:
        z.writestr("Payload/Mob Deck.app/embedded.mobileprovision", plistlib.dumps(data))
    tools["old"] = {APP_ID: f"PREFIX.{BID}", TEAM: "DEMO", key: value}
    inspected = ipa.inspect(source)
    assert "ENTITLEMENT_MISMATCH" in inspected.extra["issues"]
    with pytest.raises(Error) as failure:
        ipa.check_install(inspected, DEVICE)
    assert failure.value.code == "ENTITLEMENT_MISMATCH"
    assert failure.value.details["conflicts"] == [{"app_id": BID, "key": key}]
    data["Entitlements"][key] = value
    profile.write_bytes(plistlib.dumps(data))
    plan = ipa.plan(source, DEVICE, profiles=[profile])
    assert plan["signing_id"] == f"PREFIX.{BID}"
    assert not tools["signed"]
