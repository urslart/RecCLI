import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import config as config_module
from config import (
    DEFAULT_FPS,
    DEFAULT_QUALITY,
    Config,
    load_config,
    save_config,
)


class _ConfigSandbox:
    """Context manager isolating XDG config and the legacy config file."""

    def __enter__(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.module_file = self.tmp / "config.py"
        self.module_file.write_text("")
        self.env = patch.dict(
            os.environ, {"XDG_CONFIG_HOME": str(self.tmp / "xdg")}
        )
        self.env.start()
        self.file_patch = patch.object(
            config_module, "__file__", str(self.module_file)
        )
        self.file_patch.start()
        return self

    def __exit__(self, *exc):
        self.file_patch.stop()
        self.env.stop()
        self._tmp.cleanup()
        return False

    def write_legacy(self, data):
        Path(self.module_file).with_name("config.json").write_text(
            json.dumps(data)
        )


class ConfigValidationTests(unittest.TestCase):
    def test_non_mapping_config_uses_defaults(self):
        self.assertEqual(Config.from_dict([]).fps, DEFAULT_FPS)

    def test_bad_values_use_defaults(self):
        cfg = Config.from_dict({"fps": True, "quality": [], "countdown": True})
        self.assertEqual(cfg.fps, DEFAULT_FPS)
        self.assertEqual(cfg.quality, DEFAULT_QUALITY)
        self.assertEqual(cfg.countdown, 3)

    def test_output_folder_is_expanded(self):
        with patch.dict(os.environ, {"HOME": "/tmp/reccli-home"}):
            cfg = Config.from_dict({"output_folder": "~/Videos"})
        self.assertEqual(cfg.output_folder, "/tmp/reccli-home/Videos")


class ConfigPersistenceTests(unittest.TestCase):
    def test_save_and_load_roundtrip(self):
        with _ConfigSandbox() as sandbox:
            target = sandbox.tmp / "videos"
            cfg = Config(
                fps=30,
                quality="medium",
                output_folder=str(target),
                countdown=5,
                filename_format="{YYYY}-{MIN}",
            )
            save_config(cfg)
            loaded = load_config()
            self.assertEqual(loaded.fps, 30)
            self.assertEqual(loaded.quality, "medium")
            self.assertEqual(loaded.output_folder, str(target))
            self.assertEqual(loaded.countdown, 5)
            self.assertEqual(loaded.filename_format, "{YYYY}-{MIN}")

    def test_save_is_atomic(self):
        with _ConfigSandbox() as sandbox:
            save_config(Config())
            config_path = sandbox.tmp / "xdg" / "reccli" / "config.json"
            self.assertTrue(config_path.exists())
            self.assertFalse(config_path.with_suffix(".json.tmp").exists())

    def test_missing_config_uses_defaults(self):
        with _ConfigSandbox() as sandbox:
            loaded = load_config()
            self.assertEqual(loaded.fps, DEFAULT_FPS)
            self.assertTrue(
                (sandbox.tmp / "xdg" / "reccli" / "config.json").exists()
            )

    def test_corrupt_config_is_backed_up_and_reset(self):
        with _ConfigSandbox() as sandbox:
            config_dir = sandbox.tmp / "xdg" / "reccli"
            config_dir.mkdir(parents=True)
            config_path = config_dir / "config.json"
            config_path.write_text("{ this is not json")
            loaded = load_config()
            self.assertEqual(loaded.fps, DEFAULT_FPS)
            self.assertTrue(config_path.exists())
            backup = config_dir / "config.invalid"
            self.assertTrue(backup.exists())
            self.assertEqual(backup.read_text(), "{ this is not json")

    def test_legacy_relative_output_folder_is_migrated(self):
        with _ConfigSandbox() as sandbox:
            sandbox.write_legacy(
                {"fps": 24, "output_folder": "Recordings"}
            )
            loaded = load_config()
            self.assertEqual(loaded.fps, 24)
            self.assertEqual(
                loaded.output_folder,
                str((sandbox.tmp / "Recordings").resolve()),
            )


if __name__ == "__main__":
    unittest.main()
