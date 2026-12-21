"""Offline capture tests with tiny synthetic files."""

import struct
import zlib
from pathlib import Path

import pytest

from mobdeck.core import Device, Error
from mobdeck.operations.media import capture

DEVICE = Device("ios", "dummy")


def png(width=2):
    def chunk(name, data):
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, 1, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"\x00" + bytes(3 * width)))
        + chunk(b"IEND", b"")
    )


def jpeg():
    # A single grayscale pixel, with one symbol per Huffman tree.
    def segment(kind, payload):
        return b"\xff" + bytes([kind]) + struct.pack(">H", 2 + len(payload)) + payload

    quant = segment(0xDB, b"\0" + bytes([1]) * 64)
    frame = segment(0xC0, bytes([8, 0, 1, 0, 1, 1, 1, 17, 0]))
    tables = b"".join(segment(0xC4, bytes([t, 1]) + bytes(16)) for t in [0, 16])
    scan = segment(0xDA, bytes([1, 1, 0, 0, 63, 0]))
    return b"\xff\xd8" + quant + frame + tables + scan + b"\x3f\xff\xd9"


def mp4():
    return b"".join(
        struct.pack(">I4s4s", 12, name, data)
        for name, data in ((b"ftyp", b"isom"), (b"moov", b"meta"), (b"mdat", b"data"))
    )


class CaptureDriver:
    video_ext = ".mp4"

    def __init__(self, data, ext=".png"):
        self.image_ext = ext
        self.data = data
        self.temp = None

    def screenshot(self, device, output):
        assert device is DEVICE and not output.exists()
        self.temp = output
        if self.data is not None:
            output.write_bytes(self.data)

    def record(self, device, output, duration):
        assert duration == 5
        self.screenshot(device, output)


@pytest.mark.parametrize(
    ("data", "ext", "filename", "mime", "width"),
    [
        (png(), ".png", "screen image.png", "image/png", 2),
        (jpeg(), ".jpeg", "截图.JPG", "image/jpeg", 1),
    ],
)
def test_screen(tmp_path, data, ext, filename, mime, width):
    driver = CaptureDriver(data, ext)
    output = tmp_path / filename
    artifact = capture(driver, DEVICE, output)
    assert artifact == {
        "path": str(output),
        "media_type": mime,
        "width": width,
        "height": 1,
        "bytes": len(data),
    }
    assert output.read_bytes() == data
    assert not driver.temp.parent.exists()


def test_record_default_filename(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    driver = CaptureDriver(mp4())
    first = capture(driver, DEVICE, None, 5)
    second = capture(driver, DEVICE, None, 5)
    assert first["path"] != second["path"]
    for item in [first, second]:
        result = Path(item["path"])
        assert result.is_absolute() and result.parent == tmp_path
        assert item["media_type"] == "video/mp4"
        assert result.suffix == ".mp4" and result.read_bytes() == mp4()


@pytest.mark.parametrize(
    ("data", "ext", "duration"),
    [
        (None, ".png", None),
        (b"", ".png", None),
        (jpeg(), ".png", None),
        (png(), ".jpeg", None),
        (png(0), ".png", None),
        (png()[:-4], ".png", None),
        (png()[:-1] + b"x", ".png", None),
        (jpeg()[:-2], ".jpeg", None),
        (b"\xff\xd8\xff\xd9", ".jpeg", None),
        (mp4()[:-1], ".mp4", 5),
        (mp4()[:-12], ".mp4", 5),
        (b"\x00\x00\x00\x01mdat", ".mp4", 5),
    ],
)
def test_corrupt_data_is_not_published(tmp_path, data, ext, duration):
    driver = CaptureDriver(data, ext)
    with pytest.raises(Error) as info:
        capture(driver, DEVICE, tmp_path / ("test" + ext), duration)
    assert info.value.code == "CAPTURE_FAILED"
    assert not driver.temp.parent.exists()
    assert not list(tmp_path.iterdir())


def test_preflight(tmp_path):
    existing = tmp_path / "screen.png"
    existing.write_bytes(b"previous")
    link = tmp_path / "symlink.png"
    link.symlink_to(tmp_path / "missing")
    driver = CaptureDriver(png())
    for path in [existing, link, tmp_path / "bad.jpg", tmp_path / "missing" / "screen.png"]:
        with pytest.raises(Error) as info:
            capture(driver, DEVICE, path)
        assert info.value.exit_code == 2
    assert driver.temp is None
    assert existing.read_bytes() == b"previous"


def test_abort_and_race(tmp_path):
    final = tmp_path / "demo.png"

    class LateFile(CaptureDriver):
        def screenshot(self, device, output):
            super().screenshot(device, output)
            final.write_bytes(b"other user's file")

    class Interrupted(CaptureDriver):
        def screenshot(self, device, output):
            super().screenshot(device, output)
            raise Error("DEVICE_OFFLINE", "interrupted")

    driver = Interrupted(png())
    with pytest.raises(Error) as info:
        capture(driver, DEVICE, final)
    assert info.value.code == "DEVICE_OFFLINE"
    assert not driver.temp.parent.exists() and not final.exists()
    with pytest.raises(Error) as info:
        capture(LateFile(png()), DEVICE, final)
    assert info.value.code == "OUTPUT_EXISTS"
    assert final.read_bytes() == b"other user's file"
