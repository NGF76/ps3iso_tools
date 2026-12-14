"""Optional integration test against `udfkit`'s independent UDF 2.50 writer.

`udfkit` is not a dependency of ps3iso.  When it is installed, this test builds
a Blu-ray style UDF 2.50 image (physical partition + metadata partition) with a
completely separate implementation and checks that ps3iso extracts it exactly.

Run it with, for example:

    PYTHONPATH=src python -m unittest tests.test_udfkit_integration -v
"""

from __future__ import annotations

import importlib.util
import shutil
import tempfile
import unittest
from pathlib import Path

from ps3iso.extract import Options, extract
from ps3iso.filesystem import open_filesystem
from ps3iso.image import ImageReader, detect_signatures

from tests.udf_builder import _param_sfo

HAS_UDFKIT = importlib.util.find_spec("udfkit") is not None


@unittest.skipUnless(HAS_UDFKIT, "udfkit is not installed")
class UdfkitIntegrationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _build_source(self) -> Path:
        src = self.tmp / "source"
        (src / "BDMV/STREAM").mkdir(parents=True)
        (src / "PS3_GAME/USRDIR").mkdir(parents=True)
        (src / "BDMV/index.bdmv").write_bytes(b"INDX0200" + bytes(range(256)) * 2)
        (src / "BDMV/STREAM/00000.m2ts").write_bytes(
            bytes((i * 17 + 3) & 0xFF for i in range(50000))
        )
        (src / "PS3_GAME/PARAM.SFO").write_bytes(
            _param_sfo("Integration Game", "BLUS99999")
        )
        (src / "PS3_GAME/USRDIR/data.bin").write_bytes(
            bytes((i * 91 + 7) & 0xFF for i in range(12345))
        )
        (src / "PS3_GAME/USRDIR/café.txt").write_text(
            "unicode name\n", encoding="utf-8"
        )
        (src / "PS3_DISC.SFB").write_bytes(b"SFB0")
        return src

    def _make_image(self):
        from udfkit import bluray

        src = self._build_source()
        image = self.tmp / "bluray.iso"
        bluray.write_image(
            str(src), str(image), "PS3TEST", udf_label="PS3TEST"
        )
        return src, image

    def test_extract_udfkit_image(self):
        src, image = self._make_image()

        fs = open_filesystem(str(image))
        try:
            self.assertEqual(fs.describe()["revision"], "2.50")
            self.assertTrue(fs.describe()["metadata_partition"])
            self.assertEqual(
                fs.read_all(fs.lookup("PS3_GAME/USRDIR/café.txt")),
                "unicode name\n".encode("utf-8"),
            )
        finally:
            fs.close()

        output = self.tmp / "output"
        result = extract(
            str(image), str(output), options=Options(verify=True, progress=False)
        )
        self.assertEqual(result.title, "Integration Game")
        self.assertEqual(result.title_id, "BLUS99999")
        self.assertEqual(
            result.files, len([p for p in src.rglob("*") if p.is_file()])
        )

        # The independently written image has the same tree and bytes.
        for path in src.rglob("*"):
            if path.is_dir():
                self.assertTrue((output / path.relative_to(src)).is_dir())
            else:
                self.assertEqual(
                    (output / path.relative_to(src)).read_bytes(),
                    path.read_bytes(),
                    str(path.relative_to(src)),
                )

    def test_hybrid_dvd_image(self):
        from udfkit import dvd

        src = self.tmp / "dvd-source"
        (src / "VIDEO_TS").mkdir(parents=True)
        (src / "VIDEO_TS/VIDEO_TS.IFO").write_bytes(b"DVDVIDEO-VMG")
        (src / "VIDEO_TS/VIDEO_TS.BUP").write_bytes(b"backup")
        (src / "README.TXT").write_bytes(b"hybrid image\n")

        image = self.tmp / "dvd.iso"
        dvd.write_image(str(src), str(image), "DVDTEST")

        reader = ImageReader(str(image))
        try:
            signatures = detect_signatures(reader)
        finally:
            reader.close()
        self.assertTrue(signatures["udf"])
        self.assertTrue(signatures["iso"])

        # auto prefers UDF, and forcing ISO9660 must produce the same files.
        for name, filesystem in (
            ("udf-default", "auto"),
            ("iso-forced", "iso9660"),
        ):
            output = self.tmp / name
            extract(
                str(image),
                str(output),
                filesystem=filesystem,
                options=Options(progress=False),
            )
            for path in src.rglob("*"):
                if path.is_file():
                    self.assertEqual(
                        (output / path.relative_to(src)).read_bytes(),
                        path.read_bytes(),
                        "%s: %s" % (filesystem, path.relative_to(src)),
                    )

    def test_metadata_mirror_fallback(self):
        from udfkit import bluray

        src, image = self._make_image()
        # Destroy the primary metadata file entry; the mirror must be used.
        with open(image, "r+b") as handle:
            handle.seek(bluray.PARTITION_START * bluray.SECTOR)
            handle.write(b"\x00" * bluray.SECTOR)

        output = self.tmp / "mirror-output"
        result = extract(
            str(image), str(output), options=Options(verify=True, progress=False)
        )
        self.assertTrue(
            any("using mirror" in warning for warning in result.warnings),
            result.warnings,
        )
        for path in src.rglob("*"):
            if path.is_file():
                self.assertEqual(
                    (output / path.relative_to(src)).read_bytes(),
                    path.read_bytes(),
                    str(path.relative_to(src)),
                )


if __name__ == "__main__":
    unittest.main()
