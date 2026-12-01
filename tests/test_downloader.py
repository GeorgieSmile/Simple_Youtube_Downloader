from __future__ import annotations

import signal
import threading
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
import yt_dlp
from yt_dlp.utils import DownloadCancelled

import downloader as dl


def make_fake_ydl(on_download: Callable[[dict[str, Any], list[str]], None]) -> type[Any]:
    class FakeYDL:
        def __init__(self, opts: dict[str, Any]) -> None:
            self.opts = opts

        def __enter__(self) -> FakeYDL:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def download(self, urls: list[str]) -> None:
            on_download(self.opts, urls)

    return FakeYDL


def move_files_event(vid: str = "v1", title: str = "Demo") -> dict[str, Any]:
    return {
        "status": "finished",
        "postprocessor": "MoveFiles",
        "info_dict": {"id": vid, "title": title},
    }


def make_tracker(
    raw: str = "@test",
    stop: threading.Event | None = None,
    *,
    explicit_dur: bool = False,
    **cfg_overrides: Any,
) -> dl.RunTracker:
    return dl.RunTracker(
        dl.AppConfig(**cfg_overrides),
        dl.parse_target(raw),
        stop or threading.Event(),
        explicit_duration_flags=explicit_dur,
        emit_output=False,
    )


class TestTargetNormalization:
    @pytest.mark.parametrize(
        ("raw", "kind", "url"),
        [
            ("@LinusTechTips", "channel", "https://www.youtube.com/@LinusTechTips/videos"),
            ("LinusTechTips", "channel", "https://www.youtube.com/@LinusTechTips/videos"),
            (
                "https://www.youtube.com/@mkbhd?si=abc",
                "channel",
                "https://www.youtube.com/@mkbhd/videos",
            ),
            (
                "https://www.youtube.com/@mkbhd/featured?si=a",
                "channel",
                "https://www.youtube.com/@mkbhd/videos",
            ),
            (
                "https://www.youtube.com/@mkbhd/about",
                "channel",
                "https://www.youtube.com/@mkbhd/videos",
            ),
            ("youtube.com/@mkbhd", "channel", "https://www.youtube.com/@mkbhd/videos"),
            (
                "https://www.youtube.com/@mkbhd/streams?si=x",
                "channel",
                "https://www.youtube.com/@mkbhd/streams",
            ),
            (
                "https://www.youtube.com/channel/UC123",
                "channel",
                "https://www.youtube.com/channel/UC123/videos",
            ),
            (
                "https://www.youtube.com/watch?v=abc&t=42s",
                "video",
                "https://www.youtube.com/watch?v=abc&t=42s",
            ),
            ("youtu.be/abc?si=tok", "video", "https://youtu.be/abc?si=tok"),
            ("https://www.youtube.com/shorts/abc", "video", "https://www.youtube.com/shorts/abc"),
            (
                "https://www.youtube.com/playlist?list=PL1",
                "playlist",
                "https://www.youtube.com/playlist?list=PL1",
            ),
        ],
    )
    def test_classify_and_normalize(self, raw: str, kind: str, url: str) -> None:
        t = dl.parse_target(raw)
        assert (t.kind, t.url) == (kind, url)

    def test_canonical_keys_and_legacy_completed_file(self, tmp_path: Path) -> None:
        variants = [
            "@mkbhd",
            "mkbhd",
            "youtube.com/@mkbhd",
            "https://www.youtube.com/@mkbhd",
            "https://www.youtube.com/@mkbhd/featured",
            "https://www.youtube.com/@MKBHD/videos?si=foo",
            "http://youtube.com/@mkbhd/",
        ]
        assert len({dl.parse_target(v).canonical_key for v in variants}) == 1
        k_vid = dl.parse_target("https://www.youtube.com/@mkbhd/videos").canonical_key
        k_str = dl.parse_target("https://www.youtube.com/@mkbhd/streams").canonical_key
        assert k_vid != k_str

        completed = tmp_path / "completed_channels.txt"
        completed.write_text("@mkbhd\nhttps://www.youtube.com/@LinusTechTips\n", encoding="utf-8")
        loaded = dl.load_completed_channels(str(completed))
        assert loaded == {k_vid, dl.parse_target("LinusTechTips").canonical_key}


class TestTrackerFiltersAndHooks:
    def test_duration_filter_preserves_title_and_populates_syd_title(self) -> None:
        t = make_tracker(min_duration=120, max_duration=5400)
        long_title = "ทดสอบภาษาไทยยาวมาก " * 20

        short_info: dict[str, Any] = {"id": "v1", "title": long_title, "duration": 45}
        assert "under 120s" in (t.match_filter(short_info, incomplete=True) or "")
        assert short_info["title"] == long_title

        long_info: dict[str, Any] = {"id": "v2", "title": long_title, "duration": 7200}
        assert "over 5400s" in (t.match_filter(long_info, incomplete=True) or "")

        ok_info: dict[str, Any] = {"id": "v3", "title": long_title, "duration": 300}
        assert t.match_filter(ok_info, incomplete=True) is None
        assert t.match_filter(ok_info, incomplete=False) is None
        assert ok_info["title"] == long_title and "syd_title" in ok_info and t.skipped == 2

    def test_date_cutoff_ignores_incomplete_resets_and_stops_on_streak(self) -> None:
        t = make_tracker(min_duration=0, max_duration=0, since=7)
        old = (datetime.now() - timedelta(days=30)).strftime("%Y%m%d")
        new = datetime.now().strftime("%Y%m%d")

        for i in range(10):
            assert t.match_filter({"id": f"i{i}", "upload_date": old}, incomplete=True) is None
        assert t.date_done is False

        for i in range(4):
            assert t.match_filter({"id": f"a{i}", "upload_date": old}, incomplete=False) is not None
        assert t.match_filter({"id": "fresh", "upload_date": new}, incomplete=False) is None
        assert t.date_done is False

        for i in range(4):
            assert t.match_filter({"id": f"b{i}", "upload_date": old}, incomplete=False) is not None
        with pytest.raises(DownloadCancelled):
            t.match_filter({"id": "b4", "upload_date": old}, incomplete=False)
        assert t.date_done is True

    def test_stop_event_and_hooks(self) -> None:
        stop = threading.Event()
        stop.set()
        with pytest.raises(DownloadCancelled):
            make_tracker(stop=stop).match_filter({"id": "v1", "duration": 300}, incomplete=False)

        t = make_tracker()
        t.active_pp_path = "/tmp/partial.opus"
        t.error("ERROR: Sign in to confirm you're not a bot")
        t.progress_hook({"status": "error"})
        assert (t.errors, t.bot_blocked, t.rate_limited, t.active_pp_path) == (1, True, False, None)

        rl = make_tracker()
        rl.error("HTTP Error 429: Too Many Requests")
        assert (rl.rate_limited, rl.bot_blocked) == (True, False)

        dl_t = make_tracker()
        dl_t.progress_hook({"status": "finished", "info_dict": {"id": "a", "title": "Song"}})
        dl_t.postprocessor_hook(
            {
                "status": "started",
                "postprocessor": "ExtractAudio",
                "info_dict": {"id": "a", "filepath": "/tmp/a.opus"},
            }
        )
        assert dl_t.active_pp_path == "/tmp/a.opus"
        for pp in ("ExtractAudio", "Metadata"):
            dl_t.postprocessor_hook(
                {"status": "finished", "postprocessor": pp, "info_dict": {"id": "a"}}
            )
        assert dl_t.saved == 0
        dl_t.postprocessor_hook(move_files_event("a", "Song"))
        dl_t.postprocessor_hook(move_files_event("a", "Song"))
        assert (dl_t.active_pp_path, dl_t.saved) == (None, 1)

    def test_tty_progress_hook_sanitizes_and_clears(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(dl.sys.stdout, "isatty", lambda: True)
        t = dl.RunTracker(
            dl.AppConfig(), dl.parse_target("@t"), threading.Event(), emit_output=True
        )
        t.progress_hook(
            {
                "status": "downloading",
                "downloaded_bytes": 50,
                "total_bytes": 100,
                "info_dict": {"title": "Line1\nLine2"},
            }
        )
        t.progress_hook({"status": "finished"})
        out = capsys.readouterr().out
        assert (
            "50.0%" in out and "Line1 Line2" in out and "\r\033[K" in out and not t._progress_shown
        )


class TestCompletionAndRetries:
    def test_should_mark_completed_rules(self) -> None:
        stop = threading.Event()
        stop.set()
        cases = [
            ("@mkbhd", {}, {"saved": 3}, True),
            ("@mkbhd", {"since": 30}, {"saved": 3}, False),
            ("https://youtu.be/abc", {}, {"saved": 3}, False),
            ("https://www.youtube.com/playlist?list=PL1", {}, {"saved": 3}, False),
            ("@mkbhd", {"dry_run": True}, {"saved": 3}, False),
            ("@mkbhd", {"stop": stop}, {"saved": 3}, False),
            ("@mkbhd", {}, {"saved": 2, "rate_limited": True}, False),
            ("@mkbhd", {}, {"attempt_errors": 2}, False),
            ("@mkbhd", {}, {"errors": 1, "attempt_errors": 0}, True),  # recovered archived channel
        ]
        for raw, kw, attrs, expected in cases:
            t = make_tracker(raw, **kw)
            for k, v in attrs.items():
                setattr(t, k, v)
            assert t.should_mark_completed(success=True) is expected

    def test_retry_backoff_and_stop_interrupt(self, monkeypatch: pytest.MonkeyPatch) -> None:
        attempts, waits = 0, []
        stop = threading.Event()
        monkeypatch.setattr(stop, "wait", lambda s: waits.append(s) or False)
        t = make_tracker("@test", stop=stop, max_retries=3, retry_wait=10)

        def on_download(opts: dict[str, Any], _urls: list[str]) -> None:
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                t._consecutive_old = 4
                opts["logger"].error("HTTP Error 429: Too Many Requests")
            else:
                assert (t._consecutive_old, t.attempt_errors) == (0, 0)
                opts["postprocessor_hooks"][0](move_files_event("ok1", "Recovered"))

        monkeypatch.setattr(yt_dlp, "YoutubeDL", make_fake_ydl(on_download))
        ok = dl.download_target_with_retry(t, dl.make_ydl_opts(t))
        assert (ok, attempts, waits, t.rate_limited, t.attempt_errors, t.saved) == (
            True,
            3,
            [10, 20],
            False,
            0,
            1,
        )

        attempts = 0
        waits.clear()
        stop_int = threading.Event()
        monkeypatch.setattr(stop_int, "wait", lambda s: waits.append(s) or True)
        t2 = make_tracker("@test", stop=stop_int, max_retries=3, retry_wait=10)
        assert (dl.download_target_with_retry(t2, dl.make_ydl_opts(t2)), attempts, waits) == (
            False,
            1,
            [10],
        )

    @pytest.mark.parametrize("via_exception", [False, True])
    def test_bot_block_fails_fast(
        self, monkeypatch: pytest.MonkeyPatch, via_exception: bool
    ) -> None:
        attempts, waits = 0, []
        stop = threading.Event()
        monkeypatch.setattr(stop, "wait", lambda s: waits.append(s) or False)

        def on_download(opts: dict[str, Any], _urls: list[str]) -> None:
            nonlocal attempts
            attempts += 1
            if via_exception:
                raise RuntimeError("Sign in to confirm you're not a bot")
            opts["logger"].error("ERROR: Sign in to confirm you're not a bot")
            opts["match_filter"]({"id": "next", "duration": 300}, incomplete=False)

        monkeypatch.setattr(yt_dlp, "YoutubeDL", make_fake_ydl(on_download))
        t = make_tracker("@blocked", stop=stop, max_retries=3, retry_wait=10)
        ok = dl.download_target_with_retry(t, dl.make_ydl_opts(t))
        assert (ok, attempts, waits, t.bot_blocked, t.rate_limited) == (False, 1, [], True, False)
        assert not t.should_mark_completed(success=True)


class TestYdlOptionsAndFilenames:
    def test_audio_video_opts_and_single_video_duration(self, tmp_path: Path) -> None:
        a_opts = dl.make_ydl_opts(make_tracker("@chan", output_dir=str(tmp_path)))
        assert a_opts["format"] == "bestaudio/best"
        assert a_opts["lazy_playlist"] is True
        assert a_opts["paths"] == {"home": str(tmp_path)} and "trim_file_name" not in a_opts
        assert a_opts["postprocessors"][0] == {
            "key": "FFmpegExtractAudio",
            "preferredcodec": "opus",
        }
        assert a_opts["postprocessors"][1]["key"] == "FFmpegMetadata"

        archive = tmp_path / "archive.txt"
        archive.write_text("youtube dQw4w9WgXcQ\n", encoding="utf-8")
        vt = make_tracker(
            "https://youtu.be/dQw4w9WgXcQ",
            output_dir=str(tmp_path),
            archive_file=str(archive),
            mode="video",
            fmt="mp4",
            max_height=720,
            subtitles=True,
            sub_langs="en,th",
            metadata=True,
            dry_run=True,
        )
        v_opts = dl.make_ydl_opts(vt)
        assert "height<=720" in v_opts["format"] and v_opts["merge_output_format"] == "mp4"
        assert all(pp["key"] != "FFmpegExtractAudio" for pp in v_opts["postprocessors"])
        assert (
            v_opts["writesubtitles"],
            v_opts["writeautomaticsub"],
            v_opts["subtitleslangs"],
        ) == (
            True,
            True,
            ["en", "th"],
        )
        assert (v_opts["writeinfojson"], v_opts["simulate"], v_opts["download_archive"]) == (
            True,
            True,
            str(archive),
        )
        assert vt.match_filter({"id": "s1", "duration": 30}, incomplete=False) is None
        et = make_tracker("https://youtu.be/dQw4w9WgXcQ", explicit_dur=True)
        assert et.match_filter({"id": "s1", "duration": 30}, incomplete=False) is not None

    @pytest.mark.parametrize("output_dir", ["downloads", "/tmp/" + "very_long_dir_" * 6 + "out"])
    @pytest.mark.parametrize(
        "raw_title",
        [
            "รีวิว: ทดสอบชื่อคลิปภาษาไทยที่ยาวมากๆ: ตอนที่ 1/2? " * 8,
            "a:b:c?" * 40,
            "Long English Title Explaining Something Important About Python " * 4,
        ],
    )
    def test_real_ytdlp_filename_byte_limit(self, output_dir: str, raw_title: str) -> None:
        opts = dl.make_ydl_opts(
            make_tracker("@thai", output_dir=output_dir, max_filename_bytes=150)
        )
        info: dict[str, Any] = {
            "id": "dQw4w9WgXcQ",
            "title": raw_title,
            "uploader": "TestChannel",
            "ext": "opus",
            "duration": 300,
        }
        assert opts["match_filter"](info, incomplete=False) is None
        with yt_dlp.YoutubeDL(cast(Any, opts)) as ydl:
            full_path = Path(ydl.prepare_filename(cast(Any, info)))
        assert full_path.parent.name == "TestChannel" and "[dQw4w9WgXcQ].opus" in full_path.name
        assert len(full_path.name.encode("utf-8")) <= 150 and info["title"] == raw_title


class TestConfigPreflightAndSignals:
    def test_toml_loading_cli_override_and_mode_switch(self, tmp_path: Path) -> None:
        cfg_file = tmp_path / "config.toml"
        cfg_file.write_text(
            'format = "FLAC"\nmin_duration = 60\nrate_limit = "5M"\nunknown_key = 1\n', "utf-8"
        )
        warns: list[str] = []
        cfg, exp_dur = dl.resolve_config(
            ["--config", str(cfg_file), "--format", "m4a", "--since", "14"], warn_fn=warns.append
        )
        assert (cfg.fmt, cfg.min_duration, cfg.rate_limit, cfg.since, exp_dur) == (
            "m4a",
            60,
            5 * 1024**2,
            14,
            False,
        )
        assert any("unknown_key" in w for w in warns)

        cfg_vid, _ = dl.resolve_config(["--config", str(cfg_file), "--video"])
        assert (cfg_vid.mode, cfg_vid.fmt) == ("video", "mp4")

        cfg_empty, _ = dl.resolve_config(["--config", str(cfg_file), "--format", ""])
        assert cfg_empty.fmt == ""

        bad = tmp_path / "bad.toml"
        bad.write_text('since = "7"\n', encoding="utf-8")
        with pytest.raises(ValueError, match="int"):
            dl.load_toml_config(bad)

    def test_preflight_and_sigint(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(dl.shutil, "which", lambda cmd: "/usr/bin/" + cmd)
        errs, _ = dl.run_preflight_checks(
            dl.AppConfig(
                mode=cast(Any, "podcast"),
                max_retries=0,
                since=-1,
                sleep_min=10,
                sleep_max=5,
                min_duration=500,
                max_duration=100,
                browser="firefox",
                cookiefile=str(tmp_path / "missing.txt"),
            )
        )
        joined = "\n".join(errs).lower()
        for needle in (
            "mode",
            "max_retries",
            "--since",
            "sleep_max",
            "min-duration",
            "both",
            "not found",
        ):
            assert needle in joined

        monkeypatch.setattr(dl.shutil, "which", lambda _cmd: None)
        e_norm, warns = dl.run_preflight_checks(dl.AppConfig(dry_run=False))
        e_dry, _ = dl.run_preflight_checks(dl.AppConfig(dry_run=True))
        assert any("ffmpeg" in e.lower() for e in e_norm) and not any(
            "ffmpeg" in e.lower() for e in e_dry
        )
        assert any("deno" in w.lower() for w in warns)

        partial = tmp_path / "incomplete.opus"
        partial.write_bytes(b"partial")
        stop = threading.Event()
        t = make_tracker(stop=stop)
        t.active_pp_path = str(partial)
        prev = dl.install_signal_handlers(stop)
        try:
            handler = signal.getsignal(signal.SIGINT)
            assert callable(handler)
            handler(signal.SIGINT, None)
            assert stop.is_set()
            with pytest.raises(KeyboardInterrupt):
                handler(signal.SIGINT, None)
        finally:
            signal.signal(signal.SIGINT, prev)
        t.cleanup_partial_file()
        assert not partial.exists() and t.active_pp_path is None


class TestEndToEndMain:
    def test_resume_lifecycle_and_since_skip(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(dl.shutil, "which", lambda cmd: "/usr/bin/" + cmd)
        calls: list[str] = []

        def on_dl(opts: dict[str, Any], urls: list[str]) -> None:
            calls.extend(urls)
            opts["postprocessor_hooks"][0](move_files_event("v1", "Demo [Official]"))

        monkeypatch.setattr(yt_dlp, "YoutubeDL", make_fake_ydl(on_dl))
        prev = signal.getsignal(signal.SIGINT)

        assert dl.main(["@demo", "--since", "7"]) == 0
        assert len(calls) == 1 and not (tmp_path / "completed_channels.txt").exists()
        assert signal.getsignal(signal.SIGINT) is prev

        assert dl.main(["@demo"]) == 0 and len(calls) == 2
        assert "channel:/@demo/videos" in (tmp_path / "completed_channels.txt").read_text("utf-8")
        assert (tmp_path / "downloader.log").exists()

        assert dl.main(["https://www.youtube.com/@DEMO/featured"]) == 0 and len(calls) == 2
        out = capsys.readouterr().out
        for s in ("Run Summary", "cached", "[saved]", "Demo [Official]"):
            assert s in out

    def test_summary_statuses_hints_and_precedence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(dl.shutil, "which", lambda cmd: "/usr/bin/" + cmd)

        def partial_dl(opts: dict[str, Any], _urls: list[str]) -> None:
            opts["postprocessor_hooks"][0](move_files_event("ok1", "Good Video"))
            opts["logger"].error("ERROR: Video unavailable")

        monkeypatch.setattr(yt_dlp, "YoutubeDL", make_fake_ydl(partial_dl))
        assert dl.main(["@partial"]) == 0
        out = capsys.readouterr().out
        assert "partial" in out and "done" not in out

        def bot_dl(opts: dict[str, Any], _urls: list[str]) -> None:
            opts["logger"].error("ERROR: Sign in to confirm you're not a bot")

        monkeypatch.setattr(yt_dlp, "YoutubeDL", make_fake_ydl(bot_dl))
        assert dl.main(["@bot"]) == 1
        out = capsys.readouterr().out
        assert (
            "bot-blocked" in out
            and "failed" in out
            and "--browser firefox or --cookies cookies.txt" in out
        )
        assert dl.main(["@bot", "--browser", "firefox"]) == 1
        assert "Re-export cookies.txt or refresh your browser login" in capsys.readouterr().out

        stop = threading.Event()
        stop.set()
        for cfg_kw, attrs, ok, exp in [
            ({"stop": stop}, {"bot_blocked": True}, False, "stopped"),
            ({}, {"bot_blocked": True, "rate_limited": True}, False, "bot-blocked"),
            ({}, {"rate_limited": True}, False, "rate-limited"),
            ({}, {"saved": 0, "attempt_errors": 1}, True, "failed"),
            ({"dry_run": True}, {"saved": 2, "attempt_errors": 1}, True, "partial"),
            ({"dry_run": True}, {"saved": 2}, True, "dry-run"),
            ({}, {"saved": 1, "date_done": True}, True, "up to date"),
            ({}, {"saved": 1}, True, "ok"),
        ]:
            t = make_tracker(**cfg_kw)
            for k, v in attrs.items():
                setattr(t, k, v)
            assert t.classify_outcome(success=ok) == exp

        rows = [
            dl.SummaryRow("@b1", "channel", 0, 0, 1, "bot-blocked", "bot"),
            dl.SummaryRow("@b2", "channel", 0, 0, 1, "bot-blocked", "bot"),
            dl.SummaryRow("@r1", "channel", 0, 0, 1, "rate-limited", "429"),
            dl.SummaryRow("@f1", "channel", 0, 0, 1, "failed", "E" * 150),
            dl.SummaryRow("@f2", "channel", 0, 0, 1, "failed", "E" * 150),
            dl.SummaryRow("@f3", "channel", 0, 0, 1, "failed", "second unique"),
            dl.SummaryRow("@f4", "channel", 0, 0, 1, "failed", "third unique"),
        ]
        hints = dl.build_summary_hints(rows, has_cookies=False)
        assert (
            len(hints) == 4
            and "sleep_min/sleep_max" in hints[1]
            and hints[2] == "@f1: " + "E" * 117 + "..."
            and hints[3] == "@f3: second unique"
        )

        dl.print_summary([rows[3]], dry_run=False, stopped=True, log_file="downloader.log")
        assert (
            "stopped"
            in [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("Total")][0]
        )
