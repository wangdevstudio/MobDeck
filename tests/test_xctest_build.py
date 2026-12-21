"""XCTest signing, destination selection and per-run configuration, with synthetic tools."""

import plistlib
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from mobdeck import xctest
from mobdeck.core import Device, Error
from mobdeck.packages.ipa.provisioning import APP_ID, Profile
from mobdeck.xctest import build, host

PHONE = Device("ios", "USB-123")
TEAM = "ABCD123456"
PROFILE = Profile(
    path=Path("test.mobileprovision"),
    name="Development",
    team=TEAM,
    prefix="PREFIX1234",
    start=datetime(2000, 1, 1, tzinfo=UTC),
    end=datetime(2100, 1, 1, tzinfo=UTC),
    permissions={APP_ID: "PREFIX1234.*", "get-task-allow": True},
    devices=frozenset({PHONE.native_id}),
    fingerprints=frozenset({"local"}),
    enterprise=False,
)


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(build.ipa, "certificates", lambda: [{"fingerprint": "local"}])
    monkeypatch.setattr(build, "load_profiles", lambda: [PROFILE])
    monkeypatch.setattr(xctest, "run", lambda *a, **kw: CompletedProcess(a, 0, b"Xcode 16.4"))
    monkeypatch.setattr(build, "run", lambda *a, **kw: pytest.fail("unexpected xcodebuild call"))


def test_team_requires_matching_development_profile(monkeypatch):
    exact = replace(
        PROFILE, permissions={APP_ID: "PREFIX1234.org.demo.Runner.xctrunner", "get-task-allow": True}
    )
    other = replace(PROFILE, team="OTHER12345")
    profiles = [
        exact,
        replace(other, devices=frozenset({"ANOTHER"})),
        replace(other, fingerprints=frozenset({"different"})),
        replace(other, end=PROFILE.start),
        replace(other, permissions={APP_ID: "PREFIX1234.*", "get-task-allow": False}),
        replace(other, permissions={APP_ID: "PREFIX1234.org.demo.Runner", "get-task-allow": True}),
    ]
    monkeypatch.setattr(build, "load_profiles", lambda: profiles)
    assert build._select_team(PHONE, "org.demo.Runner") == TEAM
    with pytest.raises(Error) as exc:
        build._select_team(PHONE, None)
    assert exc.value.code == "PROFILE_MISSING"
    profiles.append(other)
    with pytest.raises(Error) as exc:
        build._select_team(PHONE, "org.demo.Runner")
    assert exc.value.code == "TEAM_AMBIGUOUS"
    assert exc.value.details["candidates"] == [TEAM, other.team]


def _products(derived, bundle, signed=True):
    products = derived / "Build/Products"
    signature = products / "Debug-iphoneos/MobDeckUITests-Runner.app/_CodeSignature/CodeResources"
    signature.parent.mkdir(parents=True)
    if signed:
        signature.touch()
    plan = products / "MobDeckUITests_iphoneos26.0-arm64.xctestrun"
    spec = {"IsUITestBundle": True, "TestHostBundleIdentifier": bundle + ".xctrunner"}
    plan.write_bytes(plistlib.dumps({"MobDeckUITests": spec}))
    return plan


@pytest.mark.parametrize("updates", [False, True])
def test_build_targets_selected_phone_and_only_updates_on_request(tmp_path, monkeypatch, updates):
    runner = "org.demo.Runner" if updates else None
    bundle = runner or f"com.mobdeck.{TEAM}.UITests"
    if updates:
        # An explicit team may need to provision the runner for the first time.
        monkeypatch.setattr(build, "load_profiles", lambda: [])
    plan = _products(tmp_path / "DerivedData", bundle)

    def run(*args, **kwargs):
        assert args[:2] == ("xcodebuild", "build-for-testing")
        assert args.count("-destination") == 1
        assert args[args.index("-destination") + 1] == "platform=iOS,id=USB-123"
        assert args[args.index("-derivedDataPath") + 1] == tmp_path / "DerivedData"
        assert args[args.index("-project") + 1] == tmp_path / "MobDeck.xcodeproj"
        assert args[args.index("-scheme") + 1] == "MobDeckUITests"
        assert f"DEVELOPMENT_TEAM={TEAM}" in args
        assert f"PRODUCT_BUNDLE_IDENTIFIER={bundle}" in args
        assert ("-allowProvisioningUpdates" in args) is updates
        assert "-allowProvisioningDeviceRegistration" not in args
        assert all((tmp_path / name).is_file() for name in build.SOURCES)
        return CompletedProcess(args, 0)

    monkeypatch.setattr(build, "run", run)
    path, signing = build.build(
        PHONE, tmp_path, team=TEAM if updates else None, runner_id=runner, updates=updates
    )
    assert path == plan
    assert signing == {"team": TEAM, "runner_id": bundle, "runner_app_id": bundle + ".xctrunner"}


def test_missing_identity_stops_before_build(monkeypatch, tmp_path):
    monkeypatch.setattr(build.ipa, "certificates", lambda: [])
    with pytest.raises(Error) as exc:
        build.build(PHONE, tmp_path, team=None, runner_id=None, updates=False)
    assert exc.value.code == "CERTIFICATE_MISSING"
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("missing", ["xcodebuild", "iphoneos", "xcresulttool"])
def test_old_xcode_or_missing_dependencies_stop_before_build(monkeypatch, tmp_path, missing):
    def probe(*args, **kwargs):
        if missing in args:
            if missing == "xcodebuild":
                return CompletedProcess(args, 0, b"Xcode 15.4")
            raise Error("TOOL_FAILED", "missing dependency")
        return CompletedProcess(args, 0, b"Xcode 16.4")

    monkeypatch.setattr(xctest, "run", probe)
    with pytest.raises(Error) as exc:
        build.build(PHONE, tmp_path, team=TEAM, runner_id=None, updates=True)
    assert exc.value.code == "CAPABILITY_UNAVAILABLE" and exc.value.exit_code == 3
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "diagnostic,code",
    [
        (b"No profiles for runner were found", "XCTEST_SIGNING_FAILED"),
        (b"Swift compilation failed", "XCTEST_BUILD_FAILED"),
    ],
)
def test_build_diagnostics(tmp_path, monkeypatch, diagnostic, code):
    monkeypatch.setattr(build, "run", lambda *a, **kw: CompletedProcess(a, 65, b"", diagnostic))
    with pytest.raises(Error) as exc:
        build.build(PHONE, tmp_path, team=TEAM, runner_id=None, updates=False)
    assert exc.value.code == code and exc.value.details["returncode"] == 65
    assert diagnostic.decode() in str(exc.value)


@pytest.mark.parametrize("bundle,signed", [("org.demo.Runner", False), ("org.other.Runner", True)])
def test_successful_build_requires_signed_matching_host(tmp_path, monkeypatch, bundle, signed):
    _products(tmp_path / "DerivedData", bundle, signed)
    monkeypatch.setattr(build, "run", lambda *a, **kw: CompletedProcess(a, 0))
    with pytest.raises(Error) as exc:
        build.build(PHONE, tmp_path, team=TEAM, runner_id="org.demo.Runner", updates=False)
    assert exc.value.code == "XCTEST_BUILD_FAILED"


@pytest.mark.parametrize("interrupted", [False, True])
def test_invocation_uses_disposable_private_copy(tmp_path, interrupted):
    plan = tmp_path / "Runner.xctestrun"
    bundle = tmp_path / "Test.xcresult"
    original = plistlib.dumps(
        {
            "MobDeckUITests": {
                "EnvironmentVariables": {"existing": "kept"},
                "TestHostPath": "__TESTROOT__/Runner.app",
            }
        }
    )
    plan.write_bytes(original)
    env = {"MOBDECK_TOKEN": "private-value"}
    with pytest.raises(KeyboardInterrupt) if interrupted else nullcontext():
        with host.invocation(plan, PHONE.native_id, env, bundle) as args:
            assert args[0] == "test-without-building"
            assert "private-value" not in " ".join(args)
            assert args[args.index("-destination") + 1] == "platform=iOS,id=USB-123"
            assert args[args.index("-resultBundlePath") + 1] == str(bundle)
            copy = Path(args[args.index("-xctestrun") + 1])
            assert copy != plan and copy.parent == plan.parent and copy.stat().st_mode & 0o077 == 0
            assert plan.read_bytes() == original
            spec = plistlib.loads(copy.read_bytes())["MobDeckUITests"]
            assert spec["TestHostPath"] == "__TESTROOT__/Runner.app"
            assert spec["EnvironmentVariables"] == {"existing": "kept", **env}
            if interrupted:
                raise KeyboardInterrupt
    assert not copy.exists() and plan.read_bytes() == original
