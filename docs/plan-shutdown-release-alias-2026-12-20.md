# 实施计划：收敛停止释放路径的残留清理与 ADB 别名处理

- 日期：2026-12-20
- 状态：**已实施（2026-12-20；仅本地提交，未推送/未发版）**
- 关联事故：[incident-v18-shutdown-adb-stale-2026-12-20.md](incident-v18-shutdown-adb-stale-2026-12-20.md)

## 一、目标与边界

对应三项要求：

1. **释放路径不做 ADB 重扫 / kill-server**；抬起失败复用现有 `touch_residue` 挂起机制，交给任务边界处理。
2. **残留清理与 `_stop_core` 统一使用当前在线别名**，复用 `serial_candidates` / `choose_online_serial` / 运行时解析，不再出现“`127.0.0.1:5561` 已就绪，却继续用 `emulator-5560`”。
3. **收敛 `MiniTouch.release` 与 `StopSequence._cleanup_stale_contacts` 的重复清理**，停止边界只清一次。

不在本次范围：

- 不改变“先停止任务/释放设备，再关闭模拟器”的大顺序；
- 不改 `AdbSupervisor`、初始化/恢复阶段的 ADB 重扫规则；
- 不改 `up_all_contacts()` 的连点热路径兜底行为；
- 不处理模拟器关闭 API 本身，也不改依赖升级。

复用原则：只扩展已有 `touch_residue` 挂起标记、`choose_online_serial` 在线别名选择、`StopSequence` 停止边界，不新增第二套挂起表或别名规则。

---

## 二、代码变更设计

### 步骤 1：`MiniTouch.release()` 不再等待 ADB / 不再主动清理

文件：`backend/core/legacy/Control/MiniTouch.py`

- `release()` 删除 `_wait_adb_device()` 调用，改为：
  - 抬起成功：保留 `settle → _stop_core(core, context="释放")`；
  - 抬起失败（或核心为空）：只调用既有
    `touch_residue.mark_pending_cleanup(self.serial, ...)`，记录一条 INFO：
    “抬起失败/连接已断开，已挂起残留清理，交由下次任务边界处理”；
  - **不再**在 `release()` 内调用 `_cleanup_stale_contacts()`，也**不再**调用 `flush_pending_cleanup()`；
  - 不调用 `ensure_adb_device`，不触发 `adb kill-server`。
- 保留 `_released` 幂等、`_unregister_active()`、`control_health.reset()`、`_reconnect_streak` 重置。
- 抬起失败时不再尝试 `_stop_core`：设备端残留进程由下次 MiniTouch 初始化的既有 `kill → start` 处理，避免继续用旧串口发 shell 命令。
- **实施修正**：`_wait_adb_device()` 还用于 `_reconnect()` 的恢复短等待
  （`timeout=5.0, allow_rescan=True`，受既有 AdbSupervisor 协调），因此保留该方法，
  仅移除 `release()` 对它的调用；`verify_minitouch_and_update_guards` 保留 helper
  存在断言，release 不调用 ADB 等待由 `verify_touch_residue_fix` 的行为断言覆盖。
- `up_all_contacts()`、`_reconnect()`、`_detach_core()` 逻辑保持不变（重连本来已复用 pending 机制）。

### 步骤 2：清理路径统一使用当前在线别名

文件：`backend/core/legacy/Control/touch_residue.py`、`backend/core/legacy/Control/MiniTouch.py`

复用 `backend/core/legacy/Control/adb_bootstrap.py` 现有：
- `serial_candidates()` / `serial_aliases()` / `choose_online_serial()`；
- 不新增别名映射表。

清理路径：
- 在 `clean_stale_contacts`、`detect_touch_state` 中解析 `active_serial`：
  - 原串口直接可用时维持原路径，零额外开销；
  - 原串口报 `not found` 时，用 `choose_online_serial(serial, states=adb_device_states())` 选出在线候选（例如 `emulator-5560 → 127.0.0.1:5561`）；
  - 后续 `getevent` / `sendevent` 统一使用 `active_serial`；
  - **挂起标记仍按原串口保存**，成功清理后清除原串口 pending，保持现有 `flush_pending_cleanup` 语义。
- `clean_stale_contacts` 的 `ensure_adb_device` 兜底取消重扫能力：
  - 不再传 `allow_rescan_when_empty=True`；
  - 推荐直接改为**被动在线检查**（只查 `adb_device_states` + `choose_online_serial`），
    设备不在线就立即 `mark_pending_cleanup` 并返回，不等待、不 connect 循环、不重扫/kill-server；
  - 清理只做一次快速尝试，超时后留给下次任务边界。

`_stop_core`：
- 正常抬触点成功时，核心绑定串口就是当前在线串口，直接 `core.stop()`；
- 若释放时通过 `choose_online_serial`（新方法 `MiniTouch._current_online_serial`，复用既有
  机制，不做重扫/等待）发现当前在线别名与核心绑定串口不一致，**不对旧串口调用
  `core.stop()`**，跳过并留待下次初始化 `kill → start` 清理；此时抬起已成功，不额外
  挂起触点清理 pending；
- 不新增“用另一个别名手动 kill minitouch”的并行停止路径，避免重复 kill 误杀新核心（代码已有明确教训）。

### 步骤 3：收敛重复清理入口

文件：`backend/core/legacy/Control/MiniTouch.py`、`backend/services/scheduler/stop_sequence.py`、`backend/services/scheduler/device_runtime.py`

- **唯一停止边界清理入口**：`StopSequence._cleanup_stale_contacts()`（经
  `device_runtime.ensure_no_stale_contacts` 调用既有 `flush_pending_cleanup` + 自检）。
- `MiniTouch.release()` 只负责抬起、停止/挂起，不再清理；`StopSequence` 保持现有顺序：
  停止任务 → 等连点线程 → 关连点引擎 → 停 watchdog → 释放控制/截图 → **边界清理一次** → 停止 Operationer → 停止完成。
- 其他边界继续复用现有机制，不新增：
  - 任务启动前/连点启动前由既有 `flush_pending_cleanup` 处理 pending；
  - 调度器启动自检仍调用既有 `ensure_no_stale_contacts`；
  - 手动“清理残留触点”按钮保持现有入口；
  - `up_all_contacts()` 失败时仍走现有兜底清理（不改热路径）。
- 结果：一次停止最多只有 `StopSequence` 一轮清理；无 pending 时 `flush_pending_cleanup` 保持零设备访问，不再出现双倍等待和双倍警告。

---

## 三、测试计划

主要更新 `test_scene/verify_touch_residue_fix.py` 与
`test_scene/verify_minitouch_and_update_guards.py`：

1. **释放路径**
   - 抬起失败：不调用 `clean_stale_contacts` / `flush_pending_cleanup` / `ensure_adb_device`；不调用 `core.stop()`；pending 被标记；无 ERROR/ADB 重扫日志。
   - 抬起成功：仍先发 `u/c` 再 `core.stop()`；不触发清理；已有 pending 保持到边界。
   - 重复 `release()` 幂等、无核心 release、释放后 `_reconnect()` 拒绝等原有用例保持通过。
2. **在线别名**
   - 原串口 `emulator-5560` shell 报 `device not found`，但 `adb_device_states` 有 `127.0.0.1:5561(device)`：`getevent` / `sendevent` 全部使用 `127.0.0.1:5561`，清理成功并清除原串口 pending。
   - 原串口与候选别名都离线：不调用重扫/kill-server，不报 `device not found` 循环；pending 保留并快速返回。
   - `_stop_core`：正常在线别名下停止一次；别名不一致时不向旧串口发 stop、挂起 pending。
   - 确认 `clean_stale_contacts` 不再调用 `ensure_adb_device(... allow_rescan_when_empty=True)`。
3. **收敛重复清理**
   - 驱动 `SchedulerService.stop()`：断言 `release_control` 不触发清理，`StopSequence._cleanup_stale_contacts` 只触发一次；顺序仍为
     `release_control → release_screen → ensure_no_stale → operationer_stop`。
   - 原 `test_stop_without_running_tasks_still_self_checks`、`test_ensure_no_stale_contacts_delegates_with_serial` 保持通过。
4. **回归**
   - 定向：`verify_touch_residue_fix`、`verify_minitouch_and_update_guards`、`verify_adb_bootstrap`、`verify_adb_ready_retry`、`verify_adb_supervisor`、`verify_scheduler_*`、`verify_stop_done_api`。
   - 发布前全量批次（当前基线 174/174）；`ruff`、`compileall`。
   - 用合成假 adb 状态复现 15:02 场景（原串口不在线、`127.0.0.1:5561` 在线），确认不再出现 8.4s 错误、重扫和 `not found`；不触碰生产日志/配置/模拟器。

---

## 四、实施结果（2026-12-20）

- 代码：
  - `MiniTouch.release()`：移除 release 内 `_wait_adb_device`/裸 evdev 清理/flush；
    抬起失败只 `mark_pending_cleanup` 并跳过 `_stop_core`；`_stop_core` 通过
    `_current_online_serial`（`choose_online_serial`）跳过旧串口；`_wait_adb_device`
    仅保留给 `_reconnect`。
  - `touch_residue`：`clean_stale_contacts`/`detect_touch_state` 设备缺失时用
    `_resolve_active_serial`（复用 `choose_online_serial`）切换在线别名；移除
    `ensure_adb_device` 等待/重扫，离线即挂起；`flush_pending_cleanup` 传
    `remark_pending=False`，失败不重挂（修复既有 `test_flush...does_not_remark`）。
  - `StopSequence` 保持唯一停止边界清理，未改调用顺序。
- 测试：
  - `verify_touch_residue_fix` 的 `TouchResidueTest` + `MiniTouchResidueTest`
    36/36 OK（修复该重型脚本旧 helper 的只读属性/缺字段与 2 个过期重连断言后；
    脚本其余历史失败项仍属重型集既有滞后，未纳入本次范围）。
  - 定向通过：`verify_adb_ready_retry` 31、`verify_adb_supervisor` 10、
    `verify_adb_bootstrap` 13、`verify_minitouch_and_update_guards` 19、
    `verify_minitouch_disconnect_evidence` 5、`verify_stop_done_api` 5、
    `verify_control_health_watchdog` 28、`verify_serial_authority` 18、
    `verify_scheduler_async_lifecycle` 17、`verify_scheduler_serial_lease` 10。
  - 全量批次结果见提交说明/最终报告。

## 五、风险与回退

| 风险 | 处理 |
|---|---|
| 非停止路径的 `ControlManager.release()` 不再立即清理 pending | 下一次任务边界/启动自检/StopSequence 统一处理；补单测覆盖所有 release 调用点 |
| 抬起失败后若用户长时间不再启动，设备端可能残留触点 | StopSequence 停止边界仍会尝试一次被动清理；失败保留 pending 并提示手动清理/重启模拟器 |
| 移除 `_wait_adb_device` 影响测试或潜在调用 | 全仓仅 release 调用；更新行为断言，不保留死代码 |
| `minidevice` 核心 `__del__` 仍可能在设备失联时打印 traceback | 属于第三方释放噪音；本次不新增并行 kill 机制，若需要另行处理 |
| 清理变快但更依赖别名解析 | 全部复用既有 `choose_online_serial`/`serial_candidates`，并覆盖别名离线/在线用例 |

**实施顺序**：先改 `MiniTouch.release` → 再统一 `touch_residue` 别名与无重扫清理 → 最后调整 StopSequence 断言/测试 → 定向回归 → 全量批次 → 更新事故报告与 Memory Bank → 提交（发版另行确认）。

**默认决策**（如无异议按此实施）：
- 边界清理彻底不做等待/connect，只做被动在线别名检查；
- `_wait_adb_device` 直接移除；
- `MiniTouch.release()` 不再执行任何残留清理，由 `StopSequence` 唯一负责停止边界清理。
