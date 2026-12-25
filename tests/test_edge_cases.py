"""Edge-case tests for configuration parsing, encoders, quota, backups and process control."""

import io
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import mamoru  # noqa: E402


def make_config(**overrides):
    values = dict(
        cameras=[],
        recordings_dir=Path("/tmp/recordings"),
        segment_seconds=300,
        reconnect_seconds=0.01,
        recordings_max_size_mb=500,
        ffmpeg_bin="ffmpeg",
        ffmpeg_input_args=[],
        ffmpeg_output_args=[],
    )
    values.update(overrides)
    return mamoru.Config(**values)


class TempCwdMixin:
    def setUp(self):
        self._old_cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        os.chdir(self.tmp_path)

    def tearDown(self):
        os.chdir(self._old_cwd)
        self._tmp.cleanup()


class ConfigEdgeCaseTests(TempCwdMixin, unittest.TestCase):
    def load_with_clean_env(self, path):
        with mock.patch.dict(os.environ, {}, clear=False):
            for key in mamoru.SCALAR_KEYS:
                os.environ.pop(key, None)
            return mamoru.load_config(path)

    def test_parse_config_value_quoting_and_escapes(self):
        cases = [
            ("", ""),
            ('""', ""),
            ("''", ""),
            ("  literal value  ", "literal value"),
            ('"a\\"b\\\\c\\nd\\re\\tf"', 'a"b\\c\nd\re\tf'),
            ('"unknown\\zescape"', "unknown\\zescape"),
            ('"quoted" # trailing comment', "quoted"),
            ("'literal\\nback'", "literal\\nback"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(
                    mamoru._parse_config_value(raw, Path("env"), 3, "KEY"), expected
                )

    def test_parse_config_value_rejects_dangling_backslash_unclosed_and_trailing(self):
        cases = [
            '"dangling\\',
            "'unclosed",
            '"value" extra',
            '"value"extra',
            "'can't escape single quote'",
        ]
        for raw in cases:
            with self.subTest(raw=raw):
                with self.assertRaises(mamoru.ConfigError):
                    mamoru._parse_config_value(raw, Path("env"), 7, "KEY")

    def test_non_utf8_config_file_raises_config_error_not_traceback(self):
        path = self.tmp_path / "env"
        path.write_bytes(b"CAMERA=cam-1=rtsp://127.0.0.1/live\nBAD=\xff\xfe\n")
        with self.assertRaises(mamoru.ConfigError) as ctx:
            mamoru.parse_env_file(path)
        self.assertIn("Unable to read config file", str(ctx.exception))

    def test_utf8_bom_and_export_prefix(self):
        path = self.tmp_path / "env"
        path.write_bytes(
            b"\xef\xbb\xbfexport CAMERA=cam-1=rtsp://127.0.0.1/live\n"
            b"  export SEGMENT_SECONDS=12\n"
        )
        cfg = self.load_with_clean_env(path)
        self.assertEqual(cfg.cameras[0].name, "cam-1")
        self.assertEqual(cfg.segment_seconds, 12)

    def test_malformed_env_lines(self):
        cases = [
            "NO_EQUALS_SIGN\n",
            "=value\n",
            "1INVALID=value\n",
            "BAD-KEY=value\n",
            "export\n",
            'CAMERA=cam-1=rtsp://127.0.0.1/live\nFFMPEG_INPUT_ARGS="unterminated\n',
            'CAMERA=cam-1=rtsp://127.0.0.1/live\nFFMPEG_INPUT_ARGS="ok" junk\n',
        ]
        for content in cases:
            path = self.tmp_path / "env"
            path.write_text(content, encoding="utf-8")
            with self.subTest(content=content):
                with self.assertRaises(mamoru.ConfigError):
                    mamoru.parse_env_file(path)

    def test_reconnect_seconds_rejects_non_finite_numbers(self):
        for raw in ("nan", "NaN", "inf", "-inf", "Infinity", "0", "-1", "abc"):
            with self.subTest(raw=raw):
                with self.assertRaises(mamoru.ConfigError):
                    mamoru._positive_float("RECONNECT_SECONDS", raw)

    def test_camera_name_and_encoder_name_reject_trailing_newline(self):
        self.assertIsNone(mamoru.CAMERA_NAME_RE.match("cam\n"))
        self.assertIsNone(mamoru.VIDEO_ENCODER_RE.match("libx264\n"))
        # load_config trims values, so escaped trailing newlines cannot bypass the
        # name validation either.
        path = self.tmp_path / "env"
        path.write_text(
            'CAMERA="cam\\n=rtsp://127.0.0.1/live"\nVIDEO_ENCODER="libx264\\n"\n',
            encoding="utf-8",
        )
        cfg = self.load_with_clean_env(path)
        self.assertEqual(cfg.cameras[0].name, "cam")
        self.assertEqual(cfg.video_encoder, "libx264")

    def test_camera_name_length_boundary(self):
        self.assertIsNotNone(mamoru.CAMERA_NAME_RE.match("a" * 64))
        self.assertIsNone(mamoru.CAMERA_NAME_RE.match("a" * 65))
        path = self.tmp_path / "env"
        path.write_text(f"CAMERA={'a' * 64}=rtsp://127.0.0.1/live\n", encoding="utf-8")
        cfg = self.load_with_clean_env(path)
        self.assertEqual(cfg.cameras[0].name, "a" * 64)

        path.write_text(f"CAMERA={'a' * 65}=rtsp://127.0.0.1/live\n", encoding="utf-8")
        with self.assertRaises(mamoru.ConfigError):
            self.load_with_clean_env(path)

    def test_url_normalization_edge_cases(self):
        cases = [
            ("RTSP://user@127.0.0.1/live", "rtsp://user@127.0.0.1/live"),
            ("rtsps://user:@127.0.0.1/live", "rtsps://user:@127.0.0.1/live"),
            ("rtsp://@127.0.0.1/live", "rtsp://@127.0.0.1/live"),
            ("rtsp://[::1]:554/live", "rtsp://[::1]:554/live"),
            (
                "RTSP://user:pa@ss@[::1]:554/live",
                "rtsp://user:pa%40ss@[::1]:554/live",
            ),
            (
                "rtsp://user:p%40@127.0.0.1/live",
                "rtsp://user:p%40@127.0.0.1/live",
            ),
            (
                "rtsp://user:p%2@127.0.0.1/live",
                "rtsp://user:p%252@127.0.0.1/live",
            ),
            (
                "rtsp://user:p@ss%2Fword@127.0.0.1/live?a=b",
                "rtsp://user:p%40ss%2Fword@127.0.0.1/live?a=b",
            ),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(mamoru.normalize_rtsp_url(raw), expected)

    def test_invalid_urls_are_rejected_without_leaking_credentials(self):
        secret = "TopSecret"
        cases = [
            f"rtsp://user:{secret}@host:notaport/live",
            f"rtsp://user:{secret}@host:99999/live",
            f"rtsp://user:{secret}@/live",
            f"rtsp://user:{secret}@127.0.0.1/live\nwith control\x01",
            f"rtsp://user:{secret}pa/ss@word@127.0.0.1/live",
            f"http://user:{secret}@127.0.0.1/live",
        ]
        for url in cases:
            path = self.tmp_path / "env"
            path.write_text(f"CAMERA=cam-1={url}\n", encoding="utf-8")
            with self.subTest(url=url):
                with self.assertRaises(mamoru.ConfigError) as ctx:
                    self.load_with_clean_env(path)
                self.assertNotIn(secret, str(ctx.exception))

    def test_duplicate_camera_names_are_rejected_without_leaking_credentials(self):
        secret = "TopSecret"
        path = self.tmp_path / "env"
        path.write_text(
            f"CAMERA=cam-1=rtsp://alice:{secret}@127.0.0.1/live\n"
            f"CAMERA=cam-1=rtsp://bob:{secret}@127.0.0.1/other\n",
            encoding="utf-8",
        )
        with self.assertRaises(mamoru.ConfigError) as ctx:
            self.load_with_clean_env(path)
        self.assertIn("duplicate camera name", str(ctx.exception))
        self.assertNotIn(secret, str(ctx.exception))

    def test_backup_destination_edge_cases(self):
        path = self.tmp_path / "env"
        path.write_text(
            "CAMERA=cam-1=rtsp://127.0.0.1/live\n"
            "BACKUP_DESTINATION=backup@host:/srv/mamoru/\n",
            encoding="utf-8",
        )
        self.assertEqual(
            self.load_with_clean_env(path).backup_destination,
            "backup@host:/srv/mamoru/",
        )
        # An empty env var clears a configured destination.
        with mock.patch.dict(os.environ, {"BACKUP_DESTINATION": ""}):
            self.assertIsNone(mamoru.load_config(path).backup_destination)

        for bad in ("dest\x00/", "dest\x7f/", "-e ssh/"):
            path.write_text(
                "CAMERA=cam-1=rtsp://127.0.0.1/live\n"
                f"BACKUP_DESTINATION='{bad}'\n",
                encoding="utf-8",
            )
            with self.subTest(bad=bad):
                with self.assertRaises(mamoru.ConfigError):
                    self.load_with_clean_env(path)

    def test_main_returns_config_error_code_for_invalid_encoding(self):
        path = self.tmp_path / "env"
        path.write_bytes(b"CAMERA=cam-1=rtsp://127.0.0.1/live\nBAD=\xff\n")
        with mock.patch.object(sys, "argv", ["mamoru", "-c", str(path)]):
            self.assertEqual(mamoru.main(), 2)


class EncoderEdgeCaseTests(unittest.TestCase):
    def test_encoder_candidates_for_all_platforms_and_modes(self):
        expected = {
            "darwin": ["hevc_videotoolbox", "libx265", "libx264"],
            "win32": ["hevc_nvenc", "hevc_qsv", "hevc_amf", "libx265", "libx264"],
            "linux": [
                "hevc_nvenc", "hevc_qsv", "hevc_vaapi", "hevc_v4l2m2m",
                "libx265", "libx264",
            ],
            "freebsd": ["libx265", "libx264"],
        }
        for platform, chain in expected.items():
            with self.subTest(platform=platform):
                with mock.patch.object(mamoru.sys, "platform", platform):
                    self.assertEqual(mamoru.encoder_candidates("auto"), chain)
        self.assertEqual(mamoru.encoder_candidates("copy"), ["copy"])
        self.assertEqual(mamoru.encoder_candidates("libx264"), ["libx264", "libx265"])
        self.assertEqual(
            mamoru.encoder_candidates("libx265"), ["libx265", "libx264"]
        )
        with mock.patch.object(mamoru.sys, "platform", "freebsd"):
            self.assertEqual(mamoru.encoder_candidates(""), expected["freebsd"])

    def test_encoder_args_for_every_branch(self):
        branches = {
            "hevc_videotoolbox": (["-c:v", "hevc_videotoolbox", "-q:v"], "-tag:v"),
            "hevc_nvenc": (["-c:v", "hevc_nvenc", "-preset", "p4"], "-tag:v"),
            "hevc_qsv": (["-c:v", "hevc_qsv", "-preset", "medium"], "-tag:v"),
            "hevc_vaapi": (["-c:v", "hevc_vaapi", "-rc_mode", "CQP"], "-tag:v"),
            "hevc_amf": (["-c:v", "hevc_amf", "-quality", "balanced"], "-tag:v"),
            "hevc_v4l2m2m": (["-c:v", "hevc_v4l2m2m", "-q:v"], "-tag:v"),
            "libx265": (["-c:v", "libx265", "-preset", "veryfast"], "-tag:v"),
            "libx264": (["-c:v", "libx264", "-preset", "veryfast"], None),
            "custom_encoder": (["-c:v", "custom_encoder", "-q:v"], None),
        }
        for encoder, (prefix, tag_option) in branches.items():
            for quality in (1, 55, 100):
                with self.subTest(encoder=encoder, quality=quality):
                    pre, args = mamoru.build_encoder_args(encoder, quality)
                    start = args.index("-c:v")
                    self.assertEqual(args[start : start + len(prefix)], prefix)
                    self.assertEqual(args[args.index("-g") + 1], str(mamoru.ENCODER_GOP))
                    self.assertEqual(args[args.index("-c:a") + 1], "aac")
                    self.assertEqual(args[args.index("-b:a") + 1], "48k")
                    self.assertEqual(args[args.index("-bsf:v") + 1], mamoru.TIMESTAMP_FIX_BSF)
                    self.assertEqual(args[args.index("-bsf:a") + 1], mamoru.TIMESTAMP_FIX_BSF)
                    self.assertEqual(args[-2:], ["-movflags", "+faststart"])
                    if tag_option:
                        self.assertEqual(args[args.index(tag_option) + 1], "hvc1")
                    else:
                        self.assertNotIn("-tag:v", args)
                    if encoder == "hevc_qsv":
                        self.assertEqual(pre, ["-init_hw_device", "qsv=qsv:0", "-filter_hw_device", "qsv"])
                    elif encoder == "hevc_vaapi":
                        self.assertEqual(
                            pre,
                            ["-init_hw_device", "vaapi=va:/dev/dri/renderD128", "-filter_hw_device", "va"],
                        )
                    else:
                        self.assertEqual(pre, [])

    def test_copy_encoder_uses_default_output_args(self):
        pre, args = mamoru.build_encoder_args("copy", 1)
        self.assertEqual(pre, [])
        self.assertEqual(
            args, mamoru._split_args("FFMPEG_OUTPUT_ARGS", mamoru.DEFAULT_FFMPEG_OUTPUT_ARGS)
        )

    def test_looks_like_encoder_failure(self):
        self.assertTrue(mamoru._looks_like_encoder_failure(["Unknown encoder 'hevc_nvenc'"], "hevc_nvenc"))
        self.assertTrue(mamoru._looks_like_encoder_failure(["Device creation failed"], "hevc_vaapi"))
        self.assertTrue(
            mamoru._looks_like_encoder_failure(
                ["[mycustom @ 0x1] Cannot open encoder"], "mycustom"
            )
        )
        self.assertFalse(mamoru._looks_like_encoder_failure(["rtsp connection failed: mycustom"], "mycustom"))
        self.assertFalse(
            mamoru._looks_like_encoder_failure(
                ["RTSP warning mentioning libx265 in a URL"], "libx265"
            )
        )
        self.assertFalse(mamoru._looks_like_encoder_failure(["Connection timed out"], "hevc_nvenc"))
        self.assertFalse(mamoru._looks_like_encoder_failure([], "hevc_nvenc"))

    def test_command_places_pre_input_args_before_i_and_honors_override(self):
        camera = mamoru.CameraConfig("cam", "rtsp://127.0.0.1/live")
        config = make_config(
            cameras=[camera],
            ffmpeg_input_args=["-rtsp_transport", "tcp"],
            video_encoder="hevc_qsv",
        )
        cmd = mamoru.build_ffmpeg_command(config, camera, Path("/tmp/out.mov"))
        self.assertLess(cmd.index("tcp"), cmd.index("-init_hw_device"))
        self.assertLess(cmd.index("-init_hw_device"), cmd.index("-i"))
        self.assertEqual(cmd[cmd.index("-c:v") + 1], "hevc_qsv")

        override = make_config(
            cameras=[camera],
            ffmpeg_output_args=["-c", "copy"],
            video_encoder="hevc_qsv",
        )
        cmd = mamoru.build_ffmpeg_command(override, camera, Path("/tmp/out.mov"))
        self.assertNotIn("-init_hw_device", cmd)
        self.assertEqual(cmd[-4:], ["-c", "copy", "-n", "/tmp/out.mov"])


class RedactorEdgeCaseTests(unittest.TestCase):
    def test_longer_configured_url_is_redacted_before_shorter_prefix(self):
        short = "rtsp://alice:Secret@10.0.0.5/live"
        long = short + "/main?token=abc"
        redactor = mamoru.Redactor([short, long, "", None])
        text = f"failed {long}; tried {short} and rtsps://bob:Other@[::1]:554/s"
        result = redactor.redact(text)
        self.assertNotIn("Secret", result)
        self.assertNotIn("Other", result)
        self.assertNotIn("abc", result)
        self.assertEqual(result.count("<rtsp-url>"), 3)

    def test_url_followed_by_punctuation_and_regex_metacharacters(self):
        redactor = mamoru.Redactor(["rtsp://u:p@host:554/a.b(x)[y]"])
        result = redactor.redact("Error: rtsp://u:p@host:554/a.b(x)[y]. Retry...")
        self.assertEqual(result, "Error: <rtsp-url>. Retry...")


class QuotaEdgeCaseTests(unittest.TestCase):
    def test_symlinks_and_non_video_files_are_counted_but_never_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "outside.dat"
            target.write_bytes(b"x" * 600_000)
            link = root / "link.mov"
            link.symlink_to(target)
            broken = root / "broken.mov"
            broken.symlink_to(root / "does-not-exist")
            other = root / "notes.txt"
            other.write_bytes(b"y" * 600_000)

            quota = mamoru.RecordingQuota(root, 1)
            with self.assertLogs(mamoru.LOG, level="WARNING"):
                self.assertTrue(quota.check())
            self.assertTrue(quota.is_over_limit())
            self.assertTrue(target.exists())
            self.assertTrue(link.is_symlink())
            self.assertTrue(broken.is_symlink())
            self.assertTrue(other.exists())

    def test_active_file_is_preserved_while_older_completed_files_are_pruned(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            active = root / "newest.mov"
            active.write_bytes(b"a" * 700_000)
            old = root / "oldest.mov"
            old.write_bytes(b"b" * 700_000)
            os.utime(old, ns=(1_000_000_000, 1_000_000_000))
            os.utime(active, ns=(2_000_000_000, 2_000_000_000))
            quota = mamoru.RecordingQuota(root, 1)
            quota.register_active(active)

            with self.assertLogs(mamoru.LOG, level="WARNING"):
                self.assertFalse(quota.check())
            self.assertFalse(old.exists())
            self.assertTrue(active.exists())
            self.assertFalse(quota.is_over_limit())

    def test_missing_directory_pauses_and_recovers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "missing"
            quota = mamoru.RecordingQuota(root, 1)
            with self.assertLogs(mamoru.LOG, level="ERROR"):
                self.assertTrue(quota.check())
            self.assertTrue(quota.is_over_limit())

            root.mkdir()
            self.assertFalse(quota.check())
            self.assertFalse(quota.is_over_limit())

    def test_zero_limit_clears_paused_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            big = root / "big.mov"
            big.write_bytes(b"a" * (2 * mamoru.MIB))
            quota = mamoru.RecordingQuota(root, 1)
            quota.register_active(big)
            with self.assertLogs(mamoru.LOG, level="WARNING"):
                self.assertTrue(quota.check())
            self.assertTrue(quota.is_over_limit())

            quota.max_size_mb = 0
            quota.max_size_bytes = 0
            self.assertFalse(quota.check())
            self.assertFalse(quota.is_over_limit())
            self.assertTrue(big.exists())

    def test_run_exits_promptly_on_stop_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            quota = mamoru.RecordingQuota(Path(tmp), 0)
            stop_event = threading.Event()
            thread = threading.Thread(target=quota.run, args=(stop_event,))
            thread.start()
            try:
                stop_event.set()
                thread.join(timeout=3)
                self.assertFalse(thread.is_alive())
            finally:
                stop_event.set()
                if thread.is_alive():
                    thread.join(timeout=3)


class BackupEdgeCaseTests(unittest.TestCase):
    def test_no_op_without_destination_or_recordings_dir(self):
        config = make_config()
        with mock.patch.object(mamoru.subprocess, "run") as run:
            self.assertTrue(mamoru.backup_recordings(config, mamoru.LOG))
        run.assert_not_called()

        config = make_config(
            recordings_dir=Path("/nonexistent-mamoru-dir"),
            backup_destination="backup@host:/srv/",
        )
        with mock.patch.object(mamoru.subprocess, "run") as run:
            self.assertTrue(mamoru.backup_recordings(config, mamoru.LOG))
        run.assert_not_called()

    def test_rsync_failure_and_oserror_are_logged_without_raising(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = make_config(
                recordings_dir=Path(tmp),
                backup_destination="backup@host:/srv/",
            )
            completed = subprocess.CompletedProcess([], 23, "", "rsync: connection reset")
            with self.assertLogs(mamoru.LOG, level="WARNING") as logs:
                with mock.patch.object(mamoru.subprocess, "run", return_value=completed):
                    self.assertFalse(mamoru.backup_recordings(config, mamoru.LOG))
            self.assertTrue(any("connection reset" in line for line in logs.output))

            with self.assertLogs(mamoru.LOG, level="ERROR"):
                with mock.patch.object(mamoru.subprocess, "run", side_effect=OSError("no rsync")):
                    self.assertFalse(mamoru.backup_recordings(config, mamoru.LOG))

    def test_manager_close_without_start_and_request_after_close(self):
        config = make_config(backup_destination="backup@host:/srv/")
        manager = mamoru.BackupManager(config)
        manager.close()
        manager.request()  # Must be a no-op after closing.
        self.assertFalse(manager._thread.is_alive())

        with mock.patch.object(mamoru, "backup_recordings", return_value=True) as backup:
            manager.start()
            manager.close()
        backup.assert_not_called()

    def test_worker_survives_unexpected_backup_exception(self):
        config = make_config(backup_destination="backup@host:/srv/")
        manager = mamoru.BackupManager(config)
        calls = []
        entered = threading.Event()
        done = threading.Event()

        def flaky(_config, _logger):
            calls.append(1)
            if len(calls) == 1:
                entered.set()
                raise RuntimeError("boom")
            done.set()
            return True

        with mock.patch.object(mamoru, "backup_recordings", side_effect=flaky):
            with self.assertLogs(mamoru.LOG, level="ERROR") as logs:
                manager.start()
                manager.request()
                self.assertTrue(entered.wait(2))
                manager.request()
                self.assertTrue(done.wait(2))
                manager.close()
        self.assertEqual(len(calls), 2)
        self.assertTrue(
            any("unexpected error while running rsync backup" in line for line in logs.output)
        )

    def test_close_bounds_wait_for_hung_backup(self):
        config = make_config(backup_destination="backup@host:/srv/")
        manager = mamoru.BackupManager(config)
        started = threading.Event()
        release = threading.Event()

        def blocked(_config, _logger):
            started.set()
            release.wait(2)
            return True

        with mock.patch.object(mamoru, "BACKUP_CLOSE_TIMEOUT", 0.05):
            with mock.patch.object(mamoru, "backup_recordings", side_effect=blocked):
                manager.start()
                manager.request()
                self.assertTrue(started.wait(2))
                try:
                    with self.assertLogs(mamoru.LOG, level="ERROR") as logs:
                        manager.close()
                    self.assertTrue(
                        any("still running after" in line for line in logs.output)
                    )
                finally:
                    release.set()
                    manager._thread.join(timeout=2)
        self.assertFalse(manager._thread.is_alive())


class ProcessControlEdgeCaseTests(unittest.TestCase):
    def test_stop_ffmpeg_noop_when_already_exited(self):
        proc = mock.Mock()
        proc.poll.return_value = 0
        mamoru.stop_ffmpeg(proc, mamoru.LOG)
        proc.send_signal.assert_not_called()
        proc.wait.assert_not_called()

    def test_stop_ffmpeg_graceful_sigint(self):
        proc = mock.Mock()
        proc.poll.return_value = None
        proc.wait.return_value = 0
        mamoru.stop_ffmpeg(proc, mamoru.LOG)
        proc.send_signal.assert_called_once_with(signal.SIGINT)
        proc.wait.assert_called_once_with(timeout=mamoru.REQUIRED_STOP_TIMEOUT)
        proc.terminate.assert_not_called()
        proc.kill.assert_not_called()

    def test_stop_ffmpeg_escalates_sigint_sigterm_sigkill(self):
        proc = mock.Mock()
        proc.poll.return_value = None
        proc.wait.side_effect = [
            subprocess.TimeoutExpired("ffmpeg", 15),
            subprocess.TimeoutExpired("ffmpeg", 5),
            0,
        ]
        with self.assertLogs(mamoru.LOG, level="WARNING"):
            mamoru.stop_ffmpeg(proc, mamoru.LOG)
        proc.send_signal.assert_called_once_with(signal.SIGINT)
        proc.terminate.assert_called_once_with()
        proc.kill.assert_called_once_with()
        self.assertEqual(proc.wait.call_count, 3)

    def test_stop_ffmpeg_handles_process_disappearing(self):
        proc = mock.Mock()
        proc.poll.return_value = None
        proc.send_signal.side_effect = ProcessLookupError
        mamoru.stop_ffmpeg(proc, mamoru.LOG)
        proc.wait.assert_not_called()

    def test_remove_empty_file_handles_empty_nonempty_missing_and_oserror(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            empty = root / "empty.mov"
            empty.write_bytes(b"")
            full = root / "full.mov"
            full.write_bytes(b"data")
            missing = root / "missing.mov"

            with self.assertLogs(mamoru.LOG, level="INFO") as logs:
                mamoru._remove_empty_file(empty, mamoru.LOG)
            self.assertFalse(empty.exists())
            self.assertTrue(any("removed empty recording" in line for line in logs.output))

            mamoru._remove_empty_file(full, mamoru.LOG)
            mamoru._remove_empty_file(missing, mamoru.LOG)
            self.assertTrue(full.exists())

            with mock.patch.object(Path, "exists", side_effect=OSError("denied")):
                with self.assertLogs(mamoru.LOG, level="WARNING"):
                    mamoru._remove_empty_file(full, mamoru.LOG)

    def test_pump_stderr_caps_captured_lines_and_handles_io_errors(self):
        redactor = mamoru.Redactor([])
        logger = mamoru.logging.getLogger("test.pump-stderr")
        stream = io.StringIO("".join(f"warning {i}\n" for i in range(150)))
        captured = []
        mamoru._pump_stderr(stream, redactor, logger, captured)
        self.assertEqual(len(captured), 100)
        self.assertEqual(captured[0], "warning 50")
        self.assertEqual(captured[-1], "warning 149")

        class BrokenStream:
            def readline(self):
                raise OSError("broken pipe")

            def close(self):
                raise OSError("close failed")

        mamoru._pump_stderr(BrokenStream(), redactor, logger, [])


class FakeProc:
    def __init__(self, returncode=0, stderr_text=""):
        self.returncode = returncode
        self.stderr = io.StringIO(stderr_text)
        self.signals = []

    def poll(self):
        return self.returncode

    def send_signal(self, sig):
        self.signals.append(sig)

    def wait(self, timeout=None):
        return self.returncode

    def terminate(self):
        pass

    def kill(self):
        pass


class CameraWorkerEdgeCaseTests(unittest.TestCase):
    def run_worker_with_popen_side_effect(self, side_effect, config=None, quota=None):
        with tempfile.TemporaryDirectory() as tmp:
            camera = mamoru.CameraConfig("cam-test", "rtsp://alice:Secret@127.0.0.1/live")
            config = config or make_config(
                cameras=[camera],
                recordings_dir=Path(tmp),
                video_encoder="auto",
                ffmpeg_output_args=[],
            )
            quota = quota or mamoru.RecordingQuota(Path(tmp), 0)
            stop_event = threading.Event()
            commands = []

            def popen(cmd, **_kwargs):
                commands.append(cmd)
                if len(commands) > 20:
                    stop_event.set()
                    return FakeProc(returncode=0)
                return side_effect(len(commands), cmd, stop_event)

            with mock.patch.object(mamoru.subprocess, "Popen", side_effect=popen):
                mamoru.camera_worker(
                    camera, config, stop_event, quota, mamoru.Redactor([camera.url])
                )
            return commands

    def test_encoder_failure_walks_fallback_chain(self):
        failures = {
            "hevc_videotoolbox": "Unknown encoder 'hevc_videotoolbox'\n",
            "libx265": "Error initializing output stream: libx265\n",
        }

        def side_effect(call_no, cmd, stop_event):
            encoder = cmd[cmd.index("-c:v") + 1]
            if encoder in failures:
                return FakeProc(returncode=1, stderr_text=failures[encoder])
            stop_event.set()
            return FakeProc(returncode=0)

        commands = self.run_worker_with_popen_side_effect(side_effect)
        encoders = [cmd[cmd.index("-c:v") + 1] for cmd in commands]
        self.assertEqual(encoders, ["hevc_videotoolbox", "libx265", "libx264"])

    def test_network_failure_does_not_advance_encoder_fallback(self):
        def side_effect(call_no, cmd, stop_event):
            if call_no >= 2:
                stop_event.set()
            return FakeProc(returncode=1, stderr_text="Connection timed out\n")

        commands = self.run_worker_with_popen_side_effect(side_effect)
        self.assertEqual(len(commands), 2)
        encoders = [cmd[cmd.index("-c:v") + 1] for cmd in commands]
        self.assertEqual(encoders, ["hevc_videotoolbox", "hevc_videotoolbox"])

    def test_custom_output_args_have_no_encoder_fallback(self):
        def side_effect(call_no, cmd, stop_event):
            if call_no >= 2:
                stop_event.set()
            return FakeProc(returncode=1, stderr_text="Unknown encoder 'libx265'\n")

        with tempfile.TemporaryDirectory() as tmp:
            config = make_config(
                recordings_dir=Path(tmp),
                ffmpeg_output_args=["-c", "copy", "-bsf:v", mamoru.TIMESTAMP_FIX_BSF],
            )
            commands = self.run_worker_with_popen_side_effect(side_effect, config=config)
        self.assertEqual(len(commands), 2)
        self.assertNotIn("-c:v", commands[0])
        self.assertEqual(commands[0][-4:], commands[1][-4:])

    def test_popen_oserror_unregisters_active_path_and_retries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            camera = mamoru.CameraConfig("cam-test", "rtsp://127.0.0.1/live")
            config = make_config(cameras=[camera], recordings_dir=root)
            quota = mamoru.RecordingQuota(root, 0)
            stop_event = threading.Event()
            calls = []

            def popen(_cmd, **_kwargs):
                calls.append(1)
                if len(calls) >= 2:
                    stop_event.set()
                raise OSError("resource temporarily unavailable")

            with mock.patch.object(mamoru.subprocess, "Popen", side_effect=popen):
                with self.assertLogs(mamoru.LOG, level="ERROR"):
                    mamoru.camera_worker(
                        camera, config, stop_event, quota, mamoru.Redactor([camera.url])
                    )
            self.assertEqual(len(calls), 2)
            self.assertEqual(quota._active_paths, set())

    def test_removed_camera_directory_is_recreated_before_next_segment(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            camera = mamoru.CameraConfig("cam-test", "rtsp://127.0.0.1/live")
            config = make_config(cameras=[camera], recordings_dir=root)
            quota = mamoru.RecordingQuota(root, 0)
            stop_event = threading.Event()
            out_dir = root / "cam-test"
            seen = []

            def popen(cmd, **_kwargs):
                seen.append((cmd, out_dir.is_dir()))
                if len(seen) == 1:
                    shutil.rmtree(out_dir)
                    return FakeProc(returncode=1, stderr_text="Connection timed out\n")
                stop_event.set()
                return FakeProc(returncode=0)

            with mock.patch.object(mamoru.subprocess, "Popen", side_effect=popen):
                mamoru.camera_worker(
                    camera, config, stop_event, quota, mamoru.Redactor([camera.url])
                )
            self.assertEqual([exists for _, exists in seen], [True, True])
            self.assertTrue(seen[0][0][-1].startswith(str(out_dir)))
            self.assertTrue(seen[1][0][-1].startswith(str(out_dir)))

    def test_next_output_path_multiple_collisions(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            now = datetime(2026, 12, 25, 1, 2, 3)
            for suffix in ("", "_1", "_2"):
                (out / f"cam_20261225_010203{suffix}.mov").write_bytes(b"x")
            self.assertEqual(
                mamoru.next_output_path(out, "cam", now).name,
                "cam_20261225_010203_3.mov",
            )

    def test_run_recorder_preflight_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = make_config(
                recordings_dir=Path(tmp) / "recordings",
                ffmpeg_bin="definitely-not-a-real-ffmpeg-binary",
            )
            with self.assertLogs(mamoru.LOG, level="ERROR"):
                self.assertEqual(mamoru.run_recorder(config), 1)

            real_ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
            with mock.patch.object(mamoru.shutil, "which", return_value=real_ffmpeg):
                config = make_config(
                    recordings_dir=Path(tmp) / "recordings",
                    backup_destination="backup@host:/srv/",
                )
                with mock.patch.object(mamoru.shutil, "which", side_effect=lambda name: None if name == mamoru.DEFAULT_RSYNC_BIN else real_ffmpeg):
                    with self.assertLogs(mamoru.LOG, level="ERROR"):
                        self.assertEqual(mamoru.run_recorder(config), 1)

            blocked = Path(tmp) / "not-a-dir"
            blocked.write_text("file")
            config = make_config(recordings_dir=blocked / "recordings")
            with self.assertLogs(mamoru.LOG, level="ERROR"):
                self.assertEqual(mamoru.run_recorder(config), 1)


if __name__ == "__main__":
    unittest.main()
