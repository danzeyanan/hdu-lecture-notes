---
name: hdu-lecture-notes
description: 在杭电智慧课堂（course.hdu.edu.cn）用专用浏览器检查媒体请求、按 HTTP Range 提取回放，或导入本地 MP4、录制播放过程。核对课件、板书和原声，生成复习笔记或考点速查卡。也用于离线审计和光波导 S01 实课回归。
---

# 杭电智慧课堂采集与复习笔记

工具目录为 `<PROJECT_DIR>`。仓库版安装时将路径占位符换成本机项目目录。按任务选用下方步骤。已有材料可从离线核查开始。

## 在线调试与数据保存

- 在已授权课程页可以用专用 Chrome 抓包、通过 CDP Network 检查请求、读取 `video.currentSrc`、验证 Range 响应并按需下载原视频。沿用正常登录和课程验证。诊断时记录状态码、大小、耗时和错误类型，日志与报告中省去凭据和签名地址。
- 使用项目浏览器配置 `browser_profile/`，保留日常浏览器和 Windows 系统音频设置。将实课测试、审计和样稿写入独立目录，保留已有录音、原图与笔记。
- 实课回归默认选《光波导原理与器件》S01，核对实际课名和选中节次。用新建的 `pilot_*/` 完整跑一节，与 `sessions/` 分开。若本次无法访问 S01，标明原因，先完成离线验证。具体核查点见[操作与排障](references/hdu_player_guide.md)。

## 1. 复用或启动项目浏览器

在 PowerShell 设置路径。已有可用的项目浏览器会话时直接复用。

```powershell
Set-Location -LiteralPath '<PROJECT_DIR>'
$python = '.\.venv\Scripts\python.exe'
& $python .\hdu_capture.py status
```

需要启动浏览器时，在项目目录的独立常驻终端执行下列命令。按页面提示完成必要的登录验证。`launch --wait` 会占用当前终端，后续命令在前面设置过 `$python` 的终端运行。

```powershell
.\.venv\Scripts\python.exe .\hdu_capture.py launch --wait
```

## 2. 选择采集方式

### 在线 MP4

`fetch` 默认使用 `sparse`，并发 2，课件目标间隔 6 秒，板书候选上限 75 张。下面是实课回归示例，从已登录的课程首页开始。

```powershell
$course = '光波导原理与器件'
$root = Join-Path $PWD ('pilot_waveguide_' + [guid]::NewGuid().ToString('N'))
& $python .\hdu_capture.py fetch `
  --course $course --session S01 --out-root $root --auto-open-course --handoff-headless
if ($LASTEXITCODE -ne 0) { throw '本次采集失败，检查选课、请求及音轨' }
$courseDir = Join-Path $root $course
$sessionDir = Join-Path $courseDir 'S01'
```

普通批量整理可用 `--sessions '1-28' --resume` 替换单节参数，按实际课表调整。保留整包视频时用 `--stream-mode both --keep-videos`。核对本次音频、图片和清单后再判断是否完整。

### 本地 MP4

```powershell
& $python .\hdu_capture.py ingest `
  --course '<课程名>' --session '<节次ID>' `
  --ppt-video '<PPT.mp4>' --teacher-video '<教师.mp4>'
```

传一次或两次 `--video` 可自动判断画面类型。默认保留源文件。

### 录制播放过程

如需录制且课程允许，可使用 `record`。并发录制按空闲虚拟声卡数量分配进程。

```powershell
& $python .\hdu_capture.py record `
  --course '<课程名>' --session '<节次ID>' --speed 2.0 --auto-open-course --handoff-headless
```

## 3. 离线核查

以下命令沿用 S01 示例的路径。对已有课程，分别设置材料目录 `$courseDir`、节次目录 `$sessionDir` 与独立输出目录 `$root`。深度音频检查需要 FFmpeg。

```powershell
& $python .\hdu_capture.py audit --course-dir $courseDir --report-dir (Join-Path $root 'audit') --deep-audio
& $python .\hdu_capture.py read-plan --session-dir $sessionDir --out-dir (Join-Path $root 'plan') --deep-audio
# 需要定位时间或回听时生成时间轴和回听页
& $python .\hdu_capture.py timeline --session-dir $sessionDir --out-dir (Join-Path $root 'timeline')
```

## 4. 核对证据与写笔记

1. 先看 `read_plan.json`，按当前工具实际能读取的长度分窗听音频。记录已读和未覆盖区间，核对回听时间时查 `timeline.json`。注意音频静音、播放器回退和课件尾段缺声。
2. 从 `representative_slides` 和拼图定位原图，公式、撇号、分数、红笔落点逐一放大核实。看不清的内容标为待核，区分教师口述和自行补全。
3. 期末复习可先看最后几节复习课，再回正课核对。考试范围、分值和勘误保留条件词。需要时记录 `evidence.jsonl` 并运行 `check-notes`。
4. 默认每门课一份 2–3 页的《考点与知识点速查卡》，按用户要求调整篇幅和形式。证据、回听页和读窗计划可单独保留。详见[笔记与证据核查](references/notes_generation_prompt.md)。
