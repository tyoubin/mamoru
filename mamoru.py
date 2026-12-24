#!/usr/bin/env python3
"""mamoru — a small, on-demand RTSP recorder built on FFmpeg."""

from __future__ import annotations

import argparse
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import urlsplit

LOG = logging.getLogger("mamoru")
MIB = 1024 * 1024

DEFAULT_SEGMENT_SECONDS = 300
DEFAULT_RECONNECT_SECONDS = 3.0
DEFAULT_DISK_MIN_FREE_MB = 500
DEFAULT_RECORDINGS_DIR = "./recordings"
DEFAULT_FFMPEG_BIN = "ffmpeg"
DEFAULT_FFMPEG_INPUT_ARGS = "-rtsp_transport tcp -timeout 10000000"
DEFAULT_FFMPEG_OUTPUT_ARGS = "-c copy -map 0:v? -map 0:a? -avoid_negative_ts make_zero"

REQUIRED_STOP_TIMEOUT = 15  # seconds to let FFmpeg finalize a segment
FORCED_STOP_TIMEOUT = 5  # seconds after SIGTERM before SIGKILL
DISK_CHECK_INTERVAL = 1.0


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class CameraConfig:
    name: str
    url: str


@dataclass(frozen=True)
class Config:
    cameras: list[CameraConfig]
    recordings_dir: Path
    segment_seconds: int
    reconnect_seconds: float
    disk_min_free_mb: int
    ffmpeg_bin: str
    ffmpeg_input_args: list[str]
    ffmpeg_output_args: list[str]


SCALAR_KEYS = {
    "RECORDINGS_DIR",
    "SEGMENT_SECONDS",
    "RECONNECT_SECONDS",
    "DISK_MIN_FREE_MB",
    "FFMPEG_BIN",
    "FFMPEG_INPUT_ARGS",
    "FFMPEG_OUTPUT_ARGS",
}
KNOWN_KEYS = SCALAR_KEYS | {"CAMERA"}
CAMERA_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
RTSP_URL_RE = re.compile(r"(?i)rtsps?://[^\s\"'<>]+")


def parse_env_file(path: Path) -> list[tuple[str, str]]:
    """Parse a small KEY=VALUE env file without executing it as shell."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise ConfigError(f"无法读取配置文件 {path}: {exc.strerror or exc}") from exc

    entries: list[tuple[str, str]] = []
    for lineno, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()

        if "=" not in line:
            raise ConfigError(f"{path}:{lineno}: 需要 KEY=VALUE 格式")
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()

        if not key or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", key):
            raise ConfigError(f"{path}:{lineno}: 无效的配置项名称")
        if key not in KNOWN_KEYS:
            raise ConfigError(f"{path}:{lineno}: 未知配置项 {key}")

        if value[:1] in ("'", '"'):
            quote = value[0]
            if len(value) < 2 or value[-1] != quote:
                raise ConfigError(f"{path}:{lineno}: {key} 的引号未闭合")
            value = value[1:-1]
            if quote == '"':
                value = value.replace('\\"', '"').replace("\\\\", "\\")
        entries.append((key, value))
    return entries


def _positive_int(name: str, raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} 必须是正整数") from exc
    if value <= 0:
        raise ConfigError(f"{name} 必须大于 0")
    return value


def _nonnegative_int(name: str, raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} 必须是非负整数") from exc
    if value < 0:
        raise ConfigError(f"{name} 不能小于 0")
    return value


def _positive_float(name: str, raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} 必须是数字") from exc
    if value <= 0:
        raise ConfigError(f"{name} 必须大于 0")
    return value


def _split_args(name: str, raw: str) -> list[str]:
    try:
        return shlex.split(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} 参数格式错误") from exc


def _parse_camera(name: str, raw: str) -> CameraConfig:
    if not CAMERA_NAME_RE.match(name):
        raise ConfigError(
            "摄像头名称无效（仅允许字母、数字、点、下划线和连字符，且不超过 64 字符）"
        )
    try:
        parsed = urlsplit(raw)
    except ValueError as exc:
        raise ConfigError(f"摄像头 {name} 的 RTSP URL 无效") from exc
    if parsed.scheme.lower() not in ("rtsp", "rtsps") or not parsed.hostname:
        raise ConfigError(f"摄像头 {name} 的 URL 必须是有效的 rtsp:// 或 rtsps:// 地址")
    return CameraConfig(name=name, url=raw)


def load_config(config_path: Optional[Path]) -> Config:
    values: dict[str, str] = {}
    camera_entries: list[tuple[str, str]] = []

    if config_path is not None:
        if not config_path.is_file():
            raise ConfigError(f"配置文件不存在: {config_path}")
        entries = parse_env_file(config_path)
        for key, value in entries:
            if key == "CAMERA":
                camera_entries.append((key, value))
            else:
                values[key] = value
    else:
        for candidate in (Path.cwd() / "env", Path.cwd() / ".env"):
            if candidate.is_file():
                for key, value in parse_env_file(candidate):
                    if key == "CAMERA":
                        camera_entries.append((key, value))
                    else:
                        values[key] = value
                break

    # Environment variables override scalar settings from the env file.
    for key in SCALAR_KEYS:
        if key in os.environ:
            values[key] = os.environ[key]

    cameras: list[CameraConfig] = []
    seen_names: set[str] = set()
    for _key, raw in camera_entries:
        if "=" not in raw:
            raise ConfigError("CAMERA 格式应为 CAMERA=名称=RTSP_URL")
        name, url = raw.split("=", 1)
        name = name.strip()
        url = url.strip()
        camera = _parse_camera(name, url)
        if camera.name in seen_names:
            raise ConfigError(f"摄像头名称重复: {camera.name}")
        seen_names.add(camera.name)
        cameras.append(camera)

    if not cameras:
        raise ConfigError(
            "未配置任何摄像头。请在 env 文件中添加 CAMERA=名称=rtsp://...（可参考 env.sample）"
        )

    recordings_raw = values.get("RECORDINGS_DIR", DEFAULT_RECORDINGS_DIR).strip()
    if not recordings_raw:
        raise ConfigError("RECORDINGS_DIR 不能为空")
    recordings_dir = Path(os.path.expanduser(recordings_raw))
    if not recordings_dir.is_absolute():
        recordings_dir = Path.cwd() / recordings_dir
    recordings_dir = recordings_dir.resolve()

    segment_seconds = _positive_int(
        "SEGMENT_SECONDS",
        values.get("SEGMENT_SECONDS", str(DEFAULT_SEGMENT_SECONDS)).strip(),
    )
    reconnect_seconds = _positive_float(
        "RECONNECT_SECONDS",
        values.get("RECONNECT_SECONDS", str(DEFAULT_RECONNECT_SECONDS)).strip(),
    )
    disk_min_free_mb = _nonnegative_int(
        "DISK_MIN_FREE_MB",
        values.get("DISK_MIN_FREE_MB", str(DEFAULT_DISK_MIN_FREE_MB)).strip(),
    )
    ffmpeg_bin = values.get("FFMPEG_BIN", DEFAULT_FFMPEG_BIN).strip()
    if not ffmpeg_bin:
        raise ConfigError("FFMPEG_BIN 不能为空")
    input_raw = values.get("FFMPEG_INPUT_ARGS", DEFAULT_FFMPEG_INPUT_ARGS)
    output_raw = values.get("FFMPEG_OUTPUT_ARGS", DEFAULT_FFMPEG_OUTPUT_ARGS)

    return Config(
        cameras=cameras,
        recordings_dir=recordings_dir,
        segment_seconds=segment_seconds,
        reconnect_seconds=reconnect_seconds,
        disk_min_free_mb=disk_min_free_mb,
        ffmpeg_bin=ffmpeg_bin,
        ffmpeg_input_args=_split_args("FFMPEG_INPUT_ARGS", input_raw),
        ffmpeg_output_args=_split_args("FFMPEG_OUTPUT_ARGS", output_raw),
    )


class Redactor:
    """Remove RTSP URLs and credentials from text before it is logged."""

    def __init__(self, urls: Iterable[str]):
        self._urls = sorted({url for url in urls if url}, key=len, reverse=True)

    def redact(self, text: str) -> str:
        for url in self._urls:
            if url in text:
                text = text.replace(url, "<rtsp-url>")
        return RTSP_URL_RE.sub("<rtsp-url>", text)


def build_ffmpeg_command(
    config: Config, camera: CameraConfig, output_path: Path
) -> list[str]:
    return [
        config.ffmpeg_bin,
        "-hide_banner",
        "-nostdin",
        "-nostats",
        "-loglevel",
        "warning",
        *config.ffmpeg_input_args,
        "-i",
        camera.url,
        "-t",
        str(config.segment_seconds),
        *config.ffmpeg_output_args,
        "-n",
        str(output_path),
    ]


def next_output_path(out_dir: Path, camera_name: str, now: Optional[datetime] = None) -> Path:
    timestamp = (now or datetime.now()).strftime("%Y%m%d_%H%M%S")
    base = f"{camera_name}_{timestamp}"
    candidate = out_dir / f"{base}.mkv"
    suffix = 1
    while candidate.exists():
        candidate = out_dir / f"{base}_{suffix}.mkv"
        suffix += 1
    return candidate


class DiskGuard:
    """Monitors free disk space and exposes a low-space flag for all workers."""

    def __init__(self, path: Path, min_free_mb: int, logger: logging.Logger = LOG):
        self.path = path
        self.min_free_mb = min_free_mb
        self.min_free_bytes = min_free_mb * MIB
        self.logger = logger
        self._low = threading.Event()
        self._lock = threading.Lock()

    def is_low(self) -> bool:
        return self._low.is_set()

    def check(self) -> bool:
        """Refresh disk state. Returns True when recording should be paused."""
        try:
            free = shutil.disk_usage(self.path).free
        except OSError as exc:
            with self._lock:
                if not self._low.is_set():
                    self.logger.error("无法检查磁盘剩余空间（%s），暂停录像", exc)
                    self._low.set()
            return True

        free_mib = free / MIB
        with self._lock:
            if free < self.min_free_bytes:
                if not self._low.is_set():
                    self.logger.warning(
                        "磁盘剩余空间不足: %.1f MiB，低于阈值 %d MiB，暂停录像",
                        free_mib,
                        self.min_free_mb,
                    )
                    self._low.set()
                return True
            if self._low.is_set():
                self.logger.info(
                    "磁盘空间已恢复: %.1f MiB，继续录像", free_mib
                )
                self._low.clear()
            return False

    def run(self, stop_event: threading.Event) -> None:
        while not stop_event.is_set():
            self.check()
            stop_event.wait(DISK_CHECK_INTERVAL)


def _pump_stderr(
    stream,
    redactor: Redactor,
    logger: logging.Logger,
) -> None:
    try:
        for raw_line in iter(stream.readline, ""):
            line = redactor.redact(raw_line.replace("\r", "").strip())
            if line:
                logger.warning("ffmpeg: %s", line)
    except (OSError, ValueError):
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _start_log_thread(
    proc: subprocess.Popen,
    camera_name: str,
    redactor: Redactor,
    logger: logging.Logger,
) -> threading.Thread:
    thread = threading.Thread(
        target=_pump_stderr,
        args=(proc.stderr, redactor, logger),
        name=f"ffmpeg-log-{camera_name}",
        daemon=True,
    )
    thread.start()
    return thread


def stop_ffmpeg(proc: subprocess.Popen, logger: logging.Logger) -> None:
    """Ask FFmpeg to finish and finalize its current output, escalating only if stuck."""
    if proc.poll() is not None:
        return

    try:
        proc.send_signal(signal.SIGINT)
    except ProcessLookupError:
        return

    try:
        proc.wait(timeout=REQUIRED_STOP_TIMEOUT)
        return
    except subprocess.TimeoutExpired:
        logger.warning(
            "ffmpeg 在 %d 秒内未退出，发送 SIGTERM", REQUIRED_STOP_TIMEOUT
        )

    try:
        proc.terminate()
        proc.wait(timeout=FORCED_STOP_TIMEOUT)
        return
    except ProcessLookupError:
        return
    except subprocess.TimeoutExpired:
        logger.warning("ffmpeg 在收到 SIGTERM 后仍未退出，终止进程")
    try:
        proc.kill()
    except ProcessLookupError:
        return
    proc.wait()


def _remove_empty_file(path: Path, logger: logging.Logger) -> None:
    try:
        if path.exists() and path.stat().st_size == 0:
            path.unlink()
            logger.info("已删除空的录像文件: %s", path.name)
    except OSError as exc:
        logger.warning("无法删除空录像文件 %s: %s", path.name, exc)


def camera_worker(
    camera: CameraConfig,
    config: Config,
    stop_event: threading.Event,
    disk_guard: DiskGuard,
    redactor: Redactor,
) -> None:
    out_dir = config.recordings_dir / camera.name
    log = logging.getLogger(f"mamoru.{camera.name}")

    while not stop_event.is_set():
        if disk_guard.is_low():
            stop_event.wait(0.2)
            continue

        output_path = next_output_path(out_dir, camera.name)
        command = build_ffmpeg_command(config, camera, output_path)
        try:
            proc = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                start_new_session=True,
            )
        except OSError as exc:
            log.error("启动 ffmpeg 失败: %s；%.1f 秒后重试", exc, config.reconnect_seconds)
            if stop_event.wait(config.reconnect_seconds):
                break
            continue

        log.info("开始分段: %s", output_path.name)
        stderr_thread = _start_log_thread(proc, camera.name, redactor, log)

        stop_reason: Optional[str] = None
        while proc.poll() is None:
            if stop_event.is_set():
                stop_reason = "shutdown"
                break
            if disk_guard.is_low():
                stop_reason = "disk"
                break
            time.sleep(0.1)

        if stop_reason is not None:
            if stop_reason == "shutdown":
                log.info("正在优雅停止当前分段: %s", output_path.name)
            else:
                log.info("磁盘空间不足，正在停止当前分段: %s", output_path.name)
            stop_ffmpeg(proc, log)
            stderr_thread.join(timeout=2.0)
            _remove_empty_file(output_path, log)
            if stop_reason == "shutdown":
                log.info("分段已关闭: %s", output_path.name)
                break
            log.info("当前分段已关闭，等待磁盘空间恢复")
            continue

        returncode = proc.returncode
        stderr_thread.join(timeout=2.0)
        _remove_empty_file(output_path, log)

        if returncode == 0:
            log.info("分段完成: %s", output_path.name)
            continue

        if stop_event.is_set():
            break

        log.warning(
            "ffmpeg 异常退出 (返回码 %s)，%.1f 秒后重连",
            returncode,
            config.reconnect_seconds,
        )
        if stop_event.wait(config.reconnect_seconds):
            break

    log.info("录像线程已退出")


def run_recorder(config: Config) -> int:
    try:
        config.recordings_dir.mkdir(parents=True, exist_ok=True)
        for camera in config.cameras:
            (config.recordings_dir / camera.name).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        LOG.error("无法创建录像目录 %s: %s", config.recordings_dir, exc)
        return 1

    if shutil.which(config.ffmpeg_bin) is None:
        LOG.error("找不到 ffmpeg 可执行文件: %s", config.ffmpeg_bin)
        return 1

    redactor = Redactor(camera.url for camera in config.cameras)
    disk_guard = DiskGuard(config.recordings_dir, config.disk_min_free_mb)
    stop_event = threading.Event()
    received_signal: list[str] = []

    def handle_signal(signum, _frame):
        if not stop_event.is_set():
            try:
                received_signal.append(signal.Signals(signum).name)
            except ValueError:
                received_signal.append(str(signum))
            stop_event.set()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    LOG.info(
        "开始录像: 摄像头=%s，输出目录=%s，分段=%d 秒，重连间隔=%.1f 秒，磁盘阈值=%d MiB",
        ", ".join(camera.name for camera in config.cameras),
        config.recordings_dir,
        config.segment_seconds,
        config.reconnect_seconds,
        config.disk_min_free_mb,
    )

    disk_guard.check()
    disk_thread = threading.Thread(
        target=disk_guard.run,
        args=(stop_event,),
        name="disk-guard",
    )
    disk_thread.start()

    camera_threads: list[threading.Thread] = []
    for camera in config.cameras:
        thread = threading.Thread(
            target=camera_worker,
            args=(camera, config, stop_event, disk_guard, redactor),
            name=f"camera-{camera.name}",
        )
        thread.start()
        camera_threads.append(thread)

    while not stop_event.wait(0.5):
        pass

    signal_name = received_signal[0] if received_signal else "stop"
    LOG.info("收到 %s，正在优雅停止所有录像（等待当前分段关闭）...", signal_name)

    for thread in camera_threads:
        thread.join(timeout=REQUIRED_STOP_TIMEOUT + FORCED_STOP_TIMEOUT + 5)
    disk_thread.join(timeout=DISK_CHECK_INTERVAL + 2)

    alive = [thread.name for thread in camera_threads if thread.is_alive()]
    if alive:
        LOG.error("以下录像线程未正常退出: %s", ", ".join(alive))
        return 1
    LOG.info("已停止录像")
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mamoru",
        description="轻量级按需 RTSP 录像程序（依赖 FFmpeg，无参数时读取当前目录的 env 或 .env）",
    )
    parser.add_argument(
        "-c",
        "--config",
        metavar="FILE",
        help="env 配置文件路径（默认优先读取当前目录的 env，其次 .env）",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stderr,
    )
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    config_path = Path(args.config).expanduser() if args.config else None
    if config_path is not None and not config_path.is_absolute():
        config_path = Path.cwd() / config_path

    try:
        config = load_config(config_path)
    except ConfigError as exc:
        LOG.error("配置错误: %s", exc)
        return 2

    return run_recorder(config)


if __name__ == "__main__":
    raise SystemExit(main())
