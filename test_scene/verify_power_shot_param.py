# -*- coding: utf-8 -*-
"""回归：每日分享「保存战力截图」任务参数（Todo T3）。

需求：``[每日分享] 增加任务参数是否保存每日分享战力截图，默认关闭；开启后在
根目录 screen_shot/<配置用户名>/战力截图/ 保存当天点击分享后的图像``。

锁住的行为：
* DefaultConfig 里参数存在、类型 BOOL、默认 False（前端参数面板自动出现）；
* 保存路径/文件名/清洗越界用户名；PNG 可被 cv2 读回；
* 参数关闭 → 完全不截屏（零开销）；
* 参数开启 → 分享跳转**之前**截屏保存；
* 截图/保存失败只记警告，不影响分享任务本身。
"""

from __future__ import annotations
from _factories import bare_new

import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

from backend.core.legacy.Task import power_shot  # noqa: E402
from backend.core.legacy.Task.MeiRiFenXiang import (  # noqa: E402
    PARAM_SAVE_POWER_SHOT, MeiRiFenXiang,
)
from backend.core.legacy.Task.power_shot import (  # noqa: E402
    POWER_SHOT_DIR, power_shot_root, save_power_screenshot,
)


def _frame(width=40, height=30):
    frame = np.zeros((height, width, 3), dtype=np.uint8)
    frame[:, :] = (30, 120, 200)
    return frame


class _Logger:
    def __init__(self):
        self.records = []

    def _add(self, level, msg, *args):
        try:
            text = msg % args if args else msg
        except Exception:
            text = str(msg)
        self.records.append((level, str(text)))

    def debug(self, m, *a, **k):
        self._add("DEBUG", m, *a)

    def info(self, m, *a, **k):
        self._add("INFO", m, *a)

    def warning(self, m, *a, **k):
        self._add("WARNING", m, *a)

    def error(self, m, *a, **k):
        self._add("ERROR", m, *a)

    def texts(self, level=None):
        return [t for lv, t in self.records if level is None or lv == level]


class _Config:
    def __init__(self, enabled=False, username="玄不救非", fail_param=False):
        self.enabled = enabled
        self.username = username
        self.fail_param = fail_param
        self.param_reads = []

    def get_task_exe_param(self, task_name, key, default=None):
        self.param_reads.append((task_name, key))
        if self.fail_param:
            raise RuntimeError("配置读取失败")
        return self.enabled if key == PARAM_SAVE_POWER_SHOT else default

    def get_config(self, key, default=None):
        return self.username if key == "用户名" else default


class _Operationer:
    def __init__(self, frame=None, explode=False):
        self.frame = frame if frame is not None else _frame()
        self.explode = explode
        self.calls = []

    def screen_cap(self):
        self.calls.append("screen_cap")
        if self.explode:
            raise RuntimeError("截图失败")
        return self.frame


class SchemaTest(unittest.TestCase):
    def test_param_exists_bool_default_false(self):
        import json

        schema = json.load(open(ROOT / "src" / "DefaultConfig.json", encoding="utf-8"))
        params = schema["任务"]["每日分享"]["执行参数"]
        self.assertIn(PARAM_SAVE_POWER_SHOT, params)
        entry = params[PARAM_SAVE_POWER_SHOT]
        self.assertEqual(entry["类型"], "BOOL")
        self.assertFalse(entry["当前值"], "默认关闭")
        self.assertIn("战力截图", entry["描述"])


class SaveHelperTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="xuan_power_shot_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.root, ignore_errors=True))

    def test_save_to_expected_path(self):
        when = datetime(2026, 12, 7, 9, 5, 3)
        path = save_power_screenshot(_frame(), "玄不救非", when=when, root=self.root)
        expected = (self.root / "screen_shot" / "玄不救非" / POWER_SHOT_DIR
                    / "2026-12-07_09-05-03.png")
        self.assertEqual(path, expected)
        self.assertTrue(path.exists())

    def test_png_readable(self):
        from backend.utils import cv_imread

        path = save_power_screenshot(_frame(40, 30), "u", root=self.root)
        # Windows 下 cv2.imread 读不了中文路径，项目统一用 cv_imread（先读字节再解码）
        image = cv_imread(str(path))
        self.assertIsNotNone(image)
        self.assertEqual(image.shape[:2], (30, 40))

    def test_default_root_under_project(self):
        root = power_shot_root()
        self.assertEqual(root.name, "screen_shot")
        self.assertTrue(str(root).endswith("screen_shot"))

    def test_username_is_sanitized(self):
        path = save_power_screenshot(_frame(), "../../evil", root=self.root)
        self.assertTrue(str(path).startswith(str(self.root / "screen_shot")))
        relative = path.relative_to(self.root)
        self.assertNotIn("..", relative.parts, f"越界用户名必须被清洗：{relative}")

    def test_empty_frame_raises(self):
        with self.assertRaises(ValueError):
            save_power_screenshot(None, "u", root=self.root)


class TaskBehaviourTest(unittest.TestCase):
    def _task(self, enabled, operationer=None, config=None, logger=None):
        task = bare_new(MeiRiFenXiang)
        task.task_name = "每日分享"
        task.config = config or _Config(enabled=enabled)
        task.operationer = operationer or _Operationer()
        task.logger = logger or _Logger()
        return task

    def test_disabled_does_not_touch_screen(self):
        operationer = _Operationer()
        task = self._task(False, operationer)
        task._save_power_shot_if_enabled()
        self.assertEqual(operationer.calls, [], "参数关闭时不该截屏（零开销）")

    def test_enabled_saves_to_project_screen_shot(self):
        from unittest.mock import patch

        root = Path(tempfile.mkdtemp(prefix="xuan_power_shot_task_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        operationer = _Operationer()
        task = self._task(True, operationer)
        with patch.object(power_shot, "power_shot_root", lambda: root / "screen_shot"):
            task._save_power_shot_if_enabled()
        self.assertEqual(operationer.calls, ["screen_cap"])
        files = list((root / "screen_shot" / "玄不救非" / POWER_SHOT_DIR).glob("*.png"))
        self.assertEqual(len(files), 1, "应保存到 screen_shot/<用户名>/战力截图/")
        self.assertTrue(any("已保存战力截图" in t for t in task.logger.texts("INFO")))

    def test_screen_capture_failure_only_warns(self):
        task = self._task(True, _Operationer(explode=True))
        task._save_power_shot_if_enabled()          # 不得抛出
        self.assertTrue(any("保存战力截图失败" in t
                            for t in task.logger.texts("WARNING")))

    def test_save_failure_only_warns(self):
        from unittest.mock import patch

        task = self._task(True, _Operationer())
        with patch("backend.core.legacy.Task.MeiRiFenXiang.save_power_screenshot",
                   side_effect=OSError("磁盘满")):
            task._save_power_shot_if_enabled()
        self.assertTrue(any("磁盘满" in t for t in task.logger.texts("WARNING")))

    def test_param_read_failure_treated_as_disabled(self):
        operationer = _Operationer()
        task = self._task(True, operationer, config=_Config(fail_param=True))
        task._save_power_shot_if_enabled()
        self.assertEqual(operationer.calls, [], "读参数失败按关闭处理，不截屏")
        self.assertTrue(any("按关闭处理" in t for t in task.logger.texts("DEBUG")))

    def test_save_happens_before_share_click(self):
        """顺序要求：分享跳转（点击发给好友）之前先存图。"""
        from unittest.mock import patch

        root = Path(tempfile.mkdtemp(prefix="xuan_power_shot_order_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        order = []

        class _Op(_Operationer):
            def __init__(self):
                super().__init__()
                self.frontend = [True, False]     # 第一次在游戏内，第二次已跳出
                self.share_app_package = "com.tencent.mobileqq"
                self.SHARE_APP_PACKAGES = {"com.tencent.mobileqq"}

            @property
            def is_naruto_frontend(self):
                return self.frontend.pop(0) if self.frontend else True

            @property
            def current_app_package(self):
                return "com.tencent.mobileqq"

            def click_and_wait(self, name, wait_time=0):
                order.append(f"click:{name}")

            def app_start(self):
                order.append("app_start")

            def press_key(self, key):
                order.append(f"key:{key}")

            def close_share_app_background(self, package):
                order.append("close_share_app")

        task = self._task(True, _Op())
        real_save = power_shot.save_power_screenshot

        def _record_save(frame, username, **kwargs):
            order.append("save_power_shot")
            return real_save(frame, username, **kwargs)

        with patch.object(power_shot, "power_shot_root", lambda: root / "screen_shot"), \
                patch("backend.core.legacy.Task.MeiRiFenXiang.save_power_screenshot",
                      _record_save), \
                patch("backend.core.legacy.Task.MeiRiFenXiang.time.sleep",
                      lambda *_a, **_k: None):
            from backend.core.legacy.Exceptions import TaskCompleted

            # 转换函数注册在 transition_func 里（类属性 `_` 是装饰器实例，不能直接调）
            transition = MeiRiFenXiang.transition_func["个人信息-分享"]
            with self.assertRaises(TaskCompleted):
                transition(task)
        self.assertEqual(order[0], "save_power_shot", f"必须先存图再跳分享：{order}")
        self.assertIn("click:发给好友", order)
        self.assertIn("close_share_app", order)

    def test_power_shot_exempt_from_quota_log_cleanup_and_archive(self):
        import backend.main as main_module
        from backend.runtime import log_paths
        from backend.services.config_service import ConfigService
        from datetime import datetime, timedelta
        from unittest.mock import patch

        root = Path(tempfile.mkdtemp(prefix="xuan_power_shot_exempt_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        log_root = root / "log"
        screens_root = root / "screenshots"
        power_root = root / "screen_shot"
        screens_root.mkdir(parents=True)
        with patch.object(power_shot, "power_shot_root", lambda: power_root):
            saved = save_power_screenshot(_frame(), "玄不救非")
        self.assertTrue(saved.is_file())
        self.assertEqual(saved,
                         power_root / "玄不救非" / "战力截图" /
                         saved.name)
        old_day = (datetime.now() - timedelta(days=10)).strftime("%Y-%m-%d")
        old_log = log_root / old_day / "Config_1" / "screenshot" / "任务A"
        old_log.mkdir(parents=True)
        (old_log / "old.png").write_bytes(b"old")
        config_dir = root / "config"
        svc = ConfigService(config_dir=str(config_dir))
        cid = svc.create_config("玄不救非")
        self.assertEqual(cid, "Config_1")
        with patch.object(log_paths, "log_root", return_value=log_root), \
                patch("backend.runtime.app_paths.screenshots_root",
                      return_value=screens_root), \
                patch.object(power_shot, "power_shot_root", lambda: power_root):
            self.assertTrue(svc.delete_config(cid))
            self.assertTrue(saved.is_file(), "删除配置不得归档战力截图")
            cleanup_day = (datetime.now() - timedelta(days=11)).strftime("%Y-%m-%d")
            cleanup_shots = log_root / cleanup_day / "Config_1" / "screenshot" / "任务A"
            cleanup_shots.mkdir(parents=True)
            (cleanup_shots / "old.png").write_bytes(b"old")
            main_module._clean_old_logs()
            self.assertTrue(saved.is_file(), "3 天日志清理不得删除战力截图")
            self.assertFalse((log_root / old_day / "Config_1").exists(),
                             "删除配置时日志与第一类截图归档")
            self.assertFalse((log_root / cleanup_day).exists(),
                             "第一类截图仍随 log 日期目录清理")
        from backend.log_setup import close_config_log_handler
        close_config_log_handler("Config_1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
