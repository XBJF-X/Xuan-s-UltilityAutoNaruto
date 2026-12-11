# -*- coding: utf-8 -*-
"""v0.18 冷启动原语 `expect_restart` 与"删除任务自救/等待声明"的回归。

覆盖：
1. `BaseTask.expect_restart`：进入 suspend、退出 resume；块内抛异常也保证 resume；
2. 无监视器 / 旧式监视器（无 suspend/resume）→ 静默跳过、不抛异常；
3. `wait_recognizable` 透传超时并返回结果；
4. 源码防回退：`BaseTask` 不再含 `scene_stuck_seconds` / `recover_from_stuck` /
   `declare_waiting` / `_handle_recovery_request`，`_execute` 循环不再消费恢复请求；
5. 任务类：更多玩法/叛忍来袭不再调用 `declare_waiting`；
6. `default_transitions` 的"版本更新1/2"用 `expect_restart` 包住重启点击；
7. 监视器源码不再有 `SCENE_STUCK` / `declare_waiting` / `consume_recovery_request`。
"""
from _factories import bare_new
import logging
import sys
import unittest
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from backend.core.legacy.Task.BaseTask import BaseTask  # noqa: E402

BASE_TASK = _PROJECT_ROOT / "backend/core/legacy/Task/BaseTask.py"
WATCHDOG = _PROJECT_ROOT / "backend/services/watchdog_service.py"
TRANSITIONS = _PROJECT_ROOT / "backend/core/legacy/Task/default_transitions.py"
GEN_DUO = _PROJECT_ROOT / "backend/core/legacy/Task/GengDuoWanFa.py"
PAN_REN = _PROJECT_ROOT / "backend/core/legacy/Task/PanRenLaiXi.py"


class _FakeWatchdog:
    def __init__(self):
        self.calls = []

    def suspend(self, reason="", max_seconds=None):
        self.calls.append(("suspend", reason))

    def resume(self, reason=""):
        self.calls.append(("resume", reason))

    def wait_recognizable(self, timeout=180.0):
        self.calls.append(("wait", timeout))
        return True


def _task(watchdog=None):
    task = bare_new(BaseTask)
    task.watchdog = watchdog
    task.logger = logging.getLogger("verify.restart")
    return task


class ExpectRestartTest(unittest.TestCase):
    def test_suspend_and_hold_until_playable(self):
        """默认 hold：退出上下文不立即 resume，等看门狗看到可操作场景/超时。"""
        watchdog = _FakeWatchdog()
        task = _task(watchdog)
        with task.expect_restart("版本更新"):
            self.assertEqual(watchdog.calls, [("suspend", "版本更新")])
        self.assertEqual(watchdog.calls, [("suspend", "版本更新")],
                         "版本更新重启后必须保持冻结，不能点击返回就解冻")

    def test_legacy_exit_resume_opt_in(self):
        watchdog = _FakeWatchdog()
        task = _task(watchdog)
        with task.expect_restart("重启", hold_until_recognized=False):
            pass
        self.assertEqual(watchdog.calls,
                         [("suspend", "重启"), ("resume", "重启")])

    def test_resume_even_if_block_raises_legacy_mode(self):
        watchdog = _FakeWatchdog()
        task = _task(watchdog)
        with self.assertRaises(RuntimeError):
            with task.expect_restart("重启", hold_until_recognized=False):
                raise RuntimeError("boom")
        self.assertEqual(watchdog.calls[-1], ("resume", "重启"))

    def test_no_watchdog_is_noop(self):
        task = _task(None)
        with task.expect_restart("重启"):
            task.suspend_watchdog()
            task.resume_watchdog()
        self.assertFalse(task.wait_recognizable(1))

    def test_old_watchdog_without_methods_is_noop(self):
        class _Legacy:
            pass

        task = _task(_Legacy())
        with task.expect_restart("重启"):
            task.suspend_watchdog()
            task.resume_watchdog()

    def test_wait_recognizable_delegates(self):
        watchdog = _FakeWatchdog()
        task = _task(watchdog)
        self.assertTrue(task.wait_recognizable(30))
        self.assertEqual(watchdog.calls[-1], ("wait", 30))


class SourceGuardTest(unittest.TestCase):
    def test_base_task_no_self_recovery_or_waiting(self):
        src = BASE_TASK.read_text(encoding="utf-8")
        for removed in ("scene_stuck_seconds", "recover_from_stuck",
                        "declare_waiting", "_handle_recovery_request",
                        "_waiting_state", "_watchdog_accepts_waiting"):
            self.assertNotIn(removed, src, f"v0.18 已删除：{removed}")

    def test_execute_loop_has_no_recovery_consumption(self):
        src = BASE_TASK.read_text(encoding="utf-8")
        execute_src = src.split("def _execute", 1)[1].split("def transition", 1)[0]
        self.assertNotIn("_handle_recovery_request", execute_src)
        self.assertIn("self._should_stop()", execute_src)

    def test_task_classes_no_waiting(self):
        for path in (GEN_DUO, PAN_REN):
            src = path.read_text(encoding="utf-8")
            self.assertNotIn("declare_waiting", src, f"{path.name} 仍调用 declare_waiting")

    def test_version_update_uses_expect_restart(self):
        src = TRANSITIONS.read_text(encoding="utf-8")
        update_src = src.split('@TransitionOn("版本更新1")', 1)[1].split(
            '@TransitionOn("是否隐藏气泡")', 1)[0]
        self.assertIn('expect_restart("版本更新")', update_src)
        self.assertEqual(update_src.count("expect_restart"), 2)

    def test_watchdog_no_scene_stuck(self):
        src = WATCHDOG.read_text(encoding="utf-8")
        for removed in ("SCENE_STUCK", "declare_waiting", "consume_recovery_request",
                        "wait_recovery_done", "task_recovery_grace",
                        "scene_stuck_seconds"):
            self.assertNotIn(removed, src, f"监视器仍保留旧概念：{removed}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
