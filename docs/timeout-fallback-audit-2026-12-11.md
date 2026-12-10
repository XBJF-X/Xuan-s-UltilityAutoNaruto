# 超时兜底机制审计报告（2026-12-11）

**目的**：在已完成“恢复链状态机化”之后，扫描项目内其它仍在用“固定时长兜底/超时升级”的位置，判断哪些应改为状态机，哪些属于合理的外部 I/O 超时或采样间隔。

**结论先行**：

- **高优先级 3 处**：设备启动就绪、一键启动链等待 adb、adb 设备就绪等待。它们和本次 Config_1 事故属于同一类问题——固定秒数决定“成功/失败”，机器慢时误判。
- **中优先级 5 处**：停止超时兜底、启动链 UI 轮询超时、MiniTouch 初始化/重建、自动关机前等待、旧设备等待代码。
- **低优先级/建议保留若干类**：看门狗检测阈值、业务截止时间、扫描/轮询间隔、外部命令/网络/OCR 子进程超时、点击稳定等待等（见第四节表格）。

本报告**只审计，不改代码**。

---

## 一、分类标准

| 类别 | 是否应状态机化 | 说明 |
|---|---|---|
| **状态兜底**（用固定秒数决定成功/失败、决定是否升级/重启） | **应改** | 不同电脑性能不同，固定值必然出现“快机误判、慢机误等” |
| **外部 I/O 超时**（子进程、HTTP、socket、OCR worker 协议） | 保留 | 防止单个外部调用永久挂死；不是业务流程状态 |
| **采样/轮询间隔** | 保留 | 控制查询频率，不决定成功/失败 |
| **检测阈值**（看门狗 60s/180s） | 保留 | 用户已确认是合理检测策略，不是恢复等待 |
| **业务截止时间**（任务窗口、任务最大执行时长） | 保留 | 排期语义，不是设备状态兜底 |

---

## 二、高优先级（建议优先修）

### P0-1 设备启动就绪：`DeviceReadiness`

文件：[`backend/services/scheduler/device_readiness.py`](../backend/services/scheduler/device_readiness.py:108)

现状：

```python
DEVICE_READY_MAX_ATTEMPTS = 3
DEVICE_READY_RETRY_INTERVAL = 3.0
DEVICE_READY_TIMEOUT = 60.0
DEVICE_READY_FAST_FAIL_SECONDS = 10.0
```

`ensure_ready()` 已有 `DEVICE → CONTROL → SCREEN → READY` 阶段，但推进和失败仍由：

- 60s 总 deadline；
- 3 次 attempt；
- 单次 attempt 超过 10s 就“快速失败”；

决定。慢机首次加载 DLL / adb 冷启动 / 模拟器刚启动时，完全可能超过这些值；而且 `FAST_FAIL_SECONDS` 会把“一次初始化本身较慢”误判为永久错误。

建议状态机：

```text
IDLE
→ CONNECTING_DEVICE     条件：adb 设备 state=device
→ INITIALIZING_CONTROL  条件：control_manager.ready
→ VALIDATING_SCREEN     条件：新帧截图成功
→ READY

FAILED 只在这些明确条件下：
- 串口格式错误
- 依赖模块缺失
- 用户取消/调度器停止
- 初始化 API 抛出不可恢复异常
```

- 删除 `DEVICE_READY_TIMEOUT / MAX_ATTEMPTS / FAST_FAIL_SECONDS` 作为成功/失败条件；
- 重试只针对“明确瞬态错误”（如 adb not found），用状态条件而不是 attempt 计数；
- `wait_ready(timeout=60)` 若没有生产调用者，直接删除；有调用则改成事件/状态等待。

影响：所有调度器启动路径；与本次 Config_1 事故同类，优先级最高。

---

### P0-2 一键启动链等待 adb：`_run_launch_chain`

文件：[`backend/api/device.py`](../backend/api/device.py:577)

现状：

```python
LAUNCH_WAIT_DEVICE_SECONDS = 45.0
deadline = time.time() + LAUNCH_WAIT_DEVICE_SECONDS
while time.time() < deadline:
    ...
```

一键启动链已经有 `emulator → adb → game` 三个 phase，但 adb 阶段仍用 45s 固定等待；超时直接 `phase=error`。模拟器冷启动/慢盘/首次扫描端口时可能超过 45s，而模拟器其实正在正常启动。

建议状态机：

```text
EMULATOR_CHECK      条件：实例进程/窗口存在（EmulatorRuntimeState）
EMULATOR_STARTING   已发 launch 命令
EMULATOR_BOOTING    条件：LD sysboot / MuMu info booted / adb boot_completed
ADB_DEVICE_ONLINE   条件：目标串口出现在 adb devices 且 state=device
GAME_STARTING       已发 monkey 命令
GAME_READY          条件：游戏前台 + 登录页/可操作场景
DONE
```

- 复用本次新增的 `EmulatorRuntimeState` 和 `Device.emulator_state()`；
- 删除 45s 作为失败条件；只有 `ldconsole/MuMuManager` 命令明确失败、串口配置错误、用户取消才 `error`；
- `_launch_game()` 目前只判断 `adb shell monkey` 返回码，建议继续等游戏前台/可操作场景，而不是“命令发出去就算完成”；
- 前端 [`ui/app.py`](../ui/app.py:1314) 的 `_launch_poll` 还有 `attempt > 90`（90×800ms≈72s）固定超时，应改为：后端进入终态或用户取消才停，不按次数判定。

影响：一键启动成功率、首次启动体验；与 Config_1 事故同类。

---

### P0-3 ADB 设备就绪：`ensure_adb_device`

文件：[`backend/core/legacy/Control/adb_bootstrap.py`](../backend/core/legacy/Control/adb_bootstrap.py:183)

现状：

```python
DEFAULT_TIMEOUT = 15.0
RESCAN_AFTER = 3.0
```

`ensure_adb_device()` 被 MiniTouch 初始化、DeviceReadiness、启动预检等多处调用：

- 15s 内未看到串口 → 返回 False；
- 3s 未出现本机模拟器串口 → 重启一次 adb server 强制重扫。

问题：

- adb server 冷启动/端口扫描时间因机器而异，固定 15s 可能误判；
- `RESCAN_AFTER=3s` 用时间触发“重启 server”，而不是用“设备列表为空/扫描未完成”状态触发；
- 慢机可能被反复重启 adb server，反而增加抖动。

建议状态机：

```text
ADB_SERVER_STARTING   条件：socket 5037 可连接 / adb start-server 返回
SCANNING_DEVICES      条件：adb devices 返回（无论空/非空）
WAIT_TARGET_DEVICE    条件：目标串口 state=device
RESCAN_NEEDED         条件：设备列表为空 且 目标为本机模拟器串口（不是按 3s）
DEVICE_ONLINE
```

- 只在“设备列表为空”这个状态触发一次重扫，而不是“过了 3 秒”；
- 删除 15s 失败条件；终止条件：串口格式错误、adb 可执行文件缺失、用户停止/启动取消、明确的配置错误；
- 若需要整体启动上限，用调度器启动状态机的总预算，而不是这个函数自己的固定超时。

---

## 三、中优先级

### P1-1 停止调度器的 30s 兜底：`_stop_watchdog`

文件：[`backend/services/scheduler_service.py`](../backend/services/scheduler_service.py:1016)

现状：

```python
def _stop_watchdog(self, timeout: float = 30.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if stop_thread not alive: return
        time.sleep(0.5)
    self.state.fail_stop(f"停止超时（>{timeout}s）...")
```

这是“界面不能永远停在停止中”的兜底，但固定 30s 会让慢机在正常停止过程中被强制标成失败。

建议：

- 给停止流程加明确阶段：`STOP_REQUESTED → STOPPING_TASKS → STOPPING_CLICKER → RELEASING_DEVICE → STOPPED`；
- 每个阶段完成时推快照/事件；
- `_stop_watchdog` 只在“停止线程异常退出”或“用户强制取消”时收敛为失败，不按秒数；
- UI 依据阶段显示“正在停止连点/释放设备”，而不是只等一个总超时。

### P1-2 启动链 UI 轮询超时：`_launch_poll`

文件：[`ui/app.py`](../ui/app.py:1314)

现状：`attempt > 90`（约 72s）直接标 `timeout`。

建议：

- 后端 launch chain 已有 phase；前端只在 `done/error/cancelled` 终态停轮询；
- 用户取消/关闭页面时停止；
- 不再用“90 次 × 800ms”这种固定预算。

### P1-3 MiniTouch 初始化/重建

文件：[`backend/core/legacy/Control/MiniTouch.py`](../backend/core/legacy/Control/MiniTouch.py:47)

现状：

```python
_INIT_WAIT_TIMEOUTS = (15.0, 6.0, 6.0)
_REBUILD_ATTEMPTS = 3
_REBUILD_RETRY_INTERVAL = 1.0
_RECONNECT_COOLDOWN_BASE = 3.0
_RECONNECT_COOLDOWN_MAX = 30.0
```

- 初始化按 15/6/6s 等 adb；
- 重建 3 次、每次间隔 1s；
- 重连冷却 3/6/12/24→30s。

其中冷却/退避用于抑制“游戏加载期反复重建风暴”，属于动作节流，可以保留；但“3 次重建失败即失败”是固定尝试兜底，建议：

```text
ADB_WAIT → CORE_START → HANDSHAKE → ALIVE_CHECK → SETTLE_CHECK → READY
```

- 每步用条件推进；
- 失败只在明确不可恢复（如设备端路径错误、分辨率错误）时终止；
- 控制健康总线 `control_health` 已能表达状态，可作为 READY/FAILED 的单一判据；
- 冷却退避保留，但不要用“次数到了就失败”作为最终结论。

### P1-4 运行结束动作等待停止：`FinishActions._wait_stopped`（已修复）

文件：[`backend/services/scheduler/finish_actions.py`](../backend/services/scheduler/finish_actions.py:133)

原现状：`STOP_WAIT_TIMEOUT = 30.0`，等待 `service.running` 变 False 后执行关机/关模拟器。

关键问题（不只是 30s 不够）：

- `running` 是 `SchedulerStatus` 派生值，进入 `STOPPING` 时已经是 False；
- `stop()` 真正收尾还包括 `stop:clicker / stop:threads / stop:release / stop:stale`；
- 原逻辑可能在设备释放/残留清理完成前就关模拟器、退出程序或关机。

已修复：

- `SchedulerService` 新增正式 API `wait_stop_done() -> bool`；
- `request_stop()` 清零停止完成事件；
- `stop()` 真正收尾后 `_mark_stop_done()` 置位；异常时记录错误并置位；
- `FinishActions` 不再轮询 `running`、不再有 30s 超时；停止失败时**取消**关模拟器/退出/关机，避免和 stop() 竞争；
- 新增回归 `verify_stop_done_api.py`、更新 `verify_run_finished_actions.py`。

剩余：`_stop_watchdog`（P1-1）仍是 30s 的 UI 生命周期兜底，可继续按停止阶段状态化。

### P1-5 旧设备等待代码：`DeviceRuntime.wait_device_ready`（已删除）

文件：[`backend/services/scheduler/device_runtime.py`](../backend/services/scheduler/device_runtime.py:112)

审计确认：`DeviceRuntime.wait_device_ready` 与 `SchedulerService._wait_device_ready` 在**当前源码、UI、测试、API 中均无调用者**；只有旧版 `build/release` 与 `.update_backup` 生成物和历史文档提到它。该方法是固定 120s、每 5s 轮询的遗留代码，已直接删除，不改成状态机。

清理内容：

- 删除 `DeviceRuntime.wait_device_ready(timeout=120)`；
- 删除 `SchedulerService._wait_device_ready()` 包装；
- 删除 `device_runtime.py` 中不再使用的 `time` 导入。

---

## 四、低优先级 / 建议保留

| 位置 | 机制 | 建议 |
|---|---|---|
| `backend/services/watchdog_service.py` | 60s/180s 检测阈值 | **保留**（用户已确认是检测策略） |
| `backend/core/legacy/Task/BaseTask.py:774` | `task_max_duration` 任务最大执行时间 | **保留**（业务截止时间，不是设备状态兜底） |
| `backend/services/scheduler/scan_loop.py:96` | 扫描间隔 | **保留**（采样频率） |
| `backend/services/system_monitor.py:226` | 30s 监控周期 | **保留**（采样频率） |
| `backend/runtime/adb_keeper.py:245` | 预热 `wait_first_device=6s` | **可保留**（只是启动预热，失败只警告；若要彻底去时间化，可改为条件轮询到设备出现或用户首次操作） |
| `backend/api/scheduler.py:33` | 预检 5s | **可保留**（超时不拦截启动，仅 warning；最终由 DeviceReadiness 状态机处理） |
| `backend/services/emulator_control.py:35-37` | `subprocess.run(timeout=60/30/8)` | **保留**（外部命令防挂死，不是业务状态） |
| `backend/runtime/ocr_worker_client.py:45-46` | OCR 握手 30s / 单次推理 10s | **保留**（子进程协议超时；worker 有熔断/回落） |
| `backend/services/update_service.py` | HTTP 15s/60s | **保留**（网络 I/O 超时） |
| `ui/api/client.py` / `backend/api/ws.py` | HTTP/WS 超时 | **保留**（网络 I/O 超时） |
| `backend/core/legacy/Clicker.py:134` | `wait_stopped(3s)` | **可保留**（停止安全 join；若要状态化，可改事件通知） |
| `backend/services/scheduler_registry.py:28` | 程序退出 5s | **可保留**（进程退出兜底；可改事件，但优先级低） |
| `backend/core/legacy/Device.py:249` | `reconnect()` 内部 3 次 ×0.3s | **建议后续清理**：外层恢复状态机已经按条件轮询，内部固定 3 次可由调用方状态机统一负责 |
| `backend/core/legacy/Operationer.py:644` | `wait_until_stable` 10s / `_retry_until` max_time | **低优先级**：属于任务动作的稳定等待，不是设备/调度恢复；可后续状态化，但改动面大 |
| `backend/core/legacy/Task/*` 的 `MAX_TRY_TIME`、固定循环 | 任务业务重试 | **保留**（任务自身业务逻辑） |

---

## 五、建议实施顺序

1. **批次 1（P0）**：`DeviceReadiness` + `adb_bootstrap` + 一键启动链；
   - 先抽 `DeviceReadiness` 条件状态；
   - 复用 `EmulatorRuntimeState`；
   - 删除 `DEVICE_READY_TIMEOUT / MAX_ATTEMPTS / FAST_FAIL_SECONDS / LAUNCH_WAIT_DEVICE_SECONDS` 作为成功失败条件。
2. **批次 2（P1）**：停止阶段状态化（`_stop_watchdog` / `finish_actions` / UI launch poll）。
3. **批次 3（P1）**：MiniTouch 初始化/重建状态化（保留退避冷却）。
4. **批次 4（清理）**：`DeviceRuntime.wait_device_ready` 已删除；后续收敛 `Device.reconnect` 内部重试。
5. 每批补离线状态机测试：模拟“慢启动/永远不 boot/用户取消/明确错误”，不连真机。

## 六、风险与注意

- **不是所有超时都要删**：子进程/HTTP/socket/OCR 协议超时是防止外部调用永久挂死的必要保护；删掉会让进程卡死。
- **状态机需要终止条件**：不能所有等待都无限；本报告建议的终止条件是“明确错误 + 用户停止 + 调度器启动/恢复总预算”，而不是单步固定秒数。
- **一键启动链与 DeviceReadiness 有重叠**：建议先让两者共用 `EmulatorRuntimeState` / adb 状态查询，避免出现第二套“等 adb”的逻辑。
- **UI 必须能看到状态**：否则无限等待会变成“界面卡住但不知道为什么”；每批状态机化都要同步快照/UI 文案。
