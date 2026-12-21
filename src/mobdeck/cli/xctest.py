"""iOS-only XCTest subcommands and conversion of individual gestures to script steps."""

from __future__ import annotations

import sys
from pathlib import Path

from mobdeck.xctest.request import read_script

ACTIONS = {
    "check": "编译并签名内置 Runner，不安装到设备",
    "open": "激活应用并在 USB 会话中记住 Bundle ID",
    "status": "查询 USB 调试会话",
    "close": "结束 USB 调试会话，不终止被测应用",
    "script": "一次执行 JSON 步骤数组，首次失败即停止",
    "state": "查询应用运行状态及前台窗口尺寸",
    "launch": "重新启动应用",
    "activate": "将应用切到前台，必要时启动",
    "terminate": "终止应用",
    "home": "按主屏幕按钮",
    "tree": "读取无障碍元素树及坐标（点）",
    "screenshot": "通过 XCTest 保存前台画面为 PNG",
    "tap": "点击元素或坐标",
    "double-tap": "双击元素或坐标",
    "press": "长按元素或坐标",
    "swipe": "按方向轻扫或按坐标拖动",
    "type": "点选输入框并键入文字",
    "wait": "等待元素出现或消失",
}


def add_commands(parent, common):
    verbs = parent.add_subparsers(dest="verb", required=True)
    for name, description in ACTIONS.items():
        p = verbs.add_parser(name, help=description, description=description)
        common(p, platforms=("ios",), target=True, output=name in ("screenshot", "script"))
        if name in ("status", "close"):
            continue
        p.add_argument("--team", help="开发团队 ID")
        p.add_argument(
            "--allow-provisioning-updates",
            action="store_true",
            help="允许 Xcode 访问 Apple 更新签名材料",
        )
        p.add_argument("--runner-id", help="Runner 的 Bundle ID 前缀，Xcode 自动追加 .xctrunner")
        if name == "check":
            continue
        if name == "open":
            p.add_argument("app", metavar="BUNDLE_ID")
            continue
        p.add_argument("--app", help="被调试应用的 Bundle ID，默认沿用当前 USB 会话的目标")
        if name == "script":
            p.add_argument("file", type=Path, help="JSON 数组文件，- 表示 stdin")
            continue
        if name in ("tap", "double-tap", "press", "swipe", "type", "wait", "tree", "screenshot"):
            p.add_argument("--activate", action="store_true", help="操作前先激活指定应用")
        if name in ("tap", "double-tap", "press", "swipe", "type", "wait"):
            selector = p.add_mutually_exclusive_group(required=name != "swipe")
            selector.add_argument("--id", help="精确匹配无障碍 identifier")
            selector.add_argument("--label", help="精确匹配无障碍 label")
            p.add_argument("--kind", help="结合 --id 或 --label 限定控件类型，如 button、searchField")
            if name in ("tap", "double-tap", "press"):
                selector.add_argument(
                    "--point", type=float, nargs=2, metavar=("X", "Y"), help="屏幕坐标（点）"
                )
        if name == "press":
            p.add_argument("--duration", type=float, help="按住秒数，默认 1")
        if name == "type":
            text = p.add_mutually_exclusive_group(required=True)
            text.add_argument("--text", help="测试文字")
            text.add_argument("--stdin", action="store_true", help="按原样读取标准输入（含换行）")
        if name == "wait":
            p.add_argument("--seconds", type=float, help="最长等待秒数，默认 10")
            p.add_argument("--absent", action="store_true", help="等待元素消失")
        if name == "swipe":
            direction = p.add_mutually_exclusive_group(required=True)
            direction.add_argument("--direction", choices=("up", "down", "left", "right"))
            direction.add_argument("--from", dest="start", type=float, nargs=2, metavar=("X", "Y"))
            p.add_argument("--to", type=float, nargs=2, metavar=("X", "Y"))
            p.add_argument("--duration", type=float, help="拖动前按住秒数，默认 0.1")


def steps(a):
    if a.verb in ("check", "status", "close"):
        return []
    if a.verb == "open":
        return [{"action": "activate"}]
    if a.verb == "script":
        return read_script(a.file)
    step = {"action": "doubleTap" if a.verb == "double-tap" else a.verb}
    for key in ("id", "label", "kind", "direction", "duration", "text", "absent"):
        if (value := getattr(a, key, None)) is not None:
            step[key] = value
    if getattr(a, "stdin", False):
        step["text"] = sys.stdin.read(4097)
    if getattr(a, "seconds", None) is not None:
        step["timeout"] = a.seconds
    if point := getattr(a, "point", None) or getattr(a, "start", None):
        step["x"], step["y"] = point
    if getattr(a, "to", None):
        step["toX"], step["toY"] = a.to
    return [{"action": "activate"}, step] if getattr(a, "activate", False) else [step]
