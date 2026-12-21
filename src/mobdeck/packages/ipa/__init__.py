"""Offline IPA inspection, preflight checks and development re-signing."""

from __future__ import annotations

import plistlib
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from mobdeck.core import Error, Package
from mobdeck.runtime import run

from .archive import pack, unpack
from .bundle import Bundle, analyze, read_entitlements, verify
from .provisioning import (
    CERTIFICATE_HELP,
    PROFILE_HELP,
    Plan,
    certificates,
    load_profiles,
    profiles,
    select,
    unauthorized_capabilities,
)

__all__ = [
    "CERTIFICATE_HELP",
    "PROFILE_HELP",
    "certificates",
    "check_install",
    "inspect",
    "plan",
    "profiles",
    "require_identity",
    "resign",
]


def inspect(path: Path) -> Package:
    """Return issues as data so that a broken signature can still be diagnosed."""
    with TemporaryDirectory(prefix="mobdeck-ipa-") as temp:
        return analyze(unpack(path, Path(temp))).package(path)


def check_install(package: Package, udid: str) -> None:
    """Validate the exact original bundle for direct installation without modifying it."""
    with TemporaryDirectory(prefix="mobdeck-ipa-") as temp:
        bundle = analyze(unpack(package.path, Path(temp)))
        actual = bundle.package(package.path)
        if (actual.app_id, actual.build, actual.signing_id) != (
            package.app_id,
            package.build,
            package.signing_id,
        ):
            raise Error("PACKAGE_CHANGED", "IPA 在检查后发生变化。", stage="preflight", exit_code=5)
        bundle.require_unencrypted()
        for component in bundle.targets.values():
            profile = component.profile
            if profile and "ENTITLEMENT_MISMATCH" in component.issues:
                keys = unauthorized_capabilities(component.entitlements, profile)
                raise Error(
                    "ENTITLEMENT_MISMATCH",
                    f"{component.bid} 的描述文件未授权 {', '.join(keys)}。",
                    stage="preflight",
                    exit_code=5,
                    app_id=component.bid,
                    conflicts=[{"app_id": component.bid, "key": key} for key in keys],
                )
            if component.issues:
                raise Error(
                    component.issues[0],
                    f"{component.bid} 的签名资料不完整或不匹配，请运行 mobdeck ipa plan。",
                    stage="preflight",
                    exit_code=5,
                    app_id=component.bid,
                    issues=component.issues,
                )
            if profile and not profile.enterprise and udid.upper() not in profile.devices:
                raise Error(
                    "PROFILE_DEVICE_MISMATCH",
                    f"{component.bid} 的描述文件未授权目标设备。",
                    stage="preflight",
                    exit_code=5,
                    app_id=component.bid,
                )
        verify(bundle.main.path, "preflight")


def require_identity() -> set[str]:
    """Fail before device setup when this Mac cannot sign at all."""
    identities = {item["fingerprint"] for item in certificates()}
    if not identities:
        raise Error("CERTIFICATE_MISSING", CERTIFICATE_HELP, stage="plan", exit_code=5)
    return identities


def _select(bundle: Bundle, udid: str, team: str | None, paths: list[Path] | None) -> Plan:
    bundle.require_unencrypted()
    targets = {item.bid: item.entitlements for item in bundle.targets.values()}
    fingerprints = require_identity()
    return select(targets, load_profiles(paths), fingerprints, udid, team)


def plan(path: Path, udid: str, team: str | None = None, profiles: list[Path] | None = None) -> dict:
    """Build a read-only signing plan. A known UDID works without a connected device."""
    with TemporaryDirectory(prefix="mobdeck-ipa-") as temp:
        bundle = analyze(unpack(path, Path(temp)))
        chosen = _select(bundle, udid, team, profiles)
        return {**chosen.summary(bundle.main.bid), "issues": bundle.package(path).extra["issues"]}


def _sign(bundle: Bundle, chosen: Plan, root: Path) -> None:
    for path in bundle.sign_order:
        args = ["/usr/bin/codesign", "--force", "--sign", chosen.fingerprint, "--timestamp=none"]
        component = bundle.targets.get(path)
        if component:
            selection = chosen.by_id[component.bid]
            shutil.copyfile(selection.profile.path, path / "embedded.mobileprovision")
            plist = root / "entitlements.plist"
            plist.write_bytes(plistlib.dumps(selection.entitlements))
            args.extend(["--entitlements", plist, "--generate-entitlement-der"])
        signed = run(*args, path, check=False)
        if signed.returncode:
            raise Error(
                "SIGNING_FAILED",
                f"无法签名 {path.name}。{signed.stderr.decode(errors='replace')[:512]}",
                stage="sign",
                exit_code=5,
            )
        if component:
            actual = read_entitlements(path)
            if actual != selection.entitlements:
                raise Error(
                    "SIGNATURE_INVALID",
                    f"{path.name} 的签名权限与计划不一致。",
                    stage="sign",
                    exit_code=5,
                )
            component.entitlements = actual
            component.profile = selection.profile
            component.issues = []
    verify(bundle.main.path, "sign")


def resign(
    path: Path, udid: str, output: Path, team: str | None = None, profiles: list[Path] | None = None
) -> Package:
    """Re-sign in a private workspace and write a new archive. No device operations."""
    if output.exists() or output.is_symlink():
        raise Error("OUTPUT_EXISTS", "签名输出已存在。", stage="sign", exit_code=5)
    with TemporaryDirectory(prefix="mobdeck-ipa-") as temp:
        root = Path(temp)
        bundle = analyze(unpack(path, root))
        chosen = _select(bundle, udid, team, profiles)
        _sign(bundle, chosen, root)
        pack(bundle.main.path, output)
        return bundle.package(output)
