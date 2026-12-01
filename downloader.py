from __future__ import annotations

import argparse
import logging
import os
import re
import shutil
import signal
import sys
import threading
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, fields
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Literal, NamedTuple, cast, get_args, get_type_hints
from urllib.parse import urlparse, urlunparse

import yt_dlp
from yt_dlp.utils import DownloadCancelled

DEFAULT_CONFIG_FILE = "config.toml"
MAX_RETRY_WAIT = 300
DATE_CUTOFF_STREAK = 5
AUDIO_FORMATS = ("opus", "m4a", "mp3", "flac", "wav")
VIDEO_FORMATS = ("mp4", "mkv", "webm")
CHANNEL_TABS = ("/videos", "/shorts", "/streams", "/playlists", "/releases", "/podcasts")
CHANNEL_NON_VIDEO_TABS = ("/featured", "/about", "/community", "/channels", "/home")
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}
SCHEMELESS_YT_RE = re.compile(r"^(?:(?:www|m|music)\.)?youtube\.com/|^(?:www\.)?youtu\.be/", re.I)
BOT_BLOCK_PATTERNS = ("sign in to confirm", "not a bot")
RATE_LIMIT_PATTERNS = (
    "http error 429",
    "too many requests",
    "http error 403",
    "rate limit",
    "rate-limit",
)
# Matches yt-dlp's windowsfilenames fullwidth replacements so byte-trimming stays exact
WINDOWS_FILENAME_MAP = str.maketrans(':?*"<>|/\\', "：？＊＂＜＞｜⧸⧹")
TOML_ALIASES = {"format": "fmt", "cookies": "cookiefile"}
TOML_EXCLUDED = {"targets", "dry_run"}

TargetKind = Literal["channel", "playlist", "video", "url"]
Mode = Literal["audio", "video"]
log = logging.getLogger("simple_youtube_downloader")


@dataclass
class AppConfig:
    targets: list[str] = field(default_factory=list)
    channels_file: str = "channels.txt"
    completed_file: str = "completed_channels.txt"
    output_dir: str = "downloads"
    archive_file: str = "archive.txt"
    log_file: str = "downloader.log"
    mode: Mode = "audio"
    fmt: str = "opus"
    max_height: int = 1080
    since: int | None = None
    browser: str | None = None
    cookiefile: str | None = None
    min_duration: int = 120
    max_duration: int = 5400
    rate_limit: int = 2 * 1024 * 1024
    sleep_min: int = 5
    sleep_max: int = 15
    sleep_requests: int = 2
    max_filename_bytes: int = 150
    max_retries: int = 3
    retry_wait: int = 30
    subtitles: bool = False
    sub_langs: str = "en"
    metadata: bool = False
    dry_run: bool = False


class Target(NamedTuple):
    raw: str
    url: str
    kind: TargetKind
    canonical_key: str


class SummaryRow(NamedTuple):
    target: str
    kind: str
    saved: int
    skipped: int
    errors: int
    outcome: str
    last_error: str | None = None


def parse_rate_limit(value: int | float | str) -> int:
    """Parse a bandwidth limit like '2M', '500K', '0', or raw bytes/sec."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError("rate_limit must be an integer or string (examples: 2M, 500K, 0)")
    if isinstance(value, (int, float)):
        if value < 0:
            raise ValueError("rate_limit must be >= 0")
        return int(value)
    text = value.strip().upper()
    if text in ("0", "NONE", "UNLIMITED", ""):
        return 0
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([KMG])?B?(?:/S)?", text)
    if not match:
        raise ValueError(f"Invalid rate limit: {value!r} (examples: 2M, 500K, 0)")
    return int(
        float(match.group(1)) * {None: 1, "K": 1024, "M": 1024**2, "G": 1024**3}[match.group(2)]
    )


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="syd", description="Simple YouTube Downloader.")
    p.add_argument("targets", nargs="*", help="YouTube URLs or @handles (default: channels.txt).")
    m = p.add_mutually_exclusive_group()
    m.add_argument("--audio", action="store_const", const="audio", dest="mode", help="Audio only.")
    m.add_argument("--video", action="store_const", const="video", dest="mode", help="Video+audio.")
    p.add_argument("-f", "--format", dest="fmt", help="opus/m4a/mp3/flac/wav or mp4/mkv/webm.")
    p.add_argument("--max-height", type=int, metavar="PX", help="Max video height (0=best).")
    p.add_argument("-o", "--output", dest="output_dir", metavar="DIR", help="Output directory.")
    p.add_argument("--file", dest="channels_file", metavar="PATH", help="Targets file path.")
    p.add_argument(
        "--config", metavar="PATH", help=f"TOML config (default: ./{DEFAULT_CONFIG_FILE})."
    )
    p.add_argument("--since", type=int, metavar="DAYS", help="Only videos from last N days.")
    p.add_argument("--min-duration", type=int, metavar="SEC", help="Min duration sec (0=none).")
    p.add_argument("--max-duration", type=int, metavar="SEC", help="Max duration sec (0=none).")
    p.add_argument("--rate-limit", metavar="RATE", help="Bandwidth limit, e.g. 2M, 500K, 0.")
    p.add_argument("--browser", metavar="NAME", help="Browser for cookies (firefox, chrome).")
    p.add_argument("--cookies", dest="cookiefile", metavar="FILE", help="Netscape cookies.txt.")
    p.add_argument("--subtitles", action="store_true", default=None, help="Download subtitles.")
    p.add_argument("--sub-langs", metavar="LANGS", help="Subtitle languages (default: en).")
    p.add_argument("--metadata", action="store_true", default=None, help="Save .info.json.")
    p.add_argument("--dry-run", action="store_true", help="Simulate without writing files.")
    return p


def load_toml_config(
    config_path: Path, warn_fn: Callable[[str], None] | None = None
) -> dict[str, Any]:
    raw = tomllib.loads(config_path.read_text(encoding="utf-8"))
    hints = get_type_hints(AppConfig)
    valid = {f.name for f in fields(AppConfig)} - TOML_EXCLUDED
    parsed: dict[str, Any] = {}
    for key, val in raw.items():
        attr = TOML_ALIASES.get(key, key)
        if attr not in valid:
            (warn_fn or log.warning)(f"Ignoring unknown config key in {config_path}: {key}")
            continue
        if attr == "rate_limit":
            parsed[attr] = parse_rate_limit(val)
            continue
        hint = hints[attr]
        exp: type = bool if hint is bool else int if hint is int or int in get_args(hint) else str
        if (exp is int and isinstance(val, bool)) or not isinstance(val, exp):
            raise ValueError(f"Config key {key!r} must be {exp.__name__}, got {type(val).__name__}")
        parsed[attr] = val
    return parsed


def resolve_config(
    argv: Sequence[str] | None = None, warn_fn: Callable[[str], None] | None = None
) -> tuple[AppConfig, bool]:
    """Build AppConfig with precedence: defaults < config.toml < CLI flags."""
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    cfg = AppConfig()

    cfg_path = Path(args.config) if args.config else Path(DEFAULT_CONFIG_FILE)
    if args.config and not cfg_path.exists():
        parser.error(f"Config file not found: {cfg_path}")

    cfg_vals: dict[str, Any] = {}
    if cfg_path.exists():
        try:
            cfg_vals = load_toml_config(cfg_path, warn_fn=warn_fn)
        except (tomllib.TOMLDecodeError, ValueError) as exc:
            parser.error(f"Invalid config file {cfg_path}: {exc}")
        for attr, val in cfg_vals.items():
            setattr(cfg, attr, val)

    cfg.mode = cast(Mode, (args.mode or cfg.mode).lower())
    cfg.fmt = (cfg.fmt if args.fmt is None else args.fmt).lower()
    allowed = VIDEO_FORMATS if cfg.mode == "video" else AUDIO_FORMATS
    if args.fmt is None and ("fmt" not in cfg_vals or (args.mode and cfg.fmt not in allowed)):
        cfg.fmt = "mp4" if cfg.mode == "video" else "opus"

    for f in fields(AppConfig):
        if (
            f.name not in ("targets", "mode", "fmt", "rate_limit", "dry_run")
            and (val := getattr(args, f.name, None)) is not None
        ):
            setattr(cfg, f.name, val)

    if args.rate_limit is not None:
        try:
            cfg.rate_limit = parse_rate_limit(args.rate_limit)
        except ValueError as exc:
            parser.error(str(exc))

    cfg.dry_run = bool(args.dry_run)
    cfg.targets = list(args.targets)
    return cfg, (args.min_duration is not None or args.max_duration is not None)


def configure_file_logging(log_file: str) -> None:
    log.setLevel(logging.INFO)
    log.handlers.clear()
    log.propagate = False
    h = RotatingFileHandler(log_file, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
    h.setFormatter(
        logging.Formatter("%(asctime)s  %(levelname)-7s  %(message)s", "%Y-%m-%d %H:%M:%S")
    )
    log.addHandler(h)


def run_preflight_checks(cfg: AppConfig) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    if cfg.mode not in ("audio", "video"):
        errors.append(f"Unsupported mode {cfg.mode!r}. Choose from: audio, video.")
    elif cfg.fmt not in (ok := AUDIO_FORMATS if cfg.mode == "audio" else VIDEO_FORMATS):
        errors.append(f"Unsupported {cfg.mode} format {cfg.fmt!r}. Choose: {', '.join(ok)}.")

    bad_dur = cfg.min_duration > 0 and cfg.max_duration > 0 and cfg.min_duration > cfg.max_duration
    checks = [
        (bool(cfg.browser and cfg.cookiefile), "Cannot use both --browser and --cookies."),
        (
            bool(cfg.cookiefile and not Path(cfg.cookiefile).is_file()),
            f"Cookies not found: {cfg.cookiefile}",
        ),
        (cfg.since is not None and cfg.since < 0, "--since must be >= 0."),
        (
            cfg.min_duration < 0 or cfg.max_duration < 0,
            "--min-duration/--max-duration must be >= 0.",
        ),
        (
            bad_dur,
            f"--min-duration ({cfg.min_duration}s) exceeds --max-duration ({cfg.max_duration}s).",
        ),
        (cfg.max_height < 0, "--max-height must be >= 0."),
        (cfg.max_filename_bytes < 40, "max_filename_bytes must be >= 40."),
        (cfg.max_retries < 1, "max_retries must be >= 1."),
        (cfg.retry_wait < 0, "retry_wait must be >= 0."),
        (min(cfg.sleep_min, cfg.sleep_max, cfg.sleep_requests) < 0, "sleep values must be >= 0."),
        (
            cfg.sleep_max < cfg.sleep_min,
            f"sleep_max ({cfg.sleep_max}s) < sleep_min ({cfg.sleep_min}s).",
        ),
        (not cfg.dry_run and shutil.which("ffmpeg") is None, "ffmpeg not found on PATH."),
    ]
    errors.extend(msg for failed, msg in checks if failed)
    warns = (
        ["deno not found on PATH — yt-dlp may need a JS runtime for YouTube challenges."]
        if shutil.which("deno") is None
        else []
    )
    return errors, warns


def parse_target(raw: str) -> Target:
    """Classify and normalize a YouTube handle, channel URL, playlist URL, or video URL."""
    s = raw.strip()
    url = f"https://{s}" if SCHEMELESS_YT_RE.match(s) else s
    if not url.startswith(("http://", "https://")):
        tab = f"/{url if url.startswith('@') else '@' + url}/videos"
        return Target(s, f"https://www.youtube.com{tab}", "channel", f"channel:{tab.lower()}")

    p = urlparse(url)
    host, path = p.netloc.lower(), p.path.rstrip("/")
    low = path.lower()
    if host in ("youtu.be", "www.youtu.be") or (
        host in YOUTUBE_HOSTS
        and (low == "/watch" or low.startswith(("/shorts/", "/live/", "/embed/")))
    ):
        return Target(s, url, "video", f"video:{url}")
    if host in YOUTUBE_HOSTS:
        if low == "/playlist":
            return Target(s, url, "playlist", f"playlist:{url}")
        if low.endswith(CHANNEL_TABS):
            return Target(
                s,
                urlunparse(("https", "www.youtube.com", path, "", "", "")),
                "channel",
                f"channel:{low}",
            )
        if low.startswith(("/@", "/channel/", "/c/", "/user/")) and path:
            for tab in CHANNEL_NON_VIDEO_TABS:
                if low.endswith(tab):
                    path = path[: -len(tab)]
                    break
            tab = f"{path}/videos"
            return Target(
                s,
                urlunparse(("https", "www.youtube.com", tab, "", "", "")),
                "channel",
                f"channel:{tab.lower()}",
            )
    return Target(s, url, "url", f"url:{url}")


def truncate_filename_title(title: str, video_id: str, ext: str, max_filename_bytes: int) -> str:
    """Return a Windows-safe title byte-trimmed so '<title> [<id>].<ext>' <= max_filename_bytes."""
    clean = re.sub(r"[\x00-\x1f\x7f]+", " ", title).translate(WINDOWS_FILENAME_MAP).strip()
    limit = max(1, max_filename_bytes - len(f" [{video_id}].".encode()) - max(len(ext), 4))
    raw = clean.encode("utf-8")
    if len(raw) > limit:
        clean = raw[:limit].decode("utf-8", errors="ignore")
    return clean.rstrip(" .") or video_id or "video"


def load_targets_from_file(path: str) -> list[str]:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"{path} not found.")
    return [
        t for ln in p.read_text("utf-8").splitlines() if (t := ln.strip()) and not t.startswith("#")
    ]


def load_completed_channels(path: str) -> set[str]:
    p = Path(path)
    if not p.exists():
        return set()
    return {
        e
        if e.startswith(("channel:", "playlist:", "video:", "url:"))
        else parse_target(e).canonical_key
        for ln in p.read_text("utf-8").splitlines()
        if (e := ln.strip())
    }


def mark_channel_completed(path: str, target: Target) -> None:
    with Path(path).open("a", encoding="utf-8") as f:
        f.write(target.canonical_key + "\n")


@dataclass
class RunTracker:
    """Per-target state, yt-dlp logger, and yt-dlp hooks."""

    cfg: AppConfig
    target: Target
    stop_event: threading.Event
    explicit_duration_flags: bool = False
    emit_output: bool = True

    saved: int = 0
    skipped: int = 0
    errors: int = 0
    attempt_errors: int = 0
    bot_blocked: bool = False
    rate_limited: bool = False
    date_done: bool = False
    last_error: str | None = None
    active_pp_path: str | None = None

    _consecutive_old: int = 0
    _saved_ids: set[str] = field(default_factory=set)
    _skipped_ids: set[str] = field(default_factory=set)
    _progress_shown: bool = False

    def __post_init__(self) -> None:
        apply_dur = self.target.kind != "video" or self.explicit_duration_flags
        self._min_dur = self.cfg.min_duration if apply_dur else 0
        self._max_dur = self.cfg.max_duration if apply_dur else 0
        since = self.cfg.since if self.target.kind != "video" else None
        self._cutoff = (
            (datetime.now() - timedelta(days=since)).strftime("%Y%m%d")
            if since is not None
            else None
        )

    def reset_attempt(self) -> None:
        self.bot_blocked = self.rate_limited = False
        self.attempt_errors = self._consecutive_old = 0

    def clear_progress(self) -> None:
        if self._progress_shown:
            sys.stdout.write("\r\033[K")
            sys.stdout.flush()
            self._progress_shown = False

    def emit(self, tag: str, message: str) -> None:
        if self.emit_output:
            self.clear_progress()
            print(f"  [{tag}] {message}")

    def cleanup_partial_file(self) -> None:
        if self.active_pp_path and os.path.exists(self.active_pp_path):
            log.warning(f"  Removing incomplete file: {os.path.basename(self.active_pp_path)}")
            try:
                os.remove(self.active_pp_path)
            except OSError as exc:
                log.warning(f"  Failed to remove incomplete file {self.active_pp_path}: {exc}")
        self.active_pp_path = None

    def classify_error(self, msg: str) -> None:
        low = msg.lower()
        if any(p in low for p in BOT_BLOCK_PATTERNS):
            self.bot_blocked, self.last_error = True, msg
        elif any(p in low for p in RATE_LIMIT_PATTERNS):
            self.rate_limited, self.last_error = True, msg

    def debug(self, msg: str) -> None:
        if not msg.startswith("[debug]"):
            log.debug(msg)

    def info(self, msg: str) -> None:
        log.info(msg)

    def warning(self, msg: str) -> None:
        log.warning(msg)
        self.classify_error(msg)

    def error(self, msg: str) -> None:
        self.errors += 1
        self.attempt_errors += 1
        self.last_error = msg
        self.classify_error(msg)
        self.active_pp_path = None
        log.error(msg)
        self.emit("error", msg)

    def _skip(self, vid: str, reason: str) -> str:
        if vid not in self._skipped_ids:
            self._skipped_ids.add(vid)
            self.skipped += 1
        return reason

    def match_filter(self, info: dict[str, Any], *, incomplete: bool) -> str | None:
        if self.stop_event.is_set():
            raise DownloadCancelled("Stop requested by user")
        if self.bot_blocked:
            raise DownloadCancelled("YouTube bot verification requested")
        if self.rate_limited:
            raise DownloadCancelled("Rate limit detected")

        vid = str(info.get("id") or info.get("webpage_url") or id(info))
        if (raw_dur := info.get("duration")) is not None:
            try:
                dur = float(raw_dur)
            except (TypeError, ValueError):
                dur = None
            if dur is not None:
                if self._min_dur > 0 and dur < self._min_dur:
                    return self._skip(vid, f"Duration {dur:.0f}s is under {self._min_dur}s")
                if self._max_dur > 0 and dur > self._max_dur:
                    return self._skip(vid, f"Duration {dur:.0f}s is over {self._max_dur}s")

        if (
            self._cutoff is not None
            and not incomplete
            and isinstance(up := info.get("upload_date"), str)
        ):
            if up < self._cutoff:
                self._consecutive_old += 1
                if self._consecutive_old >= DATE_CUTOFF_STREAK:
                    self.date_done = True
                    raise DownloadCancelled(f"Date cutoff reached ({DATE_CUTOFF_STREAK} old)")
                return self._skip(vid, f"Upload date {up} is before {self._cutoff}")
            self._consecutive_old = 0

        if isinstance(title := info.get("title"), str):
            info["syd_title"] = truncate_filename_title(
                title, str(info.get("id") or ""), self.cfg.fmt, self.cfg.max_filename_bytes
            )

        if self.cfg.dry_run and not incomplete and vid not in self._saved_ids:
            self._saved_ids.add(vid)
            self.saved += 1
            display = str(info.get("title") or vid)
            log.info(f"  [dry-run] {display}")
            self.emit("would download", display)
        return None

    def progress_hook(self, d: dict[str, Any]) -> None:
        if d.get("status") == "downloading":
            self.active_pp_path = None
            if self.emit_output and sys.stdout.isatty():
                info = d.get("info_dict") or {}
                raw_title = str(info.get("title") or Path(str(d.get("filename", "video"))).name)
                title = " ".join(raw_title.split())
                title = title[:42] + "..." if len(title) > 45 else title
                dl = float(d.get("downloaded_bytes") or 0)
                total = d.get("total_bytes") or d.get("total_bytes_estimate")
                pct = f"{dl / total * 100:5.1f}%" if total else "  ---%"
                sys.stdout.write(f"\r\033[K  {pct}  {title}")
                sys.stdout.flush()
                self._progress_shown = True
        elif d.get("status") == "finished":
            self.clear_progress()

    def postprocessor_hook(self, d: dict[str, Any]) -> None:
        info = d.get("info_dict") or {}
        filepath = info.get("filepath") or info.get("_filename") or d.get("filepath")
        if d.get("status") == "started":
            self.active_pp_path = str(filepath) if filepath else None
        elif d.get("status") == "finished":
            self.active_pp_path = None
            if d.get("postprocessor") != "MoveFiles":
                return
            vid = str(info.get("id") or filepath or info.get("title") or "")
            if vid and vid not in self._saved_ids:
                self._saved_ids.add(vid)
                self.saved += 1
                title = str(info.get("title") or (Path(str(filepath)).name if filepath else vid))
                log.info(f"  [saved] {title}")
                self.emit("saved", title)

    def should_mark_completed(self, *, success: bool) -> bool:
        blocked = self.cfg.dry_run or self.stop_event.is_set() or self.cfg.since is not None
        if (
            self.target.kind != "channel"
            or not success
            or blocked
            or self.rate_limited
            or self.bot_blocked
        ):
            return False
        return not (self.saved == 0 and self.attempt_errors > 0)

    def classify_outcome(self, *, success: bool) -> str:
        if self.stop_event.is_set():
            return "stopped"
        if self.bot_blocked:
            return "bot-blocked"
        if self.rate_limited:
            return "rate-limited"
        if not success or (self.saved == 0 and self.attempt_errors > 0):
            return "failed"
        if self.saved > 0 and self.attempt_errors > 0:
            return "partial"
        return "dry-run" if self.cfg.dry_run else "up to date" if self.date_done else "ok"


def make_ydl_opts(tracker: RunTracker) -> dict[str, Any]:
    cfg = tracker.cfg
    if cfg.mode == "audio":
        fmt_sel = "bestaudio/best"
        pps: list[dict[str, Any]] = [
            {"key": "FFmpegExtractAudio", "preferredcodec": cfg.fmt},
            {"key": "FFmpegMetadata", "add_metadata": True},
        ]
    else:
        h = f"[height<={cfg.max_height}]" if cfg.max_height > 0 else ""
        ext_map = {
            "mp4": f"bestvideo{h}[ext=mp4]+bestaudio[ext=m4a]/",
            "webm": f"bestvideo{h}[ext=webm]+bestaudio[ext=webm]/",
        }
        fmt_sel = f"{ext_map.get(cfg.fmt, '')}bestvideo{h}+bestaudio/best{h}/best"
        pps = [{"key": "FFmpegMetadata", "add_metadata": True}]

    opts: dict[str, Any] = {
        "format": fmt_sel,
        "postprocessors": pps,
        "paths": {"home": cfg.output_dir},
        "outtmpl": os.path.join(
            "%(uploader,channel|Unknown)s", "%(syd_title,title)s [%(id)s].%(ext)s"
        ),
        "download_archive": cfg.archive_file,
        "socket_timeout": 30,
        "sleep_interval": cfg.sleep_min,
        "max_sleep_interval": cfg.sleep_max,
        "sleep_interval_requests": cfg.sleep_requests,
        "match_filter": tracker.match_filter,
        "ignoreerrors": True,
        "lazy_playlist": True,
        "windowsfilenames": True,
        "logger": tracker,
        "progress_hooks": [tracker.progress_hook],
        "postprocessor_hooks": [tracker.postprocessor_hook],
        "noprogress": True,
        "quiet": True,
        "no_warnings": False,
    }
    if cfg.mode == "video":
        opts["merge_output_format"] = cfg.fmt
    if cfg.rate_limit > 0:
        opts["ratelimit"] = cfg.rate_limit
    if cfg.cookiefile:
        opts["cookiefile"] = cfg.cookiefile
    if cfg.browser:
        opts["cookiesfrombrowser"] = (cfg.browser,)
    if cfg.subtitles:
        langs = [s.strip() for s in cfg.sub_langs.split(",") if s.strip()] or ["en"]
        opts.update(
            writesubtitles=True,
            writeautomaticsub=True,
            subtitleslangs=langs,
            subtitlesformat="vtt/best",
        )
    if cfg.metadata:
        opts["writeinfojson"] = True
    if cfg.dry_run:
        opts["simulate"] = True
    return opts


def download_target_with_retry(tracker: RunTracker, ydl_opts: dict[str, Any]) -> bool:
    """Download a target with exponential backoff on exceptions or rate-limit errors."""
    max_retries, retry_wait = tracker.cfg.max_retries, tracker.cfg.retry_wait
    for attempt in range(1, max_retries + 1):
        tracker.reset_attempt()
        retry_reason: str | None = None
        try:
            with yt_dlp.YoutubeDL(cast(Any, ydl_opts)) as ydl:
                ydl.download([tracker.target.url])
        except DownloadCancelled:
            if tracker.date_done:
                log.info(f"  Date cutoff reached ({DATE_CUTOFF_STREAK} consecutive old videos).")
                return True
            if tracker.stop_event.is_set():
                tracker.cleanup_partial_file()
                return False
            if tracker.bot_blocked:
                log.error("  Aborted: YouTube requested bot verification.")
                return False
            if not tracker.rate_limited:
                return True
        except Exception as exc:
            tracker.errors += 1
            tracker.attempt_errors += 1
            tracker.last_error = str(exc)
            tracker.classify_error(str(exc))
            if not tracker.bot_blocked:
                log.warning(f"  Attempt {attempt}/{max_retries} raised error: {exc}")
                retry_reason = f"Attempt {attempt}/{max_retries} failed"

        if tracker.bot_blocked:
            log.error("  Aborted: YouTube requested bot verification.")
            return False
        if tracker.rate_limited and retry_reason is None:
            retry_reason = f"Rate limit hit (attempt {attempt}/{max_retries})"
        if retry_reason is None:
            return True
        if attempt < max_retries:
            wait = min(retry_wait * (2 ** (attempt - 1)), MAX_RETRY_WAIT)
            msg = f"{retry_reason}; retrying in {wait}s..."
            log.warning(f"  {msg}")
            tracker.emit("warn", msg)
            if tracker.stop_event.wait(wait):
                return False
            continue
        log.error(f"  Aborted after {max_retries} attempts ({retry_reason}).")
        return False
    return False


def build_summary_hints(rows: Sequence[SummaryRow], *, has_cookies: bool) -> list[str]:
    hints: list[str] = []
    outcomes = {r.outcome for r in rows}
    if "bot-blocked" in outcomes:
        hints.append(
            "YouTube rejected your cookies. Re-export cookies.txt or refresh your browser login."
            if has_cookies
            else "YouTube triggered bot verification. "
            "Re-run with --browser firefox or --cookies cookies.txt."
        )
    if "rate-limited" in outcomes:
        hints.append(
            "YouTube throttled requests. Try higher sleep_min/sleep_max or lower rate_limit."
        )
    seen: set[str] = set()
    for r in rows:
        if r.outcome == "failed" and r.last_error and r.last_error.strip():
            text = " ".join(r.last_error.split())
            text = f"{text[:117]}..." if len(text) > 120 else text
            if text not in seen:
                seen.add(text)
                hints.append(f"{r.target}: {text}")
                if len(seen) >= 2:
                    break
    return hints


def print_summary(
    rows: Sequence[SummaryRow],
    *,
    dry_run: bool,
    stopped: bool,
    log_file: str,
    hints: Sequence[str] = (),
) -> None:
    headers = ("Target", "Type", "Planned" if dry_run else "Saved", "Skipped", "Errors", "Status")
    outs = {r.outcome for r in rows}
    status = (
        "stopped"
        if stopped
        else "failed"
        if outs & {"failed", "bot-blocked", "rate-limited"}
        else "partial"
        if "partial" in outs
        else "done"
    )
    body = [
        (r.target, r.kind, str(r.saved), str(r.skipped), str(r.errors), r.outcome) for r in rows
    ]
    tot = (
        "Total",
        "",
        str(sum(r.saved for r in rows)),
        str(sum(r.skipped for r in rows)),
        str(sum(r.errors for r in rows)),
        status,
    )
    w = [max(len(x[i]) for x in (headers, *body, tot)) for i in range(6)]
    fmt_str = f"{{:<{w[0]}}}  {{:<{w[1]}}}  {{:>{w[2]}}}  {{:>{w[3]}}}  {{:>{w[4]}}}  {{}}"
    sep = "-" * (sum(w) + 10)
    print(
        "\nRun Summary",
        fmt_str.format(*headers),
        sep,
        *(fmt_str.format(*r) for r in body),
        sep,
        fmt_str.format(*tot),
        sep="\n",
    )
    if stopped:
        print("Stopped early. Re-run to continue where you left off.")
    for hint in hints:
        print(f"Hint: {hint}")
    print(f"Detailed log: {log_file}")


def install_signal_handlers(stop_event: threading.Event) -> Any:
    def handle_sigint(_sig: int, _frame: object) -> None:
        if not stop_event.is_set():
            stop_event.set()
            os.write(
                2, b"\nStop requested - finishing current item. Press Ctrl+C again to abort.\n"
            )
        else:
            os.write(2, b"\nSecond Ctrl+C received - force aborting.\n")
            raise KeyboardInterrupt

    return signal.signal(signal.SIGINT, handle_sigint)


def main(argv: Sequence[str] | None = None) -> int:
    startup_warns: list[str] = []
    cfg, explicit_dur = resolve_config(argv, warn_fn=startup_warns.append)
    errors, warnings = run_preflight_checks(cfg)
    warnings = startup_warns + warnings
    for w in warnings:
        print(f"Warning: {w}")
    if errors:
        for e in errors:
            print(f"Error: {e}")
        return 1

    configure_file_logging(cfg.log_file)
    for w in warnings:
        log.warning(w)
    try:
        raw_targets = cfg.targets or load_targets_from_file(cfg.channels_file)
    except FileNotFoundError as exc:
        print(f"Error: {exc}")
        return 1
    if not raw_targets:
        print(f"No targets found. Pass URLs/@handles or add them to {cfg.channels_file}.")
        return 0

    targets = [parse_target(raw) for raw in raw_targets]
    completed = load_completed_channels(cfg.completed_file)
    stop_event, rows, active = threading.Event(), [], None
    flags = [
        f"mode={cfg.mode}",
        f"format={cfg.fmt}",
        f"out={cfg.output_dir}",
        *(["max=" + f"{cfg.max_height}p"] if cfg.mode == "video" and cfg.max_height > 0 else []),
        *([f"since={cfg.since}d"] if cfg.since is not None else []),
        *([f"subs={cfg.sub_langs}"] if cfg.subtitles else []),
        *(["metadata"] if cfg.metadata else []),
        *(["DRY-RUN"] if cfg.dry_run else []),
    ]
    print(f"Simple YouTube Downloader  {' · '.join(flags)}")
    print(f"Targets: {len(targets)}  ({len(completed)} completed channels cached)\n")
    log.info(f"Starting run — {len(targets)} target(s), {' '.join(flags)}")

    prev_sigint = install_signal_handlers(stop_event)
    try:
        for idx, target in enumerate(targets, start=1):
            if stop_event.is_set():
                break
            if (
                target.kind == "channel"
                and cfg.since is None
                and not cfg.dry_run
                and target.canonical_key in completed
            ):
                msg = f"[{idx}/{len(targets)}] Skipping (already completed): {target.raw}"
                log.info(msg)
                print(msg)
                rows.append(SummaryRow(target.raw, target.kind, 0, 0, 0, "cached"))
                continue

            log.info(f"[{idx}/{len(targets)}] Processing ({target.kind}): {target.url}")
            print(f"[{idx}/{len(targets)}] {target.raw} ({target.kind})")
            active = RunTracker(cfg, target, stop_event, explicit_duration_flags=explicit_dur)
            success = download_target_with_retry(active, make_ydl_opts(active))
            active.clear_progress()
            if active.should_mark_completed(success=success):
                mark_channel_completed(cfg.completed_file, target)
                completed.add(target.canonical_key)
                log.info(f"  Channel marked complete: {target.canonical_key}")
            rows.append(
                SummaryRow(
                    target.raw,
                    target.kind,
                    active.saved,
                    active.skipped,
                    active.errors,
                    active.classify_outcome(success=success),
                    active.last_error,
                )
            )
    except KeyboardInterrupt:
        if active is not None:
            active.clear_progress()
            active.cleanup_partial_file()
        print("\nAborted immediately.")
        return 130
    finally:
        signal.signal(signal.SIGINT, prev_sigint)

    hints = build_summary_hints(rows, has_cookies=bool(cfg.browser or cfg.cookiefile))
    print_summary(
        rows, dry_run=cfg.dry_run, stopped=stop_event.is_set(), log_file=cfg.log_file, hints=hints
    )
    return 1 if any(r.outcome in {"failed", "bot-blocked", "rate-limited"} for r in rows) else 0


if __name__ == "__main__":
    raise SystemExit(main())
