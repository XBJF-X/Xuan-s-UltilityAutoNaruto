# 2026-12-12 两个现场问题的修复说明

## 1. WinError 10054：远程主机强迫关闭连接 / 恢复失败

### 现场日志

```text
[WARNING] Device.ControlManager | 控制点击失败: [WinError 10054] 远程主机强迫关闭了一个现有的连接。
...（每秒重复）
[WARNING] Watchdog | [CONTROL_LOST] 输入通道失效 7s：点击异常: [WinError 10054] ...
[WARNING] [恢复] 开始处理 [CONTROL_LOST] 任务=要塞争夺战 场景=决斗场-结算
[ERROR] MiniTouch | ADB 设备 emulator-5560 在 11.5s 内未就绪（当前 adb 设备：无）
...
2026-12-12 20:17:43 [恢复] 输入通道不可用（恢复总时长超过 10 分钟），已停止调度器
```

### 根因

1. `MiniTouch._is_disconnect_error()` 只识别 **10053**，没有识别 **10054**。
   - 10054 被当成普通“点击异常”抛出；
   - `ControlManager.click()` 每帧打印一条 WARNING 并返回 False；
   - MiniTouch 从不进入 `_reconnect()`，控制核心一直保留着已经断开的 socket。
2. CONTROL_LOST 的恢复流程 `_recover_control()` 只**被动轮询**健康总线，
   没有任何入口主动调用 `ControlManager.recover_control()`。
   - 点击路径不重建 → 健康总线一直失败；
   - 恢复线程空等 10 分钟预算，最后停调度器。
3. ADB transport 同时断开时，旧重建路径只等 `adb devices`：
   - 不会主动 `adb connect` 同端口候选；
   - 重启 adb server 后仍找不到设备时，没有升级到“重启模拟器”。

### 修复

- `MiniTouch`：
  - 识别 10053/10054/10055/10060/10061 及对应文本；
  - 断开立即触发 `_reconnect()`，返回 False（快失败），不再每秒抛 WARNING；
  - 断开日志边沿触发：首次 WARNING，重连失败期间降为 DEBUG；
  - `click/swipe/tap_command_batch` 返回明确 bool，`ControlManager` 不再把
    “已断开”误判为成功；
  - 重建前检查 ADB 设备；允许重启 adb server / connect 候选串口；
  - 重建成功后解析实际在线 serial（`emulator-N` → `127.0.0.1:N`）。
- `adb_bootstrap`：
  - `emulator-N` 增加 `127.0.0.1:N` 候选（不尝试 N+1，避免连到同机另一个实例）；
  - `ensure_adb_device()` 会对候选串口执行 `adb connect`，并按候选判断就绪。
- `RecoveryController` / `RecoveryStateMachine`：
  - CONTROL_LOST 期间每 10s **主动**调用 `ControlManager.recover_control()`；
  - 每轮重新解析实际 serial，避免 adb connect 切串口后读旧健康桶；
  - 连续 3 次主动重连失败后升级为 `重启模拟器`（L3），不再纯等 10 分钟；
  - 用户停止调度器后不再继续主动重连/重启。

### 回归

- `test_scene/verify_control_disconnect_10054.py`
- `test_scene/verify_control_recovery_active.py`
- `test_scene/verify_control_health_watchdog.py`
- `test_scene/verify_adb_bootstrap.py`
- `test_scene/verify_serial_autoincrement.py`

## 2. 进入任务时窗口已截止，不应关闭模拟器/调度器

### 现场日志

```text
[ERROR] ✖ 窗口超时（已到达可执行窗口截止时间）: TimeOutDeadLineError: [DeadLine]任务执行超时:2026-12-12 20:30:00
[INFO] [要塞争夺战] 任务结束：将关闭模拟器和调度器
...
耗时=0.1s
```

任务刚进入执行、还没有走过任何业务步骤，就因窗口截止触发
`on_deadline → on_complete → _request_task_finish`，停止调度器并关闭模拟器。

### 修复

- `BaseTask` 增加“进入即截止”标记：
  - `_execute()` 首次窗口校验抛 `TimeOutDeadLineError` 时标记
    `_deadline_on_entry=True`；
  - 执行中途（第 2 轮及以后）到达 DDL 不标记，仍按原设计执行“结束后关闭”。
- `BaseTask._request_task_finish()` 检测该标记：
  - 进入时已过期 → 只记 INFO，不登记关闭动作；
  - 正常完成/中途到 DDL → 原行为不变。
- `handle_task_exceptions()` 的窗口超时分支补充说明日志。

### 回归

- `test_scene/verify_deadline_entry_guard.py`
  - 直接执行 `_execute()`，验证首轮 DDL 会设置标记；
  - 验证标记设置后 `_request_task_finish()` 被忽略；
  - 验证正常完成仍会请求结束后关闭。

## 3. 验证结果

```text
批量回归：149/149 PASS
```

未执行 `git push`。
