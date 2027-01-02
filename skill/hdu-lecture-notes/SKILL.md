---
name: hdu-lecture-notes
description: 在杭电智慧课堂（course.hdu.edu.cn）用专用浏览器检查媒体请求、按 HTTP Range 提取回放，或导入本地 MP4、录制播放过程。按考试要求、历年题、作业及课件整理考点、题型和分步解答，生成期末复习讲义或速查卡。也用于离线审计和光波导 S01 实课回归。
---

# 杭电智慧课堂采集与复习笔记

工具目录为 `<PROJECT_DIR>`。仓库版安装时将路径占位符换成本机项目目录。

## 生成个人复习笔记（默认两段式原生多模态闭环）

用户说“整理《课程名》的期末复习笔记”或“把现有分批笔记合稿”时，读[讲义写法](references/notes_generation_prompt.md)与[Gemini 提示词模板](references/gemini_prompts.md)。**核心原则：笔记是给自己拿高分复习用的，不是审计报告；无伤大雅的未知/缺口绝不占正文版面。**

1. **找材料**：先看 `notes/`（分批底稿统一放 `notes/drafts/`，成品放 `notes/` 根目录）和 `sessions/<课程名>/`，连同用户提供的试卷、作业、考试说明一起看。已有分批底稿够用时直接进入第 3 步合稿，不重跑采集或重听全程。只有用户要求采集或材料缺失且已获授权时才进入下方采集流程。
2. **可选：一键打 Gemini / NotebookLM 上传包（`pack`）**：`fetch` 默认不再生成散装 `sheets/*.png` 拼图；需要上传时用 `pack --course` 自动从 `sessions/<课程名>` 导出到 `exports/<课程名>`，默认就是**精简净化 PDF 合页 + ≤9.8 MB 音频 + 跳过空教室 + `INDEX.md` 核对表**：

```powershell
Set-Location -LiteralPath '<PROJECT_DIR>'
$python = '.\.venv\Scripts\python.exe'
$course = '<课程名>'
& $python .\hdu_capture.py pack --course $course
```

3. **两段式出稿**（完整模板见 [references/gemini_prompts.md](references/gemini_prompts.md)）：
   - **第 1 段（分批底稿）**：Gemini Tasks 每次吃 4 节 `SXX_audio_24k.mp3` + 拼图，按**精简 4 块模板**写 `notes/drafts/<课程名>_Sxx-Syy_底稿.md`（主动抓取老师点名的学生错法、未改口硬错与反直觉坑，严禁凑玩具级错解；无考试要求/易错点时直接省去该标题，严禁写“待核与补图清单”、音频 dB、签到码、`【课堂原讲】`刷屏）。引用统一使用拼图左上角编号 `[Sxx|Pnn|MM:SS]`、`[Sxx|Bnn|MM:SS]` 或 `[Sxx|MM:SS]`，**绝不用 PPT 页面角落页码**。
   - **第 2 段（整科收口两件套）**：把全部分批底稿（或已有旧笔记）+ 作业/真题合稿，按**知识专题/题型**重组为 2 份 UTF-8 无 BOM 成品（**防幻觉靠不瞎编，不靠每句贴依据**：常规原理、公式、标题与速查卡 0 引用；仅在考情总表、2 级纠偏及例题 `<details>` 答案末行稀疏留回看入口；**一坑一位，宁缺毋滥**）：
     - `notes/<课程名>_期末总复习讲义.md`（`<=5%` 考情优先级总表、`>=85%` 代表题+公式与直觉、`<=10%` 易混对比表、正文 `~0%` 不确定废话；例题在 `<details><summary>看解法</summary>` 内按「主线标准解 → 可选 `**❌ 错解诊所**`（禁 `$$...$$`）→ `**✅ 1 秒自查**` → `原课回看`」排列；概念反转用正解先行 `> ⚠` 每专题封顶 1–2 条；次要材料瑕疵最多 1 个文末折叠 `<details>`）
     - `notes/<课程名>_考前速查卡.md`（1–2 页 `<=4,000` 字，0 链接、0 短标、**0 错公式/错数字**、0% 免责声明：考试红线保留原限定词 + 高频术语 + 核心公式 `边界条件｜1 秒自查` + 正向高危自查红线 Top 6–8）
4. **打包原图并检查讲义**。短标对应当前版本，已有链接按原文件打包。缺图时保留引用并报告错误。默认生成副本，加 `--in-place` 更新原讲义并清理无人引用的回听页。目录模式跳过分批底稿和速查卡的改写。

```powershell
& $python .\hdu_capture.py link-notes --course $course --in-place --bundle-assets --check
```

5. **按需清理**。默认只预览，检查清单后加 `--apply` 执行，Windows 默认移入回收站。
   - `staging` 清理临时上传包。
   - `slim` 额外清理无引用的拼图、有增强副本的原始板书、失败旧版本和测试片段。保留当前版本的原声、全部课件与增强板书。只有显式指定 `--prune-uncited` 才清理未引用且无批注的课件。
   - `archive` 回收整个课程目录。仅在用户确定不再回听时，先将回听链接换成时间标记，再预览归档。若课程目录仍有 Markdown，或任意笔记仍链接该课程文件或回听页，先处理这些引用。

```powershell
& $python .\hdu_capture.py link-notes --course $course --in-place --bundle-assets --detach-audio --check
if ($LASTEXITCODE -eq 0) {
    & $python .\hdu_capture.py clean --course $course --stage archive
}
```
6. **汇报边界分开**：真正影响复习的采集缺口（如某节无声/空录）在**聊天回复**里简短告诉用户即可，**不要**把文件清单、排查日志或长篇免责声明塞进学习笔记正文。

仅在需要快速抽样定位哪节讲什么时使用 `pack --format overview`（单节可用 `--session-dir` 替代 `--course-dir`）：

```powershell
$preview = Join-Path $env:TEMP ('hdu_' + [guid]::NewGuid().ToString('N'))
& $python .\hdu_capture.py pack --course $course --out-dir $preview --format overview
```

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

`fetch` 默认使用 `sparse`，并发 2，课件目标间隔 6 秒，板书候选上限 75 张，默认 `--no-sheets`（需要散装拼图时传 `--sheets`）。线上提取和本地导入直接生成一份 24 kbps、16 kHz 的单声道 MP3。需要较高码率时传 `--audio-bitrate 96k`。下面是实课回归示例，从已登录的课程首页开始。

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

发现某道例题缺图或模糊时，用 `--time-range` 局部补采高清原图（不改写完整节次的 `current.json`）：

```powershell
& $python .\hdu_capture.py fetch `
  --course $course --session S24 --time-range 00:05-04:10 `
  --ppt-interval 1 --no-blackboard --no-audio --out-root (Join-Path $PWD 'rescue_s24')
```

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

## 3. 可选：严格取证与深度审计模式

个人复习笔记默认**不**需要下列命令。只有用户明确要求“逐段听音审计 / 全程覆盖核验 / 排查采集健康”时才按需选用：

```powershell
& $python .\hdu_capture.py audit --course-dir $courseDir --report-dir (Join-Path $root 'audit') --deep-audio
& $python .\hdu_capture.py read-plan --session-dir $sessionDir --out-dir (Join-Path $root 'plan')
& $python .\hdu_capture.py timeline --session-dir $sessionDir --out-dir (Join-Path $root 'timeline')
& $python .\hdu_capture.py check-notes --profile strict --target-dir (Join-Path $root 'notes') --source-root $root
```
