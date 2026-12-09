# -*- coding: utf-8 -*-
"""批 2B 回归：health / readiness 分离（2026-12 审阅 C2）。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class HealthReadyTest(unittest.TestCase):
    def test_health_uses_real_version_not_hardcoded(self):
        from backend import main
        payload = main._ready_payload()
        self.assertNotEqual(payload["version"], "2.0.0")
        self.assertIn("failed_modules", payload)
        self.assertIn("db_ok", payload)

    def test_ready_payload_shape_and_degraded_on_failure(self):
        from backend import main
        with patch.object(main, "_module_registry") as registry:
            registry.failed_modules.return_value = ["config: boom"]
            payload = main._ready_payload()
        self.assertEqual(payload["status"], "degraded")
        self.assertEqual(payload["failed_modules"], ["config: boom"])

    def test_launcher_polls_ready_endpoint(self):
        import launcher
        src = Path(launcher.__file__).read_text(encoding="utf-8")
        self.assertIn("/api/ready", src)
        self.assertIn("wait_ready", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
