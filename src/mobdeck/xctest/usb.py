"""One bounded request to a physical iOS runner through the macOS usbmuxd socket."""

from __future__ import annotations

import json
import math
import plistlib
import re
import socket
import struct
from time import monotonic
from xml.parsers.expat import ExpatError

from mobdeck.core import Error

_HEADER = struct.Struct("<4I")  # total bytes, protocol version, message type, tag
_LENGTH = struct.Struct("!I")  # the runner frames JSON separately, in network byte order


def _remaining(deadline: float) -> float:
    left = deadline - monotonic()
    if left <= 0:
        raise TimeoutError
    return left


def _read(sock: socket.socket, size: int, deadline: float) -> bytearray:
    data = bytearray(size)
    view = memoryview(data)
    while view:
        sock.settimeout(_remaining(deadline))
        received = sock.recv_into(view)
        if not received:
            raise ConnectionError
        view = view[received:]
    return data


def _mux(sock: socket.socket, deadline: float, tag: int, command: str, **fields) -> dict:
    sock.settimeout(_remaining(deadline))
    sock.connect("/var/run/usbmuxd")
    body = plistlib.dumps(
        {"MessageType": command, "ProgName": "mobdeck", "kLibUSBMuxVersion": 3, **fields}
    )
    sock.settimeout(_remaining(deadline))
    sock.sendall(_HEADER.pack(_HEADER.size + len(body), 1, 8, tag) + body)
    size, version, kind, reply_tag = _HEADER.unpack(_read(sock, _HEADER.size, deadline))
    if (version, kind, reply_tag) != (1, 8, tag) or not _HEADER.size < size <= 4 * 1024**2:
        raise ValueError
    response = plistlib.loads(_read(sock, size - _HEADER.size, deadline))
    if not isinstance(response, dict):
        raise ValueError
    return response


def _missing() -> Error:
    return Error("DEVICE_NOT_FOUND", "未找到目标 iOS 设备的 USB 连接。", stage="connect", exit_code=4)


def _serial(value: str) -> str:
    # idevice_id inserts a hyphen after the first 8 digits of a 24-hex USB serial.
    if re.fullmatch(r"[0-9a-fA-F]{24}", value):
        value = value[:8] + "-" + value[8:]
    return value.lower()


def _device_id(udid: str, deadline: float) -> int:
    with socket.socket(socket.AF_UNIX) as sock:
        rows = _mux(sock, deadline, 1, "ListDevices").get("DeviceList")
    if not isinstance(rows, list):
        raise ValueError
    devices = []
    for row in rows:
        props = row["Properties"]
        if props["ConnectionType"] != "USB" or _serial(props["SerialNumber"]) != _serial(udid):
            continue
        identifier = row["DeviceID"]
        if type(identifier) is not int or not 0 < identifier <= 0xFFFFFFFF:
            raise ValueError
        devices.append(identifier)
    if not devices:
        raise _missing()
    if len(devices) > 1:
        raise Error("DEVICE_AMBIGUOUS", "同一 UDID 有多条 USB 连接。", stage="connect", exit_code=4)
    return devices[0]


def _number(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError
    return value


def _object(pairs: list[tuple]) -> dict:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError
    return value


def exchange(udid: str, port: int, request: dict, *, timeout: float) -> dict:
    """Never reconnect or replay after starting a runner write, even on partial delivery."""
    if not udid or type(port) is not int or not 1 <= port <= 65535 or not 0 < timeout < math.inf:
        raise Error("INVALID_ARGUMENT", "无效的 USB 连接参数。", stage="input", exit_code=2)
    deadline = monotonic() + timeout
    try:
        body = json.dumps(request, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
        if not isinstance(request, dict) or len(body) > 128 * 1024:
            raise ValueError
    except (TypeError, ValueError, RecursionError):
        raise Error(
            "INVALID_ARGUMENT", "请求须为不超过 128 KiB 的 JSON 对象。", stage="input", exit_code=2
        ) from None

    sending = False
    try:
        identifier = _device_id(udid, deadline)
        with socket.socket(socket.AF_UNIX) as sock:
            ack = _mux(sock, deadline, 2, "Connect", DeviceID=identifier, PortNumber=socket.htons(port))
            number = ack.get("Number")
            if ack.get("MessageType") != "Result" or type(number) is not int:
                raise ValueError
            if number == 2:
                raise _missing()
            if number == 3:
                raise Error(
                    "XCTEST_NOT_READY", "XCTest Runner 尚未就绪。", stage="connect", retryable=True
                )
            if number != 0:
                raise Error(
                    "USBMUX_CONNECT_FAILED", "usbmuxd 无法连接 Runner。", stage="connect", result=number
                )

            sock.settimeout(_remaining(deadline))
            sending = True
            sock.sendall(_LENGTH.pack(len(body)) + body)
            (size,) = _LENGTH.unpack(_read(sock, _LENGTH.size, deadline))
            if not 0 < size <= 64 * 1024**2:
                raise ValueError
            data = _read(sock, size, deadline).decode()
            reply = json.loads(
                data, parse_float=_number, parse_constant=_number, object_pairs_hook=_object
            )
            if not isinstance(reply, dict):
                raise ValueError
            _remaining(deadline)
            return reply
    except (
        OSError,
        ValueError,
        TypeError,
        IndexError,
        KeyError,
        OverflowError,
        RecursionError,
        plistlib.InvalidFileException,
        ExpatError,
    ) as exc:
        if sending:
            raise Error(
                "XCTEST_UNVERIFIED",
                "未能确认操作结果，请先检查设备状态，避免重复操作。",
                stage="verify",
                exit_code=7,
            ) from None
        if isinstance(exc, TimeoutError):
            raise Error("USBMUX_TIMEOUT", "连接 usbmuxd 超时。", stage="connect") from None
        if isinstance(exc, OSError):
            raise Error(
                "USBMUX_UNAVAILABLE", "无法访问本机 usbmuxd 服务。", stage="connect", exit_code=3
            ) from None
        raise Error("USBMUX_INVALID_REPLY", "usbmuxd 响应格式无效。", stage="connect") from None
