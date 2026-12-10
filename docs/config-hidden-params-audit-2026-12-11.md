# 配置项“代码常量下放 Config”审计（2026-12-11）

## 结论

`Config.get_config()` 目前读取的**顶层配置键共 28 个**：

- **16 个**在 `src/DefaultConfig.json` 中有正式 schema；
- **12 个**不在 `DefaultConfig.json`，属于“代码里有默认值、但用户配置 JSON 可覆盖”的隐藏参数；
- 另有 **1 个** `自动更新` 只残留在旧配置 JSON 中，代码已不从 `Config.get_config()` 读取（它属于全局 `setting.ini`）。

其中 **7 个 `超时检测-*` 与 1 个 `启动就绪等待秒` 是典型的“代码常量下放 Config”**。`启动就绪等待秒` 已从代码读取中移除；`超时检测-*` 仍是隐藏可调参数。

> 统计口径：`backend/**/*.py`、`ui/**/*.py` 中 `Config.get_config()` 的字面量键，加上 `WatchdogService._cfg()` 的间接键。未把任务执行的嵌套参数（`任务 -> 执行参数`）算入顶层配置键。

## 12 个不在 DefaultConfig 的配置键

| # | 配置键 | 代码默认值 | 读取位置 | 性质 | 用户配置现状 |
|---|---|---|---|---|---|
| 1 | `超时检测-启用` | `True` | `watchdog_service.py:234` | 隐藏调参 | 无 |
| 2 | `超时检测-检测间隔秒` | `5` | `watchdog_service.py:501` | 隐藏调参 | 无 |
| 3 | `超时检测-画面静止秒数` | `60` | `watchdog_service.py:210` | 隐藏调参 | 无 |
| 4 | `超时检测-静止阈值` | `1.0` | `watchdog_service.py:651/654/683` | 隐藏调参 | 无 |
| 5 | `超时检测-探针等待秒` | `3` | `watchdog_service.py:220`、`recovery.py:392` | 隐藏调参 | 无 |
| 6 | `超时检测-截图失败上限` | `3` | `watchdog_service.py:552` | 隐藏调参 | 无 |
| 7 | `超时检测-控制失效宽限秒` | `5` | `watchdog_service.py:537` | 隐藏调参 | 无 |
| 8 | `保存截图` | `0` | `scheduler_service.py:452`、`ui/app.py`、`ui/views/detail.py` | 有 UI 开关的每配置项，但无 Default schema | 所有配置都有 `0` |
| 9 | `任务执行顺序` | `[]` | `preset_runner.py:45`、`config_service.py:273/320` | 临时预设内部元数据 | `Config_6=[]` |
| 10 | `MuMu安装路径` | `""` | `config_model.py:90`（转全局 setting.ini）、多处 | 已迁移到全局 `setting.ini` | 旧 JSON 无残留 |
| 11 | `雷电安装路径` | `""` | `config_model.py:90`（转全局 setting.ini）、多处 | 已迁移到全局 `setting.ini` | 旧 JSON 无残留 |
| 12 | `错误自动截图` | `True` | `config_model.py:92`（转全局 setting.ini）、`scheduler_service.py:449`、`BaseTask.py:1280` | 已迁移到全局 `setting.ini` | 旧 JSON 残留 |

> `启动就绪等待秒` 已从代码读取中移除，不再计入这 12 个；它只作为 `Config_1.json` 的旧残留存在（见下表）。

## 旧配置 JSON 的残留键

| 残留键 | 文件 | 代码是否读取 | 处理建议 |
|---|---|---|---|
| `启动就绪等待秒` | `Config_1.json` | 已移除读取 | 可清理；现在不再生效 |
| `保存截图` | 所有配置 | 是（每配置 UI 开关） | 补进 DefaultConfig schema 或明确文档 |
| `任务执行顺序` | `Config_6.json` | 是（临时预设内部） | 保留但标记为内部元数据 |
| `错误自动截图` | 4~6 个配置 | 转读 `setting.ini` | 旧 JSON 残留，可迁移清理 |
| `自动更新` | Config_1~3 | 否（全局 setting.ini UI） | 旧 JSON 残留，可清理 |

## 建议筛选

### 必须处理

1. `启动就绪等待秒`
   - 已从代码读取移除，固定 180s；
   - Config_1 残留值不会再覆盖；
   - 可把 Config_1 里的该键删除，避免以后误读。

### 需要决策的隐藏调参（7 个）

`超时检测-启用 / 检测间隔秒 / 画面静止秒数 / 静止阈值 / 探针等待秒 / 截图失败上限 / 控制失效宽限秒`

二选一：

- **保留可调**：加入 `src/DefaultConfig.json`（明确类型/默认值/范围）并增加设置 UI；
- **不对外**：删除 `WatchdogService._cfg()` 的读取，改为模块常量（当前用户配置里都没有这些键，风险低）。

### 可保留但应补 schema/文档

- `保存截图`：每配置开关，建议纳入 DefaultConfig 的默认字段；
- `任务执行顺序`：临时预设内部字段，不建议当作用户参数展示。

### 迁清残留

- `错误自动截图`、`自动更新`、安装路径：都已是 `setting.ini` 全局项；配置文件里的旧键应迁移/清理，避免“看起来能改但实际不读”。
