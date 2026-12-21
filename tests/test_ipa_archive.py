"""Synthetic IPA archive regression tests. No Apple tools or devices required."""

import stat
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from mobdeck.core import Error
from mobdeck.packages.ipa import archive


class TestIpaArchive(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        base = Path(workspace.name)
        self.root = base / "work space"
        self.root.mkdir()
        self.ipa = base / "Demo App.ipa"
        self.output = base / "result"

    def make_ipa(self, *extra):
        with zipfile.ZipFile(self.ipa, "w") as z:
            z.writestr("Payload/", b"")
            z.writestr("Payload/Demo App.app/Info.plist", b"test")
            exe = zipfile.ZipInfo("Payload/Demo App.app/Demo App")
            exe.external_attr = (stat.S_IFREG | 0o755) << 16
            z.writestr(exe, b"binary")
            z.writestr("iTunesMetadata.plist", b"metadata")
            for name in extra:
                z.writestr(name, b"x")

    def test_signed_payload_roundtrip(self):
        self.make_ipa("Payload/Demo App.app/PlugIns/Widget.appex/Info.plist")
        source_bytes = self.ipa.read_bytes()
        app = archive.unpack(self.ipa, self.root)
        self.assertEqual(app, self.root / "Payload" / "Demo App.app")
        self.assertFalse((self.root / "iTunesMetadata.plist").exists())
        (app / "embedded.mobileprovision").write_bytes(b"new")
        archive.pack(app, self.output)
        with zipfile.ZipFile(self.output) as signed:
            self.assertEqual(signed.read("Payload/Demo App.app/embedded.mobileprovision"), b"new")
            self.assertEqual(signed.read("Payload/Demo App.app/PlugIns/Widget.appex/Info.plist"), b"x")
            executable = signed.getinfo("Payload/Demo App.app/Demo App")
            self.assertEqual((executable.external_attr >> 16) & 0o777, 0o755)
            self.assertNotIn("iTunesMetadata.plist", signed.namelist())
        self.assertEqual(self.ipa.read_bytes(), source_bytes)
        with self.assertRaises(Error) as raised:
            archive.pack(app, self.ipa)
        self.assertEqual(raised.exception.code, "OUTPUT_EXISTS")
        self.assertEqual(self.ipa.read_bytes(), source_bytes)

    def test_unsafe_entries_refused_before_extraction(self):
        symlink = zipfile.ZipInfo("Payload/Demo App.app/link")
        symlink.external_attr = (stat.S_IFLNK | 0o777) << 16
        for entry in (
            "Payload/../../escape",
            "/tmp/absolute",
            "Payload\\..\\bad",
            "Payload/Demo App.app/info.plist",
            "Payload/./hidden",
            symlink,
        ):
            with self.subTest(entry=entry):
                self.make_ipa(entry)
                with self.assertRaises(Error) as raised:
                    archive.unpack(self.ipa, self.root)
                self.assertEqual(raised.exception.code, "IPA_UNSAFE")
                self.assertEqual(list(self.root.iterdir()), [])

    def test_rejects_expansion_and_entry_overflow(self):
        self.make_ipa()
        for attr in ("MAX_ENTRIES", "MAX_EXPANDED"):
            with patch.object(archive, attr, 1), self.assertRaises(Error) as raised:
                archive.unpack(self.ipa, self.root)
            self.assertEqual(raised.exception.code, "IPA_TOO_LARGE")
            self.assertEqual(list(self.root.iterdir()), [])

    def test_ambiguous_payload_rejected(self):
        self.make_ipa("Payload/Other.app/Info.plist")
        with self.assertRaises(Error) as raised:
            archive.unpack(self.ipa, self.root)
        self.assertEqual(raised.exception.code, "IPA_INVALID")

    def test_bad_archive_has_stable_error(self):
        self.ipa.write_bytes(b"not a zip")
        with self.assertRaises(Error) as raised:
            archive.unpack(self.ipa, self.root)
        self.assertEqual(raised.exception.exit_code, 5)
        self.assertEqual(raised.exception.stage, "inspect")

    def test_pack_error_leaves_no_partial_output(self):
        self.make_ipa()
        app = archive.unpack(self.ipa, self.root)
        (app / "link").symlink_to(self.ipa)
        with self.assertRaises(Error) as raised:
            archive.pack(app, self.output)
        self.assertEqual(raised.exception.stage, "sign")
        self.assertFalse(self.output.exists())
