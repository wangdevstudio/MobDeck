"""Match an entire iOS bundle tree to one local development identity."""

from __future__ import annotations

import hashlib
import plistlib
import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from xml.parsers.expat import ExpatError

from mobdeck.core import Error
from mobdeck.runtime import run

APP_ID = "application-identifier"
TEAM = "com.apple.developer.team-identifier"
GROUPS = "keychain-access-groups"
APP_GROUPS = "com.apple.security.application-groups"
PROFILE_CAPABILITIES = (
    GROUPS,
    APP_GROUPS,
    "get-task-allow",
    "aps-environment",
    "com.apple.developer.associated-domains",
    "com.apple.developer.icloud-container-identifiers",
    "com.apple.developer.icloud-services",
    "com.apple.developer.ubiquity-container-identifiers",
    "com.apple.developer.ubiquity-kvstore-identifier",
)


def _failure(code: str, message: str, **details) -> Error:
    return Error(code, message, stage="plan", exit_code=5, **details)


def certificates() -> list[dict]:
    data = run("/usr/bin/security", "find-identity", "-v", "-p", "codesigning").stdout
    pairs = re.findall(r'\)\s+([A-Fa-f0-9]{40})\s+"([^"]+)"', data.decode(errors="replace"))
    return [
        {"fingerprint": sha.upper(), "name": name}
        for sha, name in pairs
        if name.startswith(("Apple Development:", "iPhone Developer:"))
    ]


def allows(granted, requested) -> bool:
    if isinstance(granted, list):
        values = requested if isinstance(requested, list) else [requested]
        return all(any(allows(pattern, value) for pattern in granted) for value in values)
    if isinstance(granted, str) and isinstance(requested, str):
        return granted == requested or (granted.endswith("*") and requested.startswith(granted[:-1]))
    return type(granted) is type(requested) and granted == requested


@dataclass(frozen=True)
class Profile:
    path: Path
    name: str
    team: str
    prefix: str
    start: datetime
    end: datetime
    permissions: dict
    devices: frozenset[str]
    fingerprints: frozenset[str]
    enterprise: bool

    @property
    def pattern(self) -> str:
        return self.permissions[APP_ID]

    def rejection(self, now: datetime, udid: str, team: str | None = None) -> str | None:
        if team and self.team != team:
            return "PROFILE_TEAM_MISMATCH"
        if now < self.start or self.end <= now:
            return "PROFILE_EXPIRED"
        if not self.enterprise and udid.upper() not in self.devices:
            return "PROFILE_DEVICE_MISMATCH"
        return None

    def summary(self) -> dict:
        return {
            "name": self.name,
            "team": self.team,
            "pattern": self.pattern,
            "expires": self.end.isoformat(),
            "device_count": len(self.devices),
        }


def read_profile(path: Path) -> Profile:
    if not path.is_file() or path.stat().st_size > 16 * 1024**2:
        raise _failure("PROFILE_INVALID", f"描述文件不存在或过大，无法读取 {path.name}")
    raw = run("/usr/bin/security", "cms", "-D", "-i", path.resolve(), check=False)
    if raw.returncode:
        raise _failure("PROFILE_INVALID", f"无法解码描述文件 {path.name}")
    try:
        p = plistlib.loads(raw.stdout)
        ent = p["Entitlements"]
        if "iOS" not in p["Platform"]:
            raise _failure("PROFILE_PLATFORM_MISMATCH", f"{path.name} 不是 iOS 描述文件。")
        prefix = p["ApplicationIdentifierPrefix"][0]
        team = p["TeamIdentifier"][0]
        if not all(isinstance(x, str) and x for x in (team, prefix, ent[APP_ID])):
            raise ValueError
        # Apple's security find-identity reports SHA-1 certificate fingerprints.
        fingerprints = frozenset(hashlib.sha1(c).hexdigest().upper() for c in p["DeveloperCertificates"])
        return Profile(
            path=path,
            name=str(p.get("Name") or path.name),
            team=team,
            prefix=prefix,
            start=p["CreationDate"].replace(tzinfo=UTC),
            end=p["ExpirationDate"].replace(tzinfo=UTC),
            permissions=ent,
            devices=frozenset(d.upper() for d in p.get("ProvisionedDevices", ())),
            fingerprints=fingerprints,
            enterprise=p.get("ProvisionsAllDevices") is True,
        )
    except (
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        AttributeError,
        plistlib.InvalidFileException,
        ExpatError,
    ) as exc:
        raise _failure("PROFILE_INVALID", f"{path.name} 的描述文件字段无效。") from exc


def load_profiles(paths: list[Path] | None = None) -> list[Profile]:
    if paths:
        return [read_profile(path.expanduser()) for path in paths]
    matches = []
    for folder in (
        "Developer/Xcode/UserData/Provisioning Profiles",
        "MobileDevice/Provisioning Profiles",
    ):
        for path in sorted((Path.home() / "Library" / folder).glob("*.mobileprovision")):
            try:
                matches.append(read_profile(path))
            except Error as exc:
                if exc.code not in ("PROFILE_INVALID", "PROFILE_PLATFORM_MISMATCH"):
                    raise
    return matches


def profiles() -> list[dict]:
    return [profile.summary() for profile in load_profiles()]


def unauthorized_capabilities(ent: dict, profile: Profile) -> list[str]:
    """Existing signatures may legitimately share groups covered by a wildcard."""
    return [
        key
        for key in PROFILE_CAPABILITIES
        if key in ent
        and (key not in profile.permissions or not allows(profile.permissions[key], ent[key]))
    ]


def _signing_groups(old: dict, app_id: str, profile: Profile) -> list[str]:
    # A new signature must never borrow another app's group through a team wildcard.
    groups = old.get(GROUPS, [])
    previous = old.get(APP_ID)
    granted = profile.permissions.get(GROUPS, [])
    if not isinstance(groups, list) or not isinstance(granted, list):
        raise _failure("ENTITLEMENT_MISMATCH", "钥匙串组字段无效。", key=GROUPS)
    result = []
    for group in groups:
        if not isinstance(group, str) or not group or "*" in group:
            raise _failure("ENTITLEMENT_MISMATCH", "请求的钥匙串组无效。", key=GROUPS)
        if group == previous or group == app_id:
            result.append(app_id)
        elif group in granted:
            result.append(group)
        else:
            raise _failure("ENTITLEMENT_MISMATCH", "共享钥匙串组需要描述文件明确授权。", key=GROUPS)
    return result or [app_id]


def entitlements(old: dict, bid: str, profile: Profile) -> dict:
    desired = dict(old)
    desired.pop("get-task-allow", None)
    app_id = f"{profile.prefix}.{bid}"
    desired[APP_ID] = app_id
    desired[TEAM] = profile.team
    desired[GROUPS] = _signing_groups(old, app_id, profile)
    for key, value in desired.items():
        if key not in profile.permissions or not allows(profile.permissions[key], value):
            raise _failure("ENTITLEMENT_MISMATCH", f"{bid} 的权限 {key} 未获描述文件授权。", key=key)
    return desired


@dataclass(frozen=True)
class Selection:
    profile: Profile
    entitlements: dict

    @property
    def rank(self) -> tuple:
        pattern = self.profile.pattern
        return "*" not in pattern, len(pattern), self.profile.end


@dataclass(frozen=True)
class Plan:
    fingerprint: str
    team: str
    by_id: dict[str, Selection]

    def summary(self, bid: str) -> dict:
        return {
            "app_id": bid,
            "team": self.team,
            "certificate": self.fingerprint,
            "signing_id": self.by_id[bid].entitlements[APP_ID],
            "components": [
                {
                    "app_id": component,
                    "profile": choice.profile.summary(),
                    "signing_id": choice.entitlements[APP_ID],
                }
                for component, choice in self.by_id.items()
            ],
        }


def select(
    targets: dict[str, dict],
    available: list[Profile],
    fingerprints: set[str],
    udid: str,
    team: str | None = None,
) -> Plan:
    """Choose one certificate/team covering every component, preferring exact profiles."""
    if not fingerprints:
        raise _failure("CERTIFICATE_MISSING", "钥匙串没有可用的 Apple Development 证书及私钥。")
    now = datetime.now(UTC)
    rejected: Counter[str] = Counter()
    candidates: dict[tuple[str, str], list[Profile]] = {}
    for profile in available:
        reason = profile.rejection(now, udid, team)
        if reason:
            rejected[reason] += 1
            continue
        matching = profile.fingerprints & fingerprints
        if not matching:
            rejected["PROFILE_CERTIFICATE_MISMATCH"] += 1
        for identity in matching:
            candidates.setdefault((profile.team, identity), []).append(profile)
    if not candidates:
        code = next(iter(rejected)) if len(rejected) == 1 else "PROFILE_MISSING"
        raise _failure(
            code,
            "没有同时匹配设备、有效开发证书和团队的 iOS 描述文件。请检查 Xcode 配置。",
            rejections=dict(rejected),
        )

    choices = []
    missing = set()
    conflicts = set()
    for (current_team, identity), eligible in sorted(candidates.items()):
        selected = {}
        for bid, old in targets.items():
            matches = []
            for profile in eligible:
                if not allows(profile.pattern, f"{profile.prefix}.{bid}"):
                    continue
                try:
                    matches.append(Selection(profile, entitlements(old, bid, profile)))
                except Error as exc:
                    conflicts.add((bid, exc.details["key"]))
            if matches:
                selected[bid] = max(matches, key=lambda item: item.rank)
            else:
                missing.add(bid)
        if len(selected) == len(targets):
            choices.append(Plan(identity, current_team, selected))
    if not choices:
        if conflicts:
            details = [{"app_id": bid, "key": key} for bid, key in sorted(conflicts)]
            raise _failure(
                "ENTITLEMENT_MISMATCH",
                "描述文件无法授权所需权限，未移除组件或权限。",
                conflicts=details,
                missing=sorted(missing),
            )
        raise _failure(
            "PROFILE_MISSING", "无法为主应用与各扩展匹配同一团队和证书。", missing=sorted(missing)
        )
    teams = sorted({item.team for item in choices})
    if len(teams) > 1:
        raise _failure(
            "TEAM_AMBIGUOUS", "存在多个可用的签名团队，请使用 --team 指定。", candidates=teams
        )
    return max(
        choices,
        key=lambda item: (
            sum(x.rank[0] for x in item.by_id.values()),
            min(x.rank[2] for x in item.by_id.values()),
        ),
    )
