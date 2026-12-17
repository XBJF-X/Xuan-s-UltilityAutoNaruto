# 模拟器实例身份与 adb 串口冲突方案（MuMu / 雷电）

> 背景：Config_2 一键启动失败；右键菜单除「关闭模拟器」外全部置灰。
> 同时暴露 MuMu 与雷电 adb 串口可能被互相占用，控制信号可能发到同一台模拟器。
> 本文给出原因、设计、落地实现与验证方式。

---

## 1. 现象与根因

### 1.1 右键菜单为什么只剩「关闭模拟器」

一键启动失败后，后端 `launch-chain/status` 返回：

```text
phase = "error"
ok = false
```

前端 `_launch_busy()` 只把 `done` / `failed` 当作终态：

```python
if phase in ("", "done", "failed"):
    return False
return True
```

而后端实际终态是 **`error`**，于是 `launch_phase` 永远停在 `error`：

- 所有 `LAUNCH_ACTIONS`（一键启动、启动模拟器、启动火影、启动调度器）都被判定为
  “一键启动进行中”而置灰；
- 「关闭模拟器」不在 `LAUNCH_ACTIONS` 内，所以成为唯一可点项。

这是**前端状态机 bug**，不是后端进程卡死。

### 1.2 为什么启动失败

现场事实：

```text
Config_2:
  用户 = 拿饭_QQ
  串口 = emulator-5556
  截图模式 = 4（自动推断为雷电）
  雷电实例索引 = 1
  MuMu实例索引 = 1

实际：
  emulator-5554 → MuMu 实例 0
  emulator-5556 → MuMu 实例 1
  emulator-5558 → MuMu 实例 2
  emulator-5560 → 雷电实例 3
```

Config_2 期望的是「雷电实例 1」，但 `emulator-5556` 实际属于 MuMu 实例 1：

1. 一键启动看到 5556 在 `adb devices` 里，误以为目标模拟器已启动；
2. 于是跳过“启动雷电实例 1”；
3. 向 5556 发 `monkey -p com.tencent.KiHan`；
4. MuMu 实例 1 没装火影 → `No activities found`；
5. 点「关闭模拟器」时，代码向雷电实例 1 发 `ldconsole quit --index 1`；
   雷电实例 1 本来就没运行，命令返回成功但什么也没关，MuMu 5556 继续存在。

调度器本身其实启动成功，只是卡在“等待火影回到前台”，被用户取消；
后端状态随后是 `idle`，没有死锁。

---

## 2. 端口模型

### 2.1 默认规律

MuMu 与雷电默认都从 `5554` 开始，每个实例索引 +2：

| 实例索引 | 期望 adb console serial | adb host port |
|---|---|---|
| 0 | `emulator-5554` | 5555 |
| 1 | `emulator-5556` | 5557 |
| 2 | `emulator-5558` | 5559 |
| 3 | `emulator-5560` | 5561 |

### 2.2 关键差异

- **MuMu**：目标 host port 被占用时会自动 +1（如 5557 → 5558），
  实际 adb serial 也会随之变化（例如 `emulator-5555`）。
- **雷电**：不会自动换端口；如果目标端口已被 MuMu 占用，
  雷电实例可能启动失败，或虽启动但 adb 不可控。

### 2.3 为什么不能只信配置里的 serial

`adb devices` 只暴露 serial，不暴露“这个 serial 属于哪个模拟器实例”。
仅凭 `serial in adb devices` 判断目标模拟器已运行，会在端口冲突时
把控制信号打到另一台模拟器。

必须引入**实例身份解析**，而不是“串口是否在线”的单点判断。

---

## 3. 设计目标

1. **身份优先**：先确定 `(family, instance_index)`，再确定实际 serial；
2. **不静默纠错**：串口归属与配置不一致时，明确拦截并提示，不自动把控制
   切到另一台模拟器；
3. **兼容 MuMu +1**：MuMu 实际换了端口时，自动使用真实 serial，
   但不把该 serial 当作别的实例；
4. **失败可诊断**：给出“哪个实例占用了哪个串口”，而不是只说“启动失败”；
5. **所有入口统一**：一键启动、启动/关闭模拟器、调度器预检、MiniTouch 控制、
   卡片运行时门禁使用同一个解析器。

---

## 4. 解析器设计

新增：

```text
backend/core/emulator_ports.py
```

### 4.1 数据来源与优先级

```text
1. 模拟器 VM 进程的 LISTEN 端口（最强）
   例：MuMuVMMHeadless.exe --comment MuMuPlayer-12.0-1 监听 5557
       → adb serial = emulator-5556

2. 终端管理器运行状态
   - LD: ldconsole list2（第 5 列 sysboot）
   - MuMu: MuMuManager info -v all（is_android_started / is_process_started）

3. adb devices 在线状态（只做弱校验，不能单独作为身份依据）
```

进程/监听端口映射比“配置串口在 adb 里”更可靠，因为它能回答
**“这个 serial 到底是哪个实例的”**。

> **MuMuManager 启停命令版本差异（2026-12-17 真机 6.8.8 验证）**：
> 新版（6.8.8）把启动/关闭收进 `control` 子命令，且 `-v` 位于动作前：
> `MuMuManager.exe control -v <实例索引> launch|shutdown`；旧版是顶层动作
> `MuMuManager.exe launch|shutdown -v <实例索引>`。旧写法在新版上会打印整页帮助并
> 返回非 0，导致「启动模拟器 / 关闭模拟器 / 一键启动」失败。
> 统一由 `core/emulator_env.py::run_mumu_manager_action` 执行：新版 `control` 优先，
> 返回非 0 且非 JSON（帮助页）时回退旧版顶层动作；新版 JSON `{errcode, errmsg}`
> 直接解析为结果/可读错误。`MuMuManager info -v <index|all>` 两版写法一致，无需回退。

### 4.2 解析流程

```text
resolve_target(config):
  family = 显式“模拟器类型”，否则按“截图模式”推断（3=MuMu，4=雷电）
  index = family 对应的实例索引
  expected_serial = emulator-(5554 + 2*index)  # 仅常规端口范围；超出返回空，不伪造串口

  bindings = 扫描 VM 进程 + LISTEN 端口 + 管理器状态

  target_binding = bindings[family, index]
  serial_owner   = bindings[配置串口]（找不到再看 expected_serial）

  if target_binding:
      actual_serial = target_binding.serial
      running = true
      if 配置串口 != actual_serial:
          note = "MuMu 端口偏移，实际使用 actual_serial"
      return

  if serial_owner:
      if owner 与 (family,index) 一致:
          running = true; actual_serial = serial_owner.serial
      else:
          conflict = "串口 X 属于 <家族> 实例 N，但配置要求 <家族> 实例 M"
          return

  if 配置串口在 adb 在线:
      running = true（弱校验，不声称已确认归属）
  else:
      running = false
```

**雷电手动串口（当前实现）**：配置 `串口` 非空时优先按手动串口解析。
- 索引绑定存在：手动串口与绑定串口是同一设备（含 `emulator-N` ↔ `127.0.0.1:(N+1)` 别名）
  时使用在线串口；不是同一设备直接返回 conflict（阻止启动）。
- 索引绑定不存在：串口归属其他实例/模拟器时 conflict；无任何归属事实时允许手动串口，
  但 `verified=false` 并写 note（按手动串口使用、未能确认归属）。
- 配置 `串口` 留空：保持按实例索引自动解析；大索引/超出推算范围时不再伪造串口，
  由运行时绑定解析或手动串口兜底。
- MuMu 保持自动解析（端口漂移由运行时绑定纠正），不开放手动串口。

### 4.3 冲突矩阵

| 配置目标 | 串口实际归属 | 结果 |
|---|---|---|
| 雷电实例 1 | MuMu 实例 1 | **拦截**，提示关闭 MuMu 1 或改配置 |
| 雷电实例 1 | 雷电实例 3 | **拦截**，提示索引/串口不一致 |
| MuMu 实例 1 | MuMu 实例 1（端口偏移） | 允许，自动使用真实 serial |
| MuMu 实例 1 | 无归属但 adb 在线 | 弱放行，标记 `verified=false` |
| 雷电实例 3 | 雷电实例 3 | 允许 |

### 4.4 启动后的二次解析

MuMu 启动时可能因为端口占用发生 +1。启动链路在 adb 等待阶段每秒重新解析：

```text
启动模拟器 → 等 adb → resolve_target() 重新取 actual_serial
           → 用 actual_serial 检查火影是否安装
           → 用 actual_serial 启动火影
```

这一步保证 MuMu 端口偏移后不会继续等旧的 serial。

---

## 5. 落地接入点

### 5.1 一键启动 / 模拟器 API

`backend/api/device.py`：

- `_run_launch_chain` 入口先 `resolve_target`：
  - `conflict` → 直接 `phase=error`，不再启动错误目标；
  - `running=false` → 启动配置对应的管理器实例；
  - adb 等待阶段每秒重新解析；
  - 启动火影前检查 `com.tencent.KiHan` 是否安装，没装则明确提示。
- `POST /emulator/start`、`POST /emulator/stop`：
  - 冲突时返回 409，不再向错误实例发送命令；
  - 目标本来未运行时，stop 返回“当前未运行”，不伪造 `ldconsole quit` 的成功。
- `GET /runtime-state`：
  - 返回 `family`、`instance_index`、`serial`、`verified`、`conflict`；
  - `emulator` 不再仅由“配置串口在线”决定。

### 5.2 调度器启动预检与串口租约

`backend/api/scheduler.py`、`backend/services/scheduler_manager.py`：

- 预检先解析实际 serial；冲突记为 error，不允许启动；
- 串口租约按实际 serial 检查，避免两个配置实际控制同一台设备；
- 启动时 Manager 再原子复查一次。

### 5.3 MiniTouch 控制

`backend/core/legacy/Control/MiniTouch.py`：

- 初始化前解析目标实例；
- 冲突直接抛 `MiniTouchInitError`，不会把点击发到错误设备；
- 解析成功但 serial 不同（MuMu +1）→ 使用实际 serial；
- 解析器不可用时才回退旧的“在线 +1”逻辑。

### 5.4 前端右键菜单

`ui/app.py`：

```text
后端终态: done / error
前端终态: done / error / failed / timeout
```

修复后，一键启动失败只影响状态文字，不会长期禁用启动类动作。
同时 `runtime-state.conflict` 会作为启动调度器的置灰原因直接展示。

---

## 6. 配置层建议与迁移

当前配置页同时存在：

```text
模拟器类型（0 自动 / 1 雷电 / 2 MuMu / 3 其他）
截图模式（3 MuMu / 4 雷电）
MuMu实例索引
雷电实例索引
串口
```

这允许出现“截图模式说是雷电、串口却指向 MuMu”的组合。已按以下方式落地：

1. **标准雷电/MuMu 以实例索引为主**：
   - 配置页新增「模拟器类型」下拉（雷电 / MuMu / 其他；旧配置保留“自动”）；
   - 选择雷电/MuMu 后只显示对应实例索引，截图模式自动锁定为 LD(4)/MuMu(3)；
   - 雷电串口可留空自动解析，也可手动填写或从串口列表选择（手动串口优先；冲突阻止启动；
     无绑定事实时允许并标记未验证）；雷电实例索引仍用于启停与 LD 截图；
   - MuMu 串口只读自动展示，不开放手动；从雷电手动串口切到 MuMu 保存时清空残留手动串口；
   - 串口由 `/api/device/{config_id}/emulator-target` 返回实际解析结果。
2. **其他模拟器/真机必须手动填串口**：
   - 类型选择「其他（手动串口）」时必须填写合法串口，可手动输入或从串口列表选择；
   - 雷电类型下也提供串口输入与串口列表，便于自动解析异常时兜底。
3. **默认配置**：
   - `DefaultConfig.json` 默认 `模拟器类型=1`（雷电）、截图模式=4；
   - 旧配置没有该字段时在合并阶段补 `0`（自动按截图模式），避免升级后被默认值改成雷电；
   - `Config_2` 等显式 `0` 的存量配置继续按旧自动行为加载。
4. **一致性校验**：
   - 显式类型与截图模式不一致时，解析器直接返回 conflict，启动/预检被拦截；
   - 配置页初始化时同步截图模式，保存时一并修正；
   - 新建配置不再默认“自动”，避免新用户继续产生类型/串口歧义。

### 当前 Config_2 的建议修改

现场 5556 属于 MuMu 实例 1，且 MuMu 实例 1 没装火影。两种选择：

- 用 MuMu 实例 1：安装火影后，配置改为
  `截图模式=3 / 模拟器类型=2 / MuMu实例索引=1 / 串口=emulator-5556`；
- 继续用雷电 QQ：先关闭 MuMu 实例 1，确认 5556 释放后启动雷电实例 1，
  配置改为 `截图模式=4 / 模拟器类型=1 / 雷电实例索引=1 / 串口=emulator-5556`。

同时 Config_3、Config_5 也有索引/串口不一致，应一并修正。

---

## 7. 测试覆盖

新增/更新的回归：

```text
test_scene/verify_emulator_ports.py
  - LD 目标被 MuMu 占用 → conflict
  - 配置串口指向同族其他实例 → conflict 报配置串口
  - LD 目标已验证运行
  - MuMu 端口偏移 → 使用 actual_serial
  - 无归属但 adb 在线 → 弱放行
  - VM 进程 LISTEN 端口 → serial 解析
  - MuMu JSON / 旧文本状态解析

test_scene/verify_home_cards.py
  - launch_phase=error 后启动类右键动作恢复可点

test_scene/verify_thumbnail_api.py
  - 一键启动 happy path / 模拟器失败 / 火影失败 / 设备就绪等待
  - 火影启动 argv 扁平、串口正确
```

全量：

```text
test_scene/_run_verify_batch.py 157/157 PASS（新增用例后）
```

---

## 8. 已知限制

1. 终端管理器版本差异：
   - MuMu 6.x 的 `info` 是 JSON；旧版本可能是文本。解析器同时兼容两种；
   - 雷电部分 `ldconsole list2` 版本的列含义有差异，进程/端口映射作为兜底。
2. 需要 `psutil` 权限读取进程监听端口；权限不足时降级为管理器状态/adb 弱校验。
3. 非 MuMu/雷电的模拟器（其他 family）仍按原串口逻辑，不做归属拦截。
4. 用户手动填写的串口如果指向其他设备，解析器只能提示冲突，不能替用户修改配置。
5. 端口冲突的最终解决仍依赖用户关闭其中一个实例；程序不应擅自杀掉其他模拟器。

---

## 9. 实施状态

已落地：

- `backend/core/emulator_ports.py`（身份解析）：串口优先由 `(family,index)` 解析，
  显式类型与截图模式不一致时直接 conflict；
- `backend/core/emulator_env.py` MuMu JSON 状态解析修复；
- `backend/api/device.py` 一键启动/模拟器 API/runtime-state 接入，并新增
  `GET /api/device/{config_id}/emulator-target` 供配置页显示自动串口；
- `backend/api/scheduler.py` 预检、`scheduler_manager` 启动租约接入；
- `backend/core/legacy/Control/MiniTouch.py` 控制串口接入；
- `src/DefaultConfig.json` 新配置默认显式雷电；`config_model._merge_v3_configs`
  保证旧配置缺字段时保持自动模式；
- `backend/core/config_schema.py` 默认模拟器类型改为 1；
- `ui/views/config_page.py`：模拟器类型下拉、实例索引联动、串口自动只读/
  其他模式手动、类型与截图模式联动、保存后刷新解析结果；
- `ui/app.py` launch error 终态修复 + conflict 提示；
- 对应回归用例。

下一步（可选）：

- 把解析结果写入日志启动横幅，方便反馈包诊断；
- 卡片右键菜单增加“诊断模拟器串口”入口；
- 对“其他”模拟器的启动能力补齐（当前只保证串口手动配置与 adb 控制）。
