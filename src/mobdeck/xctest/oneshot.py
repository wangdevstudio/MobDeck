"""Recover a single network XCTest run from its private result bundle."""

import base64
import json
import math
import re
from pathlib import Path

from mobdeck.core import Error
from mobdeck.runtime import run

_MIB = 1024**2
_MAX_REPLY = 64 * _MIB
# Xcode can insert a timestamp or UUID before the final filename extension.
_NAME = re.compile(r"mobdeck-(result|[0-9]+)(?=$|[._ -])")


def _read(folder: Path, name: str, limit: int) -> bytes:
    if not name or Path(name).name != name or "\\" in name:
        raise ValueError
    path = folder / name
    if path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= limit:
        raise ValueError
    return path.read_bytes()


def _number(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError
    return value


def _attachments(folder: Path) -> dict[str, str]:
    manifest = json.loads(_read(folder, "manifest.json", 2 * _MIB))
    if not isinstance(manifest, list):
        raise ValueError
    names = {}
    for test in manifest:
        for item in test["attachments"]:
            filename = item["exportedFileName"]
            match = _NAME.match(item.get("suggestedHumanReadableName") or filename)
            if match:
                key = match[1]
                if key in names:
                    raise ValueError
                names[key] = filename
    return names


def read_report(bundle: Path, work: Path) -> dict:
    """Normalize JSON and indexed image attachments to the USB response shape."""
    folder = work / "attachments"
    try:
        if folder.exists() or folder.is_symlink() or bundle.is_symlink() or not bundle.is_dir():
            raise ValueError
        run(
            "xcrun",
            "xcresulttool",
            "export",
            "attachments",
            "--path",
            bundle,
            "--output-path",
            folder,
            timeout=60,
        )
        if folder.is_symlink():
            raise ValueError
        names = _attachments(folder)
        raw = _read(folder, names.pop("result"), 16 * _MIB)
        report = json.loads(raw, parse_float=_number, parse_constant=_number)
        if not isinstance(report["results"], list) or "error" not in report:
            raise ValueError
        remaining = _MAX_REPLY - len(raw)
        for index, step in enumerate(report["results"]):
            if "pngBase64" in step:
                raise ValueError
            if step["action"] == "screenshot":
                png = _read(folder, names.pop(str(index)), min(32 * _MIB, remaining // 4 * 3))
                step["pngBase64"] = base64.b64encode(png).decode("ascii")
                remaining -= len(step["pngBase64"])
        if names:
            raise ValueError
        return report
    except (Error, OSError, ValueError, KeyError, TypeError, RecursionError):
        raise Error(
            "XCTEST_UNVERIFIED",
            "无法核实 XCTest 结果附件，请先检查设备状态，避免重复操作。",
            stage="verify",
            exit_code=7,
        ) from None
