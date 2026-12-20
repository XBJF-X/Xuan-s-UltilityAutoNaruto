# 三个问题实施记录（更新 SSL / Android 14 启动 / UI 自适应与卡片日志）

- 日期：2026-12-21
- 基线：`dev` `51a78ab4`（基于 `v0.18.8` / `ca59aa6d`）
- 依据：`docs/review-three-issues-2026-12-21.md` 审查报告 + 用户当轮确认的 7 项决策
- 范围：问题 1（更新 TLS 信任兜底）、问题 2（Android 14 启动兼容）、问题 3（UI 启动自适应 / 卡片三档 / 日志折叠 / 隐藏 UI 持久化）
- **本地提交，未 push、未 bump 版本、未触发发布**；旧 `0.18.6` 用户仍需手动安装（用户已决定不做镜像）。

## 0. 用户确认的决策

| 编号 | 决策 | 落地 |
|---|---|---|
| 1 | 中档卡片 = **线性 ×0.75** | `card_metrics("medium")`：宽/高/封面/内边距/字号/圆角均按 0.75 线性缩放 |
| 2 | 小档 = **紧凑两行卡片，预设进度保留** | 无封面；第一行状态角标 + 用户名 + 失败标签；第二行任务/下次时间/预设进度；进度条保留 |
| 3 | 做**启动自动 UI 缩放** | `ui/startup.py` + `ui/main.py`：按可用逻辑尺寸选 1.25/1.10/1.00/0.90 |
| 4 | 卡片档位选择器放**现有顶部行右侧** | 首页 head 行 `tabs … stretch → 大/中/小 → 新建按钮`，不新增行高 |
| 5 | 卡片/日志状态可放 `DefaultSetting.ini`，**不在全局设置页显示**，保存折叠形态 | `卡片大小`/`日志折叠`/`日志高度` 为 hidden 设置；只经设置 API/ini 读写，schema/生成页不暴露 |
| 6 | 更新问题**不建设镜像**；受影响用户手动安装；**系统信任兜底默认开启** | `http_trust.get`：默认 requests/certifi 校验失败后自动用系统信任库重试一次 |
| 7 | 确认应用启动设计；可下载 Android 14 雷电模拟器自测 | 已下载官方 LDPlayer 14 并在 Android 14 (SDK 34) 实测 helper |

---

## 1. 问题 1：V18 更新证书校验失败

### 1.1 实现

新增共享模块 `backend/runtime/http_trust.py`：

- 保留既有红线 `UPDATE_VERIFY_TLS = True`；**任何路径都不使用 `verify=False`**；
- 信任源顺序：
  1. `XUAN_CA_BUNDLE`（可选，指向存在且可读的 PEM 文件时优先）；
  2. requests 默认 CA（`verify=True`，兼容 `REQUESTS_CA_BUNDLE`/`CURL_CA_BUNDLE` 环境）；
  3. 系统信任库（`ssl.create_default_context()`；Windows 加载系统 ROOT/CA）；
- 仅在证书校验类失败（`SSLCertVerificationError` / 证书错误链）时切换下一信任源一次；普通 TLS 握手/网络/HTTP 错误不重试，直接抛出；
- 所有信任源都失败时抛 `TLSVerificationError`，附带主机名、各次失败摘要与**脱敏诊断**：`certifi` 版本/路径、系统 CA 数量、代理/CA 环境变量**是否设置**（不打印 URL/凭据）；
- 只允许 HTTPS URL（非 HTTPS 直接 `ValueError`）；
- `sources.fetch_manifest` 与 `stager.download_file` 改为调用 `http_trust.get`；manifest Ed25519 验签、artifact SHA256/大小校验、zip 安全解压逻辑不变。

用户现场对应：`manifest`（github.io）原先可通过 certifi，artifact（github.com）因本机信任链报
`CERTIFICATE_VERIFY_FAILED: unable to get local issuer certificate`；修复后默认先按原行为，若证书校验失败则自动改用系统信任库重试（仍验证书与主机名/有效期），成功则继续下载并做原 SHA256/验签校验。

### 1.2 测试

- 新增 `test_scene/verify_update_tls_trust.py`（11 tests，全部 fake，不访问网络）：
  - 默认一次成功必须 `verify=True`；
  - 默认证书失败 → 系统 `SSLContext` 重试成功，记录 warning；
  - 全部失败 → `TLSVerificationError` 带主机名/certifi/系统 CA/原始错误，且所有调用 `verify` 均非 False；
  - 非证书 SSL 错误不重试；HTTP 拒绝；`XUAN_CA_BUNDLE` 优先及失败回退；诊断不泄露代理凭据；
  - `stager.download_file` 端到端回退与 SHA256 校验；`sources.fetch_manifest` 路由；`stage_artifact` 保留根因文本。
- `test_scene/verify_security_hardening.py` 增补 `test_v18_update_uses_verified_http_helper`：
  - AST 扫描 `http_trust.py`/`sources.py`/`stager.py`，禁止 `verify=False`；
  - `sources/stager` 不得直接 `requests.get`，必须走 `http_trust.get`；
  - `http_trust.UPDATE_VERIFY_TLS is True`。
- 既有 `verify_v18_update_engine.py`、`verify_v18_manifest_signature.py` 保持通过。

### 1.3 未做/边界

- 不做 artifact 镜像（用户决策 6）；旧 `update_service.py` 遗留更新路径未改，当前 V18 更新对话框走 `/api/update/*` → `update_v18`。
- 仍停留在 `0.18.6` 且下载失败的机器无法靠新代码自更新，需要手动安装包（用户已接受）。
- 未在用户 `D:\Games\Xuan` 现场复测（本机不可访问）；离线模拟失败链 + 真实 Dev 网络链路可用性由后续更新验证覆盖。

---

## 2. 问题 2：Android 14 `monkey` 不可用

### 2.1 实现

新增共享 helper `backend/runtime/app_launcher.py`（唯一启动实现）：

1. `cmd package resolve-activity --brief -a android.intent.action.MAIN -c android.intent.category.LAUNCHER -p <pkg>`；
   若未解析到组件，再试位置参数兼容写法；
2. 解析出组件 → `am start -n <pkg/Activity>`；
3. 隐式兜底 `am start -a android.intent.action.MAIN -c android.intent.category.LAUNCHER -p <pkg>`；
4. 旧设备最后兜底 `monkey -p <pkg> -c android.intent.category.LAUNCHER 1`。

要点：

- 使用项目自带 adb（`build_adb_command`），显式 `-s serial`，Windows `CREATE_NO_WINDOW`；
- 每条命令检查**退出码 + 输出**：`am start` 输出含 `Error:`/`does not exist`/`unable to resolve` 等判失败；`monkey` 输出含 `inaccessible`/`not found`/`no activities found`/`monkey aborted` 判失败；
- 总预算 25s（`launch_app(timeout=25)`），单条上限 6s/12s，超时/异常都记录到失败摘要；
- 失败消息汇总各步原因（例如 `... am start 隐式启动失败: ...；monkey 兜底失败: /system/bin/sh: monkey: inaccessible or not found`），不再静默；
- 成功消息包含实际方式（`am start -n ...` / `am start 隐式 Intent` / `monkey 兜底`）。

接入全部 3 处旧 monkey 调用：

| 位置 | 改动 |
|---|---|
| `backend/api/device.py::_launch_game` | 委托 `launch_app(serial, "com.tencent.KiHan", timeout=25)`；`_serial_has_game` 改为 `package_installed`（同一 helper 模块，复用 `pm list packages`） |
| `backend/core/legacy/Control/MiniTouch.py::app_start` | 删除 `self.adb.app_start`（adbutils→monkey 且不查返回值）；改为 `launch_app(self.serial, pkg)`，失败记录 warning 并 `raise RuntimeError(message)` |
| `backend/core/legacy/Control/ADB.py::app_start` | 改为 `launch_app(self.device_serial, pkg)`，失败记录 error 并抛 `RuntimeError` |

因此启动门禁（`game_ready_gate`）、恢复 L2 `restart_game`、任务层调用 `app_start` 都能感知失败；`ControlManager.app_start` 不再把底层失败当成功返回 True。

### 2.2 测试

- 新增 `test_scene/verify_app_launcher.py`（16 tests，fake runner）：
  - 组件解析（短/全/priority 同行/错误包/空）；命令 argv 为扁平字符串且带 `-s serial`；
  - resolve→`am start -n` 成功时不调用 monkey；`-p` 失败走位置参数；解析失败走隐式 `am start`；
  - 显式成功但输出 `Error:` 判失败；应用已在前台的 warning 判成功；
  - Android 14 monkey 缺失时失败消息包含 `inaccessible or not found`；旧设备 monkey 兜底成功；
  - monkey rc0 但 `No activities found` 判失败；runner 异常不逃逸；缺失串口/包名；
  - `package_installed`；`MiniTouch.app_start` 成功委托 / 失败抛 `RuntimeError`。
- 更新 `test_scene/verify_thumbnail_api.py::LaunchGameArgvTest`：API 层改为断言委托共享 helper（串口/包名/25s 超时/返回值）；具体 argv 由新测试覆盖。
- 既有 `verify_game_ready_gate.py`、`verify_recovery_state_machine.py`、`verify_share_app_close.py`、`verify_thumbnail_api.py` 全部通过。

### 2.3 Android 14 真机自测

按用户授权下载官方 **LDPlayer 14.1.0.3.0**（Android 14）：

- 官方安装包：`https://lddl01.ldmnq.com/download/leidian14/ldinst_14.1.0.3.0.exe`
  - 大小：`754,537,952` bytes；SHA256：`17B400773CC69295DEB2585626ABE402BCE8998F3872F7AB9A41B07D08CE2FD6`；
  - `Get-AuthenticodeSignature`：`Valid`（CN=JUST OKAY LIMITED）。
- 安装器 `/S` 静默参数无效（弹出 GUI“雷电模拟器”，已关闭）；为不干扰现有雷电9 实例，改为把官方签名安装包内嵌的四个 7z 分卷解出到 `E:\Temp` 并建立测试实例 `XuanTest14`（`system.vdi` 放安装根目录、`data.vdi`/`sdcard.vdi` 在 `vms\leidian0`）。仅使用独立 ADB server `ANDROID_ADB_SERVER_PORT=5137`。
- 实测结果（2026-12-21 05:55–06:00 左右）：

| 检查 | 结果 |
|---|---|
| Android 版本 | `ro.build.version.release=14`，`sdk=34` |
| monkey | `which monkey` 无输出；`/system/bin/monkey: No such file or directory` |
| 旧实现 monkey 命令 | `rc=127`，stderr `/system/bin/sh: monkey: inaccessible or not found`（与用户日志一致）；helper 判失败 |
| 新 helper 启动 `com.android.settings` | `ok=True`，实际执行：`cmd package resolve-activity --brief ... -p com.android.settings` → `am start -n com.android.settings/.Settings`，**未调用 monkey** |
| 启动后前台 | `topResumedActivity=... com.android.settings/.Settings$NetworkDashboardActivity` |
| 隐式 `am start` | `rc=0`，`Starting: Intent { act=MAIN cat=[LAUNCHER] pkg=com.android.settings }` |
| 缺失游戏包 `com.tencent.KiHan` | helper 返回 `False`，消息含 `No activity found`、`am start 隐式失败 ... Error: Activity not started`、`monkey 兜底失败: /system/bin/sh: monkey: inaccessible or not found`；`package_installed` 返回 False |
| 旧 monkey helper 判定 | `_monkey_ok(rc127)` 为 False |

说明：测试用的 Android 14 实例未安装火影 APK，因此 `/game/start` 的 `_serial_has_game` 前置检查在本机返回“未检测到火影”；但启动 helper 的 resolve / 显式 am start / 隐式 am start / 失败汇总及 monkey 缺失场景均在真实 Android 14 上验证通过；`MiniTouch.app_start` 的失败抛错/成功委托由 `verify_app_launcher.py` 单测覆盖，`ADB.app_start` 为同一 helper 的薄封装（失败记录 error 并抛 `RuntimeError`）。测试结束后已关闭并清理临时模拟器目录，未改动现有雷电9 实例与数据。

---

## 3. 问题 3：UI 自适应 / 卡片三档 / 日志折叠

### 3.1 启动自动缩放与窗口自适应

- 新增 `ui/startup.py`（纯函数，便于单测）：
  - `auto_scale_for_available(avail_w, avail_h)`：`>=1600×900 → 1.25`；`>=1440×810 → 1.10`；`>=1280×720 → 1.00`；否则 `0.90`；
  - 使用 `QScreen.availableGeometry()` 的**逻辑像素**（已包含 Windows 缩放/DPR），不再乘 DPR 双重缩放；`device_pixel_ratio` 仅记录/测试；
  - `window_geometry_for_screen(...)`：目标 `min(1380, 90% 可用宽) × min(860, 86% 可用高)`，在可用区域内居中；最小尺寸按 `800×520 × scale` 计算且不超过可用区域；多屏在光标所在屏幕内居中。
- `ui/main.py`：
  - 先创建 `QApplication` → 取 `QScreen`（光标所在屏或主屏）→ 自动档位写入 `XUAN_UI_SCALE` → 再 import `ui.app`（保证 `theme.SCALE`/`CARD_*` 在导入期拿到正确缩放）；
  - `--size` 留空默认自动；显式 `--size` 仍按指定尺寸；`--screenshot`/`--offscreen` 保持确定性默认（1.25、1380×860）；`XUAN_UI_SCALE` 环境变量优先级最高；
  - 自动几何设置 `setMinimumSize` + `resize` + `move`；`--tray` 隐藏启动同样先算好位置。
- `ui/resources/theme.py`：`SCALE` 允许下限由 `1.0` 放宽到 `0.8`（上限 2.0），让 0.90 自动档生效；`px()`/`CARD_*` 随导入期缩放。

### 3.2 卡片三档

- `ui/widgets/cards.py`：
  - 新增 `CardMetrics` / `card_metrics(mode)` / `normalize_card_mode`：
    - `large`：现状（`CARD_W×CARD_H`，含 16:9 封面）；
    - `medium`：`MEDIUM_SCALE=0.75`，宽/高/封面/内边距/字号/圆角/进度条全部线性 ×0.75；
    - `small`：无封面，基准 `200×60`，紧凑两行。
  - `draw_card(..., mode="large")` 兼容旧调用；大档默认绘制逻辑与文案保持原样（旧像素测试通过）。
  - 小档第一行：状态胶囊（浅色底 + 状态色圆点 + 正文色文字）、用户名、失败标签（右上，支持 `失败 N`/`失败·label`）；
    第二行：任务名（运行中）/ `下次 HH:MM`（账号）/预设进度（`a/b` 或 `共 N 个任务`；有任务名时任务左、进度右；无任务名时进度左对齐）；`a/b` 进度条保留在底部。
  - 保留原 `card_progress_text`：账号不显示进度，预设始终保留进度。
- `ui/widgets/card_view.py`：
  - `CardDelegate` 按当前 mode 取 `card_metrics` 的 sizeHint/paint；
  - `CardView` 新增 `size_mode()`/`set_size_mode()`/`card_metrics()`/`preview_enabled`、`size_mode_changed` 信号；`_update_grid` 用当前档位尺寸；切档保留选中并重排一次；
  - 仍为 `QListView` + 自绘 delegate，未退回每卡 QWidget（保住内存优势）。
- 新控件 `ui/widgets/card_size_selector.py`：大/中/小三段 chip，放首页顶部行右侧（`新建` 按钮左边）。
- 预览门控（小档省带宽/CPU）：
  - `MainWindow._refresh_thumbs`：小档 `home.preview_enabled=False` → 停止卡片墙缩略图轮询；
  - `MainWindow._video_wanted`：小档卡片墙返回 `{}`（不订阅 WS 实时画面）；详情页预览仍保持 15fps；
  - 切回大/中档恢复轮询/订阅。

### 3.3 主程序日志折叠

- `ui/widgets/log_view.py`：
  - `LogView(..., collapsible=False)`（默认关闭，详情页日志行为不变）；
  - 折叠按钮位于过滤条最右侧（标题右边保留标题；折叠时隐藏级别/搜索/自动滚动/extra/清空，只留“标题 + 展开按钮”细条）；图标复用 `ExpandLessOutlined`/`ExpandMoreOutlined`，tooltip 切换“折叠日志/展开日志”；
  - **箭头方向（2026-12-21 用户纠正）**：展开态显示向下箭头 `ExpandMoreOutlined`（点击向下折叠）；折叠态显示向上箭头 `ExpandLessOutlined`（点击向上展开）；`collapse_icon_name()` 与测试锁定该语义；
  - 折叠只隐藏内容与控件，日志模型继续接收新日志，不丢数据；`header_height()` 提供头部高度；`collapsed_changed` 信号。
- `ui/app.py`：
  - `log_panel` 保存为 `self.log_panel`；`main_logs = LogView(..., collapsible=True)`；
  - 用户点击折叠/展开：`QVariantAnimation` 180ms OutCubic 调整 splitter 高度（仅用户点击动画；启动恢复/隐藏设置不播动画）；
  - 折叠时面板高度收到“边距 + 标题行”，锁定 `minimumHeight=maximumHeight=目标` 并禁用手柄；展开恢复最小 `px(150)`、清除最大值、启用 handle；
  - 折叠前记录展开高度；启动恢复用保存高度并 clamp 到窗口可用空间；
  - 若设置响应早于窗口 show：记录待恢复状态，`showEvent` 后补恢复（兼容 tray 隐藏启动）；
  - 启动恢复/展开时若“自动滚动”仍勾选则回到底部。
- 持久化（隐藏设置，见 §3.4）：
  - 折叠时保存 `日志折叠=True`、`日志高度=<展开高度>`；展开时保存 `日志折叠=False`；
  - 启动首次 `/api/settings/` 响应恢复折叠状态、展开高度和卡片档位；只应用一次，后续设置轮询/保存响应不覆盖本地状态；用户先操作时立即标记已初始化。

### 3.4 隐藏 UI 状态设置

- `backend/core/config_schema.py`：
  - `SettingField` 新增 `hidden: bool = False`；
  - 新增（不进 `SETTING_GROUPS`、不出现在 `/api/settings/schema`/设置页）：
    - `卡片大小`：choice `large/medium/small`，默认 `large`；
    - `日志折叠`：bool，默认 `False`；
    - `日志高度`：int，默认 `270`，范围 100–2000（沿用项目“越界收敛边界”规则）。
- `src/DefaultSetting.ini`：追加上述 3 个隐藏键（含注释说明仅内部 UI 状态）。
- `backend/tools/generate_settings_schema.py`：`CHOICES`/`CHOICE_LABELS`/`HINTS` 生成时过滤 `hidden`；重新生成 `ui/views/settings_schema_generated.py`（内容无变化）。
- 读写复用现有设置机制：
  - `Setting` 默认合并/校验 `DefaultSetting.ini` + `setting.ini`；`SettingsService` / `GET/PUT /api/settings/` 自动包含隐藏键（无需新 API/新文件）；
  - `MainWindow._apply_hidden_ui_settings` 读 `助手设置` 中隐藏键；`_save_ui_setting` 通过 `PUT /api/settings/` 写回；
  - 设置页仍只渲染生成 schema，不显示这 3 项。
- 更新测试口径：`verify_settings_schema.py` 改为“分组/schema/生成页只覆盖非隐藏字段”，并断言隐藏字段不出现；新增 `verify_ui_hidden_prefs.py`（5 tests）：DefaultSetting 键、hidden 契约、校验/边界、设置页无隐藏行、`SettingsService` 临时 ini 读写/重启回读。

### 3.5 测试与回归

- 新增 `test_scene/verify_ui_adaptive_and_cards.py`（9 tests）：
  - 自动缩放档位/窗口几何（多分辨率/多屏/夹取/居中/最小尺寸）；CLI `--size` 默认自动；
  - 三档 metrics（中=0.75、小无封面）、三档绘制（含预设进度/失败/账号）；
  - 主窗选择器切换、网格变化、选中保留、小档预览门控、详情页预览保留、档位写隐藏设置；
  - 日志折叠：控件隐藏/标题保留/面板锁定/手柄禁用/折叠期间写入不丢/展开恢复高度/持久化与启动恢复/只应用一次。
- `test_scene/verify_log_fold_and_debug_confirm.py`、`verify_home_cards.py`、`verify_preset_ui.py`、`verify_qt_widgets_smoke.py`、`verify_ui_hidden_prefs.py`、`verify_settings_schema.py`、`verify_ui_api_contract.py` 均通过。
- `python -m ui.main --demo --offscreen --screenshot <tmp>` 仍产出 `1380×860`（1.25 档确定性）；临时截图评审覆盖大/中/小、预设小档、折叠细条。
- 最终快速批：`test_scene/_run_verify_batch.py` **180/180 PASS**，耗时 375.5s（2026-12-21，
  `ANDROID_ADB_SERVER_PORT=5137`、`QT_QPA_PLATFORM=offscreen`、测试隔离路径；日志
  `E:\Temp\xuan_batch_20261221_final.log`）；此前一次 179/180 仅因旧 `verify_settings_schema`
  仍按“全部字段可见”断言，已按 hidden 新契约更新并通过。

---

## 4. 改动文件清单

**新增**
- `backend/runtime/http_trust.py`
- `backend/runtime/app_launcher.py`
- `ui/startup.py`
- `ui/widgets/card_size_selector.py`
- `test_scene/verify_app_launcher.py`
- `test_scene/verify_update_tls_trust.py`
- `test_scene/verify_ui_adaptive_and_cards.py`
- `test_scene/verify_ui_hidden_prefs.py`
- `docs/implementation-three-issues-2026-12-21.md`

**修改**
- `backend/services/update_v18/sources.py`、`stager.py`
- `backend/api/device.py`
- `backend/core/legacy/Control/MiniTouch.py`、`ADB.py`
- `backend/core/config_schema.py`
- `backend/tools/generate_settings_schema.py`
- `src/DefaultSetting.ini`
- `ui/main.py`、`ui/app.py`
- `ui/resources/theme.py`
- `ui/widgets/cards.py`、`card_view.py`、`log_view.py`
- `test_scene/verify_thumbnail_api.py`、`verify_security_hardening.py`、`verify_settings_schema.py`

**未做**：artifact 镜像；版本号 bump/tag/push/release；旧 `update_service.py` 迁移；窗口几何持久化（启动每次按屏幕自适应，日志/卡片状态已持久化）。

## 5. 发布/后续注意

- 三个修复均属 app 层，可纳入下一补丁版本（例如 `0.18.9`）；本轮未 bump/tag/push/发布。
- 旧 `0.18.6` 手动安装用户：直接用新安装包覆盖安装；新版本会自动应用系统信任兜底。
- 若用户现场仍失败：查看更新错误中的 `HTTPS 证书校验失败(...)` 诊断串（certifi 版本、系统 CA 数量、代理/CA 环境变量开关），据此判断是否需在 `XUAN_CA_BUNDLE` 指定企业 CA。
- Android 14 上若启动仍失败，现在错误会明确给出 resolve/am start/monkey 各步原因；根据提示检查是否安装火影或模拟器镜像是否限制 `am start`。
- UI 小档停止卡片墙预览；若未来需要在卡片墙显示其他正式标识，仍应保持 delegate 自绘，避免回退每卡 QWidget。
