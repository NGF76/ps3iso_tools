"""Tests for extraction planning and writing, independent of the readers."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from ps3iso.errors import ExtractionError
from ps3iso.extract import Options, build_plan, extract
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


if __name__ == "__main__":
    unittest.main()
