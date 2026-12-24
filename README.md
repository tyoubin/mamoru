# mamoru — 轻量级按需 RTSP 录像器

`mamoru` 是一个单进程、按需启动的 RTSP 分段录像程序。它直接调用系统的 FFmpeg，以 stream copy 方式把摄像头画面写入本地目录，不重新编码、不做上传、不需要数据库或后台服务。使用 `Ctrl-C` 或因任何原因停止时，会先让 FFmpeg 正常结束当前分段，再退出进程。

## 依赖

- Python 3.8+（仅使用标准库）
- FFmpeg（已包含 RTSP demuxer；程序默认使用 PATH 中的 `ffmpeg`）

## 快速开始

```bash
cp env.sample env
# 编辑 env，至少填写一到多行 CAMERA=名称=rtsp://...
./mamoru.py
```

无参数启动时：

1. 优先读取当前目录的 `env` 文件，不存在时再读取当前目录的 `.env`。
2. 默认在当前目录下创建 `recordings/<摄像头名称>/` 并写入录像（可通过 `RECORDINGS_DIR` 修改）。
3. 按 `SEGMENT_SECONDS` 定时结束当前分段并开始下一段。

也可以显式指定配置文件：

```bash
./mamoru.py --config /path/to/env
# 或
python3 mamoru.py -c /path/to/env
```

停止录像：按 `Ctrl-C`（SIGINT），或向进程发送 SIGTERM：

```bash
kill -TERM <mamoru_pid>
```

程序收到信号后通知当前 FFmpeg 正常收尾并关闭当前文件，然后退出；不会直接杀死 FFmpeg。

查看帮助：

```bash
./mamoru.py --help
```

## 录像目录与文件

```text
recordings/
  camera-01/
    camera-01_20261224_080000.mkv
    camera-01_20261224_080500.mkv
  camera-02/
    camera-02_20261224_080000.mkv
```

- 每个摄像头有独立子目录。
- 文件名为 `<摄像头名称>_YYYYMMDD_HHMMSS.mkv`（本地时间，包含摄像头标识和分段开始时间）。
- 如果同一秒内出现同名文件（例如断线后快速重试），会追加 `_1`、`_2` 等后缀，绝不覆盖已有文件。
- 每段由独立的 FFmpeg 进程写入：上一段进程退出并关闭文件后，才启动下一段，因此不存在多个 FFmpeg 同时写同一个文件的情况。
- 分段之间会重新建立 RTSP 连接，可能有短暂的衔接间隙；换来的是每段独立可播放、单个摄像头故障隔离和简单的重连逻辑。

### 为什么默认使用 MKV

默认容器选择 Matroska（`.mkv`）：

- RTSP 常见 H.264/H.265/AAC 都能直接 stream copy 进 MKV，兼容性好。
- MKV 是面向流式写入的容器，不依赖文件末尾的全局索引；即使进程被强制终止，已写入的簇通常仍可播放，恢复工具也容易处理。
- 普通 MP4 在录像结束前不会写入 `moov` 索引，异常中断时文件很可能无法播放；fragmented MP4（`-movflags +frag_keyframe+empty_moov`）虽然可缓解，但兼容性和工具链不如 MKV 通用，因此不作为默认格式。
- 正常停止或分段结束时，FFmpeg 会收到 SIGINT 完成收尾，分段文件独立且可正常播放。异常中断时已完成的分段也不会被后续录像改动。

## 配置文件（env）

配置格式为每行一个 `KEY=VALUE`，支持 `#` 注释、空行、行首 `export ` 和整体用单/双引号包裹的值。相对路径以启动命令所在目录为基准。

| 配置项 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `CAMERA` | 是 | — | 可重复多行，格式 `CAMERA=摄像头名称=RTSP URL`。名称仅允许字母、数字、`.`、`_`、`-`，最长 64 字符。 |
| `RECORDINGS_DIR` | 否 | `./recordings` | 录像输出根目录。 |
| `SEGMENT_SECONDS` | 否 | `300` | 每段时长（秒），正整数，默认 5 分钟。 |
| `RECONNECT_SECONDS` | 否 | `3` | FFmpeg 异常退出或断线后的重连间隔（秒）。 |
| `DISK_MIN_FREE_MB` | 否 | `500` | 剩余磁盘空间低于该值（MiB）时发出警告并暂停写入，空间恢复后自动继续。 |
| `FFMPEG_BIN` | 否 | `ffmpeg` | FFmpeg 可执行文件路径或命令名。 |
| `FFMPEG_INPUT_ARGS` | 否 | `-rtsp_transport tcp -timeout 10000000` | 放在 `-i` 之前的 FFmpeg 参数。`-timeout` 单位为微秒。 |
| `FFMPEG_OUTPUT_ARGS` | 否 | `-c copy -map 0:v? -map 0:a? -avoid_negative_ts make_zero` | 放在输入之后、输出文件之前的 FFmpeg 参数。默认 stream copy。 |

完整示例见 [`env.sample`](env.sample)。

说明：

- `CAMERA` 行只能来自 env 配置文件；其他标量配置项如果同时存在同名进程环境变量，进程环境变量优先。
- URL 中可以包含 `?`、`&`、`%40` 等字符，程序只按第一个 `=` 分隔名称和 URL。如果值包含空格等特殊字符，可用双引号包住整个值。
- 在支持 `-stimeout` 而不是 `-timeout` 的旧版 FFmpeg 上，可自行调整 `FFMPEG_INPUT_ARGS`。
- 修改 `FFMPEG_OUTPUT_ARGS` 可改变码流处理方式，但程序输出扩展名固定为 `.mkv`，请保持容器为 Matroska（或至少明确知道自己在做什么）。

## 运行行为

### 分段与重连

每个摄像头由一个独立线程监督：

1. 生成新的分段文件名，启动一个 FFmpeg 进程：`-i <RTSP URL> -t <SEGMENT_SECONDS> ... <输出文件>`。
2. 如果 FFmpeg 正常结束（`-t` 到时或流正常结束），立即开始下一段。
3. 如果 FFmpeg 异常退出（断线、网络超时、摄像头重启等），记录错误并在 `RECONNECT_SECONDS` 后自动重试。
4. 单个摄像头的失败、卡顿或重试只影响它自己的线程，其他摄像头继续录像。
5. FFmpeg 启动失败产生的 0 字节空文件会被清理；非空分段会保留。

### 磁盘空间保护

- 独立监控线程每秒检查一次录像目录所在文件系统的剩余空间。
- 低于 `DISK_MIN_FREE_MB` 时：打印一次警告，等待当前分段优雅收尾并停止写入，不再启动新分段；空间恢复后打印恢复日志并自动继续录像。
- 启动时如果空间已经不足，也不会启动 FFmpeg。
- 阈值应留出至少一个检查周期内 FFmpeg 可能写入的空间余量。

### 优雅停止

- 收到 SIGINT 或 SIGTERM 后，设置全局停止标志。
- 每个摄像头线程向自己的 FFmpeg 发送 SIGINT，让 FFmpeg 写完当前 MKV 并关闭文件；等待最多 15 秒。
- 若 FFmpeg 仍未退出，才依次升级为 SIGTERM（最多再等 5 秒）和 SIGKILL 兜底。
- 停止后当前正在录制的短分段也是完整、可播放的文件。

### 凭据保护

- 程序自身日志只打印摄像头名称、文件名和错误信息，从不打印 RTSP URL。
- FFmpeg 的 stderr 会经过过滤：配置中的完整 URL 以及所有 `rtsp://`/`rtsps://` 地址都会在写入日志前替换为 `<rtsp-url>`，避免错误信息泄露用户名、密码或查询参数。
- 配置错误信息也不会回显包含凭据的原始值。
- 注意：RTSP URL（包括凭据）仍会作为 FFmpeg 的命令行参数传递，同机有权限查看进程列表的用户可以看到；这是 FFmpeg 调用方式决定的。

## 最小架构

```text
mamoru.py
  ├─ 配置解析        env 文件 → Config（摄像头、时长、FFmpeg 参数等）
  ├─ 主线程         信号处理、启动/等待各线程、汇总退出
  ├─ 磁盘监控线程   每秒检查剩余空间，维护 low-disk 事件
  └─ 每个摄像头一个线程
       └─ 当前 FFmpeg 子进程（一段一个进程）
            ├─ stderr 读取线程（脱敏后写入日志）
            └─ 输出 recordings/<camera>/<camera>_<time>.mkv
```

设计刻意保持简单：

- 不引入第三方 Python 依赖。
- 不使用 FFmpeg 的 `segment` muxer 做长时间单进程分段，而是让 Python 每次启动一个限时 FFmpeg 进程；进程退出即文件关闭，重连和重启逻辑统一为“进程退出后重新启动”。
- 不实现上传、复制队列、重试上传、完整性校验、数据库、Web UI、远程 API 或常驻守护服务。同步目录由外部程序负责。
- 不自动删除旧录像。

## 测试

运行自带的单元/集成测试（使用测试用假 FFmpeg，不需要真实摄像头）：

```bash
python3 -m unittest discover -s tests -v
```

覆盖内容：

- env 配置解析、默认值、环境变量覆盖、错误路径不回显凭据；
- 日志脱敏（完整 URL 与任意含凭据 RTSP URL）；
- 文件名包含摄像头标识与时间、避免覆盖；
- 磁盘空间不足告警、恢复、磁盘检查异常；
- 假 FFmpeg 模拟异常退出后的自动重启、stderr 脱敏；
- SIGTERM 下当前分段收尾完成、进程优雅退出；
- 录像过程中磁盘不足时结束当前分段、暂停，恢复后继续，且前后分段均完整关闭。

另外已用真实组件做过本地端到端验证（Python 3.14.11、FFmpeg 9.1、MediaMTX v1.23.0 作为本地 RTSP 服务器、FFmpeg 发布 H.264+AAC 测试流）：

- 多摄像头正常录像：`SEGMENT_SECONDS=4` 时按时间连续生成独立分段，`ffprobe` 均识别到 H.264/AAC 且可读取时长（约 4.0 秒/段）。
- 定时分段：上一段结束后启动下一段，文件时间戳递增。
- 摄像头断线与恢复：停止发布端后 FFmpeg 退出、程序自动重试；恢复发布后重新产生可播放分段，断线前的部分分段也可播放。
- 优雅停止：SIGINT 和 SIGTERM 下均在约 1 秒内退出（退出码 0），正在录制的分段被正确封口，`ffprobe` 可正常读取。
- 凭据：带用户名密码的 URL 在连接失败时，日志中只出现 `<rtsp-url>`，未出现密码。

手动连接真实摄像头时，只需：

```bash
cp env.sample env
# 修改 env 中的 CAMERA 行
./mamoru.py
# 另一个终端验证录像可播放
ffprobe recordings/camera-01/*.mkv
```

## 限制

- 每个摄像头在需要时持续运行一个 FFmpeg 进程；不是常驻后台服务，退出终端/进程即停止录像。
- 分段边界基于 FFmpeg 的 `-t`，每段都会重新建立 RTSP 会话，段间可能有短间隙。
- 不包含磁盘清理策略，达到 `DISK_MIN_FREE_MB` 时只会暂停写入并等待外部清理空间。
- 不做主从/多实例协调，请勿让多个 `mamoru` 实例写入同一摄像头目录。
