import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from config import Config
from recorder import ScreenRecorder


class _FakeStdin:
    def __init__(self):
        self.writes = []

    def write(self, data):
        self.writes.append(data)


class _FakeProcess:
    def __init__(self, returncode=None, stdin=None):
        self.stdin = stdin or _FakeStdin()
        self._returncode = returncode

    def poll(self):
        return self._returncode


class AudioOffsetTests(unittest.TestCase):
    def setUp(self):
        self.recorder = ScreenRecorder(Config(), "/tmp/out.mp4")

    def test_zero_offset(self):
        self.assertEqual(
            self.recorder._audio_input_args("audio.mp3"),
            ["-i", "audio.mp3"],
        )

    def test_positive_offset_delays_audio(self):
        self.recorder._audio_offset = 0.5
        self.assertEqual(
            self.recorder._audio_input_args("audio.mp3"),
            ["-itsoffset", "0.500000", "-i", "audio.mp3"],
        )

    def test_negative_offset_trims_audio(self):
        self.recorder._audio_offset = -0.25
        self.assertEqual(
            self.recorder._audio_input_args("audio.mp3"),
            ["-ss", "0.250000", "-i", "audio.mp3"],
        )


class WriteFrameTests(unittest.TestCase):
    def setUp(self):
        self.recorder = ScreenRecorder(Config(), "/tmp/out.mp4")
        self.recorder._is_recording = True

    def test_writes_requested_count(self):
        process = _FakeProcess()
        self.recorder._ffmpeg_process = process
        self.recorder._write_frame(b"frame", 3)
        self.assertEqual(len(process.stdin.writes), 3)
        self.assertEqual(self.recorder._frames_written, 3)
        self.assertTrue(self.recorder._is_recording)

    def test_dead_ffmpeg_sets_error(self):
        self.recorder._ffmpeg_process = _FakeProcess(returncode=1)
        self.recorder._write_frame(b"frame", 1)
        self.assertFalse(self.recorder._is_recording)
        self.assertIn("exited", self.recorder.error)

    def test_broken_pipe_sets_error(self):
        class BrokenStdin:
            def write(self, data):
                raise BrokenPipeError

        process = _FakeProcess(stdin=BrokenStdin())
        self.recorder._ffmpeg_process = process
        self.recorder._write_frame(b"frame", 1)
        self.assertFalse(self.recorder._is_recording)
        self.assertIn("stopped accepting", self.recorder.error)


class PauseAndElapsedTests(unittest.TestCase):
    def test_pause_when_not_recording_is_ignored(self):
        recorder = ScreenRecorder(Config(), "/tmp/out.mp4")
        recorder.pause()
        self.assertFalse(recorder.is_paused)

    def test_elapsed_excludes_pauses(self):
        recorder = ScreenRecorder(Config(), "/tmp/out.mp4")
        recorder._is_recording = True
        recorder._start_time = 100.0
        recorder._pause_offset = 2.0
        with patch("recorder.time.perf_counter", return_value=110.0):
            self.assertEqual(recorder.elapsed_time, 8.0)
        recorder._is_paused = True
        recorder._pause_start = 105.0
        with patch("recorder.time.perf_counter", return_value=200.0):
            self.assertEqual(recorder.elapsed_time, 3.0)


class PromoteVideoOnlyTests(unittest.TestCase):
    def test_renames_video_only_to_requested_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "recording.mp4"
            video_only = Path(tmp) / "recording_video_only.mp4"
            video_only.write_bytes(b"video")
            recorder = ScreenRecorder(Config(), str(output))
            recorder._video_only_path = str(video_only)
            self.assertEqual(recorder._promote_video_only(), str(output))
            self.assertTrue(output.exists())
            self.assertFalse(video_only.exists())

    def test_missing_video_only_returns_output_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "recording.mp4"
            recorder = ScreenRecorder(Config(), str(output))
            recorder._video_only_path = str(Path(tmp) / "missing.mp4")
            self.assertEqual(recorder._promote_video_only(), str(output))


class RegionValidationTests(unittest.TestCase):
    def test_region_inside_monitor_is_accepted(self):
        recorder = ScreenRecorder(
            Config(), "/tmp/out.mp4", region=(100, 100, 800, 600)
        )
        with patch.object(
            recorder, "_query_monitor_size", return_value=(1920, 1080)
        ):
            self.assertTrue(recorder._validate_region())

    def test_region_outside_monitor_is_rejected(self):
        recorder = ScreenRecorder(
            Config(), "/tmp/out.mp4", region=(100, 100, 800, 600)
        )
        with patch.object(recorder, "_query_monitor_size", return_value=(800, 600)):
            self.assertFalse(recorder._validate_region())

    def test_no_region_is_always_valid(self):
        recorder = ScreenRecorder(Config(), "/tmp/out.mp4")
        self.assertTrue(recorder._validate_region())


if __name__ == "__main__":
    unittest.main()
