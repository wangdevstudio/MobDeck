"""Capture into a private workspace and publish only validated media."""

import secrets
import struct
import sys
import tempfile
import time
import zlib
from pathlib import Path

from mobdeck.core import Device, Error, ScreenCapture
from mobdeck.runtime import check_output, publish, run

_TYPES = {
    ".png": "image/png",
    ".jpeg": "image/jpeg",
    ".jpg": "image/jpeg",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
}


def _png(data: bytes) -> tuple[int, int]:
    if not data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"):
        raise ValueError("PNG 文件头无效")
    width, height = struct.unpack_from(">II", data, 16)
    view = memoryview(data)
    pos = 8
    compressed = False
    while pos + 12 <= len(data):
        size, kind = struct.unpack_from(">I4s", data, pos)
        end = pos + 8 + size
        if end + 4 > len(data) or zlib.crc32(view[pos + 4 : end]) != int.from_bytes(view[end : end + 4]):
            raise ValueError("PNG 数据块损坏")
        if kind == b"IDAT" and size:
            compressed = True
        if kind == b"IEND":
            if compressed and not size and end + 4 == len(data):
                return width, height
            break
        pos = end + 4
    raise ValueError("PNG 文件不完整")


def _jpeg(data: bytes) -> tuple[int, int]:
    if not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
        raise ValueError("JPEG 文件不完整")
    pos = 2
    dimensions = None
    while pos + 4 <= len(data) and data[pos] == 0xFF:
        if data[pos + 1] == 0xFF:  # marker padding
            pos += 1
            continue
        marker, size = struct.unpack_from(">BH", data, pos + 1)
        if size < 2 or pos + 2 + size > len(data) - 2:
            break
        if marker in (0xC0, 0xC1, 0xC2) and size >= 11:
            height, width = struct.unpack_from(">HH", data, pos + 5)
            dimensions = width, height
        pos += 2 + size
        if marker == 0xDA:  # first scan
            if dimensions and size >= 8 and pos < len(data) - 2:
                return dimensions
            break
    raise ValueError("JPEG 缺少有效的图像帧")


def _dimensions(path: Path) -> dict:
    if path.stat().st_size > 128 * 1024**2:
        raise ValueError("截图超过 128 MiB")
    parser = _png if path.suffix == ".png" else _jpeg
    width, height = parser(path.read_bytes())
    if not (0 < width * height <= 100_000_000):
        raise ValueError("截图尺寸异常")
    if sys.platform == "darwin":
        # Require ImageIO to decode the pixels, without changing the original.
        thumbnail = path.with_name("check.png")
        result = run(
            "/usr/bin/sips", "-Z", "8", "-s", "format", "png", path, "--out", thumbnail, check=False
        )
        if result.returncode or not thumbnail.is_file() or not thumbnail.stat().st_size:
            raise ValueError("macOS 无法解码截图")
    return {"width": width, "height": height}


def _check_video(path: Path) -> None:
    """Check the top-level MP4/MOV boxes without loading video frames into memory."""
    length = path.stat().st_size
    boxes = set()
    with path.open("rb") as video:
        while video.tell() < length:
            start = video.tell()
            size, kind = struct.unpack(">I4s", video.read(8))
            if size == 1:
                (size,) = struct.unpack(">Q", video.read(8))
            elif size == 0:
                size = length - start
            end = start + size
            if not video.tell() <= end <= length:
                raise ValueError("录屏容器数据块损坏")
            if end > video.tell():
                boxes.add(kind)
            video.seek(end)
    if not {b"moov", b"mdat"} <= boxes or (path.suffix == ".mp4" and b"ftyp" not in boxes):
        raise ValueError("录屏文件缺少必要的数据块")


def capture(
    driver: ScreenCapture, device: Device, output: Path | None, duration: int | None = None
) -> dict:
    """Return a JSON-safe file artifact. A duration selects video recording."""
    recording = duration is not None
    if recording and duration <= 0:
        raise Error("INVALID_DURATION", "录屏时长必须为正数", stage="input", exit_code=2)
    ext = driver.video_ext if recording else driver.image_ext
    if ext not in _TYPES:
        raise Error("CAPABILITY_UNAVAILABLE", "设备不支持此媒体格式", stage="preflight", exit_code=3)
    output = check_output(output or _destination("record" if recording else "screenshot", ext))
    if _TYPES.get(output.suffix.lower()) != _TYPES[ext]:
        raise Error("OUTPUT_FORMAT", f"此设备输出 {ext}，请调整文件后缀", stage="input", exit_code=2)

    with tempfile.TemporaryDirectory(prefix="mobdeck-capture-") as work:
        path = Path(work) / f"capture{ext}"
        if recording:
            driver.record(device, path, duration)
        else:
            driver.screenshot(device, path)
        return _deliver(path, output, recording)


def _destination(prefix, ext):
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return Path.cwd() / f"{prefix}-{stamp}-{secrets.token_hex(3)}{ext}"


def deliver_png(data: bytes, output: Path | None) -> dict:
    with tempfile.TemporaryDirectory(prefix="mobdeck-capture-") as work:
        path = Path(work) / "capture.png"
        path.write_bytes(data)
        return _deliver(path, output or _destination("screenshot", ".png"), False)


def _deliver(path, output, recording):
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError("设备工具未生成媒体文件")
        dimensions = {}
        if recording:
            _check_video(path)
        else:
            dimensions = _dimensions(path)
        size = path.stat().st_size
    except (ValueError, OSError, struct.error) as exc:
        raise Error("CAPTURE_FAILED", f"媒体文件校验失败，{exc}", stage="verify") from exc
    result = publish(path, output)
    return {"path": str(result), "media_type": _TYPES[path.suffix], "bytes": size, **dimensions}
