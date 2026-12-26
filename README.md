# RecCLI

A lightweight, modern command-line screen and audio recorder for Linux.

## Features

- **Screen Recording** — Capture your entire screen as MP4
- **Audio Recording** — Record system audio and/or microphone as MP3
- **Screen + Audio** — Record screen with system audio and microphone
- **Live Status** — Real-time elapsed time and file size during recording
- **Pause/Resume** — Pause and resume recordings on the fly
- **Configurable** — FPS, quality, output folder, countdown, filename format
- **Lightweight** — No GUI, no bloat — runs entirely in the terminal

## Requirements

- Python 3.10+
- Linux with Wayland or X11
- [FFmpeg](https://ffmpeg.org/) and `ffprobe` (must be on your system PATH)
- On Wayland: `wf-recorder` and a wlroots compositor such as Hyprland
- On Linux audio: PipeWire or PulseAudio with an output monitor source

## Installation

Clone the repository and run the Linux installer:

### Linux

```bash
git clone https://github.com/urslart/RecCLI.git
cd RecCLI
./install.sh
```

The installer creates a private Python environment and installs the `reccli`
command for your user; it does not need root access.

Before running the installer, install Python 3 with its `venv` support, Git, and
FFmpeg using your distribution's package manager. For Hyprland/Wayland, also
install `wf-recorder`. For Linux system audio, make sure PipeWire or PulseAudio
is running and that `pactl` and `parec` are available. Package names differ
between distributions; the installer reports missing tools it can detect.

On CachyOS/Arch Linux, the system tools can be installed with:

```bash
sudo pacman -S --needed git python python-pip ffmpeg wf-recorder pipewire pipewire-pulse wireplumber portaudio
```

For a Hyprland session, make sure PipeWire, `pipewire-pulse`, and WirePlumber
are running. Wayland screen capture uses `wf-recorder`; X11 uses MSS.
Linux system audio records directly from the current default speaker's `.monitor`
source through PipeWire's PulseAudio compatibility interface (`parec`/`pactl`).

The installer puts a private Python environment in
`~/.local/share/reccli/venv` and the `reccli` command in `~/.local/bin`.
If `~/.local/bin` is not already on your PATH, add it using the command printed
by the installer. Then launch RecCLI from any folder:

```bash
reccli
```

Settings are stored in `~/.config/reccli/config.json` and new recordings go to
`~/Videos/RecCLI`. An existing project-local `config.json` from an older
installation is migrated on first run.

To update a clone installation, run `git pull` inside the cloned folder, then
rerun `./install.sh` to refresh dependencies. The code changes take effect from
the clone immediately because the Python environment installs the project in
editable mode.

## Usage

```bash
reccli
```

When running directly from a clone without installing the command, use
`python3 main.py` from the project folder.

For scripts, pass a recording mode to skip the menu. For example, record the
screen with system audio for 30 seconds:

```bash
reccli --screen --audio --duration 30
```

Other examples:

```bash
reccli --screen --region 100,100,800,600
reccli --audio --duration 60
reccli --microphone
reccli --screen --microphone --no-menu
reccli --version
```

| Option         | Meaning                                              |
|----------------|------------------------------------------------------|
| `--no-menu`    | Skip the menu and record immediately                 |
| `--screen`     | Record the screen                                    |
| `--audio`      | Record system audio                                  |
| `--microphone` | Record microphone audio                              |
| `--duration N` | Stop after `N` seconds (positive number)             |
| `--region X,Y,W,H` | Capture a region (requires `--screen`)           |
| `--verbose`    | Show a full traceback on fatal errors                |
| `--version`    | Print the version and exit                           |

`--audio` records system audio; `--microphone` records the mic. Combine them
with `--screen` for video, or use either audio option by itself for audio-only
recording. A timed recording stops automatically; without `--duration`, press
Ctrl+C to stop. Region coordinates are relative to the primary monitor on X11
and use the compositor's screen coordinates with `wf-recorder` on Wayland.
Output filenames are made unique automatically, so two recordings started in
the same second do not overwrite each other.

The application will display a menu:

```
╭──────────────────────────────────────╮
│ RecCLI                               │
│                                      │
│   1. Screen Recording                │
│   2. Audio Recording                 │
│   3. Settings                        │
│   4. Exit                            │
│                                      │
│ ───────────────────────────────      │
│ Current Settings                     │
│                                      │
│   FPS      : 60                      │
│   Quality  : High                    │
│   Output   : ~/Videos/RecCLI/       │
╰──────────────────────────────────────╯
```

### Screen Recording

Choose from:
- Screen only (no audio)
- Screen + System Audio
- Screen + System Audio + Microphone

### Audio Recording

Choose from:
- System Audio only
- Microphone only
- System Audio + Microphone

All audio recordings are saved as MP3.

### During Recording

```
╭──────────────────────────────────────╮
│ ●  Recording                         │
│                                      │
│   Elapsed Time                       │
│   00:05:31                           │
│                                      │
│   File Size                          │
│   182 MB                             │
│                                      │
│   Output                             │
│   ~/Videos/RecCLI/recording_...mp4   │
│                                      │
│ ───────────────────────────────      │
│   P = Pause    S = Stop              │
╰──────────────────────────────────────╯
```

- Press **P** to pause/resume
- Press **S** to stop and save
- After saving, enter a name for the recording or press Enter to keep the timestamp name

## Settings

Configurable through the Settings menu:

| Setting          | Default                                        | Options               |
|------------------|------------------------------------------------|-----------------------|
| FPS              | 60                                             | 15, 24, 30, 60       |
| Video Quality    | High                                           | Low, Medium, High     |
| Output Folder    | ~/Videos/RecCLI/                               | Any valid path        |
| Countdown        | 3 seconds                                      | 0–10 seconds          |
| Filename Format  | recording_{YYYY}-{MM}-{DD}_{HH}-{MM}-{SS}     | Custom pattern        |

Filename placeholders are `{YYYY}` year, `{MM}` month, `{DD}` day, `{HH}`
hour, `{MIN}` minute, and `{SS}` second. The legacy default reuses `{MM}`
twice, where the second occurrence means minute; use `{MIN}` for minutes in
custom formats. Path separators and `..` are rejected. `~` in the output
folder is expanded to your home directory.

Settings are stored in the per-user config folder and persist between sessions.
If the config file is unreadable, it is backed up as `config.invalid` and the
defaults are used.

## Project Structure

```
reccli/
├── main.py            # Entry point
├── menu.py            # Menu display and navigation
├── recorder.py        # Screen recording (MSS + FFmpeg)
├── audio.py           # Audio recording (SoundDevice + SoundFile)
├── settings.py        # Settings menu
├── config.py          # Configuration management
├── utils.py           # Utility functions
├── pyproject.toml     # Python package and `reccli` command metadata
├── requirements.txt   # Python dependencies
├── install.sh         # User-level Linux installer
├── tests/             # Unit tests for helpers and state logic
├── .github/workflows/ # CI: lint and test on push/pull request
├── README.md          # This file
├── LICENSE            # MIT license
└── .gitignore         # Excludes local recordings and build artifacts
```

## Development

Install the project with its development dependencies and run the tests:

```bash
python -m pip install -e ".[dev]"
ruff check .
python -m unittest discover -s tests -v
```

## How It Works

1. **Screen Capture**: Uses [MSS](https://python-mss.readthedocs.io/) on X11. On Wayland, it uses `wf-recorder` to capture through the compositor's screencopy protocol. Pauses finalize numbered video segments, which are joined with normalized timestamps when recording stops.

2. **Video Encoding**: FFmpeg produces H.264 MP4 using the selected CRF quality and a lightweight real-time x264 preset.

3. **Audio Capture**: Uses SoundDevice for microphone input and captures the default PipeWire monitor through the PulseAudio compatibility tools for system audio. Audio-only recordings are converted to MP3; screen + audio uses a lossless WAV intermediate to avoid MP3 encoder delay.

4. **Audio/Video Muxing**: When recording screen + audio, the video and audio are recorded separately and then muxed together by FFmpeg. Startup offsets are applied explicitly, and any padding is bounded by the video duration.

5. **Terminal UI**: Built with [Rich](https://rich.readthedocs.io/) for a clean, modern terminal interface.

## Troubleshooting

- **No sound in the recording** — make sure PipeWire/PulseAudio is running and
  that `pactl` and `parec` are installed. `pactl list short sources` should show
  a `.monitor` source for your default sink.
- **Microphone records system audio** — RecCLI deliberately skips monitor and
  loopback sources when selecting a microphone. If no real input device is
  visible, check the PulseAudio/PortAudio input list.
- **Wayland capture fails** — `wf-recorder` needs a wlroots compositor with the
  screencopy protocol enabled (Hyprland, Sway, River, …). Check the compositor
  logs for permission/protocol errors.
- **`ffprobe` not found** — install the FFmpeg package for precise duration
  trimming. Without it, RecCLI uses a shortest-stream mux fallback, which can
  be less precise about the final audio padding.
- **Audio/video drift after pausing** — X11 keeps its active frame timeline;
  Wayland finalizes a fresh video segment on each resume instead of suspending
  the encoder. Audio uses the existing pause/resume handling, and the muxer
  bounds padding by the video duration. If drift remains, check that `ffprobe`
  is installed and that no other application is holding the audio device.

## License

MIT License
