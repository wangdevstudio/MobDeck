"""Human-friendly rendering. JSON consumers bypass this module."""

from __future__ import annotations

import sys
import unicodedata


def _cell(value):
    if value is None or value == "":
        return "—"
    if isinstance(value, bool):
        return "yes" if value else "no"
    return "".join(c if c.isprintable() else " " for c in str(value))


def _width(text):
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def _table(rows, keys):
    if not rows:
        print("没有匹配记录。")
        return
    cells = [[key.upper() for key in keys]] + [[_cell(row.get(k)) for k in keys] for row in rows]
    widths = [max(map(_width, col)) for col in zip(*cells)]
    for row in cells:
        print("  ".join(c + " " * (w - _width(c)) for c, w in zip(row, widths)).rstrip())


def _tree(value, indent=""):
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, (list, dict)):
                if item:
                    print(indent + _cell(key))
                    _tree(item, indent + "  ")
            else:
                print(f"{indent}{_cell(key):<16}  {_cell(item)}")
    elif isinstance(value, list):
        for item in value:
            _tree(item, indent + "  ")
    else:
        print(indent + _cell(value))


def _ui_node(node, indent=""):
    # Collapse anonymous containers for the terminal. JSON keeps the complete hierarchy.
    parts = [_cell(node.get("type"))]
    for key in ("identifier", "label", "value"):
        if node.get(key):
            parts.append(f"{'id' if key == 'identifier' else key}={_cell(node[key])!r}")
    if len(parts) > 1 or parts[0] != "other":
        frame = node.get("frame") or {}
        values = [frame.get(k) for k in ("x", "y", "width", "height")]
        if all(isinstance(n, (float, int)) for n in values):
            parts.append("({:.1f}, {:.1f}) {:.1f}×{:.1f} pt".format(*values))
        if node.get("enabled") is False:
            parts.append("已停用")
        if node.get("selected"):
            parts.append("已选中")
        print(indent + "  ".join(parts))
        indent += "  "
    for child in node.get("children", []):
        _ui_node(child, indent)


def render(payload):
    op = payload["operation"]
    data = payload["data"] or {}
    if op == "devices" and data:
        _table(data["devices"], ("id", "name", "model", "os_version", "transport", "state"))
    elif op == "apps" and data:
        _table(data["apps"], ("app_id", "name", "version", "build"))
    elif op == "doctor" and data:
        for platform, item in data["platforms"].items():
            print({"ios": "iOS", "android": "Android", "harmony": "HarmonyOS NEXT"}[platform])
            for name, tool in item["tools"].items():
                print(
                    f"  {'✓' if tool['path'] else '·'} {name:<20} {_cell(tool['path'])}  {_cell(tool['version'])}"
                )
            actions = "  ".join(k for k, v in item["capabilities"].items() if v)
            print("  主机支持  " + (actions or "暂不可用"))
            if platform == "ios":
                print(
                    f"  开发身份  {_cell(item['development_identities'])}    描述文件  {item['local_profiles']}"
                )
                for message in item.get("guidance", ()):
                    print(f"  提示  {_cell(message)}")
    elif op.startswith("ui ") and data.get("results"):
        print(_cell(data["app_id"]))
        for index, step in enumerate(data["results"], start=1):
            print(f"{index}. {_cell(step['action'])}")
            if "tree" in step:
                _ui_node(step["tree"], "  ")
                if step.get("truncated"):
                    print("  界面树已截断。")
            else:
                _tree({k: v for k, v in step.items() if k not in ("action", "path")}, "  ")
    elif op == "logs" and data:
        print("\n".join(_cell(line) for line in data["logs"].splitlines()))
    elif op == "install" and data.get("verified"):
        app = data["application"]
        print(
            f"已核验安装  {_cell(app.get('name'))}  {_cell(app.get('version'))}  {_cell(app['app_id'])}"
        )
    elif data:
        _tree(data)
        if op == "ipa inspect" and data.get("extra", {}).get("issues"):
            print("签名有待检查。可用 mobdeck ipa plan 查看重签条件。")
    elif not payload["error"] and not payload["artifacts"]:
        print("已完成。")
    for item in payload["artifacts"]:
        print("文件  " + _cell(item["path"]))
    for warning in payload["warnings"]:
        print(f"[{_cell(warning.get('platform'))}] {_cell(warning.get('message'))}", file=sys.stderr)
    if error := payload["error"]:
        print(f"{error['code']}  {_cell(error['message'])}", file=sys.stderr)
        if error.get("cause"):
            print(_cell(error["cause"].get("message")), file=sys.stderr)
        option = "--team" if error["code"] == "TEAM_AMBIGUOUS" else "-d"
        for ref in error.get("candidates", []):
            print(f"  {option} " + _cell(ref), file=sys.stderr)
