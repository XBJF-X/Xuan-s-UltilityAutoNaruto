# 事故：冬日烟花季主页长期静止被误判 PICTURE_FROZEN（2026-12-19）

## 现象

- 配置：`Config_1`（用户 `玄不救非`，持久配置），启用任务 `冬日烟花季`。
- 日志：`log/2026-12-19/玄不救非/Xuan.log`。
- 时间线：
  - `19:00:00` 任务按排期开始（`每日 19:00 ~ 22:00`，最长执行 `3h00m`）。
  - `19:00:15~19:00:20` 进入 `冬日烟花季-主页`，点击 `点燃烟火` / `免费烟火` 后启动连点器
    （点击 `领取` / `关闭红包` 坐标，任务处理函数返回 `False` 持续停留在主页）。
  - `19:16:54` 监视器告警：`[PICTURE_FROZEN] 画面静止已超过 61 秒，探针点击无反应`。
  - `19:16:57` 恢复流程停止任务（`结果=卡死停止`，耗时 `16m56s`）并执行 L2 重启游戏；
    `19:18:06` 恢复后任务重新进入执行队列；`19:18:17` 用户手动停止调度器。
- 该任务的设计就是进入主页点亮烟火后持续连点约 3 小时；没有新红包/弹窗时画面可以
  完全静止，属于正常等待，不是游戏或模拟器卡死。

## 根因

- `TimeoutWatchdog._check_once()` 的 `PICTURE_FROZEN` 是全局判定（与场景/任务无关）：
  帧差无变化 ≥ 60s → 探针点击（`X_探针1/2`、`返回`）→ 仍静止即告警。
- 探针坐标取自 `主场景`，在 `冬日烟花季-主页` 上点击不会产生画面变化；而任务本身就在
  该场景长期停留、连点空白坐标，于是 `19:16:54` 被误判为画面冻结并触发恢复。
- 看门狗原本已有「场景分类冻结」机制（`SceneCategory` / `SceneHoldState` +
  `SCENE_LOGIN_PREFIXES` / `SCENE_UPDATE_NAMES` / `SCENE_LOADING_NAMES` /
  `SCENE_MAINTENANCE_NAMES`），这些场景期间跳过 `UNRECOGNIZED` / `PICTURE_FROZEN`；
  但 `冬日烟花季-主页` 不在任何分类表中，落入 `NORMAL`，因此按全局静止判定误报。

## 既有机制审查

| 现有机制 | 结论 |
| --- | --- |
| `SceneCategory` / `SceneHoldState` + `SCENE_*_NAMES` 场景分类冻结（`f95fd289`） | **直接适用**：注释即约定“后续补充加载/维护场景名时直接扩展”；命中后跳过 `UNRECOGNIZED`/`PICTURE_FROZEN`（含探针），保留控制通道失效/截图失败检测，回到可操作场景自动解除并重置计时。 |
| `BaseTask.expect_restart` / `suspend_watchdog` / `resume_watchdog` | 面向重启窗口的主动冻结：连续 2 帧可操作场景自动解冻、默认 300s 兜底，且冻结期间控制/截图失败也不判；不适合 3h 静止等待。 |
| 旧 `declare_waiting` / `wait_for` / “连点视为等待” | v0.18 已整体删除；旧语义只放宽 `SCENE_STUCK` 场景停滞阈值，**不豁免** `PICTURE_FROZEN`/`GAME_FROZEN`，不能解决本事故。 |

结论：复用既有场景分类冻结，不新增任务级静止声明或看门狗并行状态。

## 修复

- 在 `watchdog_service.py` 现有场景名表 `SCENE_LOADING_NAMES`（加载/长等待场景集合）加入
  `冬日烟花季-主页`，并注明原因；`冬日烟花季-点燃免费爆竹` 初始弹窗不加入，若卡住仍按
  原逻辑检测。
- 未改 `BaseTask` / `DongRiYanHuaJi` / `TimeoutWatchdog` 状态机：命中后由既有
  `heartbeat()` → `_apply_scene_category_locked()` → `SceneHoldState` 生效：
  - `_check_once()` 的既有 `scene_held` 分支跳过场景相关判定（因此不判
    `UNRECOGNIZED` / `PICTURE_FROZEN`，也不做探针点击）；
  - 控制通道失效、连续截图失败（`EMULATOR_FROZEN`）仍在 `scene_held` 之前检测；
  - 回到普通可操作场景时解除 hold，重置 `_last_frame` / `_static_since`，重新累计 60s。
- 初次实现曾新增 `BaseTask.static_picture_scenes` / `allows_static_picture` 与看门狗
  `_static_exempt_scene`；审查后已移除，改为上述既有机制复用。

## 回归

- `test_scene/verify_watchdog_incidents.py` 新增 `WinterFireworksSceneHoldTest`：
  - 主页在 `SCENE_LOADING_NAMES`、初始弹窗不在；
  - 主页 hold 期间静置 61s 不判 `PICTURE_FROZEN`、不探针；回到主场景后重新按 60s + 探针
    正常触发 `PICTURE_FROZEN`；
  - 场景 hold 下连续截图失败仍触发 `EMULATOR_FROZEN`；
  - 初始弹窗（不在分类表）静态 61s 仍正常触发 `PICTURE_FROZEN`。
- 既有 `test_scene/verify_watchdog_scene_hold.py` 覆盖场景 hold 的通用语义（含未知场景
  不提前解除 hold、更新/登录分类、暂停恢复确认），无需改动。
- 文档同步：`docs/task-schedule-guide.md` 的卡死恢复章节补充场景分类冻结说明。

## 边界

- 这是既有场景分类冻结的语义：`冬日烟花季-主页` 进入 hold 后，若画面卡到未知场景，
  `UNRECOGNIZED` 也不会触发，且 hold 不会因未知画面提前解除（与版本更新/加载页一致）；
  仍由控制通道失效、连续截图失败以及任务 `task_max_duration`（3h）兜底。若后续需要
  “允许静止但未知超时仍能脱困”，应扩展既有场景分类/hold 的语义，而不是另起任务级表。
- `冬日烟花季-主页` 在分类上属于 `LOADING`（非 `NORMAL`），因此
  `TimeoutWatchdog._is_playable_scene()` 不把它视为可操作画面；L2/L3 重启后游戏回到
  主场景，`wait_recognizable` / 恢复等待不受影响。正常执行期间任务以心跳维持该场景
  hold 与 `_check_once` 跳过判定。
