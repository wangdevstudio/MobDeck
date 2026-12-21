"""HarmonyOS single-HAP metadata and local signing with DevEco's sign tool."""

import json
import re
import tempfile
from pathlib import Path

from mobdeck.core import Error, Package
from mobdeck.runtime import find_tool, run

from ._archive import invalid, manifest, signing_inputs, verify_metadata


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise invalid("HAP 清单中包含重复键。")
    return result


def inspect(path: Path) -> Package:
    config, raw = manifest(path, "hap")
    try:
        data = json.loads(raw, object_pairs_hook=_unique)
        app, module = data["app"], data["module"]
        bundle = app["bundleName"]
        if config == "module.json":
            name = module["name"]
            kind = module.get("type", "")
            code, version = app["versionCode"], app["versionName"]
            minimum = app.get("minAPIVersion")
        else:  # Older FA apps store these values in nested dictionaries.
            distribution = module["distro"]
            name = distribution["moduleName"]
            kind = distribution.get("moduleType", "")
            code, version = app["version"]["code"], app["version"]["name"]
            minimum = app.get("apiVersion", {}).get("compatible")
        if (
            not re.fullmatch(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+", bundle)
            or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", name)
            or not isinstance(kind, str)
            or type(code) is not int
            or code < 0
            or not isinstance(version, str)
            or (minimum is not None and (type(minimum) is not int or minimum <= 0))
        ):
            raise ValueError
    except (KeyError, ValueError, TypeError, AttributeError, RecursionError) as exc:
        raise invalid(f"无法解析 HAP 中的 {config} 应用、版本或模块信息。") from exc
    if kind and kind not in ("entry", "feature"):
        raise Error("PACKAGE_UNSUPPORTED", "仅支持 entry 或 feature HAP。", stage="inspect", exit_code=5)
    return Package(
        path,
        "hap",
        bundle,
        version=version,
        build=str(code),
        extra={"module": name, "module_type": kind, "min_api": minimum},
    )


def _argfile(*args: str | Path) -> bytes:
    # Java 9+ expands an @argument file. Double quoting each value prevents
    # option splitting; the whole file goes through a pipe, never onto disk.
    lines = []
    for arg in map(str, args):
        if "\n" in arg or "\r" in arg:
            raise Error("SIGNING_INPUT_INVALID", "签名参数不支持换行。", stage="sign", exit_code=5)
        lines.append('"' + arg.replace("\\", "\\\\").replace('"', '\\"') + '"')
    return ("\n".join(lines) + "\n").encode()


def sign(
    path: Path,
    output: Path,
    *,
    keystore: Path,
    alias: str,
    profile: Path | None = None,
    cert: Path | None = None,
) -> Package:
    original = inspect(path)
    if not (profile and profile.is_file() and cert and cert.is_file()):
        raise Error(
            "SIGNING_INPUT_INVALID",
            "HAP 签名需要已签名的 .p7b 描述文件与应用证书。",
            stage="sign",
            exit_code=5,
        )
    minimum = original.extra["min_api"]
    if minimum is None:
        raise Error("SIGNING_INPUT_INVALID", "清单中缺少最低兼容 API 版本。", stage="sign", exit_code=5)
    store, key = signing_inputs(keystore, alias, output, ".hap")
    jar = find_tool("hap-sign-tool.jar")
    if not jar:
        raise Error(
            "TOOL_MISSING",
            "未找到 hap-sign-tool.jar，请检查 DevEco SDK 路径。",
            stage="dependencies",
            exit_code=3,
            tool="hap-sign-tool.jar",
        )
    options = _argfile(
        "-jar",
        jar,
        "sign-app",
        "-mode",
        "localSign",
        "-inFile",
        path.resolve(),
        "-outFile",
        output.absolute(),
        "-keyAlias",
        alias,
        "-keystoreFile",
        keystore.resolve(),
        "-profileFile",
        profile.resolve(),
        "-appCertFile",
        cert.resolve(),
        "-signAlg",
        "SHA256withECDSA",
        "-compatibleVersion",
        str(minimum),
        "-keystorePwd",
        store,
        "-keyPwd",
        key,
    )
    result = run("java", "@/dev/stdin", input=options, check=False)
    if result.returncode or not output.is_file():
        raise Error(
            "SIGNING_FAILED",
            "HAP 签名失败，请检查 Java、ECDSA 密钥、证书与描述文件。",
            stage="sign",
            exit_code=5,
        )
    with tempfile.TemporaryDirectory(prefix="mobdeck-verify-") as tmp:
        chain = Path(tmp) / "chain.cer"
        embedded = Path(tmp) / "profile.p7b"
        result = run(
            "java",
            "-jar",
            jar,
            "verify-app",
            "-inFile",
            output.absolute(),
            "-outCertChain",
            chain,
            "-outProfile",
            embedded,
            check=False,
        )
        if (
            result.returncode
            or not chain.is_file()
            or not embedded.is_file()
            or not chain.stat().st_size
            or not embedded.stat().st_size
        ):
            raise Error(
                "SIGNATURE_INVALID", "hap-sign-tool 未能验证输出包。", stage="verify", exit_code=5
            )
    return verify_metadata(original, inspect(output))
