import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from utils import (
    check_ffmpeg,
    check_ffprobe,
    ensure_output_folder,
    format_duration,
    format_file_size,
    get_quality_crf,
    get_quality_preset,
    parse_region,
    read_key,
    unique_output_path,
)


class RegionParsingTests(unittest.TestCase):
    def test_parses_region(self):
        self.assertEqual(parse_region("100, 20, 800, 600"), (100, 20, 800, 600))

    def test_rejects_invalid_dimensions_and_format(self):
        for region in ("1,2,0,4", "-1,2,3,4", "1,2,3", "a,b,c,d", ""):
            with self.subTest(region=region), self.assertRaises(ValueError):
                parse_region(region)


class FormattingTests(unittest.TestCase):
    def test_format_duration(self):
        self.assertEqual(format_duration(0), "00:00:00")
        self.assertEqual(format_duration(65), "00:01:05")
        self.assertEqual(format_duration(3661), "01:01:01")

    def test_format_file_size(self):
        self.assertEqual(format_file_size(0), "0 B")
        self.assertEqual(format_file_size(2048), "2.0 KB")
        self.assertEqual(format_file_size(5 * 1024**2), "5.0 MB")
        self.assertEqual(format_file_size(2 * 1024**3), "2.00 GB")

    def test_quality_mappings(self):
        self.assertEqual(get_quality_crf("high"), 18)
        self.assertEqual(get_quality_crf("medium"), 23)
        self.assertEqual(get_quality_crf("low"), 28)
        self.assertEqual(get_quality_crf("unknown"), 23)
        self.assertEqual(get_quality_preset("high"), "ultrafast")
        self.assertEqual(get_quality_preset("medium"), "ultrafast")
        self.assertEqual(get_quality_preset("low"), "ultrafast")
        self.assertEqual(get_quality_preset("unknown"), "ultrafast")


class ToolChecksTests(unittest.TestCase):
    def test_checks_return_booleans(self):
        self.assertIsInstance(check_ffmpeg(), bool)
        self.assertIsInstance(check_ffprobe(), bool)


class OutputFolderTests(unittest.TestCase):
    def test_creates_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "nested" / "recordings"
            result = ensure_output_folder(str(target))
            self.assertTrue(result.is_dir())
            self.assertEqual(result, target)

    def test_expands_tilde(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"HOME": tmp}):
                result = ensure_output_folder("~/RecCLI-test")
            self.assertTrue(result.is_dir())
            self.assertEqual(result.parent, Path(tmp))
            self.assertEqual(result.name, "RecCLI-test")

    def test_unique_output_path_avoids_collisions(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            first = unique_output_path(folder, "recording.mp4")
            self.assertEqual(first, folder / "recording.mp4")
            first.write_bytes(b"x")
            second = unique_output_path(folder, "recording.mp4")
            self.assertEqual(second, folder / "recording (2).mp4")
            second.write_bytes(b"x")
            third = unique_output_path(folder, "recording.mp4")
            self.assertEqual(third, folder / "recording (3).mp4")

    def test_unique_output_path_does_not_touch_other_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "recording (2).mp4").write_bytes(b"x")
            result = unique_output_path(folder, "recording.mp4")
            self.assertEqual(result, folder / "recording.mp4")


class ReadKeyTests(unittest.TestCase):
    def test_non_tty_returns_empty_string(self):
        # Test runners are not interactive terminals.
        self.assertEqual(read_key(0.0), "")


if __name__ == "__main__":
    unittest.main()
