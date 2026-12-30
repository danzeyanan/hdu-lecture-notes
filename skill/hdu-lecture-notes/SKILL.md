---
name: hdu-lecture-notes
description: 杭电智慧课堂（course.hdu.edu.cn）后台静默双倍速/多声卡并发录课与期末重点考点/知识点速查卡生成。通过隔离浏览器 + fail-closed CDP setSinkId 路由到静默虚拟声卡 + 版本化落盘 + 双门控 PPT 去重与黑板增强，默认交付精炼准实的重点考点、核心知识点/公式、母题解法与失分红线速查卡（时间轴/证据质检仅作 AI 后台自查，review.html 按需生成）。
---

# 杭电智慧课堂 · 后台静默录课与考点速查工作流（v2.4）

工具目录：`<PROJECT_DIR>`（例如本机 `hdu-lecture-notes` 目录）
Python 解释器：`<PROJECT_DIR>\.venv\Scripts\python.exe`

## 严格合规红线
- **禁止**抓包、嗅探网络请求、调用 CDP `Network.*`、读取 `.mp4` 媒体直链或绕过平台下载限制。
- **禁止**修改 Windows 系统音频设置、音量合成器、默认播放设备或注册表。
- **禁止**改动用户日常 Edge/Chrome 个人配置。
- **保护原件**：审计与新版输出默认写入独立目录，不得覆盖既有录音、原图或历史笔记。

## 默认交付原则（考点优先，不堆废料）
- **给用户看的默认成品**：每门课 1 份 **2–3 页纯干货《考点与知识点速查卡》**——直接聚焦 **① 考情范围与失分红线 ② 必背核心数字/公式/概念表 ③ 高频母题标准解法与易错点 ④ 教材/PPT 勘误**。
- **不默认生成**用户用不上的 `review.html` 回听网页、MP3 链接堆砌或冗长逐节报告（仅在用户明确要求回听定位时运行 `timeline` 生成 `review.html`）。
- **AI 后台自查防编造**：`timeline.json`、`read_plan.json`、`evidence.jsonl` 与 `check-notes` 仅由 AI 在后台用来核准时间、保留“如果是我出题”等条件前提、过滤瞎编的“必考/不考”。

## 标准四阶段流程

### 阶段 1：启动专用隔离浏览器（首次需钉钉扫码）
```powershell
& '<PROJECT_DIR>\.venv\Scripts\python.exe' '<PROJECT_DIR>\hdu_capture.py' launch --wait
```
> 从 Agent Shell 启动时务必加 `--wait` 并配合 `IsDaemon=true` 常驻，防止终端退出回收子进程。操作细节见 [hdu_player_guide.md](references/hdu_player_guide.md)。

### 阶段 2：后台静默采集（v2.4 fail-closed + 版本化落盘）
单节录制（数字节次默认校验选课；录当前页片段请显式加 `--current-page`）：
```powershell
& '<PROJECT_DIR>\.venv\Scripts\python.exe' '<PROJECT_DIR>\hdu_capture.py' record `
  --course '<课程名>' --session '<节次ID>' --speed 2.0 --handoff-headless
```
多节无人值守并发连录（推荐 `--parallel 2` 或 `3`，避免高并发缓冲卡顿）：
```powershell
& '<PROJECT_DIR>\.venv\Scripts\python.exe' '<PROJECT_DIR>\hdu_capture.py' record `
  --course '<课程名>' --sessions '36-39' --parallel 3 --resume --auto-open-course --handoff-headless
```
- **可靠性保障**：`about:blank` 预装 fail-closed 静音门控钩子、父进程独占声卡分配 + `--strict-sink`、独立卡顿状态机（防 `+0.25s` 假进度死循环，10s 收尾窗口）、满队列丢帧与 `ffmpeg` 退出码校验、版本化 `runs/<run_id>/` + 原子 `current.json`、失败即返回非零退出码。
- **视觉与效率**：CDP 模式下静态 PPT 不再误判 `fallback_v3`、翻页前单帧红笔批注保留、黑板时序中值缓存减半运算量。

### 阶段 3：离线体检与读窗规划（纯标准库，Windows/WSL 通用）
```powershell
# 1. 只读体检（输出 audit.json 与 待复核.md，重复运行自动复用缓存）
& '<PROJECT_DIR>\.venv\Scripts\python.exe' '<PROJECT_DIR>\hdu_capture.py' audit `
  --course-dir '<课程目录>' --report-dir '<报告目录>' --deep-audio

# 2. 生成音频读窗计划与代表帧筛选列表（100% 保留已引用图，大幅砍掉教室走动废图）
& '<PROJECT_DIR>\.venv\Scripts\python.exe' '<PROJECT_DIR>\hdu_capture.py' read-plan `
  --session-dir '<节次目录>' --out-dir '<输出目录>' --deep-audio

# 3. （仅按需）用户明确要求人工回听定位时才生成离线 review.html
& '<PROJECT_DIR>\.venv\Scripts\python.exe' '<PROJECT_DIR>\hdu_capture.py' timeline `
  --session-dir '<节次目录>' --out-dir '<输出目录>'
```

### 阶段 4：多模态核查并输出精炼考点速查卡
1. **读音频（强制规则）**：调用 `read_file` 读取 `audio.mp3` 时**必须显式传入 `AudioOptions: { StartTime, EndTime }`（毫秒）**，按 `read_plan.json` 分窗读取（省略会默认只读前 5 分钟）。内部时间校准统一查 `timeline.json`，不靠 `audio × speed` 盲猜。
2. **读图与代表帧**：优先按 `read_plan.json` 的 `representative_slides` 与 `sheets/ppt_sheet_*.png`（`MediaResolution: "high"`）阅读，公式/撇号/分数表/红笔落点精读原图；板书模糊时标注 `[板书画质受限：据原声口述与标准解法补全，请对照核验]`。
3. **极简高质量交付（详见 [notes_generation_prompt.md](references/notes_generation_prompt.md)）**：
   - 先在后台核对 `evidence.jsonl` 中的考试范围、条件词（如“如果是我出题”不能写成无条件“必考”）、分值与教材勘误，必要时跑 `check-notes` 自查；
   - **优先采用倒序速通**：先录每门课最后 2–3 节复习/习题课拿到重点与跳过项，再按需补录核心正课；
   - 最终给用户交付**干净、好背、直接能印的 2–3 页《考点与知识点速查卡》**（默认不塞 `review.html`/MP3 链接或内部证据 ID 噪音）。
