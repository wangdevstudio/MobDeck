"""Stable internal values shared by operations and platform adapters."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

PLATFORMS = ("ios", "android", "harmony")
FORMATS = {"ipa": "ios", "apk": "android", "hap": "harmony"}


class Error(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        stage: str = "execute",
        exit_code: int = 6,
        retryable: bool = False,
        **details,
    ):
        super().__init__(message)
        self.code = code
        self.stage = stage
        self.exit_code = exit_code
        self.retryable = retryable
        self.details = details

    def as_dict(self) -> dict:
        return dict(
            code=self.code, message=str(self), stage=self.stage, retryable=self.retryable, **self.details
        )


@dataclass(frozen=True)
class Device:
    platform: str
    native_id: str
    state: str = "connected"  # connected, unauthorized, offline, unknown
    name: str = ""
    model: str = ""
    os_version: str = ""
    transport: str = "usb"  # usb, network, unknown
    kind: str = "physical"  # physical, virtual, unknown
    extra: dict = field(default_factory=dict)

    @property
    def id(self) -> str:
        return f"{self.platform}:{self.native_id}"

    def as_dict(self) -> dict:
        return {"id": self.id, **vars(self)}


@dataclass(frozen=True)
class Package:
    path: Path
    format: str
    app_id: str
    version: str = ""
    build: str = ""
    name: str = ""
    signing_id: str = ""  # application-identifier on iOS
    extra: dict = field(default_factory=dict)

    @property
    def platform(self) -> str:
        return FORMATS[self.format]

    def as_dict(self) -> dict:
        return {**vars(self), "path": str(self.path), "platform": self.platform}


class DeviceDiscovery(Protocol):
    def devices(self) -> list[Device]: ...
    def info(self, device: Device) -> dict: ...


class AppQuery(Protocol):
    def apps(self, device: Device) -> list[dict]: ...
    def app(self, device: Device, app_id: str) -> dict | None: ...


class AppInstaller(AppQuery, Protocol):
    def install(self, device: Device, package: Package) -> None: ...


class ScreenCapture(Protocol):
    image_ext: str
    video_ext: str

    def screenshot(self, device: Device, output: Path) -> None: ...
    def record(self, device: Device, output: Path, duration: int) -> None: ...


class Driver(DeviceDiscovery, AppInstaller, ScreenCapture, Protocol):
    platform: str

    def launch(self, device: Device, app_id: str, component: str | None = None) -> None: ...
    def stop(self, device: Device, app_id: str) -> None: ...
    def uninstall(self, device: Device, app_id: str) -> None: ...
    def logs(self, device: Device, app_id: str | None, lines: int) -> str: ...
    def capabilities(self) -> dict[str, Any]: ...
