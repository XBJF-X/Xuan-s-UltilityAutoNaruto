# -*- coding: utf-8 -*-
"""批 2C 回归：DB 迁移版本 / ConfigService 惰性 / 配置只读校验。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class SqliteMigrationTest(unittest.TestCase):
    def test_migration_sets_user_version_and_adds_column(self):
        from sqlalchemy import create_engine, inspect

        from backend.tools.resource_db import ResourceDBManager

        engine = create_engine("sqlite://")
        with engine.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE element (id INTEGER PRIMARY KEY, gray BLOB, mask BLOB)")
        ResourceDBManager._migrate_schema(engine)
        with engine.connect() as conn:
            version = int(conn.exec_driver_sql("PRAGMA user_version").scalar() or 0)
        self.assertEqual(version, 2)
        cols = {c["name"] for c in inspect(engine).get_columns("element")}
        self.assertIn("ocr_min_score", cols)
        self.assertIn("gray", cols, "废弃列保留，回滚旧版本仍可读")
        self.assertIn("mask", cols)
        # 二次执行幂等
        ResourceDBManager._migrate_schema(engine)


class ConfigLazyTest(unittest.TestCase):
    def test_import_does_not_instantiate_service(self):
        import backend.services.config_service as mod

        src = Path(mod.__file__).read_text(encoding="utf-8")
        self.assertNotIn("shared_config_service = ConfigService()", src)
        self.assertIs(mod.get_config_service(), mod.get_config_service())
        self.assertIs(mod.shared_config_service, mod.get_config_service())


class ConfigValidationTest(unittest.TestCase):
    def test_reports_missing_keys(self):
        from backend.core.config_validation import validate_config

        default = {"A": {"B": 1, "C": 2}}
        issues = validate_config({"A": {"B": 1}}, default)
        self.assertTrue(any("A.C" in x and "缺失" in x for x in issues))

    def test_api_route_exists(self):
        import backend.main as main
        self.assertIn("/api/configs/{config_id}/validate", main.app.openapi()["paths"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
