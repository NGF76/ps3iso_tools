"""Tests for the ISO9660/Joliet backend and extraction."""

from __future__ import annotations

import hashlib
import os
import tempfile
import unittest
from pathlib import Path

from ps3iso.errors import CorruptImageError, ExtractionError
from ps3iso.extract import Options, extract
from ps3iso.filesystem import open_filesystem
from ps3iso.iso9660 import IsoVolume
from ps3iso.image import ImageReader

from tests.iso_builder import build_ps3_iso


DATA = bytes((i * 73 + 11) & 0xFF for i in range(10000))


class Iso9660Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.tmp = Path(cls._tmp.name)
        cls.iso = cls.tmp / "game.iso"
        cls.iso.write_bytes(build_ps3_iso())

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_signatures_and_volume(self):
        image = ImageReader(str(self.iso))
        self.addCleanup(image.close)
        fs = IsoVolume(image)
        self.assertEqual(fs.fs_type, "ISO9660 (Joliet)")
        self.assertTrue(fs.joliet)
        self.assertEqual(fs.volume_label, "PS3VOLUME")
        self.assertEqual(fs.block_size, 2048)

    def test_listing_and_data(self):
        fs = open_filesystem(str(self.iso))
        self.addCleanup(fs.close)
        names = [node.name for node in fs.children(fs.root)]
        self.assertEqual(sorted(names), ["PS3_DISC.SFB", "PS3_GAME", "PS3_UPDATE"])

        node = fs.lookup("PS3_GAME/USRDIR/café.txt")
        self.assertIsNotNone(node)
        self.assertEqual(fs.read_all(node), "unicode name\n".encode("utf-8"))

        data_node = fs.lookup("PS3_GAME/USRDIR/data.bin")
        payload = fs.read_all(data_node)
        self.assertEqual(len(payload), 10000)
        self.assertEqual(
            hashlib.sha256(payload).hexdigest(), hashlib.sha256(DATA).hexdigest()
        )

        empty = fs.lookup("PS3_GAME/USRDIR/empty.bin")
        self.assertEqual(fs.read_all(empty), b"")

    def test_extract(self):
        output = self.tmp / "extracted-iso"
        result = extract(
            str(self.iso),
            str(output),
            options=Options(verify=True, progress=False),
        )
        self.assertEqual(result.files, 8)
        self.assertEqual(result.title, "Test Game")
        self.assertEqual(result.title_id, "BCUS00001")
        self.assertEqual(result.filesystem, "ISO9660 (Joliet)")
        self.assertEqual((output / "PS3_DISC.SFB").read_bytes(), b"SFB")
        self.assertEqual((output / "PS3_GAME/USRDIR/data.bin").read_bytes(), DATA)
        self.assertTrue((output / "PS3_GAME/USRDIR/café.txt").exists())

    def test_extract_refuses_existing_output(self):
        output = self.tmp / "already-there"
        output.mkdir()
        with self.assertRaises(ExtractionError):
            extract(str(self.iso), str(output), options=Options(progress=False))

    def test_force_and_continue(self):
        output = self.tmp / "forced"
        first = extract(
            str(self.iso), str(output), options=Options(progress=False)
        )
        self.assertEqual(first.files, 8)
        # Remove one file and resume.
        (output / "PS3_DISC.SFB").unlink()
        extract(
            str(self.iso),
            str(output),
            options=Options(continue_=True, progress=False),
        )
        self.assertEqual((output / "PS3_DISC.SFB").read_bytes(), b"SFB")
        # Force replaces the whole directory.
        (output / "stale.txt").write_text("stale")
        extract(
            str(self.iso),
            str(output),
            options=Options(force=True, progress=False),
        )
        self.assertFalse((output / "stale.txt").exists())

    def test_force_refuses_to_replace_image_parent(self):
        from ps3iso.errors import UsageError

        with self.assertRaises(UsageError):
            extract(
                str(self.iso),
                str(self.tmp),
                options=Options(force=True, progress=False),
            )

    def test_corrupt_extents_raise_instead_of_zero_filling(self):
        fs = open_filesystem(str(self.iso))
        self.addCleanup(fs.close)
        node = fs.lookup("PS3_GAME/USRDIR/data.bin")
        node.extents[0].lba = fs.image.size // fs.block_size + 100
        with self.assertRaises(CorruptImageError) as caught:
            list(fs.iter_segments(node, chunk_size=1024))
        self.assertIn("beyond the image", str(caught.exception))

        fs2 = open_filesystem(str(self.iso))
        self.addCleanup(fs2.close)
        short = fs2.lookup("PS3_GAME/USRDIR/data.bin")
        short.size += 4096
        with self.assertRaises(CorruptImageError) as caught:
            list(fs2.iter_segments(short, chunk_size=1024))
        self.assertIn("shorter than its declared size", str(caught.exception))

    def test_split_image(self):
        data = build_ps3_iso()
        base = self.tmp / "split.iso"
        half = len(data) // 2
        (self.tmp / "split.iso.0").write_bytes(data[:half])
        (self.tmp / "split.iso.1").write_bytes(data[half:])

        image = ImageReader(str(base))
        self.addCleanup(image.close)
        self.assertEqual(image.size, len(data))
        self.assertEqual(image.part_count, 2)
        fs = open_filesystem(str(base))
        self.addCleanup(fs.close)
        self.assertEqual(fs.read_all(fs.lookup("PS3_DISC.SFB")), b"SFB")

        output = self.tmp / "split-out"
        extract(str(base), str(output), options=Options(progress=False))
        self.assertTrue((output / "PS3_GAME/PARAM.SFO").is_file())

    def test_missing_split_part(self):
        from ps3iso.errors import ImageError

        (self.tmp / "broken.iso.0").write_bytes(b"\x00" * 4096)
        (self.tmp / "broken.iso.2").write_bytes(b"\x00" * 4096)
        with self.assertRaises(ImageError):
            ImageReader(str(self.tmp / "broken.iso"))


if __name__ == "__main__":
    unittest.main()
