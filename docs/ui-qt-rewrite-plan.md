# UI 重构方案：Qt 主壳 + WebView2 资源页（混合）

> ⚠️ **已被 `docs/ui-qt-full-rewrite-plan.md`（v2 全量 Qt）取代**（2026-12-06）：
> 用户追加要求"资源编辑器也用 PySide6 重写"+"并入 Todo 的多实例卡片首页"。
> 本文档保留作为 **S1 过渡形态**的参考（S1 期间资源页仍以 WebView2 子窗口运行）。
>
> **状态**：方向已拍板（2026-12-06），本文档为实施方案（v1），**尚未改代码**。
> **基线**：`0.18.2` / `dev` ｜ Windows 11 ｜ Python 3.12.6 ｜ PySide6-Essentials 6.12.1（探针实测）
> **前置阅读**：`docs/webview-memory-plan.md`（Chromium 地基与四档方案）、
> `docs/v18.1-内存优化计划.md`（进程口径与四笔账）
> **触发前提**：用户实测自己的使用形态是 **95% 的时间都在看界面**（不是挂着不看）。
> 这条事实直接否掉了前两份文档里"按需显示/托盘常驻"的主线（时间加权只值 −4%），
> 把优化目标从"窗口什么时候存在"改成"**窗口存在的时候有多贵**"。

---

## 0. 结论（先看这里）

### 0.1 三个问题的正面回答

| 问题 | 答案 | 依据 |
|---|---|---|
| **PySide6 会让程序更臃肿吗？** | **会，但可控**：裁剪后目录 **+62.9MB**，安装包 **+约 25MB**（123 → ~148MB，+20%）。**不裁剪是 +210MB（不可接受）**，所以"裁剪"是方案的硬前提，不是可选项 | 附录 A 实测 |
| **PySide6 会不会做不了前后端分离？** | **不会**。现在的分离是「进程 + HTTP/WS 协议」，Qt 版**一个字都不用改**（backend 仍是独立子进程、仍监听 127.0.0.1:4199）。丢掉的只是「UI 语言/渲染层与后端的 JS↔Python 分离」和浏览器 DevTools | §3 |
| **资源编辑器能否也用 PySide6 重写？成本如何？** | 能，但要 **37~55 人日（单人 8~11 周）**，是主壳工作量的 1.5 倍以上，而它是最低频的页面。**拍板：先保留 Vue（WebView2 按需子窗口），Qt 化列为 P7 可选** | §9 |

### 0.2 内存目标

| 场景 | 现在（实测） | 目标 | 差额来源 |
|---|---|---|---|
| 日常（主窗 + backend） | **670** | **≤300** | 去掉 Chromium 395 + pywebview 宿主 116，换成 Qt 110~140 |
| 跑任务（+ ocr_worker） | ~865 | **≤500** | 同上 |
| 战斗峰值（2 万行日志那轮） | **1802** | **≤900** | Qt 表格天然虚拟化 → 渲染侧不再有 157→450MB 的增长曲线 |
| 打开资源编辑器 | 670 | ~700 | Qt 130 + WebView2 430（**只在编辑时**） |
| 安装包 | 123.1MB | ~148MB | PySide6 裁剪后 deflate 26.4MB |

---

## 1. 事实基线

### 1.1 内存四笔账（沿用 v18.1 实测，不重测）

| 分项 | 常驻 RSS | 性质 | 处置 |
|---|---|---|---|
| webview（Chromium 4~5 进程） | 395（地板 305） | **UI 税** | 换成 Qt |
| launcher（pywebview + pythonnet/CLR） | 116 | **UI 税** | 冻结包瘦身 + 不再 import webview |
| backend（FastAPI + 场景图） | 122 | 业务 | 不动 |
| other（conhost + venv 垫片） | 37 | Windows 进程模型 | 不动 |
| ocr_worker（运行中） | 168~195 | ORT arena | 不动（B+F 已实现按需回收） |

### 1.2 PySide6 体积（2026-12-06 新增实测）

| 项 | 数值 |
|---|---|
| `PySide6-Essentials` wheel | **78.1MB**（+ `shiboken6` 1.2MB） |
| 解压后 | **210.0MB** |
| 裁剪到最小（Core/Gui/Widgets/Svg + 必要插件） | **Python/ 59.9MB + shiboken6/ 3.0MB = 62.9MB** |
| deflate 压缩 | **26.4MB**（lzma2/ultra64 通常再小 10~15% → 估 23~25MB） |
| 裁剪后能否运行 | ✅ 探针 exit 0，UI 与两处表格正常渲染 |

### 1.3 热更新链路（这是选 Qt 而不是 WPF 的决定性理由）

- `frontend/dist` 是**被 git 跟踪的**（26 个文件），所以 Vue 才能随"热更新只带源码 zipball"的通道一起发。
- **Qt 的 UI 就是 `ui/*.py` + `ui/resources/*.qss`**，天然在 zipball 里 → **UI 改动继续可热更新，发布节奏不变**。
- WPF/.NET 的 exe/dll 进不了这个通道：UI 改一行就得发 123MB 整包 → 会锁死现在 v0.17.x/0.18.x 小步发布的方式。**这是否决 WPF 的唯一但充分的理由。**
- 附带的开发期收益：Qt 页**没有构建步骤**（不再 `vite build` + 提交 dist + 处理 `C:\WINDOWS\TEMP\esbuild-*` 权限问题）。

### 1.4 launcher 是 PyInstaller 冻结的（决定进程结构）

冻结的 `launcher.exe` 打包的是"本文件 + 解释器 + 运行时依赖"，**不能 import PySide6**（不在包里）。
所以 **Qt UI 必须像 backend 一样，由 `_internal` 里的 venv python 以子进程方式跑**——这反而是好事：
launcher 从此不需要 pywebview/pythonnet（冻结包变小、启动更快），UI 与 backend 同构、同一套热更新。

---

## 2. 目标架构

```
launcher.exe（PyInstaller 冻结，不再 import webview）
│  职责：单实例锁 / pid 文件 / 选空闲端口 / 拉起并监控子进程 / 轮询 restart_request.json / 退出清理 adb
├─ python.exe ui/main.py --port 4199        ← Qt 主窗（core+gui+widgets，~110~140MB）
├─ python.exe backend/main.py               ← FastAPI（122MB，不变）
│   └─ ocr_worker.exe                       ← 按需（B+F 已有）
└─ python.exe -m ui.webwindow <url>         ← 按需：资源管理/场景图/编辑器（pywebview+WebView2，~516MB）
```

启动时序：`launcher` → 起 backend → `wait_port` 就绪 → 起 Qt UI（带 `--port`）→ UI 首帧。
冷启动目标 ≤5s（现状 6~8s，因为少了 pywebview/CLR 初始化）。

### 2.1 目录结构（新增 `ui/`，与 `backend/` 平级）

```
ui/
├── main.py                 # 入口：QApplication + 主题 + DPI + 参数解析（--port/--debug-css）
├── app.py                  # 主窗口装配：侧栏 + 页面栈 + 全局状态
├── api/
│   ├── client.py           # 唯一通信出口：HTTP(requests) + WS(websockets) + v1 协议解析
│   └── protocol.py         # 帧解析（对齐 frontend/src/api/ws/protocol.ts）
├── models/                 # 纯数据类：LogLine / TaskRow / ConfigRow / Snapshot
├── views/
│   ├── dashboard.py        # 总览
│   ├── config_detail.py    # 配置详情（含任务参数面板动态渲染 INT/BOOL/COMBOX）
│   ├── log_panel.py        # 日志面板（QTableView + 自定义 delegate）
│   └── settings.py         # 全局设置
├── dialogs/
│   ├── update.py           # 更新弹窗（提交列表/分支选择/倒计时/回滚/进度）
│   ├── startup_notice.py   # 启动引导（10s 倒计时）
│   └── screenshot_limit.py # 截图超限
├── widgets/                # 复用：卡片 / 状态灯 / 确认框 / 空态 / 加载态
├── webwindow.py            # 起 WebView2 子进程（pywebview），单例 + 关闭即回收
└── resources/
    ├── theme.py            # 颜色/圆角/间距常量（QSS 的"变量表"）
    └── app.qss             # 由 theme.py 渲染（QSS 没有变量，用模板替代）
```

### 2.2 通信：全部复用现有协议，零后端改动

| 用途 | 端点 | 备注 |
|---|---|---|
| 配置 CRUD | `/api/configs/*` | 不变 |
| 任务列表/启停/手动执行 | `/api/tasks/*`、`/api/scheduler/*` | 含 `?force=true` 语义 |
| 全局设置 | `/api/settings` | 不变 |
| 版本/更新/回滚/日志历史 | `/api/utils/version`、`/api/update/*`、`/api/utils/log-history` | V18 更新走签名 manifest（stable），不再有 branch 热更新 |
| 设备 | `/api/device/*` | 不变 |
| 资源（**只给 WebView2 用**） | `/api/resource/*` | Qt 侧不碰 |
| 实时 | `ws://127.0.0.1:<port>/ws/logs`、`/ws/status` | 见下 |

WS 客户端必须实现（对齐 `frontend/src/api/ws/protocol.ts`）：

1. 连接后发 `subscribe` 帧协商 **v1 信封**（`{v,type,seq,ts,config_id,payload}`）；未协商前服务端只发 legacy 帧。
2. 处理帧：`hello`（版本/能力）、`log.batch`（`entries[]`+`dropped`）、`status`、`task.state`、
   `scheduler.snapshot`、`screenshot.limit`、`error`；未知 `type` 必须忽略（前向兼容）。
3. 30s 一次 `ping` 文本帧；断线 3s 重连；**重连成功后拉 `/api/utils/log-history` 补齐**，
   去重键与前端一致：`floor(ts/1000):level:logger_name:message`。
4. **不在 UI 线程里跑 asyncio**：`websockets`（已在 `backend/requirements.txt`，v16.1.1，**零新增依赖**）
   跑在 QThread 的独立事件循环里，用 `Signal(dict)` 把帧投递到 UI 线程。
   > 刻意**不用** `PySide6.QtWebSockets`：它在 `PySide6-Addons` 包里（要再下 ~150MB 并裁剪），
   > 而 `websockets` 已经在依赖里。

---

## 3. 前后端分离：保留什么、丢什么（强制手段）

### 3.1 定义

| 分离层 | 现状 | Qt 版 | 结论 |
|---|---|---|---|
| **进程分离** | backend 独立子进程 | 不变（还是独立子进程） | ✅ 保留 |
| **协议分离** | HTTP + WebSocket + v1 信封 | 完全不变，Qt 就是另一个 WS/HTTP 客户端 | ✅ 保留 |
| **语言/渲染分离** | TS/HTML/CSS ↔ Python | 变成 Python/QSS ↔ Python（后端仍是独立进程） | ⚠️ 丢失 |
| **调试工具** | 浏览器 DevTools | Qt 日志 + 可选 Qt Designer | ⚠️ 丢失 |

**"前后端分离"在本项目里从来不是"语言分离"，而是"进程 + 协议"** —— 那一层一字节都不动。

### 3.2 用测试把分层焊死（新增门禁）

`test_scene/verify_qt_layering.py`（纯 AST，随全量批处理自动发现）：

1. `ui/**` 不得出现 `import backend` / `from backend`（UI 只能走 HTTP/WS）；
2. `http://127.0.0.1` / `ws://127.0.0.1` 只允许出现在 `ui/api/client.py`；
3. `ui/views/**` 不得直接 import `ui/api/client.py` 的具体函数（必须经 `models` 或注入的 client 实例）；
4. `backend/**` 不得 import `ui.*`（反向依赖一律禁止）；
5. 灵敏度自检：临时注入一条 `from backend.main import app` 必须让脚本 FAIL。

### 3.3 开发期仍然前后端分开跑

```powershell
# 终端 A：后端（改了后端就重启它）
.\.venv\Scripts\python.exe -m uvicorn backend.main:app --host 127.0.0.1 --port 4299
# 终端 B：Qt UI（改了 UI 只重启它，1 秒级；--debug-css 会在 QSS 变更时热重载样式）
.\.venv\Scripts\python.exe -X utf8 -m ui.main --port 4299 --debug-css
```

> 对比现状：改一个 Vue 组件要 `vite build`（约 10~20s）+ 提交 `dist`。Qt 这边改 `.py` 只需重启 UI 进程，
> 改 `.qss` 甚至不用重启。**这是重构的额外收益，不只是省内存。**

---

## 4. 分阶段计划（P0~P7）

> 人日为"单人、含自测"；本项目一直有 AI 协作 + 回归脚本门禁，**日历时间通常可压到人日的 1/2~2/3**。

### P0 探针与前置验证（2 天）

| 内容 | 产出 |
|---|---|
| ① 裁剪可行性（已做，见附录 A） | 62.9MB / deflate 26.4MB |
| ② Qt UI 内存基线（已做） | 107.6MB 稳定、首帧 0.6s |
| ③ WebView2 子窗口从 Qt 里 spawn 的启动耗时与回收 | 目标 ≤2s，关闭后 WebView2 进程组归零 |
| ④ QSS 观感样张（侧栏/卡片/表格/日志三色） | 截图，确认"能接受视觉变化" |

**验收**：四项数字写回本文档 §附录 A；任何一项不达标 → 停止，退回"只做 P1"。

### P1 前端治理（Vue 侧，1 周）—— **不白做**

混合方案里资源页仍然是 Vue，所以这一档的投资两边都吃得到：

| 项 | 位置 | 收益 |
|---|---|---|
| 去掉 `ResourceGraph`/`ResourceSceneEditor` 的 `keep-alive` | `frontend/src/App.vue:8` | −20~50MB（离开即卸载 d3-force + canvas + 962 缩略图） |
| 日志虚拟滚动（只渲染视口 ±20 行） | `LogPanel.vue` | 峰值 −300~500MB |
| 日志环形缓冲（展开历史走 `/log-history` 分页） | `api/ws/index.ts` | −10~20MB |
| 资源页图片并发解码上限 6 张 | `ResourceManager.vue` | −5~10MB |

**验收**：现有 `verify_frontend_log_memory.py`（14 项）全绿 + 新增 2 项（虚拟滚动窗口、环形缓冲）；
战斗轮（2 万行）整树峰值 ≤1000MB。

### P2 Qt 骨架 + 通信层（1.5 周）

- `ui/main.py`：QApplication、DPI（per-monitor v2）、字体（对齐现在 15px 基准）、主题（`theme.py` + `app.qss`）。
- `ui/api/client.py`：HTTP（`requests` + `QThreadPool`）、WS（`websockets` in QThread）、协议 v1、
  重连、历史补齐、错误提示（统一 `confirm()/notice()` 封装）。
- `launcher.py` 改造：`webview.create_window()` + `webview.start()` → `Popen([py_exe, "-m", "ui.main", "--port", str(port)])` + `proc.wait()`；
  `_poll_restart_request` 的 `window.destroy()` → `ui_proc.terminate()`；冻结包去掉 pywebview 依赖。
- **保留回滚开关**：`setting.ini [助手设置] UI后端 = qt|vue`，P5 之前两条路都能走。

**验收**：`launcher --selftest` 通过；起 UI 能在终端看到 WS 日志帧；进程树 = launcher + ui + backend；
UI 崩溃后 launcher 自动重启 UI 一次并写日志。

### P3 四个页面（2.5~3.5 周）

顺序按"95% 的观看时间在哪里"排：**日志面板 → 总览 → 配置详情 → 设置**。

| 页面 | 关键控件 | 难点 |
|---|---|---|
| 日志面板 | `QTableView` + `QAbstractTableModel` + 自定义 delegate（级别染色）、过滤/搜索、折叠、"更早的 N 行"、自动跳底、截图开关、按配置隔离 | 折叠与虚拟滚动的兼容；`appendRows` 必须 `beginInsertRows/endInsertRows` |
| 总览 | 配置卡片（`QFrame`）+ 任务状态表 + 快捷"立即执行" | 只靠 `scheduler.snapshot` 驱动，**不轮询** |
| 配置详情 | 配置列表 + 任务表 + **参数面板动态渲染**（读 `src/DefaultConfig.json` 的 schema：INT/BOOL/COMBOX）+ 预设编辑器 | schema 驱动的表单生成器（约 300 行，一次写好四页复用） |
| 设置 | `QFormLayout` + 路径选择（`QFileDialog`）+ OCR 加速/低内存、更新源/分支、日志上限等 | 与 `setting.ini` 的读写语义完全对齐（不做二次解释） |

**验收**：与 Vue 版逐项对照表（新增 `docs/ui-parity-checklist.md`），8 页 × 功能点全绿；
每页都有"操作 → backend 日志"的证据；参数面板对 `DefaultConfig.json` 新增参数**零代码**即可渲染。

### P4 弹窗与更新流（1 周）

- 更新弹窗：提交列表（首行 + `full_message` tooltip）、分支选择（非 v17 需 10s 倒计时 + 二次确认）、
  回滚（云端/本地包两类）、进度轮询（`/update-status`，失败回退 `/rollback-status`）。
- 启动引导（10s 倒计时不可关闭）、截图超限（只能手动关）、删除/覆盖类二次确认。

**验收**：`update_service` 的状态机全路径手工回归（check → apply → status → 重启）+ 回滚故障注入用例仍 PASS；
文案与 Vue 版逐字一致（防"重写后文案漂移"）。

### P5 资源页 WebView2 子窗口（3~5 天）

- `ui/webwindow.py`：`Popen([py_exe, "-m", "ui.webwindow", url])`，单例（已开则 `SetForegroundWindow`），
  关闭后进程退出 → WebView2 进程组归零；`WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS` 由 launcher 写进环境（子进程继承）。
- URL：`http://127.0.0.1:<port>/#/resourcemanager`、`#/resource-graph`、`#/resource-scene/<id>`。
- 首次点击提示"资源编辑器打开需要 1~2 秒"（可设置关闭提示）。

**验收**：点开 ≤2s；关闭后 10s 内 WebView2 全部进程消失、整树回到 ≤300MB；连续开关 5 次无残留。

### P6 打包、热更新与回归（1~1.5 周）

见 §5 和 §6。

**总工期：P0~P6 ≈ 38~55 人日（8~11 周）；AI 协作下日历约 4~6 周。**

### P7（可选，见 §9）资源编辑器 Qt 化

---

## 5. 打包与热更新改造

### 5.1 `build/build_release.py`

1. `.venv-build` 安装 `PySide6-Essentials==6.12.1`（`requirements-dev.txt` 里**固定版本**，与现有规则一致）。
2. 新增 `RUNTIME_PRUNE_PATTERNS`（`Lib/site-packages/PySide6/…`，每条带原因）：

| 删除 | 理由 |
|---|---|
| `qml/`、`Qt6Qml*.dll`、`Qt6Quick*.dll`、`Qt*.pyd`（Qml/Quick/QuickWidgets） | 不用 QML，纯 Widgets |
| `opengl32sw.dll`（19.7MB） | Widgets 走 raster 引擎，不需要软件 OpenGL |
| `translations/`（13.6MB） | 界面文案全是我们自己的字符串 |
| `metatypes/`、`typesystems/`、`include/`、`scripts/`、`support/`、`glue/`、`doc/` | 开发期/工具链文件 |
| `Qt6Designer*.dll`、`QtDesigner.pyd`、`qmlls.exe`、`qmlformat.exe`、`designer.exe` | 工具，不随包运行 |
| `Qt6OpenGL*.dll`、`QtOpenGL.pyd`、`Qt6Labs*.dll`、`Qt6Lottie*`、`Qt6Test.dll`、`Qt6PrintSupport` | 未使用模块 |
| `plugins/sqldrivers`、`plugins/designer`、`plugins/qmltooling`、`plugins/tls`、`plugins/generic`、`plugins/vectorimageformats` | 未使用插件 |
| `*.pyi`、`*.dist-info`、`__pycache__` | 类型存根与元数据 |

**必须保留**（删了直接起不来）：`Qt6Core.dll`、`Qt6Gui.dll`、`Qt6Widgets.dll`、`Qt6Svg.dll`、
`QtCore.pyd`、`QtGui.pyd`、`QtWidgets.pyd`、`QtSvg.pyd`、`pyside6.abi3.dll`、
**`resources/icudtl.dat`（10MB，Qt6Core 的 ICU 数据，缺了 Qt 起不来）**、
`plugins/platforms/{qwindows,qdirect2d,qoffscreen}`、`plugins/styles/qmodernwindowsstyle.dll`、
`plugins/imageformats/{qico,qjpeg,qsvg,qgif}`、`plugins/iconengines/qsvgicon.dll`、`msvcp140*/vcruntime140*`。

3. `_verify_runtime()` 增加导入自检：`PySide6.QtCore/QtGui/QtWidgets/QtSvg` + `QApplication([])` 构造
   **用运行时自己的解释器、`QT_QPA_PLATFORM=offscreen`** 跑（删过头直接构建失败，沿用现有机制）。
4. `test_scene/verify_installer_size_trim.py` 增加 PySide6 体积预算（≤65MB）与"icudtl.dat 存在"断言。

### 5.2 launcher 冻结包

- 去掉 `webview`、`pythonnet`、`clr_loader`（不再 import），改为 `Popen(venv python, -m ui.main)`。
- 预期：launcher 冻结包与 RSS 双降（116MB 的 pywebview 宿主彻底消失）。

### 5.3 热更新

- `ui/**` 全部 git 跟踪 → 随 zipball 热更新（与 backend 同级待遇）。
- `ui/resources/*.qss` 是数据文件，同样在包内；`--debug-css` 只用于开发。
- **新增约束**：以后改 UI 只提交 `ui/*.py`，不需要 `vite build`；资源页（Vue）仍按老流程提交 `frontend/dist`。

---

## 6. 回归与测试

| 新增脚本 | 断言 |
|---|---|
| `verify_qt_layering.py` | §3.2 的四条 + 灵敏度自检 |
| `verify_qt_widgets_smoke.py` | `QT_QPA_PLATFORM=offscreen` 下构造主窗/四页/三弹窗不抛异常（≈7 项） |
| `verify_qt_log_model.py` | 日志模型：追加/上限/折叠/去重键/`beginInsertRows` 配对（≈12 项） |
| `verify_qt_param_form.py` | `DefaultConfig.json` schema → 控件映射（INT/BOOL/COMBOX、最小值/最大值/当前值、描述） |
| `verify_webwindow_lifecycle.py` | 子窗口单例/URL 路由/关闭回收（用假 Popen 注入，不真起窗） |
| `verify_ui_memory_budget.py` | 起 Qt UI + backend（或读其自报 RSS），断言整树 ≤300MB 空载；防回退 |

保留：`verify_frontend_log_memory.py`（资源页仍用 Vue）、`verify_webview_flags.py`（子窗口仍用 WebView2）。

---

## 7. 风险与回滚

| 风险 | 概率 | 影响 | 对策 |
|---|---|---|---|
| 视觉/交互不如 Naive UI（QSS 表现力弱） | 高 | 中 | P0 先出样张确认；颜色/圆角/间距抽到 `theme.py`；接受"近似"而非 1:1 |
| `_prune_runtime` 删过头导致安装版起不来 | 中 | 高 | `_verify_runtime` 用运行时解释器 + offscreen 构造 `QApplication`，构建期就失败 |
| 日志面板虚拟滚动 + 折叠的兼容 | 中 | 中 | 先把模型层单测写死（`verify_qt_log_model.py`），再写 delegate |
| 热更新后 UI 进程不重启（还是旧代码） | 中 | 中 | 复用现有 `restart_request.json`：更新完成 → launcher 杀 UI + 后端 → 重启自己 |
| 安装包涨到 ~148MB 引起用户不满 | 中 | 低 | 文档明示"用 25MB 换 400MB 内存"；`docs/installer-size-analysis.md` 补一节 |
| Qt 崩溃后黑窗无提示 | 低 | 中 | launcher 监控 UI 退出码 → 自动重启一次 + 托盘/提示窗告知原因 |
| 重写期功能漂移（Vue 与 Qt 行为不一致） | 高 | 中 | `docs/ui-parity-checklist.md` 逐项对照；文案逐字比对脚本 |

**回滚**：P5 之前 Vue 版完整保留，`setting.ini` 的 `UI后端 = vue|qt` 一键切回；
P6 之后回滚 = 重装上一版安装包（已有 `update_packages` 回滚链路）。

---

## 8. 里程碑

| 阶段 | 人日 | 里程碑判据 |
|---|---|---|
| P0 | 2 | 四项探针数字达标（尤其 WebView2 子窗口 ≤2s） |
| P1 | 5 | 峰值 ≤1000MB；`verify_frontend_log_memory` 16 项绿 |
| P2 | 7 | `launcher --selftest` + UI 空壳连上 WS |
| P3 | 15~20 | 四页功能对照表全绿 |
| P4 | 5 | 更新/回滚全路径回归 |
| P5 | 3 | 子窗口 ≤2s + 关闭归零 |
| P6 | 6 | 安装包 ≤160MB；安装后冷启动 ≤5s；热更新后 UI 生效 |

---

## 9. P7（可选）：资源编辑器 Qt 化成本

| 子功能 | Qt 实现 | 人日 |
|---|---|---|
| 场景树 + 元素表格 | `QTreeView`/`QTableView` + `QAbstractTableModel`（天然虚拟化） | 4~6 |
| 底图显示 + 元素染色框 | `QGraphicsView` + `QGraphicsPixmapItem` + 自定义 item | 3~4 |
| 框选新建元素（拖拽建框、坐标换算、模板裁剪保存） | `QGraphicsScene` 事件 + `QImage.copy` | 4~6 |
| OCR 区域绘制/编辑 | 复用上一项 | 2~3 |
| 元素属性面板（动态表单/类型切换/校验） | `QFormLayout` + 复用 P3 的表单生成器 | 3~4 |
| 元素迁移（多选/跨场景拖拽） | `QAbstractItemModel` 拖放 | 3~5 |
| 边管理（增删/方向/批量） | `QTableView` + 图形交互 | 3~4 |
| **场景图（200 节点力导向/缩放/双击进入）** | 移植 d3-force（~200 行 Python）+ `QGraphicsView` | **8~12** |
| 图片上传/预览/缓存（替代 objectURL） | `QPixmapCache` + `requests` | 2~3 |
| 回归对照（与 Vue 版逐项） | `pytest-qt` + 手工核对 | 5~8 |
| **合计** | | **37~55 人日（8~11 周）** |

**结论**：
- 从**内存**看：只在"编辑资源时"省 ~400MB，而编辑是低频操作 → **不划算**；
- 从**依赖收敛**看：能彻底删掉 pywebview/pythonnet/WebView2 依赖、少一类"缺 WebView2 运行时"的支持问题 → **有边际价值**；
- **触发条件**（任一满足再启动）：① 混合形态跑满 3 个月，资源页使用频率 >10%；② WebView2 依赖成为真实的支持负担（例如目标环境没有 WebView2 运行时）。

---

## 附录 A：本轮实测记录与复现命令（2026-12-06）

```
[PySide6-Essentials 6.12.1] wheel 78.1MB + shiboken6 1.2MB
[解压]                      210.0MB
[裁剪后]                    PySide6/ 59.9MB + shiboken6/ 3.0MB = 62.9MB
[deflate Optimal]           26.4MB   （⇒ lzma2/ultra64 估 23~25MB）
[裁剪后运行]                exit 0；侧栏 + 40 行任务表 + 200 行日志表 + 工具栏正常
[Qt 探针 RSS]               0.8s / 3.0s / 6.0s = 107.6 / 107.6 / 107.7MB（稳定不涨）
[Qt 探针耗时]               QApplication 31ms，build+show 596ms
```

```powershell
# 1) 取轮子（清华源）
.\.venv\Scripts\python.exe -m pip download PySide6-Essentials --only-binary=:all: --dest $env:TEMP\pyside_probe
# 2) 解到临时目录并按 §5.1 的白名单裁剪（脚本见下）
# 3) 跑探针（探针源码：%TEMP%\xuan_probe\qt_probe.py）
$env:PYTHONPATH="$env:TEMP\pyside_min"; $env:QT_QPA_PLATFORM="windows"
.\.venv\Scripts\python.exe "$env:TEMP\xuan_probe\qt_probe.py" out.txt
```

> 注意：探针用的是**真实 windows 平台插件**（不是 offscreen），所以 107.6MB 含窗口/合成层开销，
> 与真机观感一致；browser/gpu 那种 ±20MB 记账波动在 Qt 单进程里不存在。

## 附录 B：Vue → Qt 控件映射

| Vue / Naive UI | Qt |
|---|---|
| `n-card` | `QFrame` + `QVBoxLayout` + QSS(`border-radius`) |
| `n-data-table` | `QTableView` + `QAbstractTableModel` + `QSortFilterProxyModel` |
| `n-input` / `n-select` / `n-switch` | `QLineEdit` / `QComboBox` / `QCheckBox`（自定义 `QAbstractButton` 做开关样式） |
| `n-message` / `n-dialog` / `n-notification` | 统一封装 `notice()/confirm()`（`QMessageBox` 或自绘 `QDialog`） |
| `n-tooltip` | `QToolTip` |
| 日志面板（列表 + 染色 + 折叠） | `QTableView` + 自定义 `QStyledItemDelegate` |
| 侧栏路由 | `QStackedWidget` + `QToolButton`（或 `QListWidget`） |
| 场景图/场景编辑器 | **保留 Vue（WebView2 子窗口）** |
