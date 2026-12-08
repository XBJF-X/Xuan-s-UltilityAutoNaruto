# -*- coding: utf-8 -*-
"""回归：场景资源管理器（M7 S2.1d，对齐旧前端 ResourceManager.vue）。

基线：`docs/m7-resource-parity.md` §5。本脚本钉住管理器行为：
* 顶部状态标签 / 批量刷新 / 新增场景；
* 左侧场景搜索 + 场景列表（名称 + 元素数）；
* 右侧：空态 / 场景标题+元素数 / 重命名 / 删除；
* 元素列表：分页 10 条/页、8 列（名称/类型/匹配/阈值/比例/ROI/点击坐标/操作）、
  行内「编辑」「删除」；新增/编辑走 `ElementDialog` 全字段弹窗；
* 底部「场景跳转边管理」：源→目标 + 添加跳转 + 边表格删除；
* 写操作回执后刷新并保持选中；演示模式拦截写操作。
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


PAYLOAD = {
    "scenes": [
        {"id": "scene-a", "name": "主场景",
         "elements": [_element(i, f"元素{i}") for i in range(1, 13)]},
        {"id": "scene-b", "name": "任务集会所",
         "elements": [_element(21, "领取", threshold=0.82)]},
        {"id": "scene-c", "name": "忍界指引", "elements": []},
    ]
}

EDGES = [
    {"id": "edge-1", "source_scene_id": "scene-a", "target_scene_id": "scene-b"},
    {"id": "edge-2", "source_scene_id": "scene-b", "target_scene_id": "scene-c"},
]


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

    def get_bytes(self, path, timeout=None):
        self.calls.append(("BYTES", path))

    def emit_json(self, path, data):
        self._signals.json_ready.emit(path, data)

    def emit_failed(self, path, message):
        self._signals.failed.emit(path, message)


def _writes(http, method):
    return [call for call in http.calls if call[0] == method]


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class ResourceManagerLoadTest(unittest.TestCase):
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
        http.emit_json("/api/resource/edges", {"edges": EDGES})
        http.calls.clear()
        return page, http

    # ---- 顶部/加载 ----
    def test_refresh_requests_full_and_edges(self):
        http = _FakeHttp()
        page = self._page(http)
        page.refresh()
        self.assertEqual(http.calls[0], ("GET", "/api/resource/full"))
        self.assertIn(("GET", "/api/resource/edges"), http.calls)
        self.assertIn("加载中", page.status_label.text())
        self.assertFalse(page.batch_refresh_btn.isEnabled())

    def test_status_label_counts(self):
        page, _ = self._loaded()
        self.assertIn("已加载 3 个场景", page.status_label.text())
        self.assertIn("13 个元素", page.status_label.text())

    def test_scene_list_shows_counts(self):
        page, _ = self._loaded()
        self.assertEqual(page.scene_list.count(), 3)
        self.assertIn("主场景", page.scene_list.item(0).text())
        self.assertIn("12", page.scene_list.item(0).text())
        self.assertIn("0", page.scene_list.item(2).text())

    # ---- 空态/选中 ----
    def test_initial_empty_state(self):
        page, _ = self._loaded()
        self.assertTrue(page.content.isHidden(), "未选中场景时内容区应隐藏")
        self.assertFalse(page.empty_label.isHidden())
        self.assertIn("请选择", page.empty_label.text())

    def test_select_scene_shows_panel(self):
        page, _ = self._loaded()
        page.scene_list.setCurrentRow(0)
        self.assertFalse(page.content.isHidden())
        self.assertTrue(page.empty_label.isHidden())
        self.assertEqual(page.scene_title.text(), "主场景")
        self.assertIn("12 个元素", page.scene_count.text())

    # ---- 分页 ----
    def test_pagination_page_size_10(self):
        page, _ = self._loaded()
        page.scene_list.setCurrentRow(0)
        self.assertEqual(page.element_table.rowCount(), 10)
        self.assertIn("第 1/2 页", page.page_label.text())
        self.assertFalse(page.prev_page_btn.isEnabled())
        self.assertTrue(page.next_page_btn.isEnabled())
        page.next_page_btn.click()
        self.assertEqual(page.element_table.rowCount(), 2)
        self.assertIn("第 2/2 页", page.page_label.text())
        page.prev_page_btn.click()
        self.assertEqual(page.element_table.rowCount(), 10)
        self.assertFalse(page.prev_page_btn.isEnabled())

    def test_scene_switch_resets_page(self):
        page, _ = self._loaded()
        page.scene_list.setCurrentRow(0)
        page.next_page_btn.click()
        page.scene_list.setCurrentRow(1)
        self.assertEqual(page.element_table.rowCount(), 1)
        self.assertIn("第 1/1 页", page.page_label.text())

    # ---- 表格列 ----
    def test_element_columns_rendered(self):
        page, http = self._loaded()
        page.scene_list.setCurrentRow(1)          # scene-b：1 个元素
        self.assertEqual(page.element_table.columnCount(), 8)
        self.assertEqual(page.element_table.item(0, 0).text(), "领取")
        # 表格用短标签（完整名称在 tooltip），避免横向滚动把「操作」列挤出去
        self.assertEqual(page.element_table.item(0, 1).text(), "图像")
        self.assertIn("图像匹配", page.element_table.item(0, 1).toolTip())
        self.assertEqual(page.element_table.item(0, 2).text(), "模板")
        self.assertEqual(page.element_table.item(0, 3).text(), "0.82")
        self.assertEqual(page.element_table.item(0, 4).text(), "0.5, 0.5")
        self.assertEqual(page.element_table.item(0, 5).text(), "0 0 1600 900")
        self.assertEqual(page.element_table.item(0, 6).text(), "0 0")
        self.assertIsNotNone(page.element_table.cellWidget(0, 7), "操作列要有按钮")

    # ---- 搜索/空库/失败 ----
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
        http.emit_json("/api/resource/edges", {"edges": []})
        self.assertIn("暂无场景", page.hint.text())

    def test_failed_load_shows_error(self):
        http = _FakeHttp()
        page = self._page(http)
        page.refresh()
        http.emit_failed("/api/resource/full", "连接超时")
        self.assertIn("加载失败", page.status_label.text())
        self.assertTrue(page.batch_refresh_btn.isEnabled())
        self.assertIn("连接超时", page.hint.text())

    def test_demo_mode_loads_sample(self):
        page = self._page(None)
        page.refresh()
        self.assertEqual(page.scene_list.count(), 3)
        self.assertEqual(page.edge_table.rowCount(), 2)
        self.assertIn("演示模式", page.hint.text())

    # ---- 跳转边列表 ----
    def test_edges_rendered_with_scene_names(self):
        page, _ = self._loaded()
        self.assertEqual(page.edge_table.rowCount(), 2)
        self.assertEqual(page.edge_table.item(0, 0).text(), "主场景")
        self.assertEqual(page.edge_table.item(0, 1).text(), "任务集会所")
        self.assertIsNotNone(page.edge_table.cellWidget(0, 2))

    def test_edges_combo_populated(self):
        page, _ = self._loaded()
        self.assertEqual(page.edge_source.count(), 3)
        self.assertEqual(page.edge_target.count(), 3)
        self.assertEqual(page.edge_source.currentText(), "主场景")

    def test_edges_panel_toggle(self):
        page, _ = self._loaded()
        self.assertTrue(page.edges_body.isHidden())
        page.edges_toggle_btn.click()
        self.assertFalse(page.edges_body.isHidden())
        page.edges_toggle_btn.click()
        self.assertTrue(page.edges_body.isHidden())


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class ResourceManagerEditTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ui.app import build_app

        cls.app = build_app(["test"])

    def _loaded(self):
        from ui.views.resource_page import ResourcePage

        http = _FakeHttp()
        page = ResourcePage(http)
        self.addCleanup(page.deleteLater)
        page.refresh()
        http.emit_json("/api/resource/full", PAYLOAD)
        http.emit_json("/api/resource/edges", {"edges": EDGES})
        page.scene_list.setCurrentRow(0)
        http.calls.clear()
        return page, http

    class _FakeElementDialog:
        _payload = {
            "name": "新元素", "symbol": False, "element_type": 0,
            "match_type": 0, "threshold": 0.8, "ratio_x": 0.5,
            "ratio_y": 0.5, "roi_x": 0, "roi_y": 0, "roi_width": 1600,
            "roi_height": 900, "ocr_min_score": 0.6,
            "coordinate_x": 0, "coordinate_y": 0,
        }
        _scene = "scene-a"

        def __init__(self, *_args, **_kwargs):
            pass

        def exec(self):
            from PySide6.QtWidgets import QDialog

            return QDialog.DialogCode.Accepted

        def payload(self):
            return dict(self._payload)

        def scene_id(self):
            return self._scene

    def _fake_dialog(self, **overrides):
        return type("_D", (self._FakeElementDialog,), overrides)

    # ---- 场景 ----
    def test_add_scene(self):
        from unittest.mock import patch

        page, http = self._loaded()
        with patch("ui.views.resource_page.QInputDialog.getText",
                   return_value=("新场景", True)):
            page._on_add_scene()
        posts = _writes(http, "POST")
        self.assertEqual(len(posts), 1)
        self.assertTrue(posts[0][1].endswith("/api/resource/scenes"))
        self.assertEqual(posts[0][2], {"name": "新场景"})

    def test_add_scene_cancel(self):
        from unittest.mock import patch

        page, http = self._loaded()
        with patch("ui.views.resource_page.QInputDialog.getText",
                   return_value=("", False)):
            page._on_add_scene()
        self.assertEqual(_writes(http, "POST"), [])

    def test_rename_scene(self):
        from unittest.mock import patch

        page, http = self._loaded()
        page.scene_list.setCurrentRow(1)
        with patch("ui.views.resource_page.QInputDialog.getText",
                   return_value=("新名字", True)):
            page._on_rename_scene()
        puts = _writes(http, "PUT")
        self.assertEqual(len(puts), 1)
        self.assertEqual(puts[0][1], "/api/resource/scenes/scene-b")
        self.assertEqual(puts[0][2], {"name": "新名字"})

    def test_delete_scene_requires_confirm(self):
        from unittest.mock import patch

        from PySide6.QtWidgets import QMessageBox

        page, http = self._loaded()
        with patch("ui.views.resource_page.QMessageBox.question",
                   return_value=QMessageBox.StandardButton.No):
            page._on_delete_scene()
        self.assertEqual(_writes(http, "DELETE"), [])

    def test_delete_scene_confirmed(self):
        from unittest.mock import patch

        from PySide6.QtWidgets import QMessageBox

        page, http = self._loaded()
        with patch("ui.views.resource_page.QMessageBox.question",
                   return_value=QMessageBox.StandardButton.Yes):
            page._on_delete_scene()
        deletes = _writes(http, "DELETE")
        self.assertEqual(len(deletes), 1)
        self.assertEqual(deletes[0][1], "/api/resource/scenes/scene-a")

    # ---- 元素 ----
    def test_add_element(self):
        from unittest.mock import patch

        page, http = self._loaded()
        with patch("ui.views.resource_page.ElementDialog",
                   self._fake_dialog()):
            page._on_add_element()
        posts = _writes(http, "POST")
        self.assertEqual(len(posts), 1)
        self.assertTrue(posts[0][1].endswith("/api/resource/elements"))
        payload = posts[0][2]
        self.assertEqual(payload["scene_id"], "scene-a")
        self.assertEqual(payload["name"], "新元素")
        self.assertIn("roi_width", payload)
        self.assertIn("coordinate_x", payload)

    def test_edit_element_sends_payload(self):
        from unittest.mock import patch

        page, http = self._loaded()
        element = page.edition_elements()[0]
        overrides = {"_payload": dict(self._FakeElementDialog._payload,
                                      name="改名后", threshold=0.95)}
        with patch("ui.views.resource_page.ElementDialog",
                   self._fake_dialog(**overrides)):
            page._on_edit_element(element)
        puts = _writes(http, "PUT")
        self.assertEqual(len(puts), 1)
        self.assertEqual(puts[0][1], f"/api/resource/elements/{element['id']}")
        self.assertEqual(puts[0][2]["name"], "改名后")
        self.assertAlmostEqual(puts[0][2]["threshold"], 0.95)

    def test_delete_element_confirmed(self):
        from unittest.mock import patch

        from PySide6.QtWidgets import QMessageBox

        page, http = self._loaded()
        element = page.edition_elements()[0]
        with patch("ui.views.resource_page.QMessageBox.question",
                   return_value=QMessageBox.StandardButton.Yes):
            page._on_delete_element(element)
        deletes = _writes(http, "DELETE")
        self.assertEqual(len(deletes), 1)
        self.assertEqual(deletes[0][1], f"/api/resource/elements/{element['id']}")

    def test_delete_element_cancel(self):
        from unittest.mock import patch

        from PySide6.QtWidgets import QMessageBox

        page, http = self._loaded()
        with patch("ui.views.resource_page.QMessageBox.question",
                   return_value=QMessageBox.StandardButton.No):
            page._on_delete_element(page.edition_elements()[0])
        self.assertEqual(_writes(http, "DELETE"), [])

    # ---- 跳转边 ----
    def test_add_edge(self):
        page, http = self._loaded()
        page.edge_source.setCurrentIndex(2)      # scene-c → scene-a（新边）
        page.edge_target.setCurrentIndex(0)
        page._on_add_edge()
        posts = _writes(http, "POST")
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0][1], "/api/resource/edges")
        self.assertEqual(posts[0][2], {"source_scene_id": "scene-c",
                                       "target_scene_id": "scene-a"})

    def test_add_edge_same_scene_warns(self):
        page, http = self._loaded()
        page.edge_source.setCurrentIndex(0)
        page.edge_target.setCurrentIndex(0)
        page._on_add_edge()
        self.assertEqual(_writes(http, "POST"), [])
        self.assertIn("不能相同", page.hint.text())

    def test_add_edge_duplicate_warns(self):
        page, http = self._loaded()
        page.edge_source.setCurrentIndex(0)      # a→b 已存在
        page.edge_target.setCurrentIndex(1)
        page._on_add_edge()
        self.assertEqual(_writes(http, "POST"), [])
        self.assertIn("已存在", page.hint.text())

    def test_delete_edge_uses_body(self):
        from unittest.mock import patch

        from PySide6.QtWidgets import QMessageBox

        page, http = self._loaded()
        page._toggle_edges()
        edge = page._edges[0]
        with patch("ui.views.resource_page.QMessageBox.question",
                   return_value=QMessageBox.StandardButton.Yes):
            page._on_delete_edge(edge)
        calls = _writes(http, "DELETE_BODY")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1], "/api/resource/edges")
        self.assertEqual(calls[0][2], {"source_scene_id": "scene-a",
                                       "target_scene_id": "scene-b"})

    # ---- 写回执刷新 ----
    def test_write_receipt_refreshes(self):
        page, http = self._loaded()
        http.emit_json("/api/resource/scenes/scene-a", {"ok": True})
        self.assertIn("场景已保存", page.hint.text())
        self.assertTrue(any(call[0] == "GET" and call[1].endswith("/resource/full")
                            for call in http.calls))

    def test_element_write_failure_hint(self):
        page, http = self._loaded()
        http.emit_json("/api/resource/elements/el-1", {"detail": "同名元素已存在"})
        self.assertIn("失败", page.hint.text())

    def test_demo_mode_writes_blocked(self):
        from ui.views.resource_page import ResourcePage

        page = ResourcePage(None)
        self.addCleanup(page.deleteLater)
        page.refresh()
        page._on_add_scene()
        page._on_add_element()
        page._on_add_edge()
        self.assertIn("演示模式", page.hint.text())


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


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class ResourceEntryTest(unittest.TestCase):
    """顶栏「场景资源」按钮必须能打开资源管理器页。"""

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
        self.assertEqual(window.resource_page.scene_list.count(), 3,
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
