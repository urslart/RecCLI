"""Audio recording module for RecCLI.

Handles system audio (loopback) and microphone recording using
SoundDevice and SoundFile libraries.

Audio is streamed to temporary WAV files while recording instead of being
buffered in memory, so long recordings do not grow the process footprint.
The temporary WAV files are mixed and converted to the requested output
format with FFmpeg when the recording stops.
"""

import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

import numpy as np
from rich.console import Console

try:  # Hardware library; optional at import time so the CLI can start.
    import sounddevice as sd  # type: ignore
except (ImportError, OSError):  # pragma: no cover - depends on the host system
    # sounddevice raises OSError when the PortAudio shared library is missing.
    sd = None  # type: ignore

try:
    import soundfile as sf  # type: ignore
except (ImportError, OSError):  # pragma: no cover - depends on the host system
    sf = None  # type: ignore

console = Console()

# Audio settings
CHANNELS: int = 2
BLOCK_SIZE: int = 1024
OUTPUT_SAMPLE_RATE: int = 48000


def _is_monitor_device(device: dict) -> bool:
    """Return True when a device looks like a loopback/monitor source."""
    name = str(device.get("name", "")).lower()
    return "monitor" in name or "loopback" in name


def _get_pipewire_monitor() -> Optional[str]:
    """Return the monitor source for the current default PipeWire sink."""
    if not shutil.which("parec") or not shutil.which("pactl"):
        return None
    try:
        sink = subprocess.run(
            ["pactl", "get-default-sink"],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        ).stdout.strip()
        sources = subprocess.run(
            ["pactl", "list", "short", "sources"],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        ).stdout.splitlines()
        monitors = []
        for line in sources:
            parts = line.split()
            if len(parts) > 1 and parts[1].endswith(".monitor"):
                monitors.append(parts[1])
        if sink:
            for name in monitors:
                if name == f"{sink}.monitor":
                    return name
        return monitors[0] if monitors else None
    except (OSError, subprocess.SubprocessError):
        return None


def get_loopback_device() -> Optional[dict]:
    """Find a system-output monitor device (PulseAudio/PipeWire).

    Returns the device info dict or None if not found.
    """
    if sd is None:
        return None
    try:
        devices = sd.query_devices()

        # Linux exposes output monitors as input sources through PulseAudio,
        # which is also the compatibility interface used by PipeWire.
        for i, dev in enumerate(devices):
            if dev.get("max_input_channels", 0) > 0 and _is_monitor_device(dev):
                return {**dev, "index": i}
    except Exception as e:
        console.print(f"[red]Error finding loopback device: {e}[/red]")

    return None


def get_microphone_device() -> Optional[dict]:
    """Find a microphone input device.

    Monitor/loopback sources are explicitly avoided so that a microphone
    recording never silently captures system audio. Returns the device info
    dict or None if no microphone is found.
    """
    if sd is None:
        return None
    try:
        default_input = sd.default.device[0]
        if default_input is not None and default_input >= 0:
            dev = sd.query_devices(default_input)
            if not _is_monitor_device(dev):
                return {**dev, "index": default_input}
    except Exception:
        pass

    # Fallback: find any non-monitor input device.
    try:
        devices = sd.query_devices()
        for i, dev in enumerate(devices):
            if (
                dev.get("max_input_channels", 0) > 0
                and not _is_monitor_device(dev)
            ):
                return {**dev, "index": i}
    except Exception as e:
        console.print(f"[red]Error finding microphone: {e}[/red]")

    return None


def _get_device_sample_rate(device: dict) -> int:
    """Get the native sample rate of a device.

    Prefer the device's native rate when available.
    """
    return int(device.get("default_samplerate", OUTPUT_SAMPLE_RATE))


class _FlushMarker:
    """Queue marker used to wait for all preceding audio blocks to be written."""

    def __init__(self) -> None:
        self.done = threading.Event()


class _WavWriter(threading.Thread):
    """Background writer that streams audio blocks to a WAV file.

    Keeping the file I/O off the PortAudio callback thread avoids audio
    dropouts while still bounding memory use to the queue size.
    """

    def __init__(self, path: str, samplerate: int, channels: int) -> None:
        super().__init__(daemon=True)
        self.path = path
        self.samplerate = samplerate
        self.channels = channels
        self.frames_written = 0
        self.error: Optional[BaseException] = None
        self._queue: queue.Queue[object] = queue.Queue(maxsize=1024)
        self._warned_full = False

    def run(self) -> None:
        try:
            if sf is None:
                raise RuntimeError("soundfile is not installed")
            with sf.SoundFile(
                self.path,
                mode="w",
                samplerate=self.samplerate,
                channels=self.channels,
                subtype="PCM_16",
            ) as writer:
                while True:
                    item = self._queue.get()
                    if item is None:
                        break
                    if isinstance(item, _FlushMarker):
                        item.done.set()
                        continue
                    writer.write(item)  # type: ignore[arg-type]
                    self.frames_written += len(item)
        except Exception as e:  # pragma: no cover - filesystem/device errors
            self.error = e

    def write(self, data: np.ndarray) -> None:
        """Queue a block of audio. Drops the block if the writer is behind."""
        try:
            self._queue.put(data, timeout=1.0)
        except queue.Full:
            if not self._warned_full:
                self._warned_full = True
                console.print(
                    "[yellow]Audio writer is behind; some samples were dropped."
                    "[/yellow]"
                )

    def flush(self, timeout: float = 1.0) -> None:
        """Wait until all audio blocks queued before this call are on disk."""
        marker = _FlushMarker()
        try:
            self._queue.put(marker, timeout=timeout)
        except queue.Full:
            return
        if not marker.done.wait(timeout):
            console.print(
                "[yellow]Audio writer did not flush before pause; "
                "some buffered audio may be delayed.[/yellow]"
            )

    def finish(self) -> None:
        """Signal end-of-stream and wait for the writer thread to flush."""
        try:
            self._queue.put(None, timeout=1.0)
        except queue.Full:  # pragma: no cover - defensive
            pass
        self.join(timeout=15)
        if self.error is not None:
            console.print(f"[red]Audio writer error: {self.error}[/red]")


class AudioRecorder:
    """Records audio from system loopback and/or microphone."""

    def __init__(
        self,
        output_path: str,
        record_system: bool = False,
        record_mic: bool = False,
    ) -> None:
        self.output_path = output_path
        self.record_system = record_system
        self.record_mic = record_mic

        self._is_recording = False
        self._is_paused = False
        self._lock = threading.Lock()

        self._system_stream: Optional[object] = None
        self._mic_stream: Optional[object] = None
        self._system_device: Optional[dict] = None
        self._mic_device: Optional[dict] = None

        self._system_writer: Optional[_WavWriter] = None
        self._mic_writer: Optional[_WavWriter] = None
        # Streams which were stopped by pause() and need to be restarted.
        self._stopped_streams: list[object] = []

        self._system_sample_rate: int = OUTPUT_SAMPLE_RATE
        self._mic_sample_rate: int = OUTPUT_SAMPLE_RATE
        self._output_sample_rate: int = OUTPUT_SAMPLE_RATE

        self._pw_monitor: Optional[str] = None
        self._pw_process: Optional[subprocess.Popen] = None
        self._pw_wav_path = str(Path(output_path).with_suffix(".system.wav"))
        self._mic_wav_path = str(Path(output_path).with_suffix(".mic.wav"))

        self.started_at: Optional[float] = None
        # Set by wait_for_capture() when the first audio block is observable.
        # This is used for Wayland segment alignment; X11 keeps started_at.
        self.capture_started_at: Optional[float] = None
        self._start_time: float = 0.0
        self._pause_offset: float = 0.0
        self._pause_start: float = 0.0
        self._error: Optional[str] = None
        self._warned_status = False

    # ------------------------------------------------------------------
    # Capture callbacks
    # ------------------------------------------------------------------
    def _report_status(self, status: object) -> None:
        if status and not self._warned_status:
            self._warned_status = True
            console.print(f"[yellow]Audio device status: {status}[/yellow]")

    def _system_callback(
        self, indata: np.ndarray, frames: int, time_info: object, status: object
    ) -> None:
        """Callback for system audio capture."""
        self._report_status(status)
        with self._lock:
            if not self._is_recording or self._is_paused:
                return
            if self._system_writer is not None:
                self._system_writer.write(indata.copy())

    def _mic_callback(
        self, indata: np.ndarray, frames: int, time_info: object, status: object
    ) -> None:
        """Callback for microphone capture."""
        self._report_status(status)
        with self._lock:
            if not self._is_recording or self._is_paused:
                return
            if self._mic_writer is not None:
                self._mic_writer.write(indata.copy())

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def initialize(self) -> bool:
        """Initialize audio devices. Returns True on success."""
        if self.record_system:
            if sys.platform.startswith("linux"):
                self._pw_monitor = _get_pipewire_monitor()
                if self._pw_monitor:
                    # The PipeWire/PulseAudio compatibility tools capture the
                    # monitor directly, so PortAudio is not required.
                    self._system_sample_rate = OUTPUT_SAMPLE_RATE
                    console.print(
                        f"[dim]System audio monitor: {self._pw_monitor} @ "
                        f"{OUTPUT_SAMPLE_RATE} Hz[/dim]"
                    )
                else:
                    if sd is None:
                        console.print(
                            "[red]sounddevice is not installed and no "
                            "PipeWire monitor was found. Run: pip install "
                            "sounddevice[/red]"
                        )
                        return False
                    # Fall back to an InputStream monitor when the PipeWire
                    # tools are unavailable but PulseAudio exposes one.
                    self._system_device = get_loopback_device()
                    if self._system_device is None:
                        console.print(
                            "[red]Could not find a PipeWire/PulseAudio monitor source."
                            " Install/start PipeWire and ensure pactl and parec are "
                            "available.[/red]"
                        )
                        return False
                    self._system_sample_rate = _get_device_sample_rate(
                        self._system_device
                    )
                    console.print(
                        f"[dim]System audio device: "
                        f"{self._system_device.get('name', 'Unknown')} @ "
                        f"{self._system_sample_rate} Hz[/dim]"
                    )
            else:
                if sd is None:
                    console.print(
                        "[red]sounddevice is not installed. Run: pip install "
                        "sounddevice[/red]"
                    )
                    return False
                self._system_device = get_loopback_device()
                if self._system_device is None:
                    console.print(
                        "[red]Could not find a PulseAudio/PipeWire system monitor.[/red]"
                    )
                    console.print(
                        "[yellow]Check that an output monitor source is available.[/yellow]"
                    )
                    return False
                self._system_sample_rate = _get_device_sample_rate(
                    self._system_device
                )
                console.print(
                    f"[dim]System audio device: "
                    f"{self._system_device.get('name', 'Unknown')} @ "
                    f"{self._system_sample_rate} Hz[/dim]"
                )

        if self.record_mic:
            if sd is None:
                console.print(
                    "[red]sounddevice is not installed. Run: pip install "
                    "sounddevice[/red]"
                )
                return False
            self._mic_device = get_microphone_device()
            if self._mic_device is None:
                console.print("[red]Could not find a microphone device.[/red]")
                return False
            self._mic_sample_rate = _get_device_sample_rate(self._mic_device)
            console.print(
                f"[dim]Microphone device: "
                f"{self._mic_device.get('name', 'Unknown')} @ "
                f"{self._mic_sample_rate} Hz[/dim]"
            )

        self._output_sample_rate = OUTPUT_SAMPLE_RATE
        return True

    def start(self) -> bool:
        """Start audio recording. Returns True on success."""
        if self._is_recording:
            console.print("[yellow]Audio recording is already running.[/yellow]")
            return False

        self._is_recording = True
        self._is_paused = False
        self._stopped_streams = []
        self._error = None
        self.started_at = None
        self.capture_started_at = None

        try:
            if self.record_system and self._pw_monitor:
                self._pw_process = subprocess.Popen(
                    [
                        "parec",
                        f"--device={self._pw_monitor}",
                        "--file-format=wav",
                        f"--rate={OUTPUT_SAMPLE_RATE}",
                        "--channels=2",
                        "--format=s16le",
                        self._pw_wav_path,
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                self.started_at = time.perf_counter()
                time.sleep(0.2)
                if self._pw_process.poll() is not None:
                    self._pw_process = None
                    raise RuntimeError(
                        "parec could not start on the monitor source"
                    )
            elif self.record_system and self._system_device:
                if sd is None or sf is None:
                    raise RuntimeError(
                        "sounddevice and soundfile are required for this "
                        "audio source"
                    )
                channels = min(
                    self._system_device.get("max_input_channels", CHANNELS),
                    CHANNELS,
                )
                self._system_writer = _WavWriter(
                    self._pw_wav_path, self._system_sample_rate, channels
                )
                self._system_writer.start()
                self._system_stream = sd.InputStream(
                    samplerate=self._system_sample_rate,
                    blocksize=BLOCK_SIZE,
                    device=self._system_device["index"],
                    channels=channels,
                    callback=self._system_callback,
                    dtype="float32",
                )
                self._system_stream.start()
                if self.started_at is None:
                    self.started_at = time.perf_counter()

            if self.record_mic and self._mic_device:
                if sd is None or sf is None:
                    raise RuntimeError(
                        "sounddevice and soundfile are required for "
                        "microphone recording"
                    )
                channels = min(
                    self._mic_device.get("max_input_channels", 1),
                    CHANNELS,
                )
                self._mic_writer = _WavWriter(
                    self._mic_wav_path, self._mic_sample_rate, channels
                )
                self._mic_writer.start()
                self._mic_stream = sd.InputStream(
                    samplerate=self._mic_sample_rate,
                    blocksize=BLOCK_SIZE,
                    device=self._mic_device["index"],
                    channels=channels,
                    callback=self._mic_callback,
                    dtype="float32",
                )
                self._mic_stream.start()
                if self.started_at is None:
                    self.started_at = time.perf_counter()

            if self.started_at is None:
                raise RuntimeError("no audio source could be started")

            self._start_time = self.started_at
            self._pause_offset = 0.0
            self._pause_start = 0.0
            return True

        except Exception as e:
            console.print(f"[red]Error starting audio recording: {e}[/red]")
            self._error = str(e)
            self.stop()
            return False

    @staticmethod
    def _stop_stream(stream: object) -> bool:
        """Stop a SoundDevice stream without closing it for a later resume."""
        if stream is None:
            return False
        stop = getattr(stream, "stop", None)
        if stop is None:
            return False
        try:
            stop()
        except Exception:
            # Callback dropping still protects the recording if a backend
            # cannot stop its stream cleanly.
            return False
        return True

    @staticmethod
    def _start_stream(stream: object) -> None:
        """Restart a stream previously stopped by :meth:`pause`."""
        start = getattr(stream, "start", None)
        if start is None:
            return
        try:
            start()
        except Exception as e:
            console.print(f"[yellow]Could not resume audio stream: {e}[/yellow]")

    def _set_pipewire_paused(self, paused: bool) -> None:
        """Suspend or resume the external ``parec`` capture process."""
        process = self._pw_process
        if process is None or process.poll() is not None:
            return
        try:
            os.kill(process.pid, signal.SIGSTOP if paused else signal.SIGCONT)
        except OSError:
            pass

    def pause(self) -> None:
        """Toggle pause state and stop capturing audio while paused.

        SoundDevice streams are stopped rather than merely having their
        callbacks discarded. This both prevents paused audio from entering
        the WAV file and releases the input device while the video is paused.
        """
        if not self._is_recording:
            return
        with self._lock:
            now = time.perf_counter()
            if self._is_paused:
                self._pause_offset += now - self._pause_start
                self._is_paused = False
            else:
                self._pause_start = now
                self._is_paused = True
            is_paused = self._is_paused

        if is_paused:
            # Stop the external source first so it cannot write another block
            # while a SoundDevice stream is being stopped.
            self._set_pipewire_paused(True)
            self._stopped_streams = []
            for stream in (self._system_stream, self._mic_stream):
                if self._stop_stream(stream):
                    self._stopped_streams.append(stream)
            # No new callback blocks can be added after the streams stop.
            # Drain the writer queue so the WAV is stable for the whole pause.
            for writer in (self._system_writer, self._mic_writer):
                if writer is not None:
                    writer.flush()
        else:
            for stream in self._stopped_streams:
                self._start_stream(stream)
            self._stopped_streams = []
            self._set_pipewire_paused(False)

    @staticmethod
    def _wav_has_audio(path: str) -> bool:
        """Return whether a WAV file has data beyond its RIFF headers."""
        try:
            with open(path, "rb") as source:
                header = source.read(4096)
            if (
                len(header) < 12
                or header[:4] != b"RIFF"
                or header[8:12] != b"WAVE"
            ):
                return False
            offset = 12
            while offset + 8 <= len(header):
                chunk_size = int.from_bytes(
                    header[offset + 4 : offset + 8], "little"
                )
                if header[offset : offset + 4] == b"data":
                    return Path(path).stat().st_size > offset + 8
                offset += 8 + chunk_size + (chunk_size & 1)
            return False
        except (OSError, ValueError):
            return False

    @staticmethod
    def _writer_has_frames(writer: object) -> bool:
        return bool(getattr(writer, "frames_written", 0))

    def wait_for_capture(self, timeout: float = 2.0) -> Optional[float]:
        """Wait for the first observable audio block and timestamp it.

        PipeWire can take time to open a monitor and flush its first WAV
        block.  The returned timestamp describes observed capture readiness,
        rather than an arbitrary fixed startup correction.
        """
        if self.capture_started_at is not None:
            return self.capture_started_at
        if not self._is_recording:
            return None
        deadline = time.perf_counter() + max(0.0, timeout)
        while True:
            source_checks = []
            if self.record_system and self._system_writer is None:
                source_checks.append(self._wav_has_audio(self._pw_wav_path))
            if self._system_writer is not None:
                source_checks.append(
                    self._writer_has_frames(self._system_writer)
                )
            if self._mic_writer is not None:
                source_checks.append(self._writer_has_frames(self._mic_writer))
            if source_checks and all(source_checks):
                self.capture_started_at = time.perf_counter()
                return self.capture_started_at
            if self._pw_process is not None and self._pw_process.poll() is not None:
                return None
            if time.perf_counter() >= deadline:
                return None
            time.sleep(0.01)

    @property
    def is_paused(self) -> bool:
        return self._is_paused

    @property
    def is_recording(self) -> bool:
        return self._is_recording

    @property
    def elapsed_time(self) -> float:
        """Return elapsed recording time in seconds, excluding pauses."""
        if not self._is_recording:
            return 0.0
        if self._is_paused:
            return self._pause_start - self._start_time - self._pause_offset
        return time.perf_counter() - self._start_time - self._pause_offset

    @property
    def error(self) -> Optional[str]:
        return self._error

    def stop(self) -> Optional[str]:
        """Stop recording and save to file. Returns the output path or None."""
        with self._lock:
            # Callbacks also check this flag, so no new blocks are queued while
            # the streams are being closed. In particular, stop() must not
            # toggle pause() merely to resume a paused stream.
            self._is_recording = False

        for stream in (self._system_stream, self._mic_stream):
            if stream is not None:
                try:
                    stream.stop()
                except Exception:
                    pass
                try:
                    stream.close()
                except Exception:
                    pass
        self._system_stream = None
        self._mic_stream = None
        self._stopped_streams = []

        if self._pw_process is not None:
            process = self._pw_process
            if process.poll() is None:
                try:
                    # A stopped parec process cannot handle SIGINT until it is
                    # continued. This resumes only for finalization, not as a
                    # user-visible resume of the recording.
                    os.kill(process.pid, signal.SIGCONT)
                    process.send_signal(signal.SIGINT)
                    process.wait(timeout=15)
                except (OSError, subprocess.TimeoutExpired):
                    process.kill()
                    process.wait()
            self._pw_process = None

        for writer in (self._system_writer, self._mic_writer):
            if writer is not None:
                writer.finish()
        self._system_writer = None
        self._mic_writer = None
        self._is_paused = False

        return self._finalize()

    # ------------------------------------------------------------------
    # Finalization
    # ------------------------------------------------------------------
    def _finalize(self) -> Optional[str]:
        """Mix temporary WAV files into the requested MP3 or WAV output."""
        system_wav = Path(self._pw_wav_path)
        mic_wav = Path(self._mic_wav_path)

        inputs = []
        if system_wav.exists() and system_wav.stat().st_size > 0:
            inputs.append(system_wav)
        if (
            self.record_mic
            and mic_wav.exists()
            and mic_wav.stat().st_size > 0
        ):
            inputs.append(mic_wav)

        if not inputs:
            console.print("[yellow]No audio data was captured.[/yellow]")
            return None

        cmd = ["ffmpeg", "-y"]
        for source in inputs:
            cmd += ["-i", str(source)]

        if len(inputs) == 2:
            # Force both inputs to the same rate/layout, then mix without
            # truncating either source (duration=longest).
            cmd += [
                "-filter_complex",
                "[0:a]aformat=sample_rates=48000:channel_layouts=stereo[a0];"
                "[1:a]aformat=sample_rates=48000:channel_layouts=stereo[a1];"
                "[a0][a1]amix=inputs=2:duration=longest:normalize=0[a]",
                "-map",
                "[a]",
            ]
        else:
            cmd += ["-af", "aformat=sample_rates=48000:channel_layouts=stereo"]

        if Path(self.output_path).suffix.lower() == ".wav":
            # Screen+audio uses a lossless intermediate. MP3 has encoder delay
            # and padding, which can move the audio timeline during muxing.
            cmd += ["-c:a", "pcm_s16le"]
        else:
            cmd += ["-codec:a", "libmp3lame", "-q:a", "2"]
        cmd.append(self.output_path)

        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=120
            )
            if result.returncode != 0:
                console.print(
                    f"[red]FFmpeg error converting audio: {result.stderr[-500:]}[/red]"
                )
                return None
            return self.output_path
        except (OSError, subprocess.SubprocessError) as e:
            console.print(f"[red]Could not finalize audio: {e}[/red]")
            return None
        finally:
            for temp in (system_wav, mic_wav):
                try:
                    temp.unlink()
                except OSError:
                    pass
