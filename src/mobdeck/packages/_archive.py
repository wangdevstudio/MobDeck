"""Common metadata and local signing checks for APK and HAP packages."""

import os
import re
import stat
import zipfile
import zlib
from pathlib import Path

from mobdeck.core import Error, Package

_MAX_METADATA = 8 * 1024 * 1024


def invalid(message: str) -> Error:
    return Error("PACKAGE_INVALID", message, stage="inspect", exit_code=5)


def manifest(path: Path, kind: str) -> tuple[str, bytes]:
    """Read one unambiguous root manifest without extracting the package."""
    if path.suffix.lower() != f".{kind}":
        raise invalid(f"需要 .{kind} 文件。")
    names = set()
    try:
        with zipfile.ZipFile(path) as archive:
            for entry in archive.infolist():
                name = entry.filename
                if (
                    name in names
                    or name.startswith("/")
                    or "\\" in name
                    or ".." in name.split("/")
                    or stat.S_ISLNK(entry.external_attr >> 16)
                    or entry.flag_bits & 1
                ):
                    raise invalid("安装包内包含重复、加密或不安全的条目。")
                names.add(name)
            configs = names & {"AndroidManifest.xml", "module.json", "config.json"}
            if len(configs) != 1 or any(
                re.fullmatch(r"Payload/[^/]+\.app/Info.plist", n) for n in names
            ):
                raise invalid(f"需要单一 {kind.upper()} 安装包，未找到唯一的根清单。")
            config = configs.pop()
            if (kind == "apk") != (config == "AndroidManifest.xml"):
                raise invalid(f"安装包内容与 .{kind} 扩展名不符。")
            if archive.getinfo(config).file_size > _MAX_METADATA:
                raise invalid("安装包清单过大。")
            return config, archive.read(config)
    except (OSError, zipfile.BadZipFile, EOFError, zlib.error, NotImplementedError, UnicodeError) as exc:
        raise invalid(f"无法读取 {kind.upper()} 安装包，请检查文件格式和完整性。") from exc


def signing_inputs(keystore: Path, alias: str, output: Path, suffix: str) -> tuple[str, str]:
    if not keystore.is_file() or not alias.strip() or alias.startswith("-"):
        raise Error(
            "SIGNING_INPUT_INVALID", "请指定有效的密钥库文件和密钥别名。", stage="sign", exit_code=5
        )
    if output.suffix.lower() != suffix or output.exists() or output.is_symlink():
        raise Error("OUTPUT_INVALID", f"需要尚不存在的 {suffix} 输出文件。", stage="sign", exit_code=5)
    store = os.getenv("MOBDECK_STORE_PASS")
    if not store:
        raise Error(
            "SIGNING_PASSWORD_MISSING", "请在本机设置 MOBDECK_STORE_PASS。", stage="sign", exit_code=5
        )
    return store, os.environ.get("MOBDECK_KEY_PASS") or store


def verify_metadata(original: Package, signed: Package) -> Package:
    if (original.app_id, original.version, original.build) != (
        signed.app_id,
        signed.version,
        signed.build,
    ):
        raise Error(
            "SIGNATURE_INVALID", "签名输出的应用标识或版本发生变化。", stage="verify", exit_code=5
        )
    return signed
