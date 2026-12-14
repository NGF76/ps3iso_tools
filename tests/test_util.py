"""Unit tests for small helpers and the PARAM.SFO parser."""

from __future__ import annotations

import struct
import unittest

from ps3iso.errors import CorruptImageError
from ps3iso.sfo import parse_sfo
from ps3iso.util import (
    crc16_ccitt,
    decode_osta_compressed_unicode,
    sanitize_component,
    tag_checksum_ok,
    unique_name,
)


def build_sfo(fields):
    key_table = bytearray()
    data_table = bytearray()
    entries = []
    for key, value, fmt in fields:
        key_offset = len(key_table)
        key_table += key.encode("ascii") + b"\x00"
        data_offset = len(data_table)
        data_table += value + b"\x00" * (-len(value) % 4)
        entries.append((key_offset, fmt, len(value), len(value), data_offset))
    key_table += b"\x00" * (-len(key_table) % 4)
    header_size = 20 + 16 * len(entries)
    key_start = header_size
    data_start = key_start + len(key_table)
    out = bytearray(b"\x00PSF")
    out += struct.pack("<IIII", 0x00000101, key_start, data_start, len(entries))
    for entry in entries:
        out += struct.pack("<HHIII", *entry)
    out += key_table
    out += data_table
    return bytes(out)


class UtilTests(unittest.TestCase):
    def test_sanitize_path_components(self):
        self.assertEqual(sanitize_component("a/b"), "a_b")
        self.assertEqual(sanitize_component("a\\b"), "a_b")
        self.assertEqual(sanitize_component(".."), "_..")
        self.assertEqual(sanitize_component("."), "_.")
        self.assertEqual(sanitize_component("bad\x00name"), "bad_name")
        self.assertEqual(sanitize_component("tab\there"), "tab_here")
        self.assertEqual(sanitize_component(""), "_")

    def test_sanitize_long_names_are_bytesafe(self):
        name = "é" * 300
        result = sanitize_component(name)
        self.assertLessEqual(len(result.encode("utf-8")), 255)
        self.assertIn("~", result)

    def test_unique_name_is_case_insensitive(self):
        used: set = set()
        self.assertEqual(unique_name("File.txt", used), "File.txt")
        self.assertEqual(unique_name("file.txt", used), "file (2).txt")
        self.assertEqual(unique_name("FILE.TXT", used), "FILE (3).TXT")

    def test_crc_and_tag_checksum(self):
        self.assertEqual(crc16_ccitt(b"123456789"), 0x31C3)
        tag = bytearray(range(16))
        tag[4] = sum(tag[i] for i in range(16) if i != 4) & 0xFF
        self.assertTrue(tag_checksum_ok(bytes(tag)))
        tag[5] ^= 1
        self.assertFalse(tag_checksum_ok(bytes(tag)))

    def test_osta_names(self):
        self.assertEqual(
            decode_osta_compressed_unicode(b"\x08hello"), "hello"
        )
        self.assertEqual(
            decode_osta_compressed_unicode(
                b"\x10" + "café".encode("utf-16-be")
            ),
            "café",
        )
        self.assertEqual(decode_osta_compressed_unicode(b"raw/name"), "raw/name")


class SfoTests(unittest.TestCase):
    def test_parse_ps3_fields(self):
        data = build_sfo(
            [
                ("TITLE", "My Game".encode("utf-8") + b"\x00", 0x0404),
                ("TITLE_ID", b"BLUS12345\x00", 0x0404),
                ("PARENTAL_LEVEL", struct.pack("<I", 5), 0x0402),
            ]
        )
        sfo = parse_sfo(data)
        self.assertEqual(sfo.title, "My Game")
        self.assertEqual(sfo.title_id, "BLUS12345")
        self.assertEqual(sfo.get("PARENTAL_LEVEL"), 5)

    def test_parse_retail_format(self):
        # Retail disc SFOs store text with format 0x0204 (still UTF-8).
        data = build_sfo(
            [
                ("APP_VER", b"01.00\x00\x00\x00", 0x0204),
                ("TITLE", "Blur".encode("utf-8") + b"\x00", 0x0204),
                ("TITLE_ID", b"BLUS30295\x00", 0x0204),
                (
                    "LICENSE",
                    "Library programs \u00a9Sony".encode("utf-8") + b"\x00",
                    0x0204,
                ),
                ("CATEGORY", b"DG\x00", 0x0204),
            ]
        )
        sfo = parse_sfo(data)
        self.assertEqual(sfo.title, "Blur")
        self.assertEqual(sfo.title_id, "BLUS30295")
        self.assertEqual(sfo.get("APP_VER"), "01.00")
        self.assertEqual(sfo.get("CATEGORY"), "DG")
        self.assertEqual(sfo.get("LICENSE"), "Library programs \u00a9Sony")

    def test_bad_magic(self):
        with self.assertRaises(CorruptImageError):
            parse_sfo(b"not an sfo")


if __name__ == "__main__":
    unittest.main()
