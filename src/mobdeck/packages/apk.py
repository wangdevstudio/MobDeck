"""Single APKs. Read the binary manifest without requiring an Android SDK."""

import re
import struct
from pathlib import Path

from mobdeck.core import Error, Package
from mobdeck.runtime import run

from ._archive import invalid, manifest, signing_inputs, verify_metadata


# Android's ResStringPool_header and ResXMLTree_attrExt are defined in
# frameworks/base/libs/androidfw/include/androidfw/ResourceTypes.h.
def _strings(chunk: memoryview, header: int):
    count, _, flags, start, _ = struct.unpack_from("<5I", chunk, 8)
    if header < 28 or not header + 4 * count <= start <= len(chunk):
        raise ValueError
    utf8 = bool(flags & 0x100)
    unit = 1 if utf8 else 2

    def length(at):
        value = int.from_bytes(chunk[at : at + unit], "little")
        high = 1 << (unit * 8 - 1)
        if value & high:
            extra = int.from_bytes(chunk[at + unit : at + 2 * unit], "little")
            return ((value ^ high) << (unit * 8)) | extra, at + 2 * unit
        return value, at + unit

    def get(index):
        if index >= count:
            raise ValueError
        at = start + struct.unpack_from("<I", chunk, header + index * 4)[0]
        size, at = length(at)
        if utf8:
            # UTF-8 strings store both the UTF-16 length and the encoded byte count.
            size, at = length(at)
        end = at + unit * size
        if end + unit > len(chunk) or size > 65535 or any(chunk[end : end + unit]):
            raise ValueError
        return bytes(chunk[at:end]).decode("utf-8" if utf8 else "utf-16-le")

    return get


def _root_attributes(data: bytes) -> dict[str, str]:
    doc = memoryview(data)
    kind, pos, size = struct.unpack_from("<HHI", doc)
    if kind != 3 or pos != 8 or size != len(doc):
        raise ValueError
    string = None
    while pos < size:
        tag, header, total = struct.unpack_from("<HHI", doc, pos)
        if not 8 <= header <= total <= size - pos:
            raise ValueError
        chunk = doc[pos : pos + total]
        pos += total
        if tag == 1:
            string = _strings(chunk, header)
        if tag != 0x0102:  # RES_XML_START_ELEMENT_TYPE
            continue
        _, name, first, stride, count = struct.unpack_from("<IIHHH", chunk, header)
        if not string or string(name) != "manifest" or first < 20 or stride < 20 or count > 512:
            raise ValueError
        attrs = {}
        for index in range(count):
            offset = header + first + stride * index
            ns, attr, _, _, _, value_type, value = struct.unpack_from("<IIIHBBI", chunk, offset)
            key = string(attr)
            if key not in {
                "package",
                "versionName",
                "versionCode",
                "versionCodeMajor",
                "split",
                "isSplitRequired",
                "requiredSplitTypes",
            }:
                continue
            if key in attrs:
                raise ValueError
            if ns != 0xFFFFFFFF and string(ns) != "http://schemas.android.com/apk/res/android":
                continue
            if value_type == 3:
                attrs[key] = string(value)
            elif 0x10 <= value_type <= 0x12:
                attrs[key] = str(value)
            elif key != "versionName":  # A resource reference cannot be used as a literal version.
                raise ValueError
        return attrs
    raise ValueError


def inspect(path: Path) -> Package:
    _, data = manifest(path, "apk")
    try:
        attrs = _root_attributes(data)
        app_id = attrs["package"]
        code = int(attrs.get("versionCode", "0"))
        major = int(attrs.get("versionCodeMajor", "0"))
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+", app_id):
            raise ValueError
        if not 0 <= code <= 0xFFFFFFFF or not 0 <= major <= 0x7FFFFFFF:
            raise ValueError
    except (ValueError, KeyError, struct.error, IndexError) as exc:
        raise invalid("无法解析 APK 中的二进制 AndroidManifest.xml。") from exc
    if (
        attrs.get("split")
        or attrs.get("requiredSplitTypes")
        or attrs.get("isSplitRequired", "0") not in ("0", "false")
    ):
        raise Error(
            "PACKAGE_UNSUPPORTED", "请使用独立 APK，暂不支持分包安装。", stage="inspect", exit_code=5
        )
    return Package(
        path, "apk", app_id, version=attrs.get("versionName", ""), build=str((major << 32) | code)
    )


def sign(
    path: Path,
    output: Path,
    *,
    keystore: Path,
    alias: str,
    profile: Path | None = None,
    cert: Path | None = None,
) -> Package:
    if profile or cert:
        raise Error("SIGNING_INPUT_INVALID", "APK 签名只接受密钥库和别名。", stage="sign", exit_code=5)
    original = inspect(path)
    store, key = signing_inputs(keystore, alias, output, ".apk")
    # Do not forward signing tools' output. Errors may contain sensitive metadata.
    result = run(
        "apksigner",
        "sign",
        "--ks",
        keystore.resolve(),
        "--ks-key-alias",
        alias,
        "--ks-pass",
        "env:MOBDECK_STORE_PASS",
        "--key-pass",
        "env:MOBDECK_KEY_PASS",
        "--out",
        output.absolute(),
        path.resolve(),
        env={"MOBDECK_STORE_PASS": store, "MOBDECK_KEY_PASS": key},
        check=False,
    )
    if result.returncode or not output.is_file():
        raise Error(
            "SIGNING_FAILED", "apksigner 签名失败，请检查密钥库、别名和密码。", stage="sign", exit_code=5
        )
    if run("apksigner", "verify", output.absolute(), check=False).returncode:
        raise Error("SIGNATURE_INVALID", "apksigner 未能验证输出包。", stage="verify", exit_code=5)
    return verify_metadata(original, inspect(output))
