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
from backend.runtime import app_paths  # noqa: E402
from backend.utils import get_real_path  # noqa: E402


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


class V18PathsTest(unittest.TestCase):
    def test_data_and_assets_paths(self):
        import os
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "state").mkdir()
            (root / "app" / "versions" / "app-18.0.0").mkdir(parents=True)
            (root / "assets" / "versions" / "assets-abc" / "ppocrv5").mkdir(parents=True)
            (root / "state" / "install.json").write_text(json.dumps({
                "schema": 1,
                "active": {"app": "app-18.0.0", "assets": "assets-abc"},
                "assets": {"slot": "assets-abc"},
            }), encoding="utf-8")
            env = {
                "XUAN_INSTALL_ROOT": str(root),
                "XUAN_APP_DIR": str(root / "app" / "versions" / "app-18.0.0"),
                "XUAN_DATA_ROOT": str(root / "data"),
                "XUAN_LOG_ROOT": "",
                "XUAN_SCREENSHOTS_ROOT": "",
                "XUAN_STATE_DIR": str(root / "state"),
                "XUAN_CACHE_DIR": str(root / "cache"),
                "XUAN_ASSETS_DIR": str(root / "assets" / "versions" / "assets-abc"),
            }
            with patch.dict(os.environ, env, clear=False):
                self.assertEqual(app_paths.config_dir(), root / "data" / "config")
                self.assertEqual(app_paths.database_path(), root / "data" / "database.db")
                self.assertEqual(Path(get_real_path("config/Config_1.json")),
                                 root / "data" / "config" / "Config_1.json")
                self.assertEqual(Path(get_real_path("log/x.log")),
                                 root / "data" / "log" / "x.log")
                self.assertEqual(Path(get_real_path("bin/ppocrv5/det.onnx")),
                                 root / "assets" / "versions" / "assets-abc"
                                 / "ppocrv5" / "det.onnx")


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
        # launcher 已满足 min_launcher -> app-only 更新，不应强制安装包
        plan3 = mf.build_update_plan(
            {"installer": {"version": "18.0.1"}, "app": {"version": "18.0.0",
                                                        "id": "old"}}, payload)
        self.assertEqual(plan3["mode"], "app")
        self.assertFalse(plan3["requires_installer"])

    def test_slot_only_app_state_does_not_repeat_same_update(self):
        """0.18.3 早期 install.json 的 app 只有 slot 没有 id，不能再次提示 0.18.3。"""
        payload = mf.validate_payload(_payload())
        install = {
            "installer": {"version": "18.0.0"},
            "app": {"version": "18.0.0", "slot": "app-18.0.0-a1b2c3d"},
            "deps": {"slot": "deps-cp312-win_amd64-abc"},
        }
        plan = mf.build_update_plan(install, payload)
        self.assertTrue(plan["noop"], plan)
        self.assertEqual(plan["artifacts"], [])
        self.assertTrue(mf.artifact_is_current(
            {"app": {"slot": "app-18.0.0-a1b2c3d"}}, "app", "app-18.0.0-a1b2c3d"))
        self.assertFalse(mf.artifact_is_current(
            {"app": {"id": "app-17", "slot": "app-18.0.0-a1b2c3d"}},
            "app", "app-18.0.0-a1b2c3d"),
            "有 id 时必须以 id 为准")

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


class ServiceStageTest(unittest.TestCase):
    def test_stage_writes_state_without_touching_install(self):
        import os
        from unittest.mock import patch
        from backend.services.update_v18 import service, state as st

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = {
                "XUAN_INSTALL_ROOT": str(root),
                "XUAN_DATA_ROOT": str(root / "data"),
                "XUAN_LOG_ROOT": "",
                "XUAN_SCREENSHOTS_ROOT": "",
                "XUAN_STATE_DIR": str(root / "state"),
                "XUAN_CACHE_DIR": str(root / "cache"),
            }
            with patch.dict(os.environ, env, clear=False):
                manifest = {
                    "channel": "stable", "_manifest_url": "https://example/latest.json",
                    "release": {"version": "18.0.1", "commit": "abc",
                                "min_launcher": "18.0.0"},
                    "artifacts": {
                        "app": {"id": "app-18.0.1", "sha256": "a" * 64,
                                "size": 1, "urls": ["https://example/app.zip"]},
                    },
                    "installer": None,
                }
                install = {"schema": 1, "installer": {"version": "18.0.0"},
                           "app": {"version": "18.0.0", "id": "app-18.0.0"}}
                st.save_install_state(install)
                staged = {"txn": "txn", "staging_dir": str(root / "cache" / "staging" / "txn"),
                          "artifacts": [], "installer": ""}
                with patch.object(service.src, "load_manifest", return_value=manifest), \
                        patch.object(service.stager, "stage_update", return_value=staged):
                    result = service.stage_update("stable")
                self.assertTrue(result["ok"], result)
                update = st.load_update_state()
                self.assertEqual(update["phase"], "staged")
                self.assertEqual(update["target"]["version"], "18.0.1")
                self.assertEqual(update["target"]["app_id"], "app-18.0.1")
                self.assertFalse((root / "app").exists(), "暂存阶段不能生成 install app slot")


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
            (staging / "app" / "unpacked" / "src").mkdir(parents=True)
            (staging / "app" / "unpacked" / "src" / "database.db").write_bytes(b"new-db")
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
            self.assertEqual(new_install["app"]["id"], "app-18.0.0")
            self.assertEqual(new_install["app"]["version"], "18.0.0")
            self.assertTrue((base / "app" / "versions" / "app-18.0.0"
                             / "backend" / "main.py").is_file())
            self.assertEqual((base / "data" / "database.db").read_bytes(), b"new-db",
                             "app 更新必须覆盖开发者 database")
            self.assertEqual(json.loads((state / "update.json")
                                        .read_text(encoding="utf-8"))["phase"], "applied")
            launcher._mark_v18_healthy(str(base))
            marked = json.loads((state / "install.json").read_text(encoding="utf-8"))
            self.assertFalse(marked["pending_health"])
            self.assertEqual(json.loads((state / "update.json")
                                        .read_text(encoding="utf-8"))["phase"], "done")

    def test_recover_pending_health_switches_back(self):
        import launcher

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            (base / "state").mkdir()
            install = {
                "schema": 1,
                "active": {"app": "app-18.0.0", "deps": "deps-new"},
                "app": {"version": "18.0.0", "slot": "app-18.0.0"},
                "deps": {"id": "deps-new"},
                "pending_health": True,
                "health_attempted": True,
                "previous": {
                    "active": {"app": "app-17.0.0", "deps": "deps-old"},
                    "app": {"version": "17.0.0", "slot": "app-17.0.0"},
                    "deps": {"id": "deps-old"},
                    "assets": {},
                },
            }
            (base / "state" / "install.json").write_text(json.dumps(install),
                                                         encoding="utf-8")
            self.assertTrue(launcher._recover_pending_v18_update(str(base)))
            recovered = json.loads((base / "state" / "install.json")
                                   .read_text(encoding="utf-8"))
            self.assertEqual(recovered["active"]["app"], "app-17.0.0")
            self.assertFalse(recovered["pending_health"])

    def test_first_health_attempt_does_not_prematurely_rollback(self):
        import launcher

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            (base / "state").mkdir()
            install = {
                "schema": 1, "active": {"app": "app-18.1.0"},
                "app": {"version": "18.1.0"}, "pending_health": True,
                "health_attempted": False,
                "previous": {"active": {"app": "app-18.0.0"},
                             "app": {"version": "18.0.0"}},
            }
            path = base / "state" / "install.json"
            path.write_text(json.dumps(install), encoding="utf-8")
            self.assertFalse(launcher._recover_pending_v18_update(str(base)))
            first = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(first["active"]["app"], "app-18.1.0")
            self.assertTrue(first["health_attempted"])
            self.assertTrue(launcher._recover_pending_v18_update(str(base)))
            second = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(second["active"]["app"], "app-18.0.0")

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
