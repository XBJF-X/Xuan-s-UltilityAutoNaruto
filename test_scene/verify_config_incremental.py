# -*- coding: utf-8 -*-
"""配置卡片增量更新回归：重命名/删除不再触发全量 reload。"""
from __future__ import annotations

import asyncio
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    import PySide6  # noqa: F401
    _HAS_QT = True
except ImportError:  # pragma: no cover
    _HAS_QT = False


class ConfigApiContractTest(unittest.TestCase):
    def test_rename_returns_updated_summary(self):
        from backend.api import config as api
        from backend.api.config import UpdateConfigRequest

        fake = SimpleNamespace(
            rename_config=lambda config_id, username: True,
            get_config=lambda config_id: SimpleNamespace(
                load_state=SimpleNamespace(value="ok"), load_error=""),
            get_config_full=lambda config_id: {
                "id": config_id,
                "username": "新名字",
                "config_type": "持久",
            },
            _config_path=lambda config_id: Path("C:/tmp") / f"{config_id}.json",
        )
        with mock.patch.object(api, "config_service", fake):
            result = asyncio.run(api.rename_config(
                "Config_1", UpdateConfigRequest(key="用户名", value="新名字")))
        self.assertEqual(result.id, "Config_1")
        self.assertEqual(result.username, "新名字")


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过卡片增量 UI 回归")
class CardIncrementalUiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def setUp(self):
        from ui.app import MainWindow

        self.window = MainWindow(demo=True)
        self.window._all_cards = []
        self.window.home.set_cards([])
        self.window._load_configs = mock.Mock()

    def tearDown(self):
        self.window.close()
        self.window.deleteLater()

    def _summary(self, cid: str = "Config_1", name: str = "Alice") -> dict:
        return {"id": cid, "username": name, "config_type": "持久"}

    def test_rename_updates_one_card_without_reload(self):
        self.window._on_json("/api/configs/", self._summary())
        self.assertEqual(self.window.home.model().rowCount(), 1)

        self.window._on_json("/api/configs/Config_1/rename",
                             self._summary(name="Bob"))
        self.window._load_configs.assert_not_called()
        self.assertEqual(self.window.home.model().rowCount(), 1)
        card = self.window.home.model().card_at(0)
        self.assertEqual(card.name, "Bob")
        self.assertEqual(self.window._all_cards[0].name, "Bob")

    def test_delete_removes_one_card_without_reload(self):
        self.window._on_json("/api/configs/", self._summary())
        self.window._on_json("/api/configs/Config_1",
                             {"ok": True, "deleted": True, "id": "Config_1"})
        self.window._load_configs.assert_not_called()
        self.assertEqual(self.window.home.model().rowCount(), 0)
        self.assertEqual(self.window._all_cards, [])
        self.assertNotIn("Config_1", self.window._snapshots)

    def test_late_detail_after_delete_is_ignored(self):
        self.window._on_json("/api/configs/Config_1",
                             {"ok": True, "deleted": True, "id": "Config_1"})
        self.window._on_json("/api/configs/Config_1", {
            "id": "Config_1", "username": "ghost", "tasks": {}, "setting_dics": {}})
        self.assertNotIn("Config_1", self.window._config_detail)

    def test_copy_appends_new_card(self):
        self.window._on_json("/api/configs/", self._summary())
        self.window._on_json("/api/configs/Config_1/duplicate",
                             self._summary("Config_1_副本", "Alice_副本"))
        self.window._load_configs.assert_not_called()
        self.assertEqual(self.window.home.model().rowCount(), 2)

    def test_card_model_remove_by_id(self):
        from ui.widgets.card_view import CardModel
        from ui.widgets.cards import CardData

        model = CardModel([CardData("Config_1", "A"), CardData("Config_2", "B")])
        self.assertTrue(model.remove_card("Config_1"))
        self.assertFalse(model.remove_card("missing"))
        self.assertEqual([c.id for c in model.cards()], ["Config_2"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
