# -*- coding: utf-8 -*-
"""P7 回归：动态主题、请求票据/场景竞态、立即执行/失败条幅、历史失败、
runtime-state 消息、配置重载与 INVALID 重置、UI 缓存清理。"""
from __future__ import annotations

import ast
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("XUAN_TEST_ISOLATION", "1")
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from PySide6.QtCore import QObject, Signal
    _HAS_QT = True
except Exception:
    _HAS_QT = False


class _FakeSignals(QObject):
    json_ready = Signal(str, object)
    bytes_ready = Signal(str, bytes)
    failed = Signal(str, str)
    json_tagged = Signal(str, object, object)
    bytes_tagged = Signal(str, object, object)
    failed_tagged = Signal(str, object, str)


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

    @property
    def json_tagged(self):
        return self._signals.json_tagged

    @property
    def bytes_tagged(self):
        return self._signals.bytes_tagged

    @property
    def failed_tagged(self):
        return self._signals.failed_tagged

    def _rec(self, method, path, payload=None, tag=None, **kw):
        self.calls.append({"method": method, "path": path, "payload": payload,
                           "tag": tag, "kwargs": kw})

    def get(self, path, timeout=None, tag=None):
        self._rec("get", path, tag=tag, timeout=timeout)

    def post(self, path, payload=None, timeout=None, tag=None):
        self._rec("post", path, payload, tag=tag, timeout=timeout)

    def put(self, path, payload=None, timeout=None, tag=None):
        self._rec("put", path, payload, tag=tag, timeout=timeout)

    def delete(self, path, timeout=None, tag=None):
        self._rec("delete", path, tag=tag, timeout=timeout)

    def delete_body(self, path, payload=None, timeout=None, tag=None):
        self._rec("delete_body", path, payload, tag=tag, timeout=timeout)

    def get_bytes(self, path, timeout=None, tag=None):
        self._rec("get_bytes", path, tag=tag, timeout=timeout)

    def post_file(self, path, file_path, field="file", timeout=None, tag=None):
        self._rec("post_file", path, file_path, tag=tag, field=field)

    def last(self, method, path_contains=""):
        for call in reversed(self.calls):
            if call["method"] == method and path_contains in call["path"]:
                return call
        return None

    def emit_json_tagged(self, path, tag, data):
        self._signals.json_tagged.emit(path, tag, data)

    def emit_bytes_tagged(self, path, tag, data):
        self._signals.bytes_tagged.emit(path, tag, data)

    def emit_failed_tagged(self, path, tag, msg):
        self._signals.failed_tagged.emit(path, tag, msg)

    def emit_json(self, path, data):
        self._signals.json_ready.emit(path, data)

    def emit_bytes(self, path, data):
        self._signals.bytes_ready.emit(path, data)

    def emit_failed(self, path, message):
        self._signals.failed.emit(path, message)


def _png_bytes() -> bytes:
    from PySide6.QtCore import QBuffer, QByteArray
    from PySide6.QtGui import QColor, QImage

    image = QImage(64, 64, QImage.Format.Format_RGB32)
    image.fill(QColor("#4a9eff"))
    data = QByteArray()
    buf = QBuffer(data)
    buf.open(QBuffer.OpenModeFlag.WriteOnly)
    image.save(buf, "PNG")
    buf.close()
    return bytes(data)


def _element(eid, name, ratio=(0.5, 0.5)):
    return {"id": eid, "name": name, "element_type": 0, "symbol": False,
            "ratio_x": ratio[0], "ratio_y": ratio[1], "roi_x": 0,
            "roi_y": 0, "roi_width": 0, "roi_height": 0,
            "threshold": 0.8, "ocr_min_score": 0.5,
            "coordinate_x": 0, "coordinate_y": 0, "match_type": 0}


@unittest.skipUnless(_HAS_QT, "未安装 PySide6")
class ThemeAndDialogsP7Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def tearDown(self):
        from ui.resources import theme_manager
        theme_manager.set_mode("light", persist=False)

    def test_dynamic_style_maps_and_widgets_follow_theme_switch(self):
        from ui.resources import theme, theme_manager
        from ui.widgets.alerts import TaskAlertBanner
        from ui.widgets.cards import badge_for
        from ui.widgets.log_view import LEVEL_STYLE
        from ui.widgets.preset_queue import STATUS_COLORS
        from ui.widgets.task_list import pill_color_for
        from ui.widgets.toast import LEVEL_STYLE as TOAST_STYLE, Toast
        from PySide6.QtWidgets import QWidget

        theme_manager.set_mode("light", persist=False)
        self.assertEqual(pill_color_for("failed", True)[1], theme.LIGHT_COLORS["danger"])
        theme_manager.set_mode("dark", persist=False)
        self.assertEqual(pill_color_for("failed", True)[1],
                         theme.DARK_COLORS["danger"])
        self.assertEqual(badge_for("error")[1], theme.DARK_COLORS["danger"])
        self.assertEqual(LEVEL_STYLE["ERROR"][0], theme.DARK_COLORS["danger"])
        self.assertEqual(STATUS_COLORS["failed"][0], theme.DARK_COLORS["danger"])
        self.assertEqual(TOAST_STYLE["error"][0], theme.DARK_COLORS["danger"])

        banner = TaskAlertBanner()
        banner.set_alerts([{"scope": "task", "task_name": "A", "label": "失败"}])
        banner.show()
        light_style = banner.styleSheet()
        theme_manager.set_mode("light", persist=False)
        dark_style = banner.styleSheet()
        self.assertNotEqual(light_style, dark_style)
        self.assertIn(theme.COLORS["danger_bg"], dark_style)
        banner.deleteLater()

        host = QWidget()
        toast = Toast("hello", "error", host)
        theme_manager.set_mode("dark", persist=False)
        self.assertIn(theme.DARK_COLORS["danger_bg"], toast._bg)
        theme_manager.set_mode("light", persist=False)
        host.deleteLater()

    def test_icon_literals_exist_and_dialog_wrappers_migrate(self):
        from ui.resources import icons
        self.assertTrue((ROOT / "ui" / "resources" / "icons" / "LinkOutlined.svg").is_file())
        self.assertTrue(icons.available("LinkOutlined"))
        # 禁止 import 期冻结 COLORS 与旧 modal 弹窗调用
        for path in (ROOT / "ui").rglob("*.py"):
            if path.name in ("theme.py", "theme_manager.py"):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in tree.body:
                if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                    for sub in ast.walk(node.value):
                        if (isinstance(sub, ast.Subscript)
                                and isinstance(sub.value, ast.Name)
                                and sub.value.id == "COLORS"):
                            self.fail(f"{path} 在模块级冻结 COLORS 值")
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if isinstance(node.func.value, ast.Name):
                        if node.func.value.id == "QMessageBox" and node.func.attr == "question":
                            self.fail(f"{path}:{node.lineno} 仍直接调用 QMessageBox.question")
                        if node.func.value.id == "QInputDialog" and node.func.attr == "getText":
                            self.fail(f"{path}:{node.lineno} 仍直接调用 QInputDialog.getText")

    def test_confirm_wrapper_has_safe_defaults(self):
        from ui.dialogs import confirm
        self.assertTrue(callable(confirm.confirm))
        self.assertTrue(callable(confirm.ask_text))
        # 真实执行会弹窗；这里仅验证项目确认/输入封装存在且签名可配置文案/默认取消
        import inspect
        sig = inspect.signature(confirm.confirm)
        self.assertTrue(sig.parameters["default_cancel"].default)
        self.assertIn("confirm_text", sig.parameters)
        self.assertIn("cancel_text", sig.parameters)
        self.assertTrue(inspect.signature(confirm.ask_text).parameters)


@unittest.skipUnless(_HAS_QT, "未安装 PySide6")
class SceneEditorTicketP7Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def _page(self):
        from ui.views.scene_editor import SceneEditorPage
        http = _FakeHttp()
        page = SceneEditorPage(http)
        page.resize(1000, 700)
        self.addCleanup(page.deleteLater)
        page.open_scene("scene-a", "A")
        load = http.last("get", "/elements")
        self.assertIsNotNone(load)
        http.emit_json_tagged(load["path"], load["tag"],
                              {"scene_id": "scene-a",
                               "elements": [_element("e1", "A"),
                                            _element("e2", "B")]})
        return page, http

    def _select(self, page, index):
        page.tree.setCurrentItem(page.tree.topLevelItem(0).child(index))

    def test_late_image_for_old_selection_does_not_open_or_write_new(self):
        from PySide6.QtWidgets import QDialog
        page, http = self._page()
        self._select(page, 0)
        page.view_image_btn.click()
        old_req = http.last("get_bytes", "/elements/e1/image")
        self.assertIsNotNone(old_req)
        self.assertEqual(old_req["tag"][0], "scene.element.image")
        self._select(page, 1)
        opened = []

        class _Dlg:
            def __init__(self, *args):
                opened.append(args)

            def exec(self):
                return QDialog.DialogCode.Accepted

        with patch("ui.views.scene_editor.ImageViewDialog", _Dlg):
            http.emit_bytes_tagged(old_req["path"], old_req["tag"], _png_bytes())
        self.assertEqual(opened, [], "A 的迟到图片回执不得弹框/作用到当前 B")
        page.view_image_btn.click()
        new_req = http.last("get_bytes", "/elements/e2/image")
        with patch("ui.views.scene_editor.ImageViewDialog", _Dlg):
            http.emit_bytes_tagged(new_req["path"], new_req["tag"], _png_bytes())
        self.assertEqual(len(opened), 1)
        self.assertIn("B", opened[0][0])
        self.assertIn("B", opened[0][0])

    def test_rapid_image_requests_out_of_order_keeps_matching_target(self):
        from PySide6.QtWidgets import QDialog
        page, http = self._page()
        self._select(page, 0)
        page.view_image_btn.click()
        tag_a = http.last("get_bytes", "/elements/e1/image")["tag"]
        self._select(page, 1)
        page.view_image_btn.click()
        tag_b = http.last("get_bytes", "/elements/e2/image")["tag"]
        opened = []

        class _Dlg:
            def __init__(self, *args):
                opened.append(args)

            def exec(self):
                return QDialog.DialogCode.Accepted

        with patch("ui.views.scene_editor.ImageViewDialog", _Dlg):
            http.emit_bytes_tagged("/api/resource/elements/e2/image", tag_b, _png_bytes())
            http.emit_bytes_tagged("/api/resource/elements/e1/image", tag_a, _png_bytes())
        self.assertEqual(len(opened), 1, "乱序旧回执仍应丢弃")
        self.assertIn("B", opened[0][0])

    def test_ratio_uses_captured_element_snapshot_and_rejects_stale(self):
        from PySide6.QtWidgets import QDialog

        page, http = self._page()
        self._select(page, 0)
        page.ratio_pick_btn.click()
        old_req = http.last("get_bytes", "/elements/e1/image")
        self._select(page, 1)
        accepted = []

        class _RatioDlg:
            def __init__(self, *args):
                accepted.append(args)

            def exec(self):
                return QDialog.DialogCode.Accepted

            def ratio(self):
                return (0.25, 0.75)

        with patch("ui.dialogs.ratio_dialog.RatioDialog", _RatioDlg):
            http.emit_bytes_tagged(old_req["path"], old_req["tag"], _png_bytes())
        self.assertEqual(accepted, [])
        self.assertEqual([c for c in http.calls if c["method"] == "put"], [])
        self._select(page, 0)
        page.ratio_pick_btn.click()
        req = http.last("get_bytes", "/elements/e1/image")
        with patch("ui.dialogs.ratio_dialog.RatioDialog", _RatioDlg):
            http.emit_bytes_tagged(req["path"], req["tag"], _png_bytes())
        self.assertEqual(len(accepted), 1)
        puts = [c for c in http.calls if c["method"] == "put"]
        self.assertTrue(puts)
        self.assertTrue(puts[-1]["path"].endswith("/elements/e1"))
        self.assertAlmostEqual(puts[-1]["payload"]["ratio_x"], 0.25)
        self.assertAlmostEqual(puts[-1]["payload"]["ratio_y"], 0.75)
        self.assertEqual(puts[-1]["payload"]["name"], "A")

    def test_delete_or_node_switch_invalidates_inflight_image(self):
        from PySide6.QtWidgets import QDialog
        page, http = self._page()
        self._select(page, 0)
        page.view_image_btn.click()
        old_req = http.last("get_bytes", "/elements/e1/image")
        with patch("ui.dialogs.confirm.confirm", return_value=True):
            page.delete_element_btn.click()
        delete = http.last("delete", "/elements/e1")
        self.assertIsNotNone(delete)
        self.assertEqual(delete["tag"][0], "scene.element.delete")
        opened = []

        class _Dlg:
            def __init__(self, *args):
                opened.append(args)

            def exec(self):
                return QDialog.DialogCode.Accepted

        with patch("ui.views.scene_editor.ImageViewDialog", _Dlg):
            http.emit_bytes_tagged(old_req["path"], old_req["tag"], _png_bytes())
        self.assertEqual(opened, [])
        http.emit_json_tagged(delete["path"], delete["tag"], {"ok": True})
        reload = http.last("get", "/elements")
        self.assertIsNotNone(reload)


@unittest.skipUnless(_HAS_QT, "未安装 PySide6")
class SceneGraphTicketP7Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def test_delete_tag_in_flight_unrelated_failure_and_success(self):
        from ui.views.scene_graph import SceneGraphPage, ROUTE_GRAPH

        http = _FakeHttp()
        page = SceneGraphPage(http)
        self.addCleanup(page.deleteLater)
        page.refresh()
        req = http.last("get", ROUTE_GRAPH)
        self.assertIsNotNone(req)
        data = {"scenes": [{"id": "s1", "name": "S1", "hasSymbol": False,
                            "hasBaseImage": False}],
                "edges": [], "transitions": [], "learned_edges": []}
        http.emit_json_tagged(req["path"], req["tag"], data)
        self.assertIn("s1", page._nodes)
        with patch("ui.dialogs.confirm.confirm", return_value=True):
            page._on_delete_scene("s1")
        delete = http.last("delete", "/resource/scenes/s1")
        self.assertIsNotNone(delete)
        tag = delete["tag"]
        self.assertEqual(tag[0], "scene.delete")
        self.assertEqual(tag[1], "s1")
        # 无关失败（tagged / legacy）不得清掉进行中的删除标记
        http.emit_failed_tagged("/api/resource/graph", ("other", "x"), "boom")
        self.assertEqual(page._deleting_scene, "s1")
        page._on_failed("/api/resource/graph", "boom-legacy")
        self.assertEqual(page._deleting_scene, "s1")
        # 无关 {"ok": True}（即使同路径但不同 tag）不得删节点
        http.emit_json_tagged("/api/resource/scenes/s1", ("scene.delete", "s1", 999),
                              {"ok": True})
        self.assertIn("s1", page._nodes)
        http.emit_json_tagged(delete["path"], tag, {"ok": True})
        self.assertNotIn("s1", page._nodes)
        self.assertEqual(page._deleting_scene, "")


@unittest.skipUnless(_HAS_QT, "未安装 PySide6")
class ConfigPageReloadAndInvalidP7Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def _payload(self, index=0, finish="none"):
        return {"id": "Config_1", "username": "u1", "config_type": "持久",
                "setting_dics": {"模拟器类型": 1, "截图模式": 4,
                                 "雷电实例索引": index, "串口": f"emulator-{5555 + 2*index}",
                                 "结束后执行": finish, "二级密码": "", "键位": []},
                "tasks": {}}

    def test_reload_tagged_apply_loaded_out_of_order_and_failure_blocks_save(self):
        from ui.views.config_page import ConfigSettingsPage
        http = _FakeHttp()
        page = ConfigSettingsPage("Config_1", self._payload(), http)
        self.addCleanup(page.deleteLater)
        page.ld_index.setValue(2)
        self.assertTrue(page.changes())
        with patch("ui.dialogs.confirm.confirm", return_value=False):
            page._on_reload()
        self.assertFalse([c for c in http.calls
                          if c["method"] == "get" and c["path"] == "/api/configs/Config_1"])
        with patch("ui.dialogs.confirm.confirm", return_value=True):
            page._on_reload()
        req = http.last("get", "/api/configs/Config_1")
        self.assertEqual(req["tag"][0], "config.reload")
        new_data = self._payload(3, "close_scheduler")
        new_data["username"] = "新名字"
        new_data["setting_dics"]["二级密码"] = "********"
        http.emit_json_tagged(req["path"], req["tag"], new_data)
        self.assertEqual(page.ld_index.value(), 3)
        self.assertEqual(page.finish_action.currentData(), "close_scheduler")
        self.assertEqual(page.username, "新名字")
        self.assertEqual(page._original["雷电实例索引"], 3)
        self.assertEqual(page.changes(), [])
        self.assertIn("已重新载入", page.hint.text())
        self.assertTrue(page._password_masked)

        # 乱序两次重载：旧响应必须丢弃
        page._on_reload()
        req1 = http.last("get", "/api/configs/Config_1")
        page._on_reload()
        req2 = http.last("get", "/api/configs/Config_1")
        self.assertNotEqual(req1["tag"][2], req2["tag"][2])
        http.emit_json_tagged(req1["path"], req1["tag"], self._payload(1))
        self.assertEqual(page.ld_index.value(), 3)
        http.emit_json_tagged(req2["path"], req2["tag"], self._payload(4))
        self.assertEqual(page.ld_index.value(), 4)

        # 失败回执：显示错误、清 loading、阻止用旧基线保存
        page._on_reload()
        req3 = http.last("get", "/api/configs/Config_1")
        http.emit_failed_tagged(req3["path"], req3["tag"], "网络断开")
        self.assertIn("重新载入失败", page.hint.text())
        self.assertFalse(page.reload_btn.isEnabled() is False)  # 仍可重试
        page.ld_index.setValue(7)
        before_puts = len([c for c in http.calls if c["method"] == "put"])
        page._on_save()
        after_puts = len([c for c in http.calls if c["method"] == "put"])
        self.assertEqual(before_puts, after_puts, "重载失败后旧基线保存必须被阻止")

    def test_invalid_config_page_readonly_and_mainwindow_reset_flow(self):
        from ui.views.config_page import ConfigSettingsPage
        from ui.app import MainWindow
        from ui.widgets.card_view import cards_from_configs

        raw = self._payload()
        raw.update({"load_state": "invalid", "load_error": "JSON 解析失败"})
        page = ConfigSettingsPage("Config_1", raw, None)
        self.addCleanup(page.deleteLater)
        self.assertFalse(page.invalid_banner.isHidden())
        self.assertFalse(page.reset_invalid_btn.isHidden())
        self.assertIn("JSON 解析失败", page.invalid_label.text())
        self.assertFalse(page._scroll.isEnabled())
        self.assertFalse(page.save_btn.isEnabled())
        page._on_save()
        self.assertIn("只读", page.hint.text())

        win = MainWindow(demo=True)
        self.addCleanup(win.deleteLater)
        fake = _FakeHttp()
        win._http = fake
        card = cards_from_configs([raw])[0]
        self.assertTrue(card.is_invalid)
        # 嵌入详情页/设置页
        win._all_cards = [card]
        win._store.set_cards([card])
        win._detail_cid = card.id
        win.detail = win.account_detail
        win.account_detail.set_card(card)
        win._config_detail[card.id] = dict(raw)
        win._open_config_page(card.id)
        self.assertFalse(win.account_detail.invalid_banner.isHidden())
        self.assertFalse(win.account_detail._config_page.invalid_banner.isHidden())
        with patch("ui.dialogs.confirm.confirm", return_value=False):
            win._confirm_reset_corrupt_config(card.id)
        self.assertFalse([c for c in fake.calls if c["method"] == "post"])
        with patch("ui.dialogs.confirm.confirm", return_value=True):
            win._confirm_reset_corrupt_config(card.id)
        post = fake.last("post", "/reset-corrupt")
        self.assertIsNotNone(post)
        self.assertEqual(post["payload"], {"confirm": True})
        self.assertEqual(post["tag"][0], "config.reset_corrupt")
        # 失败：保持 INVALID / 只读
        fake.emit_json_tagged(post["path"], post["tag"],
                              {"ok": False, "detail": "写盘失败"})
        self.assertTrue(card.is_invalid)
        self.assertFalse(win.account_detail.invalid_banner.isHidden())
        self.assertIn("写盘失败", win.toast_mgr._items[-1].text)
        # 非 INVALID 不显示按钮/不触发请求
        ok_card = cards_from_configs([self._payload()])[0]
        win._all_cards = [ok_card]
        win._detail_cid = ok_card.id
        win.account_detail.set_card(ok_card)
        self.assertTrue(win.account_detail.invalid_banner.isHidden())
        self.assertTrue(win.account_detail.reset_invalid_btn.isHidden())
        self.assertFalse(win.account_detail.reset_invalid_btn.isEnabled())
        n_posts = len([c for c in fake.calls if c["method"] == "post"])
        win._confirm_reset_corrupt_config(ok_card.id)
        self.assertEqual(n_posts, len([c for c in fake.calls if c["method"] == "post"]))

        # 回到损坏配置：成功后卡片/详情/设置页恢复并刷新
        win._all_cards = [card]
        win._store.set_cards([card])
        win._detail_cid = card.id
        win.account_detail.set_card(card)
        with patch("ui.dialogs.confirm.confirm", return_value=True):
            win._confirm_reset_corrupt_config(card.id)
        post2 = fake.last("post", "/reset-corrupt")
        summary = {"id": "Config_1", "username": "u1", "config_type": "持久",
                   "load_state": "ok", "load_error": ""}
        fake.emit_json_tagged(post2["path"], post2["tag"],
                              {"ok": True, "config": summary})
        current = next(c for c in win._all_cards if c.id == "Config_1")
        self.assertFalse(current.is_invalid)
        self.assertTrue(win.account_detail.invalid_banner.isHidden())
        self.assertTrue(win.account_detail._config_page.invalid_banner.isHidden())
        self.assertTrue(any(c["method"] == "get"
                            and c["path"].endswith("/api/configs/Config_1")
                            for c in fake.calls))
        self.assertTrue(any(c["method"] == "get" and "/scheduler/status/" in c["path"]
                            for c in fake.calls))
        # MainWindow._on_config_detail 同步已打开的设置页（干净页）
        new_data = self._payload(5, "close_emulator")
        new_data["tasks"] = {}
        win._on_config_detail("Config_1", new_data)
        cfg_page = win.account_detail._config_page
        self.assertEqual(cfg_page.ld_index.value(), 5)
        self.assertEqual(cfg_page.finish_action.currentData(), "close_emulator")


@unittest.skipUnless(_HAS_QT, "未安装 PySide6")
class MainWindowTicketsP7Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def _window(self):
        from ui.app import MainWindow
        win = MainWindow(demo=True)
        self.addCleanup(win.deleteLater)
        win._http = _FakeHttp()
        return win

    def _toast_texts(self, win):
        return [t.text for t in win.toast_mgr._items]

    def test_execute_task_requesting_then_ok_false_and_http_error(self):
        win = self._window()
        fake = win._http
        cid = win._all_cards[0].id
        win._on_execute_task(cid, "每日分享")
        post = fake.last("post", "/execute")
        self.assertIsNotNone(post)
        self.assertIn("force=true", post["path"])
        self.assertEqual(post["tag"][0], "task.execute")
        self.assertTrue(any("请求" in t for t in self._toast_texts(win)))
        self.assertFalse(any("已开始" in t for t in self._toast_texts(win)))
        fake.emit_json_tagged(post["path"], post["tag"], {"ok": True})
        self.assertTrue(any("已开始立即执行" in t for t in self._toast_texts(win)))
        self.assertTrue(any("/scheduler/status/" in c["path"] for c in fake.calls))
        # ok=False 显示后端 reason
        win._on_execute_task(cid, "每日分享")
        post = fake.last("post", "/execute")
        fake.emit_json_tagged(post["path"], post["tag"],
                              {"ok": False, "reason": "不在可执行窗口"})
        self.assertIn("不在可执行窗口", self._toast_texts(win)[-1])
        # HTTP 非 2xx
        win._on_execute_task(cid, "每日分享")
        post = fake.last("post", "/execute")
        fake.emit_failed_tagged(post["path"], post["tag"], "409 窗口拒绝")
        self.assertIn("409 窗口拒绝", self._toast_texts(win)[-1])
        # 旧通用 tasks 分支不能吞掉/误解析 execute
        win._on_execute_task(cid, "每日分享")
        post = fake.last("post", "/execute")
        win._on_json(post["path"], {"ok": True})
        self.assertTrue(any("已开始立即执行" in t for t in self._toast_texts(win)))

    def test_failure_dismiss_does_not_remove_before_success_and_rolls_back(self):
        win = self._window()
        fake = win._http
        cid = win._all_cards[0].id
        active = {"scope": "task", "task_name": "天地战场", "label": "元素缺失",
                  "reason": "上次失败", "active": True, "count": 1}
        win._apply_alerts(cid, [active])
        self.assertEqual(len(win._alerts.get(cid, [])), 1)
        win._on_alert_dismissed(cid, "天地战场")
        post = fake.last("post", "/dismiss")
        self.assertEqual(post["tag"][0], "failure.dismiss")
        self.assertEqual(len(win._alerts.get(cid, [])), 1,
                         "请求中不能提前从界面删除")
        fake.emit_json_tagged(post["path"], post["tag"],
                              {"ok": False, "message": "条幅不存在"})
        self.assertEqual(len(win._alerts.get(cid, [])), 1)
        self.assertIn("条幅不存在", self._toast_texts(win)[-1])
        win._on_alert_dismissed(cid, "天地战场")
        post = fake.last("post", "/dismiss")
        fake.emit_failed_tagged(post["path"], post["tag"], "500 写盘失败")
        self.assertEqual(len(win._alerts.get(cid, [])), 1)
        self.assertIn("写盘失败", self._toast_texts(win)[-1])
        win._on_alert_dismissed(cid, "天地战场")
        post = fake.last("post", "/dismiss")
        fake.emit_json_tagged(post["path"], post["tag"], {"ok": True, "alerts": []})
        self.assertEqual(win._alerts.get(cid, []), [])
        card = next(c for c in win._all_cards if c.id == cid)
        self.assertEqual(card.failed_count, 0)

    def test_historical_failures_only_banner_active_failures_show_failed(self):
        win = self._window()
        historical = {"scope": "task", "task_name": "天地战场",
                      "label": "元素缺失", "reason": "上次失败", "active": False}
        active = dict(historical, active=True)
        data = {"tasks": {"天地战场": {"是否启用": True, "类型": 0,
                                     "基础优先级": 1}}}
        rows = win._tasks_from_config(data, alerts=[historical])
        self.assertEqual(rows[0].status, "waiting")
        self.assertFalse(rows[0].failed)
        rows = win._tasks_from_config(data, alerts=[active])
        self.assertEqual(rows[0].status, "failed")
        self.assertTrue(rows[0].failed)
        snap = {"config_id": "C", "status": "running", "running": True,
                "tasks": [{"name": "天地战场", "activated": True, "status": 2,
                           "status_name": "waiting"}],
                "alerts": [historical]}
        rows = win._tasks_from_snapshot(snap, "C")
        self.assertEqual(rows[0].status, "waiting", "历史失败不得覆盖 RUNNING/WAITING")
        snap["tasks"][0]["status_name"] = "running"
        rows = win._tasks_from_snapshot(snap, "C")
        self.assertEqual(rows[0].status, "running")
        snap["alerts"] = [active]
        rows = win._tasks_from_snapshot(snap, "C")
        self.assertEqual(rows[0].status, "failed", "活跃条幅/真实失败了标 failed")
        snap["alerts"] = [historical]
        snap["tasks"][0]["status_name"] = "failed"
        rows = win._tasks_from_snapshot(snap, "C")
        self.assertEqual(rows[0].status, "failed")

    def test_runtime_state_messages_and_preset_confirmation_no_duplicate(self):
        from ui.app import runtime_state_message

        self.assertEqual(runtime_state_message({"conflict": "串口被占用",
                                                "detail": "xx"}),
                         "串口被占用")
        self.assertEqual(runtime_state_message({"detail": "解析失败"}), "解析失败")
        self.assertIn("等待连接/授权",
                      runtime_state_message({"emulator": False, "game": False,
                                             "instance_running": True,
                                             "adb_online": False}))
        self.assertIn("尚未确认模拟器实例的实际监听串口",
                      runtime_state_message({"emulator": False, "game": False,
                                             "configured_serial": "",
                                             "detail": ""}))
        self.assertIn("尚未确认模拟器实例的实际监听串口",
                      runtime_state_message({"emulator": False, "game": False}))
        win = self._window()
        fake = win._http
        card = next(c for c in win._all_cards if c.kind == "account")
        win._store.ui_state(card.id).pending_run_action = "start"
        win._apply_runtime_state(card.id, {
            "emulator": False, "game": False, "instance_running": True,
            "adb_online": False, "detail": "模拟器实例在运行，但串口 emulator-5554 尚未在 ADB 在线（等待连接/授权）"})
        self.assertIn("等待连接/授权", self._toast_texts(win)[-1])
        self.assertFalse([c for c in fake.calls if "/scheduler/start" in c["path"]])
        # 预设模式：确认框展示 detail，且确认后只触发一次一键启动
        preset = next(c for c in win._all_cards if c.kind == "preset")
        win._launch_poll = lambda *a, **k: None
        win._store.ui_state(preset.id).pending_run_action = "start"
        detail = "模拟器实例在运行，但串口 emulator-5554 尚未在 ADB 在线（等待连接/授权）"
        with patch("ui.dialogs.confirm.confirm", return_value=True) as ask:
            win._apply_runtime_state(preset.id, {
                "emulator": False, "game": False, "instance_running": True,
                "adb_online": False, "detail": detail})
        self.assertTrue(ask.called)
        self.assertIn(detail, str(ask.call_args))
        chain = [c for c in fake.calls if c["method"] == "post"
                 and "/launch-chain" in c["path"]]
        self.assertEqual(len(chain), 1)

    def test_launch_chain_ignores_stale_done_until_new_started_at(self):
        win = self._window()
        fake = win._http
        card = next(c for c in win._all_cards if c.kind == "account")
        cid = card.id
        win._begin_lifecycle = lambda *a, **k: None
        # 上一轮已完成，后台终态仍为 done(started_at=100)
        win._on_launch_status(cid, {
            "phase": "done", "ok": True, "started_at": 100.0, "message": "ok"})
        starts = [c for c in fake.calls
                  if c["method"] == "post" and "/scheduler/start/" in c["path"]]
        self.assertEqual(len(starts), 1)
        fake.calls.clear()
        with patch.object(win, "_launch_poll") as poll:
            win._perform_card_action(cid, "launch_chain")
        self.assertTrue(poll.called)
        self.assertTrue(fake.last("post", f"/api/device/{cid}/launch-chain"))
        self.assertTrue(win._ui_get(cid, "launch_await_new", False))
        # POST 尚未被后端处理时，GET 先读到上一轮 done：绝不能再次触发调度器
        fake.emit_json(f"/api/device/{cid}/launch-chain/status", {
            "phase": "done", "ok": True, "started_at": 100.0, "message": "old"})
        self.assertFalse([c for c in fake.calls if c["method"] == "post"
                          and "/scheduler/start/" in c["path"]])
        self.assertEqual(win._ui_get(cid, "launch_phase", ""), "")
        # POST 受理响应带回新代次 starting(started_at=200)
        fake.emit_json(f"/api/device/{cid}/launch-chain", {
            "ok": True, "accepted": True,
            "state": {"phase": "starting", "started_at": 200.0,
                      "message": "已开始启动链"}})
        self.assertFalse(win._ui_get(cid, "launch_await_new", True))
        self.assertEqual(win._ui_get(cid, "launch_phase", ""), "starting")
        self.assertFalse([c for c in fake.calls if c["method"] == "post"
                          and "/scheduler/start/" in c["path"]])
        # 在途的旧代次响应仍按 started_at 丢弃
        fake.emit_json(f"/api/device/{cid}/launch-chain/status", {
            "phase": "done", "ok": True, "started_at": 100.0, "message": "old"})
        self.assertEqual(win._ui_get(cid, "launch_phase", ""), "starting")
        self.assertFalse([c for c in fake.calls if c["method"] == "post"
                          and "/scheduler/start/" in c["path"]])
        # 新代次 done 才触发调度器启动，且仅一次
        fake.emit_json(f"/api/device/{cid}/launch-chain/status", {
            "phase": "done", "ok": True, "started_at": 200.0, "message": "new"})
        starts = [c for c in fake.calls
                  if c["method"] == "post" and "/scheduler/start/" in c["path"]]
        self.assertEqual(len(starts), 1)
        self.assertEqual(win._ui_get(cid, "launch_phase", ""), "done")

    def test_launch_chain_rejected_or_http_error_stops_poll_and_toasts(self):
        win = self._window()
        fake = win._http
        card = next(c for c in win._all_cards if c.kind == "account")
        cid = card.id
        win._on_launch_status(cid, {
            "phase": "done", "ok": True, "started_at": 100.0})
        fake.calls.clear()
        with patch.object(win, "_launch_poll"):
            win._perform_card_action(cid, "launch_chain")
        fake.emit_json(f"/api/device/{cid}/launch-chain", {
            "ok": False, "rejected": True, "message": "该配置的调度器已在运行"})
        self.assertEqual(win._ui_get(cid, "launch_phase", ""), "error")
        self.assertFalse(win._ui_get(cid, "launch_await_new", True))
        self.assertTrue(any("该配置的调度器已在运行" in t
                            for t in self._toast_texts(win)))
        fake.calls.clear()
        with patch.object(win, "_launch_poll"):
            win._perform_card_action(cid, "launch_chain")
        fake.emit_failed(f"/api/device/{cid}/launch-chain", "Read timed out")
        self.assertEqual(win._ui_get(cid, "launch_phase", ""), "error")
        self.assertTrue(any("Read timed out" in t
                            for t in self._toast_texts(win)))
        self.assertFalse([c for c in fake.calls if c["method"] == "post"
                          and "/scheduler/start/" in c["path"]])

    def test_prune_ui_state_on_external_removal_and_same_id_recreate(self):
        win = self._window()
        cid = win._all_cards[0].id
        other = win._all_cards[1].id
        win._ui_set(cid, "launch_phase", "running")
        win._alerts[cid] = [{"scope": "task", "task_name": "T", "active": True}]
        win._preset_queues[cid] = ["A"]
        win._preset_queue_confirmed[cid] = ["A"]
        win._preset_queue_latest[cid] = ["B"]
        win._preset_queue_inflight.add(cid)
        win._last_config_status[cid] = "x"
        win._snapshots[cid] = {"x": 1}
        win._config_detail[cid] = {"x": 1}
        win._config_tasks[cid] = {"t": {}}
        win._limit_queue = [{"config_id": cid}, {"config_id": other}]
        win._detail_cid = ""
        win._apply_configs([
            {"id": other, "username": "B", "config_type": "持久"},
        ])
        for mapping in (win._alerts, win._preset_queues,
                        win._preset_queue_confirmed, win._preset_queue_latest,
                        win._snapshots, win._config_detail, win._config_tasks,
                        win._last_config_status, win._store.ui_states):
            self.assertNotIn(cid, mapping)
        self.assertNotIn(cid, win._preset_queue_inflight)
        self.assertEqual(win._limit_queue, [{"config_id": other}])
        # 同 ID 新建：不得继承旧 launch_phase/失败/队列
        win._apply_configs([
            {"id": cid, "username": "新建", "config_type": "持久"},
        ])
        self.assertEqual(win._ui_get(cid, "launch_phase", ""), "")
        self.assertEqual(win._alerts.get(cid, []), [])
        self.assertEqual(win._preset_queues.get(cid, []), [])
        self.assertNotIn(cid, win._preset_queue_inflight)


if __name__ == "__main__":
    unittest.main(verbosity=2)
