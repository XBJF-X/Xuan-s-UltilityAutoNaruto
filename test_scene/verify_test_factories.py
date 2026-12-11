# -*- coding: utf-8 -*-
"""批次 E6 回归：测试对象构造统一走 _factories.bare_new。"""
from __future__ import annotations

import unittest
from pathlib import Path

TEST_DIR = Path(__file__).resolve().parent


class TestFactoryGuardTest(unittest.TestCase):
    def test_no_direct_object_new_outside_factory(self):
        offenders = []
        for path in sorted(TEST_DIR.glob("verify_*.py")):
            if path.name == "verify_test_factories.py":
                continue
            text = path.read_text(encoding="utf-8")
            if "object.__new__" in text:
                offenders.append(path.name)
        self.assertEqual(offenders, [], "测试不得再直接 object.__new__，请用 bare_new")

    def test_factory_is_used(self):
        used = sum(
            1 for path in TEST_DIR.glob("verify_*.py")
            if "from _factories import bare_new" in path.read_text(encoding="utf-8"))
        self.assertGreater(used, 30, f"应已有大量测试使用工厂，实际 {used}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
