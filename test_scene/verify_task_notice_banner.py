# -*- coding: utf-8 -*-
"""全局任务提醒横幅（task.notice）回归：WS 映射、MainWindow 状态、横幅控件。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _factories import bare_new  # noqa: E402


class TaskNoticeWireTest(unittest.TestCase):
    def test_ui_maps_v1_task_notice(self):
        from ui.api.client import KNOWN_TYPES, V1_TO_LEGACY
        self.assertEqual(V1_TO_LEGACY.get("task.notice"), "task_notice")
        self.assertIn("task.notice", KNOWN_TYPES)

    def test_scheduler_forwards_task_notice_with_config_id(self):
        import logging
        from pathlib import Path
        from types import SimpleNamespace
        from backend.services.scheduler_service import SchedulerService

        svc = bare_new(SchedulerService)
        svc.logger = logging.getLogger("verify.task_notice.sched")
        svc.config = SimpleNamespace(
            config_path=Path("Config_5.json"),
            tasks={},
        )
        got = []
        svc.on_task_notice = got.append
        svc._notify_task_notice({
            "task_name": "每周胜场", "key": "weekly_win_stagnation",
            "action": "warning", "level": "warning",
            "current_wins": 3, "stagnant_matches": 5,
            "message": "连续 5 场未增长",
        })
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["config_id"], "Config_5")
        self.assertEqual(got[0]["action"], "warning")
        self.assertEqual(got[0]["stagnant_matches"], 5)


try:
    import PySide6  # noqa: F401
    _HAS_QT = True
except Exception:  # pragma: no cover
    _HAS_QT = False


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 用例")
class TaskNoticeBannerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def test_banner_shows_warning_and_error_then_clears(self):
        from ui.app import MainWindow
        win = MainWindow(demo=True)
        try:
            def frame(action, **data):
                return {"kind": "message", "message": {
                    "type": "task_notice", "config_id": "Config_1",
                    "data": {
                        "config_id": "Config_1", "task_name": "每周胜场",
                        "key": "weekly_win_stagnation", "action": action,
                        **data,
                    },
                }}

            win._on_parsed(frame(
                "warning", level="warning", current_wins=3,
                stagnant_matches=5,
                message="连续 5 场完整对局胜场数未增加（当前 3 胜）"))
            bar = win.task_notice_banner
            self.assertFalse(bar.isHidden())
            notices = bar.notices()
            self.assertEqual(len(notices), 1)
            self.assertEqual(notices[0]["action"], "warning")
            self.assertIn("5 场", notices[0]["message"])
            self.assertTrue(any(
                "连续 5 场" in label.text()
                for _row, label, _close, _level in bar._rows))

            # 同 key 升级为 stopped：替换旧条目，不叠加两条。
            win._on_parsed(frame(
                "stopped", level="error", current_wins=3,
                stagnant_matches=8,
                message="连续 8 场未增加，已停止本次任务"))
            notices = bar.notices()
            self.assertEqual(len(notices), 1)
            self.assertEqual(notices[0]["action"], "stopped")
            self.assertEqual(notices[0]["level"], "error")
            self.assertEqual(bar._rows[0][3], "error")

            # 胜场增长/重新开始/用户处理后后端发 clear：横幅消失。
            win._on_parsed({"kind": "message", "message": {
                "type": "task_notice", "config_id": "Config_1",
                "data": {"config_id": "Config_1",
                         "key": "weekly_win_stagnation",
                         "action": "clear"},
            }})
            self.assertEqual(bar.notices(), [])
            self.assertTrue(bar.isHidden())
        finally:
            win.close()
            win.deleteLater()

    def test_banner_close_button_removes_only_that_notice(self):
        from ui.widgets.task_notice import TaskNoticeBanner
        bar = TaskNoticeBanner()
        bar.set_notices([
            {"id": "c1:a", "config_id": "c1", "task_name": "每周胜场",
             "level": "warning", "action": "warning", "message": "提醒A"},
            {"id": "c2:b", "config_id": "c2", "task_name": "每周胜场",
             "level": "error", "action": "stopped", "message": "提醒B"},
        ])
        self.assertEqual(len(bar._rows), 2)
        # 等信号链路验证：点击关闭按钮应发出对应 id（由 MainWindow 负责删）
        got = []
        bar.dismiss_requested.connect(got.append)
        bar._rows[0][2].click()
        self.assertEqual(got, ["c1:a"])
        bar.deleteLater()


if __name__ == "__main__":
    unittest.main(verbosity=2)
