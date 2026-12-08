# -*- coding: utf-8 -*-
"""回归：敏感设置掩码（统一待办 F1，来源 `docs/refactor-plan-2026.md` §7.7-1）。

`GET /api/settings/` 过去明文返回 `GithubPAT`，任何能访问本机 4199 端口的进程都能读到；
UI 层早就按"敏感项"做密文显示，说明是接口层的漏洞。

现在的契约：
* 整表默认掩码（非空 → ``********``，空仍是空）；
* 单键默认掩码，显式 ``?reveal=true`` 才给明文；
* PUT 拒绝把掩码串当值写入（防前端把掩码回传抹掉真实 token）；
* Qt 设置页：敏感行留空 = 不修改，「显示」按钮单独取明文。

注意：`二级密码` 是**配置级**字段（`/api/configs/{id}` 的 `setting_dics`），
本轮不动 config 接口（登记为 F1b）。
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import QObject, Signal
    from PySide6.QtWidgets import QApplication

    _HAS_QT = True
except Exception:                                   # pragma: no cover
    _HAS_QT = False

from backend.core.settings_store import (  # noqa: E402
    MASK, SettingsService, is_sensitive_key, mask_value,
)


def _temp_service() -> SettingsService:
    """独立 setting.ini 的 SettingsService（不碰真实配置）。"""
    folder = Path(tempfile.mkdtemp(prefix="xuan_settings_"))
    path = folder / "setting.ini"
    path.write_text("[助手设置]\nGithubPAT = \n更新源 = auto\n", encoding="utf-8")
    return SettingsService(path=path)


class MaskHelperTest(unittest.TestCase):
    def test_only_configured_sensitive_keys_are_masked(self):
        self.assertTrue(is_sensitive_key("助手设置", "GithubPAT"))
        self.assertFalse(is_sensitive_key("助手设置", "更新源"))
        self.assertFalse(is_sensitive_key("其它", "GithubPAT"))
        self.assertEqual(mask_value("ghp_abc"), MASK)
        self.assertEqual(mask_value(""), "", "空值保持空，前端才能区分已配置/未配置")


class SettingsStoreMaskTest(unittest.TestCase):
    def setUp(self):
        self.svc = _temp_service()

    def test_get_all_masks_pat(self):
        self.svc.set("助手设置", "GithubPAT", "ghp_secret_value")
        data = self.svc.get_all()
        self.assertEqual(data["助手设置"]["GithubPAT"], MASK)
        self.assertEqual(data["助手设置"]["更新源"], "auto", "非敏感键不变")

    def test_get_all_reveal_for_internal_use(self):
        self.svc.set("助手设置", "GithubPAT", "ghp_secret_value")
        data = self.svc.get_all(reveal=True)
        self.assertEqual(data["助手设置"]["GithubPAT"], "ghp_secret_value")

    def test_empty_pat_stays_empty(self):
        self.svc.set("助手设置", "GithubPAT", "")
        self.assertEqual(self.svc.get_all()["助手设置"]["GithubPAT"], "")

    def test_single_key_masked_until_reveal(self):
        self.svc.set("助手设置", "GithubPAT", "ghp_secret_value")
        self.assertEqual(self.svc.get_for_api("助手设置", "GithubPAT"), MASK)
        self.assertEqual(self.svc.get_for_api("助手设置", "GithubPAT", reveal=True),
                         "ghp_secret_value")
        self.assertEqual(self.svc.get_for_api("助手设置", "更新源"), "auto")

    def test_internal_get_still_plain(self):
        """后端内部（更新/OCR 等）继续拿明文，掩码只发生在接口边界。"""
        self.svc.set("助手设置", "GithubPAT", "ghp_secret_value")
        self.assertEqual(self.svc.get("助手设置", "GithubPAT"), "ghp_secret_value")


class SettingsApiMaskTest(unittest.TestCase):
    """API 层：掩码 + reveal + 拒绝写入掩码。"""

    def setUp(self):
        from backend.api import settings as settings_api

        self.api = settings_api
        self._old_service = settings_api.settings_service
        self.svc = _temp_service()
        settings_api.settings_service = self.svc
        self.addCleanup(self._restore)

    def _restore(self):
        self.api.settings_service = self._old_service

    def test_list_endpoint_never_returns_plaintext(self):
        from fastapi import HTTPException

        self.svc.set("助手设置", "GithubPAT", "ghp_secret_value")
        data = asyncio.run(self.api.get_all_settings())
        self.assertEqual(data["助手设置"]["GithubPAT"], MASK)
        # 明文绝不能出现在响应里（连子串都不允许）
        self.assertNotIn("ghp_secret_value", str(data))
        self.assertIs(HTTPException, HTTPException)   # 保持 import 有效

    def test_single_endpoint_defaults_to_mask(self):
        self.svc.set("助手设置", "GithubPAT", "ghp_secret_value")
        masked = asyncio.run(self.api.get_setting("助手设置", "GithubPAT"))
        self.assertEqual(masked["value"], MASK)
        revealed = asyncio.run(self.api.get_setting("助手设置", "GithubPAT", reveal=True))
        self.assertEqual(revealed["value"], "ghp_secret_value")

    def test_put_rejects_mask_value(self):
        from fastapi import HTTPException

        req = self.api.SetSettingRequest(section="助手设置", key="GithubPAT", value=MASK)
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(self.api.set_setting(req))
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(self.svc.get("助手设置", "GithubPAT"), "",
                         "被拒绝时不能真的写入")

    def test_put_accepts_real_value(self):
        req = self.api.SetSettingRequest(section="助手设置", key="GithubPAT",
                                         value="ghp_new_token")
        result = asyncio.run(self.api.set_setting(req))
        self.assertTrue(result["ok"])
        self.assertEqual(self.svc.get("助手设置", "GithubPAT"), "ghp_new_token")


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class SettingsPageMaskTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _page(self):
        from ui.views.settings import SettingsPage

        page = SettingsPage()
        self.addCleanup(page.deleteLater)
        page.set_values({"助手设置": {"GithubPAT": MASK, "更新源": "auto"}})
        return page

    def _row(self, page, key):
        return next(r for r in page._rows if r.key == key)

    def test_masked_row_is_empty_and_password(self):
        from PySide6.QtWidgets import QLineEdit

        page = self._page()
        row = self._row(page, "GithubPAT")
        self.assertTrue(row.sensitive)
        edit = row.widget._edit
        self.assertEqual(edit.text(), "", "掩码值不能塞进输入框（否则保存会写回 ********）")
        self.assertEqual(edit.echoMode(), QLineEdit.EchoMode.Password)
        self.assertIn("已配置", edit.placeholderText())
        self.assertIsNotNone(getattr(row.widget, "_reveal_btn", None))

    def test_untouched_masked_row_is_not_saved(self):
        page = self._page()
        emitted = []
        page.save_requested.connect(emitted.append)
        page._on_save()
        self.assertEqual(emitted, [], "没点「显示」也没输入时不能提交空值（会抹掉 PAT）")

    def test_reveal_shows_plaintext_without_change(self):
        from PySide6.QtWidgets import QLineEdit

        page = self._page()
        emitted = []
        page.save_requested.connect(emitted.append)
        page.set_revealed_value("助手设置", "GithubPAT", "ghp_secret_value")
        row = self._row(page, "GithubPAT")
        self.assertEqual(row.widget._edit.text(), "ghp_secret_value")
        self.assertEqual(row.widget._edit.echoMode(), QLineEdit.EchoMode.Normal)
        page._on_save()
        self.assertEqual(emitted, [], "只是显示，不算修改")

    def test_reveal_then_hide_restores_masked_state(self):
        from PySide6.QtWidgets import QLineEdit

        page = self._page()
        page.set_revealed_value("助手设置", "GithubPAT", "ghp_secret_value")
        row = self._row(page, "GithubPAT")
        self.assertEqual(row.widget._reveal_btn.text(), "隐藏")
        row.widget._reveal_btn.click()
        self.assertEqual(row.widget._edit.text(), "")
        self.assertEqual(row.widget._edit.echoMode(), QLineEdit.EchoMode.Password)
        self.assertFalse(row.revealed)
        self.assertEqual(row.widget._reveal_btn.text(), "显示")
        page._on_save()
        # 只是显示后隐藏，不产生保存
        emitted = []
        page.save_requested.connect(emitted.append)
        page._on_save()
        self.assertEqual(emitted, [])

    def test_typed_new_token_is_saved(self):
        page = self._page()
        emitted = []
        page.save_requested.connect(emitted.append)
        self._row(page, "GithubPAT").widget._edit.setText("ghp_new_token")
        page._on_save()
        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0], [{"section": "助手设置", "key": "GithubPAT",
                                       "value": "ghp_new_token"}])

    def test_normal_key_still_saves(self):
        page = self._page()
        emitted = []
        page.save_requested.connect(emitted.append)
        page._rows[1].widget.setCurrentText("gitee")   # 「更新源」是下拉框
        page._on_save()
        self.assertEqual(emitted, [[{"section": "助手设置", "key": "更新源",
                                     "value": "gitee"}]])


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class HandwrittenSettingsTest(unittest.TestCase):
    """用户 2026-12-09 反馈 9：设置页改手写固定字段，不再自动解析。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _page(self):
        from ui.views.settings import SettingsPage

        page = SettingsPage()
        self.addCleanup(page.deleteLater)
        return page

    def test_fixed_sections_and_fields(self):
        from PySide6.QtWidgets import QLabel

        page = self._page()
        page.set_values({"助手设置": {"更新源": "auto", "未知设置项": "x"}})
        self.assertEqual(page.title.text(), "助手设置")
        sections = [label.text() for label in page.container.findChildren(QLabel)
                    if label.property("role") == "section"]
        self.assertEqual(sections, ["更新", "助手依赖", "OCR图像文字识别", "程序行为"])
        keys = {row.key for row in page._rows}
        self.assertIn("GithubPAT", keys)
        self.assertIn("运行结束后行为", keys)
        self.assertNotIn("未知设置项", keys, "手写 spec 之外的键不能自动出现")
        self.assertEqual(len(page._rows), 15)

    def test_missing_values_fall_back_to_defaults(self):
        page = self._page()
        page.set_values({"助手设置": {}})
        values = {row.key: row.value() for row in page._rows}
        self.assertEqual(values["连点间隔"], "230")
        self.assertEqual(values["每日截图上限"], "100")
        self.assertEqual(values["运行结束后行为"], "none")

    def test_behavior_change_requires_confirmation(self):
        from unittest.mock import patch

        from PySide6.QtWidgets import QMessageBox

        page = self._page()
        page.set_values({"助手设置": {}})
        combo = page.behavior_combo
        self.assertIsNotNone(combo)
        with patch("ui.views.settings.QMessageBox.question",
                   return_value=QMessageBox.StandardButton.No):
            combo.setCurrentIndex(combo.findData("close_program"))
        self.assertEqual(combo.currentData(), "none", "取消确认要恢复原值")
        with patch("ui.views.settings.QMessageBox.question",
                   return_value=QMessageBox.StandardButton.Yes):
            combo.setCurrentIndex(combo.findData("close_program"))
        self.assertEqual(combo.currentData(), "close_program")

    def test_save_reports_section(self):
        page = self._page()
        emitted = []
        page.save_requested.connect(emitted.append)
        page.set_values({"助手设置": {"每日截图上限": "100"}})
        for row in page._rows:
            if row.key == "每日截图上限":
                row.widget.setValue(150)
        page._on_save()
        self.assertEqual(emitted, [[{"section": "助手设置", "key": "每日截图上限",
                                     "value": "150"}]])


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class RevealWiringTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    class _FakeHttp(QObject):
        json_ready = Signal(str, object)
        failed = Signal(str, str)

        def __init__(self):
            super().__init__()
            self.calls = []

        def get(self, path, timeout=None):
            self.calls.append(path)

        def put(self, path, payload=None, timeout=None):
            self.calls.append(path)

    def test_reveal_button_hits_reveal_endpoint(self):
        from ui.app import MainWindow

        window = MainWindow(demo=True)
        try:
            window._http = self._FakeHttp()
            window.settings_page.set_values({"助手设置": {"GithubPAT": MASK}})
            row = next(r for r in window.settings_page._rows if r.key == "GithubPAT")
            row.widget._reveal_btn.click()
            self.assertTrue(window._http.calls)
            self.assertIn("reveal=true", window._http.calls[-1])
            self.assertIn("GithubPAT", window._http.calls[-1])

            # 响应回来 → 输入框拿到明文
            window._on_json("/api/settings/助手设置/GithubPAT?reveal=true",
                            {"value": "ghp_secret_value"})
            self.assertEqual(row.widget._edit.text(), "ghp_secret_value")
        finally:
            window.deleteLater()


if __name__ == "__main__":
    unittest.main(verbosity=2)
