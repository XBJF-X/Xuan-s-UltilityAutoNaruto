# 用户反馈报告：模拟器重启才能正常连接（Config_1 / emulator-5554）

- 日期：2026-12-20
- 现场：`C:\Users\ATRI_Robots\Desktop\模拟器重启才能正常连接`（只读分析，未触碰用户配置/模拟器）
- 用户安装：`D:\app\Xuan`（V17 同目录升级到 `0.18.8`，commit `ca59aa6`，10 个配置迁移）
- 反馈配置：`Config_1`（用户名 咕哒夫周二不祈福，串口 `emulator-5554`，MiniTouch 控制，MuMu 截图实例 0）
- 结论：**是 `emulator-5554` 这一个模拟器实例的 minitouch 握手失败，不是串口/ADB 掉线或 `0.18.8` 更新把控制链路改坏。** Xuan 进程、配置、串口、ABI/SDK 均正常；同一份 minidevice 二进制在其它实例（5556/5558/5562）都连接成功；用户重置 ADB server 无效，最后**重启该模拟器实例后同一配置立即恢复**（15:59:34 起成功运行）。现有日志只能定位到“minitouch 进程存在但 socket 返回空/单 token 握手”，无法进一步看到设备端 minitouch 的 stdout/stderr，因此设备侧为何进入该状态尚无直接证据。

---

## 1. 时间线（全部可复核）

| 时间 | 事件 |
|---|---|
| 15:41:27–15:41:51 | 启动 `0.18.8`（`D:\app\Xuan`）；V17 迁移 10 个配置；ADB 预热成功，发现 3 个设备：`emulator-5554`、`emulator-5556`、`emulator-5558` |
| 15:43:01 | Config_2（`emulator-5556`）启动，minitouch 握手成功（`pid=6070`，max_contact=10，1080x1920） |
| 15:43:10 | Config_4_副本（`emulator-5558`）启动，minitouch 握手成功（`pid=5209`）；但 HTTP 返回 500（见 §4） |
| 15:44:35 | Config_4_副本_副本_副本_副本（`emulator-5562`）启动，minitouch 握手成功（`pid=10272`）；同样 HTTP 500 |
| 15:48:57–15:55:54 | **Config_1（`emulator-5554`）连续 6 次启动失败**，每次 3 次初始化重试均失败：`MiniTouch 构造失败 ... ValueError: not enough values to unpack (expected at least 5, got 1)`；`设备未就绪（控制实例未就绪）` |
| 15:50:00 / 15:53:40 | 用户分别把 `模拟器类型` 改为 `MuMu`、再改回 `0`；期间失败依旧，证明不是类型/截图配置问题 |
| 15:52:26 | 用户点“重启 ADB 服务”：`POST /api/device/Config_1/adb-restart` 成功；日志警告当时仍有 6 个活跃会话（其它实例）；**Config_1 在 15:52:50 仍失败** |
| 15:55:54–15:59:34 | 期间 Xuan 无重启、无配置改动、无自动操作；用户反馈重启该模拟器实例 |
| **15:59:34** | 同一 Config_1、同一串口 `emulator-5554`、同一 MuMu 截图/路径，**MiniTouch 握手成功**（方向 1，1920x1080，max_contact=10，pid=5901） |
| 15:59:36–16:04:52 | 调度器正常启动并运行 5 分 15 秒，16:04:52 用户手动停止，`MiniTouch 已完全释放`，无错误 |

关键对照：**失败 6 次与成功 1 次之间，配置、串口、截图模式、Xuan 进程均未变化；变的只有模拟器实例被重启。** 这与用户“模拟器重启才能正常连接”的反馈一致。

---

## 2. 失败的技术细节

6 次失败均是同一链路、同一位置：

1. `MiniTouch` 包装层先验证 MiniTouch 路径（`/data/local/tmp/minitouch` 已存在，文件 27464 字节，mtime 为本次推送时间）、自动推送新二进制（`ls` 看到 `-rwxrwxrwx 1 shell shell 27464 ... /data/local/tmp/minitouch`）。
2. `minidevice.touch.minitouch.MiniTouch.__init__` 正常执行到 `start()`：
   - `__start_minitouch_server` 通过 `adb -s emulator-5554 shell /data/local/tmp/minitouch` 启动；
   - `forward_port` 后建立 TCP socket，读取 minitouch 握手；
   - 抛 `ValueError: not enough values to unpack (expected at least 5, got 1)`，位于 `minidevice/touch/minitouch.py:70-72`：
     `_, self.max_contacts, self.max_x, self.max_y, self.max_pressure, *_ = socket_out.readline()...split(" ")`。
   - 这说明**服务端返回的 `^ ...` 行只有 1 个 token（通常为空串/EOF 或畸形单 token）**，不是 Xuan 的 MiniTouch 封装解析错误。
3. 失败瞬间的现场诊断：
   - `getprop ro.product.cpu.abi -> x86_64`、`ro.build.version.sdk -> 32`；
   - `pidof minitouch -> 10159 / 10194 / 10232`（每次重试都有新 PID，说明进程被启动/重建过）；
   - `ls -ld /data/local/tmp/minitouch` 为 27464 字节普通文件，与 `minidevice/bin/minitouch/libs/x86_64/minitouch` 大小一致；
   - `屏幕方向:1 1920x1080` 等设备信息读取正常。
4. 同一份 `runtime\Lib\site-packages\minidevice` 二进制在本次同一时间段内成功连接了 `emulator-5556`、`emulator-5558`、`emulator-5562`、`127.0.0.1:5563`（后者为 5562 的 ADB 别名），因此**不是 minidevice 二进制损坏、架构不匹配或整体 ADB 不可用**。
5. 失败后 `minitouch` 进程仍留在设备端（`pidof` 非空），Xuan 重试时会再 `kill` 旧进程并重新 push/启动；用户点“重启 ADB 服务”只重置主机 ADB server，不会清理模拟器内部的 `localabstract:minitouch`/进程状态，所以 15:52:50 之后仍失败；重启**模拟器实例**后才恢复。

### 现有日志无法回答的部分

`minidevice` 启动 minitouch 时把 `stdout/stderr` 重定向到 `DEVNULL`，握手只有 `split` 后异常，不记录原始行；Xuan 的 `_diagnose_minitouch_failure` 只采集 `ls`、`pidof`、`getprop`，没有：
- minitouch 子进程退出码/是否真的存活到握手；
- 是否同时存在旧 minitouch/其它占用 `localabstract:minitouch` 的进程；
- `adb forward --list` 与该端口映射；
- socket 第一行原始字节、EOF/超时区分；
- `/data/local/tmp/minitouch` 的哈希（需排除文件被替换/损坏）。

因此**不能仅凭本日志断言设备端 minitouch 为何返回空握手**（可能是该实例内部旧 minitouch/抽象 socket 状态异常、minitouch 进程启动后异常退出、或模拟器输入通道状态异常）。可以确定的是：它局限于 `emulator-5554` 实例，重启该实例即可清除，且与 0.18.8 的版本变更无直接因果证据（同版本、同二进制、同进程期间其它实例正常）。

---

## 3. 用户侧最快解决

1. 对报 `MiniTouch 初始化失败 ... not enough values to unpack ...` 的配置，**直接重启对应的模拟器实例**（不是只重启 Xuan，也不是只点“重启 ADB 服务”），等模拟器完全启动后再点“启动调度器”。
2. 用户本次已实际验证：重启后同一配置 15:59:34 即握手成功，后续任务正常；无需重装/重填串口。
3. 若重启后仍失败，再收集完整 `Xuan.log`、`backend.log`、`Main.log` 并反馈；不要反复点启动（会重复 kill/启动 minitouch、刷多轮错误）。
4. 本次成功启动时 `控制模式: MiniTouch`、`截图模式: MuMu`、`串口: emulator-5554` 均保持一致，无需改配置。

---

## 4. 同批日志发现的另一个独立问题（建议另行修复）

日志里 `Config_4_副本`（15:43:10）与 `Config_4_副本_副本_副本_副本`（15:44:35）启动请求返回 **500 UnicodeEncodeError**：

- 调用栈：`backend/api/scheduler.py:432` `JSONResponse(..., headers={"Location": f"/api/scheduler/status/{config_id}"})` → Starlette 用 `latin-1` 编码响应头失败（`UnicodeEncodeError: 'latin-1' codec can't encode characters in position 31-32`）。
- 但 `SchedulerManager` 已创建调度器并预占串口，后台随后也成功启动了 minitouch（`emulator-5558` / `emulator-5562`）——即**实际已受理启动，只是 HTTP 响应编码崩溃**；这会让 Qt 客户端认为启动失败、状态与实际不一致，并可能留下“用户重复启动/停止”的困扰。
- 同源位置还有 `backend/api/scheduler.py:468`（停止接口的 `Location`）。
- 修复建议（后续实施）：`Location` 中的 `config_id` 使用既有的 URL 编码（`urllib.parse.quote(config_id, safe="")`，或不再返回自定义 Location header），并加非 ASCII 配置名回归用例。此问题与本轮 `emulator-5554` 握手失败根因不同，但同一用户日志中真实发生，应一并修。

另外：`launcher.log` 的“未找到依赖库自带 adb，回退 PATH adb”是启动器层告警；后端实际使用 runtime 自带 adb，ADB 预热、多个实例连接均正常，**不是本次连接失败原因**。15:52:26 的“显式重置 ADB server 时仍有活跃会话”也只是当时用户点击重启 ADB 服务的记录，Config_1 在点击前后都失败，不能解释/修复设备端 minitouch 握手问题。

---

## 5. 后续改进建议（不新增并行机制）

1. **扩展既有 `_diagnose_minitouch_failure` 诊断**：在握手失败时补充 `adb forward --list`、`pidof minitouch` 完整列表、minitouch Popen 退出状态、握手原始第一行/第二行（hex/长度）与 EOF 区分，并尽量捕获设备端 minitouch stderr（例如单独短时运行捕获输出或以文件重定向方式采集；复用现有诊断入口）。
2. **错误提示按类别细化**：当 3 次重试全是 minitouch 握手 `ValueError` 且 `pidof` 有进程时，提示“疑似该模拟器实例 minitouch/输入通道状态异常，请重启该模拟器实例后重试；其它实例正常时无需改串口/截图设置”，避免用户只看到“请检查串口和截图设置”而误改配置（本次用户就被引导去改模拟器类型、重启 ADB，耗时约 11 分钟）。
3. **保留失败时现场**：失败重试前不要无脑重复 kill/push 同一二进制，可先记录一次原始握手/进程状态；仍按既有重试上限执行。
4. **另外修复** `scheduler.py` 非 ASCII `config_id` 的 `Location` 响应头编码问题，并覆盖 `_副本` 等中文配置名启停测试。

---

*本报告只读分析，未修改用户数据或代码。*

---

## 6. 后续实施（2026-12-20）

按要求完成了两项改造（`docs/plan-minitouch-diagnostics-location-2026-12-20.md`，
提交见 git 历史；未推送/未发版）：

### 6.1 补齐握手失败诊断采集

在既有 `MiniTouch._diagnose_minitouch_failure` 入口内扩展（未替换 minidevice）：

- **minitouch 启动子进程退出码/输出**：对 `minidevice.touch.minitouch` 的
  `subprocess` 名称安装一次性只读代理；仅 `_build_core` 当前线程设置了诊断 sink 时，
  把 `Popen` 的 `stdout/stderr` 从 `DEVNULL` 改为管道并记录句柄。构造失败后输出
  `cmd`、`exit_code=<退出码>` 或 `exit_code=<未退出：进程仍在运行>`、`stdout_tail`、
  `stderr_tail`；无 sink 时完全透传。原异常场景若进程仍存活，会明确记录“未退出”，
  若已退出则能读到真实退出码与错误尾部。
- **握手原始字节**：从 `adb forward --list` 中筛选本设备 `localabstract:minitouch`
  的已有转发（不新建转发、不改映射），复用该端口读取最多两行握手响应，记录
  `len`、`repr`、前 80 字节 `hex`；连接失败/无匹配 forward 也分别记录。探测超时 1s，
  失败不影响重试。
- **`adb forward --list`**：记录本设备匹配项以及其它实例的 `minitouch` 转发
  （便于发现旧转发/串扰）；无转发时明确记录“空（当前无任何转发）”。
- **旧抽象 socket/进程占用**：追加 `ps -A`（过滤 `minitouch`）、
  `cat /proc/net/unix`（过滤 `minitouch` 抽象 socket）、`pidof minitouch` 前 4 个 PID 的
  `/proc/<pid>/status`（Name/State/PPid/Uid）与 `/proc/<pid>/fd`（socket inode 行）。
- 原 `ls`/`pidof`/`getprop` 诊断保留；新增单测全用 fake 进程/adb/socket，不碰真实设备。

### 6.2 修复中文配置名启停 500

- `backend/api/scheduler.py` 启动/停止两处 `Location` 头改为
  `quote(config_id, safe="")`，中文配置名输出
  `/api/scheduler/status/Config_4_%E5%89%AF%E6%9C%AC`；ASCII 配置名保持不变。
- 新增 `test_scene/verify_scheduler_config_id_header.py`：中文配置名启动/停止均 202、
  `Location` 正确编码、latin-1 可编码、ASGI 发送状态正常；ASCII 用例不变。

### 6.3 验证结果

- `verify_minitouch_diagnostics.py`：8/8 通过（退出码/仍在运行、stdout/stderr 尾部、
  raw 握手字节、forward 列表、`ps`/`/proc/net/unix`/PID status/fd、异常不抛）。
- `verify_scheduler_config_id_header.py`：3/3 通过。
- `verify_minitouch_and_update_guards.py`：19/19 通过。
- 全量快速批次：**176/176 PASS**（此前 174，新增 2 个回归脚本；退出码 0；
  日志 `E:\Temp\xuan_batch_20261220_after_fixes.log`），其中
  `verify_minitouch_diagnostics.py` 8/8、`verify_scheduler_config_id_header.py` 3/3、
  `verify_minitouch_and_update_guards.py` 19/19 均 PASS。
- 重型脚本 `verify_touch_residue_fix.py` 的 `TouchResidueTest` + `MiniTouchResidueTest`
  36/36 通过（其余历史滞后用例不在本次范围）。

**待观察**：本次改造让下一次同类现场能直接回答“minitouch 是退出了还是还在运行、
握手实际返回了什么、forward 是否指向旧连接、抽象 socket 是否被旧进程占用”。它不改变
“单实例异常 → 重启该模拟器实例即可恢复”的既有结论，也不引入自动重启模拟器/杀 adb
server 等新恢复动作。
