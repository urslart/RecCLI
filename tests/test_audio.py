import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

import audio


class FakeSD:
    def __init__(self, devices, hostapis=None, default=(-1, -1)):
        self._devices = devices
        self._hostapis = hostapis or [{"name": "PulseAudio"}]
        self.default = SimpleNamespace(device=default)

    def query_devices(self):
        return self._devices

    def query_hostapis(self):
        return self._hostapis


def _device(name, inputs=2, rate=48000.0):
    return {
        "name": name,
        "max_input_channels": inputs,
        "hostapi": 0,
        "default_samplerate": rate,
    }


class FakeStream:
    def __init__(self):
        self.start_calls = 0
        self.stop_calls = 0
        self.close_calls = 0

    def start(self):
        self.start_calls += 1

    def stop(self):
        self.stop_calls += 1

    def close(self):
        self.close_calls += 1


class MicrophoneSelectionTests(unittest.TestCase):
    def test_fallback_skips_monitor_sources(self):
        fake = FakeSD(
            [
                _device("Monitor of Built-in Audio"),
                _device("Built-in Audio Analog Stereo"),
            ]
        )
        with patch.object(audio, "sd", fake):
            dev = audio.get_microphone_device()
        self.assertEqual(dev["name"], "Built-in Audio Analog Stereo")

    def test_default_monitor_is_not_used_as_microphone(self):
        fake = FakeSD(
            [
                _device("Monitor of Built-in Audio"),
                _device("Built-in Audio Analog Stereo"),
            ],
            default=(0, 0),
        )
        with patch.object(audio, "sd", fake):
            dev = audio.get_microphone_device()
        self.assertEqual(dev["name"], "Built-in Audio Analog Stereo")

    def test_no_microphone_returns_none(self):
        fake = FakeSD([_device("Monitor of Built-in Audio")])
        with patch.object(audio, "sd", fake):
            self.assertIsNone(audio.get_microphone_device())

    def test_loopback_finds_monitor(self):
        fake = FakeSD(
            [
                _device("Built-in Audio Analog Stereo"),
                _device("Monitor of Built-in Audio"),
            ]
        )
        with patch.object(audio, "sd", fake):
            dev = audio.get_loopback_device()
        self.assertEqual(dev["name"], "Monitor of Built-in Audio")


class InitializationTests(unittest.TestCase):
    def test_pipewire_system_audio_does_not_require_sounddevice(self):
        recorder = audio.AudioRecorder("/tmp/out.mp3", record_system=True)
        with patch.object(audio, "sd", None):
            with patch.object(
                audio, "_get_pipewire_monitor", return_value="sink1.monitor"
            ):
                with patch.object(
                    audio, "sys", SimpleNamespace(platform="linux")
                ):
                    self.assertTrue(recorder.initialize())

    def test_missing_monitor_and_sounddevice_fails(self):
        recorder = audio.AudioRecorder("/tmp/out.mp3", record_system=True)
        with patch.object(audio, "sd", None):
            with patch.object(audio, "_get_pipewire_monitor", return_value=None):
                with patch.object(
                    audio, "sys", SimpleNamespace(platform="linux")
                ):
                    self.assertFalse(recorder.initialize())


class PipewireMonitorTests(unittest.TestCase):
    class _Result:
        def __init__(self, stdout):
            self.stdout = stdout

    def _run(self, cmd, **kwargs):
        if "get-default-sink" in cmd:
            return self._Result("sink1\n")
        return self._Result("0 sink1.monitor\n1 other.monitor\n")

    def test_selects_default_sink_monitor(self):
        with patch.object(audio.shutil, "which", return_value="/usr/bin/tool"):
            with patch.object(audio.subprocess, "run", side_effect=self._run):
                self.assertEqual(audio._get_pipewire_monitor(), "sink1.monitor")

    def test_returns_none_without_tools(self):
        with patch.object(audio.shutil, "which", return_value=None):
            self.assertIsNone(audio._get_pipewire_monitor())


class PauseAndElapsedTests(unittest.TestCase):
    def test_pause_when_not_recording_is_ignored(self):
        recorder = audio.AudioRecorder("/tmp/out.mp3", record_mic=True)
        recorder.pause()
        self.assertFalse(recorder.is_paused)

    def test_pause_accumulates_offset(self):
        recorder = audio.AudioRecorder("/tmp/out.mp3", record_mic=True)
        recorder._is_recording = True
        recorder._start_time = 100.0
        with patch(
            "audio.time.perf_counter", side_effect=[105.0, 108.0]
        ):
            recorder.pause()
            self.assertTrue(recorder.is_paused)
            recorder.pause()
            self.assertFalse(recorder.is_paused)
        self.assertEqual(recorder._pause_offset, 3.0)

    def test_elapsed_excludes_pauses(self):
        recorder = audio.AudioRecorder("/tmp/out.mp3", record_mic=True)
        recorder._is_recording = True
        recorder._start_time = 100.0
        recorder._pause_offset = 2.0
        with patch("audio.time.perf_counter", return_value=110.0):
            self.assertEqual(recorder.elapsed_time, 8.0)
        recorder._is_paused = True
        recorder._pause_start = 105.0
        with patch("audio.time.perf_counter", return_value=200.0):
            self.assertEqual(recorder.elapsed_time, 3.0)

    def test_elapsed_is_zero_when_not_recording(self):
        recorder = audio.AudioRecorder("/tmp/out.mp3", record_mic=True)
        self.assertEqual(recorder.elapsed_time, 0.0)

    def test_pause_stops_and_resumes_sounddevice_stream(self):
        recorder = audio.AudioRecorder("/tmp/out.mp3", record_system=True)
        stream = FakeStream()
        recorder._is_recording = True
        recorder._system_stream = stream

        recorder.pause()
        self.assertEqual(stream.stop_calls, 1)
        self.assertEqual(stream.start_calls, 0)

        recorder.pause()
        self.assertEqual(stream.start_calls, 1)

    def test_stop_while_paused_does_not_restart_stream(self):
        recorder = audio.AudioRecorder("/tmp/out.mp3", record_system=True)
        stream = FakeStream()
        recorder._is_recording = True
        recorder._system_stream = stream
        recorder.pause()

        with patch.object(recorder, "_finalize", return_value=None):
            recorder.stop()

        self.assertEqual(stream.start_calls, 0)
        self.assertEqual(stream.close_calls, 1)


class CaptureReadinessTests(unittest.TestCase):
    def test_wav_data_is_observable_after_header(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "capture.wav")
            with wave.open(path, "wb") as output:
                output.setnchannels(1)
                output.setsampwidth(2)
                output.setframerate(48000)
                self.assertFalse(audio.AudioRecorder._wav_has_audio(path))
                output.writeframes(b"\0\0")
            self.assertTrue(audio.AudioRecorder._wav_has_audio(path))

    def test_wait_for_capture_uses_observed_block_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "capture.wav")
            with wave.open(path, "wb") as output:
                output.setnchannels(1)
                output.setsampwidth(2)
                output.setframerate(48000)
                output.writeframes(b"\0\0")
            recorder = audio.AudioRecorder(path, record_system=True)
            recorder._is_recording = True
            recorder._pw_wav_path = path
            observed = recorder.wait_for_capture(timeout=0)
            self.assertIsNotNone(observed)
            self.assertEqual(recorder.capture_started_at, observed)

    def test_wait_for_capture_times_out_without_audio(self):
        with tempfile.TemporaryDirectory() as tmp:
            recorder = audio.AudioRecorder(
                str(Path(tmp) / "missing.wav"), record_system=True
            )
            recorder._is_recording = True
            self.assertIsNone(recorder.wait_for_capture(timeout=0))
            self.assertIsNone(recorder.capture_started_at)


class WavWriterTests(unittest.TestCase):
    @unittest.skipUnless(audio.sf is not None, "soundfile is not installed")
    def test_flush_waits_for_preceding_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "test.wav")
            writer = audio._WavWriter(path, 8000, 1)
            writer.start()
            writer.write(np.zeros((100, 1), dtype="float32"))
            writer.flush()
            self.assertEqual(writer.frames_written, 100)
            writer.finish()

    @unittest.skipUnless(audio.sf is not None, "soundfile is not installed")
    def test_streams_blocks_to_wav(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "test.wav")
            writer = audio._WavWriter(path, 8000, 1)
            writer.start()
            writer.write(np.zeros((100, 1), dtype="float32"))
            writer.write(np.ones((50, 1), dtype="float32"))
            writer.finish()
            self.assertTrue(Path(path).exists())
            self.assertEqual(writer.frames_written, 150)
            self.assertIsNone(writer.error)


class FinalizeTests(unittest.TestCase):
    class _Result:
        returncode = 0
        stderr = ""

    def test_single_input_uses_stereo_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = str(Path(tmp) / "out.mp3")
            recorder = audio.AudioRecorder(output, record_system=True)
            Path(recorder._pw_wav_path).write_bytes(b"RIFFdata")
            with patch.object(
                audio.subprocess, "run", return_value=self._Result
            ) as run:
                result = recorder._finalize()
            self.assertEqual(result, output)
            cmd = run.call_args[0][0]
            self.assertIn("aformat=sample_rates=48000:channel_layouts=stereo", cmd)
            self.assertNotIn("amix", cmd)

    def test_wav_intermediate_uses_pcm_instead_of_mp3(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = str(Path(tmp) / "out.wav")
            recorder = audio.AudioRecorder(output, record_system=True)
            Path(recorder._pw_wav_path).write_bytes(b"RIFFdata")
            with patch.object(
                audio.subprocess, "run", return_value=self._Result
            ) as run:
                self.assertEqual(recorder._finalize(), output)
            cmd = run.call_args[0][0]
            self.assertIn("pcm_s16le", cmd)
            self.assertNotIn("libmp3lame", cmd)

    def test_two_inputs_are_mixed_without_truncation(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = str(Path(tmp) / "out.mp3")
            recorder = audio.AudioRecorder(
                output, record_system=True, record_mic=True
            )
            Path(recorder._pw_wav_path).write_bytes(b"RIFFsystem")
            Path(recorder._mic_wav_path).write_bytes(b"RIFFmic")
            with patch.object(
                audio.subprocess, "run", return_value=self._Result
            ) as run:
                result = recorder._finalize()
            self.assertEqual(result, output)
            cmd = run.call_args[0][0]
            self.assertIn("amix=inputs=2:duration=longest", " ".join(cmd))

    def test_no_audio_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = str(Path(tmp) / "out.mp3")
            recorder = audio.AudioRecorder(output, record_system=True)
            self.assertIsNone(recorder._finalize())


if __name__ == "__main__":
    unittest.main()
