# hdu-lecture-notes

[![CI](https://github.com/danzeyanan/hdu-lecture-notes/actions/workflows/ci.yml/badge.svg)](https://github.com/danzeyanan/hdu-lecture-notes/actions/workflows/ci.yml)

将[杭州电子科技大学智慧课堂](https://course.hdu.edu.cn/)的授权回放整理成课件、板书和录音，供你用 Gemini 或 NotebookLM 编写复习讲义。写好后可把讲义里的题目链接到原图和对应的录音片段。

- `fetch` 默认按需读取音轨和关键帧。遇到不支持的回放时可能下载完整视频，使用 `--no-full-fallback` 可禁止整包回退。
- `pack` 默认每 4 节导出一批 PDF 合页和 24 kbps 单声道 MP3。单个 PDF 或音频文件的目标上限为 9.8 MB。
- `link-notes` 把讲义引用的原图复制到笔记目录。`clean` 默认只预览清理范围。

## 准备与安装

- 使用 **Python 3.11** 或更高版本。
- 安装 **FFmpeg**，确保命令行可以运行 `ffmpeg` 和 `ffprobe`。
- 在线采集需要 Windows 上的 Chrome 或 Edge。处理本地视频、打包和清理都可以离线完成。

在 Windows PowerShell 中依次运行：

```powershell
git clone https://github.com/danzeyanan/hdu-lecture-notes.git
Set-Location -LiteralPath hdu-lecture-notes
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## 5 步完成一门课的复习整理

下面以《高等数学》为例，所有命令在项目目录下逐行执行。

### 第 1 步：打开专用浏览器并登录

```powershell
.\.venv\Scripts\python.exe .\hdu_capture.py launch
```

在项目专用浏览器里完成登录，停留在课程首页，保持窗口打开。登录状态保存在 `browser_profile/`。

### 第 2 步：提取课程回放

```powershell
.\.venv\Scripts\python.exe .\hdu_capture.py fetch --course "高等数学" --sessions "1-16" --resume --auto-open-course --handoff-headless
```

- 只采一节课时，把 `--sessions "1-16" --resume` 换成 `--session S01`。
- 批量续采时，`--resume` 会跳过已经完成且音画正常的节次。

关键帧采样可能漏掉短暂翻页和批注。某道例题缺图时，可以按第 1 步重新打开课程首页，只补采对应的几分钟。

```powershell
.\.venv\Scripts\python.exe .\hdu_capture.py fetch --course "高等数学" --session S08 --auto-open-course --time-range 12:30-16:00 --ppt-interval 1 --no-blackboard --no-audio
```

### 第 3 步：打包并整理讲义

```powershell
.\.venv\Scripts\python.exe .\hdu_capture.py pack --course "高等数学"
```

先看 `exports\高等数学\INDEX.md`，确认缺图和空录提示。按 `GEMINI_PROMPTS.md` 的模板把所选批次的 PDF 和音频交给模型，先按批次提取考点，再按题型合稿。`pack` 只在本地生成文件。

用 `--format overview` 快速预览。核对完整推导时，用 `--no-clean` 导出全部可读页面。

### 第 4 步：整理笔记附图与原声回听链接

将成品保存为 `notes\高等数学_期末总复习讲义.md`，文件名要以课程名开头。用合页上的编号标记来源，例如 `[S01|P03|12:30]` 对应第 1 节的第 3 张课件和 12 分 30 秒处的录音。板书用 `B03`。

```powershell
.\.venv\Scripts\python.exe .\hdu_capture.py link-notes --course "高等数学" --in-place --bundle-assets --check
```

`--in-place` 直接更新讲义，去掉它会生成 `*_linked.md` 副本。图片保存在 `notes\_assets\高等数学\`，回听页保存在 `notes\_review\高等数学\`。已有图片链接会保留对应的采集版本。缺图或断链时先处理 `--check` 报告的问题。

### 第 5 步：按需清理临时文件

先预览将要清理的内容：

```powershell
.\.venv\Scripts\python.exe .\hdu_capture.py clean --course "高等数学" --stage slim
```

确认无误后，加上 `--apply` 移入 Windows 回收站：

```powershell
.\.venv\Scripts\python.exe .\hdu_capture.py clean --course "高等数学" --stage slim --apply
```

| 模式 | 会清理什么 | 会保留什么 |
| --- | --- | --- |
| `staging` | `exports\` 和上传暂存目录里的临时打包文件 | 所有课程原图、板书、音频和笔记 |
| `slim` | 上传暂存文件、可重建的拼图、重复的原始板书、失败的旧记录 | 当前课程的音频、全部课件、批注页、增强板书和笔记（加 `--prune-uncited` 才会进一步清掉未引用且无批注的课件） |
| `archive` | 整门课的原始素材目录 `sessions\<课程名>\` | `notes\` 里的讲义和已独立打包的高清附图 |

考完试确定不再需要回听整节录音时，可以先断开音频链接再归档：

```powershell
.\.venv\Scripts\python.exe .\hdu_capture.py link-notes --course "高等数学" --in-place --bundle-assets --detach-audio --check
.\.venv\Scripts\python.exe .\hdu_capture.py clean --course "高等数学" --stage archive
```

请在链接检查通过、离线附图可用且预览清单无误后，再给归档命令加 `--apply`。归档会移除整门课的录音和原始素材。回收站不能替代备份。

## 其他使用方式

### 导入本地已有的 MP4 视频

如果你电脑上已经有授权保存的课件或教室录像，不用打开浏览器，直接导入即可：

```powershell
.\.venv\Scripts\python.exe .\hdu_capture.py ingest --course "高等数学" --session S01 --ppt-video ".\ppt.mp4" --teacher-video ".\teacher.mp4"
```

也可以只传一个或两个 `--video`，工具会自动识别画面类型并提取最清晰的一路声音。

### 无法直接提取时的后台录制

遇到不支持直接读取的回放时，可以使用录制模式（仅此模式需要事先安装虚拟音频设备）：

```powershell
.\.venv\Scripts\python.exe .\hdu_capture.py record --course "高等数学" --session S01 --speed 2.0 --auto-open-course --handoff-headless
```

### 配套 AI 复习提示词

仓库内置了一套可直接复制使用的复习笔记提示词，适合配合 Gemini、NotebookLM 等多模态模型使用：
- 流程说明：[skill/hdu-lecture-notes/SKILL.md](skill/hdu-lecture-notes/SKILL.md)
- 分批整理与整科合稿提示词：[skill/hdu-lecture-notes/references/gemini_prompts.md](skill/hdu-lecture-notes/references/gemini_prompts.md)
- 讲义写法参考：[skill/hdu-lecture-notes/references/notes_generation_prompt.md](skill/hdu-lecture-notes/references/notes_generation_prompt.md)

## 常见问题

**登录状态和课程素材保存在哪里？**

`browser_profile/`、`sessions/`、`exports/` 和 `notes/` 默认由 Git 忽略。只分享获准使用的材料，保留登录配置在本机。

**为什么归档被拦截？**

课程目录里有 Markdown，或其他笔记、草稿、副本仍链接课程文件或回听页时，`--force` 也无法归档。检查 `block_reasons`，先迁移笔记、打包附图并处理剩余引用。

**局部补采会替换原课件吗？**

`--time-range` 在新的 `runs/<run_id>/` 里保存补采结果，原节次指针不变。需要补采图片时，在讲义里显式链接该版本的文件，再用 `--bundle-assets` 打包。

## 项目结构

```text
hdu_capture.py              # 统一命令行入口
core/mp4_sparse.py          # 在线课程视频按需提取（音轨、课件与板书关键帧）
core/video_ingest.py        # 本地视频导入、音轨挑选、画面抽帧与断点下载
core/media_http.py          # 跨站跳转凭据隔离与网络请求辅助
core/pack.py                # 导出适合 AI 上传的 PDF 合页、轻量音频与清单
core/notes_linker.py        # 笔记附图独立打包、回听链接生成与音频解绑
core/notes_check.py         # 笔记链接、引用与格式检查
core/clean.py               # 分阶段安全清理与回收站支持
core/audit.py               # 离线检查课程素材完整性与路径安全
core/timeline.py            # 时间轴整理与离线回听网页生成
core/capture_state.py       # 录制状态判断与多版本结果管理
audio/loopback_recorder.py  # 后台录制模式使用的音频采集
browser/cdp_bridge.py       # 独立浏览器连接、自动打开课程与静音辅助
vision/slide_dedup.py       # 课件翻页去重与批注识别
vision/blackboard.py        # 黑板区域识别、人像去除与粉笔字增强
vision/contact_sheet.py     # 合页拼图与冗余画面过滤
vision/win32_capture.py     # 窗口截图与画面健康监控
skill/hdu-lecture-notes/    # 配套 AI 复习提示词与使用说明
tests/                      # 自动化测试
```

## 测试与开发说明

运行本地测试（设置 `CI=true` 可跳过依赖真实浏览器或声卡的测试）：

```powershell
$env:CI = "true"
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

- 开发者与实测规范：[AGENTS.md](AGENTS.md)
- 版本更新记录：[CHANGELOG.md](CHANGELOG.md)

## License

[MIT](LICENSE)
