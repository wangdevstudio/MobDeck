"""Route parsed requests. No platform-specific command construction here."""

from __future__ import annotations

import re

from mobdeck.core import Device, Driver
from mobdeck.operations import apps, deploy, devices
from mobdeck.operations.media import capture
from mobdeck.operations.targets import Outcome, execute
from mobdeck.packages import ipa


def _package(a, result):
    path, fmt = deploy.package_path(a.file, a.command)
    if a.sub == "inspect":
        result.data = deploy.FORMATS[fmt].inspect(path).as_dict()
        return
    if fmt == "ipa":
        if a.refs:
            devices.scope("ios", a.refs[0])
            result.target = a.refs[0]
        else:
            ipa.require_identity()
            result.target = devices.resolve("ios", operation=a.sub)[0].id
        options = {"udid": result.target.partition(":")[2], "team": a.team, "profiles": a.profiles}
        if a.sub == "plan":
            result.data = ipa.plan(path, **options)
            return
    else:
        options = {"keystore": a.keystore.expanduser(), "alias": a.alias}
        if fmt == "hap":
            options.update(profile=a.profile.expanduser(), cert=a.cert.expanduser())
    result.data, artifact = deploy.sign(path, fmt, a.output, **options)
    result.artifacts.append(artifact)


def _one(a, driver: Driver, d: Device, result: Outcome):
    cmd = a.command
    if cmd == "info":
        return {**d.as_dict(), **driver.info(d), "capabilities": driver.capabilities()}
    if cmd == "apps":
        return apps.query(driver, d, a.app)
    if cmd == "logs":
        return {"logs": driver.logs(d, a.app, a.lines)}
    if cmd in ("screenshot", "record"):
        artifact = capture(driver, d, a.output, getattr(a, "duration", None))
        result.artifacts.append({**artifact, "target": d.id})
        return {k: v for k, v in artifact.items() if k in ("width", "height")}
    if cmd == "ios":
        info = driver.info(d)
        return {"pairing": info.get("extra", {}).get("pairing", "unknown"), "transport": d.transport}
    if cmd == "android":
        return driver.activity(d) if a.sub == "activity" else driver.permissions(d, a.app_id)
    if cmd == "harmony":
        return apps.manage(driver, d, "ability", a.app_id, component=a.ability, module=a.module)
    return apps.manage(
        driver,
        d,
        cmd,
        a.app_id,
        confirmed=getattr(a, "yes", False),
        component=getattr(a, "component", None),
    )


def dispatch(a, result: Outcome):
    cmd = a.command
    platform = getattr(a, "platform", None)
    if cmd == "doctor":
        result.data, result.warnings = devices.doctor(platform)
    elif cmd == "devices":
        rows, coverage, result.warnings = devices.inventory(platform)
        result.data = {"devices": [d.as_dict() for d in rows], "coverage": coverage}
    elif cmd in deploy.FORMATS:
        _package(a, result)
    elif cmd == "ui":
        from mobdeck.operations.ui import interact

        from .xctest import steps

        result.data = interact(
            result,
            a.verb,
            steps(a),
            refs=a.refs,
            app=getattr(a, "app", None),
            output=getattr(a, "output", None),
            team=getattr(a, "team", None),
            runner_id=getattr(a, "runner_id", None),
            updates=getattr(a, "allow_provisioning_updates", False),
        )
    elif cmd == "ios" and a.sub in ("certificates", "profiles"):
        certificates = a.sub == "certificates"
        result.data = {a.sub: ipa.certificates() if certificates else ipa.profiles()}
        if not result.data[a.sub]:
            result.data["guidance"] = ipa.CERTIFICATE_HELP if certificates else ipa.PROFILE_HELP
    elif cmd == "install":
        deploy.install(
            result,
            a.file,
            platform=platform,
            refs=a.refs,
            resign=a.resign,
            output=a.output,
            team=a.team,
            profiles=a.profiles,
        )
    else:
        app = getattr(a, "app_id", None) or getattr(a, "app", None)
        if app is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", app):
            raise devices.invalid("应用标识格式无效。")
        operation = a.sub if cmd in devices.PLATFORMS else cmd
        selected = devices.resolve(
            cmd if cmd in devices.PLATFORMS else platform,
            a.refs,
            allow_partial=cmd in ("info", "apps"),
            operation="app_logs" if cmd == "logs" and app else operation,
        )
        execute(result, selected, lambda driver, d: _one(a, driver, d, result))
