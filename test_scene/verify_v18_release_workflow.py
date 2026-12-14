# -*- coding: utf-8 -*-
"""V18 Release workflow 的 GitHub Pages 接线回归。

Pages Source 必须选 GitHub Actions；部署动作 `actions/deploy-pages` 必须放在
独立的 `github-pages` environment 中。发布 job 自己的 environment 是 `release`，
两者混用会让首次 V18 发布在 deploy 阶段失败。
"""
from __future__ import annotations

import hashlib
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import yaml  # noqa: E402

from backend.services.update_v18.sources import DEFAULT_MANIFEST_URL  # noqa: E402


class ReleaseWorkflowPagesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = ROOT / ".github" / "workflows" / "release.yml"
        cls.text = path.read_text(encoding="utf-8")
        cls.data = yaml.safe_load(cls.text)

    def test_pages_permissions_are_present(self):
        permissions = self.data.get("permissions") or {}
        self.assertEqual(permissions.get("pages"), "write")
        self.assertEqual(permissions.get("id-token"), "write")
        self.assertEqual(permissions.get("contents"), "write")

    def test_pages_deploy_is_in_github_pages_environment(self):
        jobs = self.data["jobs"]
        deploy = jobs.get("deploy-pages")
        self.assertIsNotNone(deploy, "Pages 部署必须是独立 job")
        self.assertEqual(deploy.get("needs"), "build")
        self.assertEqual((deploy.get("environment") or {}).get("name"),
                         "github-pages")
        steps = deploy.get("steps") or []
        self.assertTrue(any(step.get("uses") == "actions/deploy-pages@v4"
                            for step in steps),
                        "deploy job 必须使用 actions/deploy-pages")
        build_env = (jobs["build"].get("environment") or {}).get("name")
        self.assertNotEqual(build_env, "github-pages",
                            "build job 的 environment 不能复用 github-pages")

    def test_build_uploads_manifest_pages_artifact(self):
        steps = self.data["jobs"]["build"]["steps"]
        upload = [s for s in steps
                  if s.get("uses") == "actions/upload-pages-artifact@v3"]
        self.assertEqual(len(upload), 1)
        self.assertEqual(upload[0]["with"]["path"], "build/pages")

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
