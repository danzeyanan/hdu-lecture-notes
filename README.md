# hdu-lecture-notes

[![CI](https://github.com/danzeyanan/hdu-lecture-notes/actions/workflows/ci.yml/badge.svg)](https://github.com/danzeyanan/hdu-lecture-notes/actions/workflows/ci.yml)

面向 **杭州电子科技大学智慧课堂（`course.hdu.edu.cn`）** 的 Windows 11 合规后台静默录课、离线体检、分段精确回听与可溯源复习讲义工具链（`v2.4.0`）。

- **Fail-closed 耳机零外漏 / 零串音**：在 `about:blank` 预装 `setSinkId` 静音门控钩子，路由失败或设备缺失时保持静音并暂停，不泄露至默认耳机、不改任何 Windows 系统音频设置。
- **高可靠录制与版本化落盘**：父进程独占分配空闲虚拟声卡（`--strict-sink` 禁止跨卡回退）、独立卡顿状态机（防止 `+0.25s` 假进度死循环，10s 收尾窗口）、`ffmpeg` 退出码/丢帧/异步 stderr 监控、不可变 `runs/<run_id>/` + 原子 `current.json`（失败重录绝不覆盖旧成果）及统一非零退出码。
- **离线体检与精确回听（纯标准库，Windows/WSL 通用）**：
  - `audit`：只读体检旧课目录，区分音频完整性、覆盖率与选课失败，支持增量缓存与路径防越界；
  - `timeline`：基于真实 `sync_points` 分段线性插值（留出校验 P95 `0.064s` vs 乘二估算 `9.920s`），支持回退双候选与零外链离线 `review.html`（提前 3s 预卷）；
  - `read-plan` / `check-notes`：音频读窗规划、代表帧筛选（100% 保留已引用图）、`evidence.jsonl` 断言强度与 `<details>` 遮答案结构校验。
- **视觉智能与效率（纯 PIL + NumPy，无 OpenCV）**：CDP 模式下静态 PPT 不再误判 `fallback_v3`、翻页前单帧红笔批注保留、OSD 时钟掩码与画面源分类、黑板时序中值缓存减半运算量。

## 合规声明

本项目严格遵守平台边界：
- **不**抓包、**不**拦截网络请求、**不**调用 CDP `Network.*`、**不**读取 `<video>.src`/`currentSrc` 媒体直链、**不**绕过平台下载限制或登录验证；
- **不**修改 Windows 系统音量合成器、默认设备或注册表；
- **不**触碰用户日常个人浏览器配置（全部运行在本地隔离目录 `browser_profile/`，已列入 `.gitignore`）。

仅供有合法观看权限的在校同学个人课堂复习整理使用。

## 环境要求（Windows 11；离线命令兼容 WSL/Linux）

1. **Python 3.11+**（`audit` / `timeline` / `read-plan` / `check-notes` 零第三方依赖）
2. **FFmpeg**（已加入 `PATH`；`audit --deep-audio` 与录音编码使用）
3. **Google Chrome** 或 **Microsoft Edge**（仅采集阶段需要）
4. 至少 1 张静默虚拟播放设备（`Steam Streaming Speakers` / `网易虚拟音频设备` / `VB-Cable` / `Voicemeeter Banana`）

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

### 3. 后台静默录制

**单节（数字节次默认选课校验；录当前页片段加 `--current-page`）：**
```powershell
.\.venv\Scripts\python.exe .\hdu_capture.py record `
  --course "数学物理方法" --session "S39" --speed 2.0 --handoff-headless
```

**多节无人值守并发连录（推荐 `--parallel 2` 或 `3`）：**
```powershell
.\.venv\Scripts\python.exe .\hdu_capture.py record `
  --course "工程图学" --sessions "1-28" --parallel 3 --resume `
  --auto-open-course --handoff-headless
```

输出目录：`sessions/<课程名>/<节次ID>/runs/<run_id>/`（通过 `current.json` 原子指向当前最优版本，旧平铺目录只读兼容为 `legacy`）。

### 4. 离线体检、回听页、读窗与讲义质检
```powershell
.\.venv\Scripts\python.exe .\hdu_capture.py audit --course-dir ".\sessions\工程图学" --report-dir ".\pilot_v24\audit" --deep-audio
.\.venv\Scripts\python.exe .\hdu_capture.py timeline --session-dir ".\sessions\工程图学\S27" --out-dir ".\pilot_v24\S27"
.\.venv\Scripts\python.exe .\hdu_capture.py read-plan --session-dir ".\sessions\工程图学\S21" --out-dir ".\pilot_v24\S21" --deep-audio
.\.venv\Scripts\python.exe .\hdu_capture.py check-notes --target-dir ".\pilot_v24" --source-root ".\sessions"
```

## 配套 AI 复习 Skill

仓库唯一维护源：[skill/hdu-lecture-notes/SKILL.md](skill/hdu-lecture-notes/SKILL.md)（配合 [hdu_player_guide.md](skill/hdu-lecture-notes/references/hdu_player_guide.md) 与 [notes_generation_prompt.md](skill/hdu-lecture-notes/references/notes_generation_prompt.md)）。

默认输出直接聚焦 **重点考点 + 核心知识点/公式 + 高频母题解法 + 失分红线**（每门课 2–3 页速查卡）；`timeline` / `evidence.jsonl` / `check-notes` 仅作为 AI 后台防漏听与防夸大自查工具，`review.html` 离线回听页按需生成。

## 运行自动化测试

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```
共 **21 项**单元与端到端测试（`CI=true` 自动运行 15 项零硬件核心测试并跳过 6 项需本机 Chrome/虚拟声卡的 E2E 测试，包含 B1 fail-closed 自动播放拦截实测）。

## 目录结构

```text
hdu_capture.py              # 统一 CLI（采集命令 + 纯标准库离线命令）
core/timeline.py            # 分段双时间插值、覆盖率并集与离线 review.html
core/audit.py               # 只读旧课体检、路径防越界与离线代表帧筛选
core/capture_state.py       # 纯 Python 卡顿状态机、独占声卡分配与版本化落盘
core/notes_check.py         # read_plan 生成与 check-notes 证据/断言质检器
audio/loopback_recorder.py  # 单设备 WASAPI 环回 + 丢帧/异步 stderr/退出码/静音区间
browser/cdp_bridge.py       # 零依赖 WebSocket CDP 桥 + fail-closed setSinkId
vision/win32_capture.py     # PrintWindow 与健康监控（CDP 静态 PPT 不误判）
vision/slide_dedup.py       # 双门控去重、单帧红笔保留、OSD 掩码与源分类
vision/blackboard.py        # 自适应黑板 ROI + 时序中值缓存 + 粉笔增强
vision/contact_sheet.py     # 3x2 / 2x2 原尺寸时间戳联系图拼接
tests/test_pipeline.py      # 12 项采集/视觉/并发 E2E 测试
tests/test_v24_suite.py     # 9 项 v2.4 可靠性/回听/体检/质检/B1 拦截测试
skill/hdu-lecture-notes/    # 配套 Agent Skill 规范、操作手册与讲义提示词
```

## 工程规范与变更记录

- 贡献规范与合规红线：[AGENTS.md](AGENTS.md)
- 版本变更记录：[CHANGELOG.md](CHANGELOG.md)

## License

[MIT](LICENSE)
