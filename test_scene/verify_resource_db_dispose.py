# -*- coding: utf-8 -*-
"""批 1 回归：ResourceDBManager 单一释放出口（2026-12 架构审阅 A2）。"""
from __future__ import annotations
from _factories import bare_new

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.tools.resource_db import ResourceDBManager  # noqa: E402


class _FakeEngine:
    def __init__(self):
        self.disposed = 0

    def dispose(self):
        self.disposed += 1


class ResourceDisposeTest(unittest.TestCase):
    def setUp(self):
        self.saved = ResourceDBManager._instance
        ResourceDBManager._instance = None

    def tearDown(self):
        ResourceDBManager._instance = self.saved

    def test_dispose_engine_releases_instance_engine(self):
        inst = bare_new(ResourceDBManager)
        engine = _FakeEngine()
        inst.engine = engine
        ResourceDBManager._instance = inst
        self.assertTrue(ResourceDBManager.dispose_engine())
        self.assertEqual(engine.disposed, 1)

    def test_dispose_engine_is_idempotent_when_no_instance(self):
        self.assertFalse(ResourceDBManager.dispose_engine())
        self.assertFalse(ResourceDBManager.dispose_engine())


if __name__ == "__main__":
    unittest.main(verbosity=2)
