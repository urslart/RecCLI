import unittest

from config import Config, DEFAULT_FPS, DEFAULT_QUALITY
from utils import parse_region


class ConfigValidationTests(unittest.TestCase):
    def test_non_mapping_config_uses_defaults(self):
        self.assertEqual(Config.from_dict([]).fps, DEFAULT_FPS)

    def test_bad_values_use_defaults(self):
        config = Config.from_dict({"fps": True, "quality": [], "countdown": True})
        self.assertEqual(config.fps, DEFAULT_FPS)
        self.assertEqual(config.quality, DEFAULT_QUALITY)
        self.assertEqual(config.countdown, 3)


class RegionParsingTests(unittest.TestCase):
    def test_parses_region(self):
        self.assertEqual(parse_region("100, 20, 800, 600"), (100, 20, 800, 600))

    def test_rejects_invalid_dimensions_and_format(self):
        for region in ("1,2,0,4", "-1,2,3,4", "1,2,3"):
            with self.subTest(region=region), self.assertRaises(ValueError):
                parse_region(region)


if __name__ == "__main__":
    unittest.main()
