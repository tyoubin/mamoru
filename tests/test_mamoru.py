import json
import os
import shutil
import signal
import stat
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

FAKE_FFMPEG = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import json
    import os
    import signal
    import sys
    import time
    from pathlib import Path

    args = sys.argv[1:]
    output = Path(args[-1])
    state_path = Path(os.environ["FAKE_STATE"])
    log_path = Path(os.environ["FAKE_LOG"])
    mode = os.environ.get("FAKE_MODE", "wait")

    count = int(state_path.read_text()) if state_path.exists() else 0
    state_path.write_text(str(count + 1))
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(args, ensure_ascii=False) + "\\n")

    url = args[args.index("-i") + 1] if "-i" in args else ""

    if mode == "fail_once" and count == 0:
        print("Error opening input file " + url + ".", file=sys.stderr, flush=True)
        sys.exit(1)

    output.write_bytes(b"partial")

    if mode == "complete":
        # SIGINT finalizes the segment just like real FFmpeg does.
        interrupted = [False]

        def on_sigint(signum, frame):
            interrupted[0] = True

        signal.signal(signal.SIGINT, on_sigint)
        deadline = time.monotonic() + float(os.environ.get("FAKE_COMPLETE_SECONDS", "0.05"))
        while not interrupted[0] and time.monotonic() < deadline:
            time.sleep(0.01)
        with output.open("ab") as fh:
            fh.write(b"|finalized")
        sys.exit(0)

    running = True

    def on_sigint(signum, frame):
        global running
        running = False

    signal.signal(signal.SIGINT, on_sigint)
    while running:
        time.sleep(0.02)

    with output.open("ab") as fh:
        fh.write(b"|finalized")
    sys.exit(0)
    """
)


class TempCwdMixin:
    def setUp(self):
        self._old_cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        os.chdir(self.tmp_path)

    def tearDown(self):
        os.chdir(self._old_cwd)
        self._tmp.cleanup()


class ConfigTests(TempCwdMixin, unittest.TestCase):
    def write_env(self, content: str, name: str = "env") -> Path:
        path = self.tmp_path / name
        path.write_text(textwrap.dedent(content).strip() + "\n", encoding="utf-8")
        return path

    def test_load_full_config_with_multiple_cameras(self):
        path = self.write_env(
            """
            # comment
            export SEGMENT_SECONDS=30
            CAMERA=cam-1=rtsp://user:p%40ss@192.168.1.10:554/stream?channel=1&subtype=0
            CAMERA="cam-2=rtsp://192.168.1.11/live"
            RECORDINGS_DIR=./recordings
            RECONNECT_SECONDS=1.5
            RECORDINGS_MAX_SIZE_MB=128
            FFMPEG_BIN=/opt/bin/ffmpeg
            FFMPEG_INPUT_ARGS="-rtsp_transport tcp -timeout 10000000"
            FFMPEG_OUTPUT_ARGS="-c copy -map '0:v?' -map 0:a?"
            """
        )
        with mock.patch.dict(os.environ, {}, clear=False):
            for key in mamoru.SCALAR_KEYS:
                os.environ.pop(key, None)
            cfg = mamoru.load_config(path)

        self.assertEqual([c.name for c in cfg.cameras], ["cam-1", "cam-2"])
        self.assertEqual(
            cfg.cameras[0].url,
            "rtsp://user:p%40ss@192.168.1.10:554/stream?channel=1&subtype=0",
        )
        self.assertEqual(cfg.recordings_dir, (self.tmp_path / "recordings").resolve())
        self.assertEqual(cfg.segment_seconds, 30)
        self.assertEqual(cfg.reconnect_seconds, 1.5)
        self.assertEqual(cfg.recordings_max_size_mb, 128)
        self.assertEqual(cfg.ffmpeg_bin, "/opt/bin/ffmpeg")
        self.assertEqual(cfg.ffmpeg_input_args, ["-rtsp_transport", "tcp", "-timeout", "10000000"])
        self.assertEqual(cfg.ffmpeg_output_args, ["-c", "copy", "-map", "0:v?", "-map", "0:a?"])

    def test_credentials_with_special_characters_and_env_quoting(self):
        path = self.write_env(
            r'''
            # Raw '@' and '*' in passwords work without quoting
            CAMERA=cam-raw=rtsp://user:pa@ss*word@192.168.1.20:554/live/main
            # Quoted values may contain spaces, quotes and other shell metacharacters
            CAMERA="cam-quoted=rtsp://user:p@ss *wo!rd@192.168.1.21:554/live?a=b"
            # Existing percent escapes must not be encoded twice
            CAMERA='cam-encoded=rtsp://user:p%40ss%2Aword@192.168.1.22:554/live'
            CAMERA=cam-colon=rtsp://user:pa:ss*word@192.168.1.23:554/live
            CAMERA=cam-percent=rtsp://user:p%zz%20word@192.168.1.24:554/live
            RECORDINGS_DIR="./my recordings"
            FFMPEG_INPUT_ARGS='-rtsp_transport tcp -timeout 10000000' # trailing comment
            '''
        )
        with mock.patch.dict(os.environ, {}, clear=False):
            for key in mamoru.SCALAR_KEYS:
                os.environ.pop(key, None)
            cfg = mamoru.load_config(path)

        self.assertEqual(
            [(c.name, c.url) for c in cfg.cameras],
            [
                ("cam-raw", "rtsp://user:pa%40ss%2Aword@192.168.1.20:554/live/main"),
                ("cam-quoted", "rtsp://user:p%40ss%20%2Awo%21rd@192.168.1.21:554/live?a=b"),
                ("cam-encoded", "rtsp://user:p%40ss%2Aword@192.168.1.22:554/live"),
                ("cam-colon", "rtsp://user:pa%3Ass%2Aword@192.168.1.23:554/live"),
                ("cam-percent", "rtsp://user:p%25zz%20word@192.168.1.24:554/live"),
            ],
        )
        self.assertEqual(cfg.recordings_dir, (self.tmp_path / "my recordings").resolve())
        self.assertEqual(cfg.ffmpeg_input_args, ["-rtsp_transport", "tcp", "-timeout", "10000000"])

    def test_unquoted_env_values_are_literal_not_shell_expanded(self):
        path = self.write_env(
            "CAMERA=cam-1=rtsp://user:p*ss@$HOME@127.0.0.1:554/live\n"
            "FFMPEG_INPUT_ARGS=-rtsp_transport tcp\n"
        )
        with mock.patch.dict(os.environ, {}, clear=False):
            for key in mamoru.SCALAR_KEYS:
                os.environ.pop(key, None)
            cfg = mamoru.load_config(path)
        self.assertEqual(
            cfg.cameras[0].url,
            "rtsp://user:p%2Ass%40%24HOME@127.0.0.1:554/live",
        )

    def test_defaults_and_environment_override(self):
        path = self.write_env("CAMERA=cam-1=rtsp://127.0.0.1:554/live")
        with mock.patch.dict(os.environ, {"SEGMENT_SECONDS": "42"}, clear=False):
            for key in mamoru.SCALAR_KEYS - {"SEGMENT_SECONDS"}:
                os.environ.pop(key, None)
            cfg = mamoru.load_config(path)
        self.assertEqual(cfg.recordings_dir, (self.tmp_path / "recordings").resolve())
        self.assertEqual(cfg.segment_seconds, 42)
        self.assertEqual(cfg.reconnect_seconds, 3.0)
        self.assertEqual(cfg.recordings_max_size_mb, 500)
        self.assertEqual(cfg.ffmpeg_bin, "ffmpeg")
        self.assertEqual(cfg.ffmpeg_input_args, ["-rtsp_transport", "tcp", "-timeout", "10000000"])
        # No explicit FFMPEG_OUTPUT_ARGS: the VIDEO_ENCODER profile applies.
        self.assertEqual(cfg.ffmpeg_output_args, [])
        self.assertEqual(cfg.video_encoder, "auto")
        self.assertEqual(cfg.video_quality, 55)
        self.assertEqual(
            mamoru.TIMESTAMP_FIX_BSF,
            r"setts=pts=if(lt(PTS\,-1000000000000000)\,DTS\,PTS)",
        )

    def test_env_sample_matches_default_output_args(self):
        sample = REPO_ROOT / "env.sample"
        entries = dict(mamoru.parse_env_file(sample))
        self.assertEqual(
            int(entries["RECORDINGS_MAX_SIZE_MB"]),
            mamoru.DEFAULT_RECORDINGS_MAX_SIZE_MB,
        )
        # The sample relies on the built-in VIDEO_ENCODER profiles; the
        # verbatim FFMPEG_OUTPUT_ARGS override is present only as a comment.
        self.assertEqual(entries["VIDEO_ENCODER"], mamoru.DEFAULT_VIDEO_ENCODER)
        self.assertEqual(int(entries["VIDEO_QUALITY"]), mamoru.DEFAULT_VIDEO_QUALITY)
        self.assertNotIn("FFMPEG_OUTPUT_ARGS", entries)

    def test_default_config_prefers_env_then_dotenv(self):
        env_path = self.write_env("CAMERA=cam-env=rtsp://127.0.0.1/live\nRECORDINGS_DIR=./from-env", "env")
        self.write_env("CAMERA=cam-dot=rtsp://127.0.0.1/live\nRECORDINGS_DIR=./from-dot", ".env")
        with mock.patch.dict(os.environ, {}, clear=False):
            for key in mamoru.SCALAR_KEYS:
                os.environ.pop(key, None)
            cfg = mamoru.load_config(None)
        self.assertEqual(cfg.cameras[0].name, "cam-env")
        self.assertEqual(cfg.recordings_dir, (self.tmp_path / "from-env").resolve())
        self.assertTrue(env_path.exists())

        env_path.unlink()
        with mock.patch.dict(os.environ, {}, clear=False):
            for key in mamoru.SCALAR_KEYS:
                os.environ.pop(key, None)
            cfg = mamoru.load_config(None)
        self.assertEqual(cfg.cameras[0].name, "cam-dot")

    def test_legacy_disk_setting_is_rejected(self):
        path = self.write_env("CAMERA=cam-1=rtsp://127.0.0.1/live\nDISK_MIN_FREE_MB=64")
        with mock.patch.dict(os.environ, {}, clear=False):
            for key in mamoru.SCALAR_KEYS:
                os.environ.pop(key, None)
            with self.assertRaises(mamoru.ConfigError):
                mamoru.load_config(path)

    def test_errors_do_not_leak_url_or_credentials(self):
        cases = [
            ("CAMERA=cam-1=http://alice:TopSecret@127.0.0.1/live", "TopSecret"),
            ("CAMERA=cam-1=rtsp://127.0.0.1/live\nCAMERA=cam-1=rtsp://127.0.0.1/other", "TopSecret"),
            ("CAMERA='not-a-pair'", "TopSecret"),
        ]
        for content, secret in cases:
            path = self.write_env(content)
            with self.assertRaises(mamoru.ConfigError) as ctx:
                mamoru.load_config(path)
            self.assertNotIn(secret, str(ctx.exception))

        bad_url = "ftp://alice:TopSecret@127.0.0.1/live"
        bad_url_path = self.write_env(f"CAMERA=cam-1={bad_url}")
        with self.assertRaises(mamoru.ConfigError) as ctx:
            mamoru.load_config(bad_url_path)
        self.assertNotIn(bad_url, str(ctx.exception))
        self.assertNotIn("TopSecret", str(ctx.exception))

        # A raw '#' starts the URL fragment; users must percent-encode it as %23.
        raw_hash_path = self.write_env("CAMERA=cam-1=rtsp://alice:Top#Secret@127.0.0.1/live")
        with self.assertRaises(mamoru.ConfigError) as ctx:
            mamoru.load_config(raw_hash_path)
        self.assertNotIn("Secret", str(ctx.exception))

    def test_backup_destination_parsing_and_validation(self):
        valid = self.write_env(
            "CAMERA=cam-1=rtsp://127.0.0.1/live\n"
            "BACKUP_DESTINATION='backup@192.168.1.100:/srv/mamoru/'\n"
        )
        with mock.patch.dict(os.environ, {}, clear=False):
            for key in mamoru.SCALAR_KEYS:
                os.environ.pop(key, None)
            cfg = mamoru.load_config(valid)
        self.assertEqual(cfg.backup_destination, "backup@192.168.1.100:/srv/mamoru/")

        default_path = self.write_env(
            "CAMERA=cam-1=rtsp://127.0.0.1/live\n", "env-default"
        )
        with mock.patch.dict(os.environ, {}, clear=False):
            for key in mamoru.SCALAR_KEYS:
                os.environ.pop(key, None)
            cfg = mamoru.load_config(default_path)
        self.assertIsNone(cfg.backup_destination)

        for bad_destination in (
            "backup@192.168.1.100:/srv/mamoru",
            "/srv/mamoru",
            "-oProxyCommand=evil/",
        ):
            path = self.write_env(
                "CAMERA=cam-1=rtsp://127.0.0.1/live\n"
                f"BACKUP_DESTINATION={bad_destination}\n"
            )
            with self.subTest(destination=bad_destination):
                with mock.patch.dict(os.environ, {}, clear=False):
                    for key in mamoru.SCALAR_KEYS:
                        os.environ.pop(key, None)
                    with self.assertRaises(mamoru.ConfigError):
                        mamoru.load_config(path)

    def test_env_sample_documents_backup_destination_and_ssh_keys(self):
        sample = (REPO_ROOT / "env.sample").read_text(encoding="utf-8")
        self.assertIn("BACKUP_DESTINATION", sample)
        self.assertIn("ssh-keygen", sample)

    def test_invalid_settings_and_unknown_key(self):
        valid_camera = "CAMERA=cam-1=rtsp://127.0.0.1/live\n"
        bad_contents = [
            valid_camera + "SEGMENT_SECONDS=0",
            valid_camera + "SEGMENT_SECONDS=abc",
            valid_camera + "RECONNECT_SECONDS=-1",
            valid_camera + "RECORDINGS_MAX_SIZE_MB=-5",
            valid_camera + "UNKNOWN_KEY=1",
            valid_camera + "CAMERA=bad name=rtsp://127.0.0.1/live",
            valid_camera + "CAMERA=../escape=rtsp://127.0.0.1/live",
            valid_camera + "FFMPEG_INPUT_ARGS='unterminated",
            valid_camera + "VIDEO_QUALITY=0",
            valid_camera + "VIDEO_QUALITY=101",
            valid_camera + "VIDEO_ENCODER=bad name",
        ]
        for content in bad_contents:
            path = self.write_env(content)
            with self.subTest(content=content):
                with self.assertRaises(mamoru.ConfigError):
                    mamoru.load_config(path)

        with self.assertRaises(mamoru.ConfigError):
            mamoru.load_config(self.tmp_path / "missing-env")


class UtilityTests(unittest.TestCase):
    def test_redactor_removes_rtsp_urls_and_credentials(self):
        redactor = mamoru.Redactor(["rtsp://alice:TopSecret@10.0.0.5:554/live/main"])
        text = (
            "Error opening input file rtsp://alice:TopSecret@10.0.0.5:554/live/main. "
            "Tried rtsps://bob:OtherSecret@cam.local/stream?token=abc123: 401"
        )
        result = redactor.redact(text)
        self.assertNotIn("TopSecret", result)
        self.assertNotIn("OtherSecret", result)
        self.assertNotIn("token", result)
        self.assertEqual(result.count("<rtsp-url>"), 2)

    def test_next_output_path_contains_camera_and_time_and_avoids_collisions(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            now = datetime(2026, 12, 24, 8, 0, 0)
            first = mamoru.next_output_path(out, "camera-01", now)
            self.assertEqual(first.name, "camera-01_20261224_080000.mov")
            first.write_bytes(b"x")
            second = mamoru.next_output_path(out, "camera-01", now)
            self.assertEqual(second.name, "camera-01_20261224_080000_1.mov")

    def test_ffmpeg_command_uses_segment_copy_and_no_overwrite(self):
        config = mamoru.Config(
            cameras=[],
            recordings_dir=Path("/tmp/recordings"),
            segment_seconds=300,
            reconnect_seconds=3.0,
            recordings_max_size_mb=500,
            ffmpeg_bin="ffmpeg",
            ffmpeg_input_args=["-rtsp_transport", "tcp"],
            ffmpeg_output_args=["-c", "copy"],
        )
        camera = mamoru.CameraConfig("camera-01", "rtsp://127.0.0.1/live")
        cmd = mamoru.build_ffmpeg_command(config, camera, Path("/tmp/out.mov"))
        self.assertEqual(cmd[0], "ffmpeg")
        self.assertIn("-nostdin", cmd)
        self.assertEqual(cmd[cmd.index("-i") + 1], camera.url)
        self.assertEqual(cmd[cmd.index("-t") + 1], "300")
        self.assertEqual(cmd[-4:], ["-c", "copy", "-n", "/tmp/out.mov"])


    def test_backup_runs_rsync_with_recordings_dir_and_no_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            recordings_dir = Path(tmp) / "recordings"
            (recordings_dir / "cam-test").mkdir(parents=True)
            (recordings_dir / "cam-test" / "cam-test_20261224_080000.mov").write_bytes(
                b"segment"
            )
            config = mamoru.Config(
                cameras=[],
                recordings_dir=recordings_dir,
                segment_seconds=300,
                reconnect_seconds=3.0,
                recordings_max_size_mb=500,
                ffmpeg_bin="ffmpeg",
                ffmpeg_input_args=[],
                ffmpeg_output_args=[],
                backup_destination="backup@192.168.1.100:/srv/mamoru/",
            )
            logger = mamoru.logging.getLogger("test.backup")
            completed = subprocess.CompletedProcess([], 0, "", "")
            with mock.patch.object(mamoru.subprocess, "run", return_value=completed) as run:
                self.assertTrue(mamoru.backup_recordings(config, logger))
            command = run.call_args.args[0]
            self.assertEqual(
                command,
                ["rsync", "-a", str(recordings_dir), "backup@192.168.1.100:/srv/mamoru/"],
            )
            self.assertFalse(any("delete" in arg for arg in command))

    def test_backup_manager_coalesces_requests_while_rsync_is_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = mamoru.Config(
                cameras=[],
                recordings_dir=Path(tmp),
                segment_seconds=300,
                reconnect_seconds=3.0,
                recordings_max_size_mb=500,
                ffmpeg_bin="ffmpeg",
                ffmpeg_input_args=[],
                ffmpeg_output_args=[],
                backup_destination="backup@192.168.1.100:/srv/mamoru/",
            )
            manager = mamoru.BackupManager(config)
            started = threading.Event()
            release = threading.Event()
            calls = []

            def fake_backup(_config, _logger):
                calls.append(1)
                if len(calls) == 1:
                    started.set()
                    release.wait(timeout=5)
                return True

            with mock.patch.object(
                mamoru, "backup_recordings", side_effect=fake_backup
            ):
                manager.start()
                try:
                    manager.request()
                    self.assertTrue(started.wait(timeout=5))
                    manager.request()
                    manager.request()
                    manager.request()
                    self.assertEqual(len(calls), 1)
                    release.set()
                    manager.close()
                finally:
                    release.set()
                    manager.close()
            # All requests during the first run collapse into one follow-up.
            self.assertEqual(len(calls), 2)

    def test_encoders_use_constant_quality_instead_of_average_bitrate(self):
        pre, args = mamoru.build_encoder_args("hevc_videotoolbox", 55)
        self.assertEqual(pre, [])
        self.assertEqual(args[args.index("-q:v") + 1], "55")
        self.assertEqual(args[args.index("-tag:v") + 1], "hvc1")
        self.assertEqual(args[args.index("-c:a") + 1], "aac")
        self.assertEqual(args[args.index("-b:a") + 1], "48k")
        self.assertEqual(args[-2:], ["-movflags", "+faststart"])
        for option in ("-b:v", "-maxrate", "-bufsize"):
            self.assertNotIn(option, args)

        pre, args = mamoru.build_encoder_args("libx265", 55)
        self.assertEqual(pre, [])
        self.assertEqual(args[args.index("-crf") + 1], "27")
        self.assertNotIn("-b:v", args)
        self.assertNotIn("-maxrate", args)
        self.assertEqual(args[args.index("-tag:v") + 1], "hvc1")
        self.assertEqual(args[args.index("-bsf:v") + 1], mamoru.TIMESTAMP_FIX_BSF)
        self.assertEqual(args[args.index("-bsf:a") + 1], mamoru.TIMESTAMP_FIX_BSF)

        _, h264_args = mamoru.build_encoder_args("libx264", 55)
        self.assertNotIn("-tag:v", h264_args)
        self.assertEqual(h264_args[h264_args.index("-c:a") + 1], "aac")

        copy_args = mamoru._split_args("FFMPEG_OUTPUT_ARGS", mamoru.DEFAULT_FFMPEG_OUTPUT_ARGS)
        self.assertEqual(copy_args[copy_args.index("-c:a") + 1], "aac")

        self.assertEqual(mamoru._quality_to_crf(100), 0)
        self.assertEqual(mamoru._quality_to_crf(1), 51)

    def test_quality_setting_reaches_videotoolbox_command(self):
        config = mamoru.Config(
            cameras=[],
            recordings_dir=Path("/tmp/recordings"),
            segment_seconds=300,
            reconnect_seconds=3.0,
            recordings_max_size_mb=500,
            ffmpeg_bin="ffmpeg",
            ffmpeg_input_args=["-rtsp_transport", "tcp"],
            ffmpeg_output_args=[],
            video_encoder="hevc_videotoolbox",
            video_quality=60,
        )
        camera = mamoru.CameraConfig("camera-01", "rtsp://127.0.0.1/live")
        cmd = mamoru.build_ffmpeg_command(config, camera, Path("/tmp/out.mov"))
        self.assertEqual(cmd[cmd.index("-q:v") + 1], "60")
        self.assertNotIn("-b:v", cmd)
        self.assertEqual(cmd[cmd.index("-tag:v") + 1], "hvc1")
        self.assertEqual(cmd[cmd.index("-c:a") + 1], "aac")


class RecordingQuotaTests(unittest.TestCase):
    def test_deletes_oldest_recordings_until_directory_is_within_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            camera_dir = root / "camera"
            camera_dir.mkdir()
            oldest = camera_dir / "oldest.mov"
            newest = camera_dir / "newest.mov"
            oldest.write_bytes(b"a" * 700_000)
            newest.write_bytes(b"b" * 700_000)
            os.utime(oldest, ns=(1_000_000_000, 1_000_000_000))
            os.utime(newest, ns=(2_000_000_000, 2_000_000_000))
            logger = mamoru.logging.getLogger("test.recording-quota")
            quota = mamoru.RecordingQuota(root, 1, logger=logger)

            with self.assertLogs(logger, level="WARNING") as logs:
                self.assertFalse(quota.check())

            self.assertFalse(oldest.exists())
            self.assertTrue(newest.exists())
            self.assertTrue(any("oldest.mov" in line for line in logs.output))

    def test_active_recording_is_preserved_until_it_can_be_pruned(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            active = root / "active.mov"
            active.write_bytes(b"a" * (mamoru.MIB + 1))
            quota = mamoru.RecordingQuota(root, 1)
            quota.register_active(active)

            with self.assertLogs(mamoru.LOG, level="WARNING"):
                self.assertTrue(quota.check())
            self.assertTrue(quota.is_over_limit())
            self.assertTrue(active.exists())

            quota.unregister_active(active)
            with self.assertLogs(mamoru.LOG, level="WARNING"):
                self.assertFalse(quota.check())
            self.assertFalse(quota.is_over_limit())
            self.assertFalse(active.exists())

    def test_zero_limit_disables_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            recording = root / "recording.mov"
            recording.write_bytes(b"recording")
            quota = mamoru.RecordingQuota(root, 0)

            self.assertFalse(quota.check())
            self.assertTrue(recording.exists())


def _wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


class SupervisorIntegrationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.script = self.tmp_path / "fake-ffmpeg.py"
        self.script.write_text(FAKE_FFMPEG, encoding="utf-8")
        self.script.chmod(self.script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        self.state = self.tmp_path / "state.txt"
        self.fake_log = self.tmp_path / "fake-ffmpeg.jsonl"
        self.secret = "TopSecret123"
        self.env_file = self.tmp_path / "env"
        self.env_file.write_text(
            textwrap.dedent(
                f"""\
                CAMERA=cam-test=rtsp://alice:{self.secret}@127.0.0.1:554/live
                RECORDINGS_DIR=./recordings
                SEGMENT_SECONDS=300
                RECONNECT_SECONDS=0.1
                RECORDINGS_MAX_SIZE_MB=0
                """
            ),
            encoding="utf-8",
        )

    def tearDown(self):
        self._tmp.cleanup()

    def start_mamoru(self, extra_env=None):
        env = os.environ.copy()
        # Ambient mamoru settings must not change what these tests exercise.
        for key in mamoru.SCALAR_KEYS:
            env.pop(key, None)
        env.update(
            {
                "FFMPEG_BIN": str(self.script),
                "FAKE_STATE": str(self.state),
                "FAKE_LOG": str(self.fake_log),
            }
        )
        if extra_env:
            env.update(extra_env)
        proc = subprocess.Popen(
            [sys.executable, str(REPO_ROOT / "mamoru.py"), "-c", str(self.env_file)],
            cwd=self.tmp_path,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(self._kill_if_running, proc)
        return proc

    @staticmethod
    def _kill_if_running(proc):
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    def output_file(self):
        matches = list((self.tmp_path / "recordings" / "cam-test").glob("cam-test_*.mov"))
        return matches[0] if matches else None

    def test_sigterm_finalizes_current_segment_and_hides_credentials(self):
        proc = self.start_mamoru()
        self.assertTrue(_wait_until(lambda: self.output_file() and self.output_file().exists()))
        output = self.output_file()
        self.assertEqual(output.read_bytes(), b"partial")

        proc.send_signal(signal.SIGTERM)
        stdout, stderr = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0, msg=stderr)
        self.assertEqual(output.read_bytes(), b"partial|finalized")
        self.assertNotIn(self.secret, stderr)
        self.assertNotIn(self.secret, stdout)
        self.assertIn("received SIGTERM", stderr)
        self.assertIn("recording stopped", stderr)
        self.assertTrue(output.name.startswith("cam-test_"))
        self.assertTrue(output.name.endswith(".mov"))

    def test_backup_destination_runs_rsync_for_finalized_segment(self):
        fake_bin = self.tmp_path / "bin"
        fake_bin.mkdir()
        backup_dir = self.tmp_path / "backups"
        backup_dir.mkdir()
        rsync_log = self.tmp_path / "rsync.jsonl"
        rsync_script = fake_bin / "rsync"
        rsync_script.write_text(
            textwrap.dedent(
                """\
                #!/usr/bin/env python3
                import json
                import os
                import shutil
                import sys
                from pathlib import Path

                args = sys.argv[1:]
                with Path(os.environ["FAKE_RSYNC_LOG"]).open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(args) + "\\n")
                source = Path(args[-2])
                destination = Path(args[-1])
                shutil.copytree(
                    source,
                    destination / source.name,
                    dirs_exist_ok=True,
                )
                """
            ),
            encoding="utf-8",
        )
        rsync_script.chmod(
            rsync_script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
        )
        destination = f"{backup_dir}/"
        proc = self.start_mamoru(
            {
                "BACKUP_DESTINATION": destination,
                "FAKE_RSYNC_LOG": str(rsync_log),
                "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
            }
        )
        self.assertTrue(_wait_until(lambda: self.output_file() and self.output_file().exists()))
        output = self.output_file()

        proc.send_signal(signal.SIGTERM)
        _stdout, stderr = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0, msg=stderr)
        self.assertEqual(output.read_bytes(), b"partial|finalized")
        self.assertTrue(_wait_until(lambda: rsync_log.exists()))
        calls = [json.loads(line) for line in rsync_log.read_text().splitlines()]
        self.assertEqual(len(calls), 1)
        recordings_dir = self.tmp_path / "recordings"
        self.assertEqual(
            calls[0],
            ["-a", str(recordings_dir.resolve()), destination],
        )
        self.assertFalse(any("delete" in arg for arg in calls[0]))
        backup_file = backup_dir / "recordings" / "cam-test" / output.name
        self.assertTrue(backup_file.exists())
        self.assertEqual(backup_file.read_bytes(), b"partial|finalized")
        self.assertIn("recordings backed up", stderr)

    def test_slow_backup_does_not_block_recording_and_coalesces_runs(self):
        fake_bin = self.tmp_path / "bin"
        fake_bin.mkdir()
        backup_dir = self.tmp_path / "backups"
        backup_dir.mkdir()
        rsync_log = self.tmp_path / "rsync.jsonl"
        rsync_lock = self.tmp_path / "rsync.lock"
        rsync_concurrent = self.tmp_path / "rsync.concurrent"
        rsync_script = fake_bin / "rsync"
        rsync_script.write_text(
            textwrap.dedent(
                """\
                #!/usr/bin/env python3
                import json
                import os
                import shutil
                import sys
                import time
                from pathlib import Path

                args = sys.argv[1:]
                log_path = Path(os.environ["FAKE_RSYNC_LOG"])
                with log_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"event": "start", "args": args}) + "\\n")
                lock_path = Path(os.environ["FAKE_RSYNC_LOCK"])
                acquired = False
                try:
                    lock_path.mkdir()
                    acquired = True
                except FileExistsError:
                    Path(os.environ["FAKE_RSYNC_CONCURRENT"]).write_text("1")
                time.sleep(float(os.environ.get("FAKE_RSYNC_SECONDS", "0.8")))
                source = Path(args[-2])
                destination = Path(args[-1])
                shutil.copytree(source, destination / source.name, dirs_exist_ok=True)
                with log_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"event": "end", "args": args}) + "\\n")
                if acquired:
                    lock_path.rmdir()
                """
            ),
            encoding="utf-8",
        )
        rsync_script.chmod(
            rsync_script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
        )
        destination = f"{backup_dir}/"
        proc = self.start_mamoru(
            {
                "BACKUP_DESTINATION": destination,
                "FAKE_MODE": "complete",
                "FAKE_COMPLETE_SECONDS": "0.05",
                "FAKE_RSYNC_LOG": str(rsync_log),
                "FAKE_RSYNC_LOCK": str(rsync_lock),
                "FAKE_RSYNC_CONCURRENT": str(rsync_concurrent),
                "FAKE_RSYNC_SECONDS": "0.8",
                "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
            }
        )
        # Recording keeps producing segments while the first rsync is sleeping.
        self.assertTrue(
            _wait_until(
                lambda: self.state.exists() and int(self.state.read_text()) >= 3,
                timeout=5,
            )
        )
        proc.send_signal(signal.SIGTERM)
        _stdout, stderr = proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 0, msg=stderr)
        self.assertFalse(rsync_concurrent.exists(), "rsync calls overlapped")
        self.assertTrue(_wait_until(lambda: rsync_log.exists()))
        events = [json.loads(line) for line in rsync_log.read_text().splitlines()]
        starts = [event for event in events if event["event"] == "start"]
        ends = [event for event in events if event["event"] == "end"]
        self.assertGreaterEqual(len(starts), 2)
        self.assertEqual(len(starts), len(ends))
        active = 0
        max_active = 0
        for event in events:
            if event["event"] == "start":
                active += 1
                max_active = max(max_active, active)
            else:
                active -= 1
        self.assertEqual(max_active, 1)
        self.assertEqual(active, 0)
        backup_files = list(
            (backup_dir / "recordings" / "cam-test").glob("cam-test_*.mov")
        )
        self.assertTrue(backup_files)
        for backup_file in backup_files:
            self.assertTrue(backup_file.read_bytes().endswith(b"|finalized"))
        self.assertIn("waiting for pending rsync backups", stderr)

    def test_abnormal_exit_restarts_and_redacts_ffmpeg_stderr(self):
        proc = self.start_mamoru({"FAKE_MODE": "fail_once"})
        self.assertTrue(
            _wait_until(
                lambda: self.output_file() is not None and self.output_file().read_bytes() == b"partial"
            ),
            msg="fake ffmpeg was not restarted after its first failure",
        )
        self.assertEqual(int(self.state.read_text()), 2)

        proc.send_signal(signal.SIGTERM)
        _stdout, stderr = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0, msg=stderr)
        self.assertEqual(self.output_file().read_bytes(), b"partial|finalized")
        self.assertNotIn(self.secret, stderr)
        self.assertIn("<rtsp-url>", stderr)
        self.assertIn("exited unexpectedly", stderr)
        self.assertEqual(int(self.state.read_text()), 2)

        calls = [json.loads(line) for line in self.fake_log.read_text().splitlines()]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][calls[0].index("-i") + 1], f"rtsp://alice:{self.secret}@127.0.0.1:554/live")
        self.assertEqual(calls[-1][calls[-1].index("-bsf:v") + 1], mamoru.TIMESTAMP_FIX_BSF)
        self.assertEqual(calls[-1][calls[-1].index("-bsf:a") + 1], mamoru.TIMESTAMP_FIX_BSF)

    def test_old_recordings_are_pruned_before_ffmpeg_starts(self):
        out_dir = self.tmp_path / "recordings" / "cam-test"
        out_dir.mkdir(parents=True)
        oldest = out_dir / "cam-test_20261224_100000.mov"
        newest = out_dir / "cam-test_20261224_110000.mov"
        oldest.write_bytes(b"a" * 700_000)
        newest.write_bytes(b"b" * 700_000)
        os.utime(oldest, ns=(1_000_000_000, 1_000_000_000))
        os.utime(newest, ns=(2_000_000_000, 2_000_000_000))

        proc = self.start_mamoru({"RECORDINGS_MAX_SIZE_MB": "1"})
        self.assertTrue(_wait_until(lambda: self.fake_log.exists()))
        calls = [json.loads(line) for line in self.fake_log.read_text().splitlines()]
        active = Path(calls[0][-1])
        self.assertTrue(_wait_until(lambda: active.exists()))
        self.assertFalse(oldest.exists())
        self.assertTrue(newest.exists())

        proc.send_signal(signal.SIGTERM)
        _stdout, stderr = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0, msg=stderr)
        self.assertEqual(active.read_bytes(), b"partial|finalized")
        self.assertIn("removed oldest recording", stderr)

    def test_quota_during_recording_finalizes_pauses_and_resumes(self):
        class ToggleQuota:
            def __init__(self):
                self.over_limit = threading.Event()

            def check(self):
                return self.over_limit.is_set()

            def is_over_limit(self):
                return self.over_limit.is_set()

            def register_active(self, _path):
                pass

            def unregister_active(self, _path):
                pass

        out_dir = self.tmp_path / "recordings" / "cam-test"
        out_dir.mkdir(parents=True)
        quota = ToggleQuota()
        stop_event = threading.Event()
        camera = mamoru.CameraConfig("cam-test", f"rtsp://alice:{self.secret}@127.0.0.1:554/live")
        config = mamoru.Config(
            cameras=[camera],
            recordings_dir=self.tmp_path / "recordings",
            segment_seconds=300,
            reconnect_seconds=0.1,
            recordings_max_size_mb=0,
            ffmpeg_bin=str(self.script),
            ffmpeg_input_args=["-rtsp_transport", "tcp"],
            ffmpeg_output_args=["-c", "copy"],
        )
        redactor = mamoru.Redactor([camera.url])

        def files():
            return sorted(out_dir.glob("*.mov"))

        with mock.patch.dict(
            os.environ,
            {
                "FAKE_STATE": str(self.state),
                "FAKE_LOG": str(self.fake_log),
                "FAKE_MODE": "wait",
            },
        ):
            thread = threading.Thread(
                target=mamoru.camera_worker,
                args=(camera, config, stop_event, quota, redactor),
                name="camera-cam-test",
            )
            thread.start()
            try:
                self.assertTrue(_wait_until(lambda: len(files()) == 1 and files()[0].read_bytes() == b"partial"))
                first = files()[0]

                quota.over_limit.set()
                self.assertTrue(_wait_until(lambda: first.read_bytes() == b"partial|finalized"))
                time.sleep(0.4)
                self.assertEqual(len(files()), 1)
                self.assertTrue(thread.is_alive())

                quota.over_limit.clear()
                self.assertTrue(_wait_until(lambda: len(files()) == 2 and files()[1].exists()))
                self.assertEqual(int(self.state.read_text()), 2)

                stop_event.set()
                thread.join(timeout=5)
                self.assertFalse(thread.is_alive())
                self.assertEqual(files()[0].read_bytes(), b"partial|finalized")
                self.assertEqual(files()[1].read_bytes(), b"partial|finalized")
                self.assertEqual(len(files()), 2)
            finally:
                stop_event.set()
                if thread.is_alive():
                    thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
