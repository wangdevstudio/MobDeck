"""Inspect iOS bundle metadata, embedded profiles and executable signatures."""

from __future__ import annotations

import plistlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from xml.parsers.expat import ExpatError

from mobdeck.core import Error, Package
from mobdeck.runtime import run

from .provisioning import APP_ID, TEAM, Profile, allows, read_profile, unauthorized_capabilities


def _invalid(message: str, code: str = "IPA_INVALID") -> Error:
    return Error(code, message, exit_code=5, stage="inspect")


def _dictionary(raw: bytes, name: str) -> dict:
    try:
        value = plistlib.loads(raw)
        if isinstance(value, dict):
            return value
    except (plistlib.InvalidFileException, ExpatError, ValueError, TypeError, OverflowError):
        pass
    raise _invalid(f"{name} 的属性列表无效。")


def read_entitlements(path: Path) -> dict:
    result = run("/usr/bin/codesign", "-d", "--entitlements", "-", "--xml", path, check=False)
    if result.returncode and b"not signed at all" not in result.stderr:
        raise _invalid(f"无法读取 {path.name} 的签名权限。", "SIGNATURE_UNREADABLE")
    return _dictionary(result.stdout, path.name) if result.stdout.strip() else {}


def verify(path: Path, stage: str) -> None:
    result = run("/usr/bin/codesign", "--verify", "--deep", "--strict", path, check=False)
    if result.returncode:
        raise Error("SIGNATURE_INVALID", f"{path.name} 的签名未通过本地验证。", stage=stage, exit_code=5)


def _metadata(path: Path) -> tuple[dict, Path]:
    plist = path / "Info.plist"
    if not plist.is_file() or plist.stat().st_size > 8 * 1024**2:
        raise _invalid(f"{path.name} 缺少有效的 Info.plist。")
    info = _dictionary(plist.read_bytes(), path.name)
    bid = info.get("CFBundleIdentifier")
    exe = info.get("CFBundleExecutable")
    if not isinstance(bid, str) or not re.fullmatch(r"[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*", bid):
        raise _invalid(f"{path.name} 的 Bundle ID 无效。")
    if not isinstance(exe, str) or not exe or Path(exe).name != exe or not (path / exe).is_file():
        raise _invalid(f"{path.name} 缺少有效的可执行文件。")
    platforms = info.get("CFBundleSupportedPlatforms", ["iPhoneOS"])
    if not isinstance(platforms, list) or "iPhoneOS" not in platforms:
        raise _invalid(f"{path.name} 不是 iOS 真机组件。", "PACKAGE_PLATFORM_MISMATCH")
    return info, path / exe


def _encrypted(binary: Path) -> bool:
    result = run("/usr/bin/otool", "-arch", "all", "-l", binary, check=False)
    if result.returncode or b"Load command" not in result.stdout:
        raise _invalid(f"无法读取 Mach-O 可执行文件 {binary.name}。", "IPA_INVALID_BINARY")
    return bool(re.search(rb"\bcryptid\s+[1-9]", result.stdout))


@dataclass
class Component:
    path: Path
    info: dict
    entitlements: dict
    issues: list[str]
    profile: Profile | None

    @property
    def bid(self) -> str:
        return self.info["CFBundleIdentifier"]

    @property
    def signing_id(self) -> str:
        value = self.entitlements.get(APP_ID)
        return value if isinstance(value, str) else ""

    def describe(self) -> dict:
        return {
            "app_id": self.bid,
            "signing_id": self.signing_id,
            "profile": self.profile.summary() if self.profile else None,
            "issues": self.issues,
        }


def _component(path: Path, info: dict) -> Component:
    ent = read_entitlements(path)
    issues = []
    profile_path = path / "embedded.mobileprovision"
    profile = None
    if profile_path.exists():
        try:
            profile = read_profile(profile_path)
        except Error as exc:
            if exc.code not in ("PROFILE_INVALID", "PROFILE_PLATFORM_MISMATCH"):
                raise
            issues.append(exc.code)
    else:
        issues.append("PROFILE_MISSING")

    signing_id = ent.get(APP_ID)
    bid = info["CFBundleIdentifier"]
    if not signing_id:
        issues.append("APPLICATION_IDENTIFIER_MISSING")
    elif not isinstance(signing_id, str) or not signing_id.endswith("." + bid):
        issues.append("APPLICATION_IDENTIFIER_MISMATCH")
    if not ent:
        issues.append("ENTITLEMENTS_MISSING")
    if profile:
        if not profile.start <= datetime.now(UTC) < profile.end:
            issues.append("PROFILE_EXPIRED")
        if signing_id and (
            signing_id != f"{profile.prefix}.{bid}" or not allows(profile.pattern, signing_id)
        ):
            issues.append("PROFILE_BUNDLE_MISMATCH")
        if TEAM in ent and ent[TEAM] != profile.team:
            issues.append("PROFILE_TEAM_MISMATCH")
        if unauthorized_capabilities(ent, profile):
            issues.append("ENTITLEMENT_MISMATCH")
    return Component(path, info, ent, issues, profile)


@dataclass
class Bundle:
    main: Component
    targets: dict[Path, Component]
    sign_order: list[Path]
    encrypted: list[str]

    def package(self, path: Path) -> Package:
        main = self.main
        info = main.info
        issues = {issue for component in self.targets.values() for issue in component.issues}
        if self.encrypted:
            issues.add("IPA_ENCRYPTED")
        return Package(
            path=path,
            format="ipa",
            app_id=main.bid,
            name=str(info.get("CFBundleDisplayName") or info.get("CFBundleName") or main.path.stem),
            version=str(info.get("CFBundleShortVersionString", "")),
            build=str(info.get("CFBundleVersion", "")),
            signing_id=main.signing_id,
            extra={
                "issues": sorted(issues),
                "components": [component.describe() for component in self.targets.values()],
                "encrypted": bool(self.encrypted),
                "encrypted_files": self.encrypted,
                "minimum_os": str(info.get("MinimumOSVersion", "")),
            },
        )

    def require_unencrypted(self) -> None:
        if self.encrypted:
            raise _invalid("IPA 含加密可执行文件，请提供开发者导出的未加密测试包。", "IPA_ENCRYPTED")


def analyze(app: Path) -> Bundle:
    nested = [
        p
        for p in app.rglob("*")
        if (p.is_dir() and p.suffix in (".app", ".appex", ".framework"))
        or (p.is_file() and p.suffix == ".dylib")
    ]
    order = sorted(nested, key=lambda p: (-len(p.parts), p)) + [app]
    targets = {}
    encrypted = []
    bids = set()
    for path in [app, *order[:-1]]:
        if path.suffix == ".dylib":
            binary = path
        else:
            info, binary = _metadata(path)
            if path.suffix != ".framework":
                component = _component(path, info)
                if component.bid in bids:
                    raise _invalid(f"组件 Bundle ID 重复，无法独立签名 {component.bid}")
                bids.add(component.bid)
                targets[path] = component
        if _encrypted(binary):
            encrypted.append(str(binary.relative_to(app)))
        binary.chmod(0o755)
    return Bundle(targets[app], targets, order, encrypted)
