# 方案：MiniTouch 握手失败诊断采集 + 中文配置名 Location 修复

- 日期：2026-12-20
- 状态：已实施（见 §5 验证结果）
- 关联事故：[incident-v18-mumu-minitouch-handshake-2026-12-20.md](incident-v18-mumu-minitouch-handshake-2026-12-20.md)

## 1. 背景

用户反馈 `emulator-5554` 的 minitouch 握手失败（`ValueError: not enough values to unpack
(expected at least 5, got 1)`），但旧诊断只采集 `ls`/`pidof`/`getprop`：

- `minidevice` 启动 minitouch 时把 `stdout/stderr` 设为 `DEVNULL`，异常后拿不到
  minitouch 子进程退出码/错误输出；
- 握手失败后没有原始响应字节（空行/EOF/畸形行的区别）；
- 没有 `adb forward --list`，不知道 minidevice 建了哪些 `localabstract:minitouch`
  转发、是否指向旧端口；
- 没有旧抽象 socket/进程占用信息（`/proc/net/unix`、`ps`、`/proc/<pid>/status`、
  `/proc/<pid>/fd` 的 socket inode），无法判断是否有残留 minitouch/旧连接占用。

同一批日志还发现：配置名含中文时，`POST /api/scheduler/start/{config_id}` /
`/stop/{config_id}` 返回 HTTP 500 `UnicodeEncodeError: latin-1`，原因是把未编码的
`config_id` 直接放进响应头 `Location`；此时调度器实际已受理并启动，客户端状态错位。

## 2. 目标

1. 在现有 `MiniTouch._diagnose_minitouch_failure` 诊断入口内补齐四类信息，不新增并行
   诊断机制/状态表：
   - minitouch 启动子进程退出码/是否仍在运行、stdout/stderr 尾部；
   - 握手原始字节（复用 minidevice 已建的 forward 读取两行，记录长度/`repr`/hex）；
   - `adb forward --list` 中本设备相关转发；
   - 旧抽象 socket/进程占用：`pidof minitouch`、`ps -A`、`/proc/net/unix`、
     每个 pid 的 `/proc/<pid>/status` 与 `/proc/<pid>/fd` socket 行。
2. 修复启停接口 `Location`：使用 `urllib.parse.quote(config_id, safe="")`，兼容中文
   配置名；补中文配置名回归用例（启动 + 停止）。
3. 保持现有重试/释放行为不变；诊断只记日志、不抛异常、不改变控制流。

## 3. 设计

### 3.1 启动进程捕获（minidevice Popen 包装）

- 复用现有 `_build_core` 与 `_diagnose_minitouch_failure` 入口，不替换 minidevice。
- 在 `MiniTouch.py` 导入 minidevice 后，对 `minidevice.touch.minitouch` 模块的
  `subprocess` 名称安装一次性代理 `_MinitouchPopenProxy`；仅当本线程设置诊断 sink
  时，在 `Popen` 调用处把 `stdout/stderr` 改为管道并记录 `(args, proc)` 句柄；无 sink
  时完全透传。
- `_build_core` 在构造 `MiniTouchCore` 前设置线程本地 sink，构造失败后汇总最近一次
  启动捕获（`proc.poll()`：退出码或“仍在运行”；若已退出则 `communicate` 读取
  stdout/stderr 尾部），保存到 `self._last_minitouch_start` 供诊断日志使用；
  `finally` 清除 sink，不影响并发初始化的其它线程。
- 限制：只捕获 `minitouch` 启动子进程（dev 下 `adb shell minitouch`）；成功路径的
  管道由核心持有的 Popen 生命周期管理，不参与协议交互（minitouch 协议走
  `localabstract:minitouch`，不走 stdio）。若代理安装/捕获异常，只降级为旧诊断。

### 3.2 握手原始字节与 forward 列表

- `_diagnose_minitouch_failure` 调用 `adb.forward_list()`，筛选本设备串口或
  `remote` 含 `minitouch` 的转发并逐条记录；
- 复用其中已有的 `localabstract:minitouch` 转发（不额外建转发），用
  `socket.create_connection(("127.0.0.1", port), timeout=1.0)` 读取最多两行原始响应：
  记录每行长度、`repr`、前 80 字节 hex；连接/读取失败记录异常（区分无响应/EOF）。
  探测失败不影响后续诊断与重试。

### 3.3 设备端占用信息

在现有 `ls`/`pidof`/`getprop` 基础上追加（全部经 `_shell_text`，失败只记日志）：
- `ps -A` → 本地过滤含 `minitouch` 的行；
- `cat /proc/net/unix` → 过滤含 `minitouch` 的抽象 socket 行；
- 对 `pidof minitouch` 的前几个 PID：
  - `cat /proc/<pid>/status` → 过滤 `Name/State/PPid/Uid`；
  - `ls -l /proc/<pid>/fd` → 过滤 `socket` 行。
每条日志带 `MiniTouch 诊断[step]` 前缀并截断，避免刷屏。

### 3.4 中文配置名 Location

- `backend/api/scheduler.py` 两处：
  `headers={"Location": f"/api/scheduler/status/{quote(config_id, safe='')}"}`；
- 新增 `test_scene/verify_scheduler_config_id_header.py`：
  启动/停止接口使用 `Config_4_副本` 时返回 202、`Location` 为
  `/api/scheduler/status/Config_4_%E5%89%AF%E6%9C%AC`、可被 latin-1 编码且响应可
  正常 ASGI 发送；`Config_1` 等 ASCII 配置名行为不变。

## 4. 验证

- 新增 `test_scene/verify_minitouch_diagnostics.py`（假 adb/假进程/假 socket，不碰
  真实设备）：退出码/仍在运行、stdout/stderr 尾部、raw 握手字节、forward 列表、
  抽象 socket/进程占用日志；诊断不抛异常。
- 新增 `test_scene/verify_scheduler_config_id_header.py`（mock manager，不启动真实
  调度器）。
- 定向：`verify_minitouch_and_update_guards`、`verify_touch_residue_fix`（相关类）、
  `verify_adb_bootstrap`、全量批次（最终以实际输出为准）。

## 5. 验证结果（2026-12-20）

- 实施内容与 §3 一致；补充说明：
  - 启动捕获使用线程本地 sink + minidevice 模块级 `subprocess` 一次性代理，只在
    `_build_core` 当前线程启用了 sink 时把 `stdout/stderr` 改为管道；
  - `_diagnose_minitouch_failure` 在设备 shell 不可用时仍会记录启动进程状态、forward
    列表失败与握手探测跳过；单条 shell 失败只记录该条失败，不抛异常；
  - 无匹配 forward 时不发起 socket 连接；匹配 forward 时只连接本设备串口对应项。
- 定向测试：
  - `verify_minitouch_diagnostics.py`：8/8 通过；
  - `verify_scheduler_config_id_header.py`：3/3 通过；
  - `verify_minitouch_and_update_guards.py`：19/19 通过；
  - `verify_adb_ready_retry.py`：31/31、`verify_adb_supervisor.py`：10/10、
    `verify_adb_bootstrap.py`：13/13、`verify_scheduler_async_lifecycle.py`：17/17、
    `verify_minitouch_disconnect_evidence.py`：5/5。
- 全量快速批次：**176/176 PASS**（此前 174，新增 2 个回归脚本；退出码 0；
  `E:\Temp\xuan_batch_20261220_after_fixes.log`），新脚本
  `verify_minitouch_diagnostics.py` 8/8、`verify_scheduler_config_id_header.py` 3/3
  均 PASS；报告同步见 `docs/incident-v18-mumu-minitouch-handshake-2026-12-20.md`。
