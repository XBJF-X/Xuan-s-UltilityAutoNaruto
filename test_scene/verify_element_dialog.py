# -*- coding: utf-8 -*-
"""回归：元素全字段弹窗 ``ElementDialog``（从已删除的资源管理器回归迁移）。

资源管理器页面 2026-12-08 删除（能力被场景资源图 + 场景编辑器覆盖），但它使用的
``ElementDialog`` 仍被场景编辑器"新建元素"复用，所以这里保留原 7 项字段回归。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    import PySide6.QtWidgets  # noqa: F401

    _HAS_QT = True
except Exception:                                   # pragma: no cover
    _HAS_QT = False


PAYLOAD = {
    "scenes": [
        {"id": "scene-a", "name": "主场景", "elements": []},
        {"id": "scene-b", "name": "任务集会所", "elements": []},
    ]
}


def _element(index: int, name: str, threshold: float = 0.8,
             ratio: tuple[float, float] = (0.5, 0.5),
             roi: tuple[int, int, int, int] = (0, 0, 1600, 900),
             coord: tuple[int, int] = (0, 0), symbol: bool = False) -> dict:
    return {
        "id": f"el-{index}", "name": name, "scene_id": "scene-a",
        "symbol": symbol, "element_type": 0, "match_type": 0,
        "threshold": threshold,
        "ratio_x": ratio[0], "ratio_y": ratio[1],
        "roi_x": roi[0], "roi_y": roi[1],
        "roi_width": roi[2], "roi_height": roi[3],
        "ocr_min_score": 0.6,
        "coordinate_x": coord[0], "coordinate_y": coord[1],
    }


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class ElementDialogTest(unittest.TestCase):
    """元素弹窗：字段与旧前端一致（全字段 + 编辑禁用所属场景）。"""

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app

        cls.app = build_app(["test"])

    def _dialog(self, **kwargs):
        from ui.dialogs.element_edit import ElementDialog

        dialog = ElementDialog(**kwargs)
        self.addCleanup(dialog.deleteLater)
        return dialog

    def test_defaults(self):
        dialog = self._dialog(scenes=PAYLOAD["scenes"], scene_id="scene-a")
        payload = dialog.payload()
        self.assertAlmostEqual(payload["threshold"], 0.8)
        self.assertAlmostEqual(payload["ocr_min_score"], 0.6)
        self.assertEqual(payload["roi_width"], 1600)
        self.assertEqual(payload["roi_height"], 900)
        self.assertFalse(payload["symbol"])

    def test_edit_populates_fields(self):
        element = _element(1, "返回", threshold=0.91, ratio=(0.1, 0.2),
                           roi=(10, 20, 30, 40), coord=(800, 450), symbol=True)
        dialog = self._dialog(element=element, scenes=PAYLOAD["scenes"])
        payload = dialog.payload()
        self.assertEqual(payload["name"], "返回")
        self.assertAlmostEqual(payload["threshold"], 0.91)
        self.assertAlmostEqual(payload["ratio_x"], 0.1)
        self.assertEqual(payload["roi_width"], 30)
        self.assertEqual(payload["coordinate_x"], 800)
        self.assertTrue(payload["symbol"])
        self.assertFalse(dialog.scene_box.isEnabled(), "编辑时所属场景应禁用")

    def test_create_requires_name(self):
        dialog = self._dialog(scenes=PAYLOAD["scenes"], scene_id="scene-a")
        dialog._on_accept()
        self.assertEqual(dialog.result(), 0)
        self.assertIn("不能为空", dialog.hint.text())

    def test_edit_allows_save_without_scene_selection(self):
        element = _element(1, "返回")
        dialog = self._dialog(element=element)
        dialog._on_accept()
        self.assertNotEqual(dialog.result(), 0, "编辑模式不要求选场景")


if __name__ == "__main__":
    unittest.main(verbosity=2)
