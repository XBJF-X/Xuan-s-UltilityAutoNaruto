# 兜底 / 重试机制修复计划（已实施 v3）

**日期**：2026-12-10  
**前置审查**：[`docs/retry-fallback-review-2026-12.md`](retry-fallback-review-2026-12.md)  
**状态**：批次 1~6 已实施（见文末“实施记录”）；元素查找/更新/OCR/GPU 按共识不改。

> **2026-12-11 后续**：本文的“启动门禁 180s”和恢复链 L2/L3 固定等待已被 [`docs/recovery-state-machine-plan-2026-12.md`](recovery-state-machine-plan-2026-12.md) 取代；历史段落保留作背景。

---

## 0. 共识、调整与不做清单

### 已确认要做

1. **控制通道健康总线 + 恢复流程**：串口级状态，恢复必须有真实证据。
2. **设备就绪多层重试**：收敛为单一 `DeviceReadiness` 状态机。
3. **`Device.reconnect`**：先明确职责，再修“声称 3 次实际 1 次”的校验。
4. **启动门禁**：去掉点屏幕中央 3 次；默认 90s → 180s；**不新增更新/加载页数据**。后续你补充场景识别后，看门狗按“场景分类”自动冻结/解冻；任务保留 `expect_restart` 主动冻结能力（版本更新/渲染异常重启）。
5. **场景图/资源 UI**：不改识别；只改边语义与展示：导航边绿、跳转边灰、学习边蓝虚线可加入；**不引入红色“数据错误”分类**。
6. **预览/UI**：卡片生命周期状态继续用按需轮询；只修“预览取帧的启动时机”，避免 `starting` 阶段提前订阅导致失败退避；**不新增 `video.available`，不增加第二套同步机制**。
7. **配置损坏**：显式状态 + 备份恢复，不再静默默认值/静默跳过。
8. **新增任务执行上下文 DEBUG 日志**：每个任务开始执行前打印执行参数、执行进度数值，方便排查。

### 本轮明确不做

| 项目 | 决定 | 理由 |
|---|---|---|
| 元素查找改造 | **不改** | 当前 `_retry_until` 已经基于 `Device.screen_cap()`；`frame_hub` 30ms 内复用场景识别同一帧，不需要“等待下一帧/去重”。阈值/ROI 是开发期留足冗余的数据，日志里的匹配值/阈值已足够排查；用户不需要知道阈值差多少。点击失败在控制通道层处理，不应由上层元素查找重复处理。 |
| 元素校准数据/条件等待/点击失败分类 | **不做** | 同上；属于过度设计。 |
| 更新源健康/清单/记忆 | **不做** | 应由用户正确配置更新源；不引入“降级记忆”。现有双源逻辑保持不动。 |
| OCR 能力清单/降级记忆 | **不做** | 应由用户正确配置 OCR 子进程/模型；现有三级回落保持不动。 |
| GPU 探测缓存正式化 | **不做** | 用户正确配置加速设备即可；现有探测/CPU 回落保持不动。 |
| 场景识别 `Recognizer`/`SceneIndex` | **不改** | 当前识别/学习边结构已合理；只改资源图展示。 |
| 启动态场景数据 `startup_states.json` | **本轮不做** | 当前还没有更新/加载页识别，讨论数据无意义；后续由 BaseTask 场景识别 + 看门狗冻结解决，不引入启动态资源。 |
| 启动门禁已知更新/加载页 `max_wait` | **不做** | 同上；不提前设计不存在的识别数据。 |

> 结论：本次只处理“状态不明确/重试层级叠加/兜底掩盖故障”的框架问题，不碰数据阈值、不碰外部能力降级策略。

---

## 1. 总原则

1. **外部依赖保留有界降级，内部状态不再靠重试猜测**。
2. **状态单一源**：控制通道、设备就绪、调度器生命周期、预览可用性、启动链、配置加载状态各一个状态对象；UI/API 只读状态。
3. **重试只出现在边界层**：最外层（adb/HTTP）可有限重试；业务层不再套多层重试。
4. **失败可解释**：每次兜底/降级带阶段、原因、耗时；不允许“已恢复（重建 0 次）”这种没有证据的成功。

---

## 2. 分项修复计划

### 2.1 控制通道健康总线（P0）

#### 根因

- `MiniTouch` 按 `serial` 写健康状态；`RecoveryController._recover_control()` 读 `control_health.snapshot()` 的**空串桶**，空桶永远健康 → 立即“恢复成功”，真实 `WinError 10054` 完全没处理。
- `MiniTouch` 重建成功只 `report_rebuild(True)`，不把 `ok` 置真；恢复流程即使读对串口也可能等不到证据。

#### 改造

1. `ControlHealthBus`：
   - `snapshot(serial: str)`：串口必填；
   - `snapshot_all()`；
   - `aggregate()`：所有桶都健康才健康（无桶时健康）；
   - 保留 `snapshot()` 无参兼容，但内部改为 `aggregate()` 并标记 deprecated；生产恢复必须传串口。
2. 抽出 `control_serial(device)`：优先 `control_manager.get_current_control().serial`，回退 `device.serial`；watchdog 与 recovery 共用。
3. `_recover_control()`：
   - 取串口 → `snapshot(serial)`；
   - 等待 `ok` 且 `control_manager.ready`；
   - 超时才 `_fail()`，不再读空桶、不再立即返回；
   - 日志带 `serial/rebuilds/failed_for`。
4. `MiniTouch._rebuild_core_once()` 通过存活校验后 `report_ok("rebuild-handshake", serial=self.serial)`；`report_rebuild(True)` 只计数，不单独代表可用。
5. 可选：`ControlHealth.state` 派生 `READY / DEGRADED / LOST`，保留 `ok` 兼容。

#### 测试

- 串口失败 + 空桶健康 → 恢复必须等待/失败，不能立即 True；
- 重建握手成功 → 恢复成功；无真实点击不误报；
- 多配置串口隔离；
- 现有 `verify_control_health_watchdog` 不回归。

#### 预计

0.5~1 天。

---

### 2.2 设备就绪状态机（P0）

#### 现状

| 层 | 当前行为 |
|---|---|
| API 预检 | 5s adb 预检，失败交给下层 |
| adb 预热/等待 | 后台 warmup + 15s 轮询/3s 重启 |
| MiniTouch 初始化 | 3 次，等待 15/6/6s + 1.5s 间隔 |
| 调度器重试 | 3 次 / 60s / 单次 >10s 快失败 |
| 一键启动 | 45s 轮询 adb |
| 设备恢复等待 | 5s 轮询 120s |

#### 改造

1. 新增 `DeviceReadiness`（建议 `backend/services/scheduler/device_readiness.py`）：
   - 状态：`IDLE / ADB / DEVICE / CONTROL / SCREEN / READY / FAILED / CANCELLED`；
   - 记录 `attempt/started_at/deadline/last_error`；
   - 单线程/单 owner，`ensure_ready()` 幂等，重复调用等待同一个 future；
   - 总预算由 `启动设备等待秒` 控制（默认建议 90s），阶段内部只做单次尝试。
2. 阶段：
   - `ADB`：`ensure_adb_device(serial)` 单次；
   - `DEVICE`：构造 `Device`（截图 + 控制）；
   - `CONTROL`：`control_manager.ready`，不 ready 时一次 `recover_control()`/`init_once()`；
   - `SCREEN`：`screen_cap(allow_reuse=False)` 非空；
   - `READY`：发布事件/快照。
3. 调用方：
   - 删除 `SchedulerService._init_device_with_retry()`，改 `readiness.ensure_ready()`；
   - `api/scheduler` 预检只读 readiness 快照；
   - `api/device` 一键启动等待 readiness 事件/快照；
   - `DeviceRuntime.wait_device_ready()` 等待 readiness；
   - MiniTouch 初始化可先保留内部单层重试，调度器层重试删除；后续再抽 `init_once()`。
4. 快照增加 `device`：`{"state","stage","message","elapsed","deadline"}`，UI 显示“正在连接模拟器（控制通道）”。
5. **不做设备档案持久化**（2026-12-11 用户确认删除）：串口始终实时解析；新增串口校验，区分“未填写 / 格式错误 / 格式正确但设备不存在”，分别提示。

#### 测试

- 阶段失败/重试/超时/取消；
- 并发 `ensure_ready` 不重复初始化；
- 无嵌套重试；
- 快照字段；
- 真机 `adb kill-server` 冷启动一次成功。

#### 预计

2~3 天。

---

### 2.3 `Device.reconnect()` 的职责与改法（P0）

#### 它做什么

不是“启动设备”的通用重试，而是**恢复链的组件重建 + 可用性校验**，只有两处调用：

1. 未知场景恢复前发现控制异常 → `_try_reconnect_control()`；
2. 模拟器重启（L3）后 → 等设备回来，再重建截图/控制连接，然后启动游戏。

当前流程：

1. `screen_manager.recreate()`；
2. `control_manager.reconnect()`（先释放旧实例，再建新 MiniTouch）；
3. 两者成功后 `screen_cap()` 连续 3 次校验截图；
4. 返回 `bool`。

当前 bug：第 3 步第一次失败就 `return False`，实际只校验 1 次；`screen_cap()` 默认复用 30ms 内旧帧，校验不一定是新帧。

#### 改造

- 保留 `Device.reconnect() -> bool` 兼容；
- 内部拆 `reconnect_components()` + `verify_capture(attempts=3, fresh=True)`；
- 新增 `Device.last_reconnect_result`（截图重建/控制重建/校验次数/错误阶段）；
- 3 次校验每次 `screen_cap(allow_reuse=False)`，中间短退避；3 次都失败才 False；
- `DeviceReadiness` 负责“启动就绪”，`Device.reconnect()` 只负责“恢复重建”，两者不互相套重试。

#### 测试

- 前 2 次截图失败、第 3 次成功 → True；
- 控制重建失败 → False 且结果可读；
- 断言 `allow_reuse=False`；
- 现有恢复链不回归。

#### 预计

0.3~0.5 天。

---

### 2.4 启动门禁（P0，按你的反馈简化）

#### 调整

- **删除**点屏幕中央 3 次（`_tap_center` / `GAME_UNKNOWN_TAP_AFTER` / `GAME_UNKNOWN_TAP_LIMIT`）。
- 总超时固定 **180s**（`GAME_READY_TIMEOUT`）；**不再读取**配置里的 `启动就绪等待秒`，旧配置残留不会影响门禁。
- **不新增**更新/加载页数据资源，也不讨论 `max_wait`：
  - 当前没有这些场景的识别数据；
  - 后续你补充识别后，启动门禁进入登录页之后就不再需要“等可操作画面”这一层，直接交给 BaseTask 的场景识别；
  - 更新/加载页由“场景卡死冻结”机制处理，而不是门禁放宽时间。

#### 当前门禁逻辑（只做减法）

识别场景 → 分类：

| 分类 | 行为 |
|---|---|
| `playable` | 已知且非登录页；连续 2 帧 → 就绪 |
| `login` | 自动点「开始游戏」（保留 5 次/4s 限流） |
| `unknown` | 未知 → 只等待，不点击；日志每 N 秒一条 |

- 超时：错误截图 + 最后画面 + 已等待秒数；不重启火影。
- 不新增“更新/加载/维护”分类，等你的场景数据到位后再由 BaseTask 处理。
- `_read_scene_name()` 保持现状（不改场景识别）。

#### 看门狗冻结：场景分类归看门狗，任务保留主动冻结

**结论：两者都保留。**

- 看门狗负责**按场景分类自动冻结/解冻**：登录/更新/加载/停服等已知启动态不判 `UNRECOGNIZED` / `PICTURE_FROZEN`；
- 任务保留 `expect_restart` / `suspend_watchdog` 能力：版本更新点击、渲染异常重启等“主动重启”没有稳定场景可分类，必须由任务主动告诉看门狗；
- 看门狗仍是唯一持有冻结状态的角色，任务只“报告意图”，不自己判断阈值。

##### 当前 `expect_restart` 的解冻条件（现状）

`BaseTask.expect_restart()` 的实现是：

```python
self.suspend_watchdog(reason)
try:
    yield
finally:
    self.resume_watchdog(reason)
```

`watchdog.suspend()` 写入：

- `_suspended_until = now + T_SUSPEND_MAX`（默认 300s）；
- `_known_confirm = 0`，`_unknown_since=None`，`_last_frame=None`，`_static_since=now`；
- 日志：“监视器已冻结（reason，最多 300s，识别到第一个已知场景后解冻）”。

实际解冻条件有四条：

1. **`expect_restart` 上下文退出时立即 `resume()`**：点击「重启游戏」的 `click_and_wait` 返回后，`finally` 无条件解冻。也就是说当前版本更新的冻结窗口只覆盖“点击动作”，不覆盖之后真正的重启/加载过程。
2. **`heartbeat(scene)` 连续 2 帧已知场景**：`is_known_scene()` 只排除 `未知场景` / `未知含X场景`；登录页、版本更新页、加载页如果被识别为“已知场景”，也算 known → 可能提前解冻。
3. **`wait_recognizable(timeout)`**：`_recover_render_anomaly()` 会调用 `wait_recognizable(180)`；连续 2 帧已知场景 → `resume("recognized")`；180s 超时 → `resume("wait-timeout")`。
4. **冻结兜底超时**：`T_SUSPEND_MAX=300s`，到点 `_try_autoresume` 强制 `resume("suspend-timeout")`。

> 所以现状下，“版本更新点击后”的冻结并不可靠：上下文退出就解冻；如果游戏实际重启超过 60s，`UNRECOGNIZED` 可能重新开始计时。

##### 建议的调整

1. **保留 `expect_restart` 机制**，但版本更新场景改成“保持冻结直到可操作画面”：
   - 不在 `finally` 立即 `resume`；
   - 由看门狗在“连续 2 帧可操作场景”后解冻，或超时兜底；
   - 可新增 `expect_restart(..., hold_until_recognized=True)`，版本更新使用该模式；
   - 渲染异常已有 `wait_recognizable(180)`，可复用同一语义。
2. **看门狗增加场景分类自动冻结**：
   - `SceneCategory`：`NORMAL / LOGIN / UPDATE / LOADING / MAINTENANCE`；
   - `heartbeat(scene)` 更新分类；进入登录/更新/加载/停服 → 冻结 `UNRECOGNIZED` 与 `PICTURE_FROZEN`，保留 `CONTROL_LOST`/截图失败检测；
   - 回到 `NORMAL` → 解冻、重置计时；
   - 策略表先放 watchdog 内部常量（登录前缀、`版本更新1/2` 等），后续你补充加载/维护场景名时再扩展。
3. **保留任务主动冻结**：
   - `default_transitions.py` 的 `版本更新1/2` 继续用 `expect_restart`，不删除；
   - `_recover_render_anomaly()` 继续用 `expect_restart` + `wait_recognizable`；
   - `RecoveryController` 的 `watchdog.suspend("game-restart"/"emulator-restart")` 保留；
   - 不强制迁移到 Operationer/Recovery，任务确实需要主动触发。
4. **修正“已知场景”判定**：
   - 解冻条件建议从“任意 known scene”改为“可操作场景”（`NORMAL` 分类），避免登录/更新页本身把冻结提前解除；
   - 与场景分类共用同一套判定。

##### 测试

- 版本更新点击后：`expect_restart` 不再立即解冻；看到可操作场景 2 帧后解冻；
- 登录/更新/加载页：不触发 `UNRECOGNIZED` / `PICTURE_FROZEN`；
- 冻结超时 300s 仍兜底解冻；
- `wait_recognizable(180)` 行为不变；
- 任务主动冻结/恢复与看门狗自动分类不冲突。

#### 测试

- 90→180 默认；
- 未知画面不点击（断言 `_tap_center` 不再被调用）；
- 登录页点击上限/间隔不变；
- 看门狗冻结/解冻：登录/更新/加载/停服分类下跳过 `UNRECOGNIZED` 与 `PICTURE_FROZEN`；回到普通场景恢复计时；截图失败/控制丢失仍告警。

#### 预计

0.5~1 天。

---

### 2.5 场景图 / 资源 UI 的边语义（P1，不改识别）

#### 定义

- **跳转边**：数据库 `SceneEdge` 里的可达关系。
- **导航边**：跳转边中，`TransitionManager` 已注册可执行跳转函数的那些。
- **学习边**：识别兜底时观察到的实际跳转，当前只存在 `SceneIndex` 内存里（`pending_edges()`），不是数据库表。
- 公式：`导航边 = 数据库跳转边 + 已实现 transition 注册函数`；学习边是“尚未入库的候选跳转边”。

#### 后端

`/api/resource/graph`：

- `edges` 增加 `kind`：
  - `nav`：DB 边 + transition 已注册；
  - `jump`：DB 边但无 transition（合法，不报错）。
- 新增 `learned_edges`：来自 `SceneIndex.pending_edges()` 的场景名 `(source, target)`：
  - 只读，不触发索引构建；
  - 仅在索引已构建时返回；未构建时为空，不影响资源图。
- 保留 `transitions` 兼容。
- **不引入 `invalid`/红色分类**：数据库外键保证边指向存在的场景；导航只是叠加在跳转边上，没有“数据错误”这个概念。

#### 学习边来源与“直接操作数据库”

- 当前学习边确实是**内存态**：`SceneIndex` 进程内累积，重启即失。
- 资源图读取内存学习边只用于“展示候选”；真正持久化仍走数据库：
  - UI “加入资源库” → `POST /api/resource/scene-edges/pending/apply` → 写 `SceneEdge` 表；
  - 或你直接操作数据库新增边 → 刷新/失效 `SceneIndex` 后，学习边消失，变成普通 DB 边。
- 因此不需要新增“学习边表”；数据库仍是唯一持久化源。

#### UI

- `ui/widgets/scene_graph_canvas.py`：
  - 绿 = 导航边（DB 边 + transition）；
  - 灰 = 跳转边（DB 边，无 transition）；
  - 蓝虚线 = 学习边（内存候选，未入库）；
  - 选中黄色不变；
  - **不再有红色“未实现/数据错误”**。
- `ui/views/scene_graph.py`：
  - 图例 + 三类计数；
  - 支持筛选（至少“只看导航边/学习边”）。
- 学习边右键：
  - “加入资源库” → apply pending；
  - “忽略” → 清除 pending；
  - 加入后：有 transition → 绿；无 transition → 灰。

#### 测试

- DB 边 + transition → nav（绿）；
- DB 边无 transition → jump（灰），不标红；
- learned 边 → 蓝虚线；
- apply 后 learned 消失、变 nav/jump；
- 未构建索引时 `learned_edges` 为空且不触发构建；
- 现有场景图用例更新颜色/图例。

#### 预计

1~2 天。

---

### 2.6 新增任务执行上下文 DEBUG 日志（P1，按你的要求）

#### 目标

每个任务开始执行之前，在 DEBUG 日志打印：

- 该任务的**执行参数**（`执行参数.*.当前值`）；
- 该任务的**执行进度**（`执行进度` 全部键值）。

用于排查“任务为什么按这个分支走/进度为什么不对”。

#### 实现

在 `BaseTask.handle_task_exceptions.wrapper` 中，开始摘要 INFO 之后、真正执行 `func` 之前调用：

```python
self._log_execute_context()
```

新增方法：

```python
def _log_execute_context(self) -> None:
    task_cfg = self.config.get_task_config(self.task_name) or {}
    params = {
        key: (spec.get("当前值") if isinstance(spec, dict) else spec)
        for key, spec in (task_cfg.get("执行参数") or {}).items()
    }
    progress = dict(task_cfg.get("执行进度") or {})
    self.logger.debug(
        "[执行上下文] 任务=%s | 执行参数=%s | 执行进度=%s",
        self.task_name,
        json.dumps(params, ensure_ascii=False, default=str),
        json.dumps(progress, ensure_ascii=False, default=str),
    )
```

- 仅 DEBUG：不改变面板默认可见性，不增加用户噪音；调试模式/日志文件可见。
- 配置缺失/旧配置/非 JSON 值安全降级，不抛异常。
- 不打印敏感配置（只打印任务参数/进度，不含账号密码/PAT）。
- 可选：把 `task_name`、触发方式也带上；触发方式已在 INFO 开始摘要里，不重复。

#### 测试

- `verify_task_execution_logging` 新增用例：
  - 执行参数/进度存在时 DEBUG 包含正确值；
  - 缺失/旧配置不抛异常；
  - 不影响 INFO 开始/结束摘要；
  - 不打印敏感字段。

#### 预计

0.2~0.5 天，独立小改动。

---

### 2.7 预览 / UI：只修预览取帧时机（P1，按你的澄清）

#### 你的澄清

- 不是整个前端都改成 WS 通知；
- 卡片生命周期状态转移用轮询是合理的；
- 只有“预览画面开始取帧”可以借助通知；
- 如果改成全 WS 通知，就必须每个阶段都通知，复杂度不划算。

#### 结论

**保留现有生命周期/启动链轮询；只修预览订阅时机和失败语义。**

- 卡片启动/停止：继续用 `_poll_lifecycle`（按需、2s、只到终态）和 `_launch_poll`（800ms、只到终态）；它们是低频、动作触发、可接受。
- 预览：不再在 `starting` 阶段订阅；轮询到 `running` 后再订阅。
- **不新增 `video.available`，不新增 `launch.status`，不增加第二套同步机制。**
- `running` 状态的含义：启动门禁已通过、设备已初始化、启动时截图已验证，所以此时订阅取帧是安全的；运行中若设备失效，预览仍按真实取帧失败退避，由看门狗/控制通道处理根因。

#### 现状问题

1. UI `_video_wanted()` 把 `starting` 纳入实时画面订阅，后端 `_capture()` 要求 `running` → 启动中连续失败 6 次 → 1/2/4/5s 退避。不是取帧失败，是状态不一致。
2. `PreviewStream._capture()` 把 `not_running` / `no_device` 也计入 `failures`，导致启动期进入退避。
3. `_refresh_thumbs` 在视频订阅之外仍可能重复拉缩略图（次要）。

#### 改造

1. **预览订阅时机**
   - `_video_wanted()` 只包含 `card.state == "running"` 的配置；
   - 删除 `starting` 分支；
   - `starting` 阶段使用静态封面/HTTP 缩略图，不订阅 WS 画面；
   - 状态轮询/WS 快照进入 `running` 后，`_sync_video_subs()` 自然订阅。
2. **后端失败语义**
   - `_capture()` 返回原因：`not_running` / `no_device` / `capture_failed`；
   - `not_running` / `no_device`：不增加 `failures`、不进入退避，等待下一次调度器状态变化；
   - 只有真正 `capture_failed` 才累计 `MAX_FAILURES`/退避；
   - `PreviewSession` 增加 `state`（`IDLE/WAIT_DEVICE/STREAMING/BACKOFF`）便于日志/调试。
3. **缩略图**
   - `_refresh_thumbs` 只对“非 running / 无视频订阅”的卡片工作；
   - WS 正常且已订阅视频时不再重复拉缩略图。

#### 不删除

- `_poll_lifecycle`；
- `_launch_poll`；
- `/scheduler/status` 接口；
- 现有 WS `scheduler.snapshot` 机制（可作为快速更新，但不是唯一源）。

#### 测试

- `starting` 阶段不订阅实时画面；
- 状态进入 `running` 后订阅；
- `running` 快照必须包含已初始化的 device（启动成功不变量）；
- 后端 `not_running/no_device` 不增加 failures、不退避；
- 真正 capture 失败仍退避；
- 现有 `verify_preview_stream`、生命周期轮询用例不回归。

#### 预计

0.5~1 天。

---

### 2.8 配置损坏：显式状态 + 备份恢复（P1）

#### 现状

- JSON 读失败 → 用默认配置、不写盘（正确）；但 `list_configs` 只 warning 跳过，用户看不到。
- 保存是原子写（tmp + replace），但没有保留上一份好文件。
- `config_validation.py` 已有只读校验，但只在显式接口调用。

#### 改造

1. `ConfigLoadState = OK / MIGRATED / INVALID`；`Config` 记录 `load_error`、`backup_path`。
2. 加载失败：
   - 找 `Config_N.json.bak`；有效则恢复并提示；
   - 无有效备份 → `INVALID`，用默认配置但禁止启动，不写盘；
3. 保存前把当前有效文件备份 `.bak`，新内容校验通过才原子替换；
4. API `GET /api/configs` 返回 `load_state/load_error`；UI 卡片/详情提示；
5. `INVALID` 启动调度器直接拒绝，提供“从备份恢复 / 重置为默认（需确认）”；
6. 设置文件同样处理；
7. 测试：截断 JSON、空文件、非法类型、备份恢复、原子写失败不破坏旧文件、INVALID 禁止启动。

#### 预计

1~2 天。

---

## 3. 新增数据资源

| 资源 | 路径 | 用途 | 批次 |
|---|---|---|---|
| 串口校验 | 无新增数据文件 | 未填写/格式错误/设备不存在分别提示；串口实时解析 | P0 |
| 配置备份 | `config/*.json.bak` | 损坏恢复 | P1 |
| 场景边类型/学习边 | `/api/resource/graph` 返回字段 | 资源图展示 | P1 |

> 不新增启动态场景、元素校准、更新源、OCR/GPU 能力数据（本轮不做）。

---

## 4. 实施批次

| 批次 | 内容 | 依赖 |
|---|---|---|
| 1 | 控制通道串口/恢复修复 + `Device.reconnect` 修复 + 任务执行上下文 DEBUG 日志 | 无 |
| 2 | `DeviceReadiness` + 串口校验（不做设备档案持久化） | 批次 1 |
| 3 | 启动门禁 180s、去中央点击；看门狗场景分类自动冻结 + 任务主动冻结（`expect_restart`）保留并修正解冻条件 | 批次 2 |
| 4 | 场景图边语义：绿/灰/蓝虚线，学习边加入；不引入红色 | 无（不改识别） |
| 5 | 预览取帧时机修复（starting 不订阅、not_running/no_device 不退避）；保留生命周期/启动链轮询 | 批次 2 |
| 6 | 配置损坏显式状态 + 备份恢复 | 无 |

每批独立测试、独立提交；不执行 `git push`，不擅自 bump 版本。

### 每批完成标准

- 新增/更新对应 `test_scene/verify_*.py`；
- 全量 `python -X utf8 test_scene/_run_verify_batch.py` PASS；
- `python -m pytest -q` PASS；
- 需要实机的批次用模拟器验证并保留日志/截图。

---

## 5. 验收标准

- 控制通道：恢复成功必须有串口级证据，不再“0 次重建已恢复”。
- 设备就绪：只有一个阶段/owner；日志能回答“卡在哪、等多久、下次重试何时”。
- 启动门禁：未知画面不点击；180s 默认；不新增启动态数据；看门狗负责场景分类自动冻结/解冻；任务保留 `expect_restart` 主动冻结，且解冻条件修正为“可操作场景 2 帧或兜底超时”。
- 场景图：绿=导航、灰=跳转、蓝虚线=学习；不出现红色“未实现/数据错误”；学习边可加入。
- 预览/UI：生命周期/启动链轮询保留；预览只在 running 且设备就绪后订阅，启动中不再先失败 6 次。
- 配置：损坏不静默变默认；有备份可恢复；INVALID 禁止启动并有提示。
- 任务日志：每个任务开始前 DEBUG 能看到执行参数/进度，且不打印敏感信息。

---

## 6. 待你拍板

1. **D1**：`Device.reconnect()` 保留 `bool` + 新增 `last_reconnect_result`，已同意。
2. **D3**：资源图颜色：绿=导航、灰=跳转、蓝虚线=学习，**无红色**；已按此调整。
3. **D6**：配置损坏有有效 `.bak` 自动恢复；无备份 `INVALID` + 手动恢复，已同意。
4. **D7（解冻语义确认）**：是否把 `expect_restart` 从“上下文退出立即解冻”改成“保持冻结直到连续 2 帧可操作场景 / 兜底超时”？推荐改，否则版本更新点击后实际重启期间仍可能被 `UNRECOGNIZED` 误判。

确认后从批次 1 开始实现。

---

## 实施记录（2026-12-10）

### 批次 1：控制通道 + Device.reconnect + 任务上下文日志

- `ControlHealthBus`：`snapshot(serial)` 串口读取；无参/空串改为聚合；新增 `snapshot_all()/aggregate()`；
- `RecoveryController._recover_control()`：按设备实际串口等待，恢复必须有 `ok + control_manager.ready` 证据；
- `MiniTouch` 初始化/重建握手成功后 `report_ok`；
- `Device.reconnect()`：拆分重建/校验，3 次新帧校验，新增 `last_reconnect_result`；
- `BaseTask` 执行开始 DEBUG 打印 `[执行上下文] 任务/执行参数/执行进度`；
- 测试：`verify_control_health_watchdog` 增串口恢复用例，新增 `verify_device_reconnect`，扩展 `verify_task_execution_logging`。

### 批次 2：DeviceReadiness

- 新增 `backend/services/scheduler/device_readiness.py`：IDLE/DEVICE/CONTROL/SCREEN/READY/FAILED 阶段、单 owner、失败释放、快照；
- `SchedulerService._init_device_with_retry()` 委托 readiness；`scheduler.snapshot` 增加 `device` 字段；
- 测试：新增 `verify_device_readiness`；`verify_adb_ready_retry` 全绿。
- ~~设备档案持久化~~（2026-12-11 用户确认删除）：串口始终实时解析，不落盘“上次串口”；新增 `validate_serial_format/describe_serial_problem`，区分未填写、格式错误、格式正确但设备不存在。测试：`verify_serial_validation`，并在 `verify_device_readiness` 增加空/非法串口快速失败用例。

### 批次 3：启动门禁 + 看门狗场景冻结

- 启动门禁 90s→180s；删除点屏幕中央 3 次及 `_tap_center`/`GAME_UNKNOWN_TAP_*`；
- 看门狗新增 `SceneCategory`（LOGIN/UPDATE/LOADING/MAINTENANCE）与场景 hold：这些页面跳过 `UNRECOGNIZED`/`PICTURE_FROZEN`，保留控制/截图失败检测；
- `expect_restart` 默认 `hold_until_recognized=True`：版本更新/渲染异常重启后保持冻结，直到连续 2 帧**可操作场景**或 300s 兜底；
- 测试：新增 `verify_watchdog_scene_hold`；更新 `verify_game_ready_gate`、`verify_restart_primitive`、`verify_render_anomaly`。

### 批次 4：场景图边语义

- `/api/resource/graph`：边增加 `kind=nav/jump`，新增 `learned_edges`（只读内存候选，不触发索引构建）；
- UI：绿=导航边、灰=跳转边、蓝虚线=学习边；不再有红色“未实现/数据错误”；
- 新增“应用学习边”按钮（人工确认后写库，成功后刷新）；
- 测试：更新 `verify_resource_graph_endpoint`；`verify_scene_graph` 全绿。

### 批次 5：预览取帧时机

- UI `_video_wanted()` 删除 `starting`，只在 running 订阅；
- `PreviewStream` 新增 `_capture_ex()` 区分 `not_running/no_device/capture_failed`；前两者不计失败、不退避；
- 保留生命周期/启动链轮询，不新增 `video.available`；
- 测试：扩展 `verify_preview_stream`、`verify_qt_widgets_smoke`。

### 批次 6：配置损坏

- `ConfigLoadState`：OK/MIGRATED/RECOVERED/INVALID；`Config.load_state/load_error/backup_path`；
- 主文件损坏优先从 `.bak` 恢复；无有效备份标记 INVALID、禁止启动、不写盘；
- 保存前把当前有效文件备份 `.bak`；API 配置列表返回 `load_state/load_error`；UI 对 INVALID 提示；
- 测试：扩展 `verify_config_load_safety`（备份恢复、正常保存生成 `.bak`）。
- `setting.ini` 同等处理：`SettingLoadState`、`.bak` 恢复、INVALID 拒绝写盘；新增 `verify_settings_load_safety`。

### 回归结果

- `python -X utf8 test_scene/_run_verify_batch.py`：**133/133 PASS**；
- `python -m pytest -q`：**130 passed, 8 deselected, 3 xfailed, 3 xpassed**（约 5 分钟）；
- 未执行 `git push`，未 bump 版本；`src/database.db` 用户改动未提交。

### 2026-12-11 串口策略调整（替代设备档案）

- 用户确认：串口是实时解析的，不应把“上次串口”持久化成隐性兜底；已删除 `src/device_profiles.json`、`backend/runtime/device_profiles.py`、`verify_device_profiles.py`。
- 新增 `validate_serial_format()` / `describe_serial_problem()`：
  - 未填写 → 提示去[助手设置]填写；
  - 格式错误 → 提示应为 `emulator-数字`、`IP:端口` 或 USB 序列号；
  - 格式正确但设备不存在 → 提示检查模拟器启动/端口/adb 状态（列出当前 adb 设备）。
- `DeviceReadiness` 对空/非法串口直接 FAILED（不进入 3 次重试）；`MiniTouch`/`ensure_adb_device` 同样区分；API 预检对三类错误分别返回。
- 测试：新增 `verify_serial_validation`，扩展 `verify_adb_ready_retry`、`verify_device_readiness`、`verify_adb_bootstrap`。
