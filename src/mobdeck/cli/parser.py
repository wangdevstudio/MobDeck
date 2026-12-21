from __future__ import annotations

import argparse
import math
from pathlib import Path

from mobdeck import __version__
from mobdeck.core import PLATFORMS
from mobdeck.operations.devices import invalid

from .xctest import add_commands


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)

    def error(self, message):
        raise invalid(message)


class SinglePlatform(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest, None) is not None:
            raise invalid("一次操作只能指定一个平台。")
        setattr(namespace, self.dest, values)


def common(p, *, platforms=(), target=False, output=False, batch=False):
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="单个 JSON 结果")
    p.add_argument(
        "--verbose", action="store_true", default=argparse.SUPPRESS, help="在 stderr 显示诊断信息"
    )
    p.add_argument("--timeout", type=float, default=argparse.SUPPRESS, help="单次工具调用超时秒数")
    if platforms:
        p.add_argument("-p", "--platform", choices=platforms, action=SinglePlatform, help="筛选目标平台")
    if target:
        p.add_argument(
            "-d",
            "--device",
            dest="refs",
            metavar="PLATFORM:ID",
            action="append",
            help="指定设备" + ("，可重复指定进行批处理" if batch else ""),
        )
    if output:
        p.add_argument("-o", "--output", type=Path, help="保存到新文件，不覆盖已有文件")


def signing(p):
    p.add_argument("--team", help="限定开发团队 ID")
    p.add_argument("--profile", type=Path, action="append", dest="profiles", help="指定描述文件，可重复")


def parser():
    root = Parser(prog="mobdeck", description="MobDeck · iOS、Android 和 HarmonyOS NEXT 真机工具")
    root.add_argument("--version", action="version", version="%(prog)s " + __version__)
    common(root)
    actions = root.add_subparsers(dest="command", required=True, metavar="命令")
    ui = actions.add_parser(
        "ui", help="操作 iOS 真机（XCTest）", description="通过 XCTest 操作 iOS 真机"
    )
    common(ui)
    add_commands(ui, common)
    for cmd, description in {
        "doctor": "检查环境与工具能力",
        "devices": "列出真机和连接状态",
        "info": "读取目标详情",
        "apps": "应用列表或查询指定应用",
        "install": "安装 IPA、APK、HAP，可显式重签 IPA",
        "screenshot": "截取当前画面",
        "record": "定时录屏（1–180 秒）",
        "logs": "读取一段设备日志",
        "launch": "启动应用",
        "stop": "停止应用",
        "uninstall": "卸载应用（可能删除数据）",
    }.items():
        p = actions.add_parser(cmd, help=description, description=description)
        common(
            p,
            platforms=PLATFORMS,
            target=cmd not in ("doctor", "devices"),
            output=cmd in ("install", "screenshot", "record"),
            batch=cmd in ("install", "screenshot"),
        )
        if cmd == "install":
            p.add_argument("file", type=Path)
            p.add_argument(
                "--resign", action="store_true", help="先用本机开发证书重签 IPA，-o 可保存副本"
            )
            signing(p)
        if cmd == "record":
            p.add_argument("--duration", type=int, default=10, help="秒，默认 10")
        if cmd in ("apps", "logs"):
            p.add_argument("--app", metavar="APP_ID", help="指定完整应用标识")
        if cmd == "logs":
            p.add_argument("--lines", type=int, default=100, help="最多返回的行数（1–5000）")
        if cmd in ("launch", "stop", "uninstall"):
            p.add_argument("app_id")
        if cmd == "launch":
            p.add_argument("--component", help="Android Activity 或鸿蒙 Ability")
        if cmd == "uninstall":
            p.add_argument("--yes", action="store_true", help="确认卸载并接受可能的数据删除")
    for group, desc, commands in [
        (
            "ipa",
            "IPA 检查和 iOS 开发重签",
            {
                "inspect": "检查包和签名问题",
                "plan": "只读匹配开发证书和描述文件",
                "resign": "重签为新 IPA",
            },
        ),
        ("apk", "Android 单 APK", {"inspect": "解析清单", "sign": "使用本机 apksigner 签名"}),
        ("hap", "鸿蒙单 HAP", {"inspect": "解析清单", "sign": "使用本机 hap-sign-tool 签名"}),
        (
            "ios",
            "iOS 签名环境",
            {
                "certificates": "列出有效开发身份",
                "profiles": "列出本机描述文件",
                "pairing": "查询配对状态",
            },
        ),
        (
            "android",
            "Android 专属查询",
            {"activity": "查看当前前台 Activity", "permissions": "读取应用权限"},
        ),
        ("harmony", "鸿蒙专属操作", {"ability": "启动指定模块的 Ability"}),
    ]:
        parent = actions.add_parser(group, help=desc)
        common(parent)
        subs = parent.add_subparsers(dest="sub", required=True)
        for cmd, help_text in commands.items():
            p = subs.add_parser(cmd, help=help_text, description=help_text)
            if cmd == "ability":
                p = p.add_subparsers(dest="verb", required=True).add_parser("start")
                p.add_argument("app_id")
                p.add_argument("ability")
                p.add_argument("--module")
            common(
                p,
                target=cmd in ("plan", "resign", "ability", "pairing", "activity", "permissions"),
                output=cmd in ("sign", "resign"),
            )
            if cmd == "permissions":
                p.add_argument("app_id")
            if group in ("ipa", "apk", "hap"):
                p.add_argument("file", type=Path)
            if cmd in ("plan", "resign"):
                signing(p)
            if cmd == "sign":
                p.add_argument(
                    "--keystore",
                    required=True,
                    type=Path,
                    help="本地密钥库，口令用 MOBDECK_STORE_PASS / MOBDECK_KEY_PASS",
                )
                p.add_argument("--alias", required=True)
                if group == "hap":
                    p.add_argument("--cert", required=True, type=Path, help="应用证书")
                    p.add_argument("--profile", required=True, type=Path, help="已签名 .p7b")
    return root


def parse(argv):
    if (
        len(argv) >= 2
        and argv[0] in PLATFORMS
        and argv[1]
        in (
            "devices",
            "info",
            "apps",
            "screenshot",
            "install",
            "record",
            "logs",
            "launch",
            "stop",
            "uninstall",
        )
    ):
        raise invalid(f"请使用 mobdeck {argv[1]} -p {argv[0]} 加原有参数。")
    a = parser().parse_args(argv)
    timeout = getattr(a, "timeout", None)
    if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
        raise invalid("超时时间必须为正数。")
    if a.command == "record" and not 1 <= a.duration <= 180:
        raise invalid("录屏时长须在 1 到 180 秒之间。")
    if a.command == "logs" and not 1 <= a.lines <= 5000:
        raise invalid("日志行数须在 1 到 5000 之间。")
    if a.command == "uninstall" and not a.yes:
        raise invalid("卸载可能删除应用数据。确认后请加 --yes。", "CONFIRMATION_REQUIRED")
    if len(getattr(a, "refs", None) or []) > 1 and a.command not in ("install", "screenshot"):
        raise invalid("此命令只能指定一台设备。")
    if len(getattr(a, "refs", None) or []) > 1 and getattr(a, "output", None):
        raise invalid("批量操作请省略 -o，或按设备分别指定输出文件。")
    return a
