# 杭电智慧课堂操作与排障速查

## 首次登录与播放设置
1. 运行 `hdu_capture.py launch --wait` 打开隔离浏览器（默认 `1920×1080`，不影响日常 Edge/Chrome）。
2. 在弹窗中用手机钉钉扫码登录杭电统一身份认证平台，停留在首页 `#/home` 或点开课程播放页 `#/play-center`。
3. 采集时默认自动完成并核验 3 项设置：
   - **声道**：`教师1`（`PPT` 声道通常无讲课人声）。
   - **画面布局**：`双屏 + 并排分屏 + 关闭流畅模式`（若某教室确实只有 1 路视频，记录 `layout_degraded=single_video_only` 后继续）。
   - **倍速**：默认 `2.0x`（语速极快、口音重或强混响老师可改选 `1.5x`）。

## 后台运行与可靠性规则（v2.4）
- **无窗口一键接管（推荐）**：传 `--handoff-headless` 自动在 `about:blank` 预装 fail-closed `setSinkId` 静音门控钩子后再跳转播放页，路由失败或设备缺失时保持静音并暂停，不会泄露到耳机。
- **多虚拟声卡并发**：推荐 `--parallel 2` 或 `--parallel 3`（实测稳定且避免高并发 CDN 缓冲卡顿）。父进程为每个工人独占分配空闲虚拟声卡，子进程启用 `--strict-sink` 禁止跨卡回退。
- **单节选课校验**：数字节次（如 `--session S39`）在 HDU 页面默认走选课核验；若要录制当前已打开页面片段，显式传 `--current-page`。
- **版本化落盘**：新录制写入 `sessions/<课程>/<节次>/runs/<run_id>/`，仅在校验通过时原子更新 `current.json`，失败重录不会覆盖旧版本；旧平铺目录视为只读 `legacy`。
- **可见窗口模式**：可把窗口挡在其他软件后面，**不要点最小化 `—`**。

## 离线体检、回听与常见问题排查
- **离线体检（只读）**：`hdu_capture.py audit --course-dir <课程目录> --report-dir <新目录> --deep-audio`
- **精确回听页**：`hdu_capture.py timeline --session-dir <节次目录> --out-dir <输出目录>`
- **讲义与证据质检**：`hdu_capture.py check-notes --target-dir <讲义目录> --source-root <sessions目录>`
- **`SILENCE_GUARD_TRIGGERED` / 静音告警**：查看 `manifest.json` 的 `audio.silence_spans` 区分上下课空窗与课中断音；检查声道是否误停在 `PPT` 或 `sink_state.lastError` 是否报错。**严禁**通过修改 Windows 系统音量合成器或默认设备绕过故障。
- **`visual_mode = fallback_v3`**：v2.4 在 CDP 模式下不再把正常播放的静态 PPT 误判为冻结；若仍触发，查看 `visual_anomalies` 对应时段核查窗口是否被最小化或源视频中断。
- **`stalled_buffering` / `sink_error` / `video_not_ready`**：v2.4 会自动返回非零退出码并保留历史版本，排查校园网/登录态后重跑 `--resume` 即可。
