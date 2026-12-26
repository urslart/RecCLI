"""Screen recording module for RecCLI.

Captures the screen using MSS and encodes video with FFmpeg.
Optionally records audio alongside video.

The capture loop uses wall-clock timing rather than assuming that every
captured frame took exactly 1/FPS seconds to produce. This prevents the
recorded video from becoming shorter than the real recording when MSS or
FFmpeg temporarily stalls. Catch-up frames are written instead of dropping
the backlog, so a temporary stall does not create missing video chunks.
"""

import json
import math
import os
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

try:  # Optional at import time so the CLI can report a friendly error.
    import mss  # type: ignore
except (ImportError, OSError):  # pragma: no cover - depends on the host system
    mss = None  # type: ignore

from rich.console import Console

from audio import AudioRecorder
from config import Config
from utils import get_quality_crf, get_quality_preset

console = Console()


@dataclass
class _WaylandSegmentRecord:
    """Timing and audio metadata for one finalized video segment."""

    path: str
    video_start: float
    audio_started_at: Optional[float] = None
    audio_path: Optional[str] = None
    duration: float = 0.0


class ScreenRecorder:
    """Records the primary screen to an MP4 file using MSS + FFmpeg."""

    def __init__(
        self,
        config: Config,
        output_path: str,
        record_system_audio: bool = False,
        record_mic: bool = False,
        region: Optional[tuple[int, int, int]] = None,
    ) -> None:
        self.config = config
        self.output_path = output_path
        self.record_system_audio = record_system_audio
        self.record_mic = record_mic
        self.region = region
        self._capture_monitor: Optional[dict[str, int]] = None

        self._is_recording = False
        self._is_paused = False
        self._stop_requested = False
        self._thread: Optional[threading.Thread] = None
        self._ffmpeg_process: Optional[subprocess.Popen] = None
        self._audio_recorder: Optional[AudioRecorder] = None
        self._start_time: float = 0.0
        self._pause_offset: float = 0.0
        self._pause_start: float = 0.0
        self._lock = threading.Lock()
        self._capture_start_time: float = 0.0
        self._frames_written: int = 0
        self._last_frame_data: Optional[bytes] = None
        self._video_only_path: str = output_path
        self._wayland_process: Optional[subprocess.Popen] = None
        self._wayland_segments: list[str] = []
        self._wayland_segment_index = 0
        self._wayland_segment_records: list[_WaylandSegmentRecord] = []
        self._wayland_current_record: Optional[_WaylandSegmentRecord] = None
        self._wayland_joined_segment_paths: list[str] = []
        self._wayland_capture = bool(os.environ.get("WAYLAND_DISPLAY"))
        self._wayland_audio_enabled = bool(record_system_audio or record_mic)
        self._audio_offset: float = 0.0
        self._error: Optional[str] = None

    def _audio_input_args(
        self, audio_path: str, apply_offset: bool = True
    ) -> list[str]:
        """Return audio input arguments.

        The muxer uses ``apply_offset=False`` and applies the offset in its
        audio filter instead. That avoids input seeking and timestamp rounding
        moving the audio after a pause/resume. The default remains useful to
        callers that want the traditional input-option representation.
        """
        if not apply_offset:
            return ["-i", audio_path]
        if self._audio_offset > 0:
            return ["-itsoffset", f"{self._audio_offset:.6f}", "-i", audio_path]
        if self._audio_offset < 0:
            return ["-ss", f"{-self._audio_offset:.6f}", "-i", audio_path]
        return ["-i", audio_path]

    def _audio_filter(self, duration: Optional[str]) -> str:
        """Build an audio filter which puts captured audio on video time.

        Audio and video are captured separately. A positive offset means the
        audio started after the video; a negative offset means it started
        before the video and must be trimmed. ``apad`` is paired with a
        bounded ``atrim`` when the video duration is known, or with
        ``-shortest`` as a fallback when it is not.
        """
        filters: list[str] = []
        if self._audio_offset > 0:
            delay_ms = max(0, int(round(self._audio_offset * 1000)))
            filters.append(f"adelay={delay_ms}:all=1")
        elif self._audio_offset < 0:
            filters.append(f"atrim=start={-self._audio_offset:.6f}")
        filters.append("asetpts=PTS-STARTPTS")
        filters.append("apad")
        if duration:
            filters.extend([f"atrim=duration={duration}", "asetpts=PTS-STARTPTS"])
        return "[1:a]" + ",".join(filters) + "[a]"

    @property
    def is_recording(self) -> bool:
        return self._is_recording

    @property
    def is_paused(self) -> bool:
        return self._is_paused

    @property
    def error(self) -> Optional[str]:
        return self._error

    @property
    def current_video_path(self) -> str:
        """Return the file currently being written or awaiting finalization."""
        if self._wayland_segments:
            return self._wayland_segments[-1]
        return self._video_only_path

    @property
    def elapsed_time(self) -> float:
        """Return elapsed recording time in seconds, excluding pauses."""
        if not self._is_recording:
            return 0.0
        if self._is_paused:
            return self._pause_start - self._start_time - self._pause_offset
        return time.perf_counter() - self._start_time - self._pause_offset

    def _get_audio_output_path(self) -> str:
        """Generate a lossless temporary audio path alongside the video."""
        base = Path(self.output_path).with_suffix("")
        return str(base) + "_audio.wav"

    def _wayland_audio_segment_path(self, index: int) -> str:
        """Return a separate lossless audio file for one video segment."""
        base = Path(self._get_audio_output_path())
        return str(
            base.with_name(f"{base.stem}_segment_{index:04d}{base.suffix}")
        )

    def _new_wayland_audio_recorder(self, index: int) -> AudioRecorder:
        return AudioRecorder(
            output_path=self._wayland_audio_segment_path(index),
            record_system=self.record_system_audio,
            record_mic=self.record_mic,
            align_source_start_times=True,
        )

    def _query_monitor_size(self) -> Optional[tuple[int, int]]:
        """Best-effort primary-monitor size query (used for region checks)."""
        try:
            with mss.mss() as sct:
                monitor = sct.monitors[1]
                return int(monitor["width"]), int(monitor["height"])
        except Exception:
            return None

    def _validate_region(self) -> bool:
        """Validate the requested region against the primary monitor."""
        if not self.region:
            return True
        x, y, width, height = self.region
        size = self._query_monitor_size()
        if size is None:
            if self._wayland_capture:
                console.print(
                    "[dim]Could not determine the compositor screen size; "
                    "the capture region was not validated.[/dim]"
                )
            return True
        monitor_width, monitor_height = size
        if x + width > monitor_width or y + height > monitor_height:
            console.print(
                "[red]Capture region extends beyond the primary monitor.[/red]"
            )
            return False
        if monitor_width <= 0 or monitor_height <= 0:
            console.print("[red]Invalid monitor dimensions.[/red]")
            return False
        return True

    def initialize(self) -> bool:
        """Initialize recording components. Returns True on success."""
        if self._wayland_capture:
            if not shutil.which("wf-recorder"):
                console.print(
                    "[red]Wayland screen capture needs wf-recorder "
                    "(install it with your package manager).[/red]"
                )
                return False
            if shutil.which("ffmpeg") is None:
                console.print("[red]FFmpeg was not found on PATH.[/red]")
                return False
            if not self._validate_region():
                return False
            # wf-recorder captures through the compositor's screencopy protocol,
            # which works in wlroots compositors such as Hyprland.
            if self._wayland_audio_enabled:
                self._audio_recorder = self._new_wayland_audio_recorder(0)
                if not self._audio_recorder.initialize():
                    return False
            return True

        if mss is None:
            console.print(
                "[red]mss is not installed. Run: pip install mss[/red]"
            )
            return False

        if not self._validate_region():
            return False

        if self.record_system_audio or self.record_mic:
            audio_path = self._get_audio_output_path()
            self._audio_recorder = AudioRecorder(
                output_path=audio_path,
                record_system=self.record_system_audio,
                record_mic=self.record_mic,
            )
            if not self._audio_recorder.initialize():
                return False

        try:
            with mss.mss() as sct:
                monitor = sct.monitors[1]
                if self.region:
                    x, y, width, height = self.region
                    self._capture_monitor = {
                        "left": monitor["left"] + x,
                        "top": monitor["top"] + y,
                        "width": width,
                        "height": height,
                    }
        except Exception as e:
            console.print(f"[red]Screen capture initialization failed: {e}[/red]")
            return False

        return True

    @staticmethod
    def _audio_start_time(recorder: Optional[AudioRecorder]) -> Optional[float]:
        if recorder is None:
            return None
        for attribute in ("capture_started_at", "started_at"):
            value = getattr(recorder, attribute, None)
            if isinstance(value, (int, float)) and math.isfinite(value):
                return float(value)
        return None

    def _start_audio(self, wait_for_capture: bool = False) -> bool:
        """Start the audio recorder, disabling it if it fails to start."""
        if self._audio_recorder is None:
            return True
        if self._audio_recorder.start():
            if wait_for_capture:
                wait = getattr(self._audio_recorder, "wait_for_capture", None)
                if wait is not None:
                    wait()
            return True
        console.print("[yellow]Warning: Audio recording failed to start.[/yellow]")
        self._discard_audio()
        return False

    def _start_wayland_audio_segment(self, index: int) -> bool:
        """Start a fresh audio capture for a resumed Wayland segment."""
        if not self._wayland_audio_enabled:
            return True
        if self._audio_recorder is not None:
            return False
        try:
            recorder = self._new_wayland_audio_recorder(index)
            if not recorder.initialize():
                return False
        except Exception as e:
            console.print(f"[yellow]Could not initialize segment audio: {e}[/yellow]")
            return False
        self._audio_recorder = recorder
        return self._start_audio(wait_for_capture=True)

    def _stop_wayland_audio_segment(self) -> Optional[str]:
        """Stop and finalize the current segment's audio exactly once."""
        recorder = self._audio_recorder
        if recorder is None:
            return None
        self._audio_recorder = None
        try:
            result = recorder.stop()
            # Finalization knows which source WAVs actually survived.  Use
            # that timeline for this segment, especially when one of the two
            # configured sources produced no audio file.
            record = self._wayland_current_record
            capture_started_at = getattr(
                recorder, "capture_started_at", None
            )
            if (
                result is not None
                and record is not None
                and capture_started_at is not None
            ):
                record.audio_started_at = capture_started_at
            return result
        except Exception as e:
            console.print(f"[yellow]Could not finalize segment audio: {e}[/yellow]")
            return None

    def start(self) -> bool:
        """Start screen and optional audio recording."""
        if self._is_recording:
            console.print("[yellow]Recording is already running.[/yellow]")
            return False
        self._error = None

        if self._wayland_capture:
            # Start audio first so a failure cannot leave the final file with
            # the internal *_video_only.mp4 name.  Wait for observable capture
            # so process startup latency is not mistaken for audio delay.
            audio_configured = (
                self._wayland_audio_enabled or self._audio_recorder is not None
            )
            self._start_audio(wait_for_capture=True)
            self._video_only_path = (
                str(
                    Path(self.output_path).with_name(
                        Path(self.output_path).stem + "_video_only.mp4"
                    )
                )
                if audio_configured
                else self.output_path
            )
            self._wayland_segments = []
            self._wayland_segment_index = 0
            self._wayland_segment_records = []
            self._wayland_current_record = None
            self._wayland_joined_segment_paths = []
            video_started_at = time.perf_counter()
            audio_started_at = self._audio_start_time(self._audio_recorder)
            audio_path = (
                self._audio_recorder.output_path
                if self._audio_recorder
                else None
            )
            if not self._start_wayland_segment(
                video_start=video_started_at,
                audio_path=audio_path,
                audio_started_at=audio_started_at,
            ):
                self._discard_audio()
                return False
            if (
                self._audio_recorder
                and self._audio_recorder.started_at is not None
            ):
                self._audio_offset = (
                    self._audio_recorder.started_at - video_started_at
                )
            self._start_time = video_started_at
            self._pause_offset = 0.0
            self._pause_start = 0.0
            self._stop_requested = False
            self._last_frame_data = None
            self._is_paused = False
            self._is_recording = True
            return True

        if mss is None:
            console.print("[red]mss is not installed. Run: pip install mss[/red]")
            return False

        try:
            with mss.mss() as sct:
                monitor = sct.monitors[1]
                capture_monitor = self._capture_monitor or monitor
                width = capture_monitor["width"]
                height = capture_monitor["height"]

            width = width if width % 2 == 0 else width - 1
            height = height if height % 2 == 0 else height - 1
            capture_monitor = {**capture_monitor, "width": width, "height": height}
            if self._capture_monitor:
                self._capture_monitor = capture_monitor

            # Start audio before choosing the video path so a failed audio
            # start cannot leave the final file with the *_video_only name.
            self._start_audio()
            self._video_only_path = (
                str(
                    Path(self.output_path).with_name(
                        Path(self.output_path).stem + "_video_only.mp4"
                    )
                )
                if self._audio_recorder
                else self.output_path
            )

            crf = get_quality_crf(self.config.quality)
            preset = get_quality_preset(self.config.quality)

            # Rawvideo is intentionally kept CFR, but the capture loop below
            # duplicates frames when the real-time clock gets ahead of the
            # number of frames written. Therefore the output duration follows
            # wall-clock time instead of the speed of the capture/encode loop.
            ffmpeg_cmd = [
                "ffmpeg",
                "-y",
                "-f",
                "rawvideo",
                "-vcodec",
                "rawvideo",
                "-pix_fmt",
                "bgra",
                "-s",
                f"{width}x{height}",
                "-framerate",
                str(self.config.fps),
                "-i",
                "-",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-preset",
                preset,
                "-tune",
                "zerolatency",
                "-threads",
                "1",
                "-filter_threads",
                "1",
                "-crf",
                str(crf),
                "-fps_mode",
                "cfr",
                self._video_only_path,
            ]

            start = time.perf_counter()
            self._ffmpeg_process = subprocess.Popen(
                ffmpeg_cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

            if (
                self._audio_recorder
                and self._audio_recorder.started_at is not None
            ):
                self._audio_offset = self._audio_recorder.started_at - start
            self._start_time = start
            self._capture_start_time = start
            self._pause_offset = 0.0
            self._pause_start = 0.0
            self._frames_written = 0
            self._stop_requested = False
            self._last_frame_data = None
            self._is_paused = False
            self._is_recording = True

            self._thread = threading.Thread(
                target=self._capture_loop,
                args=(width, height),
                daemon=True,
            )
            self._thread.start()
            return True

        except FileNotFoundError:
            console.print("[red]FFmpeg not found. Please install FFmpeg.[/red]")
            self._discard_audio()
            return False
        except Exception as e:
            console.print(f"[red]Error starting screen recording: {e}[/red]")
            self._discard_audio()
            return False

    def _discard_audio(self) -> None:
        """Stop the audio recorder and remove any partial output file."""
        if self._audio_recorder is None:
            return
        output_path = self._audio_recorder.output_path
        # AudioRecorder.stop() resumes a suspended parec process only long
        # enough to finalize it; do not toggle pause and restart input here.
        self._audio_recorder.stop()
        self._audio_recorder = None
        try:
            Path(output_path).unlink()
        except OSError:
            pass

    def _promote_video_only(self) -> str:
        """Return the final path, renaming an un-muxed video-only file back to
        the requested output name when no audio file is available."""
        video_only = Path(self._video_only_path)
        if not video_only.exists():
            return self.output_path
        try:
            if video_only.resolve() == Path(self.output_path).resolve():
                return self.output_path
        except OSError:
            pass
        try:
            video_only.replace(self.output_path)
            return self.output_path
        except OSError:
            return str(video_only)

    def _frames_due(self, now: float, fps: int) -> int:
        """Return the number of CFR frames due on the active video timeline."""
        if self._is_paused:
            # A pause freezes the capture timeline at its pause timestamp.
            now = self._pause_start
        elapsed = max(0.0, now - self._capture_start_time)
        expected_frames = max(1, int(elapsed * fps) + 1)
        return max(0, expected_frames - self._frames_written)

    def _write_frame(
        self, frame_data: bytes, count: int, *, final: bool = False
    ) -> None:
        """Write a frame to FFmpeg, repeated count times.

        ``final`` is used only by the stop-thread drain after the capture
        thread has exited.
        """
        if count <= 0:
            return
        process = self._ffmpeg_process
        if process is None or process.stdin is None:
            return
        if process.poll() is not None:
            self._error = "FFmpeg exited unexpectedly during recording."
            self._is_recording = False
            return
        for _ in range(count):
            # If pause arrives between frames, wait instead of writing the
            # rest of a catch-up burst into the paused interval. The frame
            # already inside stdin.write() is allowed to finish; it belongs to
            # the pre-pause timeline. A stop request bypasses this wait so the
            # final drain can flush frames due before the stop.
            while (
                self._is_paused
                and self._is_recording
                and not self._stop_requested
            ):
                time.sleep(0.02)
            if not self._is_recording or (self._stop_requested and not final):
                break
            try:
                process.stdin.write(frame_data)
                self._frames_written += 1
            except (BrokenPipeError, OSError) as e:
                self._error = f"FFmpeg stopped accepting frames: {e}"
                self._is_recording = False
                break

    def _capture_loop(self, width: int, height: int) -> None:
        """Capture frames while keeping output duration tied to real time."""
        fps = max(1, int(self.config.fps))
        frame_interval = 1.0 / fps

        try:
            with mss.mss() as sct:
                monitor = self._capture_monitor or {
                    "top": sct.monitors[1]["top"],
                    "left": sct.monitors[1]["left"],
                    "width": width,
                    "height": height,
                }

                next_capture_time = time.perf_counter()

                while self._is_recording and not self._stop_requested:
                    if self._is_paused:
                        time.sleep(0.02)
                        next_capture_time = time.perf_counter()
                        continue

                    now = time.perf_counter()
                    if now < next_capture_time:
                        # Sleep for the whole remaining interval. Waking every
                        # few milliseconds only adds scheduler overhead; stop
                        # and pause still take effect within one frame period.
                        time.sleep(next_capture_time - now)
                        continue

                    try:
                        img = sct.grab(monitor)
                        frame_data = img.raw
                    except Exception as e:
                        if not self._is_recording:
                            break
                        # Transient grab failures should not burn CPU or kill
                        # the recording; retry on the next tick.
                        console.print(f"[yellow]Capture error: {e}[/yellow]")
                        time.sleep(0.05)
                        next_capture_time = time.perf_counter()
                        continue

                    # Do not turn a frame grabbed after pause began into
                    # catch-up frames for the paused interval. The lock is
                    # only held for this short check/calculation, never for
                    # MSS or FFmpeg I/O, so pause remains responsive during a
                    # stall.
                    with self._lock:
                        if not self._is_recording or self._stop_requested:
                            break
                        if self._is_paused:
                            next_capture_time = time.perf_counter()
                            continue
                        self._last_frame_data = frame_data
                        frames_to_write = self._frames_due(
                            time.perf_counter(), fps
                        )

                    # Write the complete catch-up count. Resetting the
                    # timeline here would permanently discard frames whenever
                    # MSS or FFmpeg stalls, leaving missing chunks. The count
                    # was calculated before an in-progress pause can begin, so
                    # an already-writing frame cannot add paused-time frames.
                    self._write_frame(frame_data, frames_to_write)

                    next_capture_time += frame_interval
                    if next_capture_time < time.perf_counter() - frame_interval:
                        next_capture_time = time.perf_counter()

        except Exception as e:
            if self._is_recording:
                self._error = f"Capture error: {e}"
                console.print(f"[red]Capture error: {e}[/red]")

    def _mux_audio(self, video_only: str, audio_path: str) -> str:
        """Mux captured audio with video without changing either timeline."""
        duration = self._get_video_duration(video_only)
        if duration is not None:
            try:
                duration_value = float(duration)
            except (TypeError, ValueError):
                duration = None
            else:
                if not math.isfinite(duration_value) or duration_value <= 0:
                    duration = None
                else:
                    duration = f"{duration_value:.6f}"

        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            video_only,
            *self._audio_input_args(audio_path, apply_offset=False),
            "-filter_complex",
            self._audio_filter(duration),
            "-map",
            "0:v:0",
            "-map",
            "[a]",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
        ]
        if duration:
            cmd += ["-t", duration]
        else:
            # apad keeps audio available for the whole video; -shortest then
            # bounds it by the finite video stream instead of running forever.
            cmd += ["-shortest"]
            console.print(
                "[yellow]Video duration could not be determined; using "
                "the shortest-stream muxing fallback.[/yellow]"
            )
        cmd.append(self.output_path)

        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=120
            )
        except Exception as e:
            console.print(f"[yellow]Muxing error: {e}[/yellow]")
            return video_only

        if result.returncode == 0:
            for temp in (video_only, audio_path):
                try:
                    Path(temp).unlink()
                except OSError:
                    pass
            return self.output_path

        stderr = getattr(result, "stderr", "") or ""
        console.print(f"[yellow]Muxing warning: {stderr[-500:]}[/yellow]")
        return video_only

    def _mux_wayland_segment_audio(
        self,
        video_only: str,
        audio_segments: list[Optional[str]],
        records: Optional[list[_WaylandSegmentRecord]] = None,
    ) -> str:
        """Mux independent audio segments onto their matching video segments.

        Each audio file is a fresh, lossless capture with its own zero-based
        timeline.  The measured wall-clock difference between audio and video
        startup determines whether its beginning is trimmed or delayed.  No
        samples from a suspended audio process are carried into this file.
        """
        if records is None:
            records = self._wayland_segment_records
        if (
            not records
            or len(records) != len(audio_segments)
            or not any(
                path and Path(path).exists() for path in audio_segments
            )
        ):
            return self._promote_video_only()

        cmd = ["ffmpeg", "-y", "-i", video_only]
        input_indices: list[Optional[int]] = []
        next_input = 1  # input 0 is the joined video
        for path in audio_segments:
            if path and Path(path).exists():
                cmd.extend(["-i", path])
                input_indices.append(next_input)
                next_input += 1
            else:
                input_indices.append(None)

        filters: list[str] = []
        for index, (record, input_index) in enumerate(
            zip(records, input_indices)
        ):
            duration = record.duration
            if not math.isfinite(duration) or duration <= 0:
                console.print(
                    "[yellow]Could not determine a segment duration; "
                    "keeping the video-only output.[/yellow]"
                )
                return video_only

            if input_index is None:
                filters.append(
                    "anullsrc=r=48000:cl=stereo,"
                    f"atrim=duration={duration:.6f},"
                    f"asetpts=PTS-STARTPTS[a{index}]"
                )
                continue

            audio_started_at = record.audio_started_at
            if audio_started_at is None:
                audio_started_at = record.video_start
            offset = record.video_start - audio_started_at
            if not math.isfinite(offset):
                offset = 0.0
            if os.environ.get("RECCLI_TIMING_DEBUG"):
                console.print(
                    "[dim]TIMING mux segment="
                    f"{index} offset={offset:.6f} duration={duration:.6f}"
                    "[/dim]"
                )

            chain = (
                f"[{input_index}:a]"
                "aformat=sample_rates=48000:channel_layouts=stereo,"
                "asetpts=PTS-STARTPTS"
            )
            if offset > 0:
                # The audio process started before the video process.
                chain += f",atrim=start={offset:.6f},asetpts=PTS-STARTPTS"
            elif offset < 0:
                # The video process started first; cover only its measured
                # startup interval with silence.
                delay_ms = max(0, int(round(-offset * 1000)))
                chain += f",adelay={delay_ms}:all=1,asetpts=PTS-STARTPTS"
            chain += (
                f",apad,atrim=duration={duration:.6f},"
                f"asetpts=PTS-STARTPTS[a{index}]"
            )
            filters.append(chain)

        filters.append(
            "".join(f"[a{index}]" for index in range(len(records)))
            + f"concat=n={len(records)}:v=0:a=1[a]"
        )
        cmd.extend(
            [
                "-filter_complex",
                ";".join(filters),
                "-map",
                "0:v:0",
                "-map",
                "[a]",
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-movflags",
                "+faststart",
                "-t",
                f"{sum(record.duration for record in records):.6f}",
                self.output_path,
            ]
        )
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=120
            )
        except Exception as e:
            console.print(f"[yellow]Segment audio muxing error: {e}[/yellow]")
            return video_only

        if result.returncode == 0:
            for temp in [video_only, *audio_segments]:
                if temp:
                    try:
                        Path(temp).unlink()
                    except OSError:
                        pass
            return self.output_path

        stderr = getattr(result, "stderr", "") or ""
        console.print(
            f"[yellow]Segment audio muxing warning: {stderr[-500:]}[/yellow]"
        )
        return video_only

    def _wayland_command(self, output_path: str) -> list[str]:
        """Build the encoder command for one independently finalized segment."""
        cmd = [
            "wf-recorder",
            "-y",
            "-f",
            output_path,
            "-r",
            str(self.config.fps),
            "-c",
            "libx264",
            "-p",
            f"crf={get_quality_crf(self.config.quality)}",
            # Keep the compositor-driven capture path light enough for
            # real-time 1080p recording, especially at 60 fps.
            "-p",
            "preset=ultrafast",
            "-p",
            "tune=zerolatency",
            "-p",
            "threads=1",
            "-p",
            "filter_threads=1",
        ]
        if self.region:
            x, y, width, height = self.region
            cmd.extend(["-g", f"{x},{y} {width}x{height}"])
        return cmd

    def _wayland_segment_path(self, index: int) -> str:
        output = Path(self._video_only_path)
        return str(
            output.with_name(
                f"{output.stem}_segment_{index:04d}{output.suffix or '.mp4'}"
            )
        )

    def _start_wayland_segment(
        self,
        *,
        video_start: Optional[float] = None,
        audio_path: Optional[str] = None,
        audio_started_at: Optional[float] = None,
    ) -> bool:
        """Start a new wf-recorder process and its own timestamp timeline."""
        if self._wayland_process is not None:
            return False
        segment_path = self._wayland_segment_path(self._wayland_segment_index)
        process: Optional[subprocess.Popen] = None
        try:
            process = subprocess.Popen(
                self._wayland_command(segment_path),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            time.sleep(0.25)
            if process.poll() is not None:
                console.print(
                    "[red]wf-recorder could not start. Check compositor "
                    "capture permissions and FFmpeg codecs.[/red]"
                )
                try:
                    Path(segment_path).unlink()
                except OSError:
                    pass
                return False
        except (OSError, subprocess.SubprocessError) as e:
            if process is not None:
                self._signal_wayland_stop(process)
                self._wait_wayland_process(process)
            console.print(f"[red]Error starting Wayland recording: {e}[/red]")
            return False

        now = time.perf_counter()
        record = _WaylandSegmentRecord(
            path=segment_path,
            video_start=video_start if video_start is not None else now,
            audio_path=audio_path,
            audio_started_at=audio_started_at,
        )
        self._wayland_process = process
        self._wayland_segments.append(segment_path)
        self._wayland_segment_records.append(record)
        self._wayland_current_record = record
        self._wayland_segment_index += 1
        if os.environ.get("RECCLI_TIMING_DEBUG"):
            console.print(
                "[dim]TIMING video segment="
                f"{self._wayland_segment_index - 1} launch={record.video_start:.6f} "
                f"audio={record.audio_started_at}[/dim]"
            )
        return True

    @staticmethod
    def _signal_wayland_stop(process: subprocess.Popen) -> None:
        """Ask wf-recorder to flush and finalize its current segment."""
        if process.poll() is not None:
            return
        try:
            process.send_signal(signal.SIGINT)
        except OSError:
            pass

    @staticmethod
    def _wait_wayland_process(process: subprocess.Popen) -> None:
        """Wait for a segment to finalize, killing only a stuck process."""
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            console.print(
                "[yellow]wf-recorder did not finalize in time; "
                "stopping the stuck segment.[/yellow]"
            )
            try:
                process.kill()
            except OSError:
                pass
            try:
                process.wait(timeout=5)
            except (OSError, subprocess.SubprocessError):
                pass
        except (OSError, subprocess.SubprocessError):
            pass

    def _stop_wayland_segment(self) -> None:
        process = self._wayland_process
        self._wayland_process = None
        if process is None:
            return
        self._signal_wayland_stop(process)
        self._wait_wayland_process(process)

    def _record_wayland_segment_end(self, video_end: float) -> None:
        """Complete the timing record for the current Wayland segment."""
        record = self._wayland_current_record
        if record is None:
            return
        duration = self._get_video_duration(record.path)
        try:
            duration_value = float(duration) if duration is not None else 0.0
        except (TypeError, ValueError):
            duration_value = 0.0
        if not math.isfinite(duration_value) or duration_value <= 0:
            duration_value = max(0.001, video_end - record.video_start)
        record.duration = duration_value
        if os.environ.get("RECCLI_TIMING_DEBUG"):
            console.print(
                "[dim]TIMING video end="
                f"{video_end:.6f} duration={duration_value:.6f} "
                f"start={record.video_start:.6f}[/dim]"
            )
        self._wayland_current_record = None

    @staticmethod
    def _wayland_stream_signature(path: str) -> Optional[tuple[object, ...]]:
        """Return the stream properties which must match for packet copying."""
        keys = (
            "codec_name",
            "width",
            "height",
            "pix_fmt",
            "profile",
            "level",
            "r_frame_rate",
            "avg_frame_rate",
        )
        try:
            result = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-show_entries",
                    "stream=" + ",".join(keys),
                    "-of",
                    "json",
                    path,
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if result.returncode != 0:
                return None
            payload = json.loads(result.stdout)
            streams = payload.get("streams", []) if isinstance(payload, dict) else []
            if len(streams) != 1:
                return None
            return tuple(streams[0].get(key) for key in keys)
        except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError):
            return None

    def _wayland_segments_compatible(self, segments: list[str]) -> bool:
        signatures = [self._wayland_stream_signature(segment) for segment in segments]
        if any(signature is None for signature in signatures):
            return False
        return all(signature == signatures[0] for signature in signatures[1:])

    def _reencode_wayland_segments(
        self, segments: list[str], output: Path
    ) -> bool:
        """Fallback join which explicitly resets and concatenates timestamps."""
        command = ["ffmpeg", "-y"]
        filters: list[str] = []
        fps = max(1, int(self.config.fps))
        for index, segment in enumerate(segments):
            command.extend(["-i", segment])
            filters.append(
                f"[{index}:v:0]setpts=PTS-STARTPTS,fps={fps}[v{index}]"
            )
        filters.append(
            "".join(f"[v{index}]" for index in range(len(segments)))
            + f"concat=n={len(segments)}:v=1:a=0[v]"
        )
        command.extend(
            [
                "-filter_complex",
                ";".join(filters),
                "-map",
                "[v]",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-tune",
                "zerolatency",
                "-threads",
                "1",
                "-filter_threads",
                "1",
                "-crf",
                str(get_quality_crf(self.config.quality)),
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                str(output),
            ]
        )
        try:
            result = subprocess.run(
                command, capture_output=True, text=True, timeout=120
            )
        except (OSError, subprocess.SubprocessError) as e:
            console.print(f"[yellow]Could not re-encode Wayland segments: {e}[/yellow]")
            return False
        if result.returncode != 0:
            stderr = getattr(result, "stderr", "") or ""
            console.print(
                f"[yellow]Could not re-encode Wayland segments: {stderr[-500:]}[/yellow]"
            )
            return False
        return True

    def _finalize_wayland_segments(self) -> bool:
        """Join finalized segments without carrying their old timestamps.

        Each wf-recorder process starts its video timestamps at zero.  The
        concat demuxer offsets those timelines while copying the encoded
        packets, avoiding both a compositor-clock gap and another generation
        of H.264 encoding.  A timestamp-normalizing re-encode is used when
        stream formats differ or packet copying is rejected by FFmpeg.
        """
        segments: list[str] = []
        for segment in self._wayland_segments:
            path = Path(segment)
            try:
                if path.exists() and path.stat().st_size > 0:
                    segments.append(segment)
            except OSError:
                pass

        self._wayland_joined_segment_paths = list(segments)
        if not segments:
            console.print("[red]No finalized Wayland video segments were found.[/red]")
            return False

        output = Path(self._video_only_path)
        if len(segments) == 1:
            segment = Path(segments[0])
            try:
                if segment.resolve() != output.resolve():
                    segment.replace(output)
            except OSError as e:
                console.print(f"[yellow]Could not finalize Wayland video: {e}[/yellow]")
                return False
            return output.exists()

        list_path = output.with_name(output.stem + "_concat.txt")
        joined_path = output.with_name(output.stem + "_joined.mp4")
        joined = False
        can_copy = self._wayland_segments_compatible(segments)
        try:
            if can_copy:
                with list_path.open("w", encoding="utf-8") as list_file:
                    for segment in segments:
                        # The concat demuxer uses shell-like quoting for its list
                        # entries.  Absolute paths keep the list independent of
                        # FFmpeg's working directory.
                        escaped = str(Path(segment).resolve()).replace("'", "'\\''")
                        list_file.write(f"file '{escaped}'\n")

                result = subprocess.run(
                    [
                        "ffmpeg",
                        "-y",
                        "-f",
                        "concat",
                        "-safe",
                        "0",
                        "-i",
                        str(list_path),
                        "-map",
                        "0:v:0",
                        "-c:v",
                        "copy",
                        "-movflags",
                        "+faststart",
                        str(joined_path),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                joined = result.returncode == 0
                if not joined:
                    stderr = getattr(result, "stderr", "") or ""
                    console.print(
                        "[dim]Packet concat failed; trying a timestamp-normalizing "
                        f"re-encode: {stderr[-300:]}[/dim]"
                    )
                    joined = self._reencode_wayland_segments(segments, joined_path)
            else:
                console.print(
                    "[dim]Segment formats differ; using timestamp-normalizing "
                    "re-encode.[/dim]"
                )
                joined = self._reencode_wayland_segments(segments, joined_path)
        except (OSError, subprocess.SubprocessError) as e:
            console.print(f"[yellow]Could not join Wayland segments: {e}[/yellow]")
            return False
        finally:
            try:
                list_path.unlink()
            except OSError:
                pass

        if not joined:
            try:
                joined_path.unlink()
            except OSError:
                pass
            return False

        try:
            joined_path.replace(output)
        except OSError as e:
            console.print(f"[yellow]Could not finalize Wayland video: {e}[/yellow]")
            return False

        for segment in segments:
            try:
                Path(segment).unlink()
            except OSError:
                pass
        return True

    def pause(self) -> None:
        """Toggle pause state without changing the X11 capture timeline.

        Wayland uses independent video and audio segments.  In particular, a
        resumed audio process must not inherit samples buffered by a stopped
        ``parec`` process from the preceding segment.
        """
        if not self._is_recording or self._stop_requested:
            return
        if self._wayland_process is not None or self._wayland_segments:
            self._pause_wayland()
            return
        with self._lock:
            if self._stop_requested:
                return
            if self._is_paused:
                # Keep the existing X11 audio ordering: audio is restarted
                # while the recorder's public state is still paused.
                if self._audio_recorder:
                    self._audio_recorder.pause()
                now = time.perf_counter()
                pause_duration = now - self._pause_start
                self._pause_offset += pause_duration
                self._is_paused = False
                self._capture_start_time += pause_duration
            else:
                self._pause_start = time.perf_counter()
                self._is_paused = True
                if self._audio_recorder:
                    self._audio_recorder.pause()

    def _pause_wayland(self) -> None:
        """Pause or resume Wayland capture without holding the lock during I/O."""
        with self._lock:
            if not self._is_recording or self._stop_requested:
                return
            resuming = self._is_paused
            now = time.perf_counter()
            process: Optional[subprocess.Popen] = None
            pause_duration = 0.0
            if resuming:
                pause_duration = now - self._pause_start
                self._pause_offset += pause_duration
                self._is_paused = False
            else:
                self._pause_start = now
                self._is_paused = True
                process = self._wayland_process

        if resuming:
            self._resume_wayland_segment(now, pause_duration)
        else:
            self._pause_wayland_capture(process, now)

    def _resume_wayland_segment(self, paused_at: float, pause_duration: float) -> None:
        """Start fresh audio and video for the segment after a pause."""
        index = self._wayland_segment_index
        if self._audio_recorder is not None:
            # Defensive cleanup for an interrupted lifecycle; normal pauses
            # have already finalized and cleared the preceding recorder.
            self._discard_audio()
        self._start_wayland_audio_segment(index)
        audio_started_at = self._audio_start_time(self._audio_recorder)
        audio_path = (
            getattr(self._audio_recorder, "output_path", None)
            if self._audio_recorder
            else None
        )
        video_start = time.perf_counter()
        started = self._start_wayland_segment(
            video_start=video_start,
            audio_path=audio_path,
            audio_started_at=audio_started_at,
        )
        if started:
            return

        # A failed restart must not leave a new audio device running while the
        # public state is paused.  The preceding segment's finalized audio is
        # stored in its own record and is not touched here.
        if self._audio_recorder is not None:
            self._discard_audio()
        with self._lock:
            self._pause_offset -= pause_duration
            self._pause_start = paused_at
            self._is_paused = True
        self._error = "Could not restart Wayland video capture."

    def _pause_wayland_capture(
        self, process: Optional[subprocess.Popen], video_end: float
    ) -> None:
        """Finalize the current Wayland video and audio segments."""
        if process is not None:
            self._signal_wayland_stop(process)

        # Stop the audio process/stream rather than suspending it.  This makes
        # the pause boundary definitive and prevents buffered pre-pause audio
        # from being emitted after a later resume.
        audio_path = self._stop_wayland_audio_segment()
        record = self._wayland_current_record
        if record is not None:
            record.audio_path = audio_path

        if process is not None:
            self._wait_wayland_process(process)
            with self._lock:
                if self._wayland_process is process:
                    self._wayland_process = None
        self._record_wayland_segment_end(video_end)

    def stop(self) -> Optional[str]:
        """Stop recording and finalize the output file."""
        with self._lock:
            wayland = self._wayland_process is not None or bool(
                self._wayland_segments
            )
            self._stop_requested = True
            stop_time = time.perf_counter()
            # Wayland has no Python capture thread to drain. X11 keeps its
            # recording flag set until the capture thread and final drain are
            # finished, so _write_frame() can flush the remaining CFR frames.
            if wayland:
                self._is_recording = False

        if wayland:
            self._stop_wayland_segment()
        else:
            if self._thread and self._thread.is_alive():
                self._thread.join(timeout=30)
            if self._thread and self._thread.is_alive():
                # Do not leave a capture thread writing after the pipe closes
                # if a backend is stuck. Normal stops finish in the first join.
                with self._lock:
                    self._is_recording = False
                self._thread.join(timeout=5)

            if (
                (self._thread is None or not self._thread.is_alive())
                and self._last_frame_data is not None
            ):
                # The capture thread has exited, so this is the only writer.
                # Use the stop request time (or the pause timestamp) rather
                # than the later join time to avoid adding extra frames.
                self._write_frame(
                    self._last_frame_data,
                    self._frames_due(stop_time, max(1, int(self.config.fps))),
                    final=True,
                )
            with self._lock:
                self._is_recording = False

            if self._ffmpeg_process and self._ffmpeg_process.stdin:
                try:
                    self._ffmpeg_process.stdin.close()
                except Exception:
                    pass

            if self._ffmpeg_process:
                try:
                    self._ffmpeg_process.wait(timeout=60)
                except subprocess.TimeoutExpired:
                    self._ffmpeg_process.kill()
                self._ffmpeg_process = None

        audio_path: Optional[str] = None
        if wayland:
            # The video has already been signalled.  Finalize this segment's
            # audio independently instead of toggling a suspended stream.
            audio_path = self._stop_wayland_audio_segment()
            record = self._wayland_current_record
            if record is not None:
                record.audio_path = audio_path
            self._record_wayland_segment_end(stop_time)
        elif self._audio_recorder:
            # AudioRecorder.stop() handles an already-paused X11 source
            # directly without briefly restarting its input streams.
            audio_path = self._audio_recorder.stop()
            self._audio_recorder = None

        wayland_finalized = False
        if wayland:
            wayland_finalized = self._finalize_wayland_segments()
            if wayland_finalized:
                self._wayland_segments = []

        self._is_paused = False
        if wayland and not wayland_finalized:
            # Do not discard the only recoverable video if FFmpeg cannot join
            # the segments.  Return the newest nonempty segment, muxing audio
            # with it when possible, rather than reporting a missing output.
            fallback: Optional[str] = None
            for segment in reversed(self._wayland_segments):
                try:
                    if Path(segment).exists() and Path(segment).stat().st_size > 0:
                        fallback = segment
                        break
                except OSError:
                    continue
            if fallback is not None:
                console.print(
                    "[yellow]Segments could not be joined; "
                    "returning the newest recoverable segment.[/yellow]"
                )
                fallback_record = next(
                    (
                        record
                        for record in reversed(self._wayland_segment_records)
                        if record.path == fallback
                    ),
                    None,
                )
                fallback_audio = (
                    fallback_record.audio_path
                    if fallback_record is not None
                    else audio_path
                )
                if fallback_audio and Path(fallback_audio).exists():
                    if fallback_record is not None:
                        return self._mux_wayland_segment_audio(
                            fallback, [fallback_audio], [fallback_record]
                        )
                    return self._mux_audio(fallback, fallback_audio)
                return fallback

        records_by_path = {
            record.path: record for record in self._wayland_segment_records
        }
        mux_records = [
            records_by_path[path]
            for path in self._wayland_joined_segment_paths
            if path in records_by_path
        ]
        segment_audio_paths = [record.audio_path for record in mux_records]
        included_paths = {record.path for record in mux_records}
        for record in self._wayland_segment_records:
            if record.path not in included_paths and record.audio_path:
                try:
                    Path(record.audio_path).unlink()
                except OSError:
                    pass
        if (
            wayland
            and wayland_finalized
            and len(mux_records) == len(self._wayland_joined_segment_paths)
            and any(
                path and Path(path).exists() for path in segment_audio_paths
            )
            and Path(self._video_only_path).exists()
        ):
            return self._mux_wayland_segment_audio(
                self._video_only_path, segment_audio_paths, mux_records
            )

        if (
            audio_path
            and Path(audio_path).exists()
            and Path(self._video_only_path).exists()
        ):
            return self._mux_audio(self._video_only_path, audio_path)
        return self._promote_video_only()

    @staticmethod
    def _get_video_duration(path: str) -> Optional[str]:
        """Read the final video duration using ffprobe."""
        try:
            result = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    path,
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            duration = result.stdout.strip()
            if duration:
                return duration
        except Exception:
            pass
        return None
