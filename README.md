# mamoru — Lightweight RTSP Recorder

<!-- stance:anthropic:start -->
[![Stance: No Anthropic](https://img.shields.io/badge/stance-no--anthropic-d93025?style=flat)](https://github.com/tyoubin/stance)

This project remains under its standard open-source license — but I explicitly boycott Anthropic. [Read my full stance and primary sources →](https://github.com/tyoubin/stance)
<!-- stance:anthropic:end -->

`mamoru` is a small, on-demand RTSP recorder that runs as a single process. It launches FFmpeg to record camera streams into a local directory; by default it re-encodes video with a hardware HEVC encoder when available (falling back to software), tags HEVC output as `hvc1`, and encodes audio as AAC at 48 kbit/s. When `BACKUP_DESTINATION` is set, it also syncs `RECORDINGS_DIR` to that rsync destination after each finalized segment. It needs no database, web UI, remote API, or background daemon. When stopped, it asks the active FFmpeg process to finalize the current segment before exiting.

## Requirements

- Python 3.8+ (standard library only)
- FFmpeg 4.4+ (with the RTSP demuxer and the `setts` bitstream filter; uses `ffmpeg` from `PATH` by default)
- Optional: `rsync` in `PATH`, required only when `BACKUP_DESTINATION` is configured

## Quick Start

```bash
cp env.sample env
# Edit env: add one or more CAMERA=name=rtsp://... lines
./mamoru.py
```

With no arguments, `mamoru`:

1. Reads `./env` from the current directory, falling back to `./.env`.
2. Writes recordings to `./recordings/<camera-name>/` (configurable via `RECORDINGS_DIR`).
3. Ends each segment after `SEGMENT_SECONDS` and immediately starts the next one.

You can also point to a specific config file:

```bash
./mamoru.py --config /path/to/env
# or
python3 mamoru.py -c /path/to/env
```

To stop recording, press `Ctrl-C` (SIGINT) or send SIGTERM:

```bash
kill -TERM <mamoru_pid>
```

On SIGINT/SIGTERM, `mamoru` asks the current FFmpeg process to finish and close its output file before the program exits. FFmpeg is not killed abruptly during normal shutdown.

Show CLI help:

```bash
./mamoru.py --help
```

## Recordings and File Names

```text
recordings/
  camera-01/
    camera-01_20261224_080000.mov
    camera-01_20261224_080500.mov
  camera-02/
    camera-02_20261224_080000.mov
    camera-02_20261224_080500.mov
```

- Each camera has its own subdirectory.
- File names use `<camera-name>_YYYYMMDD_HHMMSS.mov` (local start time, containing both the camera identifier and start timestamp).
- If a name already exists (for example, rapid reconnect attempts within the same second), `_1`, `_2`, etc. are appended. Existing files are never overwritten.
- Each segment is written by its own FFmpeg process. The next segment starts only after the previous process has exited and closed its file, so multiple FFmpeg processes never write to the same file.
- Each segment opens a fresh RTSP connection, so there can be a short gap between segments. In return, every segment is independent, playable on its own, and isolated from failures in other cameras.

### MOV Output

Segments use the QuickTime MOV container (`.mov`) for playback on Apple devices. The configured camera sends PCM A-law audio, which the MP4 muxer cannot write directly. Built-in profiles encode audio as AAC at 48 kbit/s, which fits the camera's 8 kHz mono audio stream. When a built-in HEVC encoder is active, video is tagged `hvc1` for QuickTime; `VIDEO_ENCODER=copy` preserves the source video tag. The profiles use `-movflags +faststart` to put the completed file's index at the start. FFmpeg finalizes MOV cleanly on normal segment end and graceful SIGINT; a forced kill or encoder/muxer error before finalization can still leave an incomplete file.

## Configuration (`env` File)

The configuration is a simple `KEY=VALUE` file. Each line contains one setting.

Parsing rules:

- Blank lines and lines whose first non-space character is `#` are ignored.
- An optional `export ` prefix is accepted.
- Unquoted values are taken literally: no shell expansion, globbing, or variable expansion is performed. Characters such as `*`, `@`, `#`, `$`, and `=` are preserved. Leading/trailing whitespace around unquoted values is trimmed.
- Values can be wrapped in single or double quotes. Single-quoted values are completely literal. Double-quoted values support `\"`, `\\`, `\n`, `\r`, and `\t` escapes. Whitespace and a `# comment` may follow the closing quote.
- `CAMERA` may appear multiple times, once per camera.
- Relative paths are resolved against the directory where `mamoru` is started.

| Setting | Required | Default | Description |
| --- | --- | --- | --- |
| `CAMERA` | Yes | — | Repeatable. Format: `CAMERA=<name>=<rtsp-url>`. Names allow letters, digits, `.`, `_`, `-`, max 64 characters. |
| `RECORDINGS_DIR` | No | `./recordings` | Root directory for recordings. |
| `SEGMENT_SECONDS` | No | `300` | Segment length in seconds (positive integer). Default is 5 minutes. |
| `RECONNECT_SECONDS` | No | `3` | Delay before retrying after FFmpeg exits unexpectedly. |
| `RECORDINGS_MAX_SIZE_MB` | No | `500` | Maximum total size (MiB) of regular files under `RECORDINGS_DIR`. Oldest completed `.mov` recordings are deleted as needed; existing `.mp4` and `.mkv` recordings can also be pruned. `0` disables the limit. |
| `BACKUP_DESTINATION` | No | unset | Optional rsync destination for backups. Must end with `/` (for example `backup@192.168.1.100:/srv/mamoru/`). When set, `rsync -a` syncs `RECORDINGS_DIR` there after every finalized segment. Configure key-based SSH authentication first for SSH destinations. |
| `FFMPEG_BIN` | No | `ffmpeg` | FFmpeg executable path or command name. |
| `FFMPEG_INPUT_ARGS` | No | `-rtsp_transport tcp -timeout 10000000` | Extra FFmpeg arguments placed before `-i`. `-timeout` is in microseconds. |
| `VIDEO_ENCODER` | No | `auto` | `auto` tries VideoToolbox on macOS; NVENC/QSV/AMF on Windows; and NVENC/QSV/VAAPI/V4L2 M2M on Linux, then falls back to `libx265`/`libx264`. `copy` stream-copies video without re-encoding. Any FFmpeg encoder name may also be given. |
| `VIDEO_QUALITY` | No | `55` | Constant-quality level from `1` to `100` (higher is better). VideoToolbox uses it as `-q:v`; CRF/CQ/QP encoders map it to `0`-`51` (`55` maps to `27`). Lower for smaller files, raise for more detail. |
| `FFMPEG_OUTPUT_ARGS` | No | unset (encoder profiles apply) | Advanced override: when set, these arguments are passed verbatim instead of the `VIDEO_ENCODER` profiles (with no automatic encoder fallback). Include the `setts` bitstream filters if needed. |

See [`env.sample`](env.sample) for a complete template.

Notes:

- `CAMERA` lines come only from the env file. Other scalar settings can be overridden by same-named process environment variables.
- On older FFmpeg builds that use `-stimeout` instead of `-timeout`, adjust `FFMPEG_INPUT_ARGS`.
- The built-in video encoder profiles use constant-quality rate control rather than an average bitrate target. A static scene therefore spends few bits, while moving people get the bits they need to stay sharp. Resolution and frame rate are preserved. HEVC encoder output is tagged `hvc1`; `VIDEO_ENCODER=copy` retains its source video tag. Audio is encoded to AAC at 48 kbit/s. The profiles also keep the `setts` bitstream filters on video and audio: some RTSP streams intermittently deliver packets with an unset PTS, and the filters replace a missing PTS with the packet's DTS before muxing, preventing noisy and potentially unsupported `Timestamps are unset in a packet` warnings from FFmpeg.
- If `FFMPEG_OUTPUT_ARGS` is set, it replaces the encoder profiles completely (including the `hvc1` tag, AAC encoding, and `setts` filters). Keep those two `-bsf` options (and FFmpeg 4.4+) when overriding; set `-c:a aac -b:a 48k` for AAC audio, and add `-tag:v hvc1` when the output video is HEVC. The single quotes around each `setts=...` argument preserve the comma escapes through argument splitting.
- The output extension is fixed to `.mov`; if you change `FFMPEG_OUTPUT_ARGS`, keep the codecs compatible with QuickTime MOV. Add `-movflags +faststart` to the override to put the completed file's index at the start.
- `VIDEO_ENCODER` accepts `auto`, `copy`, or an FFmpeg encoder name (letters, digits, underscores). A failed hardware encoder triggers automatic fallback to the next candidate for that camera. `VIDEO_QUALITY` is ignored when `VIDEO_ENCODER=copy`, and both settings have no effect when `FFMPEG_OUTPUT_ARGS` is set. Leaving `FFMPEG_OUTPUT_ARGS` unset or empty uses the `VIDEO_ENCODER` profiles; setting it empty in the process environment can clear an override from the env file.

### Special Characters and Passwords in RTSP URLs

Passwords containing `*`, `@`, `:`, `!`, `$`, spaces, and similar characters are supported.

```dotenv
# Raw '@' and '*' in the password work as-is:
CAMERA=camera-01=rtsp://user:p@ss*word@192.168.1.10:554/stream1

# Enclose the value in quotes if it has spaces, quotes, or needs explicit boundaries:
CAMERA="camera-02=rtsp://user:p@ss *word@192.168.1.11:554/stream1"
```

How credentials are handled:

- `mamoru` splits the authority at the **last** `@` before the first `/`, `?`, or `#`, so a raw `@` inside a password is not mistaken for the host separator.
- The username is the part before the first `:`; the password is everything after it (so additional `:` characters are part of the password).
- Reserved characters in the username/password are percent-encoded before the URL is passed to FFmpeg. For example, `p@ss*word` becomes `p%40ss%2Aword` on FFmpeg's command line. FFmpeg decodes these percent escapes before sending RTSP authentication credentials.
- Existing valid `%HH` escapes are preserved, so already percent-encoded credentials are not double-encoded. Raw `%` that is not a valid escape becomes `%25`. To encode an actual `%HH` string literally, encode the `%` as `%25`.
- Because `/`, `?`, and `#` delimit URL components, they cannot be written raw inside a password. Percent-encode them as `%2F`, `%3F`, and `%23` (for example, password `pa/ss#1` becomes `pa%2Fss%231`).
- Query strings on the RTSP URL are preserved unchanged.

## Runtime Behavior

### Segmentation and Reconnection

Each camera is supervised by its own thread:

1. Generate a new segment file name and start one FFmpeg process: `-i <RTSP URL> -t <SEGMENT_SECONDS> ... <output file>`.
2. If FFmpeg exits normally (`-t` reached or the stream ended normally), immediately start the next segment.
3. If FFmpeg exits unexpectedly (disconnect, network timeout, camera reboot, etc.), log the error and retry after `RECONNECT_SECONDS`.
4. A failure or stall of one camera affects only its own thread; other cameras keep recording.
5. Empty 0-byte files left by failed launches are removed; non-empty partial segments are kept.
6. A camera directory deleted while `mamoru` is running is recreated before the next segment. If `RECORDINGS_DIR` itself disappears, recording pauses until that directory exists again (it is not recreated automatically, in case it is an unmounted volume).

### Recordings Size Limit

- A dedicated monitor checks the total size of regular files under `RECORDINGS_DIR` every second.
- When the configured limit is exceeded, `mamoru` deletes completed `.mov` recordings (and any existing `.mp4` or `.mkv` recordings) from oldest to newest until the directory is within the limit.
- A recording currently being written is never deleted. If active recordings alone exceed the limit, they are finalized and recording pauses until cleanup brings the directory back under the limit.
- Other files count toward the limit but are not deleted; if they keep the directory over limit, remove them or increase the limit.
- Set `RECORDINGS_MAX_SIZE_MB=0` to disable size management.

### Optional Rsync Backup

- Set `BACKUP_DESTINATION` to an rsync destination ending with `/`, for example `backup@192.168.1.100:/srv/mamoru/`. Values without a trailing `/` are rejected at startup.
- Before using an SSH destination, configure key-based SSH authentication for the account running `mamoru` so `rsync` never prompts for a password. Create a key if needed with `ssh-keygen -t ed25519`, copy it with `ssh-copy-id backup@192.168.1.100`, and verify with `ssh backup@192.168.1.100 true`.
- `rsync` must be available in `PATH` when `BACKUP_DESTINATION` is set; `mamoru` exits with an error at startup otherwise.
- After every finalized segment closes (normal completion, graceful close, or quota pause), `mamoru` requests `rsync -a <RECORDINGS_DIR> <BACKUP_DESTINATION>`. Syncing the whole directory lets rsync decide incrementally which files still need transfer instead of forcing a per-segment upload.
- Backups run asynchronously in a single background worker, so slow `rsync` transfers never block FFmpeg from starting the next segment. Only one `rsync` runs at a time across all cameras.
- If another segment finishes while an `rsync` is still running, the request is marked pending rather than starting a second concurrent process. When the current `rsync` finishes, one follow-up sync runs to bring the destination up to date; multiple completions during the same run collapse into that single follow-up, keeping the queue bounded.
- On graceful shutdown, after camera workers finish their segments, `mamoru` waits up to 30 seconds for the in-flight backup and any pending follow-up sync before exiting. If `rsync` is still running after that, it logs an error and exits instead of blocking shutdown indefinitely.
- `rsync` is invoked without `--delete`. Recordings pruned from the local directory by `RECORDINGS_MAX_SIZE_MB` therefore remain on the backup destination.
- With the default directory name, files appear under `<BACKUP_DESTINATION>/recordings/<camera-name>/`.
- Backup failures are logged and do not stop recording; there is no retry queue.
- Local directories (also ending with `/`) work as destinations as well.

### Graceful Shutdown

- On SIGINT or SIGTERM, a shared stop flag is set.
- Each camera worker sends SIGINT to its own FFmpeg process so FFmpeg finishes the current MOV and closes the file. It waits up to 15 seconds.
- Only if FFmpeg is still running does it escalate to SIGTERM (5 more seconds) and finally SIGKILL.
- The short in-progress segment is finalized and remains playable after shutdown.
- Windows caveat: graceful SIGINT forwarding has not been verified there and may not let FFmpeg finalize the active MOV cleanly.

### Credential Protection

- `mamoru`'s own logs include camera names, file names, and errors, but never RTSP URLs.
- FFmpeg's stderr is filtered before being logged: the configured normalized URL and any `rtsp://`/`rtsps://` URL are replaced with `<rtsp-url>`, preventing usernames, passwords, or query parameters from leaking through FFmpeg error messages.
- Configuration errors never echo the original value containing credentials.
- Note: the normalized RTSP URL (including credentials) is still passed to FFmpeg as a command-line argument, so users with permission to inspect process lists on the same machine may see it. This is inherent to invoking FFmpeg this way.

## Minimal Architecture

```text
mamoru.py
  ├─ Config loader       env file → Config (cameras, durations, FFmpeg args)
  ├─ Main thread         signal handling, starts/joins threads, exit status
  ├─ Quota monitor       prunes old recordings to enforce the directory size limit
  ├─ Backup worker       serializes/coalesces async rsync backups (when configured)
  └─ One thread per camera
       └─ Current FFmpeg child process (one process per segment)
            ├─ stderr reader thread (redacts and logs output)
            └─ output: recordings/<camera>/<camera>_<timestamp>.mov
```

The design is intentionally small:

- No third-party Python dependencies.
- Instead of keeping one long-lived FFmpeg process with the `segment` muxer, Python starts one time-limited FFmpeg process per segment. When the process exits, the file is closed; reconnect and restart logic both reduce to "start FFmpeg again".
- No upload queues, retries, integrity verifier, database, web UI, remote API, or daemon service. Optional backups use one background worker running serialized/coalesced `rsync -a` calls over `RECORDINGS_DIR` when `BACKUP_DESTINATION` is set; otherwise a separate program is expected to sync the output directory.
- The recordings size limit only deletes completed `.mov` and legacy `.mp4`/`.mkv` recordings; other content in `RECORDINGS_DIR` is retained.

## Tests

Run the bundled unit/integration tests (they use a fake FFmpeg binary and do not require a real camera):

```bash
python3 -m unittest discover -s tests -v
```

Coverage includes:

- env parsing, defaults, environment-variable overrides, quoting, literal handling of shell metacharacters, and no credential leaks in error messages;
- default timestamp-repair `setts` bitstream filters on video and audio, including comma escaping and agreement between built-in defaults and `env.sample`;
- constant-quality encoder arguments (`-q:v` for VideoToolbox, CRF/CQ mapping for software and hardware encoders) without average-bitrate options, plus `VIDEO_QUALITY` validation;
- percent-encoding of special characters in credentials (`@`, `*`, `:`, spaces, `!`, `$`) while preserving existing `%HH` escapes;
- log redaction for configured and arbitrary RTSP URLs with credentials;
- file names containing the camera identifier and timestamp, with collision avoidance;
- oldest-recording cleanup, active-file protection, and unlimited-size mode;
- automatic restart after an unexpected FFmpeg exit, plus stderr redaction;
- encoder fallback classification (encoder-context and initialization errors only) and recovery when a camera directory is removed;
- SIGTERM graceful shutdown with the current segment finalized and the process exiting cleanly;
- backup worker survival after unexpected exceptions and bounded shutdown wait;
- the recordings limit being reached during an active segment: the current segment is finalized, recording pauses, and resumes after cleanup.

The implementation was also verified end-to-end with real components (Python 3.14.11, FFmpeg 9.1, MediaMTX v1.23.0 as a local RTSP server publishing a test H.264+AAC stream):

- Multiple cameras recording with `SEGMENT_SECONDS=4` produced continuous independent segments; `ffprobe` recognized H.264/AAC and reported valid durations.
- Timed segmentation: each finished segment closed before the next segment started, with increasing start timestamps.
- Camera disconnect and recovery: stopping the publisher made FFmpeg exit and `mamoru` retried automatically; after restarting the publisher, new playable segments appeared, and the partial segment before the disconnect remained playable.
- Graceful stop: SIGINT and SIGTERM both exited cleanly (code 0) in about one second, with the in-progress segment finalized and readable by `ffprobe`.
- Credentials: connection failures with a username/password URL logged only `<rtsp-url>` and never the password. Raw `@`/`*` credentials and percent-encoded credentials both authenticated successfully against MediaMTX.
- Timestamp repair: repeated parallel recordings from the real test RTSP stream produced valid, decodable segments with zero `Timestamps are unset in a packet` warnings.

To test with a real camera:

```bash
cp env.sample env
# Edit CAMERA lines in env
./mamoru.py
# In another terminal, verify a recording is playable:
ffprobe recordings/camera-01/*.mov
```

## Limitations

- Each camera keeps one FFmpeg process running while recording. This is not a persistent background service; stopping the process/terminal stops recording.
- Segment boundaries use FFmpeg's `-t`, and each segment reconnects to RTSP, so there can be a short gap between segments.
- There is no multi-instance coordination; quota accounting is scoped to one `mamoru` process, so do not run multiple instances writing to the same camera directory.
