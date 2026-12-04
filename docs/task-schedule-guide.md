# 任务排期（Schedule）开发指南

> 适用版本：v0.17.28+（声明式排期重构）
> 相关代码：`backend/core/legacy/Task/schedule.py`、`backend/core/legacy/Task/BaseTask.py`
> 相关测试：`test_scene/verify_schedule.py`、`test_scene/verify_task_schedules.py`

---

## 1. 一分钟上手

新任务只需在类上声明 `schedule`（一行），**不需要**再重写 `_get_execute_window` /
`get_next_cycle_day` / `_handle_*`：

```python
from backend.core.legacy.Task.BaseTask import BaseTask, TransitionOn
from backend.core.legacy.Task.schedule import Weekday, Weekly


class XiuXingZhiLu(BaseTask):
    source_scene = "试炼之地"
    task_max_duration = timedelta(minutes=3)
    schedule = Weekly(Weekday.MON)          # ← 全部时间意图都在这
```

框架据它自动完成三件事：

| 关注点 | 由谁负责 |
| --- | --- |
| 现在能不能执行（窗口校验，每轮检查） | `BaseTask._check_execute_window` → `schedule.windows()` |
| 完成后下次什么时候执行（周期） | `on_complete` → `schedule.default_time(after_cycle=True)` |
| 调度器何时算"到期" | 配置项 `下次执行时间`（由上面的结果写入，调度器只读它） |

### 统一约定

- 窗口是**半开区间** `[start, end)`，多窗口之间是**并集**（任一命中即可执行）；
- `DAY_RESET = 5:01` 是唯一日界常量（游戏 5:00 刷新后留 1 分钟余量）；
- 时间一律 `Asia/Shanghai`；`schedule` 是纯函数，因此可单测、可被前端复制做"调度预演"。

---

## 2. 内置排期对照表

| 类 | 语义 | 现有任务示例 |
| --- | --- | --- |
| `Daily()` | 每日 `[5:01, 次日 5:01)` | 绝大多数日常任务（排行榜点赞、购买体力、每日分享…） |
| `Daily(boundary=time(0,0))` | 每日 0:00 日界 | 情报站 |
| `Daily(at=…, until=…)` | 每日限时窗口 | 冬日烟花季 `19:00~22:00`、无差别预选赛 `18:00~22:00` |
| `Daily(at=time(11,0,20))` | 起点精确到秒、终点为次日日界 | 一乐外卖 |
| `Weekly(Weekday.MON)` | 每周 `[本周一 5:01, 下周一 5:01)`（本周内可补跑） | 修行之路、更多玩法、每周胜场、忍法帖族 |
| `Weekly(Weekday.MON, at=time(12,0))` | 周窗口、自定义起点 | 追击晓组织 |
| `Weekly(days=[…])` | 每周多天各执行一次 | （新需求）每周一/三/五 |
| `WeeklySlot(Weekday.WED, time(21,0), time(21,30))` | 每周固定时段（错过等下周） | （可用）周中限时活动 |
| `Monthly(day=-2, span=timedelta(days=2))` | 每月倒数第 2 天 5:01 起 2 天 | 赛季胜场 |
| `Monthly(days=[-2, -1])` | 每月多个日期（支持负索引） | （新需求）月末两天 |
| `Interval(timedelta(days=2), window_span=timedelta(days=2))` | 冷却 / 补领型 | 高级忍者招募 |
| `AnyTime()` | 不受时间限制 | 占位 / 纯手动任务 |
| `Union(a, b)` / `a \| b` | 多窗口并集 | （可用）多个时段 |
| `Custom(fn, cycle=…)` | 逃生舱：窗口依赖任务参数 | 叛忍来袭、巅峰对决、天地战场、要塞争夺战 |

`task.schedule_description`（= `schedule.describe()`）用于日志与调试输出（例如
"跳过窗口校验（排期规则: 每周一 05:01 起整周）"）；前端**不展示**排期信息。

---

## 3. 常见写法

```python
# 每周一/三/五 各执行一次（完成一次后排到下一个选中日）
schedule = Weekly(days=[Weekday.MON, Weekday.WED, Weekday.FRI])

# 每月倒数第 2 天与最后一天各执行一次
schedule = Monthly(days=[-2, -1])

# 每月 15 日 5:01 ~ 22:00
schedule = Monthly(day=15, until=time(22, 0))

# 多窗口并集（周三 + 周六）
schedule = (WeeklySlot(Weekday.WED, time(21, 0), time(21, 30))
            | WeeklySlot(Weekday.SAT, time(20, 0), time(20, 30)))
```

---

## 4. 需要读任务参数时（层 3）

窗口若取决于**本任务或其他任务**的参数，用 `Custom`：

```python
from backend.core.legacy.Task.schedule import Custom, Weekday, WeeklySlot
from backend.core.legacy.Task.window_advance import advance_windows, read_advance_seconds

PARAM_HAS_PANREN = "执行结束后是否有叛忍"
PARAM_PANREN_MINUTE = "本任务执行多少分钟后执行叛忍"


def _wednesday_slot(base, ctx):
    minute = 30
    if ctx is not None and ctx.param("天地战场", PARAM_HAS_PANREN, False):
        running = ctx.param("天地战场", PARAM_PANREN_MINUTE, 0)
        if running:
            minute = running
    slot = WeeklySlot(Weekday.WED, time(21, 0), time(21, minute))
    # 「提前多少秒进入界面」（0~120，默认 0）：只前移起点，终点不变
    return advance_windows(slot.windows(base),
                           read_advance_seconds(ctx, "天地战场"))


class TianDiZhanChang(BaseTask):
    schedule = Custom(_wednesday_slot,
                      cycle=lambda base: base + timedelta(weeks=1),
                      describe_text="每周三 21:00 起（起点可按参数提前，终点受叛忍参数影响）")
```

### 「窗口起点提前」偏移（`Task/window_advance.py`）

固定时刻开启的活动（周三 21:00 / 周六 20:00）若严格等到开启时刻才寻路，模拟器/手机
导航慢的用户会错过入场时机。公共工具提供两个纯函数，两个任务共用：

| 函数 | 作用 |
| --- | --- |
| `read_advance_seconds(ctx, 任务名)` | 读参数「提前多少秒进入界面」，收敛到 `[0, MAX_ADVANCE_SECONDS=120]`；`ctx` 为 None / 非数字 / bool 一律按 0 |
| `advance_windows(windows, 秒)` | 每个窗口**起点**前移，**终点不变**；`秒 <= 0` 原样返回（默认行为与引入前逐字一致） |

`Custom.default_time()` 取首个窗口起点，因此**"下次执行时间"自动随之提前**，
调度器无需任何改动；窗口校验（`_check_execute_window` / `probe_execute_window`）同理。
参数上限与 `src/DefaultConfig.json` 的 `最大值` 必须一致（由
`test_scene/verify_task_window_advance.py` 断言）。

`ctx`（`ScheduleContext`）提供：
`ctx.param(task_name, param_name, default)`、`ctx.now()`、`ctx.tz`、`ctx.last_run_time()`。
`Custom.bind(ctx)` 返回**新实例**，因此类属性不会被实例间污染。

---

## 5. 扩展一个全新的周期类型（层 2）

例如"每 N 周"，继承 `Schedule` 实现 3 个方法即可，框架/前端/配置都不用改：

```python
class EveryNWeeks(Schedule):
    def __init__(self, n: int, weekday: int, at: time = DAY_RESET,
                 anchor: date = date(2025, 9, 20)):
        ...
    def windows(self, base) -> list[Window]: ...        # 该周期的窗口表（可多个 = 并集）
    def next_cycle(self, base): ...                     # 下一周期参考时刻
    def describe(self) -> str: return f"每 {self.n} 周…"
```

同步清单：新增类 + 在 `test_scene/verify_schedule.py` 补表驱动用例 + 文档表格加一行。
（前端不感知排期；持久化格式不变，仍是 `下次执行时间` 时间戳。）

---

## 6. 时间钩子：需要"例外排期"时才覆盖

绝大多数任务**不需要**任何钩子。确实需要时覆盖 `on_*`（旧名 `_handle_*` 仍可用，基类会转发）：

| 钩子 | 触发时机 | 默认行为 |
| --- | --- | --- |
| `on_complete(now)` | 任务正常完成（`TaskCompleted`） | 下一周期的窗口起点 |
| `on_deadline(now)` | 到达窗口终点被强制结束 | 同 `on_complete` |
| `on_timeout(now)` | 超过 `task_max_duration` | 重新按配置排期（`_handle_initialization`） |
| `on_too_early(now)` | 被调度到时尚未进入窗口 | 重新按配置排期 |
| `on_execute_now(now)` | 「立即执行」 | 当前时间（立即到期） |
| `on_delay(now, delta)` | `schedule_next_with_delay(delta)` | `now + delta`（**不受窗口限制**：显式排期意图） |

示例（结束后联动激活另一个任务）：

```python
    def on_complete(self, current_time):
        if self.config.get_task_exe_param(self.task_name, "执行结束后是否有叛忍", True):
            self._activate_another_task("叛忍来袭")
        return self.get_cycle_execute_time(current_time, completed=True)
```

### 「立即执行 / 被激活 / 预设顺序执行」的窗口语义

`BaseTask._should_skip_window_check()` 为真时不走窗口校验（显式意图优先）：

- `force_execute_now`：用户在总览点「执行」，或被其它任务激活；
- `ignore_time_window`：临时预设模式按顺序执行时由调度器置位。

其余情况按声明式排期校验窗口，不合规抛 `TooEarlyToRun`（未到）/ `TimeOutDeadLineError`（已过）。

### 跨任务激活的窗口守卫（2026-09-13）

`_activate_another_task(名字)`（不传时间 = 立即执行）会经由调度器
`_process_pending_activations → execute_task_now(enable_if_needed=True)` 执行：任务被**临时启用**
并带 `force_execute_now`（跳过窗口校验）。若目标任务此刻已经错过本次窗口，这套组合会让它
"启用着却干不了活"——例如【要塞争夺战/天地战场】自己超窗口/超时长被强制结束后仍去激活
【叛忍来袭】，而叛忍窗口（周三 21:00~22:00 / 周六 20:00~21:00）已过：任务会在游戏里反复
找不到叛忍入口，一直空转到最长执行时长（45 分钟），期间调度器无法执行其它任务。

因此激活前会先调用 `BaseTask.probe_execute_window(now)`（窗口基准取 **now**，不是陈旧的
`last_run_time`）：

- `窗口内` / `不限时间` → 照常激活（`消耗体力` 这类整日窗口任务永远属于此类）；
- `窗口已过期` / `窗口未开始` → **不启用、不登记立即执行**，只记一条 WARNING，交由任务自身的
  排期在下一个周期处理。

排期计算异常（如任务参数缺失）不阻断激活，只留痕后按原行为继续。回归：
`test_scene/verify_activation_window_guard.py`。

### 手动「执行」的窗口校验（2026-09-13，v0.17.43）

总览面板的「执行」按钮走 `POST /api/scheduler/tasks/{config_id}/{task_name}/execute`，
后端统一入口 `SchedulerService.execute_task_now(name, enable_if_needed=False, *,
source, ignore_window)`：

| 触发来源 | `source` | 窗口行为 |
| --- | --- | --- |
| 用户点「执行」 | `SOURCE_MANUAL`（默认） | **先做窗口预检**：`窗口内`/`不限时间` → 放行；`窗口已过期`/`窗口未开始` → 拒绝并返回原因（**不改任何状态**） |
| 用户二次确认「强制执行」 | `SOURCE_MANUAL` + `ignore_window=True`（前端 `?force=true`） | 跳过预检，按旧行为立即执行（保留逃生舱，便于调试/特殊补救） |
| 任务结束后激活另一任务 | `SOURCE_ACTIVATION` | 走上面的 `_skip_expired_activation` 守卫（不做这道预检） |

响应体：`{"ok": bool, "reason": str|None, "window_state": str|None, "schedule": str|None}`，
前端据此提示"窗口已过期/未开始 + 排期"并弹二次确认（`Dashboard.vue`）。`ok=False` 时
"下次执行时间 / force 标记 / 启用状态"三者均不变。

> 背景：过去手动执行也会打 `force_execute_now` 并跳过窗口校验，误触【天地战场】这类窄窗口
> 任务会空跑到最长执行时长（30~45 分钟）、抢占正在运行的任务、还可能级联激活叛忍再来一轮，
> 表现为"调度器卡死，只能关掉重开"。
>
> 回归：`test_scene/verify_manual_execute_guard.py`（12 项：拒绝零副作用、窗口内放行、
> 强制放行、激活来源不预检、旧对象/探测异常兼容、禁用与不存在的原因回传、API `force` 透传、
> 前端接线）。

---

## 7. 迁移与清理状态

- **全部任务已迁移为声明式排期**（含曾用旧 `start_line` 写法的排行榜点赞/冬日烟花季/无差别预选赛/一乐外卖）：
  情报站、冬日烟花季、无差别预选赛、一乐外卖、排行榜点赞、高级忍者招募、修行之路、更多玩法、
  每周胜场、忍法帖点赞分享、忍法帖奖励、追击晓组织、赛季胜场、巅峰对决、天地战场、要塞争夺战、
  叛忍来袭、消耗体力（统一日界 5:01）。
- **旧兼容层已删除**：`start_line` / `dead_line` 类属性与自动映射、6 个 `_handle_*` 转发别名、
  弃用的 `@debug_execute_window` 装饰器全部移除；预设（临时预设）模式的"忽略时间窗口"
  改由显式的 `BaseTask.ignore_time_window` 标记表达（不再靠清空 `start_line` 的 hack）。
- **保留的框架入口**：`_get_execute_window` / `get_next_cycle_day` / `get_cycle_execute_time`
  由 `schedule` 驱动，任务侧无需重写、也不应重写。
- **顺带修复**：`_check_window_invalid` 由"交集判定"改为**并集判定**（多窗口任务不再被误判越界）。
- **窗口可配的任务参数（2026-09）**：
  - 每周胜场：`schedule = Custom(_weekly_windows)` 读任务参数「每周几」（COMBOX 索引 0~6，默认周一），
    仍为"整周窗口"语义（所选星期几 5:01 ~ 下周同日 5:01，可在本周内补跑）；
  - 赛季胜场：`schedule = Custom(_monthly_windows)` 读任务参数「倒数第几天」（INT 1~31，默认 2），
    窗口 = 当月倒数第 N 天 5:01 起 2 天；`Monthly._resolve` 的负索引**不跨越当月界限**
    （超出当月天数时收敛到当月 1 号，如 2 月设 31 → 2 月 1 日）。
- **执行行为可配的任务参数（2026-09-12）**（不涉及排期，只控制任务收尾时是否联动其他任务）：
  - 一乐外卖：`领取后消耗体力`（BOOL，默认开启）——关闭后领完外卖不再激活「消耗体力」，
    「未领到外卖本来就不激活」的既有条件保留；
  - 购买体力：`购买后消耗体力`（BOOL，默认开启）——关闭后购买流程结束（点掉 X 之后）
    不再激活「消耗体力」，购买次数/时长等逻辑不变。
  - 两者都用 `self.config.get_task_exe_param(self.task_name, 参数名, True)` 读取，
    缺省回退 `True` ⇒ 老配置行为与参数化之前**逐字等价**；存量配置由 `_merge_v3_configs`
    自动补默认值，无需手改 `config/Config_N.json`。

---

## 8. 验证与调试

| 目的 | 命令 |
| --- | --- |
| 排期语义单测（窗口/周期/组合子/扩展示例） | `.venv\Scripts\python.exe test_scene\verify_schedule.py` |
| 全任务排期等价性 + 钩子别名 + 快照字段 | `.venv\Scripts\python.exe test_scene\verify_task_schedules.py` |
| 既有调度/激活回归 | `verify_force_preempt.py`、`verify_scheduled_activation.py`、`verify_activation_path_fix.py`、`verify_temp_activation_restore.py` |
| 执行日志与失败重试（各异常分支） | `.venv\Scripts\python.exe test_scene\verify_task_execution_logging.py` |
| 通知服务 + 调度器通知时机 | `.venv\Scripts\python.exe test_scene\verify_task_notify.py` |
| 胜场任务新增参数（每周几 / 倒数第几天） | `.venv\Scripts\python.exe test_scene\verify_win_task_params.py` |
| 体力消耗联动开关（一乐外卖/购买体力）+ 版本展示接口 | `.venv\Scripts\python.exe test_scene\verify_consume_stamina_params.py` |
| 跨任务激活的窗口守卫（叛忍窗口过期不再激活） | `.venv\Scripts\python.exe test_scene\verify_activation_window_guard.py` |
| 手动「执行」的窗口校验（拒绝原因 / 强制执行 / API force 透传） | `.venv\Scripts\python.exe test_scene\verify_manual_execute_guard.py` |
| 识别过程日志开关 + 元素查找/OCR 一条总述 | `.venv\Scripts\python.exe test_scene\verify_recognition_and_search_logging.py` |
| 卡死自救下沉任务线程 + 停止原因驱动重排期 | `.venv\Scripts\python.exe test_scene\verify_task_recovery.py` |
| 未注册场景分流（图内已知立刻回源）+ 循环退避 | `.venv\Scripts\python.exe test_scene\verify_known_scene_return.py` |
| 识别缺边收敛（待补边清单 + 落库接口） | `.venv\Scripts\python.exe test_scene\verify_pending_scene_edges.py` |
| 显式等待 / 连点进展信号（卡死判据=无进展） | `.venv\Scripts\python.exe test_scene\verify_wait_and_progress.py` |
| 处理函数返回值约定（字符串=声明落点） | `.venv\Scripts\python.exe test_scene\verify_declare_next_scene.py` |
| 每日截图上限（配额清理 / 重复画面跳过 / 超限提醒 + 前端弹窗） | `.venv\Scripts\python.exe test_scene\verify_screenshot_quota.py` |

新增任务的验收清单：

1. 声明 `schedule`（或确认默认日窗口正确），不重写窗口/周期方法；
2. `schedule.describe()` 文案能准确说明窗口与周期；
3. 在 `test_scene/verify_task_schedules.py` 加一条窗口断言（迁移前行为 = 迁移后行为）；
4. 跑 `test_scene` 下全部 `verify_*.py`。

---

## 9. 执行日志与失败重试（BaseTask 统一出口）

任务每次执行固定输出「一行开始 + 按需分支 + 一行结束」，全部由 `BaseTask` 的两个装饰器
（`handle_task_exceptions` / `handle_transition_exceptions`）产出，任务侧只需正常抛异常：

```
[INFO]  ▶ 开始执行 | 触发=正常排期 | 排期=每周一 05:01 起整周 | 最长执行=10m00s
[INFO]  识别到场景: 丰饶之间           ← 场景切换才输出 INFO，持续同场景降为 DEBUG
[INFO]  已自动保存错误截图（原因: StepFailedError）
[ERROR] ✖ 步骤执行失败: StepFailedError: 元素 [确定] 未定义 | 位置=backend/core/legacy/Task/FengRaoZhiJian.py:42 | 错误截图=已保存 | 冷却重试=5m00s后
[INFO]  ■ 执行结束 | 结果=步骤失败 | 耗时=12.3s | 下次执行=2026-09-11 10:20:00
```

| 异常 | 结果 | 级别 | 收尾动作 |
| --- | --- | --- | --- |
| `TaskCompleted` | 完成 | INFO | 清理 + 重排期（任务未自行写入"下次执行时间"时；完成消息作为"详情"保留） |
| `TooEarlyToRun` | 未到执行时间 | INFO | 清理 + 重排期（详情含未到的窗口起点） |
| `StepFailedError` | 步骤失败 | ERROR | 错误截图 + 清理 + **冷却重试** |
| `Stop` | 被停止 | WARN | 仅清理（被抢占/卡死处理的任务按原"下次执行时间"继续） |
| `TimeOutDeadLineError` | 窗口超时 | ERROR | 错误截图 + 清理 + 重排期 |
| `TimeOutMaxDurationError` | 执行超时 | ERROR | 错误截图 + 清理 + 重排期 |
| 其它 `Exception` | 未捕获异常 | ERROR | 错误截图 + traceback + 清理 + **冷却重试** |

- **冷却重试**：`BaseTask.error_retry_delay`（默认 `5min`，任务类可覆盖）。步骤失败/未捕获异常过去
  既不清理也不重排期，"下次执行时间"仍是过期时刻 → 调度器立刻判为到期，按扫描间隔（默认 1s）
  无限重试并反复截图；现在改为冷却 `error_retry_delay` 后重试。
- **日志去重**：跳过窗口（开始日志里的 `触发=…（跳过窗口校验）`）每轮循环不再重复；
  场景日志仅在切换时输出 INFO；多窗口的 `[StartLine]`/`[DeadLine]` 提示每次执行只输出一次
  （`BaseTask._log_once`）。
- **错误截图**：`_auto_screenshot(reason)` 把原因（`SCREENSHOT_REASON_*` 常量）透传给截图回调，
  写入 `log/<用户名>/<日期>/screenshot/<任务名>/<时间>_<原因>.png`，并受"错误自动截图"开关控制。
- **出错位置**：错误日志的 `位置=` 来自场景处理函数的源码位置（`_record_transition_source`），
  取代了旧的 `sys.settrace` 方案（不再为整个执行线程开启 tracing）。
- **traceback**：仅"未捕获异常"附带（业务异常由任务主动抛出、消息明确，不需要）。

### 日志级别约定（Operationer 点击 / 搜索）

- `[Click] [元素名]`（`Operationer.click_and_wait`）为 **INFO**，但**同一任务连续点击
  同一元素只首条 INFO、其余降 DEBUG**（`_log_click`）——搜索类长循环（`while not
  search_and_click(...)`）过去会按次刷屏，元素切换或换任务时重新输出 INFO。
- `元素点击搜索内容：` / `元素检测搜索内容：` 及逐项清单（一次调用 1+N 条）为 **DEBUG**
  （原为 INFO）：仅作调试信息，文件日志（Xuan.log 为 DEBUG 级）仍保留完整明细，
  前端需打开"调试"开关查看。
- 点击/搜索的**结果**（成功的点击、`搜索超时`/`搜索次数已达N次` 等 WARNING）保持原级别不变。

### 超时监视器心跳失效的处理

- `BaseTask.transition()` 每轮上报 `watchdog.heartbeat(scene_name)`；该调用**不再静默吞异常**：
  监视器内部自行捕获（首次失败 ERROR + traceback），并把失败次数累计到任务结束由
  `detach_task()` 汇总 WARNING；BaseTask 侧的兜底提示用 `_log_once` 去重（只提示一次）。
- 心跳失效后监视器**临时关闭"场景停滞"判定**（`_scene_stuck_enabled=False`），
  游戏卡死 / 模拟器卡死（画面静止类）判定不受影响；`attach_task` 会把心跳健康状态重置。

### pending 跳转的未推进保护（场景跳转卡死的兜底）

`BaseTask.transition()` 中 `operationer.next_scene`（待跳转目标）优先于"当前识别场景的处理函数"，
且**只在"识别到的场景 == next_scene"时才被清除**。当目标在实际画面上永远不可达时——典型是
由任务"未注册场景"处理函数挂上的"回源"目标——任务会每轮执行"跳一次 → 回到原画面 → 再跳一次"，
自己的场景处理函数（例如"…-副本内"里启动连点的那一步）会被永久抢占。实机表现（更多玩法
2026-09-14）：进入【绝迹战场-副本内】后整局不连点，日志每 ~1s 循环
`识别到场景: 绝迹战场-副本内` / `绝迹战场-副本内->更多玩法` / `直接跳转成功`
（该跳转的注册函数只是 `time.sleep(1)`，而 `TransitionManager._execute_transition` 恒返回 True，
所以空操作也会记为"跳转成功"）。

- 判据：同一 `(识别场景, 目标)` 组合**连续尝试超过 `JUMP_STALL_LIMIT`（默认 3）次**；
  逐跳推进的正常寻路（场景名会变化 → 计数重置）不受影响。
- 超过上限的动作：`WARNING`（含场景 / 目标 / 次数）、错误截图（`JumpStalled`）、
  清空 `next_scene` 与计数，并**继续执行当前场景的处理函数**（连点由此恢复）；
  同时重置"长时间未识别到注册场景"计时（场景已注册时该计时会立刻被清空）。
- 「15s 未识别到注册场景 → 强制回源」分支同样走这道保护：回源连续跳不动时放弃并交回
  "未注册场景"处理函数；顺带修掉旧实现在"无路径"时把未注册画面名直接拿去取
  `transition_func[...]` 导致的 `KeyError`（未捕获异常 → 冷却重试）。
- 触发源收敛：任务侧不要在"对局 / 流程进行中"回源——`GengDuoWanFa` 的
  `@TransitionOn("未注册场景")` 现在只在 `bool_click=False`（尚未进入匹配 / 对局）时挂回源目标。
- 验证：`test_scene/verify_transition_stall_guard.py`（8 项：放弃后恢复连点、到达即清空、
  多跳不被打断、无路径保持原行为、强制回源纳入保护、回源无路径不再 KeyError、
  更多玩法对局中不回源 / 未进入对局才回源）。

### 卡死告警的自救下沉任务线程（2026-09-16）

现场（叛忍来袭 2026-09-16 21:10~21:15）：调度器收到 `[SCENE_STUCK]` 后**先** `stop_task`
（置 `operationer.stop_event`）**再**调用 `_handle_scene_stuck` 点 X 脱困，而
`Operationer._search_loop` 首轮就 `if self._should_stop(): raise Stop` —— 救援 100% 失败，
每次告警都留下一条 ERROR traceback；任务被停止后"下次执行时间"仍是过去时刻，
只要任务仍处于启用状态就会被调度器按扫描间隔立刻重跑。

现在的协议是「**监视器只发信号，任务线程执行自救**」：

| 环节 | 行为 |
| --- | --- |
| 监视器 `_raise` | 挂"恢复请求"（`consume_recovery_request` 一次性取走）后再通知调度器 |
| 任务 `_execute` 循环 | 每轮开头 `_handle_recovery_request()`：取请求 → `recover_from_stuck(scene)` |
| 任务自救 | **成功** → `notify_recovery_done` 并继续执行（顺带清空跳转未推进计数与未注册计时）；**失败/异常** → 先 `notify_recovery_done` 再抛 `Stop` |
| 调度器 `_process_freeze_event` | 先等任务应答（`task_recovery_grace()`，配置 `超时检测-任务自恢复宽限秒`，默认 60s）；**未应答**才 `stop_task(reason=...)` + 兜底脱困 |
| 兜底脱困 `_handle_scene_stuck` | 包在 `Operationer.ignoring_stop()` 内执行（退出时原样恢复停止标志），`Stop` 只记 INFO |

- 默认自救策略 `BaseTask.recover_from_stuck`：**按图回源**（`bfs_shortest_path` 有路 →
  挂 `next_scene=source_scene` 走 `TransitionManager.transition`）→ 回不了源则
  **通用退出点击**（X-普通 / X-广告-1 / X-广告-2 → 返回）。任务可覆盖该方法定制脱困方式。
- 停止原因（`Exceptions.STOP_REASON_*`）：`TaskExecutor.stop_task(task, reason)` →
  `BaseTask.stop(reason)`；**卡死类**（`STUCK` / `FROZEN`）在 `Stop` 分支走
  `on_stuck(current_time)`（默认 = `error_retry_delay` 冷却重试，与步骤失败一致），
  普通停止（抢占 / 手动）保持"按原下次执行时间继续"不变。
- 旧式对象兼容：只接受无参 `stop()` 的替身 / 第三方实现由 `_request_stop` 按签名判定后无参调用。
- 验证：`test_scene/verify_task_recovery.py`（原因透传、`ignoring_stop` 恢复语义、
  兜底脱困在停止标志下仍执行、监视器请求/等待/清理契约、任务自救四种状态、
  默认自救策略、卡死停止重排期、真实 `_execute` 循环端到端）。

### 未注册场景的两类分流与循环退避（2026-09-16）

「未注册场景」过去把两类完全不同的画面混在一起：

1. **图内已知、但本任务没写处理函数**的公共中转页（点 X 之后落到的「组织」「主场景」等）
   —— 应当**立刻按图回源**；
2. **真不认识的画面**（加载 / 广告 / 识别误判）—— 需要观望窗口。

现在 `BaseTask.transition()` 的 else 分支先调 `_try_graph_known_return(scene_name)`：
场景名存在于 `operationer.scene_graph.scenes` 时（默认还要连续 `graph_known_scene_confirm_frames`
帧确认，防单帧误判）挂 `next_scene=source_scene` 并走 `bfs_shortest_path` 立刻回源，
同样受「跳转未推进保护」约束；只有真未知画面才走 `UNREGISTER_SCENE_MAX_TIME`（15s）。

| 参数（`BaseTask` 类属性） | 默认 | 说明 |
| --- | --- | --- |
| `graph_known_scene_immediate_return` | `True` | 置 False 回到旧语义（等满 15s 再回源） |
| `graph_known_scene_confirm_frames` | `2` | 连续确认帧数（1 = 首帧即回源） |
| `unknown_scene_retreat_seconds` | `1.0` | 未注册分支调用处理函数前的退避（0 = 旧行为） |

- 现场收益（叛忍来袭 2026-09-16）：每轮从「15s 空转 + 3 跳回源 ≈ 26s」降到「确认 2 帧 + 按图一跳」；
- 空转抑制：未注册分支过去每轮立刻返回（日志一秒 20+ 轮），现在按 `unknown_scene_retreat_seconds` 退避；
- 不抢目标：任务已挂其它 `next_scene` 时不介入；旧式替身（无 `scene_graph`）自动退化为旧行为。
- 验证：`test_scene/verify_known_scene_return.py`（确认帧、真未知画面保持旧语义、开关回退、
  无场景图安全、不抢目标、无路交回处理函数、退避次数与开关、回源日志去重）。

### 识别缺边的收敛：待补边清单（2026-09-16）

识别按转移图裁剪候选集，未命中时全量兜底并把"实际发生的跳转"记为学习边——过去这条信息
只活在内存里，日志只提示"建议在资源管理器中补上该边"，于是同一处缺边反复付出兜底代价，
且**回源路径变长**（现场：缺少 `组织 -> 主场景-组织` 直连边，回源要走 3 跳 ≈13s）。

- `SceneIndex` 新增「待补边」清单：学到新边时登记（有序去重），`pending_edges()` 读取、
  `clear_pending_edges(pairs=None)` 清理；索引重建时自动剔除"已被人工落库"与
  "场景改名/删除后失效"的条目（清单不会无限增长）。
- 新增 `peek_scene_index(graph)`：只读已构建的索引，**不触发构建**（读清单是轻量操作）。
- API：`GET /api/resource/scene-edges/pending` 查看、`POST /api/resource/scene-edges/pending/apply`
  落库（可传 `edges` 子集），成功后自动失效候选集索引并返回 `applied / failed / remaining`。
  **不自动写库**：学习边可能来自误判，必须人工确认。
- 验证：`test_scene/verify_pending_scene_edges.py`（清单去重/维护/重建收敛、
  `peek` 不构建、API 全部应用 / 子集应用 / 400 / 409 / 空清单 no-op）。

### 显式等待与「无进展」卡死判定（2026-09-16）

现场：叛忍来袭在「叛忍来袭-即将开始」合法等待活动开启，停在同场景超过 180 秒被判
`[SCENE_STUCK]` → 停任务。当时的临时办法是任务级阈值（叛忍 350s / 更多玩法 600s）——
粒度粗（整个任务一起放宽）、靠人工调参、真实卡死也被一起延后。

现在判据是**无进展**而不是"场景名未变"：

| 情形 | 判定阈值 |
| --- | --- |
| 普通状态（无等待声明、连点未运行） | 任务类 `scene_stuck_seconds` > 全局「超时检测-场景停滞秒数」 > 180s |
| 任务声明等待（`declare_waiting` / `wait_for`） | 「超时检测-等待超时秒」（默认 1800s） |
| **连点进行中**（`Clicker.running`） | 同上 —— 连点＝任务在持续操作、画面在变，是"有进展"的直接证据 |

- 任务侧 API：
  - `declare_waiting(desc)` / `end_wait()`：显式声明"我在等"；**作用域限于当前场景**，
    场景切换或 `end_wait()` 后自动失效（避免新场景被一直当成等待中而漏判真卡死）。
    场景轮询型等待（处理函数每轮都会被重新调用，如"叛忍来袭-即将开始"）用它即可；
  - `wait_for(desc, condition, timeout=None, interval=1.0)`：自带循环的等待
    （每轮声明等待 + 检查条件；超时返回 False；收到停止请求抛 `Stop`）。
- 监视器：`heartbeat(scene, waiting=..., desc=...)`，等待信息进 `get_status()`；
  场景切换 / `end_wait` / 告警处理完毕 / attach / detach / stop 都会清除等待声明；
  旧式监视器（`heartbeat` 只接受场景名）自动退回旧调用。
- 真实卡死不会被"等待"掩盖：等待期间的**画面静止类判定照旧**（静止 60s → 探针 →
  GAME_FROZEN；截图连续失败 → EMULATOR_FROZEN），等待超过「等待超时」也照样告警。
- 已撤销任务级补丁：`GengDuoWanFa.scene_stuck_seconds = 600` 与
  `PanRenLaiXi.scene_stuck_seconds = 350` 均删除（更多玩法靠"连点进行中"＋
  匹配中/匹配成功声明等待；叛忍来袭靠"即将开始"声明等待）。`scene_stuck_seconds`
  属性本身保留，供确有需要的任务整体放宽。
- **叛忍来袭「自动参战」也是合法长等待（2026-11-25）**：开启自动参战后由游戏侧自动匹配叛忍，
  停在「叛忍来袭-内部」数分钟属正常（实测 180s 被判 `[SCENE_STUCK]` → 任务自救点 X 退出，
  把刚开启的自动参战打断）。`PanRenLaiXi` 的「叛忍来袭-内部」处理函数在 `self.auto` 分支调
  `declare_waiting("自动参战叛忍")`（并用 `_log_once` 留一条 INFO 说明），手动挑战分支**不声明**
  ——真卡死仍按普通停滞阈值发现。声明随场景切换失效，进入战斗/结算后恢复普通判定；
  画面静止类判定与任务最长时长全程不受影响。回归：
  `test_scene/verify_wait_and_progress.py` 的 `RealTaskWaitingTest`（自动参战声明等待 /
  手动挑战不声明）。

- 验证：`test_scene/verify_wait_and_progress.py`（等待阈值/可配性/非法值回退、
  非等待仍 180s、等待期间静止仍判 GAME_FROZEN、等待声明六种清除时机、
  连点进展信号、`wait_for` 四态、真实任务类声明）；
  阈值规则回归 `test_scene/verify_task_scene_stuck_param.py`。

### 场景识别去抖：已移除（2026-09-16 引入，2026-09-17 移除）

曾经的做法：`transition()` 取到识别结果后先过一道 `_confirm_scene()`（`scene_confirm_frames=2`），
单帧不足以切换流程就**沿用上一次已确认的场景**。**该机制已于 v0.17.59 整体移除**，路由回到
**本帧识别结果**（"看到什么画面就走哪个流程"，等价 v0.17.55 语义）。

- **移除原因（2026-09-17 实机）**：去抖让"路由场景"与 `operationer.current_scene`（本帧识别）
  不一致，而处理函数里的 `click_and_wait` / `detect_element` 只按 `current_scene` 解析元素
  → 拿 A 场景的路由去 B 场景找元素 → `StepFailedError: 元素 [X] 未定义`（消耗体力
  00:15:38 / 00:21:48、情报站 00:00:09 / 00:15:11 / 00:21:19，共 5 次同型崩溃）。
  慢循环任务（每轮数秒才识别一帧）下画面在帧间真实变化（装备 → 装备-材料详情 …），
  去抖票数被反复清零，陈旧确认场景被一直沿用（实测跨 4 个真实场景、约 14 秒仍按旧场景跑流程）。
- **移除的代价（原先要抑制的问题会回来，需知悉）**：
  - 场景名抖动（「组织」↔「主场景-组织」、「叛忍来袭-即将开始」↔「-进行中」）时，任务会在
    两条流程之间来回跳；
  - `declare_waiting` 的等待保护与监视器的"停滞计时"都以**场景名变化**为界
    （`Watchdog.heartbeat()`：`scene_name != _last_scene` → 结束等待 + `_scene_since = now`），
    抖动一帧就可能让等待声明失效、把停滞计时清零（合法长等待有被判 `SCENE_STUCK` 的风险）；
  - 「图内已知→立刻回源」要求连续 `graph_known_scene_confirm_frames` 帧命中，也易被抖动打断。
  - 若后续复现这类问题，**优先从识别侧收敛抖动**（标志元素 / ROI / 阈值 / 底图），
    而不是在路由层做多帧确认（那会让路由与元素解析脱节）。
- 注意：`graph_known_scene_confirm_frames`（图内已知回源的连续确认帧数，见上文）**与本次移除无关**，保留。
- 验证：`test_scene/verify_scene_confirm.py` 已随机制一并删除；图内已知回源由
  `test_scene/verify_known_scene_return.py` 覆盖。



### 处理函数返回值约定：字符串 = 声明落点（2026-09-16）

```python
@TransitionOn("叛忍来袭-未开始")
def _(self):
    ...
    return "主场景-组织"      # ← 声明落点：本步结束后应当到达该场景
```

| 处理函数返回 | 框架行为 |
| --- | --- |
| `True` | **任务完成**（另一种完成方式是抛 `TaskCompleted`） |
| `"场景名"` | **声明落点**：写入 `operationer.next_scene`，本轮**不算完成** |
| `False` / `None` | 继续循环（旧行为，逐字不变） |
| 其它真值（如 `1`） | 不视为完成 + WARNING 提示改用 `return True`（不再静默完成） |

- 声明之后**由既有机制接管**（无需新框架）：
  - **到达**（下一轮识别到该场景）→ 自动清除声明并执行该场景的处理函数；
  - **未到达但图上有路** → 按转移图寻路纠偏（逐跳执行，受 `JUMP_STALL_LIMIT` 保护）；
  - **连续跳不动** → 放弃目标 + `JumpStalled` 错误截图 + 交回当前画面的处理函数；
  - **当前画面无路可达** → 保留声明给后续帧（画面变化后仍可能跳过去）。
- 等价写法：`self.declare_next_scene("X", desc="点X后回到组织")`（`desc` 进日志）。
- 安全校验（避免"声明送死"）：非字符串 / 空白 → WARNING 并忽略；场景名不在
  `scene_graph.scenes` → WARNING 并忽略（否则跳转校验抛 `ValueError` → 未捕获异常 →
  冷却重试）；老式替身（无 `scene_graph`）跳过校验。日志按场景去重，不刷屏。
- 建议：**任何"点了会跳场景"的处理函数都声明落点**——"点完不知道跑到哪"由框架纠偏，
  不再依赖 `UNREGISTER_SCENE_MAX_TIME` 的 15s 观望兜底。
- 兼容性：现有任务零改动；`XiaoHaoTiLi.__set_next_scene()` 这类"设 `next_scene` 再
  `return False`"的既有写法继续有效（`del/` 下的 V1 代码不参与）。
- 验证：`test_scene/verify_declare_next_scene.py`（24 项：返回值归一化六态、
  声明校验与去重、两个调用点、声明后四种走向、端到端"字符串不完成 / True 才完成"、
  既有先例回归、源码防回退）。


---

## 10. 桌面通知（预设跑完 / 账号配置告一段落）

仅 Windows 生效；开关为 `setting.ini [助手设置] 任务通知`（默认开启，全局设置页可见）。

| 模式 | 触发时机 | 通知内容 |
| --- | --- | --- |
| 临时预设 | 待执行列表耗尽、调度器即将自动停止 | `预设执行完毕`：共 N 个任务，调度器已自动停止 |
| 账号配置（持久） | **执行队列与就绪队列均为空**，且最早的已启用等待任务排期 **> 1 小时**（或已无待执行任务） | `任务告一段落`：下一个任务「X」将于 MM-DD HH:MM 执行（约 N.N 小时后） |

- 实现：`backend/services/notify_service.py` —— 由后端调用 Windows PowerShell 5.1 的
  WinRT `ToastNotificationManager` 弹原生 Toast（**零新增依赖**）；脚本用
  `-EncodedCommand`（UTF-16LE + Base64）整体传参，规避中文/引号被命令行解析破坏。
  非 Windows、开关关闭或 PowerShell 调用失败时**只记录日志**（`notify()` 返回 False），
  绝不影响调度循环。
- 阈值与去抖：`IDLE_NOTIFY_THRESHOLD = timedelta(hours=1)`（模块级常量）；
  同一段空闲只通知一次（`SchedulerService._idle_notified`），一旦有任务进入执行/就绪队列即重新武装；
  另外**本次启动后尚未执行过任何任务时不会通知**（避免刚启动就弹窗）。
- 相关验证：`test_scene/verify_task_notify.py`。

---

## 11. 每日截图上限与超限提醒（2026-09-17）

**背景**：日志面板右上角的「截图」开关（配置键 `保存截图`）开启后，`Operationer._after_action`
每完成一个动作就保存一张 PNG（"一次点击一张图"，可达每小时数百张）。用户忘关时既占磁盘、
也产生大量无意义读写。本机制给"每个配置当天的日志文件夹"设上限，并在超限时提醒用户关掉开关。

### 11.1 上限与计数范围

| 项 | 约定 |
| --- | --- |
| 配置项 | `setting.ini [助手设置] 每日截图上限`，**默认 100，最小 100**（低于 100 自动按 100 生效） |
| 生效方式 | 每次保存截图时**实时读取**（改设置立即生效，无需重启调度器）；读取失败/非法值回退 100 并只告警一次 |
| 计数范围 | `log/<用户名>/<日期>/screenshot/<任务名>/*.png`（**仅自动截图**） |
| 不参与 | `screenshot/用户截图/*.png`（顶栏「截图」按钮保存的用户手动截图）**不计数、不删除** |
| 超额动作 | 保留**最新** X 张、删除**最早**的（按文件 mtime，同值回退文件名） |

### 11.2 尽量少读写（R6）

| 措施 | 说明 |
| --- | --- |
| 内存索引（M1） | 进入新日期/首次保存时**只扫一次**目录建索引（`backend/services/screenshot_quota.py`），之后只做内存增删 |
| 批量删除（M2） | 写入成功后一次删完所有超出项，完成后只输出**一条**汇总 INFO（不逐文件刷日志） |
| 单次提醒（M4） | 超限提醒每次运行只广播一次 + 只写一条 WARNING，避免"每张截图一条日志/一次弹窗"反向放大开销 |
| 完全相同画面跳过（M5） | 同一任务内与上一张**逐像素完全一致**的画面跳过写盘（只记 DEBUG 与跳过计数）。错误/超时/卡死截图**永不跳过**，异常现场必然落盘 |
| 容错 | 任何删除/stat/指纹异常都只记 warning，不影响截图主流程（该截的图一张不少） |

### 11.3 超限提醒（不可自动消失的弹窗）

- 触发：**本次运行**成功保存数 **> 每日上限**（每个配置、每次运行各自一次；`start()` 时计数归零）。
- 链路：`ScreenshotGuard.maybe_alert` → `SchedulerService` 回调 `on_screenshot_limit`
  （`backend/api/scheduler.py` 注入，`services` 不反向依赖 `api.ws`）→ WS 双写
  （legacy 未知 type 被旧前端忽略 / v1 事件 `screenshot.limit`）。
- 前端：`composables/useScreenshotLimitAlerts.ts` 订阅入队 → `components/ScreenshotLimitDialog.vue`
  展示。弹窗 `:mask-closable="false"` `:closable="false"` `:close-on-esc="false"`、**无倒计时**，
  只能由用户点按钮关闭；按钮为「我知道了」与「一键关闭该配置的截图开关」
  （后者走 `PUT /api/configs/{id}/setting {key:'保存截图', value:0}`；`SchedulerService` 与
  `ConfigService` 共用同一个 `Config` 实例，因此**立即**对运行中的调度器生效）。
- 相关验证：`test_scene/verify_screenshot_quota.py`（配额/索引/容错/跳过/计数/提醒/前端接线）。


