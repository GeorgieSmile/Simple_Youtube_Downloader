from __future__ import annotations

import signal
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
import yt_dlp
from rich.console import Console
from yt_dlp.utils import DownloadCancelled

import downloader as dl


class TestTargetNormalization:
    @pytest.mark.parametrize(
        ("raw", "expected_kind", "expected_url"),
        [
            ("@LinusTechTips", "channel", "https://www.youtube.com/@LinusTechTips/videos"),
            ("LinusTechTips", "channel", "https://www.youtube.com/@LinusTechTips/videos"),
            (
                "https://www.youtube.com/@mkbhd?si=abc123",
                "channel",
                "https://www.youtube.com/@mkbhd/videos",
            ),
            (
                "https://www.youtube.com/@mkbhd/featured?si=abc",
                "channel",
                "https://www.youtube.com/@mkbhd/videos",
            ),
            (
                "https://www.youtube.com/@mkbhd/about",
                "channel",
                "https://www.youtube.com/@mkbhd/videos",
            ),
            (
                "youtube.com/@mkbhd",
                "channel",
                "https://www.youtube.com/@mkbhd/videos",
            ),
            (
                "https://www.youtube.com/@mkbhd/streams?si=xyz",
                "channel",
                "https://www.youtube.com/@mkbhd/streams",
            ),
            (
                "https://www.youtube.com/channel/UCBJycsmduvYEL83R_U4JriQ",
                "channel",
                "https://www.youtube.com/channel/UCBJycsmduvYEL83R_U4JriQ/videos",
            ),
            (
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42s",
                "video",
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42s",
            ),
            (
                "youtu.be/dQw4w9WgXcQ?si=sharetoken",
                "video",
                "https://youtu.be/dQw4w9WgXcQ?si=sharetoken",
            ),
            (
                "https://www.youtube.com/shorts/abc123XYZ",
                "video",
                "https://www.youtube.com/shorts/abc123XYZ",
            ),
            (
                "https://www.youtube.com/playlist?list=PL12345",
                "playlist",
                "https://www.youtube.com/playlist?list=PL12345",
            ),
        ],
    )
    def test_classify_and_normalize(
        self, raw: str, expected_kind: str, expected_url: str
    ) -> None:
        target = dl.parse_target(raw)
        assert target.kind == expected_kind
        assert target.url == expected_url

    def test_channel_canonical_key_deduplicates_variants(self) -> None:
        variants = [
            "@mkbhd",
            "mkbhd",
            "youtube.com/@mkbhd",
            "https://www.youtube.com/@mkbhd",
            "https://www.youtube.com/@mkbhd/featured",
            "https://www.youtube.com/@MKBHD/videos?si=foo",
            "http://youtube.com/@mkbhd/",
        ]
        keys = {dl.parse_target(v).canonical_key for v in variants}
        assert len(keys) == 1

    def test_different_tabs_have_distinct_keys(self) -> None:
        videos = dl.parse_target("https://www.youtube.com/@mkbhd/videos")
        streams = dl.parse_target("https://www.youtube.com/@mkbhd/streams")
        assert videos.canonical_key != streams.canonical_key

    def test_legacy_completed_channels_backward_compatible(self, tmp_path: Path) -> None:
        completed_file = tmp_path / "completed_channels.txt"
        completed_file.write_text(
            "@mkbhd\nhttps://www.youtube.com/@LinusTechTips\n",
            encoding="utf-8",
        )
        loaded = dl.load_completed_channels(str(completed_file))
        assert len(loaded) == 2
        assert dl.parse_target("https://www.youtube.com/@MKBHD/videos").canonical_key in loaded
        assert dl.parse_target("LinusTechTips").canonical_key in loaded


class TestMatchFilter:
    def test_filters_duration_on_incomplete_pass_and_does_not_mutate_title(self) -> None:
        stop_event = threading.Event()
        stats = dl.make_stats()
        mf = dl.make_match_filter(
            min_duration=120,
            max_duration=5400,
            since_days=None,
            stop_event=stop_event,
            stats=stats,
        )

        long_title = "ทดสอบภาษาไทยยาวมาก " * 20
        short_info: dict[str, Any] = {"id": "vid1", "title": long_title, "duration": 45}
        reason = mf(short_info, incomplete=True)
        assert reason is not None
        assert "under 120s" in reason
        assert short_info["title"] == long_title
        assert stats["skipped"] == 1

        too_long_info: dict[str, Any] = {"id": "vid2", "title": long_title, "duration": 7200}
        reason = mf(too_long_info, incomplete=True)
        assert reason is not None
        assert "over 5400s" in reason
        assert stats["skipped"] == 2

        ok_info: dict[str, Any] = {"id": "vid3", "title": long_title, "duration": 300}
        assert mf(ok_info, incomplete=True) is None
        assert mf(ok_info, incomplete=False) is None
        assert ok_info["title"] == long_title
        assert "syd_title" in ok_info
        assert stats["skipped"] == 2

    def test_date_cutoff_ignores_incomplete_and_stops_after_streak(self) -> None:
        stop_event = threading.Event()
        stats = dl.make_stats()
        date_done = [False]
        mf = dl.make_match_filter(
            min_duration=0,
            max_duration=0,
            since_days=7,
            stop_event=stop_event,
            stats=stats,
            date_done_ref=date_done,
        )

        old_date = (datetime.now() - timedelta(days=30)).strftime("%Y%m%d")
        new_date = datetime.now().strftime("%Y%m%d")

        # Incomplete passes must not increment the consecutive old streak
        for i in range(10):
            assert mf({"id": f"inc{i}", "upload_date": old_date}, incomplete=True) is None
        assert date_done[0] is False

        # 4 old videos, then 1 new video resets streak
        for i in range(4):
            reason = mf({"id": f"old_a_{i}", "upload_date": old_date}, incomplete=False)
            assert reason is not None
        assert mf({"id": "fresh", "upload_date": new_date}, incomplete=False) is None
        assert date_done[0] is False

        # Now 5 consecutive old videos trigger cutoff
        for i in range(4):
            assert mf({"id": f"old_b_{i}", "upload_date": old_date}, incomplete=False) is not None
        with pytest.raises(DownloadCancelled):
            mf({"id": "old_b_4", "upload_date": old_date}, incomplete=False)
        assert date_done[0] is True

    def test_stop_event_cancels_immediately(self) -> None:
        stop_event = threading.Event()
        stop_event.set()
        mf = dl.make_match_filter(
            min_duration=0,
            max_duration=0,
            since_days=None,
            stop_event=stop_event,
            stats=dl.make_stats(),
        )
        with pytest.raises(DownloadCancelled):
            mf({"id": "v1", "duration": 300}, incomplete=False)


class TestCompletionAndRetries:
    def test_should_mark_completed_rules(self) -> None:
        channel = dl.parse_target("@mkbhd")
        video = dl.parse_target("https://youtu.be/dQw4w9WgXcQ")
        playlist = dl.parse_target("https://www.youtube.com/playlist?list=PL1")

        clean_stats = dl.make_stats()
        clean_stats["downloaded"] = 3

        assert dl.should_mark_completed(
            target=channel,
            success=True,
            stats=clean_stats,
            since_days=None,
            dry_run=False,
            stopped=False,
        )

        # --since mode must NEVER mark a channel permanently completed
        assert not dl.should_mark_completed(
            target=channel,
            success=True,
            stats=clean_stats,
            since_days=30,
            dry_run=False,
            stopped=False,
        )

        # Rate-limited channel must NOT be marked completed
        rl_stats = dl.make_stats()
        rl_stats["downloaded"] = 2
        rl_stats["errors"] = 1
        rl_stats["attempt_errors"] = 1
        rl_stats["rate_limited"] = True
        assert not dl.should_mark_completed(
            target=channel,
            success=True,
            stats=rl_stats,
            since_days=None,
            dry_run=False,
            stopped=False,
        )

        # Failed channel (0 downloaded, unresolved attempt errors even with skipped Shorts)
        failed_stats = dl.make_stats()
        failed_stats["skipped"] = 2
        failed_stats["errors"] = 5
        failed_stats["attempt_errors"] = 5
        assert not dl.should_mark_completed(
            target=channel,
            success=True,
            stats=failed_stats,
            since_days=None,
            dry_run=False,
            stopped=False,
        )

        # Recovered retry on an already-archived channel (attempt_errors == 0) SHOULD complete
        recovered_archived = dl.make_stats()
        recovered_archived["errors"] = 1  # from attempt 1
        recovered_archived["attempt_errors"] = 0  # attempt 2 succeeded cleanly
        assert dl.should_mark_completed(
            target=channel,
            success=True,
            stats=recovered_archived,
            since_days=None,
            dry_run=False,
            stopped=False,
        )

        # Dry run, stopped, single video, and playlist are never marked completed
        assert not dl.should_mark_completed(
            target=channel, success=True, stats=clean_stats,
            since_days=None, dry_run=True, stopped=False,
        )
        assert not dl.should_mark_completed(
            target=channel, success=True, stats=clean_stats,
            since_days=None, dry_run=False, stopped=True,
        )
        assert not dl.should_mark_completed(
            target=video, success=True, stats=clean_stats,
            since_days=None, dry_run=False, stopped=False,
        )
        assert not dl.should_mark_completed(
            target=playlist, success=True, stats=clean_stats,
            since_days=None, dry_run=False, stopped=False,
        )

    def test_retry_backs_off_resets_per_attempt_state_and_aborts_wait_on_stop(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        attempts = 0
        waits: list[float] = []

        class FakeYDL:
            def __init__(self, opts: dict[str, Any]) -> None:
                self.opts = opts

            def __enter__(self) -> FakeYDL:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def download(self, urls: list[str]) -> None:
                nonlocal attempts
                attempts += 1
                logger = self.opts["logger"]
                if attempts < 3:
                    # Simulate stale consecutive_old + 429 error before backoff
                    stats["_consecutive_old"] = 4
                    logger.error("HTTP Error 429: Too Many Requests")
                else:
                    # Verify per-attempt state was reset before attempt 3
                    assert stats["_consecutive_old"] == 0
                    assert stats["attempt_errors"] == 0
                    pp_hook = self.opts["postprocessor_hooks"][0]
                    pp_hook(
                        {
                            "status": "finished",
                            "postprocessor": "MoveFiles",
                            "info_dict": {"id": "ok1", "title": "Recovered"},
                        }
                    )

        monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)

        stop_event = threading.Event()
        monkeypatch.setattr(stop_event, "wait", lambda secs: waits.append(secs) or False)

        stats = dl.make_stats()
        pp_state: dict[str, str | None] = {"path": None}
        cfg = dl.AppConfig(max_retries=3, retry_wait=10)
        opts = dl.make_ydl_opts(
            cfg=cfg,
            target=dl.parse_target("@test"),
            stats=stats,
            pp_in_progress=pp_state,
            stop_event=stop_event,
            ui=None,
            explicit_duration_flags=False,
        )

        ok = dl.download_target_with_retry(
            url="https://www.youtube.com/@test/videos",
            ydl_opts=opts,
            stats=stats,
            pp_in_progress=pp_state,
            stop_event=stop_event,
            max_retries=cfg.max_retries,
            retry_wait=cfg.retry_wait,
        )

        assert ok is True
        assert attempts == 3
        assert waits == [10, 20]  # exponential backoff
        assert stats["rate_limited"] is False
        assert stats["attempt_errors"] == 0
        assert stats["downloaded"] == 1

        # Now verify stop_event interrupting retry backoff stops immediately
        attempts = 0
        waits.clear()
        stop_interrupt = threading.Event()
        monkeypatch.setattr(stop_interrupt, "wait", lambda secs: waits.append(secs) or True)
        stats2 = dl.make_stats()
        opts2 = dl.make_ydl_opts(
            cfg=cfg,
            target=dl.parse_target("@test"),
            stats=stats2,
            pp_in_progress={"path": None},
            stop_event=stop_interrupt,
        )
        ok2 = dl.download_target_with_retry(
            url="https://www.youtube.com/@test/videos",
            ydl_opts=opts2,
            stats=stats2,
            pp_in_progress={"path": None},
            stop_event=stop_interrupt,
            max_retries=3,
            retry_wait=10,
        )
        assert ok2 is False
        assert attempts == 1
        assert waits == [10]

    def test_bot_block_fails_fast_without_retries_or_completion(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        attempts = 0
        waits: list[float] = []

        class BotBlockYDL:
            def __init__(self, opts: dict[str, Any]) -> None:
                self.opts = opts

            def __enter__(self) -> BotBlockYDL:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def download(self, urls: list[str]) -> None:
                nonlocal attempts
                attempts += 1
                self.opts["logger"].error("ERROR: Sign in to confirm you're not a bot")
                # Subsequent video triggers match_filter -> DownloadCancelled bot-block path
                self.opts["match_filter"]({"id": "next_vid", "duration": 300}, incomplete=False)

        monkeypatch.setattr(yt_dlp, "YoutubeDL", BotBlockYDL)
        stop_event = threading.Event()
        monkeypatch.setattr(stop_event, "wait", lambda secs: waits.append(secs) or False)

        target = dl.parse_target("@blocked")
        stats = dl.make_stats()
        cfg = dl.AppConfig(max_retries=3, retry_wait=10)
        opts = dl.make_ydl_opts(
            cfg=cfg,
            target=target,
            stats=stats,
            pp_in_progress={"path": None},
            stop_event=stop_event,
        )

        ok = dl.download_target_with_retry(
            url=target.url,
            ydl_opts=opts,
            stats=stats,
            pp_in_progress={"path": None},
            stop_event=stop_event,
            max_retries=3,
            retry_wait=10,
        )

        assert ok is False
        assert attempts == 1  # failed fast without retrying
        assert waits == []
        assert stats["bot_blocked"] is True
        assert stats["rate_limited"] is False
        assert not dl.should_mark_completed(
            target=target,
            success=True,
            stats=stats,
            since_days=None,
            dry_run=False,
            stopped=False,
        )

        # Raised exception containing bot-block text must also fail fast without retry
        exc_attempts = 0

        class BotExcYDL:
            def __init__(self, opts: dict[str, Any]) -> None:
                self.opts = opts

            def __enter__(self) -> BotExcYDL:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def download(self, urls: list[str]) -> None:
                nonlocal exc_attempts
                exc_attempts += 1
                raise RuntimeError("Sign in to confirm you're not a bot")

        monkeypatch.setattr(yt_dlp, "YoutubeDL", BotExcYDL)
        exc_stats = dl.make_stats()
        exc_opts = dl.make_ydl_opts(
            cfg=cfg,
            target=target,
            stats=exc_stats,
            pp_in_progress={"path": None},
            stop_event=stop_event,
        )
        ok_exc = dl.download_target_with_retry(
            url=target.url,
            ydl_opts=exc_opts,
            stats=exc_stats,
            pp_in_progress={"path": None},
            stop_event=stop_event,
            max_retries=3,
            retry_wait=10,
        )
        assert ok_exc is False
        assert exc_attempts == 1
        assert waits == []
        assert exc_stats["bot_blocked"] is True


class TestHooksAndStats:
    def test_errors_not_double_counted_and_bot_vs_rate_limit_split(self) -> None:
        stats = dl.make_stats()
        pp_state: dict[str, str | None] = {"path": "/tmp/partial.opus"}
        logger = dl.YtdlpLogger(stats, pp_in_progress=pp_state)
        progress_hook = dl.make_progress_hook(pp_state, ui=None)

        logger.error("ERROR: Sign in to confirm you're not a bot")
        progress_hook({"status": "error"})

        assert stats["errors"] == 1
        assert stats["bot_blocked"] is True
        assert stats["rate_limited"] is False
        assert pp_state["path"] is None

        rl_stats = dl.make_stats()
        rl_logger = dl.YtdlpLogger(rl_stats)
        rl_logger.error("HTTP Error 429: Too Many Requests")
        assert rl_stats["rate_limited"] is True
        assert rl_stats["bot_blocked"] is False

    def test_downloaded_counted_only_after_final_movefiles_postprocessor(self) -> None:
        stats = dl.make_stats()
        pp_state: dict[str, str | None] = {"path": None}
        progress_hook = dl.make_progress_hook(pp_state, ui=None)
        pp_hook = dl.make_postprocessor_hook(stats, pp_state, ui=None)

        # Raw stream finish and intermediate postprocessors must NOT count as saved
        progress_hook({"status": "finished", "info_dict": {"id": "abc", "title": "Song"}})
        pp_hook(
            {
                "status": "started",
                "postprocessor": "ExtractAudio",
                "info_dict": {"id": "abc", "filepath": "/tmp/a.opus"},
            }
        )
        assert pp_state["path"] == "/tmp/a.opus"
        pp_hook(
            {
                "status": "finished",
                "postprocessor": "ExtractAudio",
                "info_dict": {"id": "abc", "title": "Song"},
            }
        )
        pp_hook(
            {
                "status": "finished",
                "postprocessor": "Metadata",
                "info_dict": {"id": "abc", "title": "Song"},
            }
        )
        assert stats["downloaded"] == 0

        # Final MoveFiles postprocessor counts once
        pp_hook(
            {
                "status": "finished",
                "postprocessor": "MoveFiles",
                "info_dict": {"id": "abc", "title": "Song"},
            }
        )
        pp_hook(
            {
                "status": "finished",
                "postprocessor": "MoveFiles",
                "info_dict": {"id": "abc", "title": "Song"},
            }
        )
        assert pp_state["path"] is None
        assert stats["downloaded"] == 1


class TestYdlOptionsAndFilenameBytes:
    def test_audio_default_opus_and_video_mp4_modes(self, tmp_path: Path) -> None:
        stop_event = threading.Event()
        audio_cfg = dl.AppConfig(output_dir=str(tmp_path), mode="audio", fmt="opus")
        audio_opts = dl.make_ydl_opts(
            cfg=audio_cfg,
            target=dl.parse_target("@chan"),
            stats=dl.make_stats(),
            pp_in_progress={"path": None},
            stop_event=stop_event,
        )
        assert audio_opts["format"] == "bestaudio/best"
        assert audio_opts["paths"] == {"home": str(tmp_path)}
        assert "trim_file_name" not in audio_opts
        assert audio_opts["postprocessors"][0] == {
            "key": "FFmpegExtractAudio",
            "preferredcodec": "opus",
        }
        assert audio_opts["postprocessors"][1]["key"] == "FFmpegMetadata"

        archive_path = tmp_path / "archive.txt"
        archive_path.write_text("youtube dQw4w9WgXcQ\n", encoding="utf-8")
        video_cfg = dl.AppConfig(
            output_dir=str(tmp_path),
            archive_file=str(archive_path),
            mode="video",
            fmt="mp4",
            max_height=720,
            subtitles=True,
            sub_langs="en,th",
            metadata=True,
            dry_run=True,
        )
        video_opts = dl.make_ydl_opts(
            cfg=video_cfg,
            target=dl.parse_target("https://youtu.be/dQw4w9WgXcQ"),
            stats=dl.make_stats(),
            pp_in_progress={"path": None},
            stop_event=stop_event,
        )
        assert "height<=720" in video_opts["format"]
        assert video_opts["merge_output_format"] == "mp4"
        assert all(pp["key"] != "FFmpegExtractAudio" for pp in video_opts["postprocessors"])
        assert video_opts["writesubtitles"] is True
        assert video_opts["writeautomaticsub"] is True
        assert video_opts["subtitleslangs"] == ["en", "th"]
        assert video_opts["writeinfojson"] is True
        assert video_opts["simulate"] is True
        # Dry-run MUST keep download_archive so yt-dlp skips already-downloaded videos
        assert video_opts["download_archive"] == str(archive_path)

    def test_single_video_skips_default_duration_filter_unless_explicit(self) -> None:
        stop_event = threading.Event()
        cfg = dl.AppConfig(min_duration=120, max_duration=5400)

        opts_default = dl.make_ydl_opts(
            cfg=cfg,
            target=dl.parse_target("https://youtu.be/short123"),
            stats=dl.make_stats(),
            pp_in_progress={"path": None},
            stop_event=stop_event,
            explicit_duration_flags=False,
        )
        short_check = opts_default["match_filter"](
            {"id": "short123", "duration": 30}, incomplete=False
        )
        assert short_check is None

        opts_explicit = dl.make_ydl_opts(
            cfg=cfg,
            target=dl.parse_target("https://youtu.be/short123"),
            stats=dl.make_stats(),
            pp_in_progress={"path": None},
            stop_event=stop_event,
            explicit_duration_flags=True,
        )
        assert (
            opts_explicit["match_filter"]({"id": "short123", "duration": 30}, incomplete=False)
            is not None
        )

    @pytest.mark.parametrize(
        "output_dir",
        [
            "downloads",
            "/tmp/" + "very_long_backup_directory_" * 5 + "out",
        ],
    )
    @pytest.mark.parametrize(
        "raw_title",
        [
            "รีวิว: ทดสอบชื่อคลิปภาษาไทยที่ยาวมากๆ: ตอนที่ 1/2? " * 8,
            "a:b:c?" * 40,
            "Long English Title Explaining Something Important About Python " * 4,
        ],
    )
    def test_real_ytdlp_filename_preserves_id_channel_and_byte_limit(
        self, output_dir: str, raw_title: str
    ) -> None:
        cfg = dl.AppConfig(output_dir=output_dir, max_filename_bytes=150)
        opts = dl.make_ydl_opts(
            cfg=cfg,
            target=dl.parse_target("@thai"),
            stats=dl.make_stats(),
            pp_in_progress={"path": None},
            stop_event=threading.Event(),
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

        assert full_path.parent.name == "TestChannel"
        assert "[dQw4w9WgXcQ].opus" in full_path.name
        assert len(full_path.name.encode("utf-8")) <= cfg.max_filename_bytes
        assert info["title"] == raw_title  # original metadata title untouched


class TestRichUIAndSignals:
    def test_rich_ui_escapes_hostile_markup_and_renders_badges(self) -> None:
        console = Console(record=True, width=120, force_terminal=False)
        ui = dl.DownloadUI(console=console)
        hostile_title = "Song [/bold] [Official MV] [red]Live"
        hostile_err = "ERROR: [/cyan] Failed [403]"

        with ui:
            ui.print_header(dl.AppConfig(output_dir="out/[test]"), 1, 0)
            ui.update_download_progress(hostile_title, 50, 100)
            ui.finish_download_progress()
            ui.log_event("saved", hostile_title)
            ui.log_event("dry-run", hostile_title)
            ui.log_event("warning", hostile_err)
            ui.log_event("error", hostile_err)
        ui.print_summary(
            [
                {
                    "target": "@band[/red]",
                    "kind": "channel",
                    "downloaded": 1,
                    "planned": 0,
                    "skipped": 0,
                    "errors": 0,
                    "status": "[green]ok[/green]",
                }
            ],
            dry_run=False,
            stopped=False,
            log_file="logs/[run].log",
        )

        rendered = console.export_text()
        assert "[saved]" in rendered
        assert "[would download]" in rendered
        assert "[warn]" in rendered
        assert "[error]" in rendered
        assert hostile_title in rendered
        assert hostile_err in rendered
        assert "@band[/red]" in rendered

    def test_double_sigint_sets_stop_then_raises_and_restores_handler(self, tmp_path: Path) -> None:
        partial = tmp_path / "incomplete.opus"
        partial.write_bytes(b"partial")
        pp_state: dict[str, str | None] = {"path": str(partial)}

        stop_event = threading.Event()
        prev = dl.install_signal_handlers(stop_event)
        try:
            handler = signal.getsignal(signal.SIGINT)
            assert callable(handler)
            # 1st Ctrl+C sets graceful stop_event without raising
            handler(signal.SIGINT, None)
            assert stop_event.is_set()
            # 2nd Ctrl+C raises KeyboardInterrupt
            with pytest.raises(KeyboardInterrupt):
                handler(signal.SIGINT, None)
        finally:
            signal.signal(signal.SIGINT, prev)

        dl.cleanup_partial_file(pp_state)
        assert not partial.exists()
        assert pp_state["path"] is None


class TestConfigAndPreflight:
    def test_config_toml_loaded_and_overridden_by_cli(self, tmp_path: Path) -> None:
        cfg_file = tmp_path / "config.toml"
        cfg_file.write_text(
            'format = "flac"\nmin_duration = 60\nrate_limit = "5M"\nunknown_key = 123\n',
            encoding="utf-8",
        )
        warnings: list[str] = []
        cfg, explicit_duration = dl.resolve_config(
            ["--config", str(cfg_file), "--format", "m4a", "--since", "14"],
            warn_fn=warnings.append,
        )
        assert cfg.fmt == "m4a"
        assert cfg.min_duration == 60
        assert cfg.rate_limit == 5 * 1024 * 1024
        assert cfg.since == 14
        assert explicit_duration is False
        assert any("unknown_key" in w for w in warnings)

    def test_config_toml_rejects_wrong_types(self, tmp_path: Path) -> None:
        bad_cfg = tmp_path / "bad.toml"
        bad_cfg.write_text('since = "7"\n', encoding="utf-8")
        with pytest.raises(ValueError, match="integer"):
            dl.load_toml_config(bad_cfg)

    def test_preflight_catches_invalid_options(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(dl.shutil, "which", lambda cmd: "/usr/bin/" + cmd)

        # Invalid mode and retry/sleep settings
        errors_mode, _ = dl.run_preflight_checks(
            dl.AppConfig(
                mode=cast(Any, "podcast"),
                max_retries=0,
                since=-1,
                sleep_min=10,
                sleep_max=5,
            )
        )
        assert any("mode" in e.lower() for e in errors_mode)
        assert any("max_retries" in e.lower() for e in errors_mode)
        assert any("--since" in e.lower() for e in errors_mode)
        assert any("sleep_max" in e.lower() for e in errors_mode)

        # Both --browser and --cookies
        cfg = dl.AppConfig(browser="firefox", cookiefile=str(tmp_path / "c.txt"))
        errors, _ = dl.run_preflight_checks(cfg)
        assert any("both" in e.lower() for e in errors)

        # Missing cookies file
        cfg = dl.AppConfig(cookiefile=str(tmp_path / "missing.txt"))
        errors, _ = dl.run_preflight_checks(cfg)
        assert any("not found" in e.lower() for e in errors)

        # Missing ffmpeg fails normal run, allowed in dry_run
        monkeypatch.setattr(dl.shutil, "which", lambda _cmd: None)
        errors_normal, _ = dl.run_preflight_checks(dl.AppConfig(dry_run=False))
        assert any("ffmpeg" in e.lower() for e in errors_normal)

        errors_dry, _ = dl.run_preflight_checks(dl.AppConfig(dry_run=True))
        assert not any("ffmpeg" in e.lower() for e in errors_dry)

        # Invalid duration bounds
        monkeypatch.setattr(dl.shutil, "which", lambda cmd: "/usr/bin/" + cmd)
        errors_dur, _ = dl.run_preflight_checks(dl.AppConfig(min_duration=500, max_duration=100))
        assert any("min-duration" in e.lower() or "min_duration" in e.lower() for e in errors_dur)

    def test_video_flag_overrides_audio_format_from_config(self, tmp_path: Path) -> None:
        cfg_file = tmp_path / "config.toml"
        cfg_file.write_text('format = "FLAC"\n', encoding="utf-8")
        cfg, _ = dl.resolve_config(["--config", str(cfg_file), "--video"])
        assert cfg.mode == "video"
        assert cfg.fmt == "mp4"


class TestEndToEndMain:
    def test_full_run_marks_completed_and_second_run_skips_while_since_reruns(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(dl.shutil, "which", lambda cmd: "/usr/bin/" + cmd)

        download_calls: list[str] = []

        class StubYDL:
            def __init__(self, opts: dict[str, Any]) -> None:
                self.opts = opts

            def __enter__(self) -> StubYDL:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def download(self, urls: list[str]) -> None:
                download_calls.extend(urls)
                pp_hook = self.opts["postprocessor_hooks"][0]
                pp_hook(
                    {
                        "status": "finished",
                        "postprocessor": "MoveFiles",
                        "info_dict": {"id": "v1", "title": "Demo [Official]"},
                    }
                )

        monkeypatch.setattr(yt_dlp, "YoutubeDL", StubYDL)

        prev_handler = signal.getsignal(signal.SIGINT)

        # 1. Incremental --since run downloads, but must NOT mark channel completed
        rc = dl.main(["@demo", "--since", "7"])
        assert rc == 0
        assert len(download_calls) == 1
        assert not (tmp_path / "completed_channels.txt").exists()
        assert signal.getsignal(signal.SIGINT) is prev_handler

        # 2. Full run downloads and marks canonical channel key completed
        rc = dl.main(["@demo"])
        assert rc == 0
        assert len(download_calls) == 2
        completed_text = (tmp_path / "completed_channels.txt").read_text(encoding="utf-8")
        assert "channel:/@demo/videos" in completed_text
        assert (tmp_path / "downloader.log").exists()

        # 3. Second full run with equivalent URL variant skips cached channel
        rc = dl.main(["https://www.youtube.com/@DEMO/featured"])
        assert rc == 0
        assert len(download_calls) == 2  # skipped!
        out = capsys.readouterr().out
        assert "Run Summary" in out
        assert "cached" in out
        assert "[saved]" in out
        assert "Demo [Official]" in out

    def test_summary_statuses_total_row_and_hints(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(dl.shutil, "which", lambda cmd: "/usr/bin/" + cmd)

        # 1. Partial run: 1 saved + 1 error -> row & Total show 'partial', exit code 0
        class PartialYDL:
            def __init__(self, opts: dict[str, Any]) -> None:
                self.opts = opts

            def __enter__(self) -> PartialYDL:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def download(self, urls: list[str]) -> None:
                self.opts["postprocessor_hooks"][0](
                    {
                        "status": "finished",
                        "postprocessor": "MoveFiles",
                        "info_dict": {"id": "ok1", "title": "Good Video"},
                    }
                )
                self.opts["logger"].error("ERROR: Video unavailable")

        monkeypatch.setattr(yt_dlp, "YoutubeDL", PartialYDL)
        rc = dl.main(["@partialchan"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "partial" in out
        assert "done" not in out

        # 2. Bot-blocked without cookies -> 'bot-blocked', Total 'failed', cookie hint, exit 1
        class BotYDL:
            def __init__(self, opts: dict[str, Any]) -> None:
                self.opts = opts

            def __enter__(self) -> BotYDL:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def download(self, urls: list[str]) -> None:
                self.opts["logger"].error("ERROR: Sign in to confirm you're not a bot")

        monkeypatch.setattr(yt_dlp, "YoutubeDL", BotYDL)
        rc = dl.main(["@botchan"])
        assert rc == 1
        out = " ".join(capsys.readouterr().out.split())
        assert "bot-blocked" in out
        assert "failed" in out
        assert "--browser firefox or --cookies cookies.txt" in out

        # 3. Bot-blocked WITH cookies -> refresh-cookies hint
        rc = dl.main(["@botchan", "--browser", "firefox"])
        assert rc == 1
        out = " ".join(capsys.readouterr().out.split())
        assert "Re-export cookies.txt or refresh your browser login" in out

        # 4. Generic failed error with hostile Rich markup -> safely escaped hint
        rows = [
            {
                "target": "@broken",
                "kind": "channel",
                "downloaded": 0,
                "planned": 0,
                "skipped": 0,
                "errors": 1,
                "outcome": "failed",
                "status": "[red]failed[/red]",
                "last_error": "ERROR: [/bold] DNS lookup failed [Errno 8]",
            },
            {
                "target": "@throttled",
                "kind": "channel",
                "downloaded": 0,
                "planned": 0,
                "skipped": 0,
                "errors": 1,
                "outcome": "rate-limited",
                "status": "[red]rate-limited[/red]",
                "last_error": "HTTP Error 429: Too Many Requests",
            },
        ]
        hints = dl.build_summary_hints(rows, has_cookies=False)
        assert any("sleep_min/sleep_max" in h for h in hints)
        assert any("[/bold] DNS lookup failed [Errno 8]" in h for h in hints)

        rec_console = Console(record=True, width=120, force_terminal=False)
        dl.DownloadUI(console=rec_console).print_summary(
            rows, dry_run=False, stopped=False, log_file="downloader.log", hints=hints
        )
        rendered = rec_console.export_text()
        assert "Hint:" in rendered
        assert "[/bold] DNS lookup failed [Errno 8]" in rendered
        assert "failed" in rendered

    def test_classify_outcome_precedence_and_hint_dedup_truncation(self) -> None:
        def s(**overrides: Any) -> dict[str, Any]:
            base = dl.make_stats()
            base.update(overrides)
            return base

        # Precedence: stopped > bot-blocked > rate-limited > failed > partial
        # > dry-run > up to date > ok
        assert dl.classify_target_outcome(
            success=False, stats=s(bot_blocked=True, rate_limited=True),
            dry_run=False, stopped=True, date_done=False,
        )[0] == "stopped"
        assert dl.classify_target_outcome(
            success=False, stats=s(bot_blocked=True, rate_limited=True),
            dry_run=False, stopped=False, date_done=False,
        )[0] == "bot-blocked"
        assert dl.classify_target_outcome(
            success=False, stats=s(rate_limited=True),
            dry_run=False, stopped=False, date_done=False,
        )[0] == "rate-limited"
        assert dl.classify_target_outcome(
            success=True, stats=s(downloaded=0, attempt_errors=1),
            dry_run=False, stopped=False, date_done=False,
        )[0] == "failed"
        assert dl.classify_target_outcome(
            success=True, stats=s(planned=0, attempt_errors=1),
            dry_run=True, stopped=False, date_done=False,
        )[0] == "failed"
        assert dl.classify_target_outcome(
            success=True, stats=s(planned=2, attempt_errors=1),
            dry_run=True, stopped=False, date_done=False,
        )[0] == "partial"
        assert dl.classify_target_outcome(
            success=True, stats=s(planned=2, attempt_errors=0),
            dry_run=True, stopped=False, date_done=False,
        )[0] == "dry-run"
        assert dl.classify_target_outcome(
            success=True, stats=s(downloaded=1, attempt_errors=0),
            dry_run=False, stopped=False, date_done=True,
        )[0] == "up to date"
        assert dl.classify_target_outcome(
            success=True, stats=s(downloaded=1, attempt_errors=0),
            dry_run=False, stopped=False, date_done=False,
        )[0] == "ok"

        # Total row stopped takes precedence over failed
        stopped_console = Console(record=True, width=120, force_terminal=False)
        dl.DownloadUI(console=stopped_console).print_summary(
            [
                {
                    "target": "@a",
                    "kind": "channel",
                    "downloaded": 0,
                    "planned": 0,
                    "skipped": 0,
                    "errors": 1,
                    "outcome": "failed",
                    "status": "[red]failed[/red]",
                }
            ],
            dry_run=False,
            stopped=True,
            log_file="downloader.log",
        )
        total_line = [
            line for line in stopped_console.export_text().splitlines() if "Total" in line
        ][0]
        assert "stopped" in total_line

        # Hints deduplicate repeated bot-block/rate-limit/error lines, trim >120 chars, cap at 2
        long_err = "E" * 150
        rows = [
            {"target": "@b1", "outcome": "bot-blocked", "last_error": "bot"},
            {"target": "@b2", "outcome": "bot-blocked", "last_error": "bot"},
            {"target": "@r1", "outcome": "rate-limited", "last_error": "429"},
            {"target": "@r2", "outcome": "rate-limited", "last_error": "429"},
            {"target": "@f1", "outcome": "failed", "last_error": long_err},
            {"target": "@f2", "outcome": "failed", "last_error": long_err},  # duplicate
            {"target": "@f3", "outcome": "failed", "last_error": "second unique error"},
            {"target": "@f4", "outcome": "failed", "last_error": "third unique error"},
        ]
        hints = dl.build_summary_hints(rows, has_cookies=False)
        assert len(hints) == 4  # 1 bot + 1 rate-limit + 2 capped unique generic errors
        assert hints[2].startswith("@f1: ") and hints[2].endswith("...")
        assert len(hints[2].removeprefix("@f1: ")) == 120
        assert hints[3] == "@f3: second unique error"
