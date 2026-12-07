# -*- coding: utf-8 -*-
"""回归：场景资源只读浏览页（M7 S2.1 第一切片，统一待办 U3）。

背景：M7 资源子系统原本在 Qt 界面里**完全打不开**（顶栏「场景资源」按钮的
`graph` 信号没接线，旧版靠 WebView2 子窗口）。本切片先落只读浏览：

* `GET /api/resource/full` → 场景列表（名称 + 元素数）+ 元素表；
* 选场景 → `GET /api/resource/scenes/{id}/base_image`，选元素 →
  `GET /api/resource/elements/{id}/image`（都是原始 PNG 字节，走 bytes_ready）；
* 右侧显示元素属性（类型/匹配/阈值/坐标/符号/OCR 最低分）；
* 只读不写，不会误改数据库。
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
    from PySide6.QtCore import QObject, Signal

    import PySide6.QtWidgets  # noqa: F401

    _HAS_QT = True
except Exception:                                   # pragma: no cover
    _HAS_QT = False


def _png_bytes(width: int = 32, height: int = 18) -> bytes:
    """生成一张合法 PNG（用 Qt 画，避免依赖 cv2/PIL）。"""
    from PySide6.QtCore import QBuffer, QByteArray
    from PySide6.QtGui import QColor, QImage

    image = QImage(width, height, QImage.Format.Format_RGB32)
    image.fill(QColor("#4a9eff"))
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QBuffer.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")
    buffer.close()
    return bytes(data)


PAYLOAD = {
    "scenes": [
        {
            "id": "scene-a",
            "name": "主场景",
            "elements": [
                {"id": "el-a1", "name": "返回", "element_type": 0, "match_type": 0,
                 "threshold": 0.85, "symbol": "返回", "ratio_x": 0.05, "ratio_y": 0.06,
                 "ocr_min_score": None},
                {"id": "el-a2", "name": "体力数值", "element_type": 2, "match_type": 0,
                 "threshold": 0.0, "symbol": "体力", "ratio_x": 0.86, "ratio_y": 0.12,
                 "ocr_min_score": 0.6},
            ],
        },
        {
            "id": "scene-b",
            "name": "任务集会所",
            "elements": [
                {"id": "el-b1", "name": "领取", "element_type": 1, "match_type": 1,
                 "threshold": 0.82, "symbol": "领取", "ratio_x": 0.7, "ratio_y": 0.6,
                 "ocr_min_score": None},
            ],
        },
    ]
}


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class _FakeSignals(QObject):
    json_ready = Signal(str, object)
    bytes_ready = Signal(str, bytes)
    failed = Signal(str, str)


class _FakeHttp:
    """只记录请求；响应手动 emit（不依赖真实后端）。"""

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

    def get_bytes(self, path, timeout=None):
        self.calls.append(("BYTES", path))

    def emit_json(self, path, data):
        self._signals.json_ready.emit(path, data)

    def emit_bytes(self, path, data):
        self._signals.bytes_ready.emit(path, data)

    def emit_failed(self, path, message):
        self._signals.failed.emit(path, message)


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class ResourcePageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ui.app import build_app

        cls.app = build_app(["test"])

    def _page(self, http=None):
        from ui.views.resource_page import ResourcePage

        page = ResourcePage(http)
        self.addCleanup(page.deleteLater)
        return page

    def _loaded(self):
        http = _FakeHttp()
        page = self._page(http)
        page.refresh()
        http.emit_json("/api/resource/full", PAYLOAD)
        return page, http

    # ---- 加载 ----
    def test_refresh_requests_full(self):
        http = _FakeHttp()
        page = self._page(http)
        page.refresh()
        self.assertEqual(http.calls[0], ("GET", "/api/resource/full"))
        self.assertIn("正在读取", page.hint.text())

    def test_full_payload_fills_scene_list_and_counts(self):
        page, http = self._loaded()
        self.assertEqual(page.scene_list.count(), 2)
        self.assertIn("2 个场景", page.count.text())
        self.assertIn("3 个元素", page.count.text())
        # 第一个场景自动选中 → 请求底图 + 填元素表
        self.assertEqual(page.element_table.rowCount(), 2)
        self.assertTrue(any(call[0] == "BYTES" and "scene-a/base_image" in call[1]
                            for call in http.calls))

    def test_scene_switch_requests_base_image_and_updates_table(self):
        page, http = self._loaded()
        page.scene_list.setCurrentRow(1)
        self.assertEqual(page.element_table.rowCount(), 1)
        self.assertTrue(any("scene-b/base_image" in call[1] for call in http.calls))

    def test_element_types_and_thresholds_rendered(self):
        page, _ = self._loaded()
        self.assertEqual(page.element_table.item(0, 1).text(), "图像")
        self.assertEqual(page.element_table.item(1, 1).text(), "OCR区域")
        self.assertEqual(page.element_table.item(0, 2).text(), "模板")
        self.assertEqual(page.element_table.item(0, 3).text(), "0.85")

    def test_scene_base_image_becomes_pixmap(self):
        page, http = self._loaded()
        http.emit_bytes("/api/resource/scenes/scene-a/base_image", _png_bytes())
        self.assertFalse(page.scene_image.pixmap().isNull())

    def test_select_element_requests_image_and_props(self):
        page, http = self._loaded()
        page.element_table.selectRow(1)          # 体力数值（OCR 区域）
        self.assertTrue(any("elements/el-a2/image" in call[1] for call in http.calls))
        self.assertEqual(page._prop_values["名称"].text(), "体力数值")
        self.assertEqual(page._prop_values["类型"].text(), "OCR区域")
        self.assertEqual(page._prop_values["OCR最低分"].text(), "0.6")
        self.assertIn("0.860", page._prop_values["坐标"].text())
        http.emit_bytes("/api/resource/elements/el-a2/image", _png_bytes())
        self.assertFalse(page.element_image.pixmap().isNull())

    def test_sift_match_mapping(self):
        page, _ = self._loaded()
        page.scene_list.setCurrentRow(1)
        self.assertEqual(page.element_table.item(0, 2).text(), "SIFT")
        self.assertEqual(page.element_table.item(0, 1).text(), "坐标")

    def test_missing_element_image_shows_hint(self):
        page, http = self._loaded()
        page.element_table.selectRow(0)
        http.emit_failed("/api/resource/elements/el-a1/image", "404 该元素没有图像")
        self.assertIn("没有图像", page.element_image.text())

    def test_missing_base_image_shows_hint(self):
        page, http = self._loaded()
        http.emit_failed("/api/resource/scenes/scene-a/base_image", "404")
        self.assertIn("底图", page.scene_image.text())

    def test_search_filters_scene_list(self):
        page, _ = self._loaded()
        page.search.setText("任务")
        self.assertTrue(page.scene_list.item(1).isHidden() is False)
        self.assertTrue(page.scene_list.item(0).isHidden())
        page.search.setText("")
        self.assertFalse(page.scene_list.item(0).isHidden())

    def test_empty_library_hint(self):
        http = _FakeHttp()
        page = self._page(http)
        page.refresh()
        http.emit_json("/api/resource/full", {"scenes": []})
        self.assertIn("资源库为空", page.hint.text())
        self.assertEqual(page.element_table.rowCount(), 0)

    def test_failed_full_reenables_refresh_button(self):
        http = _FakeHttp()
        page = self._page(http)
        page.refresh()
        self.assertFalse(page.refresh_btn.isEnabled())
        http.emit_failed("/api/resource/full", "连接超时")
        self.assertTrue(page.refresh_btn.isEnabled())
        self.assertIn("连接超时", page.hint.text())

    def test_demo_mode_uses_sample_data(self):
        page = self._page(None)
        page.refresh()
        self.assertEqual(page.scene_list.count(), 2)
        self.assertIn("演示模式", page.hint.text())

    def test_attach_http_connects_later(self):
        page = self._page(None)
        http = _FakeHttp()
        page.attach_http(http)
        page.refresh()
        self.assertEqual(http.calls[0], ("GET", "/api/resource/full"))
        http.emit_json("/api/resource/full", PAYLOAD)
        self.assertEqual(page.scene_list.count(), 2)

    def test_scene_id_stored_for_navigation(self):
        from ui.views.resource_page import SCENE_ID_ROLE

        page, _ = self._loaded()
        self.assertEqual(page.scene_list.item(0).data(SCENE_ID_ROLE), "scene-a")


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class ResourceEntryTest(unittest.TestCase):
    """顶栏「场景资源」按钮（graph 信号）必须能打开资源页。"""

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app

        cls.app = build_app(["test"])

    def _window(self):
        from ui.app import MainWindow

        window = MainWindow(demo=True)
        self.addCleanup(window.deleteLater)
        return window

    def test_topbar_graph_signal_opens_resource_page(self):
        window = self._window()
        window.topbar.graph.emit()
        self.assertIs(window.stack.currentWidget(), window.resource_page)
        self.assertEqual(window.resource_page.scene_list.count(), 2,
                         "演示模式直接加载示例数据")

    def test_back_returns_home(self):
        window = self._window()
        window.open_resource()
        window.resource_page.back.emit()
        self.assertIs(window.stack.currentWidget(), window._home)

    def test_resource_page_registered_in_stack(self):
        window = self._window()
        self.assertIn(window.resource_page, [window.stack.widget(i)
                                             for i in range(window.stack.count())])


if __name__ == "__main__":
    unittest.main(verbosity=2)
