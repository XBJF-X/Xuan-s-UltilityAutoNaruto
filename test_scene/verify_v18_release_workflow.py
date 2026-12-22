# -*- coding: utf-8 -*-
"""V18 发布安全链路回归：staging 只产预发布，promote 才能改 stable。

重构后的职责：

- ``release.yml``：构建/签名/上传 **prerelease 或 draft**；绝不部署 Pages、
  绝不抢 ``latest``；
- ``promote-release.yml``：下载预发布资产，验签 + SHA256，部署 Pages stable
  （github-pages environment 审批），再把 Release 提升为正式/latest；
- ``build/verify_update_release.py``：可单独测试的验签/资产校验脚本。
"""
from __future__ import annotations

import hashlib
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import yaml  # noqa: E402

from backend.services.update_v18.sources import DEFAULT_MANIFEST_URL  # noqa: E402
from backend.services.update_v18 import manifest as mf  # noqa: E402


class ReleaseWorkflowStagingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = ROOT / ".github" / "workflows" / "release.yml"
        cls.text = path.read_text(encoding="utf-8")
        cls.data = yaml.safe_load(cls.text)

    def test_release_workflow_never_deploys_pages(self):
        permissions = self.data.get("permissions") or {}
        self.assertEqual(permissions.get("contents"), "write")
        self.assertNotIn("pages", permissions,
                         "release.yml 不得申请 Pages 写权限")
        self.assertNotIn("id-token", permissions,
                         "release.yml 不得申请 Pages OIDC 权限")
        jobs = self.data["jobs"]
        self.assertNotIn("deploy-pages", jobs,
                         "Pages stable 只能由 promote-release.yml 部署")
        all_uses = [step.get("uses", "")
                    for job in jobs.values()
                    for step in (job.get("steps") or [])]
        self.assertFalse(any(u.startswith("actions/deploy-pages") for u in all_uses))
        self.assertFalse(any(u.startswith("actions/upload-pages-artifact")
                             for u in all_uses))
        self.assertFalse(any(u.startswith("actions/configure-pages")
                             for u in all_uses))

    def test_release_upload_is_staging_only(self):
        steps = self.data["jobs"]["build"]["steps"]
        releases = [s for s in steps
                    if str(s.get("uses", "")).startswith(
                        "softprops/action-gh-release")]
        self.assertEqual(len(releases), 1)
        with_ = releases[0]["with"]
        self.assertIs(with_.get("make_latest"), False,
                      "上传 Release 时必须 make_latest=false")
        self.assertIn("inputs.draft", str(with_.get("draft")))
        self.assertIn("inputs.draft", str(with_.get("prerelease")))
        self.assertIn("latest.json", with_.get("files", ""))

    def test_release_env_installs_minidevice_before_regression(self):
        """minidevice 不在 PyPI；release 回归和 runtime 自检都需要它。"""
        steps = self.data["jobs"]["build"]["steps"]
        names = [step.get("name", "") for step in steps]
        self.assertIn("安装 minidevice（运行时依赖，非 PyPI）", names)
        install_idx = next(i for i, step in enumerate(steps)
                           if step.get("name") == "安装 minidevice（运行时依赖，非 PyPI）")
        reg_idx = next(i for i, step in enumerate(steps)
                       if step.get("name") == "回归")
        self.assertLess(install_idx, reg_idx)
        self.assertIn("minidevice @ git+https://github.com/NakanoSanku/minidevice.git",
                      str(steps[install_idx].get("run", "")))

    def test_min_launcher_has_stable_fallback_for_tag_pushes(self):
        """tag push 没有 inputs：0.18.5 起 launcher 变更，必须默认到 0.18.5 走完整包。"""
        self.assertEqual((self.data.get("env") or {}).get("V18_MIN_LAUNCHER"),
                         "0.18.5")
        self.assertIn("--scheduled-wake", self.text)
        self.assertIn("inputs.min_launcher || env.V18_MIN_LAUNCHER", self.text)

    def test_dispatch_supports_draft_but_no_pages_switch(self):
        dispatch = self.data[True]["workflow_dispatch"]["inputs"]  # PyYAML 的 on -> True
        self.assertIn("draft", dispatch)
        self.assertNotIn("publish_pages", dispatch,
                         "Pages 发布不能再由 release.yml 开关控制")
        self.assertNotIn("make_latest", dispatch,
                         "latest 只能由 promote-release.yml 设置")

    def test_ci_downloads_ocr_models_with_checksums(self):
        names = [step.get("name", "")
                 for step in self.data["jobs"]["build"]["steps"]]
        self.assertIn("下载 OCR 模型", names,
                      "Actions 是全新 checkout，必须在构建前下载 ONNX 模型")
        text = self.text
        for sha in (
            "d73e0058b7a8086bbd57f3d10b8bcd4ff95363f67e06e2762b5e814fe9c9410e",
            "5435fd747c9e0efe15a96d0b378d5bd157e9492ed8fd80edf08f30d02fa24634",
            "8f2516d536b003c4caead6e87bcc2ebb3e2427e2ea0ded7717a4aadac8adb7a2",
        ):
            self.assertIn(sha, text, "CI 必须校验模型/字典 SHA-256")

    def test_onnx_ignored_but_dictionary_versioned(self):
        ignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("/bin/ppocrv5/*.onnx", ignore)
        self.assertNotIn("\n/bin/ppocrv5/\n", ignore)
        dict_path = ROOT / "bin" / "ppocrv5" / "ppocrv5_dict.txt"
        self.assertTrue(dict_path.is_file(), "字典文本必须随代码提交")
        digest = hashlib.sha256(dict_path.read_bytes()).hexdigest()
        self.assertEqual(
            digest,
            "8f2516d536b003c4caead6e87bcc2ebb3e2427e2ea0ded7717a4aadac8adb7a2")

    def test_manifest_url_matches_project_pages_path(self):
        # 仓库是项目主页（不是 <user>.github.io），Pages 地址必须带仓库名。
        self.assertEqual(
            DEFAULT_MANIFEST_URL,
            "https://xbjf-x.github.io/Xuan-s-UltilityAutoNaruto/"
            "updates/stable/win-x64/latest.json")


class PromoteWorkflowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = ROOT / ".github" / "workflows" / "promote-release.yml"
        cls.text = path.read_text(encoding="utf-8")
        cls.data = yaml.safe_load(cls.text)

    def test_promote_has_pages_and_release_permissions(self):
        permissions = self.data.get("permissions") or {}
        self.assertEqual(permissions.get("pages"), "write")
        self.assertEqual(permissions.get("id-token"), "write")
        self.assertEqual(permissions.get("contents"), "write")

    def test_verify_checks_prerelease_and_assets(self):
        verify = self.data["jobs"].get("verify")
        self.assertIsNotNone(verify)
        text = yaml.safe_dump(verify, allow_unicode=True)
        self.assertIn("gh release download", text)
        self.assertIn("build/verify_update_release.py", text)
        self.assertIn("--make-latest", text)
        self.assertIn("MANIFEST_PUBLIC_KEY", yaml.safe_dump(self.data,
                                                            allow_unicode=True))
        self.assertIn("pre-release", text,
                      "verify 必须拒绝 draft，要求可公开测试的 prerelease")

    def test_pages_deploy_is_in_github_pages_environment(self):
        jobs = self.data["jobs"]
        deploy = jobs.get("deploy-pages")
        self.assertIsNotNone(deploy, "Pages 部署必须是独立 job")
        self.assertEqual(deploy.get("needs"), "verify")
        self.assertEqual((deploy.get("environment") or {}).get("name"),
                         "github-pages")
        uses = [step.get("uses") for step in deploy.get("steps") or []]
        self.assertIn("actions/deploy-pages@v4", uses)

    def test_verify_uploads_pages_artifact(self):
        steps = self.data["jobs"]["verify"]["steps"]
        upload = [s for s in steps
                  if s.get("uses") == "actions/upload-pages-artifact@v3"]
        self.assertEqual(len(upload), 1)
        self.assertEqual(upload[0]["with"]["path"], "build/pages")

    def test_finalize_promotes_release_after_pages_deploy(self):
        jobs = self.data["jobs"]
        finalize = jobs.get("finalize")
        self.assertIsNotNone(finalize)
        self.assertEqual(finalize.get("needs"), "deploy-pages")
        step = [s for s in finalize.get("steps") or []
                if s.get("name") == "更新 Release 状态（正式 / latest）"]
        self.assertEqual(len(step), 1)
        run = step[0].get("run", "")
        self.assertIn("gh api -X PATCH", run)
        self.assertIn("make_latest", run)
        self.assertIn("prerelease", run)
        self.assertIn('--repo "$GITHUB_REPOSITORY"', run,
                      "finalize 没有 checkout，gh 必须显式 --repo 才能定位 Release")


class VerifyReleaseScriptTest(unittest.TestCase):
    """直接测试 promote 使用的资产校验脚本。"""

    def _make_release(self, td: Path, *, with_installer: bool = True):
        from build.make_manifest import sign_payload
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey,
        )

        assets = td / "assets"
        assets.mkdir()
        key_path = td / "key.pem"
        key = Ed25519PrivateKey.generate()
        key_path.write_bytes(key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ))

        app = assets / "app-0.18.3.zip"
        app.write_bytes(b"app-bytes")
        dep = assets / "deps-cp312.zip"
        dep.write_bytes(b"deps-bytes")
        artifacts = {
            "app": {
                "id": "app-0.18.3",
                "sha256": hashlib.sha256(app.read_bytes()).hexdigest(),
                "size": app.stat().st_size,
                "urls": ["https://example.invalid/releases/download/v0.18.3/"
                         "app-0.18.3.zip"],
            },
            "deps": {
                "id": "deps-cp312",
                "sha256": hashlib.sha256(dep.read_bytes()).hexdigest(),
                "size": dep.stat().st_size,
                "urls": ["https://example.invalid/releases/download/v0.18.3/"
                         "deps-cp312.zip"],
            },
        }
        installer = None
        if with_installer:
            inst = assets / "XuanInstaller_V0.18.3.exe"
            inst.write_bytes(b"installer-bytes")
            installer = {
                "version": "0.18.3",
                "sha256": hashlib.sha256(inst.read_bytes()).hexdigest(),
                "size": inst.stat().st_size,
                "urls": ["https://example.invalid/releases/download/v0.18.3/"
                         "XuanInstaller_V0.18.3.exe"],
            }
        payload = {
            "schema": 1, "channel": "stable",
            "release": {
                "version": "0.18.3", "commit": "abc1234",
                "published_at": "2026-01-01T00:00:00+00:00",
                "min_launcher": "0.18.2", "min_runtime": "cp312-win-x64-base",
            },
            "artifacts": artifacts,
            "installer": installer,
        }
        envelope = sign_payload(payload, key_path, "release-2026")
        (assets / "latest.json").write_text(
            json.dumps(envelope, ensure_ascii=False, indent=2), encoding="utf-8")
        return assets, envelope["public_key"]

    def _run(self, assets: Path, key: str, pages: Path, make_latest: str):
        from build import verify_update_release as v
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = v.main([
                "--tag", "v0.18.3", "--assets-dir", str(assets),
                "--public-key", key, "--make-latest", make_latest,
                "--pages-dir", str(pages),
            ])
        return rc, out.getvalue(), err.getvalue()

    def test_valid_release_passes_and_writes_pages(self):
        with tempfile.TemporaryDirectory() as t:
            td = Path(t)
            assets, key = self._make_release(td)
            pages = td / "pages"
            rc, out, err = self._run(assets, key, pages, "true")
            self.assertEqual(rc, 0, err)
            self.assertIn("RELEASE_VERIFY_OK", out)
            self.assertEqual(
                (pages / "latest.json").read_text(encoding="utf-8"),
                (assets / "latest.json").read_text(encoding="utf-8"))
            self.assertEqual(
                (pages / "public_key.txt").read_text(encoding="utf-8").strip(), key)

    def test_tampered_artifact_is_rejected(self):
        with tempfile.TemporaryDirectory() as t:
            td = Path(t)
            assets, key = self._make_release(td)
            (assets / "app-0.18.3.zip").write_bytes(b"tampered")
            rc, _out, err = self._run(assets, key, td / "pages", "true")
            self.assertNotEqual(rc, 0)
            self.assertIn("RELEASE_VERIFY_FAILED", err)
            self.assertTrue("大小不匹配" in err or "SHA-256" in err)

    def test_make_latest_requires_installer(self):
        with tempfile.TemporaryDirectory() as t:
            td = Path(t)
            assets, key = self._make_release(td, with_installer=False)
            rc, _out, err = self._run(assets, key, td / "pages", "true")
            self.assertNotEqual(rc, 0)
            self.assertIn("installer", err)

    def test_app_only_release_can_promote_without_latest(self):
        with tempfile.TemporaryDirectory() as t:
            td = Path(t)
            assets, key = self._make_release(td, with_installer=False)
            rc, out, err = self._run(assets, key, td / "pages", "false")
            self.assertEqual(rc, 0, err)
            self.assertIn("RELEASE_VERIFY_OK", out)

    def test_signed_installer_size_mismatch_is_rejected(self):
        from build import verify_update_release as v

        with tempfile.TemporaryDirectory() as t:
            td = Path(t)
            assets, _key = self._make_release(td)
            item = {
                "version": "0.18.3",
                "sha256": hashlib.sha256(b"installer-bytes").hexdigest(),
                "size": 999,
                "urls": ["https://example.invalid/releases/download/v0.18.3/"
                         "XuanInstaller_V0.18.3.exe"],
            }
            with self.assertRaises(v.VerifyError) as ctx:
                v._verify_installer(assets, item)
            self.assertIn("installer 大小不匹配", str(ctx.exception))


class MakeManifestInstallerSizeTest(unittest.TestCase):
    def test_build_packs_records_installer_size(self):
        from build import make_manifest as mm

        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            release = root / "release"
            for kind, slot, text in (
                    ("app", "app-18.0.2", "app"),
                    ("deps", "deps-base", "deps"),
                    ("assets", "assets-base", "assets")):
                directory = release / kind / "versions" / slot
                directory.mkdir(parents=True)
                (directory / "payload.txt").write_text(text, encoding="utf-8")
            state = release / "state"
            state.mkdir(parents=True)
            (state / "install.json").write_text(json.dumps({
                "active": {"app": "app-18.0.2", "deps": "deps-base",
                           "assets": "assets-base"},
            }), encoding="utf-8")
            installer = root / "XuanInstaller_V0.18.2.exe"
            installer.write_bytes(b"installer-bytes")
            with mock.patch.object(mm, "RELEASE", release):
                packs = mm.build_packs(
                    "0.18.2", "abc123", installer,
                    "https://example.invalid/releases/download/v0.18.2",
                    root / "out")
            self.assertEqual(packs["installer"]["size"],
                             len(b"installer-bytes"))
            self.assertEqual(packs["installer"]["sha256"],
                             hashlib.sha256(b"installer-bytes").hexdigest())
            payload = {
                "schema": 1, "channel": "stable",
                "release": {"version": "0.18.2", "commit": "abc123",
                            "min_launcher": "0.18.0"},
                "artifacts": packs["artifacts"],
                "installer": packs["installer"],
            }
            validated = mf.validate_payload(payload)
            self.assertEqual(validated["installer"]["size"],
                             len(b"installer-bytes"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
