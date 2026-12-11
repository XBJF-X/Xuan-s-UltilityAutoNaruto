# -*- coding: utf-8 -*-
"""验证日志降噪与超时监视器心跳健壮性。

背景（两项遗留问题）：
1. `Operationer` 的点击/搜索日志按"次"输出且为 INFO——一次 `search_and_click` 会先
   dump 整份搜索清单（1+N 条），`_search_loop` 每轮又对列表每项调一次 `click_and_wait`
   （每项每轮再一条 `[Click]`）；长循环（如 `while not search_and_click(...)`）会把日志
   刷满（单配置单日 Xuan.log 可达 2MB+）。此外 `LD.py` 把同一句配置提示连续打印 5 次。
2. `BaseTask.transition()` 里 `watchdog.heartbeat()` 的异常被 `except: pass` 静默吞掉，
   而心跳是"场景停滞"判定的唯一时间基准——静默失败会导致误判卡死（进而停任务/重启
   游戏/重启模拟器），且日志里没有任何线索。

本脚本覆盖（全部离线，不依赖设备/模拟器）：
A. 日志降噪
 1. `_log_click`：同一任务连续点击同一元素只首条 INFO，其余 DEBUG；换元素/换任务重新 INFO；
 2. `search_and_click` / `search_and_detect` 的搜索清单降为 DEBUG（INFO 不再出现）；
 3. `LD.py` 的配置提示不再 5 连发（源码级断言，防回退）。
B. 心跳语义（v0.18）
 4. `heartbeat` 只驱动"无法识别"计时：未知场景开始计时、已知场景清零；
 5. `attach_task` 重置计时（换任务/重跑不继承上一次的未知累计）；
 6. 冻结期间连续两帧已知场景才解冻（单帧防抖）；
 7. `BaseTask.transition()` 的心跳兜底只提示一次，且不影响任务流程（不静默）。
"""
from _factories import bare_new
import logging
import os
import sys
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

logging.basicConfig(level=logging.CRITICAL)
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _PROJECT_ROOT)

from backend.core.legacy.Operationer import Operationer  # noqa: E402
from backend.core.legacy.Task.BaseTask import BaseTask  # noqa: E402
from backend.services.watchdog_service import TimeoutWatchdog  # noqa: E402

TZ = ZoneInfo("Asia/Shanghai")
LOG = "verify.lognoise"


class _FakeConfig:
    """最小 Config 替身：仅提供 get_config（监视器只读配置项）。"""

    def __init__(self, **overrides):
        self.values = overrides

    def get_config(self, key, default=None):
        return self.values.get(key, default)


class _FakeTask:
    """供监视器 attach/detach 使用的最小任务替身。"""

    def __init__(self, name="编号任务"):
        self.task_name = name

    def attach_watchdog(self, watchdog):
        self.watchdog = watchdog

    def detach_watchdog(self):
        self.watchdog = None


def _make_operationer():
    op = bare_new(Operationer)
    op.logger = logging.getLogger(LOG)
    op.task_name = "编号任务"
    return op


class OperationerLogNoiseTest(unittest.TestCase):
    """A. 点击/搜索日志降噪"""

    def test_log_click_dedups_consecutive_click(self):
        op = _make_operationer()
        with self.assertLogs(LOG, level=logging.DEBUG) as cm:
            for _ in range(3):
                op._log_click("确定")
            op._log_click("取消")
            op._log_click("取消")
        info = [r.getMessage() for r in cm.records if r.levelno == logging.INFO]
        debug = [r.getMessage() for r in cm.records if r.levelno == logging.DEBUG]
        self.assertEqual(info, ["[Click] [确定]", "[Click] [取消]"],
                         "连续点击同一元素只首条 INFO，换元素再 INFO")
        self.assertEqual(len(debug), 3, "重复点击降为 DEBUG，文件日志仍留完整明细")

    def test_log_click_resets_on_task_change(self):
        op = _make_operationer()
        with self.assertLogs(LOG, level=logging.INFO) as cm:
            op._log_click("确定")
            op.task_name = "另一个任务"
            op._log_click("确定")
        self.assertEqual(len(cm.records), 2, "换任务后同一元素应重新输出 INFO")

    def test_search_dump_is_debug(self):
        op = _make_operationer()
        op._search_loop = lambda *a, **k: 0     # 只验证清单输出，不跑真实搜索
        with self.assertLogs(LOG, level=logging.DEBUG) as cm:
            op.search_and_click(["元素A", "元素B"], [])
            op.search_and_detect(["元素C"], [])
        self.assertEqual([r.getMessage() for r in cm.records
                          if r.levelno == logging.INFO], [],
                         "搜索清单不再以 INFO 输出")
        messages = [r.getMessage() for r in cm.records]
        self.assertIn("元素点击搜索内容：", messages)
        self.assertIn("元素检测搜索内容：", messages)
        self.assertEqual(len(messages), 5, "标题 2 条 + 清单项 3 条，全部 DEBUG")

    def test_ld_hint_not_repeated(self):
        """LD.py 的两处配置提示原为 5 连发，现应各只 1 条（源码级防回退）"""
        source = (Path(_PROJECT_ROOT)
                  / "backend/core/legacy/Screen/LD.py").read_text(encoding="utf-8")
        self.assertEqual(source.count("请仔细检查LD安装路径配置"), 1)
        self.assertEqual(source.count("请仔细检查雷电实例索引配置"), 1)


class WatchdogHeartbeatTest(unittest.TestCase):
    """B. 心跳语义（v0.18：只驱动"无法识别"计时，不再有场景停滞/等待声明）"""

    def setUp(self):
        self.watchdog = TimeoutWatchdog(
            config=_FakeConfig(**{"超时检测-启用": True}),
            device=None,
            operationer=None,
            logger=logging.getLogger(LOG),
        )
        self.task = _FakeTask()

    def test_unknown_scene_starts_timer_and_known_clears(self):
        self.watchdog.attach_task(self.task)
        self.watchdog.heartbeat("未知场景")
        self.assertIsNotNone(self.watchdog._unknown_since)
        self.watchdog.heartbeat("主场景")
        self.assertIsNone(self.watchdog._unknown_since)

    def test_attach_resets_unknown_timer(self):
        self.watchdog.attach_task(self.task)
        self.watchdog.heartbeat("未知场景")
        self.watchdog.attach_task(self.task)
        self.assertIsNone(self.watchdog._unknown_since,
                          "换任务/重跑必须重新计时")

    def test_heartbeat_without_task_is_noop(self):
        self.watchdog.heartbeat("未知场景")
        self.assertIsNone(self.watchdog._unknown_since)

    def test_suspend_resumes_after_two_known_heartbeats(self):
        self.watchdog.attach_task(self.task)
        self.watchdog.suspend("game-restart")
        self.watchdog.heartbeat("主场景")
        self.assertTrue(self.watchdog.is_suspended(), "单帧不足以防抖")
        self.watchdog.heartbeat("主场景")
        self.assertFalse(self.watchdog.is_suspended())


class _FailingWatchdog:
    """心跳固定失败，用于验证 BaseTask 侧的兜底提示"""

    def __init__(self):
        self.calls = 0

    def heartbeat(self, scene_name=None):
        self.calls += 1
        raise RuntimeError("心跳故障")


class _Scene:
    def __init__(self, name):
        self.name = name


class _FakeRecognizer:
    def scene(self, screenshot, bool_debug=False, hint=None, allow_full_scan=True):
        return _Scene("主场景")


class _TransitionOperationer:
    def __init__(self):
        self.next_scene = None
        self.current_scene = None
        self.recognizer = _FakeRecognizer()

    def screen_cap(self):
        return object()


def _transition_handler(task):
    return False


class _TransitionTask(BaseTask):
    """只跑 transition() 的任务壳（验证心跳兜底）"""

    source_scene = "主场景"

    def __init__(self):
        self.task_name = "编号任务"
        self.logger = logging.getLogger(LOG)
        self.watchdog = _FailingWatchdog()
        self.operationer = _TransitionOperationer()
        self.transition_func = {"主场景": _transition_handler}
        self.last_unregistered_scene_time = None
        self.transition_return = ""


class TransitionHeartbeatFallbackTest(unittest.TestCase):
    """B8. transition() 的心跳兜底不再静默，且只提示一次"""

    def test_fallback_warns_once_and_keeps_task_running(self):
        task = _TransitionTask()
        with self.assertLogs(LOG, level=logging.DEBUG) as cm:
            task.transition()
            task.transition()
        warnings = [r for r in cm.records if r.levelno == logging.WARNING
                    and "心跳上报失败" in r.getMessage()]
        self.assertEqual(len(warnings), 1, "心跳每轮调用，兜底提示必须去重")
        self.assertEqual(task.watchdog.calls, 2, "兜底不影响任务流程（仍每轮上报）")


if __name__ == "__main__":
    unittest.main(verbosity=2)
