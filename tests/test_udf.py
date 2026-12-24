"""Tests for the UDF 2.50 reader and the extraction engine."""

from __future__ import annotations

import hashlib
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from ps3iso.errors import CorruptImageError
from ps3iso.extract import Options, extract, verify_image
from ps3iso.filesystem import open_filesystem
from ps3iso.image import ImageReader
from ps3iso.udf import UdfVolume

from tests.udf_builder import (
    UdfImageBuilder,
    build_ps3_udf,
    directory,
    file,
    symlink,
)


DATA = bytes((i * 73 + 11) & 0xFF for i in range(10000))


class UdfTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.tmp = Path(cls._tmp.name)
        cls.iso = cls.tmp / "udf-game.iso"
        cls.iso.write_bytes(build_ps3_udf())

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_volume_details(self):
        fs = open_filesystem(str(self.iso))
        self.addCleanup(fs.close)
        description = fs.describe()
        self.assertEqual(description["type"], "UDF")
        self.assertEqual(description["revision"], "2.50")
        self.assertEqual(description["block_size"], 2048)
        self.assertEqual(description["volume_label"], "PS3ISO_TEST")
        self.assertTrue(description["metadata_partition"])

    def test_listing_and_multi_extent_data(self):
        fs = open_filesystem(str(self.iso))
        self.addCleanup(fs.close)
        paths = [path for path, _node in fs.walk()]
        self.assertIn("PS3_GAME/PARAM.SFO", paths)
        self.assertIn("PS3_GAME/USRDIR/inline.txt", paths)
        self.assertIn("PS3_GAME/USRDIR/café.txt", paths)

        payload = fs.read_all(fs.lookup("PS3_GAME/USRDIR/data.bin"))
        self.assertEqual(len(payload), 10000)
        self.assertEqual(hashlib.sha1(payload).hexdigest(), hashlib.sha1(DATA).hexdigest())
        self.assertEqual(
            fs.read_all(fs.lookup("PS3_GAME/USRDIR/inline.txt")), b"inline data"
        )
        self.assertEqual(fs.read_all(fs.lookup("PS3_GAME/USRDIR/empty.bin")), b"")

    def test_extract_with_verify(self):
        output = self.tmp / "udf-out"
        result = extract(
            str(self.iso),
            str(output),
            options=Options(verify=True, progress=False),
        )
        self.assertEqual(result.files, 8)
        self.assertEqual(result.title, "Test Game")
        self.assertEqual(result.title_id, "BCUS00001")
        self.assertEqual(result.filesystem, "UDF")
        self.assertEqual((output / "PS3_DISC.SFB").read_bytes(), b"SFB")
        self.assertEqual(
            (output / "PS3_GAME/USRDIR/data.bin").read_bytes(), DATA
        )
        self.assertEqual(
            (output / "PS3_GAME/USRDIR/inline.txt").read_bytes(), b"inline data"
        )

    def test_default_output_name(self):
        # The default output directory is the ISO stem next to the image.
        out = self.tmp / "udf-game"
        if out.exists():
            import shutil

            shutil.rmtree(out)
        extract(str(self.iso), options=Options(progress=False))
        try:
            self.assertTrue((out / "PS3_GAME/PARAM.SFO").is_file())
        finally:
            import shutil

            shutil.rmtree(out, ignore_errors=True)

    def test_corrupt_file_data_raises_instead_of_zero_filling(self):
        fs = open_filesystem(str(self.iso))
        self.addCleanup(fs.close)
        node = fs.lookup("PS3_GAME/USRDIR/data.bin")
        original = fs.read_partition

        def failing_read(part_ref, byte_offset, length, what="data"):
            if what == "file data":
                raise OSError("simulated media error")
            return original(part_ref, byte_offset, length, what)

        fs.read_partition = failing_read
        with self.assertRaises(CorruptImageError) as caught:
            list(fs.iter_segments(node, chunk_size=1024))
        self.assertIn("file data", str(caught.exception))

    def test_declared_size_longer_than_file_data_raises(self):
        fs = open_filesystem(str(self.iso))
        self.addCleanup(fs.close)
        node = fs.lookup("PS3_GAME/USRDIR/data.bin")
        node.fe = replace(node.fe, info_length=node.fe.info_length + 4096)
        with self.assertRaises(CorruptImageError) as caught:
            list(fs.iter_segments(node, chunk_size=1024))
        self.assertIn("shorter than its declared size", str(caught.exception))

        inline = fs.lookup("PS3_GAME/USRDIR/inline.txt")
        inline.fe = replace(inline.fe, info_length=inline.fe.info_length + 100)
        with self.assertRaises(CorruptImageError) as caught:
            list(fs.iter_segments(inline, chunk_size=1024))
        self.assertIn("inline file data", str(caught.exception))

    def test_warnings_are_deduplicated_and_bounded(self):
        fs = open_filesystem(str(self.iso))
        self.addCleanup(fs.close)
        fs.warn("duplicate warning")
        fs.warn("duplicate warning")
        self.assertEqual(fs.warnings.count("duplicate warning"), 1)
        for index in range(1200):
            fs.warn("synthetic warning %d" % index)
        self.assertLessEqual(len(fs.warnings), 1000)

    def test_fragmented_metadata(self):
        path = self.tmp / "fragmented.iso"
        path.write_bytes(build_ps3_udf(fragmented_metadata=True))
        fs = open_filesystem(str(path))
        self.addCleanup(fs.close)
        self.assertEqual(
            fs.read_all(fs.lookup("PS3_GAME/USRDIR/data.bin")), DATA
        )

    def test_split_udf(self):
        data = build_ps3_udf()
        base = self.tmp / "udf-split.iso"
        third = len(data) // 3
        (self.tmp / "udf-split.iso.0").write_bytes(data[:third])
        (self.tmp / "udf-split.iso.1").write_bytes(data[third : 2 * third])
        (self.tmp / "udf-split.iso.2").write_bytes(data[2 * third :])

        fs = open_filesystem(str(base))
        self.addCleanup(fs.close)
        self.assertEqual(fs.read_all(fs.lookup("PS3_DISC.SFB")), b"SFB")

    def test_symlink_policy(self):
        tree = directory(
            "",
            directory(
                "dir",
                file("file.bin", b"payload"),
                symlink("safe", "../dir/file.bin"),
                symlink("unsafe", "/etc/passwd"),
            ),
        )
        path = self.tmp / "symlinks.iso"
        path.write_bytes(UdfImageBuilder(tree).build())

        skipped = self.tmp / "symlink-skipped"
        result = extract(str(path), str(skipped), options=Options(progress=False))
        self.assertEqual(result.symlinks, 0)
        self.assertEqual(result.skipped, 2)
        self.assertFalse(os.path.lexists(skipped / "dir/safe"))

        allowed = self.tmp / "symlink-allowed"
        result = extract(
            str(path),
            str(allowed),
            options=Options(progress=False, symlinks=True),
        )
        self.assertEqual(result.symlinks, 1)
        self.assertEqual(result.skipped, 1)
        self.assertTrue((allowed / "dir/safe").is_symlink())
        self.assertEqual((allowed / "dir/safe").read_text(), "payload")
        self.assertFalse(os.path.lexists(allowed / "dir/unsafe"))

    def test_verify_image_with_symlinks(self):
        tree = directory(
            "",
            directory(
                "dir",
                file("file.bin", b"payload"),
                symlink("safe", "../dir/file.bin"),
                symlink("unsafe", "/etc/passwd"),
            ),
        )
        path = self.tmp / "verify-symlinks.iso"
        path.write_bytes(UdfImageBuilder(tree).build())

        allowed = self.tmp / "verify-symlink-allowed"
        extract(
            str(path),
            str(allowed),
            options=Options(progress=False, symlinks=True),
        )
        check = verify_image(allowed, path)
        self.assertTrue(check.ok, check.errors)
        self.assertEqual(check.symlinks, 1)

        # The default extraction skips symlinks; the folder is still valid.
        skipped = self.tmp / "verify-symlink-skipped"
        extract(str(path), str(skipped), options=Options(progress=False))
        check = verify_image(skipped, path)
        self.assertTrue(check.ok, check.errors)
        self.assertEqual(check.symlinks, 0)

        (allowed / "dir/safe").unlink()
        os.symlink("wrong-target", allowed / "dir/safe")
        broken = verify_image(allowed, path)
        self.assertFalse(broken.ok)
        self.assertTrue(
            any("symlink target mismatch" in error for error in broken.errors),
            broken.errors,
        )


if __name__ == "__main__":
    unittest.main()
