# SchedulerManager 串口互斥租约

> 日期：2026-12-13
> 目标：同一个模拟器串口绝对不允许被两个调度器同时操作；启动前必须拦截，
> 并避免“检查后、启动前”的并发竞态。

## 1. 行为

- 启动调度器时，`SchedulerManager` 先检查目标串口；
- 已有其他配置处于 `starting / running / stopping`，或仍持有 Device，则拒绝启动；
- 使用**原子预占**（lease）防止两个启动请求同时通过检查；
- 启动失败立即释放，停止收尾完成后释放；
- `emulator-5560` 与 `127.0.0.1:5560` 视为同一设备；
- API 返回 **409 Conflict**，UI 提示占用配置。

## 2. Manager 新增结构

```python
@dataclass
class SerialLease:
    config_id: str
    serial: str
    aliases: frozenset[str]
    state: str
    acquired_at: float

@dataclass(frozen=True)
class SerialConflict:
    serial: str
    owner_config_id: str
    owner_serial: str
    owner_state: str
```

管理器内部：

```python
self._serial_leases: dict[str, SerialLease]
self._serial_leases_lock  # 复用 self._lock
self._lease_watcher       # 每秒清理失效租约的 daemon 线程
```

## 3. 新增 Manager 方法

- `check_serial_conflict(config_id, serial)`：只读检查，供启动预检/UI；
- `reserve_serial(config_id, serial)`：在全局锁内检查并预占；
- `release_serial(config_id)`：释放；
- `serial_leases()`：当前租约快照；
- `start_scheduler(config_id)`：统一启动入口；
- `stop_scheduler(config_id, reason)`：统一停止入口，停止完成后释放租约。

### 启动流程

```text
start_scheduler(config_id)
  -> ensure(config_id)              # 只构造 Service，不初始化 Device
  -> configured_serial()
  -> reserve_serial()
       冲突 -> StartOutcome(serial_conflict)
  -> sched.start_async()
       失败 -> release_serial()
       成功 -> lease 保持
```

冲突示例：

```text
串口 emulator-5560 已被配置 Config_2 的调度器占用（状态=running），
不能同时启动两个调度器
```

### 停止流程

```text
stop_scheduler()
  -> sched.stop_async()
  -> 后台等待 wait_stop_done()
  -> release_serial()
```

停止收尾期间租约保持，避免另一个配置在旧设备还未释放时抢到同一串口。

## 4. 串口别名

在 [adb_bootstrap.py](backend/core/legacy/Control/adb_bootstrap.py) 增加
`serial_aliases()`：

```text
emulator-5560
127.0.0.1:5560
localhost:5560
```

统一映射到同一组比较键。

只做明确等价，不做 MuMu `port+1` 猜测，避免把相邻模拟器实例误判成同一台。

## 5. 状态判定

以下任一情况视为“仍占用串口”：

- `get_status()["status"] in (starting, running, stopping)`
- `running == True`
- `_start_thread` / `_stop_thread` 仍存活
- `device is not None`（停止收尾未完成）

同时比较：

- 配置串口；
- 实际控制串口 `active_serial()` / `resolve_control_serial(device)`。

这样 `MiniTouch` 在 ADB 恢复后从 `emulator-N` 切到 `127.0.0.1:N` 也能拦住。

## 6. 租约 watcher

每秒检查一次：

- 实例不存在 → 释放；
- 实例已停止且无线程/无 Device → 释放；
- 仍活跃 → 更新状态和实际串口别名。

同时覆盖：

- 后台启动失败；
- 用户取消启动；
- 自然结束；
- 停止收尾完成。

## 7. API / UI

- `POST /api/scheduler/start/{config_id}` 改走
  `scheduler_manager.start_scheduler(config_id)`：
  - 受理成功：202；
  - 串口冲突：409，detail 带占用配置；
  - 未填写串口：400。
- `POST /api/scheduler/precheck/{config_id}` 增加串口占用预检，提前提示；
- `POST /api/scheduler/stop/{config_id}` 改走
  `scheduler_manager.stop_scheduler(...)`；
- UI 对 409 的“串口被占用”单独提示，不再误报成“已在启动/运行中”；
- UI HTTP 错误文本优先读取 FastAPI 的 `detail`。

## 8. 回归

新增 [verify_scheduler_serial_lease.py](test_scene/verify_scheduler_serial_lease.py)：

1. 同串口第二个配置被拦截，且不调用 start_async；
2. `emulator-5560` ↔ `127.0.0.1:5560` 拦截；
3. 不同串口可同时启动；
4. 空串口拒绝；
5. 启动失败自动释放租约；
6. 同一配置 already_running 保留租约；
7. 停止完成后释放；
8. `stopping` 状态仍拦截；
9. 并发启动只允许一个成功；
10. 只读预检不创建租约。

相关旧回归已同步：

- `verify_scheduler_registry.py`
- `verify_scheduler_async_lifecycle.py`
- `verify_adb_ready_retry.py`
- `verify_api_event_loop_safety.py`

批量结果：**150/150 PASS**。
