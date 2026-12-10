# 兜底 / 重试机制专项审查报告

**审查日期**：2026-12-10  
**范围**：`backend/`、`ui/`、`launcher.py` 中所有“失败后重试、异常后降级、缺失时默认值、轮询等待、自动恢复”类机制  
**目标**：区分“外部依赖不可控、只能保留的有界降级”与“本可依靠代码框架或数据资源消除的兜底”，给出可执行的重构建议。

---

## 0. 结论摘要

1. **项目里的重试/兜底不是零散问题，而是 5 类反复出现的模式**：外部瞬态等待、数据缺失、画面时序等待、能力协商、外部服务可用性；另有“防御性默认值”和“多层重试叠加”。
2. **至少发现 3 个结构性缺陷**，不是设计取舍：
   - **控制通道健康总线的分桶键错位**：`MiniTouch` 按串口写健康状态，`RecoveryController._recover_control()` 却读“空串桶”，空桶永远健康 → 327 次 `CONTROL_LOST` 全部“立即恢复（重建 0 次）”，真实 `WinError 10054` 完全没被处理。
   - **设备就绪重试多层嵌套**：`MiniTouch` 内部 3 次、调度器 3 次、adb 等待/预热、API 预检、一键启动链各自等待，用户侧总延迟不可预测，且每层都可能重复清理/重建设备。
   - **`Device.reconnect()` 写了 3 次校验循环，但第一次失败就 `return False`**，实际只校验 1 次。
3. **最值得优先做的不是“继续加兜底”，而是把兜底变成显式状态机**：
   - 控制通道：`READY / DEGRADED / LOST` 单一状态 + 成功/失败/重建事件；
   - 设备就绪：`ADB_SERVER → DEVICE_ONLINE → CONTROL_READY → SCREEN_READY` 单一 `DeviceReadiness`，只保留一个总预算；
   - 启动门禁：用“启动态数据资源”识别加载/更新/登录/维护画面，不再靠“点中央 3 次 + 等 90 秒”；
   - 场景识别：把缺边、启动画面、候选闭包做成资源数据，运行时全量兜底逐步归零。
4. **可完全消除的**：分桶键错位、`Device.reconnect` 循环缺陷、UI 在 WS 已连接时的兜底轮询、场景缺边导致的反复全量扫描、配置损坏时的静默默认值。
5. **不可完全消除、但应框架化的**：adb 冷启动、模拟器启动、网络/更新源、OCR 子进程崩溃、WMI/psutil 缺失；保留有界降级，但必须单一 owner、有状态、有指标、失败即失败。

---

## 1. 审查方法与证据

### 1.1 静态扫描

在 `backend/`、`ui/`、`launcher.py`（排除 `build/`、`del/`、`.update_backup/`、`__pycache__`）中统计：

| 关键词 | 命中 |
|---|---:|
| 兜底 | 156 处 / 54 文件 |
| 重试 | 86 处 / 27 文件 |
| 恢复 | 177 处 / 38 文件 |
| 重建 | 96 处 / 26 文件 |
| 降级 | 35 处 / 21 文件 |
| fallback | 37 处 / 15 文件 |
| retry | 44 处 / 6 文件 |
| 退避 | 13 处 / 4 文件 |
| 未就绪 | 38 处 / 16 文件 |
| `time.sleep()` | 89 处 |
| `while` 循环 | 77 处 |

这些数字包含注释与正常轮询，但足以说明：**等待/重试是当前项目的主要“隐式控制流”之一**。

### 1.2 运行时日志证据

以 `log/拿饭_QQ/2026-12-09/Xuan.log` 为例：

| 日志模式 | 次数 |
|---|---:|
| `[恢复] 开始处理 [CONTROL_LOST]` | 327 |
| `[恢复] 已恢复` | 327 |
| `输入通道已恢复（重建 0 次）` | 327 |
| `MiniTouch 重建成功` | 1 |
| `启动就绪门禁未通过` | 3 |
| `跳转...未生效` | 184 |

`log/玄不救非/2026-12-08/Xuan.log` 同样有 31 次 `CONTROL_LOST` 后立即“重建 0 次恢复”。

这不是偶发：**任务每 20~40 秒被停一次，恢复流程声称已恢复，但下一次点击继续 `WinError 10054`**。详见 §3.1。

---

## 2. 分类框架：哪些该保留，哪些该消除

| 类型 | 典型机制 | 能否消除 | 正确做法 |
|---|---|---|---|
| **A. 外部瞬态** | adb server 冷启动、模拟器启动、网络超时 | 不能完全消除 | 单一 `Readiness` 状态机 + 有界预算 + 事件等待；不要多层各自重试 |
| **B. 数据缺失** | 场景缺边、元素缺失、启动/更新画面未登记、ROI/阈值失配 | **能** | 数据资源 + 校验/校准 + 离线预计算；运行时兜底逐步归零 |
| **C. 画面时序** | 元素稍后出现、转场动画、登录页点击 | 大部分能 | 帧条件/场景状态等待；资源定义“期望下一状态” |
| **D. 能力协商** | GPU→CPU、OCR 子进程→进程内、控制模式 | 不能完全消除 | 启动探测一次 + 缓存能力数据；运行期不再反复试错 |
| **E. 外部服务可用性** | GitHub→Gitee、通知、WMI | 不能完全消除 | 健康检查 + 清单/镜像数据 + 有界降级；保留但显式化 |
| **F. 防御性默认值** | 配置损坏回落默认、资源库查询失败返回 None | 能大部分消除 | 显式 `INVALID` 状态、备份/迁移、健康上报；不要静默继续 |
| **G. 重试层级叠加** | MiniTouch 内重试 + 调度器重试 + API 预检 | **能** | 只保留一个 owner；其他层只读状态/等待事件 |

---

## 3. 重点发现（按优先级）

### P0-1 控制通道健康分桶键错位：327 次“假恢复”

**证据**

- 写入侧按串口分桶：
  - [`MiniTouch.py`](../backend/core/legacy/Control/MiniTouch.py) `control_health.report_fail(..., serial=self.serial)`、`report_ok(..., serial=self.serial)`、`report_rebuild(..., serial=self.serial)`。
- 读取侧恢复流程用**空串桶**：
  - [`recovery.py`](../backend/services/scheduler/recovery.py) `_recover_control()`：
    ```python
    snap = control_health.snapshot()
    if snap.ok:
        return True   # “已恢复（重建 0 次）”
    ```
  - `_recover_control()` 超时后的再次查询也是 `snapshot()`。
- [`control_health.py`](../backend/core/control_health.py) `snapshot(serial="")` 在没有对应条目时返回“健康”：
  ```python
  entry = self._entries.get(str(serial or ""))
  if entry is None:
      return ControlHealth(ok=True, ...)
  ```
- 实测：
  ```text
  control_health.report_fail(..., serial="emulator-5556")
  snapshot().ok == True
  snapshot("emulator-5556").ok == False
  ```

**影响**

- 任务因输入通道失败被停止后，恢复流程读空桶 → 立即返回“已恢复” → 任务下一轮继续点 → 再次失败。
- 327 次循环全部没有真正等待或重建；`重建 0 次` 是假象。
- 测试没发现，是因为 [`verify_control_health_watchdog.py`](../test_scene/verify_control_health_watchdog.py) 的恢复用例也使用无串口的全局桶（`report_fail("x")` / `report_ok("click")`），没有覆盖生产路径的串口桶。

**建议**

1. `ControlHealthBus.snapshot()` 不再允许“无串口默认健康”；改为：
   - `snapshot(serial: str)` 要求非空，或
   - `snapshot_all()` / `aggregate()` 显式返回聚合状态。
2. `RecoveryController._recover_control()` 使用与 watchdog 相同的串口解析（`device.control_manager.get_current_control().serial` 或 `device.serial`），不要用空桶。
3. 把 `ControlHealth` 收敛成 `InputChannelState`：
   - `READY / DEGRADED / LOST`；
   - 状态变更事件（失败、重建成功、真实点击成功）；
   - `report_rebuild(True)` 后进入 `DEGRADED`，只有一次真实点击/探针成功才 `READY`；恢复流程应主动探针，而不是等任务点击。
4. 增加测试：
   - 串口失败 + 全局健康 → 恢复流程必须等待/失败，不能立即返回；
   - 串口重建成功后，探针点击成功才恢复；
   - `control_health.snapshot()` 无串口时抛错/返回聚合，不再静默健康。

**工作量**：0.5~1 天；**收益**：直接消除一类“假恢复”循环。

---

### P0-2 设备就绪：多层重试叠加，延迟不可预测

**现状**

| 层 | 位置 | 行为 |
|---|---|---|
| API 预检 | [`api/scheduler.py`](../backend/api/scheduler.py) | `_PRECHECK_ADB_TIMEOUT=5s`，失败不拦截启动，交给下层 |
| adb 预热 | [`adb_keeper.py`](../backend/runtime/adb_keeper.py) | 后台 `start-server` + `devices` + 有界等待首个设备 |
| adb 等待 | [`adb_bootstrap.py`](../backend/core/legacy/Control/adb_bootstrap.py) | `DEFAULT_TIMEOUT=15s`，轮询 0.5s，3s 后可能重启 adb server |
| MiniTouch 初始化 | [`MiniTouch.py`](../backend/core/legacy/Control/MiniTouch.py) | `_INIT_ATTEMPTS=3`，等待 `(15, 6, 6)` 秒 + `1.5s` 间隔 |
| MiniTouch 重建 | 同上 | `_REBUILD_ATTEMPTS=3`、冷却 3/6/12→30s、失败 8 次才放弃 |
| 调度器初始化 | [`scheduler_service.py`](../backend/services/scheduler_service.py) | `DEVICE_READY_MAX_ATTEMPTS=3`、`DEVICE_READY_TIMEOUT=60`、`FAST_FAIL_SECONDS=10` |
| 一键启动链 | [`api/device.py`](../backend/api/device.py) | `LAUNCH_WAIT_DEVICE_SECONDS=45`，1s 轮询 |
| 设备恢复等待 | [`device_runtime.py`](../backend/services/scheduler/device_runtime.py) | 5s 轮询，最长 120s |
| 停止/收尾 | [`finish_actions.py`](../backend/services/scheduler/finish_actions.py) | 轮询 `running`，最长 30s |

**问题**

- 每层都有自己的 deadline/重试次数；同一故障会被多层重复处理。
- 最坏路径可能 >2 分钟，且日志里只能看到“第 N 次重试”，很难判断是哪一层真正卡住。
- 半初始化实例被多次 `_release_device()`，容易累积设备端 minitouch 进程/adb forward。
- `Device.reconnect()` 还声称“截图连续 3 次成功”，但第一次失败就返回（见 P2-1）。

**建议：单一 `DeviceReadiness` 状态机**

```text
IDLE
  → ADB_SERVER_READY
  → DEVICE_ONLINE
  → CONTROL_READY
  → SCREEN_READY
  → READY

任一阶段失败：按统一预算重试/退避；超时进入 ERROR（带阶段与原因）
```

- 只允许一个 owner 执行“等待/重试”，其他层只读状态或等待事件。
- MiniTouch 提供 `init_once()`（不内嵌 3 次重试）；重试由 Readiness 统一做。
- adb 用 `adb wait-for-device` / `track-devices` 事件，而不是多层 `adb devices` 轮询。
- 新增 `device_profile` 数据资源：模拟器类型、实例索引、实际串口、候选端口、启动参数；成功解析一次后持久化，避免每次重新猜 `port+1`。
- 增加时间线日志：`stage=... attempt=... elapsed=... deadline=...`；UI 显示“卡在哪个阶段”。

**工作量**：2~3 天；**收益**：用户等待可预测、重试次数可度量、消除重复清理。

---

### P0-3 启动门禁：靠“点中央 3 次 + 90s 超时”处理未知画面

**现状**

[`scheduler_service.py`](../backend/services/scheduler_service.py) `_ensure_game_ready()`：

- `GAME_READY_TIMEOUT=90s`、`GAME_READY_INTERVAL=1.5s`；
- 登录页最多点「开始游戏」5 次；
- 未知画面最多点中央 3 次；
- 超时返回“请确认火影已登录并停在主场景后重试”。

日志中 2026-12-09 有 3 次门禁失败；其中一次最后画面是 `未知含X场景`（游戏更新界面），点中央 3 次无效。

**问题**

- 更新/加载/维护/公告页没有被建模成“启动状态”，只能靠固定点击和超时。
- `_read_scene_name()` 调用 `recognizer.scene(frame, False)` 时没有 hint，启动阶段每 1.5s 做一次全量场景扫描。
- 这属于 **B 类数据缺失 + C 类画面时序**，不是外部不可控。

**建议：启动态数据资源 + 显式状态机**

新增 `src/startup_states.json`（或资源库表）：

```json
{
  "screens": [
    {"name": "启动-加载", "match": {"ocr_any": ["加载中", "资源检查"]},
     "action": "wait", "max_wait": 120},
    {"name": "启动-更新", "match": {"ocr_any": ["更新", "下载", "安装包"]},
     "action": "wait", "max_wait": 600},
    {"name": "启动-登录", "match": {"scene": "登录界面-开始游戏"},
     "action": "click_element", "element": "开始游戏", "max_clicks": 5},
    {"name": "启动-维护", "match": {"ocr_any": ["维护", "停服"]},
     "action": "fail_fast", "message": "游戏维护中，请稍后再启动"}
  ]
}
```

- 门禁先识别“启动态”，再决定等待/点击/失败；不再用固定点中央。
- 更新页直接等待（可配置上限），而不是 90s 后报“请确认已登录”。
- 启动态识别使用 hint/专用轻量分类器，避免每帧全量扫描。
- 把 `GAME_LOGIN_SCENE`/「开始游戏」元素名也移入资源数据，避免代码硬编码。

**工作量**：1~2 天；**收益**：直接解决“更新界面导致门禁超时”的用户现场。

---

### P1-4 场景识别：全量兜底 + 缺边学习，数据闭环还没走完

**现状**

[`Recognizer.py`](../backend/core/legacy/Recognizer.py) 两级识别：

- Tier-1：按当前场景入/出边邻居 + 弹窗裁剪候选（约 4~25 个场景）；
- Tier-2：候选未命中 → 全量扫描 193 个场景（最坏 0.64s/帧，均值 0.18s）；
- 未命中会记“学习边”，由 [`SceneIndex.py`](../backend/core/legacy/Scene/SceneIndex.py) 的 `pending_edges` 暴露；
- 资源管理器已有 `GET /scene-edges/pending` + `POST /scene-edges/pending/apply`，但 UI 没有“待补边”入口，闭环依赖人工。

**问题**

- 同一缺边在人工补库前会反复触发全量兜底；
- 启动/看门狗识别没有 hint，直接走全量；
- `SceneMeta` 的弹窗/同屏表仍是 Python 字面量，新增场景要改代码。

**建议**

1. **数据资源化**：
   - 场景/弹窗/同屏表迁入资源库（或生成 `scene_meta.json`），支持热更新；
   - 新增 `scene_aliases` 表，处理场景改名，避免旧边失效后全量兜底。
2. **离线预计算候选闭包**：
   - 构建时计算“任意场景 N 跳内可达集合”，生成 `scene_candidates.json`；
   - 启动/看门狗传入当前/上一帧 hint，避免全量。
3. **缺边闭环自动化**：
   - 资源管理器 UI 增加“待补边”面板；
   - 应用前用截图/场景名校验，低置信度要求人工确认；
   - 应用后自动失效 `SceneIndex`，并记录“本次运行兜底次数”指标。
4. **测试**：缺边 → pending → apply → 下一次识别不再全量；启动画面数据命中；别名生效。

**工作量**：2~3 天；**收益**：识别帧耗时下降，缺边不再长期反复。

---

### P1-5 元素/步骤查找：固定 `_retry_until` 掩盖数据质量问题

**现状**

[`Operationer.py`](../backend/core/legacy/Operationer.py)：

- `detect_element` 默认 `max_time=1.0`；`click_and_wait` 默认 `max_time=0.7`；
- `_retry_until` 固定 `interval=0.08s`，按 `max_time`/`max_attempts` 循环；
- 每次尝试记录 `_SearchMetrics`：最高匹配值、阈值、ROI、OCR 文本/置信度；
- 失败最终抛 `StepFailedError` / `ElementNotDefinedError`。

**问题**

- 阈值/ROI 失配、元素模板过期、OCR 文本变化都会表现为“重试后失败”；重试只是在拖时间。
- `_SearchMetrics` 已经采集了“离阈值差多少”的数据，但没有形成校准资源。
- 固定 80ms 轮询对转场/加载不敏感，对 CPU 有浪费。

**建议**

1. **数据资源：元素校准档案**
   - 在资源库或 `log/element_calibration.json` 记录每个 `(scene, element)` 的：
     `threshold`、`roi`、`match_type`、最近 N 次 `max_val`、OCR `score`、成功/失败次数。
   - 失败时输出“建议阈值/ROI”，而不是只报超时；资源管理器提供一键采纳。
2. **框架：条件等待**
   - 把“固定次数/时间重试”改为“等待某个帧条件成立”：元素出现、场景进入、OCR 文本出现、画面稳定；
   - 用 `frame_hub` 的帧序号做去重，避免同一帧重复匹配；
   - 只在“条件未出现”时重试，出现但点击失败则走错误分类，不盲目重试。
3. **测试**：阈值差 0.01 → 校准后命中；同一帧不重复匹配；元素缺失立即失败（不再重试）。

**工作量**：2~3 天；**收益**：任务失败率下降，重试次数和耗时下降。

---

### P1-6 预览/UI：WS 已连接时仍在做兜底轮询

**现状**

- [`preview.py`](../backend/api/preview.py)：连续 `MAX_FAILURES=6` 次取不到帧后进入 `1/2/4/5s` 退避；`_capture` 要求 `sched.running`，启动中返回 None → 退避。
- [`ui/app.py`](../ui/app.py)：`_poll_lifecycle` 每 2s 查 `/status`，最多 60 次（≈120s）；`_launch_poll` 每 800ms；`_sync_video_subs` 根据卡片状态订阅。
- [`ui/api/client.py`](../ui/api/client.py)：WS 断线固定 3s 重连，重连后补发订阅。
- [`runtime/events.py`](../backend/runtime/events.py) 已有 `EventBus`/`JobRegistry`，但 UI 未消费 job 事件。

**问题**

- 预览退避是“因为不知道设备/调度器什么时候就绪”，不是真的抓帧失败；
- WS 快照本应推送状态，UI 仍保留 HTTP 轮询兜底；
- 一键启动链/反馈/更新等长任务仍是 POST + 轮询，事件总线闲置。

**建议**

1. 预览由 **SchedulerStatus/DeviceReadiness 事件**驱动：
   - `starting` 不订阅；`running` 且 `device_ready` 才订阅；
   - 设备恢复事件触发重订阅，不再盲退避。
2. WS 重连后服务端主动下发完整快照（已有 `scheduler_snapshot`）；UI 删除 `_poll_lifecycle` 的常态轮询，只保留“连接断开”时的有限兜底。
3. 长任务（launch chain / feedback / update / resource scan）统一走 `JobRegistry` + WS `job.<name>` 事件；HTTP 状态接口保留兼容。
4. WS 重连改为指数退避 + jitter，避免服务端重启时所有客户端同时重连。

**工作量**：1~2 天；**收益**：减少无效请求/轮询，状态更及时。

---

### P1-7 更新/OCR/GPU：外部能力降级应“探测一次 + 缓存”，不要每次试错

**现状**

- 更新：[`update_service.py`](../backend/services/update_service.py) `select_platforms()` GitHub 优先、Gitee 兜底；`check_update`/`check_full_update` 逐平台 `requests.get`，失败继续下一个。
- OCR 子进程：[`ocr_worker_client.py`](../backend/runtime/ocr_worker_client.py) 启动失败重试、单次超时重启重试 1 次、连续 3 次熔断、回退进程内 OCR。
- GPU：[`gpu_adapters.py`](../backend/runtime/gpu_adapters.py) 枚举/探测 DirectML，失败降级 CPU；已有 `log/ocr_devices.json` 7 天缓存。
- OnnxOcr：[`OnnxOcr/__init__.py`](../backend/core/legacy/OnnxOcr/__init__.py) GPU 推理失败自动重建 CPU 引擎。

**问题**

- 更新源降级是合理的，但“哪个源可用/哪个 Release 资产完整”没有清单数据，每次都靠网络试错。
- OCR 子进程回退进程内是兜底，但“worker 启动失败”的原因没有预检/清单，反复启动/重启。
- GPU 探测已有缓存，但缓存位置在 `log/`，不是正式资源；升级/清理日志可能丢失。

**建议**

1. **更新清单数据**：`release_manifest.json`（版本、资产名、SHA256、镜像 URL、发布时间、最低依赖版本）；优先读清单，网络只做校验；镜像可用性缓存。
2. **OCR 能力清单**：`ocr_capability.json`（worker 路径、模型文件哈希、GPU 适配器指纹、上次探测结果）；启动时校验一次，不匹配直接给出明确错误/回退一次。
3. **OCR worker supervisor**：状态机 `OFF/STARTING/ALIVE/CIRCUIT_OPEN`；由 supervisor 统一启动/重启/熔断，业务调用只读状态；回退进程内只作为最后一级。
4. **GPU**：把 `log/ocr_devices.json` 提升为正式数据资源（或 `src/ocr_devices.json`），带 schema 版本；探测失败记录原因，不重复探测。

**工作量**：2~3 天；**收益**：更新/OCR 启动更可预测，减少“第一次必失败”。

---

### P1-8 配置/设置：损坏时静默默认值，应该显式失败/迁移

**现状**

- [`config_model.py`](../backend/core/config_model.py)：加载失败 → 使用默认配置，`_load_ok=False`，不写盘；下次启动仍可能重复。
- [`config_service.py`](../backend/services/config_service.py)：`list_configs` 加载失败的配置只 warning 跳过；用户看不到“这个配置坏了”。
- [`config_validation.py`](../backend/core/config_validation.py) 已有只读校验（缺失/类型不一致），但只在显式接口调用时使用。
- [`setting_model.py`](../backend/core/setting_model.py)：默认配置缺失/加载失败只记录 error，继续用默认值。

**建议**

1. 配置加载改为显式状态：`OK / MIGRATED / INVALID`；`INVALID` 时 API/UI 显示错误条幅，禁止启动该配置，而不是静默默认。
2. 启动时自动执行 `validate_config()`；缺失键按 schema 迁移，不直接覆盖。
3. 配置写盘前备份 `.bak`；加载失败可自动恢复最近备份（热更新已有类似机制）。
4. 引入 `config_schema_version` + 迁移函数（类似资源库 `PRAGMA user_version`）。
5. 设置文件同理：默认文件缺失/损坏 → 健康检查失败，UI 提示重新安装/修复。

**工作量**：1~2 天；**收益**：避免“配置静默变默认值”的隐性故障。

---

### P2-1 `Device.reconnect()` 的 3 次校验循环实际只执行 1 次

**位置**：[`Device.py`](../backend/core/legacy/Device.py) `reconnect()`：

```python
for attempt in range(1, 4):
    try:
        if self.screen_cap() is None:
            raise RuntimeError("截图为空")
    except Exception as e:
        self.logger.warning(...)
        return False   # ← 第一次失败就返回
```

**建议**：循环内记录失败，最多 3 次；每次之间短退避；3 次都失败才返回 False。补充测试：前两次失败、第三次成功 → 返回 True。

**工作量**：0.2 天；**收益**：恢复链真实具备“3 次校验”能力。

---

### P2-2 `adb_env` 回退 PATH：可能引入版本冲突

**位置**：[`adb_env.py`](../backend/runtime/adb_env.py) `get_adb_executable()` 找不到 bundled adb 时回退 `"adb"`。

**建议**：安装包清单中声明 adb 路径/哈希；启动健康检查发现缺失时明确报错/修复，而不是回退到用户 PATH（历史上正是 PATH adb 与项目 adb 争用 server 导致 10053）。如必须回退，记录高优先级 WARNING 并在 `/api/health` 暴露。

**工作量**：0.5 天；**收益**：消除一类“环境冲突型”随机失败。

---

### P2-3 其他轮询/防御性兜底（低优先级）

| 机制 | 位置 | 建议 |
|---|---|---|
| `wait_port` / `wait_ready` / `_wait_stopped` | [`launcher.py`](../launcher.py)、[`finish_actions.py`](../backend/services/scheduler/finish_actions.py) | 进程生命周期可保留轮询；优先用进程退出/健康事件；加总超时与明确日志 |
| `SchedulerRegistry.shutdown_all` 等 scan 线程 | [`scheduler_registry.py`](../backend/services/scheduler_registry.py) | 事件/条件变量替代 sleep 轮询 |
| `wait_recognizable` 1s 轮询 | [`watchdog_service.py`](../backend/services/watchdog_service.py) | 由帧/场景事件触发，或复用 `frame_hub` 条件等待 |
| `wait_device_ready` 5s 轮询 | [`device_runtime.py`](../backend/services/scheduler/device_runtime.py) | 接入 `DeviceReadiness` 事件 |
| `log_setup` / `api/ws` 的 config_id 正则兜底 | [`log_setup.py`](../backend/log_setup.py)、[`api/ws.py`](../backend/api/ws.py) | 所有记录显式绑定 config_id；正则只保留历史日志解析 |
| `_build_info.py` 构建快照兜底 | [`runtime_info.py`](../backend/runtime_info.py) | 包清单/构建元数据作为正式资源；保留兜底但上报 health |
| `notify_service` / `wmi_compat` / `psutil` 缺失 | 对应模块 | 外部依赖，保留降级；在 `/api/health` 暴露能力缺失 |
| `resource_db` 查询异常返回 None | [`resource_db.py`](../backend/tools/resource_db.py) | 返回显式 `DB_UNAVAILABLE` 健康状态，调用方区分“无数据”和“库坏了” |
| `main.py` 可选 API 路由导入失败 | [`main.py`](../backend/main.py) | 已有 `failed_modules`；启动时 fail-fast 或 UI 明确提示，避免功能静默缺失 |

---

## 4. 完整机制清单

| # | 机制 | 位置 | 当前做法 | 类型 | 能否消除 | 建议 |
|---|---|---|---|---|---|---|
| 1 | 控制通道恢复 | `recovery.py` / `control_health.py` / `MiniTouch.py` | 读空桶立即恢复 | 框架缺陷 | **能** | 串口/聚合状态 + 探针 + 测试 |
| 2 | 设备就绪 | `scheduler_service.py` / `MiniTouch.py` / `adb_bootstrap.py` | 多层重试 | G | **能收敛** | `DeviceReadiness` 单 owner |
| 3 | adb 预热/预检 | `adb_keeper.py` / `api/scheduler.py` | 后台预热 + 5s 预检 | A/G | 部分 | 状态共享，不重复等待 |
| 4 | 一键启动等 adb | `api/device.py` | 45s 轮询 | A/G | 部分 | 等待 Readiness 事件 |
| 5 | 启动门禁未知画面 | `scheduler_service.py` | 点中央 3 次 + 90s | B/C | **能** | 启动态数据资源 |
| 6 | 场景全量兜底 | `Recognizer.py` / `SceneIndex.py` | 候选未命中全量扫描 | B | **能大部分** | 预计算闭包 + 缺边闭环 |
| 7 | 缺边学习 | `SceneIndex.py` / `api/resource.py` | 待补边 API，无 UI | B | **能** | 资源管理器入口 + 校验 |
| 8 | 元素查找重试 | `Operationer.py` | 固定 80ms/1~2s | B/C | 大部分 | 校准数据 + 条件等待 |
| 9 | 跳转未生效 | `BaseTask.py` | `JUMP_STALL_LIMIT=3` 后放弃 | B | 大部分 | 预校验转移函数/数据 |
| 10 | 未注册场景 | `BaseTask.py` | 15s 强制回源 | B/C | 部分 | 场景别名/注册表 |
| 11 | 渲染异常重启 | `BaseTask.py` / `TransitionManager.py` | 每次运行重启一次 | B/A | 部分 | 资源/渲染检测数据 |
| 12 | 卡死恢复 L1-L4 | `recovery.py` / `watchdog_service.py` | 固定升级链 | A/C | 部分 | 场景化恢复计划数据 |
| 13 | 预览退避 | `api/preview.py` | 6 次失败后 1~5s 退避 | C/G | 大部分 | 状态事件驱动 |
| 14 | UI 生命周期轮询 | `ui/app.py` | 2s × 60 | G | **能** | WS 快照 + 断线兜底 |
| 15 | UI 一键启动轮询 | `ui/app.py` | 800ms | G | **能** | Job 事件/WS |
| 16 | WS 重连 | `ui/api/client.py` | 固定 3s | A | 部分 | 指数退避 + resync |
| 17 | 更新源降级 | `update_service.py` | GitHub→Gitee 逐个试 | E | 部分 | release manifest + 健康缓存 |
| 18 | OCR worker 回退 | `ocr_worker_client.py` | 2 次 + 熔断 + 进程内 | D/A | 部分 | supervisor + capability 清单 |
| 19 | GPU→CPU | `gpu_adapters.py` / `OnnxOcr` | 探测/失败回落 | D | 部分 | 探测缓存正式化 |
| 20 | 配置默认值 | `config_model.py` / `config_service.py` | 失败回落默认/跳过 | F | **能** | schema/migration/INVALID |
| 21 | 设置默认值 | `setting_model.py` | 失败用默认 | F | **能** | 同配置 |
| 22 | `Device.reconnect` | `Device.py` | 声称 3 次，实际 1 次 | 缺陷 | **能** | 修复循环 |
| 23 | adb PATH 回退 | `adb_env.py` | 找不到 bundled 用 PATH | F/A | **能** | 包清单/健康检查 |
| 24 | launcher 等待 | `launcher.py` | 端口/ready 轮询 | A/G | 部分 | 进程事件/健康检查 |
| 25 | 资源库异常 | `resource_db.py` | 返回 None | F | **能** | 显式 DB 健康状态 |
| 26 | 日志 config_id 正则 | `log_setup.py` / `api/ws.py` | 正则兜底 | F | **能** | 全量显式绑定 |
| 27 | 构建信息兜底 | `runtime_info.py` | `_build_info.py` 快照 | F | 部分 | 包元数据正式化 |
| 28 | 外部能力缺失 | `notify_service.py` / `wmi_compat.py` / psutil | 降级/跳过 | A | 不能 | 保留，health 暴露 |

---

## 5. 新增数据资源建议（按收益排序）

### 5.1 启动态数据（P0）

`src/startup_states.json` 或资源库 `startup_screen` 表：

- 加载/更新/下载/安装/登录/公告/维护/闪退提示；
- 匹配方式：场景名、OCR 关键词、模板图；
- 动作：`wait` / `click_element` / `restart_game` / `fail_fast`；
- 超时/最大点击次数。

收益：替代 `_ensure_game_ready` 的固定点中央/固定 90s。

### 5.2 设备档案数据（P0，2026-12-11 已撤销）

`src/device_profiles.json`：

```json
{
  "ld": {"install_path": "...", "instances": {"1": {"serial": "emulator-5560", "ports": [5555, 5561]}}},
  "mumu": {"install_path": "...", "instances": {"1": {"serial": "127.0.0.1:16384"}}}
}
```

- 成功解析的 `实际串口` 持久化，避免每次 `port+1` 猜测；
- 供 `EmulatorController`、`adb_keeper`、`precheck`、`launch chain` 共用。

> **2026-12-11 决策撤销**：用户确认串口是实时解析的，不落盘“上次串口”；已删除该数据资源。改为空串口/格式错误/格式正确但设备不存在三类明确提示。

### 5.3 场景候选/缺边数据（P1）

- `scene_candidates.json`：预计算候选闭包；
- `scene_edges` 待补清单：资源管理器 UI 可见、可校验、可一键应用；
- `scene_aliases`：改名兼容。

### 5.4 元素校准数据（P1）

- `element_calibration.json` 或资源库字段：
  - `threshold`、`roi`、`match_type`；
  - 最近 N 次 `max_val`、OCR 分数；
  - 建议值/置信度。
- 来源：`Operationer._SearchMetrics`、`collect_element_match()`。

### 5.5 OCR/GPU 能力数据（P1）

- `ocr_capability.json`：worker 路径、模型哈希、GPU 适配器指纹、探测结果/时间；
- 替代 `log/ocr_devices.json` 的临时缓存。

### 5.6 更新清单数据（P1）

- `release_manifest.json`：版本、资产、SHA256、镜像、最低依赖版本；
- 更新源健康状态缓存；减少 GitHub/Gitee 逐个试错。

### 5.7 配置 schema/迁移（P1）

- `config_schema.json` + `schema_version` + 迁移函数；
- `.bak` 自动备份/恢复；
- `INVALID` 状态进 UI/健康检查。

### 5.8 恢复计划数据（P2）

- `recovery_plans.json`：`level → actions`，例如 `UNRECOGNIZED → [click_x, click_return]`、`PICTURE_FROZEN → [restart_game]`；
- 把 `RecoveryController` 的 L1-L4 固定链变成可配置，但仍保留代码安全边界。

---

## 6. 建议实施路线

### P0（先做，1~3 天）

1. **修控制通道分桶**（0.5~1 天）：
   - 串口必填/聚合 API；
   - Recovery 使用设备串口；
   - `report_rebuild(True)` → `DEGRADED` + 主动探针；
   - 增加串口级测试。
2. **修 `Device.reconnect` 循环**（0.2 天）。
3. **设备就绪单 owner**（2~3 天）：
   - `DeviceReadiness` 状态机；
   - 去掉 MiniTouch/调度器重复重试；
   - 统一时间线日志。
4. **启动态数据 + 门禁状态机**（1~2 天，可与 3 并行）。

### P1（1~2 周）

5. 场景候选闭包 + 缺边 UI 闭环（2~3 天）。
6. 元素校准数据 + 条件等待（2~3 天）。
7. 预览/UI 事件化 + JobRegistry 接入（1~2 天）。
8. 更新清单 / OCR capability / GPU 缓存（2~3 天）。
9. 配置 schema/迁移/INVALID（1~2 天）。

### P2（按现场优先级）

10. launcher/registry/finish_actions 轮询事件化。
11. adb PATH 回退、runtime_info、log config_id、resource_db 健康状态。
12. 外部能力（notify/WMI/psutil）保留降级，补 health 暴露。

---

## 7. 验收标准

### 状态与可观测

- 每个重试/兜底机制有明确状态：`IDLE / WAITING / READY / DEGRADED / FAILED`；
- 日志包含：机制名、阶段、尝试次数、已用时间、deadline、失败原因；
- 指标：`retry_count`、`fallback_count`、`time_to_ready`、`recovery_cycles`、`full_scan_fallbacks`、`pending_edges`。

### 行为

- 不允许“无证据恢复”：恢复成功必须有真实探针/点击/状态变化；
- 不允许同一故障被多层重复重试；每层只读状态；
- 数据缺失类失败必须给出“缺什么资源”，不再靠重试拖时间；
- 外部依赖失败保留有界降级，但最终失败要明确展示给用户。

### 测试

新增/扩展：

- `verify_control_health_watchdog.py`：串口桶 + 全局桶分离；恢复必须等待/失败；探针成功才恢复。
- `verify_device_readiness.py`：阶段转移、总预算、无嵌套重试、超时错误。
- `verify_startup_states.py`：更新/加载/登录/维护画面匹配与动作。
- `verify_pending_scene_edges.py`：缺边 → pending → apply → 不再全量。
- `verify_element_calibration.py`：阈值/ROI 建议、条件等待、同帧去重。
- `verify_device_reconnect.py`：3 次校验，前两次失败第三次成功。
- `verify_ui_event_driven.py`：WS 连接时无生命周期轮询；断线时有限兜底。
- 配置损坏 → `INVALID`、备份恢复、不静默启动。

---

## 8. 风险与“勿动”清单

- **不要删除所有重试**：adb 冷启动、模拟器启动、网络、OCR 子进程崩溃是外部瞬态，必须有界降级。
- **不要自动把学习边写库**：识别兜底可能误判；必须人工确认/截图校验。
- **不要重写 40 个任务类**：优先改框架/资源，任务侧只改等待原语。
- **不要用更宽的 `except` 兜底**：本次审查的核心问题是“兜底掩盖真实故障”，应增加显式状态与失败分类。
- **不要破坏兼容协议**：UI/API/旧配置键保留兼容层，逐步迁移。

---

## 9. 附录：关键证据索引

| 主题 | 文件 |
|---|---|
| 控制健康分桶 | [`control_health.py`](../backend/core/control_health.py)、[`recovery.py`](../backend/services/scheduler/recovery.py)、[`MiniTouch.py`](../backend/core/legacy/Control/MiniTouch.py) |
| 测试缺口 | [`verify_control_health_watchdog.py`](../test_scene/verify_control_health_watchdog.py) |
| 设备就绪多层 | [`scheduler_service.py`](../backend/services/scheduler_service.py)、[`MiniTouch.py`](../backend/core/legacy/Control/MiniTouch.py)、[`adb_bootstrap.py`](../backend/core/legacy/Control/adb_bootstrap.py)、[`adb_keeper.py`](../backend/runtime/adb_keeper.py) |
| 启动门禁 | [`scheduler_service.py`](../backend/services/scheduler_service.py) `_ensure_game_ready` |
| 场景识别 | [`Recognizer.py`](../backend/core/legacy/Recognizer.py)、[`SceneIndex.py`](../backend/core/legacy/Scene/SceneIndex.py)、[`api/resource.py`](../backend/api/resource.py) |
| 元素重试 | [`Operationer.py`](../backend/core/legacy/Operationer.py) |
| 任务重试/跳转 | [`BaseTask.py`](../backend/core/legacy/Task/BaseTask.py) |
| 预览/UI 轮询 | [`preview.py`](../backend/api/preview.py)、[`ui/app.py`](../ui/app.py)、[`ui/api/client.py`](../ui/api/client.py) |
| 更新/OCR/GPU | [`update_service.py`](../backend/services/update_service.py)、[`ocr_worker_client.py`](../backend/runtime/ocr_worker_client.py)、[`gpu_adapters.py`](../backend/runtime/gpu_adapters.py) |
| 配置默认值 | [`config_model.py`](../backend/core/config_model.py)、[`config_service.py`](../backend/services/config_service.py)、[`setting_model.py`](../backend/core/setting_model.py) |
| `Device.reconnect` | [`Device.py`](../backend/core/legacy/Device.py) |
| adb PATH 回退 | [`adb_env.py`](../backend/runtime/adb_env.py) |

---

**结论**：当前项目的兜底/重试大部分有现场依据，但已经出现“重试层级叠加”和“兜底掩盖故障”两类结构性问题。最优先的是 **控制通道分桶修复**、**设备就绪单状态机**、**启动态数据资源**；随后把场景缺边、元素校准、预览/UI 轮询逐步改为数据/事件驱动。这样能把“靠重试碰运气”变成“框架知道自己在等什么、失败在哪里”。
