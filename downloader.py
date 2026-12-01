from __future__ import annotations

import argparse
import logging
import os
import re
import shutil
import signal
import threading
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlparse, urlunparse

import yt_dlp
from rich.console import Console
from rich.markup import escape
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    SpinnerColumn,
    TaskID,
    TextColumn,
    TimeRemainingColumn,
    TransferSpeedColumn,
)
from rich.table import Table
from yt_dlp.utils import DownloadCancelled

# ── Defaults & Constants ───────────────────────────────────────────────────────

CHANNELS_FILE = "channels.txt"
COMPLETED_FILE = "completed_channels.txt"
OUTPUT_DIR = "downloads"
ARCHIVE_FILE = "archive.txt"
LOG_FILE = "downloader.log"
DEFAULT_CONFIG_FILE = "config.toml"

SLEEP_MIN = 5  # min seconds between downloads
SLEEP_MAX = 15  # max seconds between downloads
SLEEP_REQUESTS = 2  # seconds between HTTP requests within an extraction
RATE_LIMIT = 2 * 1024 * 1024  # 2 MB/s (0 = unlimited)
MAX_FILENAME_BYTES = 150  # max UTF-8 byte length for output filenames
MIN_DURATION = 120  # seconds — skip videos shorter than 2 min (channels/playlists)
MAX_DURATION = 5400  # seconds — skip videos longer than 90 min (channels/playlists)
MAX_RETRIES = 3  # retry attempts per target
RETRY_WAIT = 30  # base seconds to wait before retrying (exponential backoff)
MAX_RETRY_WAIT = 300  # cap exponential backoff at 5 min
DATE_CUTOFF_STREAK = 5  # consecutive old videos before stopping a channel in --since mode
LOG_MAX_BYTES = 5 * 1024 * 1024  # 5 MB rotating log
LOG_BACKUP_COUNT = 3

AUDIO_FORMATS = ("opus", "m4a", "mp3", "flac", "wav")
VIDEO_FORMATS = ("mp4", "mkv", "webm")
CHANNEL_TABS = ("/videos", "/shorts", "/streams", "/playlists", "/releases", "/podcasts")
CHANNEL_NON_VIDEO_TABS = ("/featured", "/about", "/community", "/channels", "/home")
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}
SCHEMELESS_YOUTUBE_PREFIXES = (
    "youtube.com/",
    "www.youtube.com/",
    "m.youtube.com/",
    "music.youtube.com/",
    "youtu.be/",
    "www.youtu.be/",
)
BOT_BLOCK_PATTERNS = (
    "sign in to confirm",
    "not a bot",
)
RATE_LIMIT_PATTERNS = (
    "http error 429",
    "too many requests",
    "http error 403",
    "rate limit",
    "rate-limit",
)
# Matches yt-dlp's windowsfilenames fullwidth replacements so byte-trimming stays exact
WINDOWS_FILENAME_MAP = str.maketrans(
    {
        ":": "：",
        "?": "？",
        "*": "＊",
        '"': "＂",
        "<": "＜",
        ">": "＞",
        "|": "｜",
        "/": "⧸",
        "\\": "⧹",
    }
)

TargetKind = Literal["channel", "playlist", "video", "url"]
Mode = Literal["audio", "video"]

log = logging.getLogger("simple_youtube_downloader")


# ── Configuration ──────────────────────────────────────────────────────────────


@dataclass
class AppConfig:
    targets: list[str] = field(default_factory=list)
    channels_file: str = CHANNELS_FILE
    completed_file: str = COMPLETED_FILE
    output_dir: str = OUTPUT_DIR
    archive_file: str = ARCHIVE_FILE
    log_file: str = LOG_FILE
    mode: Mode = "audio"
    fmt: str = "opus"
    max_height: int = 1080
    since: int | None = None
    browser: str | None = None
    cookiefile: str | None = None
    min_duration: int = MIN_DURATION
    max_duration: int = MAX_DURATION
    rate_limit: int = RATE_LIMIT
    sleep_min: int = SLEEP_MIN
    sleep_max: int = SLEEP_MAX
    sleep_requests: int = SLEEP_REQUESTS
    max_filename_bytes: int = MAX_FILENAME_BYTES
    max_retries: int = MAX_RETRIES
    retry_wait: int = RETRY_WAIT
    subtitles: bool = False
    sub_langs: str = "en"
    metadata: bool = False
    dry_run: bool = False


CONFIG_KEY_MAP: dict[str, str] = {
    "channels_file": "channels_file",
    "completed_file": "completed_file",
    "output_dir": "output_dir",
    "archive_file": "archive_file",
    "log_file": "log_file",
    "mode": "mode",
    "format": "fmt",
    "max_height": "max_height",
    "since": "since",
    "browser": "browser",
    "cookies": "cookiefile",
    "cookiefile": "cookiefile",
    "min_duration": "min_duration",
    "max_duration": "max_duration",
    "rate_limit": "rate_limit",
    "sleep_min": "sleep_min",
    "sleep_max": "sleep_max",
    "sleep_requests": "sleep_requests",
    "max_filename_bytes": "max_filename_bytes",
    "max_retries": "max_retries",
    "retry_wait": "retry_wait",
    "subtitles": "subtitles",
    "sub_langs": "sub_langs",
    "metadata": "metadata",
}

INT_CONFIG_ATTRS = {
    "max_height",
    "since",
    "min_duration",
    "max_duration",
    "sleep_min",
    "sleep_max",
    "sleep_requests",
    "max_filename_bytes",
    "max_retries",
    "retry_wait",
}
BOOL_CONFIG_ATTRS = {"subtitles", "metadata"}
STR_CONFIG_ATTRS = {
    "channels_file",
    "completed_file",
    "output_dir",
    "archive_file",
    "log_file",
    "mode",
    "fmt",
    "browser",
    "cookiefile",
    "sub_langs",
}


def parse_rate_limit(value: int | float | str) -> int:
    """Parse a bandwidth limit like '2M', '500K', '0', or raw bytes/sec."""
    if isinstance(value, bool):
        raise ValueError("rate_limit must be an integer or string (examples: 2M, 500K, 0)")
    if isinstance(value, (int, float)):
        if value < 0:
            raise ValueError("rate_limit must be >= 0")
        return int(value)
    if not isinstance(value, str):
        raise ValueError(f"Invalid rate limit type: {type(value).__name__}")
    text = value.strip().upper()
    if text in ("0", "NONE", "UNLIMITED", ""):
        return 0
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([KMG])?B?(?:/S)?", text)
    if not match:
        raise ValueError(f"Invalid rate limit: {value!r} (examples: 2M, 500K, 0)")
    num = float(match.group(1))
    unit = match.group(2)
    multipliers = {None: 1, "K": 1024, "M": 1024**2, "G": 1024**3}
    return int(num * multipliers[unit])


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="syd",
        description="Simple YouTube Downloader — channels, playlists, and videos.",
    )
    parser.add_argument(
        "targets",
        nargs="*",
        help="Optional YouTube URLs or @handles. Reads channels.txt when omitted.",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--audio",
        action="store_const",
        const="audio",
        dest="mode",
        help="Download audio only (default).",
    )
    mode_group.add_argument(
        "--video",
        action="store_const",
        const="video",
        dest="mode",
        help="Download video + audio.",
    )
    parser.add_argument(
        "-f",
        "--format",
        dest="fmt",
        type=str,
        default=None,
        help=(
            "Output format. Audio: opus (default), m4a, mp3, flac, wav. "
            "Video: mp4 (default), mkv, webm."
        ),
    )
    parser.add_argument(
        "--max-height",
        type=int,
        default=None,
        metavar="PX",
        help="Max video height in pixels for --video mode (default: 1080, 0 = best).",
    )
    parser.add_argument(
        "-o",
        "--output",
        dest="output_dir",
        type=str,
        default=None,
        metavar="DIR",
        help=f"Output directory (default: {OUTPUT_DIR}).",
    )
    parser.add_argument(
        "--file",
        dest="channels_file",
        type=str,
        default=None,
        metavar="PATH",
        help=(
            "Targets list file used when no positional targets are given "
            f"(default: {CHANNELS_FILE})."
        ),
    )
    parser.add_argument(
        "--config",
        type=str,
        default=None,
        metavar="PATH",
        help=f"Path to TOML config file (auto-loads ./{DEFAULT_CONFIG_FILE} if present).",
    )
    parser.add_argument(
        "--since",
        type=int,
        default=None,
        metavar="DAYS",
        help="Incremental mode: only download videos uploaded in the last N days.",
    )
    parser.add_argument(
        "--min-duration",
        type=int,
        default=None,
        metavar="SEC",
        help=f"Skip videos shorter than SEC seconds (default: {MIN_DURATION}, 0 = no limit).",
    )
    parser.add_argument(
        "--max-duration",
        type=int,
        default=None,
        metavar="SEC",
        help=f"Skip videos longer than SEC seconds (default: {MAX_DURATION}, 0 = no limit).",
    )
    parser.add_argument(
        "--rate-limit",
        type=str,
        default=None,
        metavar="RATE",
        help="Bandwidth limit per stream, e.g. 2M, 500K, 0 for unlimited (default: 2M).",
    )
    parser.add_argument(
        "--browser",
        type=str,
        default=None,
        metavar="BROWSER",
        help="Load cookies from browser (e.g. firefox, chrome).",
    )
    parser.add_argument(
        "--cookies",
        dest="cookiefile",
        type=str,
        default=None,
        metavar="FILE",
        help="Path to a Netscape-format cookies.txt file.",
    )
    parser.add_argument(
        "--subtitles",
        action="store_true",
        default=None,
        help="Download manual and auto-generated subtitles (.vtt).",
    )
    parser.add_argument(
        "--sub-langs",
        type=str,
        default=None,
        metavar="LANGS",
        help="Comma-separated subtitle languages when --subtitles is enabled (default: en).",
    )
    parser.add_argument(
        "--metadata",
        action="store_true",
        default=None,
        help="Save full yt-dlp .info.json metadata alongside each file.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Simulate run and show what would be downloaded without writing files.",
    )
    return parser


def load_toml_config(
    config_path: Path,
    warn_fn: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    with config_path.open("rb") as f:
        raw = tomllib.load(f)
    parsed: dict[str, Any] = {}
    for key, val in raw.items():
        if key not in CONFIG_KEY_MAP:
            msg = f"Ignoring unknown config key in {config_path}: {key}"
            if warn_fn is not None:
                warn_fn(msg)
            else:
                log.warning(msg)
            continue
        attr = CONFIG_KEY_MAP[key]
        if attr == "rate_limit":
            parsed[attr] = parse_rate_limit(val)
        elif attr in INT_CONFIG_ATTRS:
            if isinstance(val, bool) or not isinstance(val, int):
                raise ValueError(f"Config key {key!r} must be an integer, got {type(val).__name__}")
            parsed[attr] = val
        elif attr in BOOL_CONFIG_ATTRS:
            if not isinstance(val, bool):
                raise ValueError(f"Config key {key!r} must be a boolean, got {type(val).__name__}")
            parsed[attr] = val
        elif attr in STR_CONFIG_ATTRS:
            if not isinstance(val, str):
                raise ValueError(f"Config key {key!r} must be a string, got {type(val).__name__}")
            parsed[attr] = val
        else:
            parsed[attr] = val
    return parsed


def resolve_config(
    argv: Sequence[str] | None = None,
    warn_fn: Callable[[str], None] | None = None,
) -> tuple[AppConfig, bool]:
    """Build AppConfig with precedence: defaults < config.toml < CLI flags.

    Returns (config, explicit_duration_flags).
    """
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    cfg = AppConfig()

    config_path: Path | None = None
    if args.config is not None:
        config_path = Path(args.config)
        if not config_path.exists():
            parser.error(f"Config file not found: {config_path}")
    elif Path(DEFAULT_CONFIG_FILE).exists():
        config_path = Path(DEFAULT_CONFIG_FILE)

    config_values: dict[str, Any] = {}
    if config_path is not None:
        try:
            config_values = load_toml_config(config_path, warn_fn=warn_fn)
        except (tomllib.TOMLDecodeError, ValueError) as exc:
            parser.error(f"Invalid config file {config_path}: {exc}")
        for attr, val in config_values.items():
            setattr(cfg, attr, val)

    # Normalize mode/format and adapt default format when CLI switches mode
    if isinstance(cfg.mode, str):
        cfg.mode = cast(Mode, cfg.mode.lower())
    if isinstance(cfg.fmt, str):
        cfg.fmt = cfg.fmt.lower()

    if args.mode is not None:
        cfg.mode = args.mode
    if args.fmt is not None:
        cfg.fmt = args.fmt.lower()
    elif "fmt" not in config_values or (
        args.mode is not None
        and (
            (cfg.mode == "video" and cfg.fmt not in VIDEO_FORMATS)
            or (cfg.mode == "audio" and cfg.fmt not in AUDIO_FORMATS)
        )
    ):
        cfg.fmt = "mp4" if cfg.mode == "video" else "opus"

    cli_overrides = (
        "max_height",
        "output_dir",
        "channels_file",
        "since",
        "min_duration",
        "max_duration",
        "browser",
        "cookiefile",
        "subtitles",
        "sub_langs",
        "metadata",
    )
    for attr in cli_overrides:
        val = getattr(args, attr)
        if val is not None:
            setattr(cfg, attr, val)

    if args.rate_limit is not None:
        try:
            cfg.rate_limit = parse_rate_limit(args.rate_limit)
        except ValueError as exc:
            parser.error(str(exc))

    cfg.dry_run = bool(args.dry_run)
    cfg.targets = list(args.targets)
    explicit_duration_flags = args.min_duration is not None or args.max_duration is not None
    return cfg, explicit_duration_flags


# ── Logging & Preflight ────────────────────────────────────────────────────────


def configure_file_logging(log_file: str) -> None:
    log.setLevel(logging.INFO)
    log.handlers.clear()
    log.propagate = False
    handler = RotatingFileHandler(
        log_file,
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s  %(levelname)-7s  %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    log.addHandler(handler)


def run_preflight_checks(cfg: AppConfig) -> tuple[list[str], list[str]]:
    """Validate configuration and external tools. Returns (errors, warnings)."""
    errors: list[str] = []
    warnings: list[str] = []

    if cfg.mode not in ("audio", "video"):
        errors.append(f"Unsupported mode {cfg.mode!r}. Choose from: audio, video.")
    elif cfg.mode == "audio" and cfg.fmt not in AUDIO_FORMATS:
        errors.append(
            f"Unsupported audio format {cfg.fmt!r}. Choose from: {', '.join(AUDIO_FORMATS)}."
        )
    elif cfg.mode == "video" and cfg.fmt not in VIDEO_FORMATS:
        errors.append(
            f"Unsupported video format {cfg.fmt!r}. Choose from: {', '.join(VIDEO_FORMATS)}."
        )

    if cfg.browser and cfg.cookiefile:
        errors.append("Cannot use both --browser and --cookies at the same time. Pick one.")
    if cfg.cookiefile and not Path(cfg.cookiefile).is_file():
        errors.append(f"Cookies file not found: {cfg.cookiefile}")

    if cfg.since is not None and cfg.since < 0:
        errors.append("--since must be >= 0.")
    if cfg.min_duration < 0 or cfg.max_duration < 0:
        errors.append("--min-duration and --max-duration must be >= 0.")
    if cfg.min_duration > 0 and cfg.max_duration > 0 and cfg.min_duration > cfg.max_duration:
        errors.append(
            f"--min-duration ({cfg.min_duration}s) cannot exceed "
            f"--max-duration ({cfg.max_duration}s)."
        )
    if cfg.max_height < 0:
        errors.append("--max-height must be >= 0.")
    if cfg.max_filename_bytes < 40:
        errors.append("max_filename_bytes must be at least 40.")
    if cfg.max_retries < 1:
        errors.append("max_retries must be >= 1.")
    if cfg.retry_wait < 0:
        errors.append("retry_wait must be >= 0.")
    if cfg.sleep_min < 0 or cfg.sleep_max < 0 or cfg.sleep_requests < 0:
        errors.append("sleep_min, sleep_max, and sleep_requests must be >= 0.")
    if cfg.sleep_max < cfg.sleep_min:
        errors.append(
            f"sleep_max ({cfg.sleep_max}s) cannot be less than sleep_min ({cfg.sleep_min}s)."
        )

    if not cfg.dry_run and shutil.which("ffmpeg") is None:
        errors.append("ffmpeg not found on PATH. Install ffmpeg before downloading.")

    if shutil.which("deno") is None:
        warnings.append(
            "deno not found on PATH — yt-dlp may need deno (or another JS runtime) "
            "for YouTube challenges."
        )

    return errors, warnings


# ── Targets, URL Normalization & Completion State ──────────────────────────────


@dataclass(frozen=True)
class Target:
    raw: str
    url: str
    kind: TargetKind
    canonical_key: str


def parse_target(raw: str) -> Target:
    """Classify and normalize a YouTube handle, channel URL, playlist URL, or video URL."""
    cleaned = raw.strip()
    if cleaned.lower().startswith(SCHEMELESS_YOUTUBE_PREFIXES):
        cleaned = f"https://{cleaned}"

    if cleaned.startswith(("http://", "https://")):
        parsed = urlparse(cleaned)
        host = parsed.netloc.lower()
        path = parsed.path.rstrip("/")

        if host in ("youtu.be", "www.youtu.be"):
            return Target(
                raw=raw.strip(), url=cleaned, kind="video", canonical_key=f"video:{cleaned}"
            )

        if host in YOUTUBE_HOSTS:
            lower_path = path.lower()
            if lower_path == "/watch" or lower_path.startswith(("/shorts/", "/live/", "/embed/")):
                return Target(
                    raw=raw.strip(), url=cleaned, kind="video", canonical_key=f"video:{cleaned}"
                )
            if lower_path == "/playlist":
                return Target(
                    raw=raw.strip(),
                    url=cleaned,
                    kind="playlist",
                    canonical_key=f"playlist:{cleaned}",
                )
            if lower_path.endswith(CHANNEL_TABS):
                normalized_url = urlunparse(("https", "www.youtube.com", path, "", "", ""))
                return Target(
                    raw=raw.strip(),
                    url=normalized_url,
                    kind="channel",
                    canonical_key=f"channel:{lower_path}",
                )
            if lower_path.startswith(("/@", "/channel/", "/c/", "/user/")) and path:
                for non_video_tab in CHANNEL_NON_VIDEO_TABS:
                    if lower_path.endswith(non_video_tab):
                        path = path[: -len(non_video_tab)]
                        break
                tab_path = f"{path}/videos"
                normalized_url = urlunparse(("https", "www.youtube.com", tab_path, "", "", ""))
                return Target(
                    raw=raw.strip(),
                    url=normalized_url,
                    kind="channel",
                    canonical_key=f"channel:{tab_path.lower()}",
                )

        return Target(raw=raw.strip(), url=cleaned, kind="url", canonical_key=f"url:{cleaned}")

    handle = cleaned if cleaned.startswith("@") else f"@{cleaned}"
    tab_path = f"/{handle}/videos"
    return Target(
        raw=raw.strip(),
        url=f"https://www.youtube.com{tab_path}",
        kind="channel",
        canonical_key=f"channel:{tab_path.lower()}",
    )


def truncate_filename_title(
    title: str,
    video_id: str,
    ext: str,
    max_filename_bytes: int,
) -> str:
    """Return a Windows-safe title byte-trimmed so '<title> [<id>].<ext>' <= max_filename_bytes."""
    sanitized = re.sub(r"[\x00-\x1f\x7f]+", " ", title).translate(WINDOWS_FILENAME_MAP).strip()
    ext_len = max(len(ext), 4)  # reserve at least 4 bytes (e.g. .opus / .flac / .webm)
    suffix_bytes = len(f" [{video_id}].".encode()) + ext_len
    max_title_bytes = max(1, max_filename_bytes - suffix_bytes)
    encoded = sanitized.encode("utf-8")
    if len(encoded) > max_title_bytes:
        sanitized = encoded[:max_title_bytes].decode("utf-8", errors="ignore")
    return sanitized.rstrip(" .") or video_id or "video"


def load_targets_from_file(path: str) -> list[str]:
    file_path = Path(path)
    if not file_path.exists():
        raise FileNotFoundError(f"{path} not found.")
    targets: list[str] = []
    with file_path.open("r", encoding="utf-8") as f:
        for line in f:
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                targets.append(stripped)
    return targets


def load_completed_channels(path: str) -> set[str]:
    file_path = Path(path)
    if not file_path.exists():
        return set()
    keys: set[str] = set()
    with file_path.open("r", encoding="utf-8") as f:
        for line in f:
            entry = line.strip()
            if not entry:
                continue
            if entry.startswith(("channel:", "playlist:", "video:", "url:")):
                keys.add(entry)
            else:
                # Backward compatibility: normalize legacy raw channel entries
                keys.add(parse_target(entry).canonical_key)
    return keys


def mark_channel_completed(path: str, target: Target) -> None:
    with Path(path).open("a", encoding="utf-8") as f:
        f.write(target.canonical_key + "\n")


# ── Stats, Filters & yt-dlp Hooks ──────────────────────────────────────────────


def make_stats() -> dict[str, Any]:
    return {
        "downloaded": 0,
        "planned": 0,
        "skipped": 0,
        "errors": 0,
        "attempt_errors": 0,
        "bot_blocked": False,
        "rate_limited": False,
        "last_error": None,
        "_consecutive_old": 0,
        "_counted_ids": set(),
        "_skipped_ids": set(),
        "_planned_ids": set(),
    }


def is_bot_block_error(msg: str) -> bool:
    lower = msg.lower()
    return any(pattern in lower for pattern in BOT_BLOCK_PATTERNS)


def is_rate_limit_error(msg: str) -> bool:
    lower = msg.lower()
    return any(pattern in lower for pattern in RATE_LIMIT_PATTERNS)


def should_mark_completed(
    *,
    target: Target,
    success: bool,
    stats: dict[str, Any],
    since_days: int | None,
    dry_run: bool,
    stopped: bool,
) -> bool:
    if target.kind != "channel":
        return False
    if not success or dry_run or stopped or since_days is not None:
        return False
    if stats["rate_limited"] or stats.get("bot_blocked"):
        return False
    # Check final attempt errors so a recovered retry on an archived channel still completes,
    # while a channel with 0 downloads and unresolved errors is never marked complete.
    final_errors = stats.get("attempt_errors", stats["errors"])
    return not (stats["downloaded"] == 0 and final_errors > 0)


def make_match_filter(
    *,
    min_duration: int,
    max_duration: int,
    since_days: int | None,
    stop_event: threading.Event,
    stats: dict[str, Any],
    max_filename_bytes: int = MAX_FILENAME_BYTES,
    output_ext: str = "opus",
    date_done_ref: list[bool] | None = None,
    dry_run: bool = False,
    ui: DownloadUI | None = None,
) -> Callable[..., str | None]:
    """Filter videos by duration and upload date without mutating info['title']."""
    cutoff_date: str | None = None
    if since_days is not None:
        cutoff_date = (datetime.now() - timedelta(days=since_days)).strftime("%Y%m%d")

    def record_skip(info: dict[str, Any], reason: str) -> str:
        vid = str(info.get("id") or info.get("webpage_url") or id(info))
        if vid not in stats["_skipped_ids"]:
            stats["_skipped_ids"].add(vid)
            stats["skipped"] += 1
        return reason

    def match_filter(info: dict[str, Any], *, incomplete: bool) -> str | None:
        if stop_event.is_set():
            raise DownloadCancelled("Stop requested by user")
        if stats.get("bot_blocked"):
            raise DownloadCancelled("YouTube bot verification requested")
        if stats["rate_limited"]:
            raise DownloadCancelled("Rate limit detected")

        duration = info.get("duration")
        if duration is not None:
            try:
                dur = float(duration)
            except (TypeError, ValueError):
                dur = None
            if dur is not None:
                if min_duration > 0 and dur < min_duration:
                    return record_skip(
                        info, f"Duration {dur:.0f}s is under {min_duration}s"
                    )
                if max_duration > 0 and dur > max_duration:
                    return record_skip(
                        info, f"Duration {dur:.0f}s is over {max_duration}s"
                    )

        # Evaluate date cutoff only on full metadata so incomplete passes never double-count
        if cutoff_date is not None and not incomplete:
            upload_date = info.get("upload_date")
            if isinstance(upload_date, str) and upload_date < cutoff_date:
                stats["_consecutive_old"] += 1
                if stats["_consecutive_old"] >= DATE_CUTOFF_STREAK:
                    if date_done_ref is not None:
                        date_done_ref[0] = True
                    raise DownloadCancelled(
                        f"Date cutoff reached ({DATE_CUTOFF_STREAK} consecutive old videos)"
                    )
                return record_skip(
                    info, f"Upload date {upload_date} is before cutoff {cutoff_date}"
                )
            if isinstance(upload_date, str):
                stats["_consecutive_old"] = 0

        # Populate byte-safe filename title in a separate key without mutating info["title"]
        title = info.get("title")
        if isinstance(title, str):
            video_id = str(info.get("id") or "")
            info["syd_title"] = truncate_filename_title(
                title, video_id, output_ext, max_filename_bytes
            )

        if dry_run and not incomplete:
            vid = str(info.get("id") or info.get("webpage_url") or id(info))
            if vid not in stats["_planned_ids"]:
                stats["_planned_ids"].add(vid)
                stats["planned"] += 1
                display_title = str(info.get("title") or vid)
                log.info(f"  [dry-run] {display_title}")
                if ui is not None:
                    ui.log_event("dry-run", display_title)

        return None

    return match_filter


class YtdlpLogger:
    """Forward yt-dlp messages to file logger, track errors, and detect rate limits."""

    def __init__(
        self,
        stats: dict[str, Any],
        pp_in_progress: dict[str, str | None] | None = None,
        ui: DownloadUI | None = None,
    ) -> None:
        self.stats = stats
        self.pp_in_progress = pp_in_progress
        self.ui = ui

    def debug(self, msg: str) -> None:
        if msg.startswith("[debug]"):
            return
        log.debug(msg)

    def info(self, msg: str) -> None:
        log.info(msg)

    def warning(self, msg: str) -> None:
        log.warning(msg)
        if is_bot_block_error(msg):
            self.stats["bot_blocked"] = True
            self.stats["last_error"] = msg
        elif is_rate_limit_error(msg):
            self.stats["rate_limited"] = True
            self.stats["last_error"] = msg

    def error(self, msg: str) -> None:
        self.stats["errors"] += 1
        self.stats["attempt_errors"] = self.stats.get("attempt_errors", 0) + 1
        self.stats["last_error"] = msg
        if is_bot_block_error(msg):
            self.stats["bot_blocked"] = True
        elif is_rate_limit_error(msg):
            self.stats["rate_limited"] = True
        if self.pp_in_progress is not None:
            self.pp_in_progress["path"] = None
        log.error(msg)
        if self.ui is not None:
            self.ui.log_event("error", msg)


def make_progress_hook(
    pp_in_progress: dict[str, str | None],
    ui: DownloadUI | None = None,
) -> Callable[[dict[str, Any]], None]:
    """Update live UI progress without double-counting errors or premature saves."""

    def hook(d: dict[str, Any]) -> None:
        status = d.get("status")
        if status == "downloading":
            # Starting a new download guarantees any previous postprocessing path is stale
            pp_in_progress["path"] = None
            if ui is not None:
                info = d.get("info_dict") or {}
                title = str(info.get("title") or Path(str(d.get("filename", "video"))).name)
                total = d.get("total_bytes") or d.get("total_bytes_estimate")
                downloaded = d.get("downloaded_bytes") or 0
                ui.update_download_progress(title, downloaded, total)
        elif status == "finished" and ui is not None:
            ui.finish_download_progress()

    return hook


def make_postprocessor_hook(
    stats: dict[str, Any],
    pp_in_progress: dict[str, str | None],
    ui: DownloadUI | None = None,
) -> Callable[[dict[str, Any]], None]:
    """Track active postprocessing file for cleanup and count saves only after final MoveFiles."""

    def hook(d: dict[str, Any]) -> None:
        status = d.get("status")
        pp_name = d.get("postprocessor")
        info = d.get("info_dict") or {}
        filepath = info.get("filepath") or info.get("_filename") or d.get("filepath")

        if status == "started":
            pp_in_progress["path"] = str(filepath) if filepath else None
        elif status == "finished":
            pp_in_progress["path"] = None
            # MoveFilesAfterDownloadPP ('MoveFiles') is always yt-dlp's final postprocessor
            if pp_name != "MoveFiles":
                return
            vid = str(info.get("id") or filepath or info.get("title") or "")
            if vid and vid not in stats["_counted_ids"]:
                stats["_counted_ids"].add(vid)
                stats["downloaded"] += 1
                title = str(info.get("title") or (Path(str(filepath)).name if filepath else vid))
                log.info(f"  [saved] {title}")
                if ui is not None:
                    ui.log_event("saved", title)

    return hook


# ── yt-dlp Options Builder ─────────────────────────────────────────────────────


def build_video_format_selector(fmt: str, max_height: int) -> str:
    h = f"[height<={max_height}]" if max_height > 0 else ""
    if fmt == "mp4":
        return (
            f"bestvideo{h}[ext=mp4]+bestaudio[ext=m4a]/"
            f"bestvideo{h}+bestaudio/best{h}/best"
        )
    if fmt == "webm":
        return (
            f"bestvideo{h}[ext=webm]+bestaudio[ext=webm]/"
            f"bestvideo{h}+bestaudio/best{h}/best"
        )
    return f"bestvideo{h}+bestaudio/best{h}/best"


def make_ydl_opts(
    *,
    cfg: AppConfig,
    target: Target,
    stats: dict[str, Any],
    pp_in_progress: dict[str, str | None],
    stop_event: threading.Event,
    date_done_ref: list[bool] | None = None,
    ui: DownloadUI | None = None,
    explicit_duration_flags: bool = False,
) -> dict[str, Any]:
    if cfg.mode == "audio":
        format_selector = "bestaudio/best"
        postprocessors: list[dict[str, Any]] = [
            {"key": "FFmpegExtractAudio", "preferredcodec": cfg.fmt},
            {"key": "FFmpegMetadata", "add_metadata": True},
        ]
    else:
        format_selector = build_video_format_selector(cfg.fmt, cfg.max_height)
        postprocessors = [
            {"key": "FFmpegMetadata", "add_metadata": True},
        ]

    # For explicit single video URLs, don't reject by default channel duration bounds unless asked
    apply_duration = target.kind != "video" or explicit_duration_flags
    min_dur = cfg.min_duration if apply_duration else 0
    max_dur = cfg.max_duration if apply_duration else 0

    opts: dict[str, Any] = {
        "format": format_selector,
        "postprocessors": postprocessors,
        "paths": {"home": cfg.output_dir},
        "outtmpl": os.path.join(
            "%(uploader,channel|Unknown)s",
            "%(syd_title,title)s [%(id)s].%(ext)s",
        ),
        "download_archive": cfg.archive_file,
        "socket_timeout": 30,
        "sleep_interval": cfg.sleep_min,
        "max_sleep_interval": cfg.sleep_max,
        "sleep_interval_requests": cfg.sleep_requests,
        "match_filter": make_match_filter(
            min_duration=min_dur,
            max_duration=max_dur,
            since_days=cfg.since if target.kind != "video" else None,
            stop_event=stop_event,
            stats=stats,
            max_filename_bytes=cfg.max_filename_bytes,
            output_ext=cfg.fmt,
            date_done_ref=date_done_ref,
            dry_run=cfg.dry_run,
            ui=ui,
        ),
        "ignoreerrors": True,
        "windowsfilenames": True,
        "logger": YtdlpLogger(stats, pp_in_progress=pp_in_progress, ui=ui),
        "progress_hooks": [make_progress_hook(pp_in_progress, ui=ui)],
        "postprocessor_hooks": [make_postprocessor_hook(stats, pp_in_progress, ui=ui)],
        "noprogress": True,
        "quiet": True,
        "no_warnings": False,
    }

    if cfg.mode == "video":
        opts["merge_output_format"] = cfg.fmt
    if cfg.rate_limit > 0:
        opts["ratelimit"] = cfg.rate_limit
    if cfg.cookiefile is not None:
        opts["cookiefile"] = cfg.cookiefile
    if cfg.browser is not None:
        opts["cookiesfrombrowser"] = (cfg.browser,)
    if cfg.subtitles:
        langs = [lang.strip() for lang in cfg.sub_langs.split(",") if lang.strip()]
        opts["writesubtitles"] = True
        opts["writeautomaticsub"] = True
        opts["subtitleslangs"] = langs or ["en"]
        opts["subtitlesformat"] = "vtt/best"
    if cfg.metadata:
        opts["writeinfojson"] = True
    if cfg.dry_run:
        # simulate=True reads download_archive to skip existing IDs without writing to it
        opts["simulate"] = True

    return opts


# ── Rich Terminal UI ───────────────────────────────────────────────────────────


class DownloadUI:
    def __init__(self, console: Console | None = None) -> None:
        self.console = console or Console()
        self.progress = Progress(
            SpinnerColumn(),
            TextColumn("[bold cyan]{task.description}"),
            BarColumn(bar_width=28),
            TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
            DownloadColumn(),
            TransferSpeedColumn(),
            TimeRemainingColumn(),
            console=self.console,
            transient=True,
        )
        self._dl_task: TaskID | None = None
        self._active = False

    def __enter__(self) -> DownloadUI:
        self.progress.start()
        self._active = True
        return self

    def __exit__(self, *args: object) -> None:
        self.finish_download_progress()
        self.progress.stop()
        self._active = False

    def print(self, message: str) -> None:
        target = self.progress.console if self._active else self.console
        target.print(message)

    def print_header(self, cfg: AppConfig, total_targets: int, completed_count: int) -> None:
        flags: list[str] = [
            f"mode={cfg.mode}",
            f"format={cfg.fmt}",
            f"out={cfg.output_dir}",
        ]
        if cfg.mode == "video" and cfg.max_height > 0:
            flags.append(f"max={cfg.max_height}p")
        if cfg.since is not None:
            flags.append(f"since={cfg.since}d")
        if cfg.subtitles:
            flags.append(f"subs={cfg.sub_langs}")
        if cfg.metadata:
            flags.append("metadata")
        if cfg.dry_run:
            flags.append("DRY-RUN")

        self.print(
            f"[bold]Simple YouTube Downloader[/bold]  "
            f"[dim]{escape(' · '.join(flags))}[/dim]"
        )
        self.print(
            f"Targets: [bold]{total_targets}[/bold]  "
            f"[dim]({completed_count} completed channels cached)[/dim]\n"
        )

    def update_download_progress(
        self, title: str, downloaded: int, total: int | None
    ) -> None:
        short_title = title if len(title) <= 42 else f"{title[:39]}..."
        safe_desc = escape(short_title)
        if self._dl_task is None:
            self._dl_task = self.progress.add_task(safe_desc, total=total, completed=downloaded)
        else:
            self.progress.update(
                self._dl_task,
                description=safe_desc,
                total=total,
                completed=downloaded,
            )

    def finish_download_progress(self) -> None:
        if self._dl_task is not None:
            self.progress.remove_task(self._dl_task)
            self._dl_task = None

    def log_event(self, kind: str, message: str) -> None:
        safe_msg = escape(message)
        if kind == "saved":
            self.print(f"  [green]\\[saved][/green] {safe_msg}")
        elif kind == "dry-run":
            self.print(f"  [cyan]\\[would download][/cyan] {safe_msg}")
        elif kind == "warning":
            self.print(f"  [yellow]\\[warn][/yellow] {safe_msg}")
        elif kind == "error":
            self.print(f"  [red]\\[error][/red] {safe_msg}")
        else:
            self.print(f"  {safe_msg}")

    def print_summary(
        self,
        rows: list[dict[str, Any]],
        dry_run: bool,
        stopped: bool,
        log_file: str,
        hints: Sequence[str] = (),
    ) -> None:
        table = Table(title="Run Summary", show_lines=False)
        table.add_column("Target", style="bold", overflow="fold")
        table.add_column("Type", style="dim")
        table.add_column("Planned" if dry_run else "Saved", justify="right", style="green")
        table.add_column("Skipped", justify="right", style="cyan")
        table.add_column("Errors", justify="right", style="red")
        table.add_column("Status")

        total_saved = 0
        total_skipped = 0
        total_errors = 0
        outcomes: set[str] = set()
        for row in rows:
            saved_val = row["planned"] if dry_run else row["downloaded"]
            total_saved += saved_val
            total_skipped += row["skipped"]
            total_errors += row["errors"]
            if "outcome" in row:
                outcomes.add(str(row["outcome"]))
            table.add_row(
                escape(str(row["target"])),
                escape(str(row["kind"])),
                str(saved_val),
                str(row["skipped"]),
                str(row["errors"]),
                row["status"],
            )

        if stopped:
            total_status = "[yellow]stopped[/yellow]"
        elif outcomes & {"failed", "bot-blocked", "rate-limited"}:
            total_status = "[red]failed[/red]"
        elif "partial" in outcomes:
            total_status = "[yellow]partial[/yellow]"
        else:
            total_status = "[green]done[/green]"

        table.add_section()
        table.add_row(
            "Total",
            "",
            str(total_saved),
            str(total_skipped),
            str(total_errors),
            total_status,
        )
        self.console.print()
        self.console.print(table)
        if stopped:
            self.console.print(
                "[yellow]Stopped early. Re-run to continue where you left off.[/yellow]"
            )
        for hint in hints:
            self.console.print(f"[yellow]Hint:[/yellow] {escape(hint)}")
        self.console.print(f"[dim]Detailed log: {escape(log_file)}[/dim]")


def classify_target_outcome(
    *,
    success: bool,
    stats: dict[str, Any],
    dry_run: bool,
    stopped: bool,
    date_done: bool,
) -> tuple[str, str]:
    """Return (outcome_key, rich_status_markup) for a processed target."""
    saved_count = stats["planned"] if dry_run else stats["downloaded"]
    final_errors = stats.get("attempt_errors", stats["errors"])

    if stopped:
        return "stopped", "[yellow]stopped[/yellow]"
    if stats.get("bot_blocked"):
        return "bot-blocked", "[red]bot-blocked[/red]"
    if stats["rate_limited"]:
        return "rate-limited", "[red]rate-limited[/red]"
    if not success or (saved_count == 0 and final_errors > 0):
        return "failed", "[red]failed[/red]"
    if saved_count > 0 and final_errors > 0:
        return "partial", "[yellow]partial[/yellow]"
    if dry_run:
        return "dry-run", "[cyan]dry-run[/cyan]"
    if date_done:
        return "up to date", "[green]up to date[/green]"
    return "ok", "[green]ok[/green]"


def build_summary_hints(rows: Sequence[dict[str, Any]], *, has_cookies: bool) -> list[str]:
    """Build deduplicated, actionable post-run hints based on row outcomes."""
    hints: list[str] = []
    outcomes = {str(row.get("outcome", "")) for row in rows}

    if "bot-blocked" in outcomes:
        if has_cookies:
            hints.append(
                "YouTube rejected your cookies. "
                "Re-export cookies.txt or refresh your browser login."
            )
        else:
            hints.append(
                "YouTube triggered bot verification. "
                "Re-run with --browser firefox or --cookies cookies.txt."
            )

    if "rate-limited" in outcomes:
        hints.append(
            "YouTube throttled requests. "
            "Try higher sleep_min/sleep_max or a lower rate_limit, then re-run."
        )

    seen_errors: set[str] = set()
    for row in rows:
        if row.get("outcome") != "failed":
            continue
        raw_err = row.get("last_error")
        if not isinstance(raw_err, str) or not raw_err.strip():
            continue
        compact = " ".join(raw_err.split())
        if len(compact) > 120:
            compact = f"{compact[:117]}..."
        if compact in seen_errors:
            continue
        seen_errors.add(compact)
        hints.append(f"{row['target']}: {compact}")
        if len(seen_errors) >= 2:
            break

    return hints


# ── Download Execution & Retries ───────────────────────────────────────────────


def cleanup_partial_file(pp_in_progress: dict[str, str | None]) -> None:
    path = pp_in_progress.get("path")
    if path and os.path.exists(path):
        log.warning(f"  Removing incomplete file: {os.path.basename(path)}")
        try:
            os.remove(path)
        except OSError as exc:
            log.warning(f"  Failed to remove incomplete file {path}: {exc}")
    pp_in_progress["path"] = None


def download_target_with_retry(
    *,
    url: str,
    ydl_opts: dict[str, Any],
    stats: dict[str, Any],
    pp_in_progress: dict[str, str | None],
    stop_event: threading.Event,
    max_retries: int,
    retry_wait: int,
    date_done_ref: list[bool] | None = None,
    ui: DownloadUI | None = None,
) -> bool:
    """Download a target with exponential backoff on exceptions or rate-limit errors."""
    for attempt in range(1, max_retries + 1):
        stats["bot_blocked"] = False
        stats["rate_limited"] = False
        stats["attempt_errors"] = 0
        stats["_consecutive_old"] = 0
        try:
            with yt_dlp.YoutubeDL(cast(Any, ydl_opts)) as ydl:
                ydl.download([url])
        except DownloadCancelled:
            if date_done_ref is not None and date_done_ref[0]:
                log.info(
                    f"  Date cutoff reached ({DATE_CUTOFF_STREAK} consecutive old videos)."
                )
                return True
            if stop_event.is_set():
                cleanup_partial_file(pp_in_progress)
                return False
            if stats["bot_blocked"]:
                log.error("  Aborted: YouTube requested bot verification.")
                return False
            if not stats["rate_limited"]:
                return True
        except Exception as exc:
            stats["errors"] += 1
            stats["attempt_errors"] += 1
            stats["last_error"] = str(exc)
            if is_bot_block_error(str(exc)):
                stats["bot_blocked"] = True
            elif is_rate_limit_error(str(exc)):
                stats["rate_limited"] = True
            if stats["bot_blocked"]:
                log.error("  Aborted: YouTube requested bot verification.")
                return False
            log.warning(f"  Attempt {attempt}/{max_retries} raised error: {exc}")
            if attempt < max_retries:
                wait = min(retry_wait * (2 ** (attempt - 1)), MAX_RETRY_WAIT)
                msg = f"Attempt {attempt}/{max_retries} failed; retrying in {wait}s..."
                log.warning(f"  {msg}")
                if ui is not None:
                    ui.log_event("warning", msg)
                if stop_event.wait(wait):
                    return False
                continue
            log.error(f"  All {max_retries} attempts failed: {exc}")
            return False

        if stats["bot_blocked"]:
            log.error("  Aborted: YouTube requested bot verification.")
            return False

        if stats["rate_limited"]:
            if attempt < max_retries:
                wait = min(retry_wait * (2 ** (attempt - 1)), MAX_RETRY_WAIT)
                msg = (
                    f"Rate limit hit (attempt {attempt}/{max_retries}); "
                    f"backing off {wait}s..."
                )
                log.warning(f"  {msg}")
                if ui is not None:
                    ui.log_event("warning", msg)
                if stop_event.wait(wait):
                    return False
                continue
            log.error(f"  Aborted after {max_retries} attempts due to rate limit.")
            return False

        return True

    return False


# ── Signal Handling & Main Entry Point ─────────────────────────────────────────


def install_signal_handlers(stop_event: threading.Event) -> Any:
    """Install signal-safe double-Ctrl+C handler and return the previous handler."""

    def handle_sigint(_sig: int, _frame: object) -> None:
        if not stop_event.is_set():
            stop_event.set()
            os.write(
                2,
                b"\nStop requested - finishing current item. "
                b"Press Ctrl+C again to abort now.\n",
            )
        else:
            os.write(2, b"\nSecond Ctrl+C received - force aborting.\n")
            raise KeyboardInterrupt

    return signal.signal(signal.SIGINT, handle_sigint)


def main(argv: Sequence[str] | None = None) -> int:
    console = Console()
    startup_warnings: list[str] = []
    cfg, explicit_duration_flags = resolve_config(argv, warn_fn=startup_warnings.append)

    errors, warnings = run_preflight_checks(cfg)
    warnings = startup_warnings + warnings

    for warn in warnings:
        console.print(f"[yellow]Warning:[/yellow] {escape(warn)}")
    if errors:
        for err in errors:
            console.print(f"[red]Error:[/red] {escape(err)}")
        return 1

    configure_file_logging(cfg.log_file)
    for warn in warnings:
        log.warning(warn)

    if cfg.targets:
        raw_targets = cfg.targets
    else:
        try:
            raw_targets = load_targets_from_file(cfg.channels_file)
        except FileNotFoundError as exc:
            console.print(f"[red]Error:[/red] {escape(str(exc))}")
            return 1

    if not raw_targets:
        console.print(
            "[yellow]No targets found.[/yellow] "
            f"Pass URLs/@handles on the CLI or add them to {escape(cfg.channels_file)}."
        )
        return 0

    targets = [parse_target(raw) for raw in raw_targets]
    completed = load_completed_channels(cfg.completed_file)
    stop_event = threading.Event()
    active_pp: dict[str, str | None] = {"path": None}
    summary_rows: list[dict[str, Any]] = []
    any_failed = False

    ui = DownloadUI(console=console)
    prev_sigint = install_signal_handlers(stop_event)

    log.info(
        f"Starting run — {len(targets)} target(s), mode={cfg.mode}, format={cfg.fmt}, "
        f"since={cfg.since}, dry_run={cfg.dry_run}"
    )

    try:
        with ui:
            ui.print_header(cfg, len(targets), len(completed))

            for idx, target in enumerate(targets, start=1):
                if stop_event.is_set():
                    break

                # Only skip completed channels on full (non-incremental, non-dry-run) runs
                if (
                    target.kind == "channel"
                    and cfg.since is None
                    and not cfg.dry_run
                    and target.canonical_key in completed
                ):
                    msg = f"[{idx}/{len(targets)}] Skipping (already completed): {target.raw}"
                    log.info(msg)
                    ui.print(f"[dim]{escape(msg)}[/dim]")
                    summary_rows.append(
                        {
                            "target": target.raw,
                            "kind": target.kind,
                            "downloaded": 0,
                            "planned": 0,
                            "skipped": 0,
                            "errors": 0,
                            "outcome": "cached",
                            "status": "[dim]cached[/dim]",
                            "last_error": None,
                        }
                    )
                    continue

                log.info(f"[{idx}/{len(targets)}] Processing ({target.kind}): {target.url}")
                ui.print(
                    f"[bold]\\[{idx}/{len(targets)}][/bold] "
                    f"{escape(target.raw)} [dim]({target.kind})[/dim]"
                )

                stats = make_stats()
                date_done_ref = [False]
                active_pp["path"] = None

                ydl_opts = make_ydl_opts(
                    cfg=cfg,
                    target=target,
                    stats=stats,
                    pp_in_progress=active_pp,
                    stop_event=stop_event,
                    date_done_ref=date_done_ref,
                    ui=ui,
                    explicit_duration_flags=explicit_duration_flags,
                )

                success = download_target_with_retry(
                    url=target.url,
                    ydl_opts=ydl_opts,
                    stats=stats,
                    pp_in_progress=active_pp,
                    stop_event=stop_event,
                    max_retries=cfg.max_retries,
                    retry_wait=cfg.retry_wait,
                    date_done_ref=date_done_ref,
                    ui=ui,
                )
                ui.finish_download_progress()

                marked = should_mark_completed(
                    target=target,
                    success=success,
                    stats=stats,
                    since_days=cfg.since,
                    dry_run=cfg.dry_run,
                    stopped=stop_event.is_set(),
                )
                if marked:
                    mark_channel_completed(cfg.completed_file, target)
                    completed.add(target.canonical_key)
                    log.info(f"  Channel marked complete: {target.canonical_key}")

                outcome, status_label = classify_target_outcome(
                    success=success,
                    stats=stats,
                    dry_run=cfg.dry_run,
                    stopped=stop_event.is_set(),
                    date_done=date_done_ref[0],
                )
                if outcome in {"failed", "bot-blocked", "rate-limited"}:
                    any_failed = True

                summary_rows.append(
                    {
                        "target": target.raw,
                        "kind": target.kind,
                        "downloaded": stats["downloaded"],
                        "planned": stats["planned"],
                        "skipped": stats["skipped"],
                        "errors": stats["errors"],
                        "outcome": outcome,
                        "status": status_label,
                        "last_error": stats["last_error"],
                    }
                )
    except KeyboardInterrupt:
        cleanup_partial_file(active_pp)
        console.print("\n[red]Aborted immediately.[/red]")
        return 130
    finally:
        signal.signal(signal.SIGINT, prev_sigint)

    hints = build_summary_hints(
        summary_rows,
        has_cookies=bool(cfg.browser or cfg.cookiefile),
    )
    ui.print_summary(
        summary_rows,
        dry_run=cfg.dry_run,
        stopped=stop_event.is_set(),
        log_file=cfg.log_file,
        hints=hints,
    )
    return 1 if any_failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
