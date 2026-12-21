"""Prepare the standalone XCTest runner using Xcode's incremental build system."""

from __future__ import annotations

import os
import plistlib
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from xml.parsers.expat import ExpatError

from mobdeck import xctest
from mobdeck.core import Device, Error
from mobdeck.packages import ipa
from mobdeck.packages.ipa.provisioning import allows, load_profiles
from mobdeck.runtime import redact, run

SCHEME = "MobDeckUITests"
PROJECT = "MobDeck.xcodeproj"
SOURCES = (
    "MobDeckUITests.swift",
    "Session.swift",
    f"{PROJECT}/project.pbxproj",
    f"{PROJECT}/xcshareddata/xcschemes/{SCHEME}.xcscheme",
)


def directory(device: Device) -> Path:
    if not re.fullmatch("[A-Za-z0-9][A-Za-z0-9-]*", device.native_id):
        raise Error("INVALID_DEVICE", "无效的 iOS 真机标识。", stage="select", exit_code=4)
    path = Path(tempfile.gettempdir()) / f"mobdeck-ui-{os.getuid()}" / device.native_id
    for folder in (path.parent, path):
        folder.mkdir(mode=0o700, exist_ok=True)
        if folder.is_symlink() or folder.stat().st_uid != os.getuid() or folder.stat().st_mode & 0o077:
            raise Error("CACHE_UNSAFE", "调试工作目录所有者或访问权限异常。")
    return path


def _identifier(team, runner_id):
    return runner_id or f"com.mobdeck.{team}.UITests"


def _select_team(device: Device, runner_id: str | None) -> str:
    identities = ipa.require_identity()
    now = datetime.now(UTC)
    teams = {
        profile.team
        for profile in load_profiles()
        if not profile.rejection(now, device.native_id)
        and identities & profile.fingerprints
        and profile.permissions.get("get-task-allow")
        and allows(profile.pattern, f"{profile.prefix}.{_identifier(profile.team, runner_id)}.xctrunner")
    }
    if len(teams) > 1:
        raise Error(
            "TEAM_AMBIGUOUS",
            "请用 --team 指定 Runner 的开发团队。",
            candidates=sorted(teams),
            stage="preflight",
            exit_code=5,
        )
    if not teams:
        raise Error(
            "PROFILE_MISSING",
            "没有找到可用于此设备的 Runner 描述文件。请用 --team 指定团队，"
            "必要时加 --allow-provisioning-updates 允许 Xcode 更新签名材料。",
            stage="preflight",
            exit_code=5,
        )
    return teams.pop()


def build(device: Device, root: Path, *, team, runner_id, updates) -> tuple[Path, dict]:
    if not xctest.available():
        raise Error("CAPABILITY_UNAVAILABLE", xctest.SETUP, stage="dependencies", exit_code=3)
    team = team or _select_team(device, runner_id)
    if not re.fullmatch("[A-Z0-9]{10}", team):
        raise Error("INVALID_TEAM", "请指定正确的开发团队 ID。", stage="preflight", exit_code=5)
    bundle = _identifier(team, runner_id)
    # Keep Xcode's workspaces, source changes and build output out of the installed package.
    for name in SOURCES:
        content = (Path(__file__).parent / "Runner" / name).read_bytes()
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists() or target.read_bytes() != content:
            target.write_bytes(content)
    derived = root / "DerivedData"
    proc = run(
        "xcodebuild",
        "build-for-testing",
        "-project",
        root / PROJECT,
        "-scheme",
        SCHEME,
        "-destination",
        f"platform=iOS,id={device.native_id}",
        "-derivedDataPath",
        derived,
        "-quiet",
        "-hideShellScriptEnvironment",
        f"DEVELOPMENT_TEAM={team}",
        f"PRODUCT_BUNDLE_IDENTIFIER={bundle}",
        *(["-allowProvisioningUpdates"] if updates else []),
        timeout=300,
        check=False,
    )
    if proc.returncode:
        detail = redact((proc.stderr + proc.stdout).decode(errors="replace").strip())[-1500:]
        signing = re.search("provisioning|signing|profiles for|certificate", detail, re.I)
        raise Error(
            "XCTEST_SIGNING_FAILED" if signing else "XCTEST_BUILD_FAILED",
            f"XCTest Runner 构建失败，{detail or '请检查 Xcode 及设备状态。'}",
            stage="build",
            exit_code=5 if signing else 6,
            returncode=proc.returncode,
        )
    products = derived / "Build/Products"
    try:
        plan = max(products.glob(f"{SCHEME}_iphoneos*.xctestrun"), key=lambda p: p.stat().st_mtime_ns)
        spec = plistlib.loads(plan.read_bytes())[SCHEME]
        runner = products / f"Debug-iphoneos/{SCHEME}-Runner.app"
        if not spec["IsUITestBundle"] or spec["TestHostBundleIdentifier"] != bundle + ".xctrunner":
            raise ValueError
        if not (runner / "_CodeSignature/CodeResources").is_file():
            raise ValueError
    except (ValueError, KeyError, TypeError, OSError, plistlib.InvalidFileException, ExpatError) as exc:
        raise Error(
            "XCTEST_BUILD_FAILED", "Xcode 未生成预期的已签名 Runner 或测试配置。", stage="build"
        ) from exc
    return plan, {"team": team, "runner_id": bundle, "runner_app_id": bundle + ".xctrunner"}
