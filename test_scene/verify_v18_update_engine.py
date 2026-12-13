# -*- coding: utf-8 -*-
"""V18 更新引擎回归：manifest 校验、计划、暂存安全、launcher 应用指针。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.services.update_v18 import manifest as mf  # noqa: E402
from backend.services.update_v18 import stager  # noqa: E402


def _payload(version="18.0.0", app_id="app-18.0.0-a1b2c3d"):
    return {
        "schema": 1,
        "channel": "stable",
        "release": {"version": version, "commit": "a1b2c3d",
                    "min_launcher": "18.0.0"},
        "artifacts": {
            "app": {"id": app_id, "sha256": "a" * 64, "size": 10,
                    "urls": ["https://example.com/app.zip"]},
            "deps": {"id": "deps-cp312-win_amd64-abc", "sha256": "b" * 64,
                     "size": 20, "urls": ["https://example.com/deps.zip"]},
        },
        "installer": {"version": version, "sha256": "c" * 64,
                      "urls": ["https://example.com/XuanInstaller.exe"]},
        "rollout": {"percent": 100},
    }


class ManifestTest(unittest.TestCase):
    def test_validate_and_plan(self):
        payload = mf.validate_payload(_payload())
        install = {"app": {"version": "17.0.0", "id": "old"},
                   "installer": {"version": "17.0.0"}}
        # min_launcher 与当前不同 -> 应走 installer
        plan = mf.build_update_plan(install, payload)
        self.assertEqual(plan["mode"], "installer")
        plan2 = mf.build_update_plan({"installer": {"version": "18.0.0"}}, payload)
        self.assertEqual([a["kind"] for a in plan2["artifacts"]],
                         ["app", "deps"])

    def test_bad_schema_rejected(self):
        bad = _payload()
        bad["artifacts"]["app"]["urls"] = ["http://example.com/a.zip"]
        with self.assertRaises(mf.ManifestError):
            mf.validate_payload(bad)
        bad2 = _payload()
        bad2["artifacts"]["app"]["sha256"] = "not-sha"
        with self.assertRaises(mf.ManifestError):
            mf.validate_payload(bad2)

    def test_load_envelope_patched_verify(self):
        payload = _payload()
        envelope = {"payload": payload, "signature": "x", "key_id": ""}
        old = mf.verify_ed25519
        mf.verify_ed25519 = lambda *_a, **_k: None
        try:
            data = mf.load_envelope(envelope, public_keys={"": "x"})
        finally:
            mf.verify_ed25519 = old
        self.assertEqual(data["channel"], "stable")
        self.assertEqual(data["artifacts"]["app"]["id"], "app-18.0.0-a1b2c3d")


class SafeZipTest(unittest.TestCase):
    def test_rejects_path_traversal_and_symlink(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bad = root / "bad.zip"
            with zipfile.ZipFile(bad, "w") as zf:
                zf.writestr("../evil.txt", "x")
            with self.assertRaises(mf.ManifestError):
                stager.safe_extract_zip(bad, root / "out")
            link = root / "link.zip"
            with zipfile.ZipFile(link, "w") as zf:
                info = zipfile.ZipInfo("link")
                info.external_attr = (0o120777 << 16)
                zf.writestr(info, "target")
            with self.assertRaises(mf.ManifestError):
                stager.safe_extract_zip(link, root / "out2")

    def test_extracts_normal_zip(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            good = root / "good.zip"
            with zipfile.ZipFile(good, "w") as zf:
                zf.writestr("backend/main.py", "print(1)\n")
                zf.writestr("ui/main.py", "print(2)\n")
            out = stager.safe_extract_zip(good, root / "out")
            self.assertTrue((out / "backend" / "main.py").is_file())
            self.assertTrue((out / "ui" / "main.py").is_file())


class LauncherApplyTest(unittest.TestCase):
    def test_apply_staged_update_switches_active_slot(self):
        import launcher

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            state = base / "state"
            state.mkdir()
            staging = base / "cache" / "staging" / "txn"
            (staging / "app" / "unpacked" / "backend").mkdir(parents=True)
            (staging / "app" / "unpacked" / "backend" / "main.py").write_text(
                "x", encoding="utf-8")
            install = {"schema": 1, "active": {"app": "app-17"},
                       "app": {"version": "17.0.0"}}
            (state / "install.json").write_text(json.dumps(install), encoding="utf-8")
            update = {"phase": "apply-requested", "txn": "txn",
                      "staged_dir": str(staging),
                      "target": {"version": "18.0.0", "channel": "stable",
                                 "commit": "abc", "app_id": "app-18.0.0"}}
            (state / "update.json").write_text(json.dumps(update), encoding="utf-8")
            self.assertTrue(launcher._apply_staged_v18_update(str(base)))
            new_install = json.loads((state / "install.json").read_text(encoding="utf-8"))
            self.assertEqual(new_install["active"]["app"], "app-18.0.0")
            self.assertEqual(new_install["app"]["version"], "18.0.0")
            self.assertTrue((base / "app" / "versions" / "app-18.0.0"
                             / "backend" / "main.py").is_file())
            self.assertEqual(json.loads((state / "update.json")
                                        .read_text(encoding="utf-8"))["phase"], "done")

    def test_check_v18_request(self):
        import launcher

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            (base / "state").mkdir()
            (base / "state" / "update.json").write_text(
                json.dumps({"phase": "apply-requested"}), encoding="utf-8")
            req = launcher._check_v18_update_request(str(base))
            self.assertEqual(req.get("mode"), "v18-update")


if __name__ == "__main__":
    unittest.main(verbosity=2)
