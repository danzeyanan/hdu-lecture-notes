# 杭电智慧课堂操作与排障速查

## 首次登录与播放设置
1. 运行 `hdu_capture.py launch --wait` 打开隔离浏览器（默认 `1920×1080`，不影响日常 Edge/Chrome）。
2. 在弹窗中用手机钉钉扫码登录杭电统一身份认证平台，停留在首页 `#/home` 或点开课程播放页 `#/play-center`。
3. 采集时默认自动完成 3 项设置：
   - **声道**：`教师1`（`PPT` 声道通常无讲课人声）。
   - **画面布局**：`双屏 + 并排分屏 + 关闭流畅模式`（无画中画遮挡）。
   - **倍速**：默认 `2.0x`（47 分钟压成 23.5 分钟；双开 `--parallel 2` 等效约 `11.8 分钟/节`）。语速极快、口音重或强混响老师可改选 `1.5x`。

## 后台运行规则
- **无窗口一键接管（推荐）**：传 `--handoff-headless` 自动接管播放页并拉起 `--headless=new` + CDP `Page.captureScreenshot`（桌面上无窗口、任务栏无图标，彻底避免误点最小化）。加 `--auto-open-course` 可直接从 `#/home` 点进目标课程。
- **多虚拟声卡并发**：传 `--sessions "36-39" --parallel N --resume` 会自动按本机可用虚拟声卡数（Steam / 网易 / VB-Cable / Voicemeeter Banana）开启多无头窗口与独立 Python 子进程，避免 PortAudio 同进程多线程竞态，并跳过已完成节次。
- **可见窗口模式**：可把窗口挡在其他软件后面，**不要点最小化 `—`**（最小化会导致窗口画面销毁，触发 `fallback_v3`）。

## 常见问题排查
- **`SILENCE_GUARD_TRIGGERED`（连续 5 秒静音告警）**：检查播放器是否暂停/缓冲、声道是否误停在 `PPT`，或 `setSinkId` 是否报错。
- **`visual_mode = fallback_v3`**：常见原因是可见窗口被最小化或超过 15 秒静帧；建议改用 `--handoff-headless`。
- **运行状态检查**：`hdu_capture.py status` 可查看虚拟声卡状态、CDP 浏览器连接与最近会话。
