# 日志目录结构 v2（2026-12-13）

## 目标结构

```text
log/
  2026-12-13/
    Main.log                  # 程序级结构化主日志
    System.log                # 程序级资源/内存时间线（含 [MEM]）
    launcher.log              # 启动器进程日志
    backend.log               # 后端进程原始 stdout/stderr
    ocr_worker.stderr.log     # OCR worker 原始 stderr
    玄不救非/
      Xuan.log                # 该配置用户名的调度日志
      screenshot/
        任务A/
          ...png
        用户截图/
          ...png
```

- 日期是第一级目录，保留 3 天；过期时整个日期目录一起清理。
- `Main.log` / `System.log` / `launcher.log` / `backend.log` 都是**程序级**。
- `System.log` 只有一份，不再按配置/用户名复制。
- `[MEM]` 阶段日志写入程序级 `System.log`，不再写配置 `Xuan.log`。
- `Xuan.log`、`screenshot` 跟随用户名。
- 旧结构 `log/<用户名>/<日期>/...` **不再读取**；应用启动清理时删除。
  旧根目录 `Main.log` / `launcher.log` / `backend.log` 等也删除。

## launcher.log / backend.log

保留为日期目录根层的独立文件，不合并进 `Main.log`：

- `launcher.log`：启动器进程日志，发生在后端日志系统初始化之前；
- `backend.log`：后端子进程原始 stdout/stderr（uvicorn、导入失败、早期崩溃、
  第三方库直接输出），launcher 用追加模式写入，并在每次启动前写进程启动横幅；
- 两者职责和生命周期不同，合并会丢失“后端还没初始化 logging 就崩溃”的证据。

## 反馈打包

`GET /api/utils/feedback/options` 返回的每个日期项都带：

```json
{"date": "2026-12-13", "label": "12-13", "has_screenshot": true,
 "tasks": ["任务A", "任务B"]}
```

这修复了之前“当天有截图但前端没有可选项”的问题：旧实现只返回
`screenshots: {date: [...]}`，前端读 `item["tasks"]` 永远为空。Qt 对话框还增加
从 `screenshots` 映射兜底的兼容逻辑。

打包内容：

```text
Main.log*
launcher.log*
backend.log*
System.log*          # 仅勾选“包含 System.log”时
<用户名>/Xuan.log*
<用户名>/screenshot/<任务名>/**
```

## 主要代码位置

- `backend/runtime/log_paths.py`：唯一路径入口；
- `backend/log_setup.py`：日期目录 handler、Main/Xuan/System 程序级文件；
- `backend/services/system_monitor.py`：程序级 System.log；
- `backend/runtime/memory_probe.py`：`[MEM]` 写 System.log；
- `backend/services/log_service.py`：历史日志只读新结构；
- `backend/services/feedback_service.py`：反馈选项（含 tasks）与打包；
- `backend/api/utils/system.py`：打开日志目录只定位新结构；
- `backend/main.py::_clean_old_logs`：过期日期清理 + 旧结构删除；
- `launcher.py`：日期目录 launcher/backend 日志；
- 截图生产者：调度器、BaseTask 兜底、用户截图 API。

## 回归

新增 `test_scene/verify_log_layout.py`：路径结构、程序级 System.log、[MEM]
归属、旧结构删除、反馈 tasks/打包；更新 SystemMonitor / memory probe /
log history / feedback 等旧回归。

完整批处理：**152/152 PASS**。
