"""Utility functions for RecCLI."""

import os
import re
import select
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from rich.console import Console

console = Console()

# Placeholders accepted in the filename format setting.
_PLACEHOLDER_RE = re.compile(r"\{(YYYY|MM|DD|HH|MIN|SS)\}")

# Characters that are unsafe or that would escape the output folder.
_UNSAFE_FILENAME_CHARS = '<>:"/\\|?*'


def parse_region(value: str) -> tuple[int, int, int, int]:
    """Parse a capture region as X,Y,WIDTH,HEIGHT."""
    if not re.fullmatch(r"\s*\d+\s*,\s*\d+\s*,\s*\d+\s*,\s*\d+\s*", value):
        raise ValueError("Region must be X,Y,WIDTH,HEIGHT")
    x, y, width, height = (int(part.strip()) for part in value.split(","))
    if width <= 0 or height <= 0:
        raise ValueError("Region width and height must be positive")
    return x, y, width, height


def check_ffmpeg() -> bool:
    """Check if FFmpeg is available on the system PATH."""
    return shutil.which("ffmpeg") is not None


def check_ffprobe() -> bool:
    """Check if ffprobe is available on the system PATH.

    ffprobe is used to read the final video duration before muxing audio.
    It is normally installed alongside FFmpeg.
    """
    return shutil.which("ffprobe") is not None


def ensure_output_folder(folder: str) -> Path:
    """Ensure the output folder exists, creating it if necessary.

    ``~`` is expanded to the user's home directory. If the configured folder
    cannot be created, fall back to ``Recordings/`` in the current directory.
    """
    path = Path(folder).expanduser()
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        console.print(f"[red]Error creating output folder '{folder}': {e}[/red]")
        fallback = Path("Recordings").expanduser()
        console.print(f"[yellow]Falling back to '{fallback}/'.[/yellow]")
        try:
            fallback.mkdir(parents=True, exist_ok=True)
        except OSError as fallback_error:
            console.print(
                f"[red]Could not create the fallback folder either: {fallback_error}[/red]"
            )
            raise
        return fallback
    return path


def _sanitize_filename(name: str) -> str:
    """Remove characters that are unsafe in filenames or that escape folders."""
    cleaned = "".join(
        "_" if ch in _UNSAFE_FILENAME_CHARS or ord(ch) < 32 else ch
        for ch in name
    ).strip(" .")
    return cleaned or "recording"


def generate_filename(fmt: str, extension: str) -> str:
    """Generate a filename from a format string and the current timestamp.

    Supported placeholders:
        {YYYY} - 4-digit year
        {MM}   - 2-digit month
        {DD}   - 2-digit day
        {HH}   - 2-digit hour (24h)
        {MIN}  - 2-digit minute (use MIN to avoid confusion with MM=month)
        {SS}   - 2-digit second

    Legacy behavior: the default format reuses ``{MM}`` twice, where the
    second occurrence means minute. That rule is applied only when a format
    has two or more ``{MM}`` placeholders and no explicit ``{MIN}``.
    """
    now = datetime.now()
    values = {
        "YYYY": now.strftime("%Y"),
        "MM": now.strftime("%m"),
        "DD": now.strftime("%d"),
        "HH": now.strftime("%H"),
        "MIN": now.strftime("%M"),
        "SS": now.strftime("%S"),
    }

    matches = _PLACEHOLDER_RE.findall(fmt)
    legacy_minute = matches.count("MM") >= 2 and "MIN" not in matches

    def replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key == "MM" and legacy_minute:
            # First {MM} is the month, any later {MM} is the minute.
            if match.start() == fmt.find("{MM}"):
                return values["MM"]
            return values["MIN"]
        return values[key]

    name = _PLACEHOLDER_RE.sub(replace, fmt)
    name = _sanitize_filename(name)
    return f"{name}.{extension}"


def unique_output_path(folder: str | Path, filename: str) -> Path:
    """Return a path in ``folder`` that does not overwrite an existing file."""
    base = Path(folder) / filename
    if not base.exists():
        return base
    counter = 2
    while True:
        candidate = base.with_name(f"{base.stem} ({counter}){base.suffix}")
        if not candidate.exists():
            return candidate
        counter += 1


def format_duration(seconds: float) -> str:
    """Format seconds into HH:MM:SS string."""
    total = int(seconds)
    hours = total // 3600
    minutes = (total % 3600) // 60
    secs = total % 60
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def format_file_size(size_bytes: int) -> str:
    """Format file size into a human-readable string."""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 ** 2:
        return f"{size_bytes / 1024:.1f} KB"
    elif size_bytes < 1024 ** 3:
        return f"{size_bytes / (1024 ** 2):.1f} MB"
    else:
        return f"{size_bytes / (1024 ** 3):.2f} GB"


def open_folder(path: str) -> None:
    """Open a folder in the Linux desktop's default file manager."""
    folder = Path(path).expanduser().resolve()
    try:
        subprocess.Popen(
            ["xdg-open", str(folder)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as e:
        console.print(f"[red]Could not open folder: {e}[/red]")


def clear_screen() -> None:
    """Clear the terminal screen."""
    os.system("clear")


def read_key(timeout: float = 0.05) -> str:
    """Read one key from a Unix terminal without blocking.

    Returns an empty string when stdin is not an interactive terminal or when
    the terminal cannot be put into cbreak mode (for example when it is being
    piped). Never raises for terminal-related errors.
    """
    import termios
    import tty

    if not sys.stdin.isatty():
        time.sleep(timeout)
        return ""

    fd = sys.stdin.fileno()
    try:
        previous = termios.tcgetattr(fd)
    except (OSError, termios.error):
        time.sleep(timeout)
        return ""

    try:
        tty.setcbreak(fd)
        ready, _, _ = select.select([sys.stdin], [], [], timeout)
        return sys.stdin.read(1).lower() if ready else ""
    except (OSError, termios.error):
        return ""
    finally:
        try:
            termios.tcsetattr(fd, termios.TCSADRAIN, previous)
        except (OSError, termios.error):
            pass


def get_quality_crf(quality: str) -> int:
    """Return the FFmpeg CRF value for a given quality level.

    Lower CRF = higher quality.
    """
    mapping = {
        "low": 28,
        "medium": 23,
        "high": 18,
    }
    return mapping.get(quality.lower(), 23)


def get_quality_preset(quality: str) -> str:
    """Return a real-time FFmpeg preset for a given quality level.

    Screen capture needs to keep up with the display. Slower x264 presets can
    consume most of a CPU at 1080p60 even when CRF is raised; quality levels
    therefore continue to control CRF while every preset stays lightweight.
    """
    mapping = {
        "low": "ultrafast",
        "medium": "ultrafast",
        "high": "ultrafast",
    }
    return mapping.get(quality.lower(), "ultrafast")
