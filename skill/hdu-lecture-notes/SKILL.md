---
name: hdu-lecture-notes
description: 从杭电智慧课堂授权录播中提取 PPT、黑板截图和课堂原声，结合作业、往年题、教材或旧笔记，按题型生成复习讲义和考前速查卡。也可只准备 Gemini 或 NotebookLM 的输入材料。
---

# 帮用户复习一门课

你负责操作本机。先确认用户指定的课程和范围，查找已有材料，完成整理后直接给出文件链接。用户无需手动执行命令。不要把个人课名、人员信息、课表、真实题图、原声或本机路径写进公开文档和提交。

## 先看已有资料

- 查用户指定的文件、`notes/`、`notes/drafts/` 和本课的 `exports/`、`sessions/`。先看本学期考试说明、往年卷和作业，再用教材或课件核对方法与条件。
- 已有底稿能覆盖的内容直接合稿，只有个别例题缺资料时只查对应章节。用户只要上传材料时，准备好文件就交付。
- 需要录播时，先用已有采集结果。只从用户获准使用的回放中补缺。课名或范围不明确时，先看用户提供的资料，仍然无法判断再询问。

## 提取 PPT、黑板截图和原声

以下命令供本地 AI 在 Windows PowerShell 中执行。复用已有仓库，在包含 `hdu_capture.py` 的根目录工作。将示例变量换成用户指定的值，节次范围使用数字、连字符和逗号。只整理现成文本时跳过采集环境配置。

检查 Python 3.11+、FFmpeg 和 ffprobe。优先使用现有项目环境。首次需要处理媒体且环境缺失时，在项目内安装依赖。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

```powershell
$python = '.\.venv\Scripts\python.exe'
$course = '<课程名>'
$sections = '<节次范围>'
```

复用项目浏览器。没有可用会话时启动专用窗口，需要验证时让用户在窗口内完成。确认在课程首页、所连实例属于本项目后再执行采集。批量续采跳过已完成节次。选课、补图和本地视频导入见[材料处理说明](references/hdu_player_guide.md)。

```powershell
& $python .\hdu_capture.py launch
```

```powershell
& $python .\hdu_capture.py fetch --course $course --sessions $sections --resume --auto-open-course
```

检查采集结果后，按需要导出。已有材料可直接执行这一步。

```powershell
& $python .\hdu_capture.py pack --course $course --sessions $sections
```

默认每批最多 4 节。看 `exports/<课程名>/INDEX.md`，核对课件、板书张数和音频分段。PDF 先排 PPT，再排可用的黑板截图。遇到推导跳步，先查板书和对应时段的讲解。缺图时先查原图，重复页被过滤后编号可能不连续。导出只在本地进行。

## 从题目反推复习重点

1. 能读图和听音频时，用[分批提示词](references/gemini_prompts.md)直接整理。若用户选择 Gemini 或 NotebookLM，只准备需要的材料和提示词，未经授权不向外部服务上传。无法听音频时，明确实际使用的材料，不编造课堂原话。
2. 分批结果存入 `notes/drafts/`。按[讲义写法](references/notes_generation_prompt.md)合并相同题型，保留一道完整代表题，讲清选法、适用条件和检查办法。考试范围与练习建议分开写。
3. 默认写入 `notes/<课程名>_期末总复习讲义.md` 和 `notes/<课程名>_考前速查卡.md`，使用 UTF-8 无 BOM。按用户要求缩小交付范围。保留原始资料和手写笔记。

## 交付前检查

对本次生成的文件逐个检查。有对应课程目录、讲义含原课标记时，执行下面的 `link-notes`。只有文本资料时，改用 `check-notes` 直接检查讲义。速查卡只做文本检查。仅运行对应成品的命令。

```powershell
$guide = Join-Path 'notes' ("${course}_期末总复习讲义.md")
$card = Join-Path 'notes' ("${course}_考前速查卡.md")
& $python .\hdu_capture.py link-notes --course $course --notes-path $guide --in-place --bundle-assets --check
& $python .\hdu_capture.py check-notes --target-dir $card --profile personal
```

每条命令完成后检查退出码。抽查一道题，确认收起答案仍能独立做题，展开后能看懂关键步骤。有回看链接时核对图片和时间。最后只交付成品链接、实际覆盖范围和影响复习的缺口。没有删除请求时保留材料。
