# -*- coding: utf-8 -*-
"""回归：配置级敏感字段 `二级密码` 掩码（统一待办 F1b，续 F1）。

`GET /api/configs/{id}` 的 `setting_dics` 一直明文返回 `二级密码`（六位数字），
任何能访问本机 4199 端口的进程都能读到；UI 页也把明文塞进输入框。

现在的契约（与 F1 的设置级掩码同一套口径）：
* 详情接口默认**掩码**（非空 → ``********``，空仍是空）；
* 单键接口 ``GET /api/configs/{id}/setting/{key}`` 敏感字段默认掩码，
  ``?reveal=true`` 才给明文；非敏感字段原样；
* ``PUT /setting`` 拒绝把掩码串写入（防前端回传掩码把密码抹掉）；
* 后端内部（任务执行读二级密码）继续用 ``config.get_config`` 拿明文，不受影响；
* 配置设置页：掩码行留空 = 不修改，「显示」按钮单独取明文，只显示不算修改。
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from backend.core.settings_store import MASK  # noqa: E402
from backend.services.config_service import (  # noqa: E402
    CONFIG_SENSITIVE_KEYS, is_sensitive_config_key, mask_secret_settings,
)

try:
    from PySide6.QtCore import QObject, Signal

    import PySide6.QtWidgets  # noqa: F401

    _HAS_QT = True
except Exception:                                   # pragma: no cover
    _HAS_QT = False


def _temp_service():
    """独立目录的 ConfigService（不碰用户真实配置）。"""
    from backend.services.config_service import ConfigService

    folder = Path(tempfile.mkdtemp(prefix="xuan_cfg_secret_"))
    service = ConfigService(config_dir=str(folder))
    config_id = service.create_config("掩码测试", "持久")
    return service, config_id, folder


class MaskHelperTest(unittest.TestCase):
    def test_sensitive_key_set(self):
        self.assertIn("二级密码", CONFIG_SENSITIVE_KEYS)
        self.assertTrue(is_sensitive_config_key("二级密码"))
        self.assertFalse(is_sensitive_config_key("扫描间隔"))

    def test_mask_only_non_empty(self):
        masked = mask_secret_settings({"二级密码": "123456", "扫描间隔": 1000})
        self.assertEqual(masked["二级密码"], MASK)
        self.assertEqual(masked["扫描间隔"], 1000)
        self.assertEqual(mask_secret_settings({"二级密码": ""})["二级密码"], "")


class ConfigServiceMaskTest(unittest.TestCase):
    def setUp(self):
        self.service, self.config_id, self.folder = _temp_service()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.folder, ignore_errors=True))

    def test_detail_masks_password(self):
        self.service.set_config_value(self.config_id, "二级密码", "123456")
        detail = self.service.get_config_full(self.config_id)
        self.assertEqual(detail["setting_dics"]["二级密码"], MASK)
        # 明文不能出现在整个响应里（连子串都不允许）
        self.assertNotIn("123456", str(detail))

    def test_reveal_for_internal_use(self):
        self.service.set_config_value(self.config_id, "二级密码", "123456")
        detail = self.service.get_config_full(self.config_id, reveal_secrets=True)
        self.assertEqual(detail["setting_dics"]["二级密码"], "123456")

    def test_empty_password_stays_empty(self):
        self.service.set_config_value(self.config_id, "二级密码", "")
        detail = self.service.get_config_full(self.config_id)
        self.assertEqual(detail["setting_dics"]["二级密码"], "")

    def test_internal_config_still_plaintext(self):
        """任务执行读密码走 config.get_config，不能被掩码影响。"""
        self.service.set_config_value(self.config_id, "二级密码", "123456")
        cfg = self.service.get_config(self.config_id)
        self.assertEqual(cfg.get_config("二级密码"), "123456")

    def test_other_settings_untouched(self):
        detail = self.service.get_config_full(self.config_id)
        self.assertNotEqual(detail["setting_dics"]["二级密码"], "******")
        self.assertIn("串口", detail["setting_dics"])


class ConfigApiMaskTest(unittest.TestCase):
    def setUp(self):
        from backend.api import config as config_api

        self.api = config_api
        self._old_service = config_api.config_service
        self.service, self.config_id, self.folder = _temp_service()
        config_api.config_service = self.service
        self.addCleanup(self._restore)

    def _restore(self):
        self.api.config_service = self._old_service
        __import__("shutil").rmtree(self.folder, ignore_errors=True)

    def _set_password(self, value="123456"):
        self.service.set_config_value(self.config_id, "二级密码", value)

    def test_detail_endpoint_masks(self):
        import asyncio

        self._set_password()
        detail = asyncio.run(self.api.get_config(self.config_id))
        self.assertEqual(detail["setting_dics"]["二级密码"], MASK)
        self.assertNotIn("123456", str(detail))

    def test_single_key_masked_until_reveal(self):
        import asyncio

        self._set_password()
        masked = asyncio.run(self.api.get_config_setting(self.config_id, "二级密码"))
        self.assertEqual(masked["value"], MASK)
        revealed = asyncio.run(self.api.get_config_setting(
            self.config_id, "二级密码", reveal=True))
        self.assertEqual(revealed["value"], "123456")

    def test_single_key_non_sensitive_returns_raw(self):
        import asyncio

        value = asyncio.run(self.api.get_config_setting(self.config_id, "串口"))
        cfg = self.service.get_config(self.config_id)
        self.assertEqual(value["value"], cfg.get_config("串口"))

    def test_single_key_unknown_404(self):
        import asyncio

        from fastapi import HTTPException

        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(self.api.get_config_setting(self.config_id, "不存在的键"))
        self.assertEqual(ctx.exception.status_code, 404)

    def test_single_key_unknown_config_404(self):
        import asyncio

        from fastapi import HTTPException

        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(self.api.get_config_setting("Config_nope", "二级密码"))
        self.assertEqual(ctx.exception.status_code, 404)

    def test_put_rejects_mask(self):
        import asyncio

        from fastapi import HTTPException

        self._set_password("123456")
        req = self.api.UpdateConfigRequest(key="二级密码", value=MASK)
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(self.api.update_setting(self.config_id, req))
        self.assertEqual(ctx.exception.status_code, 400)
        cfg = self.service.get_config(self.config_id)
        self.assertEqual(cfg.get_config("二级密码"), "123456", "被拒绝时不能真的写入")

    def test_put_accepts_real_password(self):
        import asyncio

        req = self.api.UpdateConfigRequest(key="二级密码", value="654321")
        result = asyncio.run(self.api.update_setting(self.config_id, req))
        self.assertTrue(result["ok"])
        cfg = self.service.get_config(self.config_id)
        self.assertEqual(cfg.get_config("二级密码"), "654321")


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class ConfigPagePasswordTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    class _Signals(QObject):
        json_ready = Signal(str, object)
        failed = Signal(str, str)

    class _FakeHttp:
        def __init__(self):
            self.calls = []
            self._signals = ConfigPagePasswordTest._Signals()

        @property
        def json_ready(self):
            return self._signals.json_ready

        @property
        def failed(self):
            return self._signals.failed

        def get(self, path, timeout=None):
            self.calls.append(("GET", path))

        def put(self, path, payload=None, timeout=None):
            self.calls.append(("PUT", path, payload))

        def post(self, path, payload=None, timeout=None):
            self.calls.append(("POST", path, payload))

    _PAYLOAD = {
        "id": "Config_1",
        "username": "掩码测试",
        "config_type": "持久",
        "tasks": {},
        "setting_dics": {
            "用户名": "掩码测试",
            "串口": "emulator-5560",
            "截图模式": 4,
            "雷电实例索引": 3,
            "扫描间隔": 1000,
            "二级密码": MASK,
            "键位": [],
        },
    }

    def _page(self, http=None, payload=None):
        from ui.views.config_page import ConfigSettingsPage

        page = ConfigSettingsPage("Config_1", payload or self._PAYLOAD, http)
        self.addCleanup(page.deleteLater)
        return page

    def test_masked_row_empty_and_button_visible(self):
        from PySide6.QtWidgets import QLineEdit

        page = self._page()
        self.assertTrue(page._password_masked)
        self.assertEqual(page.password.text(), "", "掩码不能塞进输入框")
        self.assertEqual(page.password.echoMode(), QLineEdit.EchoMode.Password)
        self.assertIn("已配置", page.password.placeholderText())
        self.assertTrue(page.password_reveal_btn.isVisibleTo(page))

    def test_untouched_masked_password_not_saved(self):
        page = self._page()
        self.assertEqual(page.changes(), [],
                         "没点显示也没输入时不能提交空值（会抹掉密码）")

    def test_reveal_requests_single_key_endpoint(self):
        http = self._FakeHttp()
        page = self._page(http)
        page._reveal_password()
        gets = [call for call in http.calls if call[0] == "GET"]
        self.assertTrue(gets)
        self.assertIn("/setting/二级密码", gets[-1][1])
        self.assertIn("reveal=true", gets[-1][1])

    def test_reveal_response_fills_plaintext_without_change(self):
        from PySide6.QtWidgets import QLineEdit

        http = self._FakeHttp()
        page = self._page(http)
        page._on_json("/api/configs/Config_1/setting/二级密码?reveal=true",
                      {"value": "123456"})
        self.assertEqual(page.password.text(), "123456")
        self.assertEqual(page.password.echoMode(), QLineEdit.EchoMode.Normal)
        self.assertFalse(page._password_masked)
        self.assertEqual(page.changes(), [], "只是显示，不算修改")

    def test_reveal_then_hide_restores_masked_state(self):
        from PySide6.QtWidgets import QLineEdit

        http = self._FakeHttp()
        page = self._page(http)
        page._on_json("/api/configs/Config_1/setting/二级密码?reveal=true",
                      {"value": "123456"})
        self.assertEqual(page.password_reveal_btn.text(), "隐藏")
        page._toggle_password()
        self.assertEqual(page.password.text(), "")
        self.assertEqual(page.password.echoMode(), QLineEdit.EchoMode.Password)
        self.assertTrue(page._password_masked)
        self.assertFalse(page._password_revealed)
        self.assertEqual(page.password_reveal_btn.text(), "显示")
        self.assertEqual(page.changes(), [], "隐藏后的空值不能提交")

    def test_typed_password_is_saved(self):
        page = self._page()
        page.password.setText("654321")
        self.assertEqual(page.changes(), [("二级密码", "654321")])

    def test_clear_after_reveal_clears_password(self):
        http = self._FakeHttp()
        page = self._page(http)
        page._on_json("/api/configs/Config_1/setting/二级密码?reveal=true",
                      {"value": "123456"})
        page.password.setText("")
        self.assertEqual(page.changes(), [("二级密码", "")],
                         "显示后清空 = 明确要清除密码")

    def test_plaintext_payload_behaves_as_before(self):
        """老后端/明文 payload：仍按原样显示、按原逻辑比较。"""
        payload = {
            "id": "Config_1", "username": "u", "config_type": "持久", "tasks": {},
            "setting_dics": {"用户名": "u", "串口": "emulator-5560",
                             "截图模式": 4, "雷电实例索引": 3,
                             "扫描间隔": 1000, "二级密码": "111111", "键位": []},
        }
        page = self._page(payload=payload)
        self.assertFalse(page._password_masked)
        self.assertEqual(page.password.text(), "111111")
        self.assertEqual(page.changes(), [])

    def test_empty_password_in_payload_not_masked(self):
        payload = {
            "id": "Config_1", "username": "u", "config_type": "持久", "tasks": {},
            "setting_dics": {"用户名": "u", "串口": "emulator-5560",
                             "截图模式": 4, "雷电实例索引": 3,
                             "扫描间隔": 1000, "二级密码": "", "键位": []},
        }
        page = self._page(payload=payload)
        self.assertFalse(page._password_masked)
        self.assertEqual(page.changes(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
