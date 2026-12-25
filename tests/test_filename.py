import unittest
from unittest.mock import patch

import utils


class _FixedDateTime:
    """Stand-in for datetime.datetime with deterministic strftime output."""

    @classmethod
    def now(cls):
        return cls()

    def strftime(self, fmt):
        return {
            "%Y": "2026",
            "%m": "03",
            "%d": "09",
            "%H": "14",
            "%M": "45",
            "%S": "07",
        }.get(fmt, "")


@patch.object(utils, "datetime", _FixedDateTime)
class GenerateFilenameTests(unittest.TestCase):
    def test_default_legacy_format(self):
        self.assertEqual(
            utils.generate_filename(
                "recording_{YYYY}-{MM}-{DD}_{HH}-{MM}-{SS}", "mp4"
            ),
            "recording_2026-03-09_14-45-07.mp4",
        )

    def test_explicit_minute_placeholder(self):
        self.assertEqual(
            utils.generate_filename("{HH}-{MIN}-{SS}", "mp3"),
            "14-45-07.mp3",
        )

    def test_mm_is_month_unless_legacy_double_mm(self):
        self.assertEqual(utils.generate_filename("{MM}", "mp4"), "03.mp4")
        self.assertEqual(utils.generate_filename("{MM}-{MM}", "mp4"), "03-45.mp4")

    def test_all_placeholders(self):
        self.assertEqual(
            utils.generate_filename("{YYYY}-{MM}-{DD}_{HH}-{MIN}-{SS}", "mp4"),
            "2026-03-09_14-45-07.mp4",
        )

    def test_unknown_placeholder_is_left_literal(self):
        self.assertEqual(
            utils.generate_filename("clip_{UNKNOWN}", "mp4"),
            "clip_{UNKNOWN}.mp4",
        )

    def test_path_separators_are_sanitised(self):
        self.assertEqual(
            utils.generate_filename("../{YYYY}/{MM}", "mp4"),
            "_2026_03.mp4",
        )

    def test_empty_format_falls_back(self):
        self.assertEqual(utils.generate_filename("", "mp4"), "recording.mp4")
        self.assertEqual(utils.generate_filename("..", "mp4"), "recording.mp4")


if __name__ == "__main__":
    unittest.main()
