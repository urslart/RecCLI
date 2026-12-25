import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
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


class MuxTests(unittest.TestCase):
    def test_positive_offset_uses_delay_and_bounded_padding(self):
        recorder = ScreenRecorder(Config(), "/tmp/out.mp4")
        recorder._audio_offset = 0.5
        audio_filter = recorder._audio_filter("4.000000")
        self.assertIn("adelay=500:all=1", audio_filter)
        self.assertIn("apad,atrim=duration=4.000000", audio_filter)

    def test_negative_offset_trims_before_resetting_timestamps(self):
        recorder = ScreenRecorder(Config(), "/tmp/out.mp4")
        recorder._audio_offset = -0.25
        audio_filter = recorder._audio_filter("4.000000")
        self.assertIn("atrim=start=0.250000,asetpts=PTS-STARTPTS", audio_filter)

    def test_mux_uses_filter_instead_of_input_seeking(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "out.mp4"
            video = Path(tmp) / "video.mp4"
            audio = Path(tmp) / "audio.wav"
            video.write_bytes(b"video")
            audio.write_bytes(b"audio")
            recorder = ScreenRecorder(Config(), str(output))
            recorder._audio_offset = 0.5
            result = SimpleNamespace(returncode=0, stderr="")
            with patch.object(
                recorder, "_get_video_duration", return_value="4.0"
            ), patch("recorder.subprocess.run", return_value=result) as run:
                self.assertEqual(
                    recorder._mux_audio(str(video), str(audio)), str(output)
                )
            cmd = run.call_args[0][0]
            self.assertNotIn("-itsoffset", cmd)
            self.assertNotIn("-ss", cmd)
            self.assertIn("[a]", cmd)
            self.assertIn("4.000000", cmd)

    def test_missing_duration_uses_shortest_stream_fallback(self):
        recorder = ScreenRecorder(Config(), "/tmp/out.mp4")
        result = SimpleNamespace(returncode=0, stderr="")
        with patch.object(
            recorder, "_get_video_duration", return_value=None
        ), patch("recorder.subprocess.run", return_value=result) as run:
            recorder._mux_audio("/tmp/video.mp4", "/tmp/audio.wav")
        cmd = run.call_args[0][0]
        self.assertIn("-shortest", cmd)
        self.assertNotIn("-t", cmd)
        self.assertIn("apad", cmd[cmd.index("-filter_complex") + 1])

    def test_screen_audio_intermediate_is_lossless_wav(self):
        recorder = ScreenRecorder(Config(), "/tmp/out.mp4")
        self.assertTrue(recorder._get_audio_output_path().endswith("_audio.wav"))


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

    def test_audio_resumes_while_video_is_still_paused(self):
        recorder = ScreenRecorder(Config(), "/tmp/out.mp4")
        recorder._is_recording = True
        states = []
        recorder._audio_recorder = SimpleNamespace(
            pause=lambda: states.append(recorder.is_paused)
        )
        recorder.pause()
        recorder.pause()
        self.assertEqual(states, [True, True])
        self.assertFalse(recorder.is_paused)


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
