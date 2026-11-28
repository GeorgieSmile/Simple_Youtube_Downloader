# Simple YouTube Downloader

A lean, resilient CLI wrapper around `yt-dlp` for downloading YouTube channels, playlists, and individual videos. Built for unattended runs on a home connection — handles resuming, rate limits, safe filenames, and graceful stops.

## Requirements

- Python 3.11+
- [ffmpeg](https://ffmpeg.org/download.html) on your `PATH`
- [deno](https://deno.com) on your `PATH` (recommended by `yt-dlp` for YouTube JS challenges)
- [uv](https://github.com/astral-sh/uv) (or `pip`)

## Setup

```bash
# Clone and install into a local virtualenv
uv sync

# Or install globally as the `syd` command
uv tool install .
```

You can run it either as `syd ...` (when installed) or `uv run downloader.py ...`.

## Usage

### Direct targets (videos, playlists, or channels)

```bash
# Single video as audio (default: .opus, no unnecessary transcoding)
syd https://youtu.be/dQw4w9WgXcQ

# Download audio as lossless FLAC (e.g. for TTS / audio pipelines)
syd @mkbhd --format flac

# Download video (default: .mp4 up to 1080p)
syd --video https://youtu.be/dQw4w9WgXcQ
syd --video --max-height 720 --format mkv https://www.youtube.com/playlist?list=PL...

# Save subtitles and full .info.json metadata alongside files
syd @mkbhd --subtitles --sub-langs en,th --metadata

# Preview what would be downloaded without writing files
syd @mkbhd --dry-run
```

### Batch mode (`channels.txt`)

Add one channel handle, channel URL, playlist URL, or video URL per line in `channels.txt` (`#` for comments), then run:

```bash
# Process everything in channels.txt
syd

# Incremental — only videos uploaded in the last 30 days (never locks channels out of future runs)
syd --since 30

# Pass cookies to bypass bot detection (pick one)
syd --browser firefox
syd --cookies cookies.txt
```

## Configuration (`config.toml`)

Copy `config.example.toml` to `config.toml` (gitignored) to customize personal defaults. CLI flags always override `config.toml`.

```bash
cp config.example.toml config.toml
```

## Output structure

```
downloads/
└── ChannelName/
    └── Video Title [videoID].opus
```

Embedded metadata (title, channel, upload date) is written into every file, while filenames are safely byte-trimmed without truncating the embedded title.

## How resuming works

| File | Tracks |
|---|---|
| `archive.txt` | Every downloaded video ID — already-downloaded videos are skipped automatically. |
| `completed_channels.txt` | Channels that finished a full run cleanly (never written during `--since`, `--dry-run`, or failed/rate-limited runs). |
| `downloader.log` | Rotating log file (5 MB × 3 backups) with full `yt-dlp` details. |

## Stopping safely

- Press `Ctrl+C` **once** to finish the current download and exit cleanly.
- Press `Ctrl+C` **twice** to abort immediately and remove any partial file.

## Development

```bash
uv run ruff check .
uv run pyright
uv run pytest
```
