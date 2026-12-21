"""Read IPA payloads in a private workspace and package only the signed app."""

from __future__ import annotations

import shutil
import stat
import unicodedata
import zipfile
import zlib
from pathlib import Path

from mobdeck.core import Error

MAX_ENTRIES = 100_000
MAX_EXPANDED = 12 * 1024**3
MAX_DEPTH = 96


def _invalid(message: str, code: str = "IPA_INVALID") -> Error:
    return Error(code, message, stage="inspect", exit_code=5)


def _payload(archive: zipfile.ZipFile, root: Path) -> list[zipfile.ZipInfo]:
    """Check the whole directory before extracting anything, including ignored metadata."""
    entries = archive.infolist()
    if len(entries) > MAX_ENTRIES or sum(m.file_size for m in entries) > MAX_EXPANDED:
        raise _invalid("IPA 条目数量或解压大小超过限制。", "IPA_TOO_LARGE")

    seen = set()
    selected = []
    for entry in entries:
        name = entry.filename
        parts = name.removesuffix("/").split("/")
        kind = stat.S_IFMT(entry.external_attr >> 16)
        if (
            entry.orig_filename != name
            or "\\" in name
            or ":" in parts[0]
            or len(parts) > MAX_DEPTH
            or any(part in ("", ".", "..") for part in parts)
            or kind not in (0, stat.S_IFREG, stat.S_IFDIR)
            or (kind == stat.S_IFDIR and not entry.is_dir())
            or (entry.is_dir() and entry.file_size)
            or entry.flag_bits & 1
        ):
            raise _invalid(f"IPA 含不安全或不支持的条目 {name!r}。", "IPA_UNSAFE")

        # Default macOS volumes can alias names by case and Unicode normalization.
        key = unicodedata.normalize("NFD", name.removesuffix("/")).casefold()
        if key in seen:
            raise _invalid(f"IPA 含重复路径 {name!r}。", "IPA_UNSAFE")
        seen.add(key)
        if parts[0] == "Payload":
            selected.append(entry)
    if sum(m.file_size for m in selected) * 2 + 64 * 1024**2 > shutil.disk_usage(root).free:
        raise _invalid("临时目录空间不足，需容纳解压文件和签名包。", "IPA_TOO_LARGE")
    return selected


def unpack(path: Path, root: Path) -> Path:
    """Extract into a newly created, empty directory owned by the caller."""
    try:
        if root.is_symlink() or any(root.iterdir()):
            raise _invalid("解压目录必须是空的独立目录。", "IPA_UNSAFE")
        with zipfile.ZipFile(path) as archive:
            for entry in _payload(archive, root):
                dest = root / entry.filename
                if entry.is_dir():
                    dest.mkdir(parents=True, exist_ok=True)
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(entry) as src, dest.open("xb") as dst:
                    shutil.copyfileobj(src, dst)
                    if dst.tell() != entry.file_size:
                        raise _invalid(f"IPA 文件大小不符 {entry.filename!r}。")
                dest.chmod(0o755 if entry.external_attr >> 16 & 0o111 else 0o644)
        apps = list((root / "Payload").glob("*.app"))
        if len(apps) != 1 or not apps[0].is_dir():
            raise _invalid("IPA 的 Payload 下应恰好包含一个主 .app 目录。")
        return apps[0]
    except (OSError, zipfile.BadZipFile, zlib.error, ValueError, RuntimeError, EOFError) as exc:
        raise _invalid(f"无法解压 IPA。{exc}") from exc


def pack(app: Path, output: Path) -> None:
    """Build a fresh archive without replacing any existing output."""
    try:
        if app.parent.name != "Payload" or app.suffix != ".app" or not app.is_dir():
            raise ValueError("主应用路径应为 Payload/*.app")
        if app.is_symlink() or output.resolve().is_relative_to(app.resolve()):
            raise ValueError("主应用不能是符号链接，输出文件须位于应用目录之外")
        with output.open("xb") as stream:
            try:
                with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED, compresslevel=5) as archive:
                    for item in sorted(app.rglob("*")):
                        if item.is_symlink() or not (item.is_dir() or item.is_file()):
                            raise ValueError(f"不支持打包特殊文件 {item.name!r}")
                        archive.write(item, item.relative_to(app.parent.parent))
            except BaseException:
                output.unlink(missing_ok=True)
                raise
    except FileExistsError as exc:
        raise Error("OUTPUT_EXISTS", "签名输出已存在。", stage="sign", exit_code=5) from exc
    except (OSError, ValueError, RuntimeError, zipfile.LargeZipFile) as exc:
        raise Error("IPA_PACK_FAILED", f"无法打包 IPA。{exc}", stage="sign", exit_code=5) from exc
