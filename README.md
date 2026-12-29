# hdu-lecture-notes

[![CI](https://github.com/danzeyanan/hdu-lecture-notes/actions/workflows/ci.yml/badge.svg)](https://github.com/danzeyanan/hdu-lecture-notes/actions/workflows/ci.yml)

面向 **杭州电子科技大学智慧课堂（`course.hdu.edu.cn`）** 的 Windows 11 合规后台静默录课、PPT 双门控去重、黑板粉笔增强与双声卡 **`~4×` 并发采集**工具链。

- **耳机零外漏 / 零串音**：通过隔离 Chromium + 零依赖 stdlib WebSocket CDP `setSinkId`，把播放音频定向路由到本机静默虚拟声卡（`Steam Streaming Speakers` / `网易虚拟音频设备`），不改任何 Windows 系统音频设置。
- **全隐形无头防最小化**：登录一次后支持 `--handoff-headless` 接管至 `--headless=new` + CDP `Page.captureScreenshot`，桌面零窗口、任务栏零图标。
- **多虚拟声卡并发 `--parallel N`（`4×`~`8×` 提速）**：支持 `--sessions "37-40" --parallel N`（自动匹配本机空闲虚拟声卡：`Steam Streaming Speakers` / `网易虚拟音频设备` / `VB-Cable` / `Voicemeeter Banana`），多窗口 + 多独立 Python 子进程并行录制（2 并发实测等效 **`3.95×`**、串音隔离度 `> 100 dB`），并支持 `--resume` 断点续录。
- **播放器全自动配置**：自动切换「`双屏` + 并排分屏 + 关闭流畅模式 + `教师1` 声道 + `2X` 倍速」、等待 `<video>` 与 UI 就绪后再开录（剔除冷启动转圈帧）、结束自动暂停。
- **视觉智能处理（纯 PIL + NumPy，无 OpenCV）**：
  - PPT 双门控去重 + 红笔批注聚类定稿 + `3×2` 原尺寸拼图；
  - 黑板自适应裁切 + 顶部时钟避让 + 时序中值去老师人影 + 云台平移防重影 + 电子大屏自动跳过。

## 合规声明

本项目严格遵守平台边界：
- **不**抓包、**不**拦截网络请求、**不**调用 CDP `Network.*`、**不**读取 `<video>.src`/`currentSrc` 媒体直链、**不**绕过平台下载限制或登录验证；
- **不**修改 Windows 系统音量合成器、默认设备或注册表；
- **不**触碰用户日常个人浏览器配置（全部运行在本地隔离目录 `browser_profile/`，已列入 `.gitignore`）。

仅供有合法观看权限的在校同学个人课堂复习整理使用。

## 环境要求（Windows 11）

1. **Python 3.11+**
2. **FFmpeg**（已加入 `PATH`）
3. **Google Chrome** 或 **Microsoft Edge**
4. 至少 1 张静默虚拟播放设备（推荐 `Steam Streaming Speakers`；2 并发再加 `网易虚拟音频设备`；4 并发可安装免费 `Voicemeeter Banana` 或 `VB-Cable`）

## 安装

```powershell
git clone https://github.com/danzeyanan/hdu-lecture-notes.git
cd hdu-lecture-notes
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## 快速上手

### 1. 检查虚拟声卡与浏览器状态
```powershell
.\.venv\Scripts\python.exe .\hdu_capture.py status
```

### 2. 启动隔离浏览器并完成一次钉钉扫码登录
```powershell
.\.venv\Scripts\python.exe .\hdu_capture.py launch --wait
```
扫码进入智慧课堂首页（`#/home`）或目标课程播放页（`#/play-center`）即可。

### 3. 后台静默录制

**单节（推荐隐形接管，按真实课程时长截断）：**
```powershell
.\.venv\Scripts\python.exe .\hdu_capture.py record `
  --course "数学物理方法" --session "S39" --speed 2.0 --handoff-headless
```
（测试前几分钟可加 `--max-lecture-minutes 10`。）

**多节无人值守并发连录（从 `#/home` 自动点进课程，支持 `--parallel N` 与 `--resume` 断点续录）：**
```powershell
.\.venv\Scripts\python.exe .\hdu_capture.py record `
  --course "数学物理方法" --sessions "36-39" --parallel 4 --resume `
  --auto-open-course --handoff-headless
```
（自动按本机可用虚拟声卡数上限分摊，例如 2 张声卡自动跑 2 并发，装齐 Voicemeeter Banana 凑 4 张后自动跑 4 并发。）

输出目录：`sessions/<课程名>/<节次ID>/`
- `audio.mp3`（`16 kHz` 单声道 `64 kbps`，47 分钟课 @ `2.0x` 约 `10.8 MB`）
- `slides/slide_NN.png` & `sheets/ppt_sheet_*.png`
- `blackboard/bb_NN_raw.png`、`bb_NN_enhanced.png` & `sheets/bb_sheet_*.png`
- `manifest.json`（含 `effective_speed`、`lecture_captured_sec`、`visual_mode`、`sync_points`）
- 队列模式额外生成课程级 `queue_manifest.json`

### 4. 重建拼图
```powershell
.\.venv\Scripts\python.exe .\hdu_capture.py sheets --session-dir ".\sessions\数学物理方法\S39"
```

## 配套 AI 复习 Skill 与极简期末复习策略

仓库内置可移植 Skill 说明：[skill/hdu-lecture-notes/SKILL.md](skill/hdu-lecture-notes/SKILL.md)（配合 [hdu_player_guide.md](skill/hdu-lecture-notes/references/hdu_player_guide.md)）。

与其把整学期 38 节课全录成看不完的长文，更高效的期末策略是：
1. **倒序先录最后 2–3 节**（复习课/习题课），第一时间拿到必考范围与跳过清单；
2. **结合历年真题定点补录**高频薄弱正课（通常每门课仅需 5–8 节，双开约 1 小时出头）；
3. **每门课只留 1 份 2–3 页速查卡**（按任课老师符号口径的公式表 + 核心母题 3 步模板 + 口头必考/不考清单），刷真题卡壳再按 `@MM:SS` 回查对应截屏。

## 运行自动化测试

```powershell
.\.venv\Scripts\python.exe -m unittest tests\test_pipeline.py -v
```
涵盖 10 项测试：双门控 PPT 去重、粉笔增强与 `3×2` 拼图、遮挡 `PrintWindow` E2E、无头 CDP + 播放器 UI 自动配置 E2E、黑板自适应 ROI + 时序中值去人影、虚拟声卡复用与零警告、节次队列切换、双虚拟声卡 FFT 串音隔离（`>100 dB`）、云台平移门控与电子大屏过滤、CLI `--parallel 2` 并发队列端到端验证。

## 目录结构

```text
hdu_capture.py              # 统一 CLI（launch / handoff / record / sheets / status）
audio/loopback_recorder.py  # 单设备 WASAPI 环回 + 静音保活 + ffmpeg 流式 MP3 编码
browser/cdp_bridge.py       # 零依赖 stdlib WebSocket CDP 桥 + setSinkId + 自动进课/配置
vision/win32_capture.py     # PrintWindow(PW_RENDERFULLCONTENT) 与窗口健康监控
vision/slide_dedup.py       # 双门控 PPT 去重与红笔批注聚类
vision/blackboard.py        # 自适应黑板 ROI + 云台防重影 + 时序中值 + 粉笔增强
vision/contact_sheet.py     # 3x2 / 2x2 原尺寸时间戳联系图拼接
tests/test_pipeline.py      # 10 项自动化单元与端到端测试
skill/hdu-lecture-notes/    # 配套 Agent Skill 规范与速查手册
```

## 工程规范与变更记录

- 贡献规范与合规红线：[AGENTS.md](AGENTS.md)
- 版本变更记录：[CHANGELOG.md](CHANGELOG.md)

## License

[MIT](LICENSE)
