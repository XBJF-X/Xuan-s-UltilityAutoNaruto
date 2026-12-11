# -*- coding: utf-8 -*-
"""v0.18 忍界指引渲染异常检测与"重启一次后继续"回归（纯离线）。

覆盖：
1. 资源库：两个「忍界指引」场景都存在 `列表文本` OCR_AREA（当前 ROI 为实机调优值）；
2. `TransitionManager._verify_render_anomaly`：OCR 无文字 → 抛 SceneUnrenderableError；
   纯空白也算未渲染；有文字 → 不抛；元素缺失 / OCR 异常 → 只告警一次并跳过；
3. `BaseTask._recover_render_anomaly`：本次运行第一次 → 重启游戏 + 冻结监视器；
   第二次 → 返回 False（交给失败分级关闭任务）；重启抛异常 → 返回 False；
4. 失败分级：`SceneUnrenderableError` 归渲染级（任务级关闭 + 条幅）；
5. 源码接线：两个忍界指引分支都在点 X 前调用检测；`_execute` 捕获后调用恢复。
"""
from _factories import bare_new
import logging
import sqlite3
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from backend.core.legacy.Exceptions import SceneUnrenderableError  # noqa: E402
from backend.core.legacy.Scene.TransitionManager import TransitionManager  # noqa: E402
from backend.core.legacy.Task.BaseTask import BaseTask  # noqa: E402
from backend.core.task_failure import build_failure, classify  # noqa: E402

LOGGER = logging.getLogger("verify.render")
LOGGER.setLevel(logging.DEBUG)

TRANSITION_MANAGER = _PROJECT_ROOT / "backend/core/legacy/Scene/TransitionManager.py"
BASE_TASK = _PROJECT_ROOT / "backend/core/legacy/Task/BaseTask.py"

EXPECTED_ROI = {
    # 资源库里的当前 ROI（2026-12 用户按实机画面调优后的值；早期初始值分别是
    # (40,170,300,200) 与 (260,230,300,200)，调优后列表文本框更贴文字，勿随意回退）
    "忍界指引": (114, 109, 151, 234),
    "重返木叶-忍界指引": (332, 167, 169, 210),
}


class _FakeConfig:
    def get_config(self, key, default=None):
        return default


def _manager():
    return TransitionManager(_FakeConfig(), LOGGER)


def _operationer(element=None, texts=None, raise_ocr=False):
    operationer = SimpleNamespace()

    def get_element(name, scene_name=None):
        if element is not None:
            return element
        return None

    def ocr_recognize(_element, **kwargs):
        if raise_ocr:
            raise RuntimeError("OCR 依赖异常")
        return [SimpleNamespace(text=text) for text in (texts or [])]

    operationer.get_element = get_element
    operationer.ocr_recognize = ocr_recognize
    return operationer


class DatabaseElementTest(unittest.TestCase):
    def test_both_scenes_have_render_text_element(self):
        conn = sqlite3.connect(_PROJECT_ROOT / "src" / "database.db")
        try:
            for scene_name, (x, y, w, h) in EXPECTED_ROI.items():
                with self.subTest(scene=scene_name):
                    row = conn.execute(
                        "select e.type, e.roi_x, e.roi_y, e.roi_width, e.roi_height, "
                        "e.ocr_min_score from element e join scene s on s.id=e.scene_id "
                        "where s.name=? and e.name='列表文本'",
                        (scene_name,)).fetchone()
                    self.assertIsNotNone(row, f"{scene_name} 缺少 列表文本 元素")
                    self.assertEqual(row[0], "OCR_AREA")
                    self.assertEqual(row[1:5], (x, y, w, h))
                    self.assertEqual(row[5], 0.6)
        finally:
            conn.close()


class VerifyRenderAnomalyTest(unittest.TestCase):
    def setUp(self):
        self.manager = _manager()
        self.element = SimpleNamespace(name="列表文本")

    def test_no_text_raises(self):
        with self.assertRaises(SceneUnrenderableError):
            self.manager._verify_render_anomaly(
                _operationer(self.element, texts=[]), "忍界指引")

    def test_whitespace_only_raises(self):
        with self.assertRaises(SceneUnrenderableError):
            self.manager._verify_render_anomaly(
                _operationer(self.element, texts=["  ", "\t"]), "忍界指引")

    def test_text_present_is_ok(self):
        self.manager._verify_render_anomaly(
            _operationer(self.element, texts=["丰饶之间", "任务集会所"]), "忍界指引")

    def test_missing_element_warns_once_and_skips(self):
        with self.assertLogs(LOGGER, level=logging.WARNING) as cm:
            self.manager._verify_render_anomaly(_operationer(None), "忍界指引")
            self.manager._verify_render_anomaly(_operationer(None), "忍界指引")
        warnings = [r for r in cm.records if "缺少元素[列表文本]" in r.getMessage()]
        self.assertEqual(len(warnings), 1, "元素缺失只提示一次")

    def test_ocr_failure_skips_without_restart(self):
        with self.assertLogs(LOGGER, level=logging.WARNING) as cm:
            self.manager._verify_render_anomaly(
                _operationer(self.element, raise_ocr=True), "忍界指引")
        self.assertIn("OCR 失败", "\n".join(cm.output))

    def test_clear_scene_name_in_error(self):
        try:
            self.manager._verify_render_anomaly(
                _operationer(self.element, texts=[]), "重返木叶-忍界指引")
        except SceneUnrenderableError as e:
            self.assertIn("重返木叶-忍界指引", str(e))
        else:
            self.fail("应当抛渲染异常")


class _FakeOperationer:
    def __init__(self, fail=False):
        self.restart_calls = 0
        self.fail = fail

    def app_restart(self):
        self.restart_calls += 1
        if self.fail:
            raise RuntimeError("重启失败")


class _FakeWatchdog:
    def __init__(self):
        self.calls = []

    def suspend(self, reason=""):
        self.calls.append(("suspend", reason))

    def resume(self, reason=""):
        self.calls.append(("resume", reason))

    def wait_recognizable(self, timeout=180.0):
        self.calls.append(("wait", timeout))
        return True


def _task(operationer, watchdog=None):
    task = bare_new(BaseTask)
    task.logger = LOGGER
    task.operationer = operationer
    task.watchdog = watchdog or _FakeWatchdog()
    return task


class RecoverRenderAnomalyTest(unittest.TestCase):
    def test_first_restarts_then_second_refuses(self):
        operationer = _FakeOperationer()
        watchdog = _FakeWatchdog()
        task = _task(operationer, watchdog)
        exc = SceneUnrenderableError("列表空白")

        self.assertTrue(task._recover_render_anomaly(exc))
        self.assertEqual(operationer.restart_calls, 1)
        self.assertEqual(watchdog.calls[0], ("suspend", "渲染异常"))
        self.assertIn(("wait", 180.0), watchdog.calls,
                      "重启后应等待可操作画面；解冻由 wait_recognizable 负责")
        self.assertNotIn(("resume", "渲染异常"), watchdog.calls,
                         "hold 模式下不能退出上下文立即解冻")

        self.assertFalse(task._recover_render_anomaly(exc),
                         "本次运行第二次必须拒绝，交给失败分级关闭任务")
        self.assertEqual(operationer.restart_calls, 1, "不得重复重启")

    def test_restart_failure_returns_false(self):
        operationer = _FakeOperationer(fail=True)
        task = _task(operationer)
        self.assertFalse(task._recover_render_anomaly(SceneUnrenderableError("x")))
        self.assertEqual(operationer.restart_calls, 1)

    def test_new_run_resets_flag(self):
        operationer = _FakeOperationer()
        task = _task(operationer)
        exc = SceneUnrenderableError("x")
        self.assertTrue(task._recover_render_anomaly(exc))
        task.__dict__["_render_restarted"] = False  # 等价于下一次 _execute 开头
        self.assertTrue(task._recover_render_anomaly(exc))


class ClassificationTest(unittest.TestCase):
    def test_render_scope(self):
        failure = build_failure(SceneUnrenderableError("列表空白"))
        self.assertEqual(failure["scope"], "render")
        self.assertEqual(classify(SceneUnrenderableError("x"))[1], "render")


class SourceWiringTest(unittest.TestCase):
    def test_both_jie_guide_branches_check_before_x(self):
        src = TRANSITION_MANAGER.read_text(encoding="utf-8")
        self.assertEqual(src.count("self._verify_render_anomaly(operationer"), 2,
                         "两个忍界指引分支各调用一次")
        self.assertIn('self._verify_render_anomaly(operationer, "忍界指引")', src)
        self.assertIn('self._verify_render_anomaly(operationer, "重返木叶-忍界指引")', src)

    def test_execute_catches_render_error(self):
        src = BASE_TASK.read_text(encoding="utf-8")
        execute_src = src.split("def _execute", 1)[1].split("def _recover_render_anomaly", 1)[0]
        self.assertIn("except SceneUnrenderableError", execute_src)
        self.assertIn("self._recover_render_anomaly(e)", execute_src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
