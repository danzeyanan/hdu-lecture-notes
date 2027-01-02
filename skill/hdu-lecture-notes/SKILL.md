---
name: hdu-lecture-notes
description: 在杭电智慧课堂（course.hdu.edu.cn）用专用浏览器检查媒体请求、按 HTTP Range 提取回放，或导入本地 MP4、录制播放过程。按考试要求、历年题、作业及课件整理考点、题型和分步解答，生成期末复习讲义或速查卡。也用于离线审计和光波导 S01 实课回归。
---

# 杭电智慧课堂采集与复习笔记

你是负责操作本机的 AI。用户说明课程、范围和想要的成品，你负责检查环境、选取材料、执行命令、整理笔记和验证结果。遇到登录验证、材料访问受限或同名课程时，只请用户处理必要的一步。不要让用户逐条运行命令。

## 先判断从哪里开始

先看用户给的文件、`notes/`、`notes/drafts/`、`exports/<课程名>/` 和 `sessions/<课程名>/`。按用户指定的范围处理，已有成果优先复用。

| 用户的需求 | 直接做什么 |
| --- | --- |
| 合并旧笔记、整理往年题、只要速查卡 | 用现有文本和题目写成品。材料够用就跳过采集、打包和转写。 |
| 接着上次做 | 对照已有底稿、导出清单和节次记录，区分缺笔记与缺录播。只处理缺口。 |
| 已有本地 MP4 | 从本地导入。同一节的课件和教室视频一起处理。 |
| 从智慧课堂整理 | 核对课程和节次，只采集用户有权使用的回放。 |
| 例题看不清 | 先找对应节次原图，再看未过滤的合页。仍缺关键画面且有授权时只补采该时间段。 |
| 只想腾空间 | 直接预览清理范围，不改讲义，不断开回听。 |

## 首次使用

在含 `hdu_capture.py` 和 `pyproject.toml` 的仓库根目录运行。若技能单独安装在其他位置，先定位用户的项目副本。以下为 Windows PowerShell 示例，示例课名、节次和文件路径都换成用户的实际值。

- 只处理文本时可以直接写稿。需执行工具时，优先复用项目的 Python 3.11+ 环境。`link-notes`、`check-notes` 和 `clean` 只需标准库。
- 首次处理视频或导出合页时，检查 `ffmpeg`、`ffprobe` 和项目依赖。缺少环境时自行创建，安装依赖限于项目虚拟环境。已有可用环境就跳过安装。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

在执行后续示例的终端中设置本次参数。若只用标准库且没有虚拟环境，改用已有的 Python 3.11+ 解释器。

```powershell
$python = '.\.venv\Scripts\python.exe'
$course = '高等数学'
$sections = '1-16'
& $python .\hdu_capture.py --version
```

## 只获取需要的材料

**在线课程**。只使用项目的 Chrome 或 Edge 配置。先检查项目浏览器，有可用会话就复用。未启动时运行 `launch`。需要验证时把可见窗口交给用户，登录后继续。不要在聊天、命令或日志中记录凭据、Cookie 或签名地址。

```powershell
& $python .\hdu_capture.py launch
```

从课程首页开始，核对当前连接的是项目实例。`--handoff-headless` 会关闭该实例的可见窗口。批量续采用 `--resume`，仅采一节时把 `--sessions $sections --resume` 换为 `--session S01`。

```powershell
& $python .\hdu_capture.py fetch --course $course --sessions $sections --resume --auto-open-course --handoff-headless
```

默认按需取音轨和关键帧，输出 24 kbps 单声道 MP3。遇到不支持的格式可能回退到完整下载，用户限定流量时加 `--no-full-fallback`。需要保留完整视频时用 `--stream-mode both --keep-videos`。录制播放过程才需要虚拟声卡，详见[播放器与排障](references/hdu_player_guide.md)。

**本地视频**。保留源文件。知道两路画面类型时使用下例，否则传一次或两次 `--video` 自动识别。

```powershell
& $python .\hdu_capture.py ingest --course $course --session S08 --ppt-video '.\ppt.mp4' --teacher-video '.\teacher.mp4'
```

**局部补图**。确认项目浏览器在课程首页，从指定时间段提取课件。下例只取第 8 节的课件图。

```powershell
& $python .\hdu_capture.py fetch --course $course --session S08 --auto-open-course --time-range 12:30-16:00 --ppt-interval 1 --no-blackboard --no-audio
```

补采结果写到单独的 `runs/<run_id>/`，不会替换整节课的 `current.json`。核对题干后，在讲义中直接链接补采版本的实际图片，再打包附图。裸短标会按当前整节版本解析。

## 从材料到笔记

有录播且尚未整理时，按所需节次导出。默认每批 4 节。仅需定位主题用 `--format overview`，核对被折叠的页面用 `--no-clean`。临时核对时用 `--out-dir` 指定独立目录，避免覆盖已有上传包。

```powershell
& $python .\hdu_capture.py pack --course $course --sessions $sections
```

1. 查看 `exports/<课程名>/INDEX.md`，核对缺图、空录和音频分段。用户只要上传包时，交付目录和提示词即可。`pack` 不会调用模型。
2. 能读取 PDF 和音频时，按[分批整理与合稿模板](references/gemini_prompts.md)处理。无法听音频时，先用可读的笔记、课件和题目，不声称听过原声。需要借助外部模型时，只在用户同意的范围内传递材料。用户选择手动使用 Gemini 网页版时，把当前批次的路径和第一轮提示词交给用户，收到结果后继续合稿。
3. 分批底稿存入 `notes/drafts/<课程名>_Sxx-Syy_底稿.md`。已有底稿直接按[讲义写法](references/notes_generation_prompt.md)合并。围绕考点和解法组织，区分明确考试要求、往年题型和练习建议。题干要能独立做，解法放进折叠区。缺少条件就说明影响，别编题面、数值或时间戳。
4. 默认交付下列两份 UTF-8 无 BOM 文件。用户指定只要其中一份时，按指定范围交付。

| 文件 | 内容 |
| --- | --- |
| `notes/<课程名>_期末总复习讲义.md` | 优先练什么、专题之间的联系、代表题、分步解法、易错点与原课回看 |
| `notes/<课程名>_考前速查卡.md` | 1–2 页常用公式、适用条件、单位与自查方法，不加链接 |

## 交付前检查

有对应课程目录且讲义需要回链时，用拼图左上角编号和整节累计时间，如 `[S08|P03|12:30]`、`[S08|B02|13:20]` 或 `[S08|12:30]`。成品里裸写短标。仅在本课讲义上执行原地更新，保留用户的手写内容。没有课程目录时跳过回链，直接检查实际生成的文件。

```powershell
$guide = Join-Path 'notes' ("${course}_期末总复习讲义.md")
$card = Join-Path 'notes' ("${course}_考前速查卡.md")
& $python .\hdu_capture.py link-notes --course $course --notes-path $guide --in-place --bundle-assets --check
& $python .\hdu_capture.py check-notes --target-dir $card --profile personal
```

分别检查每条命令的退出码。无回链需求时，用同样的 `check-notes` 检查讲义。短标缺图、断链或公式条件不全时先查现有材料。再抽查一题的题干、解答和回听位置。最后在聊天里给出成品链接、实际覆盖范围和影响做题的缺口，讲义中不放运行日志。

## 用户要求清理时

先预览指定课程，说明预计释放的空间和会失去的内容。用户只问能省多少时，到预览为止。仅在用户明确要求执行对应范围时加 `--apply`。Windows 默认移入回收站。

```powershell
& $python .\hdu_capture.py clean --course $course --stage slim
```

- `staging` 清理本课上传暂存文件。
- `slim` 还清理无引用的拼图、有增强副本的原始板书、失败旧版本和测试片段。需要保留全部课件时，不加 `--prune-uncited`。
- `archive` 会移除整门课的原始素材和录音。用户确定不再回听时，先对讲义执行上面的 `link-notes` 并加 `--detach-audio`。确认附图可读、检查通过后再预览归档。遇到保护拦截，查明哪些笔记仍依赖课程文件或回听页。

## 仅限开发回归和深度审计

普通复习任务使用用户指定的课程。只有做授权实课回归时才默认使用《光波导原理与器件》S01，按仓库根目录的 `AGENTS.md` 和[实课复核说明](references/hdu_player_guide.md)在新的 `pilot_*/` 目录验证。核查音频覆盖、时间轴或逐窗证据时，按需使用 `audit --deep-audio`、`timeline`、`read-plan` 和 `check-notes --profile strict`。
