"""Tests for extraction planning and writing, independent of the readers."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import ps3iso.extract as extract_module
from ps3iso.errors import CorruptImageError, ExtractionError, ImageError
from ps3iso.extract import (
    Options,
    build_plan,
    extract,
    resolve_verify_targets,
    verify_image,
    verify_manifest,
)
from ps3iso.filesystem import Filesystem, Node, Segment


class FakeFS(Filesystem):
    def __init__(self):
        super().__init__()
        self.fs_type = "fake"
        self.volume_label = "FAKE"
        self.root = Node("", "dir")
        self._children = {}
        self._segments = {}
        self._register()

    def _add(self, parent, node, children=()):
        self._children.setdefault(id(parent), []).append(node)
        self._children.setdefault(id(node), [])
        for child in children:
            self._children[id(node)].append(child)
        return node

    def _register(self):
        sub = self._add(self.root, Node("sub", "dir"))
        data = self._add(sub, Node("data.bin", "file", size=13, inode=("file", 1)))
        self._add(sub, Node("empty.bin", "file", size=0, inode=("file", 2)))
        self._add(
            sub,
            Node(
                "hardlink.bin",
                "file",
                size=13,
                inode=("file", 1),
            ),
        )
        self._add(
            sub,
            Node("link", "symlink", link_target="data.bin"),
        )
        self._add(
            sub,
            Node("unsafe", "symlink", link_target="/etc/passwd"),
        )
        self._segments[id(data)] = [
            Segment(0, 5, b"hello"),
            Segment(5, 3, None),
            Segment(8, 5, b"world"),
        ]
        hardlink = self._children[id(sub)][2]
        self._segments[id(hardlink)] = self._segments[id(data)]

    def children(self, node):
        return self._children.get(id(node), [])

    def iter_segments(self, node, chunk_size=1024 * 1024):
        yield from self._segments.get(id(node), [])


class FlakyFS(FakeFS):
    """Fails the first read of data.bin once, as a transient I/O error."""

    def __init__(self):
        super().__init__()
        self.failures = 0

    def iter_segments(self, node, chunk_size=1024 * 1024):
        if node.name == "data.bin" and self.failures == 0:
            self.failures += 1
            raise OSError("transient read error")
        yield from super().iter_segments(node, chunk_size=chunk_size)


class BrokenFS(FakeFS):
    """Always fails when reading data.bin."""

    def iter_segments(self, node, chunk_size=1024 * 1024):
        if node.name == "data.bin":
            raise OSError("permanent read error")
        yield from super().iter_segments(node, chunk_size=chunk_size)


class CorruptFS(FakeFS):
    """Raises deterministic corruption errors when reading data.bin."""

    def __init__(self):
        super().__init__()
        self.attempts = 0

    def iter_segments(self, node, chunk_size=1024 * 1024):
        if node.name == "data.bin":
            self.attempts += 1
            raise CorruptImageError("bad file data")
        yield from super().iter_segments(node, chunk_size=chunk_size)


class ExtractionEngineTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.fs = FakeFS()

    def tearDown(self):
        self._tmp.cleanup()

    def test_holes_hardlinks_and_symlinks(self):
        output = self.tmp / "out"
        self.assertEqual(
            self.fs.read_all(self.fs.lookup("sub/data.bin")),
            b"hello\x00\x00\x00world",
        )
        result = extract(
            "fake.iso",
            str(output),
            fs=self.fs,
            options=Options(progress=False, symlinks=True, jobs=3),
        )
        self.assertEqual(result.files, 3)
        self.assertEqual(result.symlinks, 1)
        self.assertEqual(result.skipped, 1)
        self.assertEqual(
            (output / "sub/data.bin").read_bytes(), b"hello\x00\x00\x00world"
        )
        self.assertEqual((output / "sub/empty.bin").read_bytes(), b"")
        self.assertEqual(
            (output / "sub/hardlink.bin").read_bytes(),
            b"hello\x00\x00\x00world",
        )
        self.assertEqual(
            os.stat(output / "sub/data.bin").st_ino,
            os.stat(output / "sub/hardlink.bin").st_ino,
        )
        self.assertTrue((output / "sub/link").is_symlink())
        self.assertEqual(os.readlink(output / "sub/link"), "data.bin")
        self.assertFalse(os.path.lexists(output / "sub/unsafe"))

    def test_symlinks_are_skipped_by_default(self):
        output = self.tmp / "out"
        result = extract(
            "fake.iso", str(output), fs=self.fs, options=Options(progress=False)
        )
        self.assertEqual(result.symlinks, 0)
        self.assertEqual(result.skipped, 2)
        self.assertFalse(os.path.lexists(output / "sub/link"))

    def test_permissions_protect_existing_symlink_in_continue_mode(self):
        output = self.tmp / "out"
        output.mkdir()
        outside = self.tmp / "outside"
        outside.mkdir()
        (output / "sub").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ExtractionError):
            extract(
                "fake.iso",
                str(output),
                fs=self.fs,
                options=Options(progress=False, continue_=True),
            )
        self.assertFalse((outside / "data.bin").exists())

    def test_directory_cycle_is_stopped(self):
        loop = self.fs._add(self.fs.root, Node("loop", "dir"))
        self.fs._children[id(loop)].append(loop)
        plan = build_plan(self.fs, Options(progress=False))
        self.assertTrue(
            any("loop" in warning for warning in plan.warnings), plan.warnings
        )
        self.assertFalse(any(entry.path.startswith("loop/loop") for entry in plan.entries))

    def test_deep_tree_walk_and_plan_do_not_recurse(self):
        deep = FakeFS()
        parent = deep.root
        for index in range(600):
            parent = deep._add(parent, Node("d%03d" % index, "dir"))
        visited = list(deep.walk())
        self.assertGreater(len(visited), 10)
        self.assertTrue(
            any("too deep" in warning for warning in deep.warnings),
            deep.warnings,
        )
        plan = build_plan(deep, Options(progress=False))
        self.assertTrue(
            any("too deep" in warning for warning in plan.warnings),
            plan.warnings,
        )

    def test_warnings_are_deduplicated_and_bounded(self):
        self.fs.warn("same warning")
        self.fs.warn("same warning")
        self.assertEqual(self.fs.warnings.count("same warning"), 1)
        for index in range(1200):
            self.fs.warn("warning %d" % index)
        self.assertLessEqual(len(self.fs.warnings), 1000)

    def test_corrupt_image_error_is_not_retried(self):
        fs = CorruptFS()
        output = self.tmp / "corrupt-out"
        with self.assertRaises(CorruptImageError):
            extract(
                "fake.iso",
                str(output),
                fs=fs,
                options=Options(progress=False, retries=3, jobs=1),
            )
        self.assertEqual(fs.attempts, 1)
        self.assertFalse(output.exists())

    def test_verify_manifest_hashes_unique_inodes_in_parallel(self):
        output = self.tmp / "verify-parallel"
        manifest = self.tmp / "verify-parallel.json"
        extract(
            "fake.iso",
            str(output),
            fs=self.fs,
            options=Options(progress=False, manifest=str(manifest)),
        )
        calls = []
        original = extract_module._hash_file

        def counting(path):
            calls.append(Path(path))
            return original(path)

        with mock.patch(
            "ps3iso.extract._hash_file", side_effect=counting
        ):
            check = verify_manifest(output, manifest, workers=2)
        self.assertTrue(check.ok, check.errors)
        # data.bin and hardlink.bin share an inode, so only two unique files
        # (data.bin and empty.bin) need hashing.
        self.assertEqual(len(calls), 2)

    def test_include_extracts_only_matching_files(self):
        output = self.tmp / "selected"
        result = extract(
            "fake.iso",
            str(output),
            fs=self.fs,
            options=Options(
                progress=False,
                include=["sub/data.bin"],
                symlinks=True,
            ),
        )
        self.assertEqual(result.files, 1)
        self.assertEqual(result.dirs, 1)
        self.assertEqual(result.symlinks, 0)
        self.assertEqual(result.total_bytes, 13)
        self.assertTrue((output / "sub/data.bin").is_file())
        self.assertFalse((output / "sub/empty.bin").exists())
        self.assertFalse((output / "sub/hardlink.bin").exists())
        self.assertFalse((output / "sub/link").exists())

    def test_include_basename_glob_and_exclude(self):
        plan = build_plan(
            self.fs,
            Options(progress=False, include=["*.bin"], exclude=["hardlink.bin"]),
        )
        paths = {entry.path for entry in plan.entries}
        self.assertEqual(
            paths, {"sub/data.bin", "sub/empty.bin"}
        )
        self.assertIn("sub", [path for path, _mtime in plan.directories])

    def test_exclude_directory_skips_its_subtree(self):
        output = self.tmp / "excluded"
        result = extract(
            "fake.iso",
            str(output),
            fs=self.fs,
            options=Options(progress=False, exclude=["sub"]),
        )
        self.assertEqual(result.files, 0)
        self.assertEqual(result.dirs, 0)
        self.assertEqual(result.skipped, 1)
        self.assertEqual(list(output.iterdir()), [])

    def test_manifest_round_trip_and_tamper_detection(self):
        output = self.tmp / "manifest-out"
        manifest = self.tmp / "manifest.json"
        result = extract(
            "fake.iso",
            str(output),
            fs=self.fs,
            options=Options(
                progress=False,
                symlinks=True,
                manifest=str(manifest),
            ),
        )
        self.assertEqual(result.manifest, manifest)
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertEqual(payload["format"], "ps3iso-manifest")
        self.assertEqual(payload["summary"]["files"], 3)
        by_path = {entry["path"]: entry for entry in payload["entries"]}
        expected = hashlib.sha256(b"hello\x00\x00\x00world").hexdigest()
        self.assertEqual(by_path["sub/data.bin"]["sha256"], expected)
        self.assertEqual(by_path["sub/hardlink.bin"]["sha256"], expected)
        self.assertEqual(by_path["sub/link"]["target"], "data.bin")

        check = verify_manifest(output, manifest)
        self.assertTrue(check.ok, check.errors)
        self.assertEqual(check.files, 3)
        self.assertEqual(check.symlinks, 1)
        self.assertEqual(check.dirs, 1)

        # Same size, different content: only the hash check catches this.
        (output / "sub/data.bin").write_bytes(b"HELLO\x00\x00\x00WORLD")
        self.assertTrue(verify_manifest(output, manifest, quick=True).ok)
        failed = verify_manifest(output, manifest)
        self.assertFalse(failed.ok)
        self.assertTrue(
            any("checksum mismatch" in error for error in failed.errors),
            failed.errors,
        )

    def test_verify_image_round_trip_and_parallel_dedupe(self):
        image = self.tmp / "fake.iso"
        image.write_bytes(b"fake image placeholder")
        output = self.tmp / "verify-image-out"
        extract(
            str(image),
            str(output),
            fs=self.fs,
            options=Options(progress=False, symlinks=True, jobs=1),
        )
        with mock.patch(
            "ps3iso.filesystem.open_filesystem", return_value=self.fs
        ):
            check = verify_image(output, image, workers=2)
        self.assertTrue(check.ok, check.errors)
        self.assertEqual(check.image, image)
        self.assertEqual(check.files, 3)
        self.assertEqual(check.dirs, 1)
        self.assertEqual(check.symlinks, 1)

        calls = {"file": 0, "image": 0}
        original_file = extract_module._hash_file
        original_image = extract_module._hash_image_data

        def count_file(path):
            calls["file"] += 1
            return original_file(path)

        def count_image(fs, node):
            calls["image"] += 1
            return original_image(fs, node)

        with mock.patch(
            "ps3iso.filesystem.open_filesystem", return_value=self.fs
        ), mock.patch(
            "ps3iso.extract._hash_file", side_effect=count_file
        ), mock.patch(
            "ps3iso.extract._hash_image_data", side_effect=count_image
        ):
            check = verify_image(output, image, workers=2)
        self.assertTrue(check.ok, check.errors)
        # data.bin and hardlink.bin share an image source and disk inode;
        # only data.bin and empty.bin need hashing on either side.
        self.assertEqual(calls, {"file": 2, "image": 2})

        # Same size, different content is caught by the hash.
        (output / "sub/data.bin").write_bytes(b"HELLO\x00\x00\x00WORLD")
        with mock.patch(
            "ps3iso.filesystem.open_filesystem", return_value=self.fs
        ):
            self.assertTrue(
                verify_image(output, image, quick=True, workers=2).ok
            )
            failed = verify_image(output, image, workers=2)
        self.assertFalse(failed.ok)
        self.assertTrue(
            any("checksum mismatch" in error for error in failed.errors),
            failed.errors,
        )

    def test_verify_image_reports_missing_and_extra_entries(self):
        image = self.tmp / "fake-strict.iso"
        image.write_bytes(b"fake image placeholder")
        output = self.tmp / "verify-image-strict"
        extract(
            str(image),
            str(output),
            fs=self.fs,
            options=Options(progress=False, symlinks=True, jobs=1),
        )
        (output / "extra.txt").write_text("extra", encoding="utf-8")
        with mock.patch(
            "ps3iso.filesystem.open_filesystem", return_value=self.fs
        ):
            check = verify_image(output, image, quick=True, workers=1)
            self.assertTrue(check.ok, check.errors)
            self.assertEqual(check.extra, 1)
            strict = verify_image(
                output, image, quick=True, strict=True, workers=1
            )
            self.assertFalse(strict.ok)
            self.assertTrue(
                any("not present in the image" in error for error in strict.errors),
                strict.errors,
            )
            (output / "sub/empty.bin").unlink()
            missing = verify_image(output, image, quick=True, workers=1)
            self.assertFalse(missing.ok)
            self.assertTrue(
                any(
                    "missing file: sub/empty.bin" in error
                    for error in missing.errors
                ),
                missing.errors,
            )

    def test_manifest_strict_reports_extra_files(self):
        output = self.tmp / "strict-out"
        manifest = self.tmp / "strict.json"
        extract(
            "fake.iso",
            str(output),
            fs=self.fs,
            options=Options(progress=False, manifest=str(manifest)),
        )
        (output / "extra.txt").write_text("extra", encoding="utf-8")
        self.assertTrue(verify_manifest(output, manifest).ok)
        strict = verify_manifest(output, manifest, strict=True)
        self.assertFalse(strict.ok)
        self.assertTrue(any("not listed" in error for error in strict.errors))

    def test_transient_read_error_is_retried(self):
        output = self.tmp / "retry-out"
        result = extract(
            "fake.iso",
            str(output),
            fs=FlakyFS(),
            options=Options(progress=False, retries=1, jobs=1),
        )
        self.assertEqual(result.failed, 0)
        self.assertEqual(
            (output / "sub/data.bin").read_bytes(),
            b"hello\x00\x00\x00world",
        )

    def test_skip_errors_keeps_going(self):
        output = self.tmp / "skip-out"
        result = extract(
            "fake.iso",
            str(output),
            fs=BrokenFS(),
            options=Options(
                progress=False,
                retries=0,
                jobs=1,
                skip_errors=True,
            ),
        )
        self.assertEqual(result.failed, 2)
        self.assertTrue(
            any("data.bin" in message for message in result.failures),
            result.failures,
        )
        self.assertTrue((output / "sub/empty.bin").is_file())

    def test_skip_errors_raises_without_the_flag(self):
        output = self.tmp / "no-skip-out"
        with self.assertRaises(OSError):
            extract(
                "fake.iso",
                str(output),
                fs=BrokenFS(),
                options=Options(progress=False, retries=0, jobs=1),
            )
        self.assertFalse(output.exists())


class VerifyTargetTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_auto_discovers_image_and_extracted_folder(self):
        image = self.tmp / "game.iso"
        image.write_bytes(b"placeholder")
        output = self.tmp / "game"
        (output / "PS3_GAME").mkdir(parents=True)
        self.assertEqual(resolve_verify_targets(self.tmp), (output, image))
        self.assertEqual(resolve_verify_targets(image), (output, image))
        self.assertEqual(resolve_verify_targets(output), (output, image))

        # A custom-named extracted folder inside the selected folder.
        (output / "PS3_GAME").rmdir()
        output.rmdir()
        custom = self.tmp / "Backup"
        (custom / "PS3_GAME").mkdir(parents=True)
        self.assertEqual(resolve_verify_targets(self.tmp), (custom, image))

    def test_in_place_and_explicit_options(self):
        in_place = self.tmp / "disc"
        in_place.mkdir()
        image = in_place / "disc.iso"
        image.write_bytes(b"placeholder")
        (in_place / "PS3_GAME").mkdir()
        self.assertEqual(resolve_verify_targets(in_place), (in_place, image))
        self.assertEqual(resolve_verify_targets(image), (in_place, image))
        explicit = self.tmp / "explicit"
        self.assertEqual(
            resolve_verify_targets(explicit, image), (explicit, image)
        )

    def test_ambiguous_and_missing_targets(self):
        one = self.tmp / "one.iso"
        one.write_bytes(b"placeholder")
        two = self.tmp / "two.iso"
        two.write_bytes(b"placeholder")
        with self.assertRaises(ImageError) as caught:
            resolve_verify_targets(self.tmp)
        self.assertIn("multiple images", str(caught.exception))

        # One image has a matching extracted folder: pick it deterministically.
        (self.tmp / "one" / "PS3_GAME").mkdir(parents=True)
        self.assertEqual(
            resolve_verify_targets(self.tmp), (self.tmp / "one", one)
        )

        # Multiple custom extracted folders are ambiguous.
        (self.tmp / "one" / "PS3_GAME").rmdir()
        (self.tmp / "one").rmdir()
        one.unlink()
        two.unlink()
        image = self.tmp / "game.iso"
        image.write_bytes(b"placeholder")
        (self.tmp / "A" / "PS3_GAME").mkdir(parents=True)
        (self.tmp / "B" / "PS3_GAME").mkdir(parents=True)
        with self.assertRaises(ExtractionError) as caught:
            resolve_verify_targets(self.tmp)
        self.assertIn("multiple extracted folders", str(caught.exception))

        with self.assertRaises(ExtractionError):
            resolve_verify_targets(self.tmp / "missing")


if __name__ == "__main__":
    unittest.main()
