"""Tests for image discovery, detection and error handling."""

from __future__ import annotations

import random
import tempfile
import unittest
from pathlib import Path

from ps3iso import image as image_module
from ps3iso.errors import EncryptedImageError, ImageError, NotFilesystemError
from ps3iso.filesystem import open_filesystem
from ps3iso.image import ImageReader, discover_parts, resolve_image_path

from tests.iso_builder import build_ps3_iso


class ImageTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_encrypted_looking_image_has_clear_error(self):
        path = self.tmp / "encrypted.bin"
        rng = random.Random(1234)
        path.write_bytes(rng.randbytes(1024 * 1024))
        with self.assertRaises(EncryptedImageError) as caught:
            open_filesystem(str(path))
        self.assertIn("looks encrypted", str(caught.exception))

    def test_zero_filled_image_is_not_ps3(self):
        path = self.tmp / "blank.bin"
        path.write_bytes(b"\x00" * (1024 * 1024))
        with self.assertRaises(NotFilesystemError) as caught:
            open_filesystem(str(path))
        self.assertNotIn("looks encrypted", str(caught.exception))

    def test_too_small_image(self):
        path = self.tmp / "tiny.bin"
        path.write_bytes(b"\x00" * 4096)
        with self.assertRaises(ImageError):
            ImageReader(str(path))

    def test_directory_is_rejected(self):
        with self.assertRaises(ImageError):
            discover_parts(str(self.tmp))

    def test_part_discovery_forms(self):
        data = b"x" * 1000
        (self.tmp / "zero.iso.0").write_bytes(data)
        (self.tmp / "zero.iso.1").write_bytes(data)
        parts = discover_parts(str(self.tmp / "zero.iso.0"))
        self.assertEqual([part.name for part in parts], ["zero.iso.0", "zero.iso.1"])

        (self.tmp / "seven.iso.001").write_bytes(data)
        (self.tmp / "seven.iso.002").write_bytes(data)
        parts = discover_parts(str(self.tmp / "seven.iso"))
        self.assertEqual(
            [part.name for part in parts], ["seven.iso.001", "seven.iso.002"]
        )

    def test_directory_input_finds_single_image(self):
        iso = self.tmp / "game.iso"
        iso.write_bytes(build_ps3_iso())
        self.assertEqual(resolve_image_path(str(self.tmp)), str(iso))

    def test_directory_input_finds_split_set(self):
        (self.tmp / "game.iso.0").write_bytes(b"x" * 100)
        (self.tmp / "game.iso.1").write_bytes(b"x" * 100)
        self.assertEqual(
            resolve_image_path(str(self.tmp)), str(self.tmp / "game.iso")
        )
        parts = discover_parts(str(self.tmp))
        self.assertEqual(
            [part.name for part in parts], ["game.iso.0", "game.iso.1"]
        )

    def test_directory_input_rejects_empty_and_ambiguous(self):
        with self.assertRaises(ImageError):
            resolve_image_path(str(self.tmp))
        (self.tmp / "one.iso").write_bytes(b"x" * 100)
        (self.tmp / "two.iso").write_bytes(b"x" * 100)
        with self.assertRaises(ImageError) as caught:
            resolve_image_path(str(self.tmp))
        self.assertIn("multiple images", str(caught.exception))

    def test_duplicate_split_part_numbers_are_rejected(self):
        (self.tmp / "dupe.iso.0").write_bytes(b"x" * 100)
        (self.tmp / "dupe.iso.00").write_bytes(b"x" * 100)
        with self.assertRaises(ImageError) as caught:
            discover_parts(str(self.tmp / "dupe.iso.0"))
        self.assertIn("multiple split image parts", str(caught.exception))

    def test_empty_split_part_is_rejected_and_closes_files(self):
        (self.tmp / "empty.iso.0").write_bytes(b"x" * 4096)
        (self.tmp / "empty.iso.1").write_bytes(b"")
        fd_dir = Path("/proc/self/fd")
        before = len(list(fd_dir.iterdir())) if fd_dir.is_dir() else None
        with self.assertRaises(ImageError) as caught:
            ImageReader(str(self.tmp / "empty.iso"))
        self.assertIn("split image part is empty", str(caught.exception))
        if before is not None:
            after = len(list(fd_dir.iterdir()))
            self.assertLessEqual(after, before)

    def test_seek_read_fallback_without_pread(self):
        path = self.tmp / "game.iso"
        path.write_bytes(build_ps3_iso())
        original = image_module._PREAD
        image_module._PREAD = None
        try:
            reader = ImageReader(str(path))
            try:
                self.assertEqual(reader.pread(16 * 2048 + 1, 5), b"CD001")
            finally:
                reader.close()
        finally:
            image_module._PREAD = original


if __name__ == "__main__":
    unittest.main()
