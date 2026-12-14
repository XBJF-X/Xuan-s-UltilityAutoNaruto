# -*- coding: utf-8 -*-
"""V18 Release workflow 的 GitHub Pages 接线回归。

Pages Source 必须选 GitHub Actions；部署动作 `actions/deploy-pages` 必须放在
独立的 `github-pages` environment 中。发布 job 自己的 environment 是 `release`，
两者混用会让首次 V18 发布在 deploy 阶段失败。
"""
from __future__ import annotations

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

    def test_manifest_url_matches_project_pages_path(self):
        # 仓库是项目主页（不是 <user>.github.io），Pages 地址必须带仓库名。
        self.assertEqual(
            DEFAULT_MANIFEST_URL,
            "https://xbjf-x.github.io/Xuan-s-UltilityAutoNaruto/"
            "updates/stable/win-x64/latest.json")


if __name__ == "__main__":
    unittest.main(verbosity=2)
