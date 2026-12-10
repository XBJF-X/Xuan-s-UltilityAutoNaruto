# 恢复链状态机改造方案（2026-12-11）

**状态**：已实施（用户 2026-12-11 确认四项取舍后落地；见文末“实施记录”）。

## 背景

2026-12-10 16:06–16:11 Config_1 现场暴露了当前恢复链的问题：

1. 游戏回到登录页，但 `wait_recognizable()` 只认可操作场景，不点「开始游戏」，等 180s 后误判 L2 失败；
2. L3 重启模拟器时，`_wait_device_gone()` 超时返回后没有检查结果，旧实例未完全退出就启动新实例；
3. 新实例刚启动，截图实例初始化失败即判定 `Device.reconnect()` 失败，恢复直接停止调度器；
4. `GAME_FRONT_TIMEOUT` / `T_RECOVER` / `EMU_STOP_TIMEOUT` / `DEVICE_READY_TIMEOUT` 全是 wall-clock 常量，机器快慢不同结果不同。

本次改造原则：**恢复流程按“可观测状态”推进，不以固定等待时长作为成功/失败依据**。固定值只允许作为采样间隔/日志节流，不允许作为状态转移条件。

## 目标

- 重启模拟器拆成明确状态：请求关闭 → 确认退出 → 请求启动 → 确认进程出现 → 确认系统启动完成 → 确认截图/控制就绪 → 拉起游戏 → 确认登录/可操作画面。
- 重启游戏拆成：请求重启 → 确认游戏前台 → 确认登录页/可操作画面 → 登录页自动点击 → 可操作确认。
- 每个状态只根据 `EmulatorRuntimeState` / `GameRuntimeState` 条件转移。
- 不再因为“等了多少秒”失败；只在**命令明确失败、配置/能力不支持、用户取消、不可恢复的 API 错误**时失败。
- 恢复期间状态写入快照/日志，UI 可显示“正在关闭模拟器 / 等待模拟器启动 / 等待系统启动完成 / 等待游戏登录页…”。

## 非目标（一期）

- 不改变看门狗“无法识别/画面停滞”的检测阈值语义（60s/180s 属于检测策略，不是恢复等待时间；二期可单独状态化）。
- 不改变 L1 脱困点击策略本身，只把等待方式改为条件轮询。
- 不引入固定 `max_wait` 配置；不新增用户可见超时参数。

## 一、新增运行时状态模型

### 1. 模拟器状态

新增 `backend/core/legacy/Screen/emulator_state.py`：

```python
@dataclass(frozen=True)
class EmulatorRuntimeState:
    supported: bool          # 当前截图/控制后端是否支持状态查询
    present: bool            # 实例进程/窗口是否存在
    booted: bool             # 系统启动完成
    window_ready: bool       # 顶层窗口/PID 有效
    adb_state: str           # device / offline / missing / unknown
    detail: str = ""
```

接口：

- `Screen.emulator_state()`：基类默认用 `ready` 推断，标记 `supported=False`；
- `LD.emulator_state()`：调用现有 `ldconsole list2`，使用 `LDLIST2.sysboot`、`playerpid`、`topWnd`；
  - 目标索引不存在 → `present=False`；
  - `playerpid == 0` 或 `topWnd == 0` → 进程/窗口未就绪；
  - `sysboot=True` 且窗口有效 → `booted=True`；
- `MuMu.emulator_state()`：优先 `MuMuManager.exe info -v <index>` 的 JSON 状态；
  - 无法解析时回退 `adb getprop sys.boot_completed` + `current_app`；
- `ScreenManager.emulator_state()` / `Device.emulator_state()` 透传；
- `Device.device_ready_for_use()`：`screen_manager.ready && control_manager.ready && screen_cap(allow_reuse=False) is not None`。

> 关键：`LD.sysboot` 是雷电自己给出的“系统启动完成”标志，不依赖本机性能/等待秒数。

### 2. 游戏状态

`backend/services/watchdog_service.py` 增加只读查询：

- `read_scene_name()`：复用现有识别逻辑，返回场景名或空串；
- `is_login_scene(name)`：`name.startswith("登录界面")`；
- `is_playable_scene(name)`：现有 `_is_playable_scene` 的公开版本；
- `is_game_foreground()`：交给 `RecoveryController` 用 `device.current_app_package` 判断，不放进 watchdog。

## 二、恢复状态机

新增 `backend/services/scheduler/recovery_state.py`。

### 状态

```text
IDLE
PROBING                 # 截图/控制/前台探测
ESCAPING                # L1 脱困动作（条件：画面变化或已到可操作场景）
GAME_RESTARTING         # 已发出 app_restart
WAIT_GAME_FOREGROUND    # 条件：current_app_package == 游戏包名
WAIT_GAME_SCENE         # 条件：登录页 / 可操作场景
CLICK_LOGIN             # 登录页：点一次「开始游戏」
EMULATOR_STOPPING       # 已发出关闭命令
WAIT_EMULATOR_EXIT      # 条件：present == False
EMULATOR_STARTING       # 已发出启动命令
WAIT_EMULATOR_PROCESS   # 条件：present == True
WAIT_EMULATOR_BOOT      # 条件：booted == True
RECONNECTING_DEVICE     # 重建截图/控制
WAIT_DEVICE_READY       # 条件：device_ready_for_use()
STARTING_GAME           # app_start
READY
FAILED
CANCELLED
```

### 转移条件

| 当前状态 | 动作 | 下一状态 | 条件 |
|---|---|---|---|
| `PROBING` | 探测 | `GAME_RESTARTING` / `EMULATOR_STOPPING` / `ESCAPING` | 按现有环境判定 |
| `GAME_RESTARTING` | `app_stop` + `app_start` 一次 | `WAIT_GAME_FOREGROUND` | 命令成功 |
| `WAIT_GAME_FOREGROUND` | 轮询前台包名 | `WAIT_GAME_SCENE` | 游戏包名在前台 |
| `WAIT_GAME_SCENE` | 轮询场景 | `CLICK_LOGIN` / `READY` | 登录页 / 连续 2 帧可操作场景 |
| `CLICK_LOGIN` | 点「开始游戏」一次 | `WAIT_GAME_SCENE` | 点击动作返回后 |
| `EMULATOR_STOPPING` | `stop_emulator()` | `WAIT_EMULATOR_EXIT` | 命令返回 True |
| `WAIT_EMULATOR_EXIT` | 轮询状态 | `EMULATOR_STARTING` | `present == False` |
| `EMULATOR_STARTING` | `start_emulator()` | `WAIT_EMULATOR_PROCESS` | 命令返回 True |
| `WAIT_EMULATOR_PROCESS` | 轮询状态 | `WAIT_EMULATOR_BOOT` | `present == True` |
| `WAIT_EMULATOR_BOOT` | 轮询状态 | `RECONNECTING_DEVICE` | `booted == True` |
| `RECONNECTING_DEVICE` | `recreate()` + `control.reconnect()` | `WAIT_DEVICE_READY` | 重建成功 |
| `WAIT_DEVICE_READY` | 轮询 | `STARTING_GAME` | 截图/控制/新帧均就绪 |
| `STARTING_GAME` | `app_start()` | `WAIT_GAME_FOREGROUND` | 命令成功 |
| 任意 | 用户停止/取消 | `CANCELLED` | `service.running == False` 或 cancel event |
| 任意 | 命令明确失败/能力不支持 | `FAILED` | 命令返回 False 且无替代路径 |

### 失败条件（不依赖时间）

- `stop_emulator()` 返回 False 且没有 adb reboot 替代；
- `start_emulator()` 返回 False（或模拟器后端声明不支持）；
- 模拟器状态查询明确报告 `present=True` 但 `booted` 永远不会因时间而失败——**保持 `WAIT_EMULATOR_BOOT`，让用户看到状态并可停止**；
- 设备重建/控制重建抛不可恢复异常（不是暂时截图失败）；
- 用户点击停止；
- 服务停止/配置被删除。

> 不再使用 `EMU_STOP_TIMEOUT`、`DEVICE_READY_TIMEOUT`、`T_RECOVER`、`GAME_FRONT_TIMEOUT`。

### 轮询与日志

- 轮询间隔为采样频率（如 0.5s），**不是超时**；仅用于查询状态。
- 状态进入/离开打 INFO；状态长时间不变时按日志节流打印“仍在等待 xxx”，不影响转移。
- 快照新增：

```json
"recovery": {
  "state": "WAIT_EMULATOR_BOOT",
  "detail": "模拟器进程已出现，等待系统启动完成",
  "entered_at": 0,
  "attempt": 0
}
```

## 三、启动门禁复用同一套“游戏状态等待”

`SchedulerService._ensure_game_ready()` 改为：

```text
WAIT_GAME_FOREGROUND → WAIT_GAME_SCENE → CLICK_LOGIN → READY
```

- 删除 `GAME_READY_TIMEOUT` 作为失败条件；
- 设备/控制/截图不可用 → 由 `DeviceReadiness` 或明确 API 错误进入 `FAILED`；
- 游戏一直停在未知/加载页 → 保持 `WAIT_GAME_SCENE`，状态持续显示，用户可停止；
- 登录页自动点击沿用现有次数/节流状态，不依赖总等待时间。

> 这一改动会让“游戏永远不 ready”时调度器停在启动中而不是自动失败；需要 UI 明确显示当前状态和“停止”入口。

## 四、需要修改的文件

| 文件 | 改动 |
|---|---|
| `backend/core/legacy/Screen/emulator_state.py` | 新增状态 dataclass |
| `backend/core/legacy/Screen/__init__.py` | 基类 `emulator_state()` |
| `backend/core/legacy/Screen/LD.py` | 用 `list2.sysboot/playerpid/topWnd` 实现状态 |
| `backend/core/legacy/Screen/MuMu.py` | MuMuManager 状态 + adb 回退 |
| `backend/core/legacy/Screen/ScreenManager.py` | 透传状态 |
| `backend/core/legacy/Device.py` | `emulator_state()` / `device_ready_for_use()` |
| `backend/services/scheduler/recovery_state.py` | 新增状态机 |
| `backend/services/scheduler/recovery.py` | L2/L3 改为状态机驱动；删除 wall-clock 常量；修 `failure_store` |
| `backend/services/scheduler_service.py` | 启动门禁状态机；快照增加 recovery/startup state |
| `backend/services/watchdog_service.py` | 公开场景查询/判定方法 |
| `ui/app.py` / `ui/views/detail.py` | 显示恢复/启动状态（复用 start_phase 或新增字段） |
| `test_scene/verify_recovery_state_machine.py` | 新增状态机测试 |
| `test_scene/verify_game_ready_gate.py` | 改为状态驱动测试，删除超时断言 |
| `test_scene/verify_control_health_watchdog.py` | 保持看门狗测试，移除旧恢复常量断言 |

## 五、测试方案

全部用假设备/假模拟器状态，不 sleep、不连真机：

1. `STOPPING → WAIT_EXIT → STARTING → WAIT_PROCESS → WAIT_BOOT → RECONNECTING → READY` 逐状态断言；
2. `present` 一直 True → 停在 `WAIT_EMULATOR_EXIT`，不自动失败；
3. `booted` 一直 False → 停在 `WAIT_EMULATOR_BOOT`，不自动失败；
4. stop/start 命令返回 False → `FAILED`，错误原因明确；
5. 用户停止 → `CANCELLED`；
6. L2：游戏回到登录页 → 自动点击「开始游戏」→ 可操作场景 → READY；
7. 启动门禁：未知/加载页保持 `WAIT_GAME_SCENE`，不因秒数失败；
8. 源码防回退：`recovery.py` 不再出现 `T_RECOVER`/`EMU_STOP_TIMEOUT`/`GAME_FRONT_TIMEOUT`/`DEVICE_READY_TIMEOUT`；
9. 全量批处理 + pytest。

## 六、实施顺序

1. **批次 A**：`EmulatorRuntimeState` + LD/MuMu 状态 + 假状态测试；
2. **批次 B**：`RecoveryStateMachine` 的模拟器重启状态链（先替换 L3）；
3. **批次 C**：游戏重启/登录页状态链（替换 L2 的 `wait_recognizable`）；
4. **批次 D**：启动门禁复用游戏状态机，删除固定预算；
5. **批次 E**：快照/UI 状态展示、文档、全量回归。

每批独立提交，不 push、不 bump 版本。

## 七、已确认的取舍（2026-12-11）

1. **总体恢复链最多 10 分钟**：超过 10 分钟停止调度器，UI 显示恢复状态/失败原因。已实现为 `RECOVERY_TOTAL_BUDGET=600s`，只在总体预算处使用 wall-clock；单状态不设超时。
2. **启动门禁去掉 180s**：复用状态机，等待游戏前台/登录页/可操作画面；用户停止才取消。
3. **MuMu 按推荐实现**：`MuMuManager info` + adb `sys.boot_completed` 回退。
4. **看门狗 60s/180s 检测阈值不动**：它们是检测策略，不是恢复等待时间。

## 八、实施记录

- 新增 `backend/core/legacy/Screen/emulator_state.py`：`EmulatorRuntimeState`。
- `LD.emulator_state()` 使用 `ldconsole list2` 的 `sysboot/playerpid/topWnd`；`0xFFFFFFFF` 视为无效 PID。
- `MuMu.emulator_state()` 使用 `MuMuManager info`，失败回退 adb `sys.boot_completed`。
- `Device.emulator_state()` / `Device.device_ready_for_use()` / `ScreenManager.emulator_state()`。
- 新增 `backend/services/scheduler/recovery_state.py`：`RecoveryStateMachine` 与恢复阶段枚举。
- L2 重启游戏：前台 → 登录页自动点「开始游戏」→ 连续 2 帧可操作场景。
- L3 启停模拟器：关闭 → 确认退出 → 启动 → 确认进程 → 确认系统启动完成 → 重建截图/控制 → 拉起游戏 → 确认游戏画面。
- `RecoveryController` 接入状态机；总预算 10 分钟；超时 `_fail` 停调度器并记录系统条幅。
- 启动门禁改为状态机，删除 `GAME_READY_TIMEOUT`。
- 快照增加 `recovery` 字段；UI 显示“恢复中：等待模拟器启动完成…”等状态，失败时 toast。
- 修复 `_fail` 的 `failure_store` 属性错误（改用 `task_failure_store`，兼容旧桩）。
- CONTROL_LOST：删除 `CONTROL_RECOVER_TIMEOUT=30s`，改为 `WAITING_CONTROL` 条件状态；控制健康总线 + manager.ready 满足才恢复，否则一直等到 10 分钟总预算。
- 测试：`verify_recovery_state_machine.py`、`verify_emulator_state.py`；`verify_game_ready_gate.py`、`verify_control_health_watchdog.py` 改为状态驱动。
- 全量批处理 135/135 PASS；pytest 132 passed / 8 deselected / 3 xfailed / 3 xpassed。

## 九、剩余风险

- 状态机不设单状态 wall-clock 超时：模拟器永远不 `sysboot` 或游戏永远不 ready 时会持续等待，直到 10 分钟总预算或用户停止。
- MuMuManager 不同版本 JSON 字段可能不同，已做候选键解析与 adb 回退；仍建议真机验证。
- 看门狗检测阈值保持 60s/180s。

## 十、原待确认问题（已由用户 2026-12-11 回答）

1. **无限等待**：状态机不再用时间自动失败，如果模拟器永远不 `sysboot` 或游戏永远不 ready，恢复会停在等待状态，直到 10 分钟总预算或用户停止。是否接受？
   - 推荐：接受，UI 显示状态 + 用户可停止；
   - 备选：保留一个“最终安全上限”，但不再是性能敏感固定值（例如用户手动配置）。
2. **MuMu 状态**：先只实现 LD 的 `sysboot` 精确状态，MuMu 用 `MuMuManager info` + adb 回退，还是本轮只保证 LD、MuMu 保持现有行为？
3. **启动门禁**：是否也去掉 180s 固定预算，改为“等待状态 + 用户停止”（推荐按你的原则），还是先只改恢复链、启动门禁暂时保留？
4. **看门狗检测阈值**（60s/180s）属于“检测策略”而非“恢复等待”，本轮是否保持不动？
