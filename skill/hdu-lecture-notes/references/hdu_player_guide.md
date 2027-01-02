# 杭电智慧课堂操作与排障

## 浏览器与媒体请求

1. 先检查项目浏览器的登录状态。已有会话直接复用，未运行时用 `hdu_capture.py launch`。需要验证时请用户在可见窗口完成。只有在独立终端等待浏览器退出时才加 `--wait`。`--handoff-headless` 会关闭所连接的有界面浏览器并切换到无窗口模式，使用前核对是项目实例。
2. 用 `--auto-open-course` 从课程首页打开目标课，确认课名、实际选中的节次和媒体时长。`--current-page` 使用当前页面并以传入节次命名，实课回归要验证选课时省略该参数。
3. 可在已授权的课程页通过开发者工具抓包或用 CDP Network 检查请求。`fetch` 当前通过 `get_media_sources()` 读取 `video.currentSrc` 或 `video.src`。需要调查双路、分段或异常流量时，核对媒体类型、Range、状态码、Content-Range 和实际响应体大小。排障记录中省略请求凭据、完整链接和原始请求头。

## 选择提取模式

- `fetch --stream-mode sparse` 默认解析远程 `moov`，试读双路内容，提取选定的 AAC 音轨和采样的 H.264 关键帧。默认 `--download-workers 2 --ppt-interval 6 --max-bb-frames 75`。遇到 `SparseUnsupportedError` 会尝试 `smart`。其他错误查看本次日志和 `attempt.json`。
- `smart` 在双路大小已知时按画面评分识别课件流，同分时优先选小流。音频探测通过后下载课件流并尝试补取另一路的板书，否则可能下载两路。`ppt-only` 在双路大小已知时只下载识别出的课件流，未确认大小时可能下载两路。检查实际内容，避免把小流固定当成 PPT。
- `both` 取完整视频。`--keep-videos` 会让程序转为完整下载，处理成功后将文件保留在本次输出的 `videos/`。本地文件可直接 `ingest`。
- `--audio-source auto` 根据可用音轨和响度探测选择音源。`--channel` 控制播放器界面声道。两者分开核对。若声音不清，先回听比较，再用 `--audio-source ppt` 或 `teacher` 指定可用音轨。
- `non_direct_mp4_stream` 表示当前入口收到 `blob:`、HLS 等非直连地址。`no_video_src` 表示未找到媒体源。检查登录、选课、加载进度与实际请求，按情况导入本地 MP4 或使用获准的录制方式。`fetch` 不会自动启动 `record`。

## 录制播放过程

- `record` 默认请求“教师1”、双屏和 2.0 倍速，按页面实际支持和听感调整。若只检测到一路，查看 `layout_degraded`。截图录制时保持可见窗口展开，或使用 CDP 截图。
- 虚拟声卡用于环回录音。无虚拟声卡时 `launch` 仅温和提示，不影响 `fetch`；只有 `record` 需要虚拟声卡。并发录制按空闲设备分配独立进程，子进程用 `--strict-sink` 固定设备。
- 录制时 `setSinkId` 路由失败应保持静音并暂停。遇到 `SILENCE_GUARD_TRIGGERED`、`sink_error` 或静音告警，检查 `audio.silence_spans`、播放器声道和 `sink_state.lastError`，保留 Windows 系统音量及默认设备设置。
- 遇到 `fallback_v3`，查看 `visual_anomalies` 并核查对应画面。遇到 `stalled_buffering` 或 `video_not_ready`，检查网络、选课状态和播放器就绪情况后再重试。

## 实课回归与离线复核

默认使用《光波导原理与器件》S01 整节。每次新建 `pilot_*/`，省略 `--resume`。核对本次 `runs/<run_id>/` 的清单和音频，确认 `current.json` 指向哪次运行。基线内容有变时重新记录，按时间和标题匹配课件。

- 开头、中间、结尾分别抽听。对照约 01:45、23:20、45:00 的原声和画面，检查音频起止时间及异常空白。
- 检查 21:54–23:24 的工艺步骤和完整剖面图，以及 30:25–30:37 的黑屏与菜单。对照基线第 65 张“导波光学系统优点”和约 44:04.79 的无遮挡画面。新版序号可能变化。
- 比较同一口径的媒体响应体字节数、原视频总大小、请求次数、落盘大小、耗时与峰值内存。说明是否转成完整下载，以及是否另计浏览器和 FFmpeg。记录漏页、误选帧和无法确认的区间。
- `audit --deep-audio` 检查素材，`timeline` 生成时间轴与回听页，`read-plan` 生成分窗计划。笔记完成后可运行 `check-notes --target-dir <讲义目录> --source-root <材料根目录>`。
