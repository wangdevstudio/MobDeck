"""Exercise the real stream framing with socketpairs, without contacting usbmuxd."""

import itertools
import json
import plistlib
import socket
import struct
from contextlib import ExitStack
from types import SimpleNamespace

import pytest

from mobdeck.core import Error
from mobdeck.xctest import usb

REQUEST = {"token": "must-not-appear", "command": "execute", "steps": [{"action": "tree"}]}
PORT = 56000


def _device(identifier=8, serial="UDID", kind="USB"):
    return {"DeviceID": identifier, "Properties": {"SerialNumber": serial, "ConnectionType": kind}}


def _packet(tag, **payload):
    body = plistlib.dumps(payload)
    return struct.pack("<4I", len(body) + 16, 1, 8, tag) + body


def _result(number=0):
    return _packet(2, MessageType="Result", Number=number)


def _parse(raw, tag):
    length, version, kind, actual = struct.unpack_from("<4I", raw)
    assert (version, kind, actual) == (1, 8, tag)
    return plistlib.loads(raw[16:length]), raw[length:]


class _Client(socket.socket):
    def connect(self, address):
        assert address == "/var/run/usbmuxd"

    def recv_into(self, buffer):
        return super().recv_into(buffer, min(len(buffer), 11))  # Force fragmented replies.


@pytest.fixture
def mux(monkeypatch):
    with ExitStack() as stack:
        pending = []

        def pair(reply, *, eof=True):
            local, peer = socket.socketpair()
            client = stack.enter_context(_Client(fileno=local.detach()))
            stack.enter_context(peer)
            peer.settimeout(1)
            peer.sendall(reply)
            if eof:
                peer.shutdown(socket.SHUT_WR)
            pending.append(client)
            return peer

        def connect(family):
            assert family == socket.AF_UNIX
            assert pending, "unexpected reconnect"
            return pending.pop(0)

        fake = SimpleNamespace(socket=connect, AF_UNIX=socket.AF_UNIX, htons=socket.htons)
        monkeypatch.setattr(usb, "socket", fake)
        yield pair
        assert not pending


@pytest.mark.parametrize(
    "udid,serial", [("udid", "UDID"), ("01234567-89abcdef89abcdef", "0123456789abcdef89abcdef")]
)
def test_usb_selects_only_wired_target_and_frames_json(mux, udid, serial):
    rows = [_device(2, serial, "Network"), _device(5, "OTHER"), _device(8, serial)]
    listing = mux(_packet(1, DeviceList=rows))
    reply = {"results": [{"label": "测试" * 30}], "error": None}
    data = json.dumps(reply, ensure_ascii=False).encode()
    stream = mux(_result() + struct.pack("!I", len(data)) + data)
    assert usb.exchange(udid, PORT, REQUEST, timeout=2) == reply
    query, rest = _parse(listing.recv(8192), 1)
    assert query["MessageType"] == "ListDevices" and not rest
    assert listing.recv(1) == b""
    command, frame = _parse(stream.recv(8192), 2)
    assert command["MessageType"] == "Connect" and command["DeviceID"] == 8
    assert command["PortNumber"] == socket.htons(PORT)
    assert struct.unpack("!I", frame[:4]) == (len(frame) - 4,)
    assert json.loads(frame[4:]) == REQUEST
    assert stream.recv(1) == b""


@pytest.mark.parametrize(
    ("reply", "code"),
    [
        (_packet(1, DeviceList=[_device(kind="Network"), _device(4, "OTHER")]), "DEVICE_NOT_FOUND"),
        (_packet(1, DeviceList=[_device(), _device(9)]), "DEVICE_AMBIGUOUS"),
        (_packet(1, DeviceList=[_device(True)]), "USBMUX_INVALID_REPLY"),
        (_packet(3, DeviceList=[]), "USBMUX_INVALID_REPLY"),
        (struct.pack("<4I", 2**31, 1, 8, 1), "USBMUX_INVALID_REPLY"),
        (struct.pack("<4I", 19, 1, 8, 1) + b"bad", "USBMUX_INVALID_REPLY"),
    ],
)
def test_invalid_device_never_connects(mux, reply, code):
    mux(reply)
    with pytest.raises(Error) as exc:
        usb.exchange("UDID", PORT, REQUEST, timeout=1)
    assert exc.value.code == code


@pytest.mark.parametrize(
    ("number", "code"),
    [
        (2, "DEVICE_NOT_FOUND"),
        (3, "XCTEST_NOT_READY"),
        (4, "USBMUX_CONNECT_FAILED"),
        (False, "USBMUX_INVALID_REPLY"),
    ],
)
def test_unsuccessful_connect_never_sends_request(mux, number, code):
    mux(_packet(1, DeviceList=[_device()]))
    stream = mux(_result(number))
    with pytest.raises(Error) as exc:
        usb.exchange("UDID", PORT, REQUEST, timeout=1)
    assert exc.value.code == code
    assert _parse(stream.recv(8192), 2)[1] == b""
    assert stream.recv(1) == b""


@pytest.mark.parametrize(
    "reply",
    [
        b"",
        struct.pack("!I", 64 * 1024**2 + 1),
        struct.pack("!I", 20) + b"{}",
        struct.pack("!I", 2) + b"[]",
        struct.pack("!I", 9) + b'{"v":NaN}',
        struct.pack("!I", 11) + b'{"v":1e500}',
        struct.pack("!I", 13) + b'{"v":1,"v":2}',
    ],
)
def test_bad_reply_or_lost_delivery_is_never_retried(mux, reply):
    mux(_packet(1, DeviceList=[_device()]))
    stream = mux(_result() + reply)
    with pytest.raises(Error) as exc:
        usb.exchange("UDID", PORT, REQUEST, timeout=1)
    assert exc.value.code == "XCTEST_UNVERIFIED" and exc.value.exit_code == 7
    assert not exc.value.retryable and REQUEST["token"] not in str(exc.value.as_dict())
    assert json.loads(_parse(stream.recv(8192), 2)[1][4:]) == REQUEST
    assert stream.recv(1) == b""


def test_timeout_applies_to_all_fragments_together(mux, monkeypatch):
    mux(_packet(1, DeviceList=[_device()]))
    monkeypatch.setattr(usb, "monotonic", itertools.count().__next__)
    with pytest.raises(Error) as exc:
        usb.exchange("UDID", PORT, REQUEST, timeout=7)
    assert exc.value.code == "USBMUX_TIMEOUT"


def test_timeout_after_send_is_unverified(mux):
    mux(_packet(1, DeviceList=[_device()]))
    mux(_result(), eof=False)
    with pytest.raises(Error) as exc:
        usb.exchange("UDID", PORT, REQUEST, timeout=0.05)
    assert exc.value.code == "XCTEST_UNVERIFIED"


def test_oversized_message_rejected_before_usb(mux):
    with pytest.raises(Error) as exc:
        usb.exchange("UDID", PORT, {**REQUEST, "text": "文" * 50000}, timeout=1)
    assert exc.value.code == "INVALID_ARGUMENT"
