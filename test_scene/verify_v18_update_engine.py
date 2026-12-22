# -*- coding: utf-8 -*-
"""V18 更新引擎回归：manifest 校验、计划、暂存安全、launcher 应用指针。"""
from __future__ import annotations

import hashlib
import io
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


class _FakeResponse:
    def __init__(self, chunks, headers=None, status=200):
        self.status_code = status
        self.headers = dict(headers or {})
        self._chunks = [bytes(c) for c in chunks]

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def iter_content(self, chunk_size=1024):
        for chunk in self._chunks:
            yield chunk


def _zip_bytes(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return buf.getvalue()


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

    def test_installer_size_optional_and_validated(self):
        old = mf.validate_payload(_payload())
        self.assertNotIn("size", old["installer"], "旧 manifest 缺 size 仍须兼容")
        new_payload = _payload()
        new_payload["installer"]["size"] = 142274408
        validated = mf.validate_payload(new_payload)
        self.assertEqual(validated["installer"]["size"], 142274408)
        for bad_size in (0, -1, "bad", 2 * 1024 * 1024 * 1024 + 1):
            bad = _payload()
            bad["installer"]["size"] = bad_size
            with self.assertRaises(mf.ManifestError, msg=str(bad_size)):
                mf.validate_payload(bad)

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


class ProgressDownloadTest(unittest.TestCase):
    def test_download_file_reports_manifest_and_header_and_unknown_total(self):
        from unittest.mock import patch

        data = b"abcdef"
        sha = hashlib.sha256(data).hexdigest()
        cases = [
            (len(data), {}, len(data), "manifest size"),
            (0, {"Content-Length": str(len(data))}, len(data), "Content-Length"),
            (0, {}, 0, "未知大小"),
        ]
        for expected_size, headers, total, label in cases:
            with self.subTest(label), tempfile.TemporaryDirectory() as td:
                dest = Path(td) / "payload.bin"
                events = []
                resp = _FakeResponse([data[:3], data[3:]], headers=headers)
                with patch.object(stager.http_trust, "get", return_value=resp):
                    out = stager.download_file(
                        "https://example.com/payload.bin", dest,
                        expected_sha256=sha, expected_size=expected_size,
                        on_progress=lambda d, t: events.append((d, t)))
                self.assertEqual(out, dest)
                self.assertEqual(dest.read_bytes(), data)
                self.assertEqual([d for d, _ in events], [0, 3, len(data)])
                self.assertTrue(all(t == total for _, t in events), events)

    def test_stage_update_emits_overall_download_and_extract_events(self):
        import os
        from unittest.mock import patch

        app_zip = _zip_bytes({"app/a.txt": "app-data"})
        deps_zip = _zip_bytes({"deps/d.txt": "deps-data"})
        installer_bytes = b"installer-payload-" * 64
        app_url = "https://example.com/app.zip"
        deps_url = "https://example.com/deps.zip"
        inst_url = "https://example.com/XuanInstaller.exe"
        payloads = {app_url: app_zip, deps_url: deps_zip,
                    inst_url: installer_bytes}

        def fake_get(url, **kwargs):
            data = payloads[url]
            cut = max(1, len(data) // 2)
            return _FakeResponse([data[:cut], data[cut:]],
                                 {"Content-Length": str(len(data))})

        artifacts = [
            {"kind": "app", "id": "app-18.0.2",
             "sha256": hashlib.sha256(app_zip).hexdigest(),
             "size": len(app_zip), "urls": [app_url]},
            {"kind": "deps", "id": "deps-base",
             "sha256": hashlib.sha256(deps_zip).hexdigest(),
             "size": len(deps_zip), "urls": [deps_url]},
        ]
        installer = {
            "version": "18.0.2",
            "sha256": hashlib.sha256(installer_bytes).hexdigest(),
            "size": len(installer_bytes),
            "urls": [inst_url],
        }
        total = len(app_zip) + len(deps_zip)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = {"XUAN_CACHE_DIR": str(root / "cache")}
            with patch.dict(os.environ, env, clear=False), \
                    patch.object(stager.http_trust, "get", side_effect=fake_get):
                events = []
                out = stager.stage_update(artifacts, None, "txn_progress",
                                          on_progress=events.append)
                self.assertEqual(len(out["artifacts"]), 2)
                self.assertEqual(out["artifacts"][0]["kind"], "app")
                self.assertTrue(
                    (Path(out["staging_dir"]) / "app" / "unpacked"
                     / "app" / "a.txt").is_file())
                downloads = [e for e in events if e["event"] == "download"]
                self.assertEqual(downloads[0]["kind"], "app")
                self.assertEqual(downloads[0]["downloaded"], 0)
                self.assertEqual(downloads[0]["total"], total)
                self.assertEqual(downloads[0]["count"], 2)
                app_last = [e for e in downloads if e["kind"] == "app"][-1]
                self.assertEqual(app_last["downloaded"], len(app_zip))
                deps_first = [e for e in downloads if e["kind"] == "deps"][0]
                self.assertEqual(deps_first["downloaded"], len(app_zip))
                deps_last = [e for e in downloads if e["kind"] == "deps"][-1]
                self.assertEqual(deps_last["downloaded"], total)
                self.assertEqual(deps_last["total"], total)
                extract_events = [e for e in events
                                  if e["event"] in ("extracting", "extracted")]
                self.assertEqual(
                    [(e["event"], e["kind"], e["index"]) for e in extract_events],
                    [("extracting", "app", 1), ("extracted", "app", 1),
                     ("extracting", "deps", 2), ("extracted", "deps", 2)])
                self.assertEqual(extract_events[-1]["downloaded"], total)
                self.assertEqual(extract_events[-1]["extracted"], 2)

                events2 = []
                out2 = stager.stage_update([], installer, "txn_installer",
                                           on_progress=events2.append)
                self.assertTrue(Path(out2["installer"]).is_file())
                self.assertEqual(Path(out2["installer"]).read_bytes(),
                                 installer_bytes)
                self.assertTrue(events2)
                self.assertTrue(all(e["event"] == "download"
                                    and e["kind"] == "installer"
                                    for e in events2))
                self.assertEqual(events2[0]["downloaded"], 0)
                self.assertEqual(events2[0]["total"], len(installer_bytes))
                self.assertEqual(events2[-1]["downloaded"], len(installer_bytes))
                self.assertEqual(events2[-1]["total"], len(installer_bytes))


class ServiceProgressTest(unittest.TestCase):
    @staticmethod
    def _env(root: Path) -> dict:
        return {
            "XUAN_INSTALL_ROOT": str(root),
            "XUAN_DATA_ROOT": str(root / "data"),
            "XUAN_STATE_DIR": str(root / "state"),
            "XUAN_CACHE_DIR": str(root / "cache"),
        }

    @staticmethod
    def _manifest(*, installer=None, min_launcher="18.0.0"):
        return {
            "channel": "stable",
            "_manifest_url": "https://example.com/latest.json",
            "release": {"version": "18.0.2", "commit": "abc123",
                        "min_launcher": min_launcher},
            "artifacts": {
                "app": {"id": "app-18.0.2", "sha256": "a" * 64,
                        "size": 100_000_000,
                        "urls": ["https://example.com/app.zip"]},
                "deps": {"id": "deps-base", "sha256": "b" * 64,
                         "size": 20_000_000,
                         "urls": ["https://example.com/deps.zip"]},
            },
            "installer": installer,
        }

    @staticmethod
    def _progress_snapshot() -> dict:
        from backend.services.update_v18 import state as st
        state = st.load_update_state()
        return {key: state.get(key) for key in
                ("phase", "percent", "downloaded", "total", "message")}

    def test_app_stage_reports_percent_bytes_and_extracting(self):
        import os
        from unittest.mock import patch
        from backend.services.update_v18 import service, state as st

        snapshots = []

        def fake_stage(artifacts, installer, txn, on_progress=None):
            snapshots.append(self._progress_snapshot())
            on_progress({"event": "download", "kind": "app",
                         "downloaded": 0, "total": 120_000_000,
                         "index": 1, "count": 2})
            on_progress({"event": "download", "kind": "app",
                         "downloaded": 50_000_000, "total": 120_000_000,
                         "index": 1, "count": 2})
            snapshots.append(self._progress_snapshot())
            on_progress({"event": "extracting", "kind": "app", "index": 1,
                         "count": 2, "downloaded": 100_000_000,
                         "total": 120_000_000})
            snapshots.append(self._progress_snapshot())
            on_progress({"event": "extracted", "kind": "app", "index": 1,
                         "count": 2, "downloaded": 100_000_000,
                         "total": 120_000_000, "extracted": 1})
            snapshots.append(self._progress_snapshot())
            on_progress({"event": "download", "kind": "deps",
                         "downloaded": 120_000_000, "total": 120_000_000,
                         "index": 2, "count": 2})
            snapshots.append(self._progress_snapshot())
            return {"txn": txn, "staging_dir": str(Path(root_path)
                                                   / "cache" / "staging" / txn),
                    "artifacts": [], "installer": ""}

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            root_path = root
            env = self._env(root)
            manifest = self._manifest()
            install = {
                "schema": 1, "installer": {"version": "18.0.0"},
                "app": {"version": "18.0.1", "id": "app-18.0.1"},
                "deps": {},
            }
            with patch.dict(os.environ, env, clear=False), \
                    patch.object(service.src, "load_manifest",
                                 return_value=manifest), \
                    patch.object(service, "_PROGRESS_THROTTLE_SECONDS", 0.0), \
                    patch.object(service.stager, "stage_update",
                                 side_effect=fake_stage):
                st.save_install_state(install)
                result = service.stage_update("stable")
                self.assertTrue(result["ok"], result)
                self.assertEqual(result["mode"], "app")
                state = st.load_update_state()
                self.assertEqual(state["phase"], "staged")
                self.assertEqual(state["percent"], 100)
                self.assertEqual(state["downloaded"], 120_000_000)
                self.assertEqual(state["total"], 120_000_000)
                self.assertEqual(state["target"]["app_id"], "app-18.0.2")
                self.assertEqual(service.status()["percent"], 100)
                self.assertFalse((root / "app").exists(),
                                 "进度上报不能修改安装目录")

        self.assertEqual(snapshots[0]["phase"], "downloading")
        self.assertEqual(snapshots[0]["percent"], 0)
        self.assertEqual(snapshots[0]["total"], 120_000_000)
        self.assertIn("正在下载更新", snapshots[0]["message"])
        self.assertEqual(snapshots[1]["percent"], 36)
        self.assertEqual(snapshots[1]["downloaded"], 50_000_000)
        self.assertEqual(snapshots[1]["total"], 120_000_000)
        self.assertIn("正在下载程序（1/2）", snapshots[1]["message"])
        self.assertIn("50.0 / 120.0 MB", snapshots[1]["message"])
        self.assertEqual(snapshots[2]["phase"], "extracting")
        self.assertEqual(snapshots[2]["percent"], 73)
        self.assertEqual(snapshots[2]["downloaded"], 100_000_000)
        self.assertIn("正在解压更新程序（1/2）", snapshots[2]["message"])
        self.assertEqual(snapshots[3]["percent"], 77)
        self.assertEqual(snapshots[4]["phase"], "downloading")
        self.assertEqual(snapshots[4]["percent"], 92)
        self.assertIn("正在下载运行依赖（2/2）", snapshots[4]["message"])
        self.assertIn("120.0 / 120.0 MB", snapshots[4]["message"])

    def test_installer_stage_handles_legacy_manifest_without_size(self):
        import os
        from unittest.mock import patch
        from backend.services.update_v18 import service, state as st

        total = 142_274_408
        snapshots = []

        def fake_stage(artifacts, installer, txn, on_progress=None):
            self.assertEqual(artifacts, [])
            self.assertEqual(installer["version"], "18.0.2")
            snapshots.append(self._progress_snapshot())
            on_progress({"event": "download", "kind": "installer",
                         "downloaded": 10_000_000, "total": 0})
            snapshots.append(self._progress_snapshot())
            on_progress({"event": "download", "kind": "installer",
                         "downloaded": 71_137_204, "total": total})
            snapshots.append(self._progress_snapshot())
            on_progress({"event": "download", "kind": "installer",
                         "downloaded": total, "total": total})
            snapshots.append(self._progress_snapshot())
            return {"txn": txn,
                    "staging_dir": str(root_path / "cache" / "staging" / txn),
                    "artifacts": [],
                    "installer": str(root_path / "cache" / "staging" / txn
                                     / "installer" / "XuanInstaller.exe")}

        with tempfile.TemporaryDirectory() as td:
            root_path = Path(td)
            env = self._env(root_path)
            installer = {
                "version": "18.0.2", "sha256": "d" * 64,
                "urls": ["https://example.com/XuanInstaller_V0.18.2.exe"],
            }
            manifest = self._manifest(installer=installer)
            install = {
                "schema": 1, "installer": {"version": "17.0.0"},
                "app": {"version": "17.0.1"},
            }
            with patch.dict(os.environ, env, clear=False), \
                    patch.object(service.src, "load_manifest",
                                 return_value=manifest), \
                    patch.object(service, "_PROGRESS_THROTTLE_SECONDS", 0.0), \
                    patch.object(service.stager, "stage_update",
                                 side_effect=fake_stage):
                st.save_install_state(install)
                result = service.stage_update("stable")
                self.assertTrue(result["ok"], result)
                self.assertEqual(result["mode"], "installer")
                state = st.load_update_state()
                self.assertEqual(state["phase"], "staged-installer")
                self.assertEqual(state["percent"], 100)
                self.assertEqual(state["downloaded"], total)
                self.assertEqual(state["total"], total)
                self.assertEqual(state["target"]["mode"], "installer")
                self.assertIn("安装包已暂存", state["message"])

        self.assertEqual(snapshots[0]["phase"], "downloading-installer")
        self.assertEqual(snapshots[0]["total"], 0)
        self.assertEqual(snapshots[1]["percent"], 0)
        self.assertEqual(snapshots[1]["downloaded"], 10_000_000)
        self.assertEqual(snapshots[1]["total"], 0)
        self.assertIn("已下载 10.0 MB", snapshots[1]["message"])
        self.assertEqual(snapshots[2]["percent"], 49)
        self.assertEqual(snapshots[2]["total"], total)
        self.assertIn("正在下载完整安装包", snapshots[2]["message"])
        self.assertIn("71.1 / 142.3 MB", snapshots[2]["message"])
        self.assertEqual(snapshots[3]["percent"], 98)
        self.assertIn("正在校验安装包完整性", snapshots[3]["message"])

    def test_real_stager_and_service_surface_intermediate_installer_progress(self):
        import os
        from unittest.mock import patch
        from backend.services.update_v18 import service, state as st

        chunks = [b"a" * 1_000_000, b"b" * 1_000_000,
                  b"c" * 1_000_000, b"d" * 1_000_000]
        payload = b"".join(chunks)
        total = len(payload)
        seen = []

        class _ObservedStream(_FakeResponse):
            def iter_content(self, chunk_size=1024):
                for index, chunk in enumerate(self._chunks):
                    if index:
                        seen.append(ServiceProgressTest._progress_snapshot())
                    yield chunk

        response = _ObservedStream(
            chunks, headers={"Content-Length": str(total)})
        installer = {
            "version": "18.0.2",
            "sha256": hashlib.sha256(payload).hexdigest(),
            "size": total,
            "urls": ["https://example.com/XuanInstaller_V0.18.2.exe"],
        }
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = self._env(root)
            manifest = self._manifest(installer=installer)
            install = {
                "schema": 1, "installer": {"version": "17.0.0"},
                "app": {"version": "17.0.1"},
            }
            with patch.dict(os.environ, env, clear=False), \
                    patch.object(service.src, "load_manifest",
                                 return_value=manifest), \
                    patch.object(service, "_PROGRESS_THROTTLE_SECONDS", 0.0), \
                    patch.object(service.stager.http_trust, "get",
                                 return_value=response):
                st.save_install_state(install)
                result = service.stage_update("stable")
                self.assertTrue(result["ok"], result)
                self.assertEqual(result["mode"], "installer")
                final_state = st.load_update_state()
                self.assertEqual(final_state["phase"], "staged-installer")
                self.assertEqual(final_state["percent"], 100)
                self.assertEqual(final_state["downloaded"], total)
                self.assertEqual(final_state["total"], total)
                staged_exe = Path(final_state["installer"])
                self.assertTrue(staged_exe.is_file())
                self.assertEqual(staged_exe.read_bytes(), payload)

        self.assertEqual([item["phase"] for item in seen],
                         ["downloading-installer"] * 3)
        self.assertEqual([item["percent"] for item in seen], [24, 49, 73])
        self.assertEqual([item["downloaded"] for item in seen],
                         [1_000_000, 2_000_000, 3_000_000])
        self.assertTrue(all(item["total"] == total for item in seen))
        self.assertIn("1.0 / 4.0 MB", seen[0]["message"])
        self.assertIn("正在下载完整安装包", seen[0]["message"])

    def test_progress_throttles_writes_and_error_clears_fields(self):
        import os
        from unittest.mock import patch
        from backend.services.update_v18 import service, state as st

        progress = service._StageProgress(
            "installer", installer={"size": 1000}, throttle=0.2)
        clock = [0.0]
        with patch.object(service, "_monotonic",
                          side_effect=lambda: clock[0]), \
                patch.object(service.st, "update_phase") as update_mock:
            progress.start_fields("downloading-installer")
            for at, downloaded in ((0.1, 50), (0.15, 100), (0.25, 150),
                                   (0.30, 200), (0.50, 250)):
                clock[0] = at
                progress.handle({"event": "download", "kind": "installer",
                                 "downloaded": downloaded, "total": 1000})
            self.assertEqual(update_mock.call_count, 2)
            self.assertEqual([call.kwargs["percent"]
                              for call in update_mock.call_args_list],
                             [14, 24])

        def failing_stage(artifacts, installer, txn, on_progress=None):
            on_progress({"event": "download", "kind": "app",
                         "downloaded": 50_000_000, "total": 120_000_000,
                         "index": 1, "count": 2})
            raise mf.ManifestError("模拟网络中断")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = self._env(root)
            manifest = self._manifest()
            install = {
                "schema": 1, "installer": {"version": "18.0.0"},
                "app": {"version": "18.0.1", "id": "app-18.0.1"},
                "deps": {},
            }
            with patch.dict(os.environ, env, clear=False), \
                    patch.object(service.src, "load_manifest",
                                 return_value=manifest), \
                    patch.object(service, "_PROGRESS_THROTTLE_SECONDS", 0.0), \
                    patch.object(service.stager, "stage_update",
                                 side_effect=failing_stage):
                st.save_install_state(install)
                result = service.stage_update("stable")
                self.assertFalse(result["ok"])
                self.assertIn("模拟网络中断", result["message"])
                state = st.load_update_state()
                self.assertEqual(state["phase"], "error")
                self.assertEqual(state["percent"], 0)
                self.assertEqual(state["downloaded"], 0)
                self.assertEqual(state["total"], 0)
                self.assertIn("暂存失败", state["message"])
                self.assertIn("模拟网络中断", state["error"])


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
