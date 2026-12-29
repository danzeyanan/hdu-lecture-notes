---
name: hdu-lecture-notes
description: 杭电智慧课堂（course.hdu.edu.cn）后台静默双倍速/双开并发录课与理工科复习讲义生成。通过专用隔离浏览器 + CDP setSinkId 路由到本机静默虚拟声卡（零串音、耳机无声、不改系统设置）+ 无头 CDP 截屏双门控 PPT 去重与黑板粉笔增强，配合原生多模态直听 MP3 与 3x2 联系图生成带 LaTeX 公式、口头考点和极简考前速查卡的期末复习文档。
---

# 杭电智慧课堂 · 后台静默听课与复习讲义工作流

工具目录：`<PROJECT_DIR>`（例如本机克隆的 `hdu-lecture-notes` 目录）
Python 解释器：`<PROJECT_DIR>\.venv\Scripts\python.exe`

## 严格合规红线
- **禁止**抓包、嗅探网络请求、读取 `.mp4` 媒体直链或绕过平台下载限制。
- **禁止**修改 Windows 系统音频设置、音量合成器或注册表。
- **禁止**改动用户日常 Edge/Chrome 个人配置。

## 标准三阶段流程

### 阶段 1：启动专用隔离浏览器（首次需钉钉扫码）
```powershell
& '<PROJECT_DIR>\.venv\Scripts\python.exe' '<PROJECT_DIR>\hdu_capture.py' launch --wait
```
> 从 Agent Shell 启动时务必加 `--wait` 并配合 `IsDaemon=true` 常驻，防止终端退出回收子进程。

### 阶段 2：后台静默采集（支持 `--parallel N` 并发 + `--resume` 断点续录）
单节隐形接管录制：
```powershell
& '<PROJECT_DIR>\.venv\Scripts\python.exe' '<PROJECT_DIR>\hdu_capture.py' record `
  --course '<课程名>' --session '<节次ID>' --speed 2.0 --handoff-headless
```
多节无人值守并发连录（自动从 `#/home` 点进课程、按本机可用虚拟声卡数自动分摊：Steam / 网易 / VB-Cable / Voicemeeter Banana）：
```powershell
& '<PROJECT_DIR>\.venv\Scripts\python.exe' '<PROJECT_DIR>\hdu_capture.py' record `
  --course '<课程名>' --sessions '36-39' --parallel 4 --resume --auto-open-course --handoff-headless
```
- **默认自动化**：自动切换 **「双屏 + 并排分屏 + 关闭流畅模式」**、锁定 **「教师1」** 声道、切目标倍速、等 `<video>` 与 UI 就绪后再开录（剔除转圈页）、结束自动暂停；支持 `--max-lecture-minutes N` 按真实课程时长截断。
- **黑板智能处理**：自适应 ROI + 顶部时钟避让 + 时序中值去人影 + 云台平移防重影 + 电子大屏自动跳过。
- 输出目录：`sessions/<课程名>/<节次ID>/`（`audio.mp3`、`slides/`、`blackboard/`、`sheets/`、`manifest.json`、`queue_manifest.json`）。

### 阶段 3：多模态直听 + 拼图精读合成讲义
1. **读音频（强制规则）**：调用 `read_file` 读取 `audio.mp3` 时**必须显式传入 `AudioOptions: { StartTime: 0, EndTime: 1800000 }`**（省略会默认只读前 5 分钟）。`1.5x` 超 30 分钟时拆两窗读；真实时间换算 `t_lecture = t_audio * effective_speed`（对照 `manifest.json`）。
2. **读 PPT 与黑板拼图**：以 `ImageOptions: { MediaResolution: "high" }` 读取 `sheets/ppt_sheet_*.png` 与 `sheets/bb_sheet_*.png`，公式密集页单独精读 `slides/slide_NN.png`。板书模糊时标注：`[板书画质受限：推导据老师原声口述与标准解法补全，请对照核验]`。
3. **极简复习策略（优先于堆砌长文）**：
   - 先倒序录每门课**最后 2–3 节**复习/习题课获取必考与跳过清单；
   - 对照历年真题仅定点补录薄弱正课；
   - 最终汇总为**每门课 1 份 2–3 页考前速查卡**：① 按任课老师符号口径整理的公式表；② 核心母题 3 步解题模板；③ 口头 `[必考 / 易混 / 不考 @ MM:SS]` 清单。
