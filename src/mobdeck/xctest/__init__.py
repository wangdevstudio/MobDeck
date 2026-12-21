"""Host requirements for real-device UI automation."""

import re

from mobdeck.core import Error
from mobdeck.runtime import run

SETUP = "XCTest 需要完整的 Xcode 16 或更高版本、iPhoneOS SDK 和 xcresulttool。请检查 xcode-select -p。"


def available() -> bool:
    try:
        version = run("xcodebuild", "-version", timeout=8).stdout
        major = re.search(rb"^Xcode (\d+)", version)
        if not major or int(major[1]) < 16:
            return False
        run("xcrun", "--sdk", "iphoneos", "--show-sdk-version", timeout=8)
        run("xcrun", "xcresulttool", "export", "attachments", "--help", timeout=8)
        return True
    except Error:
        return False
