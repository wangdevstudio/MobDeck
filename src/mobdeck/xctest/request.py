"""Validate a complete interaction before any step can touch the phone."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from mobdeck.core import Error
from mobdeck.operations.devices import invalid
from mobdeck.runtime import check_output

_SIMPLE = {"state", "launch", "activate", "terminate", "tree", "screenshot", "home"}
_BUNDLE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*(?:\.[A-Za-z0-9-]+)*")
_LIMIT = 64 * 1024
_KINDS = frozenset(
    "application window other group sheet alert dialog button keyboard key navigationBar tabBar "
    "toolbar table cell collectionView slider segmentedControl picker switch link image searchField "
    "scrollView staticText textField secureTextField textView webView menu menuItem".split()
)


def read_script(path: Path) -> list:
    try:
        if path == Path("-"):
            raw = sys.stdin.read(_LIMIT + 1)
        else:
            with path.expanduser().open(encoding="utf-8") as stream:
                raw = stream.read(_LIMIT + 1)
        if len(raw) > _LIMIT:
            raise invalid("脚本过大，最多 64 KiB。")
        return json.loads(raw, object_pairs_hook=_unique_fields)
    except OSError as exc:
        raise invalid("无法读取操作脚本。", "INPUT_MISSING") from exc
    except (ValueError, RecursionError) as exc:
        raise invalid("请提供包含操作数组的 UTF-8 JSON 脚本。") from exc


def _unique_fields(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise invalid("操作中有重复字段。")
    return obj


def _number(value, low, high):
    return type(value) in (float, int) and low <= value <= high


def _string(value, size=512):
    return isinstance(value, str) and 0 < len(value) <= size and "\0" not in value


def _selector(step):
    key = "id" if "id" in step else "label"
    if not _string(step.get(key)):
        raise invalid("需要唯一的 id、label 或支持的坐标。")
    if "kind" not in step:
        return {key}
    if not isinstance(step["kind"], str) or step["kind"] not in _KINDS:
        raise invalid("请使用 ui tree 中的控件类型，如 button、searchField。")
    return {key, "kind"}


def _coordinates(step, *keys):
    if any(not _number(step.get(key), 0, 100000) for key in keys):
        raise invalid("需要完整的非负坐标，单位为屏幕点。")
    return set(keys)


def _step(step):
    if not isinstance(step, dict) or not isinstance(step.get("action"), str):
        raise invalid("每步都应为含 action 的对象。")
    action = step["action"]
    fields = {"action"}
    if action == "swipe":
        if "direction" in step:
            if step["direction"] not in ("up", "down", "left", "right"):
                raise invalid("轻扫方向须为 up、down、left 或 right。")
            fields.add("direction")
            if "id" in step or "label" in step:
                fields.update(_selector(step))
        else:
            fields.update(_coordinates(step, "x", "y", "toX", "toY"))
    elif action in ("tap", "doubleTap", "press"):
        fields.update(_coordinates(step, "x", "y") if "x" in step else _selector(step))
    elif action == "wait":
        fields.update(_selector(step))
        if not _number(step.setdefault("timeout", 10), 0, 120) or not isinstance(
            step.setdefault("absent", False), bool
        ):
            raise invalid("等待时间应为 0–120 秒，absent 必须为布尔值。")
        fields.update(("absent", "timeout"))
    elif action == "type":
        fields.update(_selector(step))
        if not _string(step.get("text"), 4096):
            raise invalid("输入文本应为 1–4096 个字符。")
        fields.add("text")
    elif action not in _SIMPLE:
        raise invalid("未知的 UI 操作，请查看 mobdeck ui --help。")
    if action == "press" or "toX" in fields:
        if not _number(step.setdefault("duration", 1 if action == "press" else 0.1), 0.01, 30):
            raise invalid("按住时长应为 0.01–30 秒。")
        fields.add("duration")
    if step.keys() != fields:
        raise invalid("操作中存在多余参数或相互冲突的定位方式。")


def validate(steps, *, app, runner_id, team, output, control=False):
    if team is not None and not re.fullmatch(r"[A-Z0-9]{10}", team):
        raise invalid("--team 须为 10 位大写字母或数字。")
    for value in (app, runner_id):
        if value is not None and (len(value) > 240 or not _BUNDLE.fullmatch(value)):
            raise invalid("无效的 iOS Bundle ID。", "INVALID_APP_ID")
    if runner_id and runner_id.lower().endswith(".xctrunner"):
        raise invalid("--runner-id 请省略 Xcode 自动添加的 .xctrunner 后缀。")
    if control:
        return
    if not isinstance(steps, list) or not 1 <= len(steps) <= 50:
        raise invalid("需要包含 1–50 步操作的数组。")
    for index, step in enumerate(steps):
        try:
            _step(step)
        except Error as exc:
            raise invalid(f"第 {index + 1} 步，{exc}") from exc
    try:
        if len(json.dumps(steps, ensure_ascii=False).encode()) > _LIMIT:
            raise invalid("操作参数超过 64 KiB。")
    except UnicodeError as exc:
        raise invalid("操作参数必须是有效 UTF-8。") from exc
    shots = sum(step["action"] == "screenshot" for step in steps)
    if shots > 5:
        raise invalid("每个脚本最多可截取 5 张图片。")
    if output is not None:
        if shots != 1 or output.suffix.lower() != ".png":
            raise invalid("-o 需要恰好一个截图步骤和 .png 文件路径。", "OUTPUT_FORMAT")
        check_output(output)
