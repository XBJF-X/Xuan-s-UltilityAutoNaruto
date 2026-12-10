# 配置项“代码常量下放 Config”审计与整改（2026-12-11）

## 整改后结论

`Config.get_config()` 读取的顶层配置键共 **20 个**，全部满足：

- 在 `src/DefaultConfig.json` 中有正式 schema；或
- 属于已迁移到 `src/DefaultSetting.ini` 的全局设置（`MuMu安装路径`、`雷电安装路径`）。

**当前没有任何“DefaultConfig/DefaultSetting 里没有、代码却读取”的隐藏键。**

验证方式：AST 扫描 `backend/**/*.py`、`ui/**/*.py` 的 `Config.get_config()` 字面量键，与 `DefaultConfig.json` / `DefaultSetting.ini` 求差集；结果为 0 个 HIDDEN。

当前 20 个读取键：

```text
MuMu安装路径(DefaultSetting)  MuMu实例索引  MuMu操作应用包名  串口  二级密码
任务执行顺序  保存截图  截图模式  扫描间隔  控制模式  模拟器分辨率  模拟器类型
用户名  窗口标题  窗口类名  调试模式  配置类型  键位  雷电安装路径(DefaultSetting)  雷电实例索引
```

## 整改内容

### 1. 看门狗 7 个隐藏调参 → 代码常量

以下键不再从 Config 读取：

- `超时检测-启用`
- `超时检测-检测间隔秒`
- `超时检测-画面静止秒数`
- `超时检测-静止阈值`
- `超时检测-探针等待秒`
- `超时检测-截图失败上限`
- `超时检测-控制失效宽限秒`

改为 `backend/services/watchdog_service.py` 的 `WATCHDOG_*` 常量；`recovery.py` 的探针等待也复用同一个常量。

### 2. `保存截图` → 每配置级正式字段

已加入 `src/DefaultConfig.json`，默认 `0`（关闭）。代码仍从当前配置读取，日志面板开关照常写回。

### 3. `任务执行顺序` → 每配置级正式字段，仅临时预设可改

- 已加入 `src/DefaultConfig.json`，默认 `[]`；
- `PresetRunner` 在顺序为空时按「基础优先级, 名称」生成默认顺序；
- 只有 `config_type=临时` 的任务预设配置页显示拖拽排序；
- `PUT /api/configs/{id}/task-order` 仅接受临时预设，且只保存启用任务、去重；
- 通用 `PUT /setting` 拒绝写 `任务执行顺序`。

### 4. `错误自动截图` → 彻底移除

错误/超时/异常截图现在**始终保存**，用户不可关闭：

- 从 `DefaultSetting.ini`、设置 UI、`Config._GLOBAL_BOOL_KEYS`、`ConfigService`、`SchedulerService`、`BaseTask` 全部移除；
- 错误截图与普通「保存截图」开关独立。

### 5. `自动更新` → 只留在 DefaultSetting.ini

配置 JSON 中的旧残留由 `Config._prune_unregistered_keys()` 自动清理；旧配置也由同一机制删除 `启动就绪等待秒`、安装路径、错误截图等未注册键。

### 6. `启动就绪等待秒` → 彻底移除读取

启动门禁已改为状态机（2026-12-11，见 `docs/recovery-state-machine-plan-2026-12.md`）：不再使用 `GAME_READY_TIMEOUT=180s` 固定预算，只按“游戏前台/登录页/可操作画面”状态推进。该键不再被代码读取，`Config_1.json` 中的 `5` 会由配置加载清理。

## 历史（整改前）隐藏键存档

整改前共有 12 个不在 DefaultConfig 的键：7 个 `超时检测-*`、`保存截图`、`任务执行顺序`、`MuMu安装路径`、`雷电安装路径`、`错误自动截图`。现已全部按上面的原则处理完毕。

## 回归

- 全量批处理：**133/133 PASS**
- `pytest -q`：130 passed, 8 deselected, 3 xfailed, 3 xpassed
- 新增/更新测试：
  - `verify_task_order.py`：默认按基础优先级、显式顺序、仅临时预设可写；
  - `verify_config_load_safety.py`：未注册键清理；
  - `verify_control_health_watchdog.py`：看门狗不得含 `get_config`；
  - `verify_config_page.py`：任务预设顺序面板与 task-order API；
  - `verify_qt_widgets_smoke.py` / `verify_settings_masking.py`：设置项数量随移除更新。
