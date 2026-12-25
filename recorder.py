"""Screen recording module for RecCLI.

Captures the screen using MSS and encodes video with FFmpeg.
Optionally records audio alongside video.

The capture loop uses wall-clock timing rather than assuming that every
captured frame took exactly 1/FPS seconds to produce. This prevents the
recorded video from becoming shorter than the real recording when MSS or
FFmpeg temporarily stalls. Catch-up frames are written instead of dropping
the backlog, so a temporary stall does not create missing video chunks.
"""

import math
import os
import shutil
import signal
import subprocess
import threading
import time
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
        self._wayland_capture = bool(os.environ.get("WAYLAND_DISPLAY"))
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
            if self.record_system_audio or self.record_mic:
                self._audio_recorder = AudioRecorder(
                    output_path=self._get_audio_output_path(),
                    record_system=self.record_system_audio,
                    record_mic=self.record_mic,
                )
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

    def _start_audio(self) -> bool:
        """Start the audio recorder, disabling it if it fails to start."""
        if self._audio_recorder is None:
            return True
        if self._audio_recorder.start():
            return True
        console.print("[yellow]Warning: Audio recording failed to start.[/yellow]")
        self._discard_audio()
        return False

    def start(self) -> bool:
        """Start screen and optional audio recording."""
        if self._is_recording:
            console.print("[yellow]Recording is already running.[/yellow]")
            return False
        self._error = None

        if self._wayland_capture:
            # Start audio first so a failure cannot leave the final file with
            # the internal *_video_only.mp4 name.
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
            cmd = [
                "wf-recorder",
                "-y",
                "-f",
                self._video_only_path,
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
            try:
                video_started_at = time.perf_counter()
                self._wayland_process = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                time.sleep(0.25)
                if self._wayland_process.poll() is not None:
                    console.print(
                        "[red]wf-recorder could not start. Check compositor "
                        "capture permissions and FFmpeg codecs.[/red]"
                    )
                    self._wayland_process = None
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
            except (OSError, subprocess.SubprocessError) as e:
                console.print(f"[red]Error starting Wayland recording: {e}[/red]")
                self._discard_audio()
                return False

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

    def _set_wayland_paused(self, paused: bool) -> None:
        """Suspend or resume the compositor capture process."""
        process = self._wayland_process
        if process is None or process.poll() is not None:
            return
        try:
            os.kill(process.pid, signal.SIGSTOP if paused else signal.SIGCONT)
        except OSError:
            pass

    def pause(self) -> None:
        """Toggle pause state and synchronize audio and video.

        On resume, audio is restarted while video is still paused. This keeps
        a slow audio-device restart from becoming an A/V offset. On pause,
        Wayland video is suspended before potentially blocking audio shutdown.
        """
        if not self._is_recording or self._stop_requested:
            return
        with self._lock:
            if self._stop_requested:
                return
            if self._is_paused:
                if self._audio_recorder:
                    self._audio_recorder.pause()
                now = time.perf_counter()
                self._pause_offset += now - self._pause_start
                self._is_paused = False
                # Remove the paused interval from the wall-clock frame
                # timeline so pause/resume does not create a burst of
                # duplicated frames for the time spent paused.
                self._capture_start_time += now - self._pause_start
                self._set_wayland_paused(False)
            else:
                self._pause_start = time.perf_counter()
                self._is_paused = True
                self._set_wayland_paused(True)
                if self._audio_recorder:
                    self._audio_recorder.pause()

    def stop(self) -> Optional[str]:
        """Stop recording and finalize the output file."""
        with self._lock:
            self._stop_requested = True
            stop_time = time.perf_counter()
            # Wayland has no Python capture thread to drain. X11 keeps its
            # recording flag set until the capture thread and final drain are
            # finished, so _write_frame() can flush the remaining CFR frames.
            if self._wayland_process:
                self._is_recording = False

        if self._wayland_process:
            process = self._wayland_process
            if process.poll() is None:
                try:
                    # A paused wf-recorder must be continued before it can
                    # finalize its MP4.
                    os.kill(process.pid, signal.SIGCONT)
                    process.send_signal(signal.SIGINT)
                    process.wait(timeout=30)
                except (OSError, subprocess.TimeoutExpired):
                    process.kill()
                    process.wait()
            self._wayland_process = None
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

        # AudioRecorder.stop() handles an already-paused source directly;
        # toggling pause here would briefly restart audio and add samples.
        audio_path: Optional[str] = None
        if self._audio_recorder:
            audio_path = self._audio_recorder.stop()
            self._audio_recorder = None

        self._is_paused = False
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
