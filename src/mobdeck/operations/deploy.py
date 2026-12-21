"""Package selection, immutable staging, explicit signing and installation evidence."""

from __future__ import annotations

import shutil
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from mobdeck.core import AppInstaller, Device, Driver, Error, Package
from mobdeck.packages import apk, hap, ipa
from mobdeck.runtime import check_output, device_lock, publish

from .devices import confirm_target, invalid, resolve
from .targets import Outcome, execute

FORMATS = {"ipa": ipa, "apk": apk, "hap": hap}


def package_path(file: Path, expected=None):
    path = file.expanduser().absolute()
    fmt = path.suffix[1:].lower()
    if not path.is_file():
        raise invalid(f"文件不存在 {path}", "INPUT_MISSING")
    if fmt not in FORMATS or (expected and expected != fmt):
        raise invalid("请选择对应的 .ipa、.apk 或 .hap 文件。", "PACKAGE_UNSUPPORTED")
    return path, fmt


def destination(file: Path, fmt: str, output: Path | None):
    output = output or file.with_suffix(f".signed.{fmt}")
    if output.suffix.lower() != "." + fmt:
        raise invalid(f"输出文件后缀必须为 .{fmt}")
    return check_output(output)


def save_package(package: Package, output: Path):
    dest = publish(package.path, output)
    return {"path": str(dest), "bytes": dest.stat().st_size, "media_type": "application/octet-stream"}


def sign(file: Path, fmt: str, output: Path | None, **options):
    dest = destination(file, fmt, output)
    with TemporaryDirectory(prefix="mobdeck-sign-") as temp:
        signed = Path(temp) / f"signed.{fmt}"
        if fmt == "ipa":
            package = ipa.resign(file, output=signed, **options)
        else:
            package = FORMATS[fmt].sign(file, output=signed, **options)
        artifact = save_package(package, dest)
        return {**package.as_dict(), "path": artifact["path"]}, artifact


@contextmanager
def stage(file: Path):
    """Select a parser by suffix; only trust metadata from the exact bytes being installed."""
    src, fmt = package_path(file)
    with TemporaryDirectory(prefix="mobdeck-install-") as temp:
        local = Path(temp) / f"input.{fmt}"
        shutil.copyfile(src, local)
        yield FORMATS[fmt].inspect(local)


def _identity(package: Package, installed: dict | None):
    if not installed or package.format != "ipa":
        return
    if not package.signing_id or package.signing_id != installed.get("signing_id"):
        raise Error(
            "SIGNING_ID_CONFLICT",
            "已有应用的签名标识不同或无法确认，未覆盖或卸载。",
            exit_code=5,
            stage="preflight",
        )


def _install_verified(driver: AppInstaller, device: Device, package: Package) -> dict:
    if not package.build:
        raise Error("BUILD_MISSING", "缺少核验所需的构建号，未安装。", exit_code=5, stage="preflight")
    timed_out = False
    try:
        driver.install(device, package)
    except Error as exc:
        if exc.code != "TOOL_TIMEOUT":
            raise
        timed_out = True
    try:
        after = driver.app(device, package.app_id)
    except (OSError, Error) as exc:
        raise Error(
            "INSTALL_UNVERIFIED",
            f"安装后读取设备状态失败，{exc}。请先回查，不要重复安装。",
            exit_code=7,
            stage="verify",
            timed_out=timed_out,
        ) from exc
    if (
        timed_out
        or not after
        or after.get("app_id") != package.app_id
        or (package.format == "ipa" and package.version and after.get("version") != package.version)
        or (str(after.get("build")) != package.build)
        or (package.format == "ipa" and after.get("signing_id") != package.signing_id)
    ):
        message = "安装超时，无法确认本次是否生效。" if timed_out else "未能核实目标应用的版本或签名。"
        raise Error(
            "INSTALL_UNVERIFIED",
            message + "请先回查，不要重复安装。",
            exit_code=7,
            stage="verify",
            observed=after,
            timed_out=timed_out,
        )
    return after


def _deploy_one(
    driver: Driver,
    device: Device,
    original: Package,
    *,
    resign=False,
    team=None,
    profiles=None,
    output=None,
    artifacts: list[dict],
):
    if original.platform != device.platform or driver.platform != device.platform:
        raise invalid("目标平台与安装包不一致。", "PACKAGE_PLATFORM_MISMATCH")
    if resign and original.format != "ipa":
        raise invalid("--resign 仅用于 IPA。")
    with device_lock(device.id), TemporaryDirectory(prefix="mobdeck-deploy-") as temp:
        package = original
        if resign:
            package = ipa.resign(
                original.path, device.native_id, Path(temp) / "signed.ipa", team, profiles
            )
            if output:
                artifacts.append(save_package(package, output))
        elif package.format == "ipa":
            ipa.check_install(package, device.native_id)
        confirm_target(driver, device)
        prior = driver.app(device, package.app_id)
        _identity(package, prior)
        after = _install_verified(driver, device, package)
        return {
            "application": after,
            "replaced": prior is not None,
            "resigned": resign,
            "verified": True,
        }


def install(
    result: Outcome,
    file: Path,
    *,
    platform=None,
    refs=None,
    resign=False,
    output=None,
    team=None,
    profiles=None,
):
    """Select targets from the inspected file, then run the same install path with or without signing."""
    path, fmt = package_path(file)
    if resign and fmt != "ipa":
        raise invalid("--resign 仅适用于 IPA。")
    if not resign and (output or team or profiles):
        raise invalid("直装不使用签名或输出选项。重签 IPA 请添加 --resign。")
    if output:
        output = destination(path, fmt, output)
    with stage(path) as package:
        if resign:
            ipa.require_identity()
        selected = resolve(platform, refs, package.platform, operation="install")

        def perform(driver, device):
            return _deploy_one(
                driver,
                device,
                package,
                resign=resign,
                team=team,
                profiles=profiles,
                output=output,
                artifacts=result.artifacts,
            )

        execute(result, selected, perform)
