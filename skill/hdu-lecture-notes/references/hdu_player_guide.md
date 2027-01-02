# 获取缺少的课程材料

先核对用户所说的课程和节次，再补缺失的内容。下列示例沿用 [AI 操作指南](../SKILL.md) 中的项目环境和变量。把占位符换成实际值。节次标识用大写 S 和两位数字，时间用分、秒表示。

## 登录或选课失败

使用项目专用浏览器和正常的课程验证流程。需要登录时请用户在浏览器内完成。不要让用户把密码、Cookie 或媒体地址发到聊天里。保留个人浏览器配置和系统音频设置。

从首页选课可能切换到后台浏览器，执行前确认连接的是项目实例。核对课名、选中的节次和回放时长，避免误用其他页面。默认按需提取音轨和关键帧，用户限制流量时加 `--no-full-fallback`，避免回退到完整下载。

## 例题的图看不清

先看对应节次的 `current.json` 和所指向的 `manifest.json`，旧目录直接读节次清单。按原编号找课件或板书原图。合页过滤掉了必要步骤时，可以在独立临时目录重新导出未过滤的合页。

```powershell
$preview = Join-Path $env:TEMP ('hdu_' + [guid]::NewGuid().ToString('N'))
& $python .\hdu_capture.py pack --course $course --sessions $sections --no-clean --out-dir $preview
```

原图也缺失且已获授权时，只补采题目出现的时间段。下例只提取课件图。需要板书时去掉 `--no-blackboard`。

```powershell
& $python .\hdu_capture.py fetch --course $course --session '<节次标识>' --auto-open-course --time-range '<开始时间>-<结束时间>' --ppt-interval 1 --no-blackboard --no-audio
```

补采会写入新的 `runs/<run_id>/`，保留完整节次的版本指针。核对题干后在讲义中链接补采版本的实际文件，再打包附图。只写页码短标会解析到当前整节版本。

## 用户已有本地视频

同一节的两路视频一起导入。只有一个视频时传一次 `--video`，使用用户提供的路径，保留源文件。

```powershell
& $python .\hdu_capture.py ingest --course $course --session '<节次标识>' --video '<本地视频路径>'
```

导入完成后检查音频、课件和板书。局部没有声音时，依据可读的题目和课件处理，不把缺音频解释为老师没有讲过。
