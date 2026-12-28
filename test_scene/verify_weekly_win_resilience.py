# -*- coding: utf-8 -*-
"""每周胜场：超时战斗收尾 + OCR 胜场无增长保护回归（2026-12-28）。"""
from __future__ import annotations

import datetime
import logging
import sys
import unittest
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _factories import bare_new  # noqa: E402
from backend.core.legacy.Exceptions import StepFailedError  # noqa: E402
from backend.core.legacy.Task.MeiRiShengChang import MeiRiShengChang  # noqa: E402
from backend.core.legacy.Task.MeiZhouShengChang import MeiZhouShengChang  # noqa: E402

HANDLER_LOBBY = MeiZhouShengChang.transition_func["忍术对战"]
MEIRI_MATCH_END = MeiRiShengChang.transition_func["决斗场-结算"]


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


class _FakeClicker:
    def __init__(self):
        self.stops = 0
        self.starts = 0

    def stop(self):
        self.stops += 1

    def start(self):
        self.starts += 1


class _FakeOperationer:
    def __init__(self):
        self.clicker = _FakeClicker()
        self.clicks = []
        self.current_scene = type("Scene", (), {"name": "决斗场-战斗中"})()

    def click_and_wait(self, element, *args, **kwargs):
        self.clicks.append(element)
        return True


class WeeklyBattleDrainTest(unittest.TestCase):
    def _task(self):
        logger = logging.getLogger(f"verify.weekly_resilience.{id(self)}")
        logger.setLevel(logging.DEBUG)
        logger.propagate = False
        cap = _Capture()
        logger.addHandler(cap)
        self.addCleanup(logger.removeHandler, cap)
        task = bare_new(
            MeiZhouShengChang,
            logger=logger,
            operationer=_FakeOperationer(),
            task_max_duration=datetime.timedelta(hours=2),
            _battle_drain_started_at=None,
            _battle_in_progress=True,
            _open_war_clicks=0,
            bool_click=False,
            checked=True,
            finished=False,
            last_run_time=datetime.datetime.now() - datetime.timedelta(hours=2, minutes=1),
        )
        return task, cap

    def test_timeout_waits_for_whole_match_then_ends(self):
        task, cap = self._task()
        now = datetime.datetime.now()
        self.assertFalse(task._check_timeout(now),
                         "战斗未结束时不得直接按超时退出")
        self.assertIsNotNone(task._battle_drain_started_at)
        self.assertTrue(any("继续连点收尾当前对局" in m for m in cap.messages))

        # 同场战斗继续、下一回合继续：都不应在宽限内被超时打断。
        self.assertFalse(task._check_timeout(now + datetime.timedelta(seconds=30)))
        self.assertFalse(task._check_timeout(now + datetime.timedelta(minutes=4)))

        # 整场结算（对局生命周期结束）后：立即返回超时，不再开新局。
        task._battle_in_progress = False
        self.assertTrue(task._check_timeout(now + datetime.timedelta(seconds=80)))

    def test_timeout_grace_has_upper_bound(self):
        task, cap = self._task()
        now = datetime.datetime.now()
        self.assertFalse(task._check_timeout(now))
        due = now + MeiZhouShengChang.BATTLE_DRAIN_GRACE
        self.assertTrue(task._check_timeout(due))
        self.assertTrue(any("超过宽限" in m for m in cap.messages))

    def test_drain_in_lobby_does_not_start_new_match(self):
        task, _cap = self._task()
        task._battle_drain_started_at = datetime.datetime.now()
        self.assertIs(HANDLER_LOBBY(task), False)
        self.assertEqual(task.operationer.clicks, [],
                         "收尾阶段不得再点决斗任务/开战")
        self.assertFalse(task._battle_in_progress)
        self.assertTrue(task._check_timeout(datetime.datetime.now()),
                        "回到大厅后下一循环应立即超时收尾")

    def test_open_war_marks_battle_and_match_end_invokes_guard_hook(self):
        task, _cap = self._task()
        task.checked = True
        task.finished = False
        self.assertIs(HANDLER_LOBBY(task), False)
        self.assertIn("开战", task.operationer.clicks)
        self.assertTrue(task.battle_in_progress,
                        "点击开战后即应视为对局开始（防止匹配/加载阶段被抢走）")

        task.checked = True
        task._battle_drain_started_at = None
        task._win_read_ok_for_cycle = True
        task._last_observed_wins = 3
        task._matches_without_win_gain = 0
        self.assertIs(MEIRI_MATCH_END(task), False)
        self.assertFalse(task.battle_in_progress, "整场结算必须清掉对局保护")
        self.assertEqual(task._matches_without_win_gain, 1,
                         "整场结算处理完必须调用胜场无增长钩子")


class WeeklyWinStagnationGuardTest(unittest.TestCase):
    def _task(self):
        logger = logging.getLogger(f"verify.weekly_stagnation.{id(self)}")
        logger.setLevel(logging.DEBUG)
        logger.propagate = False
        cap = _Capture()
        logger.addHandler(cap)
        self.addCleanup(logger.removeHandler, cap)
        task = bare_new(
            MeiZhouShengChang,
            logger=logger,
            operationer=_FakeOperationer(),
            _battle_drain_started_at=None,
            _battle_in_progress=False,
            _last_observed_wins=None,
            _win_read_ok_for_cycle=False,
            _matches_without_win_gain=0,
            _win_stagnation_warned=False,
            _weekly_notice_active=False,
        )
        task.notices = []
        task.notify_task_notice_func = task.notices.append
        task.shots = []
        task._auto_screenshot = lambda reason: (task.shots.append(reason) or True)
        return task, cap

    @staticmethod
    def _match(task, wins=3, ocr_ok=True):
        if ocr_ok:
            task._observe_win_count(wins)
        else:
            task._win_read_ok_for_cycle = False
        task._on_match_finished()

    def test_five_matches_warns_with_banner_and_eight_stops(self):
        task, cap = self._task()
        task._observe_win_count(3)          # 首次读数只建立基线，不计场次
        self.assertEqual(task._matches_without_win_gain, 0)
        for _ in range(4):
            self._match(task)
        self.assertEqual(task._matches_without_win_gain, 4)
        self.assertEqual(task.notices, [], "未到 5 场不得提前提醒")

        self._match(task)
        self.assertEqual(task._matches_without_win_gain, 5)
        self.assertEqual(len(task.notices), 1)
        notice = task.notices[-1]
        self.assertEqual(notice["action"], "warning")
        self.assertEqual(notice["level"], "warning")
        self.assertEqual(notice["current_wins"], 3)
        self.assertEqual(notice["stagnant_matches"], 5)
        self.assertIn("5 场", notice["message"])
        self.assertEqual(task.shots, ["WeeklyWinStagnant"])
        self.assertTrue(any("连续 5 场" in m for m in cap.messages))

        for _ in range(2):
            self._match(task)
        self.assertEqual(len(task.notices), 1, "同一轮提醒不得每场重复发射")

        with self.assertRaises(StepFailedError) as ctx:
            self._match(task)
        self.assertIn("8 场", str(ctx.exception))
        self.assertEqual(task.notices[-1]["action"], "stopped")
        self.assertEqual(task.notices[-1]["level"], "error")
        self.assertEqual(task.notices[-1]["stagnant_matches"], 8)
        self.assertTrue(any("连续 8 场" in m for m in cap.messages))

    def test_ocr_failure_does_not_count_as_stagnant_match(self):
        task, _cap = self._task()
        task._observe_win_count(3)
        self._match(task, ocr_ok=False)
        self.assertEqual(task._matches_without_win_gain, 0,
                         "OCR 失败不能算作胜场未增长")
        self._match(task)                   # 下一次成功读到 3 才计 1
        self.assertEqual(task._matches_without_win_gain, 1)

    def test_win_growth_resets_and_clears_banner(self):
        task, _cap = self._task()
        task._observe_win_count(3)
        for _ in range(5):
            self._match(task)
        self.assertEqual(task.notices[-1]["action"], "warning")
        self.assertTrue(task._weekly_notice_active)

        task._observe_win_count(4)
        self.assertEqual(task._matches_without_win_gain, 0)
        self.assertFalse(task._win_stagnation_warned)
        self.assertEqual(task.notices[-1]["action"], "clear")
        self.assertFalse(task._weekly_notice_active)

        for _ in range(5):
            self._match(task, wins=4)
        self.assertEqual([n["action"] for n in task.notices],
                         ["warning", "clear", "warning"])

    def test_new_run_clears_old_banner(self):
        task, _cap = self._task()
        task._weekly_notice_active = True
        task.checked = True
        task.finished = True
        # 仅校验开头清横幅与状态重置；不触发真实 clicker/config 初始化。
        task.operationer = None
        with self.assertRaises(Exception):
            task.run()
        self.assertEqual(task.notices[-1]["action"], "clear")
        self.assertIsNone(task._last_observed_wins)
        self.assertEqual(task._matches_without_win_gain, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
