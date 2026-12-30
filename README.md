# hdu-lecture-notes

[![CI](https://github.com/danzeyanan/hdu-lecture-notes/actions/workflows/ci.yml/badge.svg)](https://github.com/danzeyanan/hdu-lecture-notes/actions/workflows/ci.yml)

把[杭州电子科技大学智慧课堂](https://course.hdu.edu.cn/)的回放整理成音频、课件、板书和复习笔记。在线回放优先用 `fetch`，本地已有 MP4 直接用 `ingest`。需要录制播放过程时用 `record`。

| 命令 | 工作方式 | 适用场景 |
| --- | --- | --- |
| `fetch` | 从已登录的项目浏览器读取媒体地址，默认按 HTTP Range 取索引、探测数据、选定音轨和采样关键帧 | 在线整理单节或批量复习材料 |
| `ingest` | 用 FFmpeg 处理一到两路本地 MP4，提取音频并生成课件和板书 | 已有原视频或需要离线复测 |
| `record` | 在专用浏览器播放，使用虚拟声卡与窗口截图或 CDP 截图 | 允许录制且无法直接处理 MP4 的回放 |

## 如何核算稀疏采集的流量

`sparse` 跳过不需要的字节，不会生成一份缩小的连续视频。节省比例取决于音轨大小、关键帧分布、采样间隔和服务器响应。核算时把实际读取的媒体响应体字节数和原始各路 MP4 总大小比较，另列浏览器预加载、重试和额外抽检。落盘的 MP3、PNG、拼图大小另算。

采样可能错过短暂的翻页、动画和红笔批注。输出时间轴按原速建立，复测时要核对音频实际覆盖范围和音画偏差。传输量低或进程成功退出都不能单独证明材料完整。

## 调试与数据保护

- 在已授权的课程页可用 Chrome 开发者工具抓包、用 CDP Network 检查媒体请求、读取 `video.currentSrc`、核对 Range 响应并按需下载 MP4。沿用正常登录和课程验证。
- 用项目的 `browser_profile/` 保留登录状态。保持日常浏览器配置、系统音量、默认设备和注册表原样。排障只分享脱敏后的状态码、字节数和时长等信息，避免导出带登录信息的请求、签名地址或原始网络日志。
- 课程素材、个人笔记和浏览器数据留在本机。实测用新的 `pilot_*/` 目录，与已有 `sessions/` 分开。

## 环境

- Python 3.11+。`audit`、`timeline`、`read-plan` 和 `check-notes` 可在 Windows 或 WSL 中运行。基础离线检查只需 Python 标准库。
- 把 `ffmpeg` 和 `ffprobe` 放在 `PATH` 中，供 MP4 提取、编码和音频深度检查使用。
- 在线操作使用 Windows 上的专用 Chrome 或 Edge。`fetch` 从媒体文件提取音频，`ingest` 无需浏览器。当前 `launch` 启动时仍会查找空闲虚拟声卡，`record` 需要虚拟声卡做环回录音。

## 安装

```powershell
git clone https://github.com/danzeyanan/hdu-lecture-notes.git
cd hdu-lecture-notes
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## 快速上手

### 1. 复用或启动项目浏览器

已有登录会话可直接使用。需要启动时，在单独终端运行 `launch --wait`，按页面提示登录。`status` 可查看浏览器与虚拟声卡状态。

```powershell
.\.venv\Scripts\python.exe .\hdu_capture.py status
.\.venv\Scripts\python.exe .\hdu_capture.py launch --wait
```

### 2. 在线采集与实课回归

默认实测《光波导原理与器件》S01。先核对课程和选中节次，再检查整节音频、漏页和批注。下面的命令从课程首页打开目标课，切换到无窗口模式，结果单独保存。

```powershell
$root = Join-Path $PWD ('pilot_waveguide_' + [guid]::NewGuid().ToString('N'))
.\.venv\Scripts\python.exe .\hdu_capture.py fetch `
  --course "光波导原理与器件" --session S01 --out-root $root `
  --auto-open-course --handoff-headless
```

| `--stream-mode` | 实际行为 |
| --- | --- |
| `sparse`（默认） | 解析 MP4 索引，按范围提取音轨和关键帧。默认 2 个下载任务并发，课件目标间隔 6 秒，板书候选上限 75 张。捕获 `SparseUnsupportedError` 时转 `smart` |
| `smart` | 双路大小已知时按画面评分识别课件流，同分时优先选小流。音频探测通过后下载课件流并尝试补板书，否则可能下载双路 |
| `ppt-only` | 双路大小已知时只下载识别出的课件流，评分相同时优先选小流。大小未知时可能下载双路 |
| `both` | 下载选中的完整视频。加 `--keep-videos` 后在成功时保留原文件，该选项也会让其他模式走整包下载 |

发现 `blob:` 或 HLS 等非直连地址时，当前 `fetch` 会报告失败。可检查媒体请求和实际格式，再选择本地导入或允许的播放录制。批量整理时可用 `--sessions "1-28" --resume` 替换单节参数，按实际节次调整范围。测速用新目录，避免复用旧结果。

### 3. 本地 MP4 导入

```powershell
.\.venv\Scripts\python.exe .\hdu_capture.py ingest `
  --course "示例课程" --session S01 `
  --ppt-video ".\ppt.mp4" --teacher-video ".\teacher.mp4"
```

可传一次或两次 `--video` 自动分类。默认保留本地源文件，`--delete-source-videos` 会在处理成功后删除输入文件。`--audio-source auto` 依据音轨和响度样本选择音源，必要时用 `ppt` 或 `teacher` 指定并回听。

### 4. 后台录制播放过程

```powershell
.\.venv\Scripts\python.exe .\hdu_capture.py record `
  --course "示例课程" --session S01 --speed 2.0 --auto-open-course --handoff-headless
```

`record` 默认核对数字节次。录当前页片段可传 `--current-page`。多节并发使用 `--sessions` 与 `--parallel`，根据空闲虚拟声卡数量分配独立进程。若音频路由失败，检查项目浏览器和设备状态。

三条路径默认写入 `sessions/<课程>/<节次>/runs/<run_id>/`，`current.json` 记录当前版本。`--out-root` 可更换根目录。复核时同时查看本次运行的清单与音频，旧版本指针可能指向其他运行。

### 5. 离线体检、回听页、读窗与讲义质检

下例沿用第 2 步的实测目录。生成笔记后，把最后一条命令的目标目录换成笔记所在目录。
```powershell
$courseDir = Join-Path $root '光波导原理与器件'
$sessionDir = Join-Path $courseDir 'S01'
.\.venv\Scripts\python.exe .\hdu_capture.py audit --course-dir $courseDir --report-dir (Join-Path $root 'audit') --deep-audio
.\.venv\Scripts\python.exe .\hdu_capture.py timeline --session-dir $sessionDir --out-dir (Join-Path $root 'timeline')
.\.venv\Scripts\python.exe .\hdu_capture.py read-plan --session-dir $sessionDir --out-dir (Join-Path $root 'plan') --deep-audio
.\.venv\Scripts\python.exe .\hdu_capture.py check-notes --target-dir (Join-Path $root 'notes') --source-root $root
```

## 配套 AI 复习 Skill

仓库唯一维护源：[skill/hdu-lecture-notes/SKILL.md](skill/hdu-lecture-notes/SKILL.md)（配合 [hdu_player_guide.md](skill/hdu-lecture-notes/references/hdu_player_guide.md) 与 [notes_generation_prompt.md](skill/hdu-lecture-notes/references/notes_generation_prompt.md)）。

默认整理为每门课 2–3 页速查卡，包含范围、公式、典型解法和扣分点。根据 `read_plan.json` 分段核对原声与图片，保留考试范围的限定条件。按需使用 `timeline` 生成回听页，用 `check-notes` 检查引用与证据。

## 运行自动化测试

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```
设置 `CI=true` 可跳过依赖本机设备的测试。报告中分开列出通过、失败与跳过项。实课单独验证。

## 目录结构

```text
hdu_capture.py              # 统一 CLI（fetch/ingest 主路线 + record 兜底 + 离线命令）
core/mp4_sparse.py          # MP4 索引解析、按范围提取音轨与采样关键帧
core/video_ingest.py        # v3.0 原画质双路 MP4 导入、音轨择优与单/多连接 Range 下载器
core/timeline.py            # 分段双时间插值、覆盖率并集与离线 review.html
core/audit.py               # 只读旧课体检、路径防越界与离线代表帧筛选
core/capture_state.py       # 纯 Python 卡顿状态机、独占声卡分配与版本化落盘
core/notes_check.py         # read_plan 生成与 check-notes 证据/断言质检器
audio/loopback_recorder.py  # 单设备 WASAPI 环回 + 丢帧/异步 stderr/退出码/静音区间
browser/cdp_bridge.py       # 零依赖 WebSocket CDP 桥 + 静音拉取辅助 + fail-closed setSinkId
vision/win32_capture.py     # PrintWindow 与健康监控（CDP 静态 PPT 不误判）
vision/slide_dedup.py       # 双门控去重、已采样红笔检测、OSD 掩码与源分类
vision/blackboard.py        # 自适应黑板 ROI + 时序中值缓存 + 粉笔增强
vision/contact_sheet.py     # 3x2 / 2x2 原尺寸时间戳联系图拼接
tests/test_pipeline.py      # 采集/视觉/并发 E2E 测试
tests/test_v24_suite.py     # v2.4 可靠性/回听/体检/质检/B1 拦截测试
tests/test_v30_mp4_ingest.py # v3.0/v3.1 MP4 导入/并发 Range/稀疏拆包/E2E 测试
skill/hdu-lecture-notes/    # 配套 Agent Skill 规范、操作手册与讲义提示词
```

## 工程规范与变更记录

- 开发与实测说明：[AGENTS.md](AGENTS.md)
- 版本变更记录：[CHANGELOG.md](CHANGELOG.md)

## License

[MIT](LICENSE)
