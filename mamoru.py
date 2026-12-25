#!/usr/bin/env python3
"""mamoru — a small, on-demand RTSP recorder built on FFmpeg."""

from __future__ import annotations

import argparse
import logging
import math
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import quote, urlsplit

LOG = logging.getLogger("mamoru")
MIB = 1024 * 1024

DEFAULT_SEGMENT_SECONDS = 300
DEFAULT_RECONNECT_SECONDS = 3.0
DEFAULT_RECORDINGS_MAX_SIZE_MB = 500
DEFAULT_RECORDINGS_DIR = "./recordings"
DEFAULT_FFMPEG_BIN = "ffmpeg"
DEFAULT_RSYNC_BIN = "rsync"
DEFAULT_FFMPEG_INPUT_ARGS = "-rtsp_transport tcp -timeout 10000000"
# RTSP streams occasionally deliver packets with an unset PTS. The setts
# bitstream filter (FFmpeg 4.4+) fills the PTS from DTS before muxing.
# Commas are escaped for FFmpeg's filter parser; single quotes keep them
# intact through shlex.split().
TIMESTAMP_FIX_BSF = r"setts=pts=if(lt(PTS\,-1000000000000000)\,DTS\,PTS)"
DEFAULT_FFMPEG_OUTPUT_ARGS = (
    "-c copy -c:a aac -b:a 48k -map 0:v? -map 0:a? "
    "-avoid_negative_ts make_zero "
    f"-bsf:v '{TIMESTAMP_FIX_BSF}' -bsf:a '{TIMESTAMP_FIX_BSF}' "
    "-movflags +faststart"
)
DEFAULT_VIDEO_ENCODER = "auto"
# Encoder-agnostic quality scale (1-100, higher is better). VideoToolbox uses
# this directly with -q:v; CRF/CQ/QP-based encoders map it to 0-51 (55 -> 27).
DEFAULT_VIDEO_QUALITY = 55
VIDEO_QUALITY_MAX = 100
# Long GOP (~10 s at 15 fps) avoids frequent keyframes while keeping segments
# seekable. Rate control is constant quality (not an average bitrate target),
# so static scenes spend far fewer bits while moving subjects stay sharp.
ENCODER_GOP = 150
VIDEO_ENCODER_RE = re.compile(r"^[A-Za-z0-9_]+\Z")
# Substrings (lowercased) marking an FFmpeg encoder/device failure, as opposed
# to an RTSP/network failure. Used to fall back to the next encoder candidate.
_ENCODER_ERROR_HINTS = (
    "unknown encoder",
    "error selecting an encoder",
    "encoder not found",
    "error initializing output stream",
    "failed to initialize output stream",
    "error while opening encoder",
    "failed to initialize encoder",
    "could not open codec",
    "cannot open codec",
    "failed to open codec",
    "device creation failed",
    "failed to create device",
)

REQUIRED_STOP_TIMEOUT = 15  # seconds to let FFmpeg finalize a segment
FORCED_STOP_TIMEOUT = 5  # seconds after SIGTERM before SIGKILL
BACKUP_CLOSE_TIMEOUT = 30  # seconds to wait for in-flight rsync on shutdown
RECORDINGS_CHECK_INTERVAL = 1.0
_RSYNC_LOCK = threading.Lock()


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
    recordings_max_size_mb: int
    ffmpeg_bin: str
    ffmpeg_input_args: list[str]
    ffmpeg_output_args: list[str]
    video_encoder: str = DEFAULT_VIDEO_ENCODER
    video_quality: int = DEFAULT_VIDEO_QUALITY
    backup_destination: Optional[str] = None


SCALAR_KEYS = {
    "RECORDINGS_DIR",
    "SEGMENT_SECONDS",
    "RECONNECT_SECONDS",
    "RECORDINGS_MAX_SIZE_MB",
    "FFMPEG_BIN",
    "FFMPEG_INPUT_ARGS",
    "FFMPEG_OUTPUT_ARGS",
    "VIDEO_ENCODER",
    "VIDEO_QUALITY",
    "BACKUP_DESTINATION",
}
KNOWN_KEYS = SCALAR_KEYS | {"CAMERA"}
CAMERA_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
RTSP_URL_RE = re.compile(r"(?i)rtsps?://[^\s\"'<>]+")
RTSP_SCHEME_RE = re.compile(r"(?i)^(rtsps?)://(.*)$", re.DOTALL)
HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
USERINFO_SAFE_CHARS = "-._~"


def _parse_config_value(raw_value: str, path: Path, lineno: int, key: str) -> str:
    """Parse the value part of KEY=VALUE without shell expansion or globbing."""
    value = raw_value.lstrip()
    if not value:
        return ""

    quote_char = value[0]
    if quote_char not in ("'", '"'):
        # Unquoted values are taken literally, including *, @, #, $ and =.
        return value.rstrip()

    chars: list[str] = []
    escapes = {'"': '"', "\\": "\\", "n": "\n", "r": "\r", "t": "\t"}
    index = 1
    while index < len(value):
        char = value[index]
        if quote_char == '"' and char == "\\":
            if index + 1 >= len(value):
                raise ConfigError(f"{path}:{lineno}: dangling backslash in {key}")
            next_char = value[index + 1]
            if next_char in escapes:
                chars.append(escapes[next_char])
            else:
                chars.append("\\")
                chars.append(next_char)
            index += 2
            continue
        if char == quote_char:
            trailing = value[index + 1 :].strip()
            if trailing and not trailing.startswith("#"):
                raise ConfigError(
                    f"{path}:{lineno}: unexpected characters after closing quote in {key}"
                )
            return "".join(chars)
        chars.append(char)
        index += 1
    raise ConfigError(f"{path}:{lineno}: unclosed quote in {key}")


def parse_env_file(path: Path) -> list[tuple[str, str]]:
    """Parse a small KEY=VALUE env file without executing it as shell."""
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"Unable to read config file {path}: {exc}") from exc

    entries: list[tuple[str, str]] = []
    for lineno, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()

        if "=" not in line:
            raise ConfigError(f"{path}:{lineno}: expected KEY=VALUE")
        key, raw_value = line.split("=", 1)
        key = key.strip()

        if not key or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", key):
            raise ConfigError(f"{path}:{lineno}: invalid setting name")
        if key not in KNOWN_KEYS:
            raise ConfigError(f"{path}:{lineno}: unknown setting {key}")

        entries.append((key, _parse_config_value(raw_value, path, lineno, key)))
    return entries


def _positive_int(name: str, raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a positive integer") from exc
    if value <= 0:
        raise ConfigError(f"{name} must be greater than 0")
    return value


def _nonnegative_int(name: str, raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a non-negative integer") from exc
    if value < 0:
        raise ConfigError(f"{name} cannot be less than 0")
    return value


def _positive_float(name: str, raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number") from exc
    if not math.isfinite(value) or value <= 0:
        raise ConfigError(f"{name} must be a positive finite number")
    return value


def _split_args(name: str, raw: str) -> list[str]:
    try:
        return shlex.split(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} has invalid argument quoting") from exc


def _encode_userinfo_part(part: str) -> str:
    """Percent-encode a username/password while preserving valid %HH escapes."""
    encoded: list[str] = []
    index = 0
    while index < len(part):
        if (
            part[index] == "%"
            and index + 2 < len(part)
            and part[index + 1] in HEX_DIGITS
            and part[index + 2] in HEX_DIGITS
        ):
            encoded.append(part[index : index + 3])
            index += 3
        else:
            encoded.append(quote(part[index], safe=USERINFO_SAFE_CHARS))
            index += 1
    return "".join(encoded)


def normalize_rtsp_url(raw: str) -> str:
    """Make raw credentials safe for FFmpeg without double-encoding them.

    The host is separated from userinfo at the last '@' in the authority, so a
    raw '@' or '*' inside a password works. Existing %HH escapes are kept;
    other reserved characters in username/password are percent-encoded.
    """
    match = RTSP_SCHEME_RE.match(raw)
    if match is None:
        raise ConfigError("RTSP URL must start with rtsp:// or rtsps://")

    scheme = match.group(1).lower()
    remainder = match.group(2)
    cut = len(remainder)
    for delimiter in "/?#":
        position = remainder.find(delimiter)
        if position != -1 and position < cut:
            cut = position
    authority = remainder[:cut]
    suffix = remainder[cut:]

    if "@" not in authority:
        return f"{scheme}://{authority}{suffix}"

    userinfo, hostport = authority.rsplit("@", 1)
    if ":" in userinfo:
        username, password = userinfo.split(":", 1)
        encoded_userinfo = (
            f"{_encode_userinfo_part(username)}:{_encode_userinfo_part(password)}"
        )
    else:
        encoded_userinfo = _encode_userinfo_part(userinfo)
    return f"{scheme}://{encoded_userinfo}@{hostport}{suffix}"


def _parse_camera(name: str, raw: str) -> CameraConfig:
    if not CAMERA_NAME_RE.match(name):
        raise ConfigError(
            "invalid camera name (use letters, digits, '.', '_' or '-', max 64 characters)"
        )
    url = normalize_rtsp_url(raw)
    try:
        parsed = urlsplit(url)
        _ = parsed.port
    except ValueError as exc:
        raise ConfigError(
            f"camera {name} has an invalid RTSP URL "
            "(percent-encode reserved URL delimiters such as '/', '?' and '#' in credentials)"
        ) from exc
    if parsed.scheme.lower() not in ("rtsp", "rtsps") or not parsed.hostname:
        raise ConfigError(f"camera {name} URL must be a valid rtsp:// or rtsps:// address")
    if any(char.isspace() or ord(char) < 0x20 for char in url):
        raise ConfigError(f"camera {name} URL contains unescaped whitespace or control characters")
    return CameraConfig(name=name, url=url)


def load_config(config_path: Optional[Path]) -> Config:
    values: dict[str, str] = {}
    camera_entries: list[tuple[str, str]] = []

    if config_path is not None:
        if not config_path.is_file():
            raise ConfigError(f"config file not found: {config_path}")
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
            raise ConfigError("CAMERA must use the format CAMERA=name=RTSP_URL")
        name, url = raw.split("=", 1)
        name = name.strip()
        url = url.strip()
        camera = _parse_camera(name, url)
        if camera.name in seen_names:
            raise ConfigError(f"duplicate camera name: {camera.name}")
        seen_names.add(camera.name)
        cameras.append(camera)

    if not cameras:
        raise ConfigError(
            "no cameras configured; add CAMERA=name=rtsp://... lines to the env file (see env.sample)"
        )

    recordings_raw = values.get("RECORDINGS_DIR", DEFAULT_RECORDINGS_DIR).strip()
    if not recordings_raw:
        raise ConfigError("RECORDINGS_DIR cannot be empty")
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
    recordings_max_size_mb = _nonnegative_int(
        "RECORDINGS_MAX_SIZE_MB",
        values.get("RECORDINGS_MAX_SIZE_MB", str(DEFAULT_RECORDINGS_MAX_SIZE_MB)).strip(),
    )
    ffmpeg_bin = values.get("FFMPEG_BIN", DEFAULT_FFMPEG_BIN).strip()
    if not ffmpeg_bin:
        raise ConfigError("FFMPEG_BIN cannot be empty")
    input_raw = values.get("FFMPEG_INPUT_ARGS", DEFAULT_FFMPEG_INPUT_ARGS)
    video_encoder = values.get("VIDEO_ENCODER", DEFAULT_VIDEO_ENCODER).strip().lower()
    if video_encoder not in ("auto", "copy") and not VIDEO_ENCODER_RE.match(video_encoder):
        raise ConfigError("VIDEO_ENCODER must be 'auto', 'copy', or an FFmpeg encoder name")
    video_quality = _positive_int(
        "VIDEO_QUALITY",
        values.get("VIDEO_QUALITY", str(DEFAULT_VIDEO_QUALITY)).strip(),
    )
    if video_quality > VIDEO_QUALITY_MAX:
        raise ConfigError(f"VIDEO_QUALITY must be between 1 and {VIDEO_QUALITY_MAX}")
    # An explicit FFMPEG_OUTPUT_ARGS (env file or process environment) is a
    # full override and takes precedence over the VIDEO_ENCODER profiles.
    if "FFMPEG_OUTPUT_ARGS" in values:
        ffmpeg_output_args = _split_args("FFMPEG_OUTPUT_ARGS", values["FFMPEG_OUTPUT_ARGS"])
    else:
        ffmpeg_output_args = []

    backup_destination: Optional[str] = None
    if "BACKUP_DESTINATION" in values:
        candidate = values["BACKUP_DESTINATION"].strip()
        if candidate:
            if not candidate.endswith("/"):
                raise ConfigError(
                    "BACKUP_DESTINATION must be an rsync destination ending with '/'"
                )
            if candidate.startswith("-"):
                raise ConfigError("BACKUP_DESTINATION cannot start with '-'")
            if any(ord(char) < 0x20 or ord(char) == 0x7F for char in candidate):
                raise ConfigError(
                    "BACKUP_DESTINATION contains control characters"
                )
            backup_destination = candidate

    return Config(
        cameras=cameras,
        recordings_dir=recordings_dir,
        segment_seconds=segment_seconds,
        reconnect_seconds=reconnect_seconds,
        recordings_max_size_mb=recordings_max_size_mb,
        ffmpeg_bin=ffmpeg_bin,
        ffmpeg_input_args=_split_args("FFMPEG_INPUT_ARGS", input_raw),
        ffmpeg_output_args=ffmpeg_output_args,
        video_encoder=video_encoder,
        video_quality=video_quality,
        backup_destination=backup_destination,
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


def encoder_candidates(video_encoder: str) -> list[str]:
    """Ordered encoder fallback chain for a VIDEO_ENCODER setting.

    Hardware encoders are tried first (VideoToolbox on macOS, NVENC/QSV/AMF/
    VAAPI elsewhere); software libx265/libx264 are the portable fallback.
    An explicitly named encoder falls back to software if it fails.
    """
    setting = (video_encoder or DEFAULT_VIDEO_ENCODER).lower()
    if setting == "copy":
        chain = ["copy"]
    elif setting == "auto":
        if sys.platform == "darwin":
            chain = ["hevc_videotoolbox", "libx265", "libx264"]
        elif sys.platform == "win32":
            chain = ["hevc_nvenc", "hevc_qsv", "hevc_amf", "libx265", "libx264"]
        elif sys.platform.startswith("linux"):
            chain = [
                "hevc_nvenc",
                "hevc_qsv",
                "hevc_vaapi",
                "hevc_v4l2m2m",
                "libx265",
                "libx264",
            ]
        else:
            chain = ["libx265", "libx264"]
    else:
        chain = [setting, "libx265", "libx264"]
    seen: set[str] = set()
    unique: list[str] = []
    for name in chain:
        if name not in seen:
            seen.add(name)
            unique.append(name)
    return unique


def _quality_to_crf(quality: int) -> int:
    """Map VIDEO_QUALITY (1-100, higher is better) to CRF/CQ/QP (0-51)."""
    return max(0, min(51, round((VIDEO_QUALITY_MAX - quality) * 0.6)))


def build_encoder_args(encoder: str, quality: int) -> tuple[list[str], list[str]]:
    """Return (pre-input args, output args) for one encoder candidate.

    Encoding uses constant-quality rate control instead of an average bitrate
    target: static scenes spend far fewer bits on sensor noise, while moving
    people get the bits they need to stay sharp. Resolution and frame rate
    are kept untouched and audio is encoded as AAC for QuickTime compatibility.
    """
    if encoder == "copy":
        return [], _split_args("FFMPEG_OUTPUT_ARGS", DEFAULT_FFMPEG_OUTPUT_ARGS)
    crf = _quality_to_crf(quality)
    gop = ["-g", str(ENCODER_GOP)]
    pre_input_args: list[str] = []
    if encoder == "hevc_videotoolbox":
        # -q:v selects VideoToolbox constant-quality mode. Do not add -b:v or
        # -maxrate here: those switch it back to average-bitrate rate control.
        encoder_args = ["-c:v", encoder, "-q:v", str(quality), *gop]
    elif encoder == "hevc_nvenc":
        encoder_args = [
            "-c:v", encoder, "-preset", "p4", "-rc", "vbr",
            "-cq", str(crf), "-b:v", "0", *gop,
        ]
    elif encoder == "hevc_qsv":
        pre_input_args = ["-init_hw_device", "qsv=qsv:0", "-filter_hw_device", "qsv"]
        encoder_args = [
            "-vf", "format=nv12,hwupload=qsv", "-c:v", encoder,
            "-preset", "medium", "-global_quality", str(crf), *gop,
        ]
    elif encoder == "hevc_vaapi":
        pre_input_args = [
            "-init_hw_device", "vaapi=va:/dev/dri/renderD128",
            "-filter_hw_device", "va",
        ]
        encoder_args = [
            "-vf", "format=nv12,hwupload", "-c:v", encoder,
            "-rc_mode", "CQP", "-qp", str(crf), *gop,
        ]
    elif encoder == "hevc_amf":
        encoder_args = [
            "-c:v", encoder, "-quality", "balanced", "-rc", "cqp",
            "-qp_i", str(crf), "-qp_p", str(crf), "-qp_b", str(crf), *gop,
        ]
    elif encoder == "hevc_v4l2m2m":
        encoder_args = ["-c:v", encoder, "-q:v", str(crf), *gop]
    elif encoder in ("libx265", "libx264"):
        encoder_args = [
            "-c:v", encoder, "-preset", "veryfast", "-crf", str(crf), *gop,
        ]
    else:
        encoder_args = ["-c:v", encoder, "-q:v", str(crf), *gop]
    is_hevc_encoder = encoder.startswith("hevc_") or encoder == "libx265"
    tag_args = ["-tag:v", "hvc1"] if is_hevc_encoder else []
    output_args = [
        "-map", "0:v?",
        "-map", "0:a?",
        *encoder_args,
        *tag_args,
        "-c:a", "aac",
        "-b:a", "48k",
        "-avoid_negative_ts", "make_zero",
        "-bsf:v", TIMESTAMP_FIX_BSF,
        "-bsf:a", TIMESTAMP_FIX_BSF,
        "-movflags", "+faststart",
    ]
    return pre_input_args, output_args


def _looks_like_encoder_failure(stderr_lines: list[str], encoder: str) -> bool:
    """True when captured FFmpeg stderr indicates an encoder/device failure.

    The encoder name only counts in FFmpeg's ``[encoder @ address]`` log
    context; a stray mention in an unrelated RTSP or output-file message must
    not trigger a permanent encoder downgrade.
    """
    needle = encoder.lower()
    encoder_context = f"[{needle} @"
    for line in stderr_lines:
        lowered = line.lower()
        if encoder_context in lowered or any(
            hint in lowered for hint in _ENCODER_ERROR_HINTS
        ):
            return True
    return False


def build_ffmpeg_command(
    config: Config,
    camera: CameraConfig,
    output_path: Path,
    video_encoder: Optional[str] = None,
) -> list[str]:
    if config.ffmpeg_output_args:
        pre_input_args: list[str] = []
        output_args = config.ffmpeg_output_args
    else:
        encoder = video_encoder or encoder_candidates(config.video_encoder)[0]
        pre_input_args, output_args = build_encoder_args(encoder, config.video_quality)
    return [
        config.ffmpeg_bin,
        "-hide_banner",
        "-nostdin",
        "-nostats",
        "-loglevel",
        "warning",
        *config.ffmpeg_input_args,
        *pre_input_args,
        "-i",
        camera.url,
        "-t",
        str(config.segment_seconds),
        *output_args,
        "-n",
        str(output_path),
    ]


def build_rsync_command(recordings_dir: Path, destination: str) -> list[str]:
    # Sync the whole recordings directory without --delete so rsync skips
    # files already backed up, while local quota pruning never removes remote
    # recordings.
    return [DEFAULT_RSYNC_BIN, "-a", str(recordings_dir), destination]


def backup_recordings(config: Config, logger: logging.Logger) -> bool:
    """Sync RECORDINGS_DIR to BACKUP_DESTINATION after a segment is finalized."""
    destination = config.backup_destination
    if not destination or not config.recordings_dir.exists():
        return True

    command = build_rsync_command(config.recordings_dir, destination)
    with _RSYNC_LOCK:
        try:
            result = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError as exc:
            logger.error(
                "unable to start rsync backup for %s: %s", config.recordings_dir, exc
            )
            return False

    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        logger.warning(
            "rsync backup failed for %s (code %s): %s",
            config.recordings_dir,
            result.returncode,
            detail or "no error output",
        )
        return False

    logger.info(
        "recordings backed up: %s -> %s", config.recordings_dir, destination
    )
    return True


class BackupManager:
    """Runs at most one rsync at a time and coalesces overlapping requests.

    Segment completions only mark a backup as pending and return immediately,
    so a slow rsync never blocks recording. Requests arriving while rsync is
    running collapse into one follow-up sync of the latest RECORDINGS_DIR state.
    """

    def __init__(self, config: Config, logger: logging.Logger = LOG):
        self.config = config
        self.logger = logger
        self._condition = threading.Condition()
        self._pending = False
        self._closing = False
        self._thread = threading.Thread(
            target=self._run, name="rsync-backup", daemon=True
        )

    def start(self) -> None:
        self._thread.start()

    def request(self) -> None:
        with self._condition:
            if self._closing:
                return
            self._pending = True
            self._condition.notify()

    def _run(self) -> None:
        while True:
            with self._condition:
                while not self._pending and not self._closing:
                    self._condition.wait()
                if self._closing and not self._pending:
                    return
                self._pending = False
            try:
                backup_recordings(self.config, self.logger)
            except Exception:
                # Keep the worker alive so later requests can still back up.
                self.logger.exception("unexpected error while running rsync backup")

    def close(self) -> None:
        with self._condition:
            self._closing = True
            self._condition.notify_all()
        if self._thread.is_alive():
            self._thread.join(timeout=BACKUP_CLOSE_TIMEOUT)
            if self._thread.is_alive():
                self.logger.error(
                    "rsync backup still running after %d seconds; exiting without waiting",
                    BACKUP_CLOSE_TIMEOUT,
                )


def next_output_path(out_dir: Path, camera_name: str, now: Optional[datetime] = None) -> Path:
    timestamp = (now or datetime.now()).strftime("%Y%m%d_%H%M%S")
    base = f"{camera_name}_{timestamp}"
    candidate = out_dir / f"{base}.mov"
    suffix = 1
    while candidate.exists():
        candidate = out_dir / f"{base}_{suffix}.mov"
        suffix += 1
    return candidate


class RecordingQuota:
    """Keeps the recordings directory within a configured size limit."""

    def __init__(self, path: Path, max_size_mb: int, logger: logging.Logger = LOG):
        self.path = path
        self.max_size_mb = max_size_mb
        self.max_size_bytes = max_size_mb * MIB
        self.logger = logger
        self._over_limit = threading.Event()
        self._active_paths: set[Path] = set()
        self._lock = threading.Lock()

    def is_over_limit(self) -> bool:
        return self._over_limit.is_set()

    def register_active(self, path: Path) -> None:
        with self._lock:
            self._active_paths.add(path)

    def unregister_active(self, path: Path) -> None:
        with self._lock:
            self._active_paths.discard(path)

    def check(self) -> bool:
        """Remove oldest completed recordings; return True if still over limit."""
        if self.max_size_mb == 0:
            self._over_limit.clear()
            return False

        with self._lock:
            total_bytes = 0
            recordings: list[tuple[int, Path, int]] = []
            scan_errors: list[OSError] = []
            for root, _, filenames in os.walk(self.path, onerror=scan_errors.append):
                for filename in filenames:
                    file_path = Path(root) / filename
                    try:
                        if file_path.is_symlink():
                            continue
                        stat_result = file_path.stat()
                    except OSError as exc:
                        scan_errors.append(exc)
                        break
                    if not stat.S_ISREG(stat_result.st_mode):
                        continue
                    size = stat_result.st_size
                    total_bytes += size
                    if (
                        file_path.suffix.lower() in {".mov", ".mp4", ".mkv"}
                        and file_path not in self._active_paths
                    ):
                        recordings.append((stat_result.st_mtime_ns, file_path, size))
                if scan_errors:
                    break

            if scan_errors:
                exc = scan_errors[0]
                if not self._over_limit.is_set():
                    self.logger.error(
                        "unable to check recordings size (%s); pausing recording", exc
                    )
                    self._over_limit.set()
                return True

            recordings.sort()
            for _, file_path, size in recordings:
                if total_bytes <= self.max_size_bytes:
                    break
                try:
                    file_path.unlink()
                except OSError as exc:
                    self.logger.error(
                        "unable to remove old recording %s: %s", file_path, exc
                    )
                    continue
                total_bytes -= size
                self.logger.warning(
                    "recordings limit exceeded; removed oldest recording: %s", file_path
                )

            if total_bytes > self.max_size_bytes:
                if not self._over_limit.is_set():
                    self.logger.warning(
                        "recordings directory %s remains over limit: %d bytes used, "
                        "limit %d MiB; pausing recording",
                        self.path,
                        total_bytes,
                        self.max_size_mb,
                    )
                    self._over_limit.set()
                return True

            if self._over_limit.is_set():
                self.logger.info(
                    "recordings directory is within limit again: %d bytes used, limit %d MiB",
                    total_bytes,
                    self.max_size_mb,
                )
                self._over_limit.clear()
            return False

    def run(self, stop_event: threading.Event) -> None:
        while not stop_event.is_set():
            self.check()
            stop_event.wait(RECORDINGS_CHECK_INTERVAL)


def _pump_stderr(
    stream,
    redactor: Redactor,
    logger: logging.Logger,
    captured: Optional[list[str]] = None,
) -> None:
    try:
        for raw_line in iter(stream.readline, ""):
            line = redactor.redact(raw_line.replace("\r", "").strip())
            if line:
                logger.warning("ffmpeg: %s", line)
                if captured is not None:
                    captured.append(line)
                    del captured[:-100]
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
    captured: Optional[list[str]] = None,
) -> threading.Thread:
    thread = threading.Thread(
        target=_pump_stderr,
        args=(proc.stderr, redactor, logger, captured),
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
            "ffmpeg did not exit within %d seconds; sending SIGTERM", REQUIRED_STOP_TIMEOUT
        )

    try:
        proc.terminate()
        proc.wait(timeout=FORCED_STOP_TIMEOUT)
        return
    except ProcessLookupError:
        return
    except subprocess.TimeoutExpired:
        logger.warning("ffmpeg did not exit after SIGTERM; terminating process")
    try:
        proc.kill()
    except ProcessLookupError:
        return
    proc.wait()


def _remove_empty_file(path: Path, logger: logging.Logger) -> None:
    try:
        if path.exists() and path.stat().st_size == 0:
            path.unlink()
            logger.info("removed empty recording file: %s", path.name)
    except OSError as exc:
        logger.warning("unable to remove empty recording file %s: %s", path.name, exc)


def camera_worker(
    camera: CameraConfig,
    config: Config,
    stop_event: threading.Event,
    recording_quota: RecordingQuota,
    redactor: Redactor,
    backup_manager: Optional[BackupManager] = None,
) -> None:
    out_dir = config.recordings_dir / camera.name
    log = logging.getLogger(f"mamoru.{camera.name}")
    owned_backup_manager: Optional[BackupManager] = None
    if config.backup_destination and backup_manager is None:
        owned_backup_manager = BackupManager(config, log)
        owned_backup_manager.start()
        backup_manager = owned_backup_manager

    def request_backup() -> None:
        if backup_manager is not None:
            backup_manager.request()

    # Explicit FFMPEG_OUTPUT_ARGS is used verbatim with no encoder fallback.
    candidates = [] if config.ffmpeg_output_args else encoder_candidates(config.video_encoder)
    encoder_index = 0
    missing_recordings_dir_reported = False

    while not stop_event.is_set():
        recording_quota.check()
        if recording_quota.is_over_limit():
            stop_event.wait(0.2)
            continue

        # Do not recreate RECORDINGS_DIR itself: it may be an unmounted volume.
        if not config.recordings_dir.is_dir():
            if not missing_recordings_dir_reported:
                log.error(
                    "recordings directory is missing: %s; waiting for it to reappear",
                    config.recordings_dir,
                )
                missing_recordings_dir_reported = True
            if stop_event.wait(config.reconnect_seconds):
                break
            continue
        missing_recordings_dir_reported = False
        try:
            # Recreate a camera directory removed while mamoru is running.
            out_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            log.error(
                "unable to create camera directory %s: %s; retrying in %.1f seconds",
                out_dir,
                exc,
                config.reconnect_seconds,
            )
            if stop_event.wait(config.reconnect_seconds):
                break
            continue

        output_path = next_output_path(out_dir, camera.name)
        active_encoder = candidates[min(encoder_index, len(candidates) - 1)] if candidates else None
        command = build_ffmpeg_command(config, camera, output_path, video_encoder=active_encoder)
        recording_quota.register_active(output_path)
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
            log.error(
                "failed to start ffmpeg: %s; retrying in %.1f seconds",
                exc,
                config.reconnect_seconds,
            )
            recording_quota.unregister_active(output_path)
            recording_quota.check()
            if stop_event.wait(config.reconnect_seconds):
                break
            continue

        log.info("segment started: %s", output_path.name)
        stderr_lines: list[str] = []
        stderr_thread = _start_log_thread(proc, camera.name, redactor, log, stderr_lines)

        stop_reason: Optional[str] = None
        while proc.poll() is None:
            if stop_event.is_set():
                stop_reason = "shutdown"
                break
            if recording_quota.is_over_limit():
                stop_reason = "quota"
                break
            time.sleep(0.1)

        if stop_reason is not None:
            if stop_reason == "shutdown":
                log.info("gracefully stopping current segment: %s", output_path.name)
            else:
                log.info("recordings limit exceeded; stopping current segment: %s", output_path.name)
            stop_ffmpeg(proc, log)
            stderr_thread.join(timeout=2.0)
            recording_quota.unregister_active(output_path)
            _remove_empty_file(output_path, log)
            if stop_reason == "shutdown":
                log.info("segment closed: %s", output_path.name)
                request_backup()
                break
            request_backup()
            recording_quota.check()
            log.info("current segment closed; checking recordings limit")
            continue

        returncode = proc.returncode
        stderr_thread.join(timeout=2.0)
        recording_quota.unregister_active(output_path)
        _remove_empty_file(output_path, log)

        if returncode == 0:
            log.info("segment completed: %s", output_path.name)
            request_backup()
            recording_quota.check()
            continue

        recording_quota.check()

        if stop_event.is_set():
            break

        if (
            candidates
            and active_encoder is not None
            and encoder_index < len(candidates) - 1
            and _looks_like_encoder_failure(stderr_lines, active_encoder)
        ):
            encoder_index += 1
            log.warning(
                "encoder %s failed (code %s); falling back to %s for this camera",
                active_encoder,
                returncode,
                candidates[encoder_index],
            )
            continue

        log.warning(
            "ffmpeg exited unexpectedly (code %s); reconnecting in %.1f seconds",
            returncode,
            config.reconnect_seconds,
        )
        if stop_event.wait(config.reconnect_seconds):
            break

    if owned_backup_manager is not None:
        owned_backup_manager.close()
    log.info("recording worker stopped")


def run_recorder(config: Config) -> int:
    try:
        config.recordings_dir.mkdir(parents=True, exist_ok=True)
        for camera in config.cameras:
            (config.recordings_dir / camera.name).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        LOG.error("unable to create recordings directory %s: %s", config.recordings_dir, exc)
        return 1

    if shutil.which(config.ffmpeg_bin) is None:
        LOG.error("ffmpeg executable not found: %s", config.ffmpeg_bin)
        return 1

    if config.backup_destination and shutil.which(DEFAULT_RSYNC_BIN) is None:
        LOG.error(
            "rsync executable not found (required by BACKUP_DESTINATION): %s",
            DEFAULT_RSYNC_BIN,
        )
        return 1

    redactor = Redactor(camera.url for camera in config.cameras)
    recording_quota = RecordingQuota(
        config.recordings_dir, config.recordings_max_size_mb
    )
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

    if config.ffmpeg_output_args:
        encoder_label = "custom FFMPEG_OUTPUT_ARGS"
    else:
        encoder_label = "%s (first: %s)" % (
            config.video_encoder,
            encoder_candidates(config.video_encoder)[0],
        )
    LOG.info(
        "starting recording: cameras=%s, output_dir=%s, segment=%d s, "
        "reconnect_interval=%.1f s, recordings_limit=%d MiB, "
        "video_encoder=%s, video_quality=%d",
        ", ".join(camera.name for camera in config.cameras),
        config.recordings_dir,
        config.segment_seconds,
        config.reconnect_seconds,
        config.recordings_max_size_mb,
        encoder_label,
        config.video_quality,
    )
    backup_manager: Optional[BackupManager] = None
    if config.backup_destination:
        LOG.info(
            "rsync backup enabled: source=%s, destination=%s "
            "(async, serialized, coalesced, no --delete)",
            config.recordings_dir,
            config.backup_destination,
        )
        backup_manager = BackupManager(config)
        backup_manager.start()

    recording_quota.check()
    quota_thread = threading.Thread(
        target=recording_quota.run,
        args=(stop_event,),
        name="recording-quota",
    )
    quota_thread.start()

    camera_threads: list[threading.Thread] = []
    for camera in config.cameras:
        thread = threading.Thread(
            target=camera_worker,
            args=(
                camera,
                config,
                stop_event,
                recording_quota,
                redactor,
                backup_manager,
            ),
            name=f"camera-{camera.name}",
        )
        thread.start()
        camera_threads.append(thread)

    while not stop_event.wait(0.5):
        pass

    signal_name = received_signal[0] if received_signal else "stop"
    LOG.info(
        "received %s; gracefully stopping all recordings (waiting for current segments to close)...",
        signal_name,
    )

    for thread in camera_threads:
        thread.join(timeout=REQUIRED_STOP_TIMEOUT + FORCED_STOP_TIMEOUT + 5)
    if backup_manager is not None:
        LOG.info("waiting for pending rsync backups to finish...")
        backup_manager.close()
    quota_thread.join(timeout=RECORDINGS_CHECK_INTERVAL + 2)

    alive = [thread.name for thread in camera_threads if thread.is_alive()]
    if alive:
        LOG.error("camera workers did not exit cleanly: %s", ", ".join(alive))
        return 1
    LOG.info("recording stopped")
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mamoru",
        description=(
            "Lightweight, on-demand RTSP recorder using FFmpeg. "
            "With no arguments it reads ./env or ./.env in the current directory."
        ),
    )
    parser.add_argument(
        "-c",
        "--config",
        metavar="FILE",
        help="path to the env config file (default: ./env, then ./.env)",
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
        LOG.error("configuration error: %s", exc)
        return 2

    return run_recorder(config)


if __name__ == "__main__":
    raise SystemExit(main())
