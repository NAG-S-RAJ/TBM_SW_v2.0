"""Focused tests for fixed-offset manifest decoding."""

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tbm import manifest_decoder as decoder


class ManifestDecoderTests(unittest.TestCase):
    def test_extracts_exact_fields_and_preserves_padding(self):
        cases = (
            (decoder.HW_FIELDS, (
                b"1C4RJKEN8XS997025TF1230018P00010",
                b"\x00\xcb",
                b"TF1230018P00010",
                b"*********************6002JE1905*000***********",
            )),
            (decoder.SW_FIELDS, (
                b"SGW20ROWDEV01********************",
                b"68541061MM00000000000**********670361274*176656002JY0000*",
                b"0\x00W\x00    ",
            )),
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manifest.bin"
            for fields, values in cases:
                data = bytearray(b"!" * 128)
                for (_, offset, length), value in zip(fields, values):
                    self.assertEqual(len(value), length)
                    data[offset:offset + length] = value
                path.write_bytes(data)
                result = decoder.decode_manifest(path, fields)
                for (name, _, _), value in zip(fields, values):
                    with self.subTest(field=name):
                        self.assertEqual(result[name]["ansi"], value.decode("cp1252"))
                        self.assertEqual(result[name]["hex"], value.hex(" ").upper())

    def test_rejects_truncated_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manifest.bin"
            path.write_bytes(b"*" * 105)
            with self.assertRaisesRegex(ValueError, "hw_part_number requires 106 bytes"):
                decoder.decode_manifest(path, decoder.HW_FIELDS)

    def test_rejects_undefined_ansi_byte(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manifest.bin"
            path.write_bytes(b"*" * 6 + b"\x81" + b"*" * 99)
            with self.assertRaisesRegex(ValueError, "vin.*offset 6"):
                decoder.decode_manifest(path, decoder.HW_FIELDS)

    def test_missing_file_exits_with_error_and_no_json(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "missing.bin")
            output, error = io.StringIO(), io.StringIO()
            with patch("sys.argv", ["manifest_decoder", path, path]), \
                    contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
                with self.assertRaises(SystemExit) as caught:
                    decoder.main()
            self.assertEqual(caught.exception.code, 2)
            self.assertEqual(output.getvalue(), "")
            self.assertIn("error:", error.getvalue())


if __name__ == "__main__":
    unittest.main()
