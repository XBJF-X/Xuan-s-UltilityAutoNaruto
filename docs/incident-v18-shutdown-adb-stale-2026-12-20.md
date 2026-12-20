# 事故记录：Config_1 退出时 “ADB 设备 emulator-5560 在 8.4s 内未就绪”

- 日期：2026-12-20
- 现场：`E:\PyProject\Xuan\log\2026-12-20\`（只读分析；Config_1/用户 玄不救非；客户端 `0.18.7` commit `c04b32d9`，LD 实例 3，串口 `emulator-5560`，图表模式 LD，控制 MiniTouch）
- 用户现象：手动停止调度器后日志出现 `抬起触点时连接已断开（WinError 10054）` → `ADB 设备 emulator-5560 在 8.4s 内未就绪（当前 adb 设备：无）` → `残留触点清理暂缓 ... device 'emulator-5560' not found` → `挂起的残留触点清理未成功`。
- 结论：**“关闭调度器/关闭模拟器的顺序”本身没有反：本次是调度器完全停止之后（15:02:41 → `/emulator/stop` 15:02:43）才关闭模拟器。** 直接触发点是**退出时 MiniTouch 的旧 socket 已失效（10054）、且 `emulator-5560` 当时不在 adb 列表中**；`MiniTouch.release()` 的兜底恢复逻辑在释放阶段又触发了 ADB 重扫（`adb kill-server` 后冷启动）与 3s 超时阻塞，被拉长成 8.4s 才报 ERROR；随后 TCP 重连得到的是 `127.0.0.1:5561` 别名，而残留清理仍固定用 `emulator-5560`，于是连续出现 `not found` 和暂缓清理警告。

---

## 1. 本次 15:02 现场还原（全部可复核）

| 时间 | 事件 | 证据 |
|---|---|---|
| 07:51:50 | ADB server 预热完成，设备 `emulator-5560` 在线 | `Main.log` |
| 07:53:22 | Config_1 启动：控制 MiniTouch，截图 LD，串口 `emulator-5560`，LD 找到 `QQ-3 PID=67092` | `玄不救非/Xuan.log:20-43`、`Main.log` |
| 07:54:40–14:02:07 | 任务正常执行；`消耗体力` 等任务在 14:02:06–07 全部结束，之后空闲 60.4 分钟 | `玄不救非/Xuan.log` 尾段 |
| 14:58–15:02:32 | 系统监视器持续记录 `EMU(ld)`, `Ld9BoxHeadless.exe(58828)` 存活 | `System.log` |
| 15:02:31 | 用户手动停止调度器；日志进入 `正在停止调度器…` → `正在释放设备连接…` | `玄不救非/Xuan.log:5619-5633` |
| 15:02:31 | 释放 MiniTouch 时 `抬起触点时连接已断开 ... [WinError 10054]` | `Xuan.log:5634` |
| 15:02:35 | `adb connect 恢复候选串口成功: 127.0.0.1:5561`，随后立刻 `adb 设备列表中暂未发现 emulator-5560，重启 adb server 重新扫描...` | `Xuan.log:5635-5636` |
| 15:02:39 | `ADB 设备 emulator-5560 在 8.4s 内未就绪（当前 adb 设备：无）`；`释放控制实例：设备暂不在 adb 列表，跳过设备端进程终止` | `Xuan.log:5637-5638` |
| 15:02:40 | 残留清理再次 connect `127.0.0.1:5561` 成功、`ADB 设备已就绪: 127.0.0.1:5561`；但随后 `device 'emulator-5560' not found` → 暂缓清理 → `挂起的残留触点清理未成功` | `Xuan.log:5639-5648` |
| 15:02:41 | `调度器已完全停止`；`Main.log` 释放串口租约 | `Xuan.log:5652`、`Main.log` |
| **15:02:43** | 前端/用户调用 `POST /api/device/Config_1/emulator/stop`（关闭模拟器）；`SerialAuthority` 缓存失效 | `Main.log`、`backend.log` 尾行 |
| 15:03:03 | `System.log` 中 `EMU(none) procs=0`，模拟器已退出 | `System.log` |

关键结论：**15:02:31 释放设备时模拟器仍在运行**（`System.log` 15:02:32、15:02:41 均有 `Ld9BoxHeadless.exe(58828)`），**15:02:43 才请求关闭模拟器**。因此不是“先关模拟器导致释放失败”；也不是停止流程先 kill adb server 导致断线。

补充：`backend.log` 还记录了 `minidevice.touch.minitouch.__del__` 试图执行 `adb -s emulator-5560 shell kill <pid>` 时 `AdbError: device 'emulator-5560' not found`，与上述别名失配同源。

---

## 2. 代码层面的直接链路

1. **释放顺序（`backend/services/scheduler/stop_sequence.py`）**
   `stop_sequence.run()` 固定顺序：
   停止任务 → 等连点线程 → 等任务线程 → `_shutdown_clicker_engine()`（`正在释放设备连接…`）→ 停 watchdog → `_release_device_components()`（先 `control_manager.release()` 再 `screen_manager.release()`）→ `_cleanup_stale_contacts()` → 停止 Operationer → `调度器已完全停止`。
   `scheduler_service.stop()` 在 `stop_sequence.run()` **之后**才调用 `_close_emulator_after_task_finish_if_needed()`（`scheduler_service.py:1614-1616`；实现见 `:2174-2199`）。手动停止则由前端在停止流程完成后单独调用 `/api/device/Config_1/emulator/stop`。**顺序设计上是“设备释放完成后再关模拟器”，本次日志也符合。**

2. **释放时旧连接已失效**
   `MiniTouch.release()`（`MiniTouch.py:882-924`）先对已有 `_mt_core` 执行 `_lift_contacts_on()`（发 `u`/`c` 抬触点）。本次异常发生在第一次发送即 10054，说明 **release 开始前 socket 已被对端关闭**。同一时刻 `ensure_adb_device()` 的首次 `adb_device_states()` 也找不到 `emulator-5560`（之后才出现 `adb connect` 成功），说明当时 ADB 侧也不认为 `emulator-5560` 在线。

3. **释放兜底触发了 ADB 重扫，导致 8.4s 与“当前 adb 设备：无”**
   - `MiniTouch.release()` 的 `lifted=False` 分支调用 `_wait_adb_device()`（`MiniTouch.py:902` → `:865-880`），默认 `timeout=3.0`，并固定 `allow_rescan_when_empty=True`。
   - `ensure_adb_device()`（`adb_bootstrap.py:308-395`）发现 adb 设备列表为空 → 允许重扫；先 `adb connect 127.0.0.1:5561` 成功（15:02:35），但随后 `_try_rescan_adb_server()`（`:292-305` → `adb_supervisor.py:118-146`）在 `RESCAN_AFTER` 后直接 `adb.server_kill()` 重启 server，刚刚 connect 成功的设备状态被清掉；`adb kill-server` + 冷启动超过 3s 截止时间，直到 15:02:39 才退出并报 `在 8.4s 内未就绪`。
   - 即：**3s 超时实际上被阻塞式重扫拉长到 8.4s**；“当前 adb 设备：无”是重扫刚结束的瞬时列表，不是模拟器进程不在。

4. **别名失配导致后续清理连续失败**
   - `ensure_adb_device()` 认可 `serial_candidates("emulator-5560")` 中的 `127.0.0.1:5561`（`adb_bootstrap.py:361-365`），所以 15:02:40 残留清理能打印 `ADB 设备已就绪: 127.0.0.1:5561`。
   - 但 `touch_residue.clean_stale_contacts()`（`touch_residue.py:240-306`）重试时仍用原始 `serial`（`emulator-5560`）执行 `_adb_shell(serial, "getevent -pl")`，必然 `device 'emulator-5560' not found`，于是“设备重新上线但读取输入设备仍失败 → 暂缓清理”。
   - 同理 `MiniTouch.release()` 的 `_stop_core`、`MiniTouch.__del__` 也使用对象/核心创建时的 `emulator-5560`，重连后的 `127.0.0.1:5561` 别名不会被它们采用。
   - `MiniTouch.release()` 内已经做过一次 `_cleanup_stale_contacts("释放控制实例时抬起失败")`，紧接着 `StopSequence._cleanup_stale_contacts()` 又做一次；两次都用错别名，于是重复报暂缓/警告。

5. **其它非根因噪音**
   - `_stop_operationer()` 在设备释放之后才调用 `operationer.stop()`，因此 15:02:40 才出现 `正在停止任务: 消耗体力`（该任务实际 14:02:06 已结束），只是日志观感问题。
   - `ScreenManager`/LD 释放没有报错，问题不在截图后端。

---

## 3. 为什么“看起来每次退出都有”

把所有历史 Config_1/Config_2 的 `调度器停止` 片段做了对照（`log/2026-12-17` ~ `log/2026-12-20`）：

| 时间 | 配置 | 上次任务活动→停止间隔 | 结果 |
|---|---|---|---|
| 2026-12-20 15:02:31 | Config_1 | 60.4 分钟 | 失败：lift 10054 + rescan + 8.4s 未就绪 + 残留警告；**模拟器仍存活**，释放后 2s 才 `/emulator/stop` |
| 2026-12-19 15:32:45 | Config_1 | 17.6 分钟 | 失败：lift 10053 + 两次 rescan + 7.4s 未就绪 + 残留警告；`adb connect 127.0.0.1:5561` 被拒绝（该 LD 实例已不在） |
| 2026-12-17 15:54:18 | Config_2 | 5.8 分钟 | 失败：lift 10053 + 7.4s 未就绪（当前 adb 设备有 `bb731938`/`emulator-5560`，仅缺目标 `emulator-5556`；5557 连接被拒绝，目标实例已不在） |
| 2026-12-18 13:07 | Config_1/Config_2 | 125.8 分钟 | 正常：无 lift/rescan/未就绪错误（长时间空闲但连接仍健康） |
| 2026-12-18 21:18 / 21:20 | Config_1 | 0 分钟（任务进行中） | 正常 |
| 2026-12-19 14:04 / 19:18 | Config_1 | 0 / 0.1 分钟（任务后或进行中） | 正常 |
| 2026-12-17 05:30（自动“运行结束：关闭本配置调度器”） / 15:55 | Config_1 | 0 / 16.9 分钟 | 正常 |

结论：
- **不是每次退出必现，也不是单纯“空闲久了就必现”**（12-18 空闲 125.8 分钟后仍干净退出）。
- 失败样本的共同点是：**停止释放时 `emulator-5560` 已不在 `adb devices` / MiniTouch 旧 socket 已断**。可能是外部 ADB server 被重启/隧道丢失、LD 实例被提前关闭等；当前日志只能确认结果（本次 Xuan 在 07:51–15:02:31 之间没有 `adb kill-server` 或重扫日志，也没有应用退出），无法证明具体是谁先断开 ADB。
- 成功样本里，退出时连接仍健康，所以 `MiniTouch.release` 抬起成功 → 不进入 `_wait_adb_device` 兜底 → 不会出现重扫/别名/重复警告。
- 用户记忆中的“每次退出”更准确说是“**每次在连接已失效/模拟器已关之后才停调度器，退出日志就很吵**”；普通运行中停止不会。

---

## 4. 判断

1. **关闭调度器/关闭模拟器的大顺序没有反**：代码和本次日志都是“先停任务、释放设备，再关模拟器”；本次模拟器在释放期间仍存活，2s 后才被 `/emulator/stop` 关闭。
2. **真正值得修的是释放路径中的兜底恢复策略**：
   - 释放不应主动重启 ADB server（`MiniTouch.release` 的 `_wait_adb_device` 应复用既有“暂缓残留清理”机制，而不是重扫/等待）；
   - 重连别名 `127.0.0.1:5561` 应统一用于后续清理/停止，不能一边 `ADB 设备已就绪: 127.0.0.1:5561`、一边 `device 'emulator-5560' not found`；
   - `MiniTouch.release` 与 `StopSequence._cleanup_stale_contacts` 两处重复清理应收敛到单一边界，避免双倍等待和双倍警告。
3. 对用户而言，本次 8.4s 报错和残留暂缓**不影响已经完成的停止**，但若模拟器真残留触点，可能出现“一次点击触发多个坐标”；此时按既有提示在「助手设置 → 串口列表」点「清理残留触点」或重启模拟器即可。

---

## 5. 建议（本次未修改代码）

- `MiniTouch.release()` 在 `lifted=False` 时：不做 `_wait_adb_device(rescan)`，只调用既有的 `touch_residue.mark_pending_cleanup`/`flush_pending_cleanup`（复用现有挂起机制），并将其降级为释放瞬态；需要重试则留到下次任务边界。
- 若必须做短等待，使用 `allow_rescan=False, allow_rescan_when_empty=False`，不对 ADB server 做任何 kill/restart；超时上限要覆盖阻塞 adb 调用，避免 3s 配置变成 8.4s。
- `touch_residue.clean_stale_contacts` / `_stop_core` 统一使用当前在线候选别名（复用 `serial_candidates` / `resolve_runtime` 的既有选别名机制），或在 alias 变化时跳过且不报 `device not found`。
- 合并 `MiniTouch.release` 与 `StopSequence._cleanup_stale_contacts` 的重复清理入口，避免一次停止刷两轮 `ensure_adb_device`。
- 可选：`Operationer.stop()` 的旧任务日志在设备释放后延迟输出，建议在停止序列里先停 Operationer 或不再输出“正在停止任务”对于已结束任务（仅日志噪音）。

---

## 6. 修复实施（2026-12-20）

已按 `docs/plan-shutdown-release-alias-2026-12-20.md` 实施（代码/测试提交见 git 历史；
未推送、未发版）：

- `MiniTouch.release()`：不再调用 `_wait_adb_device()`/重扫/kill-server，不再在 release
  内做裸 evdev 清理或 flush；抬起失败只复用 `touch_residue.mark_pending_cleanup` 挂起并
  跳过 `_stop_core`，等待边界清理与下次初始化既有 kill→start。
- 别名统一：`touch_residue` 清理路径与 `MiniTouch._stop_core` 复用
  `choose_online_serial`；`clean_stale_contacts` 去掉 `ensure_adb_device` 等待/重扫，
  离线只做一次被动尝试并挂起；清理成功后用在线别名执行 `getevent/sendevent`。
- 收敛：`StopSequence._cleanup_stale_contacts` 保持停止边界唯一清理；
  `flush_pending_cleanup` 传 `remark_pending=False`，失败不重挂。
- 实测：`MiniTouch.release` 抬起失败不触发 `ensure_adb_device`、不调用 `core.stop()`、
  不调用清理，只挂起 pending；别名清理/离线挂起/`_stop_core` 跳过均有回归用例；
  定向 11 个脚本 + `verify_touch_residue_fix` 相关 36 例通过。
