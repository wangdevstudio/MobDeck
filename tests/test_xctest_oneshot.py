"""Exercise the xcresult export boundary without invoking Xcode or a device."""

import json

import pytest

from mobdeck.core import Error
from mobdeck.xctest import oneshot


@pytest.fixture
def export(tmp_path, monkeypatch):
    bundle = tmp_path / "UI 调试.xcresult"
    bundle.mkdir()
    folder = tmp_path / "attachments"

    def read(*, attachments, report, alter=None):
        def run(*args, **kwargs):
            assert args == (
                "xcrun",
                "xcresulttool",
                "export",
                "attachments",
                "--path",
                bundle,
                "--output-path",
                folder,
            )
            folder.mkdir()
            manifest = [{"testIdentifier": "MobDeckUITests/testDebug()", "attachments": attachments}]
            (folder / "manifest.json").write_text(json.dumps(manifest))
            (folder / "result.data").write_text(json.dumps(report))
            if alter:
                alter(folder)

        monkeypatch.setattr(oneshot, "run", run)
        return oneshot.read_report(bundle, tmp_path)

    return read


RESULT = {
    "suggestedHumanReadableName": "mobdeck-result_0_B9865D8C-61B8-46F1-AA78-A40B5BB9A9C8.json",
    "exportedFileName": "result.data",
}
IMAGE = {"suggestedHumanReadableName": "mobdeck-0.png", "exportedFileName": "A.png"}
STATE = {"results": [{"action": "state", "state": "background"}], "error": None}


def test_screenshots_are_keyed_by_step_not_export_order(export):
    def write(folder):
        (folder / "A.png").write_bytes(b"abc")
        (folder / "B.png").write_bytes(b"def")

    failure = {"index": 3, "code": "ELEMENT_NOT_FOUND", "message": "未找到"}
    result = export(
        attachments=[
            {
                "suggestedHumanReadableName": "mobdeck-2_0_E68232DE-CD24-4269-B24B-F40C89CD5D1D.png",
                "exportedFileName": "B.png",
            },
            {"suggestedHumanReadableName": "Screenshot_1.png", "exportedFileName": "automatic.png"},
            RESULT,
            IMAGE,
        ],
        report={
            "results": [{"action": "screenshot"}, {"action": "tap"}, {"action": "screenshot"}],
            "error": failure,
        },
        alter=write,
    )
    assert result == {
        "results": [
            {"action": "screenshot", "pngBase64": "YWJj"},
            {"action": "tap"},
            {"action": "screenshot", "pngBase64": "ZGVm"},
        ],
        "error": failure,
    }


def test_state_only(export):
    assert export(attachments=[RESULT], report=STATE) == STATE


@pytest.mark.parametrize(
    "attachments,report",
    [
        ([], STATE),
        ([RESULT, RESULT], STATE),
        ([RESULT, IMAGE], STATE),
        ([RESULT, IMAGE, IMAGE], STATE),
        ([RESULT], {"results": [{"action": "screenshot"}], "error": None}),
        ([RESULT], {"results": [{"action": "screenshot", "pngBase64": "fake"}], "error": None}),
        ([RESULT], {"results": [{"action": "state", "height": float("nan")}], "error": None}),
        ([RESULT], {"results": {}}),
        ([None], STATE),
        ([RESULT], []),
    ],
)
def test_ambiguous_or_incomplete_export(export, attachments, report):
    with pytest.raises(Error) as exc:
        export(attachments=attachments, report=report)
    assert exc.value.code == "XCTEST_UNVERIFIED" and exc.value.exit_code == 7


@pytest.mark.parametrize("location", ["absolute", "relative", "symlink"])
def test_rejects_files_outside_export(tmp_path, export, location):
    external = tmp_path / "external.json"
    external.write_text(json.dumps(STATE))
    names = {"absolute": str(external), "relative": "../external.json", "symlink": "link.json"}
    with pytest.raises(Error) as exc:
        export(
            attachments=[RESULT | {"exportedFileName": names[location]}],
            report=STATE,
            alter=lambda folder: (folder / "link.json").symlink_to(external),
        )
    assert exc.value.code == "XCTEST_UNVERIFIED"


def test_combined_size_limit(export, monkeypatch):
    monkeypatch.setattr(oneshot, "_MAX_REPLY", 100)
    with pytest.raises(Error) as exc:
        export(
            attachments=[RESULT, IMAGE],
            report={"results": [{"action": "screenshot"}], "error": None},
            alter=lambda folder: (folder / "A.png").write_bytes(b"a" * 40),
        )
    assert exc.value.code == "XCTEST_UNVERIFIED"


def test_export_timeout_is_not_safe_to_retry(tmp_path, monkeypatch):
    def timeout(*args, **kwargs):
        raise Error("TOOL_TIMEOUT", "timeout")

    monkeypatch.setattr(oneshot, "run", timeout)
    with pytest.raises(Error) as exc:
        oneshot.read_report(tmp_path, tmp_path)
    assert exc.value.code == "XCTEST_UNVERIFIED" and not exc.value.retryable
