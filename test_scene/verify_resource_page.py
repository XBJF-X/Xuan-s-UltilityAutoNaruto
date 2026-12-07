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

    def post(self, path, payload=None, timeout=None):
        self.calls.append(("POST", path, payload))

    def put(self, path, payload=None, timeout=None):
        self.calls.append(("PUT", path, payload))

    def delete(self, path, timeout=None):
        self.calls.append(("DELETE", path))

    def post_file(self, path, file_path, field="file", timeout=None):
        self.calls.append(("POST_FILE", path, file_path))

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
        self.assertEqual(page.name_edit.text(), "体力数值")
        self.assertEqual(page._prop_values["类型"].text(), "OCR区域")
        self.assertAlmostEqual(page.ocr_spin.value(), 0.6, places=3)
        self.assertAlmostEqual(page.ratio_x_spin.value(), 0.86, places=3)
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
class ResourceEditTest(unittest.TestCase):
    """S2.1b：场景/元素写操作（改名/改参数/换图/删除）的请求接线。"""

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
        return page, http

    def _writes(self, http, method):
        return [call for call in http.calls if call[0] == method]

    # ---- 场景 ----
    def test_add_scene(self):
        from unittest.mock import patch

        page, http = self._loaded()
        with patch("ui.views.resource_page.QInputDialog.getText",
                   return_value=("新场景", True)):
            page._on_add_scene()
        posts = self._writes(http, "POST")
        self.assertEqual(len(posts), 1)
        self.assertTrue(posts[0][1].endswith("/api/resource/scenes"))
        self.assertEqual(posts[0][2], {"name": "新场景"})

    def test_add_scene_cancel_does_nothing(self):
        from unittest.mock import patch

        page, http = self._loaded()
        with patch("ui.views.resource_page.QInputDialog.getText",
                   return_value=("", False)):
            page._on_add_scene()
        self.assertEqual(self._writes(http, "POST"), [])

    def test_rename_scene(self):
        from unittest.mock import patch

        page, http = self._loaded()
        with patch("ui.views.resource_page.QInputDialog.getText",
                   return_value=("新名字", True)):
            page._on_rename_scene()
        puts = self._writes(http, "PUT")
        self.assertEqual(len(puts), 1)
        self.assertEqual(puts[0][1], "/api/resource/scenes/scene-a")
        self.assertEqual(puts[0][2], {"name": "新名字"})

    def test_delete_scene_requires_confirm(self):
        from unittest.mock import patch

        page, http = self._loaded()
        with patch("ui.views.resource_page.QMessageBox.question",
                   return_value=__import__("PySide6.QtWidgets",
                                           fromlist=["QMessageBox"]).QMessageBox.StandardButton.No):
            page._on_delete_scene()
        self.assertEqual(self._writes(http, "DELETE"), [], "取消确认不能删")

    def test_delete_scene_confirmed(self):
        from unittest.mock import patch

        from PySide6.QtWidgets import QMessageBox

        page, http = self._loaded()
        with patch("ui.views.resource_page.QMessageBox.question",
                   return_value=QMessageBox.StandardButton.Yes):
            page._on_delete_scene()
        deletes = self._writes(http, "DELETE")
        self.assertEqual(len(deletes), 1)
        self.assertEqual(deletes[0][1], "/api/resource/scenes/scene-a")

    # ---- 元素 ----
    def test_save_element_sends_editor_values(self):
        page, http = self._loaded()
        page.element_table.selectRow(0)
        page.name_edit.setText("返回按钮")
        page.threshold_spin.setValue(0.91)
        page.ratio_x_spin.setValue(0.123)
        page.roi_w_spin.setValue(800)
        page._on_save_element()
        puts = self._writes(http, "PUT")
        self.assertEqual(len(puts), 1)
        path, payload = puts[0][1], puts[0][2]
        self.assertEqual(path, "/api/resource/elements/el-a1")
        self.assertEqual(payload["name"], "返回按钮")
        self.assertAlmostEqual(payload["threshold"], 0.91, places=3)
        self.assertAlmostEqual(payload["ratio_x"], 0.123, places=3)
        self.assertEqual(payload["roi_width"], 800)
        self.assertIsInstance(payload["symbol"], bool)

    def test_save_element_rejects_empty_name(self):
        page, http = self._loaded()
        page.element_table.selectRow(0)
        page.name_edit.setText("   ")
        page._on_save_element()
        self.assertEqual(self._writes(http, "PUT"), [])
        self.assertIn("不能为空", page.hint.text())

    def test_save_element_without_selection_hints(self):
        page, http = self._loaded()
        page._on_save_element()
        self.assertEqual(self._writes(http, "PUT"), [])
        self.assertIn("先选中", page.hint.text())

    def test_replace_image_uploads_file(self):
        from unittest.mock import patch

        page, http = self._loaded()
        page.element_table.selectRow(0)
        with patch("ui.views.resource_page.QFileDialog.getOpenFileName",
                   return_value=("D:/tmp/element.png", "PNG")):
            page._on_replace_image()
        uploads = self._writes(http, "POST_FILE")
        self.assertEqual(len(uploads), 1)
        self.assertEqual(uploads[0][1], "/api/resource/elements/el-a1/image")
        self.assertEqual(uploads[0][2], "D:/tmp/element.png")

    def test_replace_image_cancel_does_nothing(self):
        from unittest.mock import patch

        page, http = self._loaded()
        page.element_table.selectRow(0)
        with patch("ui.views.resource_page.QFileDialog.getOpenFileName",
                   return_value=("", "")):
            page._on_replace_image()
        self.assertEqual(self._writes(http, "POST_FILE"), [])

    def test_delete_element_confirmed(self):
        from unittest.mock import patch

        from PySide6.QtWidgets import QMessageBox

        page, http = self._loaded()
        page.element_table.selectRow(1)
        with patch("ui.views.resource_page.QMessageBox.question",
                   return_value=QMessageBox.StandardButton.Yes):
            page._on_delete_element()
        deletes = self._writes(http, "DELETE")
        self.assertEqual(len(deletes), 1)
        self.assertEqual(deletes[0][1], "/api/resource/elements/el-a2")

    # ---- 写回执 ----
    def test_write_receipt_refreshes_and_keeps_selection(self):
        page, http = self._loaded()
        page.element_table.selectRow(1)
        http.calls.clear()
        http.emit_json("/api/resource/scenes/scene-a", {"ok": True})
        self.assertIn("场景已更新", page.hint.text())
        self.assertTrue(any(call[0] == "GET" and call[1].endswith("/resource/full")
                            for call in http.calls), "写成功后要重新拉全量")

    def test_element_write_failure_shows_hint(self):
        page, http = self._loaded()
        page.element_table.selectRow(0)
        http.emit_json("/api/resource/elements/el-a1",
                       {"detail": "同名元素已存在"})
        self.assertIn("失败", page.hint.text())

    def test_demo_mode_writes_are_blocked(self):
        from ui.views.resource_page import ResourcePage

        page = ResourcePage(None)
        self.addCleanup(page.deleteLater)
        page.refresh()
        page._on_add_scene()
        page._on_save_element()
        page._on_add_element()
        page._on_replace_base_image()
        self.assertIn("演示模式", page.hint.text())


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class ElementCreateDialogTest(unittest.TestCase):
    """S2.1c：新增元素对话框（字段/校验/可选图片）。"""

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app

        cls.app = build_app(["test"])

    def _dialog(self):
        from ui.dialogs.element_create import ElementCreateDialog

        dialog = ElementCreateDialog("主场景")
        self.addCleanup(dialog.deleteLater)
        return dialog

    def test_default_payload(self):
        dialog = self._dialog()
        payload = dialog.payload()
        self.assertEqual(payload["element_type"], 0)
        self.assertEqual(payload["match_type"], 0)
        self.assertAlmostEqual(payload["ratio_x"], 0.5, places=3)
        self.assertAlmostEqual(payload["ratio_y"], 0.5, places=3)
        self.assertEqual(dialog.image_path(), "")

    def test_payload_reflects_controls(self):
        dialog = self._dialog()
        dialog.name_edit.setText("  新元素  ")
        dialog.type_box.setCurrentIndex(2)
        dialog.match_box.setCurrentIndex(1)
        dialog.ratio_x.setValue(0.25)
        payload = dialog.payload()
        self.assertEqual(payload["name"], "新元素")
        self.assertEqual(payload["element_type"], 2)
        self.assertEqual(payload["match_type"], 1)
        self.assertAlmostEqual(payload["ratio_x"], 0.25, places=3)

    def test_empty_name_blocks_accept(self):
        dialog = self._dialog()
        dialog._on_accept()
        self.assertEqual(dialog.result(), 0, "空名称不能关闭对话框")
        self.assertIn("不能为空", dialog.hint.text())

    def test_browse_image_sets_path(self):
        from unittest.mock import patch

        dialog = self._dialog()
        with patch("ui.dialogs.element_create.QFileDialog.getOpenFileName",
                   return_value=("D:/tmp/e.png", "PNG")):
            dialog._browse_image()
        self.assertEqual(dialog.image_path(), "D:/tmp/e.png")
        self.assertEqual(dialog.image_edit.text(), "D:/tmp/e.png")


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class ResourceAddElementTest(unittest.TestCase):
    """S2.1c：资源页「新增元素」「更换底图」两步流程。"""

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
        http.calls.clear()
        return page, http

    class _FakeDialog:
        _payload = {"name": "新元素", "element_type": 0, "match_type": 0,
                    "ratio_x": 0.5, "ratio_y": 0.5}
        _image = ""

        def __init__(self, *_args, **_kwargs):
            pass

        def exec(self):
            from PySide6.QtWidgets import QDialog

            return QDialog.DialogCode.Accepted

        def payload(self):
            return dict(self._payload)

        def image_path(self):
            return self._image

    def _add_element(self, page, *, image=""):
        from unittest.mock import patch

        fake = type("_D", (self._FakeDialog,), {"_image": image})
        with patch("ui.dialogs.element_create.ElementCreateDialog", fake):
            page._on_add_element()

    def test_add_element_without_image_posts_and_refreshes(self):
        page, http = self._loaded()
        self._add_element(page)
        posts = [call for call in http.calls if call[0] == "POST"]
        self.assertEqual(len(posts), 1)
        self.assertTrue(posts[0][1].endswith("/api/resource/elements"))
        self.assertEqual(posts[0][2]["scene_id"], "scene-a")
        self.assertEqual(posts[0][2]["name"], "新元素")
        http.emit_json("/api/resource/elements",
                       {"element": {"id": "new-1", "name": "新元素"}})
        self.assertIn("已新增元素", page.hint.text())
        self.assertTrue(any(call[0] == "GET" and call[1].endswith("/resource/full")
                            for call in http.calls), "建完要刷新列表")

    def test_add_element_with_image_uploads_in_second_step(self):
        page, http = self._loaded()
        self._add_element(page, image="D:/tmp/new.png")
        http.emit_json("/api/resource/elements",
                       {"element": {"id": "new-1", "name": "新元素"}})
        uploads = [call for call in http.calls if call[0] == "POST_FILE"]
        self.assertEqual(len(uploads), 1)
        self.assertEqual(uploads[0][1], "/api/resource/elements/new-1/image")
        self.assertEqual(uploads[0][2], "D:/tmp/new.png")
        http.emit_json("/api/resource/elements/new-1/image", {"ok": True})
        self.assertTrue(any(call[0] == "GET" and call[1].endswith("/resource/full")
                            for call in http.calls))

    def test_add_element_cancel_does_nothing(self):
        from unittest.mock import patch
        from PySide6.QtWidgets import QDialog

        page, http = self._loaded()
        fake = type("_D", (self._FakeDialog,), {
            "exec": lambda self: QDialog.DialogCode.Rejected})
        with patch("ui.dialogs.element_create.ElementCreateDialog", fake):
            page._on_add_element()
        self.assertEqual([call for call in http.calls if call[0] == "POST"], [])

    def test_replace_base_image_upload(self):
        from unittest.mock import patch

        page, http = self._loaded()
        with patch("ui.views.resource_page.QFileDialog.getOpenFileName",
                   return_value=("D:/tmp/scene.png", "PNG")):
            page._on_replace_base_image()
        uploads = [call for call in http.calls if call[0] == "POST_FILE"]
        self.assertEqual(len(uploads), 1)
        self.assertEqual(uploads[0][1], "/api/resource/scenes/scene-a/base_image")
        http.calls.clear()
        http.emit_json("/api/resource/scenes/scene-a/base_image",
                       {"ok": True, "path": "test_scene/主场景.png"})
        self.assertIn("底图已更新", page.hint.text())
        self.assertTrue(any(call[0] == "BYTES" and "base_image" in call[1]
                            for call in http.calls), "上传成功要重新拉底图")

    def test_add_element_requires_scene(self):
        page, http = self._loaded()
        page._clear_scene_view()
        page._on_add_element()
        self.assertIn("先选中", page.hint.text())
        self.assertEqual([call for call in http.calls if call[0] == "POST"], [])


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class MultipartUploadTest(unittest.TestCase):
    """`HttpClient.post_file`：multipart 字段名与文件内容必须对（换图接口契约）。"""

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app

        cls.app = build_app(["test"])

    def test_post_file_sends_multipart(self):
        import http.server
        import tempfile
        import threading
        from pathlib import Path

        from PySide6.QtCore import QEventLoop, QTimer

        captured = {}

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):                       # noqa: N802 - stdlib 接口
                length = int(self.headers.get("Content-Length") or 0)
                captured["body"] = self.rfile.read(length)
                captured["content_type"] = self.headers.get("Content-Type", "")
                captured["path"] = self.path
                payload = b'{"ok": true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        port = server.server_address[1]

        tmp = Path(tempfile.mkdtemp(prefix="xuan_upload_")) / "shot.png"
        tmp.write_bytes(_png_bytes())

        from ui.api.client import HttpClient

        client = HttpClient(port=port)
        loop = QEventLoop()
        results = []
        client.json_ready.connect(lambda path, data: (results.append((path, data)),
                                                     loop.quit()))
        client.failed.connect(lambda path, msg: (results.append((path, msg)), loop.quit()))
        client.post_file("/api/resource/elements/el-1/image", str(tmp))
        QTimer.singleShot(8000, loop.quit)
        loop.exec()

        body = captured.get("body") or b""
        self.assertIn(b'multipart/form-data', captured.get("content_type", "")
                      .encode())
        self.assertIn(b'name="file"', body, "字段名必须是 file（后端 UploadFile）")
        self.assertIn(tmp.name.encode(), body, "文件名要带进 multipart")
        self.assertIn(tmp.read_bytes(), body, "文件内容要原样上传")
        self.assertTrue(results, "上传后必须有回执信号")
        self.assertEqual(captured.get("path"), "/api/resource/elements/el-1/image")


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
