#!/usr/bin/env python3
"""RecCLI — A lightweight screen and audio recorder for the terminal.

Usage:
    python main.py

Requirements:
    - Python 3.10+
    - Linux (Wayland or X11)
    - FFmpeg (on PATH)
    - pip install mss sounddevice soundfile rich numpy
"""

import sys
import argparse
import math

from rich.console import Console
from utils import parse_region

console = Console()


def main() -> None:
    """Entry point for RecCLI."""
    # Check Python version
    if sys.version_info < (3, 10):
        console.print(
            "[red]RecCLI requires Python 3.10 or later.[/red]"
        )
        sys.exit(1)

    parser = argparse.ArgumentParser(description="Record screen and audio from Linux.")
    parser.add_argument("--no-menu", action="store_true", help="Run a recording directly")
    parser.add_argument("--screen", action="store_true", help="Record the screen")
    parser.add_argument("--audio", action="store_true", help="Record system audio")
    parser.add_argument("--microphone", action="store_true", help="Record microphone audio")
    parser.add_argument("--duration", type=float, help="Stop after this many seconds")
    parser.add_argument("--region", type=parse_region, metavar="X,Y,W,H", help="Capture a screen region")
    args = parser.parse_args()
    direct = args.no_menu or args.screen or args.audio or args.microphone or args.duration is not None or args.region
    if direct:
        if not (args.screen or args.audio or args.microphone):
            parser.error("choose at least one of --screen, --audio, or --microphone")
        if args.region and not args.screen:
            parser.error("--region requires --screen")
        if args.duration is not None and (not math.isfinite(args.duration) or args.duration <= 0):
            parser.error("--duration must be a positive number of seconds")

    # Import and run the menu or direct capture.
    try:
        if direct:
            from config import load_config
            from menu import run_cli_recording
            run_cli_recording(load_config(), screen=args.screen, record_system=args.audio,
                              record_mic=args.microphone, duration=args.duration, region=args.region)
        else:
            from menu import run
            run()
    except ImportError as e:
        console.print(
            f"[red]Missing dependency: {e}[/red]\n"
            "[yellow]Run: pip install -r requirements.txt[/yellow]"
        )
        sys.exit(1)
    except Exception as e:
        console.print(f"[red]Fatal error: {e}[/red]")
        sys.exit(1)


if __name__ == "__main__":
    main()
