# -*- coding: utf-8 -*-
"""回归：场景编辑器骨架（M7 S2.2a，对齐旧前端 ResourceSceneEditor.vue）。

本脚本钉住 S2.2a 已落地的行为：
* 三栏骨架：顶部工具栏 / 画布 / 右侧元素树 + 属性面板；
* 画布：底图显示（无底图白色占位）、fit 变换、滚轮缩放 0.2~3、拖拽平移、拖入 PNG；
* 元素树：根=场景、叶=元素（★标志/IMG/坐标/OCR 角标色）；
* 场景属性：名称保存、底图路径/数量、识别当前场景；
* 元素属性：名称/类型/标志/匹配/阈值/OCR 阈值编辑，ROI/Ratio/坐标标签，
  查看图片/选择图片/执行匹配/执行 OCR/删除/保存修改 + 选中标注绘制；
* 演示模式拦截写操作。

S2.2b 才做的画布交互（ROI 框选/坐标点选/Ratio 点选）本脚本只验证"按钮占位且禁用"。
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import QObject, QPointF, Signal
    from PySide6.QtGui import QColor, QImage, QPixmap

    import PySide6.QtWidgets  # noqa: F401

    _HAS_QT = True
except Exception:                                   # pragma: no cover
    _HAS_QT = False

PAYLOAD = {
    "scenes": [{"id": "scene-a", "name": "主场景", "elements": []},
               {"id": "scene-b", "name": "任务集会所", "elements": []}]
}


def _element(index: int, name: str, *, element_type: int = 0,
             match_type: int = 0, threshold: float = 0.8,
             ratio: tuple[float, float] = (0.5, 0.5),
             roi: tuple[int, int, int, int] = (0, 0, 1600, 900),
             coord: tuple[int, int] = (0, 0), symbol: bool = False) -> dict:
    return {
        "id": f"el-{index}", "name": name, "scene_id": "scene-a",
        "symbol": symbol, "element_type": element_type,
        "match_type": match_type, "threshold": threshold,
        "ratio_x": ratio[0], "ratio_y": ratio[1],
        "roi_x": roi[0], "roi_y": roi[1],
        "roi_width": roi[2], "roi_height": roi[3],
        "ocr_min_score": 0.6,
        "coordinate_x": coord[0], "coordinate_y": coord[1],
    }


ELEMENTS = [
    _element(1, "返回", threshold=0.85, ratio=(0.05, 0.06), roi=(60, 30, 120, 60)),
    _element(2, "开始游戏", threshold=0.8, roi=(650, 520, 300, 90)),
    _element(3, "体力数值", element_type=2, roi=(1300, 90, 160, 40)),
    _element(4, "点击空白", element_type=1, coord=(800, 450), symbol=False),
]


def _png_bytes(width: int = 64, height: int = 36) -> bytes:
    from PySide6.QtCore import QBuffer, QByteArray

    image = QImage(width, height, QImage.Format.Format_RGB32)
    image.fill(QColor("#4a9eff"))
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QBuffer.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")
    buffer.close()
    return bytes(data)


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class _FakeSignals(QObject):
    json_ready = Signal(str, object)
    bytes_ready = Signal(str, bytes)
    failed = Signal(str, str)


class _FakeHttp:
    def __init__(self):
        self.calls = []
        self._signals = _FakeSignals()

    @property
    def json_ready(self):
        return self._signals.json_ready

    @property
    def bytes_ready(self):
        return self._signals.bytes_ready

    @property
    def failed(self):
        return self._signals.failed

    def get(self, path, timeout=None):
        self.calls.append(("GET", path))

    def post(self, path, payload=None, timeout=None):
        self.calls.append(("POST", path, payload))

    def put(self, path, payload=None, timeout=None):
        self.calls.append(("PUT", path, payload))

    def delete(self, path, timeout=None):
        self.calls.append(("DELETE", path))

    def delete_body(self, path, payload=None, timeout=None):
        self.calls.append(("DELETE_BODY", path, payload))

    def post_file(self, path, file_path, field="file", timeout=None, tag=""):
        self.calls.append(("POST_FILE", path, file_path))

    def get_bytes(self, path, timeout=None):
        self.calls.append(("BYTES", path))

    def emit_json(self, path, data):
        self._signals.json_ready.emit(path, data)

    def emit_bytes(self, path, data):
        self._signals.bytes_ready.emit(path, data)

    def emit_failed(self, path, message):
        self._signals.failed.emit(path, message)


def _writes(http, method):
    return [call for call in http.calls if call[0] == method]


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class SceneCanvasTest(unittest.TestCase):
    """画布基础：fit 变换、缩放范围、占位尺寸、标注绘制。"""

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app

        cls.app = build_app(["test"])

    def _canvas(self):
        from ui.widgets.scene_canvas import SceneCanvas

        canvas = SceneCanvas()
        canvas.resize(800, 400)
        self.addCleanup(canvas.deleteLater)
        return canvas

    def test_fit_centers_placeholder(self):
        canvas = self._canvas()
        canvas.set_base_image(None)                   # 占位 1600×900
        self.assertEqual(canvas.base_size(), (1600, 900))
        self.assertAlmostEqual(canvas.fit_scale, min(800 / 1600, 400 / 900), places=4)
        origin = canvas.world_to_canvas(0, 0)
        self.assertGreater(origin.x(), 0, "等比缩放后应水平居中")
        self.assertAlmostEqual(origin.y(), 0, places=4)

    def test_zoom_clamped_and_anchored(self):
        canvas = self._canvas()
        canvas.set_base_image(None)
        for _ in range(40):
            canvas.zoom_at(400, 200, 1.15)
        self.assertAlmostEqual(canvas.view_scale, 3.0, places=2)
        for _ in range(80):
            canvas.zoom_at(400, 200, 1 / 1.15)
        self.assertAlmostEqual(canvas.view_scale, 0.2, places=2)
        canvas.reset_view()
        self.assertEqual(canvas.view_scale, 1.0)

    def test_base_image_pixmap(self):
        canvas = self._canvas()
        pixmap = QPixmap()
        pixmap.loadFromData(_png_bytes(320, 180))
        canvas.set_base_image(pixmap)
        self.assertTrue(canvas.has_base_image())
        self.assertEqual(canvas.base_size(), (320, 180))

    def test_draw_selected_element_does_not_crash(self):
        canvas = self._canvas()
        canvas.set_base_image(None)
        for element in ELEMENTS:
            canvas.set_selected_element(element)
            canvas.grab()                              # 触发 paintEvent
        canvas.set_selected_element(None)
        canvas.grab()

    def test_world_roundtrip(self):
        canvas = self._canvas()
        canvas.set_base_image(None)
        point = canvas.world_to_canvas(800, 450)
        back = canvas.canvas_to_world(point.x(), point.y())
        self.assertAlmostEqual(back.x(), 800, places=2)
        self.assertAlmostEqual(back.y(), 450, places=2)


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class SceneEditorLoadTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ui.app import build_app

        cls.app = build_app(["test"])

    def _page(self, http=None):
        from ui.views.scene_editor import SceneEditorPage

        page = SceneEditorPage(http)
        page.resize(1200, 700)
        self.addCleanup(page.deleteLater)
        return page

    def _loaded(self):
        http = _FakeHttp()
        page = self._page(http)
        page.open_scene("scene-a", "主场景")
        http.emit_json("/api/resource/scenes/scene-a/elements",
                       {"scene_id": "scene-a", "elements": ELEMENTS})
        http.emit_bytes("/api/resource/scenes/scene-a/base_image", _png_bytes())
        http.calls.clear()
        return page, http

    # ---- 打开/加载 ----
    def test_open_scene_requests_elements_and_base_image(self):
        http = _FakeHttp()
        page = self._page(http)
        page.open_scene("scene-a", "主场景")
        self.assertTrue(any(call[0] == "GET"
                            and call[1].endswith("/scenes/scene-a/elements")
                            for call in http.calls))
        self.assertTrue(any(call[0] == "BYTES"
                            and call[1].endswith("/scenes/scene-a/base_image")
                            for call in http.calls))
        self.assertIn("主场景", page.title.text())

    def test_title_lookup_when_name_missing(self):
        http = _FakeHttp()
        page = self._page(http)
        page.open_scene("scene-b")
        http.emit_json("/api/resource/scenes", PAYLOAD)
        self.assertIn("任务集会所", page.title.text())

    def test_tree_shows_elements_with_badges(self):
        page, _ = self._loaded()
        root = page.tree.topLevelItem(0)
        self.assertEqual(root.childCount(), 4)
        self.assertEqual(root.child(0).text(0), "返回")
        self.assertEqual(root.child(0).text(1), "IMG")
        self.assertEqual(root.child(2).text(1), "OCR")
        self.assertEqual(root.child(3).text(1), "坐标")

    def test_symbol_element_badge(self):
        http = _FakeHttp()
        page = self._page(http)
        page.open_scene("scene-a", "主场景")
        symbol_element = _element(9, "标志", symbol=True)
        http.emit_json("/api/resource/scenes/scene-a/elements",
                       {"elements": [symbol_element]})
        self.assertEqual(page.tree.topLevelItem(0).child(0).text(1), "★标志")

    def test_base_image_updates_canvas_and_tag(self):
        page, _ = self._loaded()
        self.assertTrue(page.canvas.has_base_image())
        self.assertEqual(page.canvas.base_size(), (64, 36))
        self.assertIn("64×36", page.base_tag.text())

    def test_missing_base_image_shows_placeholder(self):
        page, http = self._loaded()
        page._load_base_image()
        http.emit_failed("/api/resource/scenes/scene-a/base_image", "404")
        self.assertFalse(page.canvas.has_base_image())
        self.assertIn("无底图", page.base_tag.text())

    # ---- 场景属性 ----
    def test_default_props_is_scene(self):
        page, _ = self._loaded()
        self.assertIs(page.props_stack.currentWidget(), page.props_scene)
        self.assertEqual(page.scene_name_edit.text(), "主场景")
        self.assertEqual(page.scene_count_label.text(), "4")

    def test_save_scene_name(self):
        page, http = self._loaded()
        page.scene_name_edit.setText("改名场景")
        page._on_save_scene_name()
        puts = _writes(http, "PUT")
        self.assertEqual(puts[0][1], "/api/resource/scenes/scene-a")
        self.assertEqual(puts[0][2], {"name": "改名场景"})
        http.emit_json("/api/resource/scenes/scene-a", {"ok": True})
        self.assertIn("场景已保存", page.hint.text())
        self.assertIn("改名场景", page.title.text())

    def test_scene_match_posts(self):
        page, http = self._loaded()
        page._on_scene_match()
        self.assertTrue(any(call[0] == "POST"
                            and call[1].endswith("/scenes/scene-a/match")
                            for call in http.calls))

    # ---- 元素属性 ----
    def test_select_element_populates_form(self):
        page, _ = self._loaded()
        page.tree.setCurrentItem(page.tree.topLevelItem(0).child(1))
        self.assertIs(page.props_stack.currentWidget(), page.props_element)
        self.assertEqual(page.el_name_edit.text(), "开始游戏")
        self.assertAlmostEqual(page.el_threshold_spin.value(), 0.8, places=3)
        self.assertIn("650", page.roi_label.text())
        self.assertEqual(page.type_stack.currentIndex(), 0)
        self.assertIs(page.canvas.selected_element(), page._element)

    def test_ocr_element_form_page(self):
        page, _ = self._loaded()
        page.tree.setCurrentItem(page.tree.topLevelItem(0).child(2))
        self.assertEqual(page.type_stack.currentIndex(), 2)
        self.assertIn("1300", page.ocr_roi_label.text())

    def test_coordinate_element_form_page(self):
        page, _ = self._loaded()
        page.tree.setCurrentItem(page.tree.topLevelItem(0).child(3))
        self.assertEqual(page.type_stack.currentIndex(), 1)
        self.assertIn("800", page.coord_label.text())

    def test_element_payload_reflects_form(self):
        page, _ = self._loaded()
        page.tree.setCurrentItem(page.tree.topLevelItem(0).child(1))
        page.el_name_edit.setText("改名元素")
        page.el_threshold_spin.setValue(0.93)
        payload = page.element_payload()
        self.assertEqual(payload["name"], "改名元素")
        self.assertAlmostEqual(payload["threshold"], 0.93, places=3)
        self.assertEqual(payload["roi_width"], 300)

    def test_save_element_puts_payload(self):
        page, http = self._loaded()
        page.tree.setCurrentItem(page.tree.topLevelItem(0).child(1))
        page.el_name_edit.setText("改名元素")
        page._on_save_element()
        puts = _writes(http, "PUT")
        self.assertEqual(puts[0][1], "/api/resource/elements/el-2")
        self.assertEqual(puts[0][2]["name"], "改名元素")

    def test_save_button_click_puts_edited_properties(self):
        """真实按钮 clicked(bool) 不能被当成元素快照：修改后点保存必须发 PUT。"""
        page, http = self._loaded()
        page.tree.setCurrentItem(page.tree.topLevelItem(0).child(1))
        page.el_name_edit.setText("按钮保存元素")
        page.el_threshold_spin.setValue(0.91)
        page.el_match_box.setCurrentIndex(page.el_match_box.findData(1))
        page.save_element_btn.click()
        puts = _writes(http, "PUT")
        self.assertEqual(len(puts), 1)
        self.assertEqual(puts[0][1], "/api/resource/elements/el-2")
        payload = puts[0][2]
        self.assertEqual(payload["name"], "按钮保存元素")
        self.assertAlmostEqual(payload["threshold"], 0.91, places=3)
        self.assertEqual(payload["match_type"], 1)
        self.assertIn("正在保存", page.hint.text())
        # 后端保存回执 → 重新加载元素列表 → 表单/Tree 显示新值
        http.emit_json("/api/resource/elements/el-2", {"ok": True})
        self.assertTrue(any(call[0] == "GET"
                            and call[1].endswith("/scenes/scene-a/elements")
                            for call in http.calls))
        updated = [dict(item) for item in ELEMENTS]
        updated[1].update({"name": "按钮保存元素", "threshold": 0.91,
                           "match_type": 1})
        http.emit_json("/api/resource/scenes/scene-a/elements",
                       {"scene_id": "scene-a", "elements": updated})
        self.assertEqual(page.el_name_edit.text(), "按钮保存元素")
        self.assertAlmostEqual(float(page.el_threshold_spin.value()), 0.91, places=3)
        self.assertEqual(int(page.el_match_box.currentData()), 1)
        self.assertEqual(page.tree.topLevelItem(0).child(1).text(0), "按钮保存元素")

    def test_save_element_rejects_empty_name(self):
        page, http = self._loaded()
        page.tree.setCurrentItem(page.tree.topLevelItem(0).child(0))
        page.el_name_edit.setText("   ")
        page._on_save_element()
        self.assertEqual(_writes(http, "PUT"), [])
        self.assertIn("不能为空", page.hint.text())

    def test_symbol_toggle_renames_element(self):
        page, _ = self._loaded()
        page.tree.setCurrentItem(page.tree.topLevelItem(0).child(0))
        page.img_symbol_check.setChecked(True)
        self.assertEqual(page.el_name_edit.text(), "标志")

    def test_type_switch_updates_page_and_badge(self):
        page, _ = self._loaded()
        page.tree.setCurrentItem(page.tree.topLevelItem(0).child(0))
        page.el_type_box.setCurrentIndex(1)           # 坐标
        self.assertEqual(page.type_stack.currentIndex(), 1)
        self.assertIn("坐标", page.element_badge.text())

    def test_delete_element_confirm(self):
        from unittest.mock import patch

        page, http = self._loaded()
        page.tree.setCurrentItem(page.tree.topLevelItem(0).child(0))
        with patch("ui.dialogs.confirm.confirm", return_value=True):
            page._on_delete_element()
        deletes = _writes(http, "DELETE")
        self.assertEqual(deletes[0][1], "/api/resource/elements/el-1")

    def test_delete_element_cancel(self):
        from unittest.mock import patch

        page, http = self._loaded()
        page.tree.setCurrentItem(page.tree.topLevelItem(0).child(0))
        with patch("ui.dialogs.confirm.confirm", return_value=False):
            page._on_delete_element()
        self.assertEqual(_writes(http, "DELETE"), [])

    def test_add_element_posts_with_scene_id(self):
        from unittest.mock import patch

        page, http = self._loaded()
        fake = type("_D", (), {
            "__init__": lambda self, *args, **kwargs: None,
            "payload": lambda self: {"name": "新元素", "element_type": 0},
            "exec": lambda self: __import__("PySide6.QtWidgets",
                                            fromlist=["QDialog"]).QDialog.DialogCode.Accepted,
        })
        with patch("ui.views.scene_editor.ElementDialog", fake):
            page._on_add_element()
        posts = _writes(http, "POST")
        self.assertEqual(posts[0][1], "/api/resource/elements")
        self.assertEqual(posts[0][2]["scene_id"], "scene-a")

    # ---- 图片/匹配/OCR ----
    def test_view_image_requests_bytes_and_opens_dialog(self):
        from unittest.mock import patch

        page, http = self._loaded()
        page.tree.setCurrentItem(page.tree.topLevelItem(0).child(0))
        page._on_view_image()
        self.assertTrue(any(call[0] == "BYTES"
                            and call[1].endswith("/elements/el-1/image")
                            for call in http.calls))
        opened = []
        fake = type("_D", (), {"__init__": lambda self, *a: opened.append(a) or None,
                               "exec": lambda self: 0})
        with patch("ui.views.scene_editor.ImageViewDialog", fake):
            http.emit_bytes("/api/resource/elements/el-1/image", _png_bytes())
        self.assertTrue(opened, "应弹出图片预览")

    def test_pick_image_uploads(self):
        from unittest.mock import patch

        page, http = self._loaded()
        page.tree.setCurrentItem(page.tree.topLevelItem(0).child(0))
        with patch("PySide6.QtWidgets.QFileDialog.getOpenFileName",
                   return_value=("D:/tmp/e.png", "PNG")):
            page._on_pick_image()
        uploads = _writes(http, "POST_FILE")
        self.assertEqual(uploads[0][1], "/api/resource/elements/el-1/image")
        self.assertEqual(uploads[0][2], "D:/tmp/e.png")

    def test_pick_image_rejects_non_img(self):
        from unittest.mock import patch

        page, http = self._loaded()
        page.tree.setCurrentItem(page.tree.topLevelItem(0).child(3))   # 坐标元素
        with patch("PySide6.QtWidgets.QFileDialog.getOpenFileName",
                   return_value=("D:/tmp/e.png", "PNG")):
            page._on_pick_image()
        self.assertEqual(_writes(http, "POST_FILE"), [])
        self.assertIn("仅 IMG", page.hint.text())

    def test_element_match_result_inline(self):
        from unittest.mock import patch

        page, http = self._loaded()
        page.tree.setCurrentItem(page.tree.topLevelItem(0).child(0))
        page._on_element_match()
        self.assertFalse(page.match_btn.isEnabled(), "请求中按钮应置灰，防重复点击")
        self.assertTrue(any(call[0] == "POST"
                            and call[1].endswith("/elements/el-1/match")
                            for call in http.calls))
        with patch("PySide6.QtWidgets.QMessageBox.information",
                   side_effect=AssertionError("结果不能再用 modal 弹窗（会卡事件循环）")):
            http.emit_json("/api/resource/elements/el-1/match",
                           {"ok": True, "matched": True, "count": 1,
                            "positions": [[10, 20, 40, 60]]})
        text = page.element_match_result.text()
        self.assertIn("匹配成功", text)
        self.assertIn("1 处", text)
        self.assertIn("x=10", text)
        self.assertTrue(page.match_btn.isEnabled(), "响应后按钮要恢复")

    def test_element_ocr_result_inline(self):
        page, http = self._loaded()
        page.tree.setCurrentItem(page.tree.topLevelItem(0).child(2))
        page._on_element_ocr()
        self.assertFalse(page.ocr_btn.isEnabled())
        http.emit_json("/api/resource/elements/el-3/ocr",
                       {"ok": True, "results": [{"text": "体力 120"}]})
        self.assertIn("体力 120", page.element_match_result.text())
        self.assertTrue(page.ocr_btn.isEnabled())

    # ---- 底图 ----
    def test_upload_base_image(self):
        page, http = self._loaded()
        page._on_upload_base_file("D:/tmp/scene.png")
        uploads = _writes(http, "POST_FILE")
        self.assertEqual(uploads[0][1], "/api/resource/scenes/scene-a/base_image")
        http.calls.clear()
        http.emit_json("/api/resource/scenes/scene-a/base_image", {"ok": True})
        self.assertTrue(any(call[0] == "BYTES" and "base_image" in call[1]
                            for call in http.calls))

    def test_pick_base_image_via_dialog(self):
        from unittest.mock import patch

        page, http = self._loaded()
        with patch("PySide6.QtWidgets.QFileDialog.getOpenFileName",
                   return_value=("D:/tmp/scene.png", "PNG")):
            page._on_pick_base_image()
        self.assertEqual(len(_writes(http, "POST_FILE")), 1)

    # ---- 画布点选（S2.2b）----
    def test_roi_mode_enter_and_selection(self):
        page, _ = self._loaded()
        page.canvas.resize(800, 400)
        page.tree.setCurrentItem(page.tree.topLevelItem(0).child(0))
        page.roi_pick_btn.click()
        self.assertEqual(page.canvas.mode(), "roi")
        self.assertFalse(page.mode_hint.isHidden())
        self.assertIn("框选 ROI", page.mode_hint.text())
        page.canvas.begin_selection(100, 100)
        page.canvas.update_selection(300, 250)
        page.canvas.finish_selection(300, 250)
        self.assertEqual(page.canvas.mode(), None)
        self.assertIn("已框选 ROI", page.hint.text())
        payload = page.element_payload() if hasattr(page, "element_payload") else None
        self.assertIsNotNone(payload)
        element = page._elements[0]
        self.assertGreater(element["roi_width"], 0)
        self.assertIn(str(element["roi_x"]), page.roi_label.text())

    def test_roi_mode_toggle_off(self):
        page, _ = self._loaded()
        page.tree.setCurrentItem(page.tree.topLevelItem(0).child(0))
        page.roi_pick_btn.click()
        self.assertEqual(page.canvas.mode(), "roi")
        page.roi_pick_btn.click()
        self.assertEqual(page.canvas.mode(), None)
        self.assertTrue(page.mode_hint.isHidden())

    def test_coordinate_mode_picks(self):
        page, _ = self._loaded()
        page.canvas.resize(800, 400)
        # ELEMENTS[3] 是坐标元素
        page.tree.setCurrentItem(page.tree.topLevelItem(0).child(3))
        page.coord_pick_btn.click()
        self.assertEqual(page.canvas.mode(), "coordinate")
        page.canvas.begin_selection(400, 200)
        self.assertEqual(page.canvas.mode(), None)
        element = page._elements[3]
        self.assertIn(str(element["coordinate_x"]), page.coord_label.text())
        self.assertIn("已拾取坐标", page.hint.text())

    def test_switching_element_cancels_mode(self):
        page, _ = self._loaded()
        page.tree.setCurrentItem(page.tree.topLevelItem(0).child(0))
        page.roi_pick_btn.click()
        page.tree.setCurrentItem(page.tree.topLevelItem(0).child(1))
        self.assertEqual(page.canvas.mode(), None)
        self.assertTrue(page.mode_hint.isHidden())

    def test_ratio_pick_requests_image_and_saves(self):
        from unittest.mock import patch

        page, http = self._loaded()
        page.tree.setCurrentItem(page.tree.topLevelItem(0).child(0))
        page.ratio_pick_btn.click()
        self.assertTrue(any(call[0] == "BYTES"
                            and call[1].endswith("/elements/el-1/image")
                            for call in http.calls))
        fake_dialog = type("_R", (), {
            "exec": lambda self: __import__("PySide6.QtWidgets",
                                            fromlist=["QDialog"]).QDialog.DialogCode.Accepted,
            "ratio": lambda self: (0.12, 0.34),
        })
        with patch("ui.dialogs.ratio_dialog.RatioDialog",
                   lambda *args, **kwargs: fake_dialog()):
            http.emit_bytes("/api/resource/elements/el-1/image", _png_bytes())
        puts = _writes(http, "PUT")
        self.assertTrue(puts, "Ratio 确定后应立即保存")
        payload = puts[-1][2]
        self.assertAlmostEqual(payload["ratio_x"], 0.12, places=3)
        self.assertAlmostEqual(payload["ratio_y"], 0.34, places=3)

    def test_ratio_pick_demo_blocked(self):
        from ui.views.scene_editor import SceneEditorPage

        page = SceneEditorPage(None)
        self.addCleanup(page.deleteLater)
        page.open_scene()
        page.tree.setCurrentItem(page.tree.topLevelItem(0).child(0))
        page.ratio_pick_btn.click()
        self.assertIn("演示模式", page.hint.text())

    def test_demo_mode_loads_sample(self):
        from ui.views.scene_editor import SceneEditorPage

        page = SceneEditorPage(None)
        self.addCleanup(page.deleteLater)
        page.open_scene("demo-scene-1", "主场景")
        self.assertEqual(page.tree.topLevelItem(0).childCount(), 12)
        self.assertIn("主场景", page.title.text())
        self.assertIn("演示模式", page.hint.text())

    def test_demo_mode_writes_blocked(self):
        from ui.views.scene_editor import SceneEditorPage

        page = SceneEditorPage(None)
        self.addCleanup(page.deleteLater)
        page.open_scene()
        page._on_save_scene_name()
        page._on_add_element()
        page._on_upload_base_file("D:/x.png")
        self.assertIn("演示模式", page.hint.text())


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class RatioDialogTest(unittest.TestCase):
    """Ratio 点选弹窗：点选换算、越界允许、确定前禁用。"""

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app

        cls.app = build_app(["test"])

    def _dialog(self):
        from PySide6.QtGui import QPixmap

        from ui.dialogs.ratio_dialog import RatioDialog

        pixmap = QPixmap()
        pixmap.loadFromData(_png_bytes(200, 100))
        dialog = RatioDialog(pixmap, (0.5, 0.5))
        self.addCleanup(dialog.deleteLater)
        dialog.area.resize(600, 420)
        dialog.area.set_pixmap(pixmap)
        return dialog

    def test_center_is_half(self):
        dialog = self._dialog()
        center = dialog.area.image_rect().center()
        ratio_x, ratio_y = dialog.area.ratio_at(center)
        self.assertAlmostEqual(ratio_x, 0.5, places=2)
        self.assertAlmostEqual(ratio_y, 0.5, places=2)

    def test_out_of_bounds_allowed(self):
        dialog = self._dialog()
        rect = dialog.area.image_rect()
        ratio_x, ratio_y = dialog.area.ratio_at(
            QPointF(rect.x() + rect.width() * 1.5,
                    rect.y() - rect.height() * 0.5))
        self.assertGreater(ratio_x, 1.0)
        self.assertLess(ratio_y, 0.0)

    def test_pick_enables_confirm_and_returns_ratio(self):
        dialog = self._dialog()
        self.assertFalse(dialog.ok_btn.isEnabled())
        self.assertFalse(dialog.picked())
        dialog.area.pick_at(dialog.area.image_rect().center())
        self.assertTrue(dialog.ok_btn.isEnabled())
        self.assertTrue(dialog.picked())
        ratio_x, ratio_y = dialog.ratio()
        self.assertAlmostEqual(ratio_x, 0.5, places=2)
        self.assertAlmostEqual(ratio_y, 0.5, places=2)

    def test_missing_image_disables_picking(self):
        from ui.dialogs.ratio_dialog import RatioDialog

        dialog = RatioDialog(None, (0.5, 0.5))
        self.addCleanup(dialog.deleteLater)
        dialog.area.resize(600, 420)
        dialog.area.set_pixmap(None)
        self.assertFalse(dialog.area.has_image())
        dialog.area.pick_at(QPointF(100, 100))
        self.assertFalse(dialog.picked())


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class SceneCanvasInteractionTest(unittest.TestCase):
    """画布交互模式：ROI 框选 / 坐标点选信号与模式切换。"""

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app

        cls.app = build_app(["test"])

    def _canvas(self):
        from ui.widgets.scene_canvas import SceneCanvas

        canvas = SceneCanvas()
        canvas.resize(800, 400)
        canvas.set_base_image(None)
        self.addCleanup(canvas.deleteLater)
        return canvas

    def test_roi_mode_emits_world_rect(self):
        canvas = self._canvas()
        received = []
        canvas.roi_selected.connect(lambda *args: received.append(args))
        canvas.set_mode("roi")
        self.assertEqual(canvas.mode(), "roi")
        canvas.begin_selection(100, 100)
        canvas.update_selection(300, 250)
        canvas.finish_selection(300, 250)
        self.assertEqual(canvas.mode(), None)
        self.assertEqual(len(received), 1)
        roi_x, roi_y, roi_w, roi_h = received[0]
        self.assertGreater(roi_w, 0)
        self.assertGreater(roi_h, 0)

    def test_coordinate_mode_emits_point(self):
        canvas = self._canvas()
        received = []
        canvas.coordinate_picked.connect(lambda x, y: received.append((x, y)))
        canvas.set_mode("coordinate")
        canvas.begin_selection(400, 200)
        self.assertEqual(canvas.mode(), None)
        self.assertEqual(len(received), 1)

    def test_tiny_roi_ignored(self):
        canvas = self._canvas()
        received = []
        canvas.roi_selected.connect(lambda *args: received.append(args))
        canvas.set_mode("roi")
        canvas.begin_selection(100, 100)
        canvas.finish_selection(100, 100)          # 原地松开 → 无有效区域
        self.assertEqual(received, [])

    def test_roi_preview_draws_without_crash(self):
        canvas = self._canvas()
        canvas.set_mode("roi")
        canvas.begin_selection(100, 100)
        canvas.update_selection(300, 250)
        canvas.grab()
        canvas.cancel_selection()
        canvas.set_mode(None)


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class SceneEditorEntryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ui.app import build_app

        cls.app = build_app(["test"])

    def _window(self):
        from ui.app import MainWindow

        window = MainWindow(demo=True)
        self.addCleanup(window.deleteLater)
        return window

    def test_open_scene_editor_changes_page(self):
        window = self._window()
        window.open_scene_editor("demo-scene-1", "主场景")
        self.assertIs(window.stack.currentWidget(), window.scene_editor)
        self.assertIn("主场景", window.scene_editor.title.text())

    def test_editor_back_returns_graph(self):
        """S2.3 起编辑器返回的是场景资源图（旧前端"← 返回场景图"）。"""
        window = self._window()
        window.open_scene_editor()
        window.scene_editor.back.emit()
        self.assertIs(window.stack.currentWidget(), window.scene_graph)

    def test_editor_registered_in_stack(self):
        window = self._window()
        self.assertIn(window.scene_editor, [window.stack.widget(i)
                                            for i in range(window.stack.count())])


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class SceneEditorPolishTest(unittest.TestCase):
    """2026-12-08 用户反馈：底图串台/识别卡住/右栏太小/按钮太胖。"""

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app

        cls.app = build_app(["test"])

    def _page(self):
        from ui.views.scene_editor import SceneEditorPage

        http = _FakeHttp()
        page = SceneEditorPage(http)
        page.resize(1200, 700)
        page.open_scene("scene-a", "主场景")
        http.emit_json("/api/resource/scenes/scene-a/elements",
                       {"elements": ELEMENTS})
        http.emit_bytes("/api/resource/scenes/scene-a/base_image", _png_bytes())
        http.calls.clear()
        self.addCleanup(page.deleteLater)
        return page, http

    @staticmethod
    def _png_bytes(width: int, height: int) -> bytes:
        from PySide6.QtCore import QBuffer, QByteArray
        from PySide6.QtGui import QColor, QImage

        image = QImage(width, height, QImage.Format.Format_RGB32)
        image.fill(QColor("#336699"))
        data = QByteArray()
        buffer = QBuffer(data)
        buffer.open(QBuffer.OpenModeFlag.WriteOnly)
        image.save(buffer, "PNG")
        buffer.close()
        return bytes(data)

    def test_other_scene_base_image_is_ignored(self):
        page, http = self._page()
        before_tag = page.base_tag.text()
        bigger = self._png_bytes(320, 180)
        http.emit_bytes("/api/resource/scenes/scene-b/base_image", bigger)
        self.assertEqual(page.base_tag.text(), before_tag,
                         "别的场景的底图不能刷到当前编辑器（用户看到的'不停换底图'）")
        http.emit_failed("/api/resource/scenes/scene-b/base_image", "404")
        self.assertTrue(page.canvas.has_base_image(), "迟到失败也不能清掉当前底图")

    def test_stale_scene_match_response_ignored(self):
        page, http = self._page()
        page.scene_match_result.setText("")
        http.emit_json("/api/resource/scenes/scene-b/match",
                       {"scene": "任务集会所", "score": 0.9})
        self.assertEqual(page.scene_match_result.text(), "",
                         "切换场景后旧场景的识别结果不应写进当前编辑器")
        self.assertTrue(page.scene_match_btn.isEnabled())

    def test_scene_match_inline_result_and_no_modal(self):
        from unittest.mock import patch

        page, _http = self._page()
        page._on_scene_match()
        self.assertFalse(page.scene_match_btn.isEnabled())
        with patch("PySide6.QtWidgets.QMessageBox.information",
                   side_effect=AssertionError("识别结果不能 modal")):
            _http.emit_json("/api/resource/scenes/scene-a/match",
                            {"ok": True, "scene_id": "scene-a",
                             "scene_name": "主场景", "recognized": "主场景",
                             "matched": True})
        self.assertIn("识别成功", page.scene_match_result.text())
        self.assertIn("主场景", page.scene_match_result.text())
        self.assertEqual(page.scene_match_state.text(), "识别成功")
        self.assertTrue(page.scene_match_btn.isEnabled())

    def test_scene_match_failure_shows_details_and_heatmap(self):
        """识别失败：人类可读原因 + 每个标志元素指标 + 热力图入口（不 modal）。"""
        page, http = self._page()
        page._on_scene_match()
        http.emit_json("/api/resource/scenes/scene-a/match", {
            "ok": True, "scene_id": "scene-a", "scene_name": "主场景",
            "recognized": "未知场景", "matched": False,
            "failure": {"reason": "template_below_threshold",
                        "symbols": [{"element_id": "el-1", "name": "返回",
                                     "type": 0, "match_type": 0,
                                     "heatmap_available": True, "hit": False,
                                     "max_score": 0.6234, "threshold": 0.85,
                                     "roi": [10, 20, 120, 60],
                                     "best_box": [30, 40, 90, 100],
                                     "reason": ""}]}})
        text = page.scene_match_result.text()
        self.assertEqual(page.scene_match_state.text(), "识别失败")
        self.assertIn("最高相似度 0.623", text)
        self.assertIn("阈值 0.850", text)
        self.assertIn("建议阈值", text)
        self.assertEqual(page.scene_heatmap_layout.count(), 1, "失败应有热力图入口")
        button = page.scene_heatmap_layout.itemAt(0).widget()
        button.click()
        self.assertTrue(any(call[0] == "BYTES"
                            and "match-heatmap/el-1" in call[1]
                            for call in http.calls))

    def test_scene_match_failure_without_symbols_human_readable(self):
        page, http = self._page()
        page._on_scene_match()
        http.emit_json("/api/resource/scenes/scene-a/match", {
            "ok": True, "scene_id": "scene-a", "scene_name": "主场景",
            "recognized": "未知场景", "matched": False,
            "failure": {"reason": "no_symbol", "symbols": []}})
        text = page.scene_match_result.text()
        self.assertIn("没有标志元素", text)
        self.assertEqual(page.scene_heatmap_layout.count(), 0)

    def test_toolbar_is_compact(self):
        from ui.resources.theme import px

        page, _http = self._page()
        self.assertEqual(page.set_base_btn.height(), px(28),
                         "工具栏按钮统一 28px（此前 38~40px 太高）")
        self.assertEqual(page.add_element_btn.height(), px(28))
        self.assertEqual(page.base_tag.height(), px(22))
        self.assertEqual(page.tree_count.height(), px(22))

    def test_right_panel_wider_and_compact_buttons(self):
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QFrame, QFormLayout

        from ui.resources.theme import px

        page, _http = self._page()
        panels = [widget for widget in page.findChildren(QFrame)
                  if widget.objectName() == "Panel"]
        self.assertTrue(any(panel.width() == px(360) for panel in panels),
                        "右侧面板要 360px（原 320 太挤）")
        self.assertEqual(page.roi_pick_btn.height(), px(26))
        self.assertEqual(page.match_btn.height(), px(26))
        self.assertEqual(page.save_element_btn.height(), px(26))
        forms = page.findChildren(QFormLayout)
        self.assertTrue(forms)
        for form in forms:
            alignment = form.labelAlignment()
            self.assertTrue(
                bool(int(alignment) & int(Qt.AlignmentFlag.AlignLeft)),
                "属性表单标签要左对齐")


if __name__ == "__main__":
    unittest.main(verbosity=2)
