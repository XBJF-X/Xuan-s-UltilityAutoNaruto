# -*- coding: utf-8 -*-
"""安装器 V17 旧路径兼容回归（静态检查；实际编译由 build_release.py inno 覆盖）。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

ISS = PROJECT_ROOT / "build" / "installer.iss"


class InstallerUpgradePathTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = ISS.read_text(encoding="utf-8-sig")

    def test_remains_per_user_installer(self):
        self.assertRegex(self.src, r"(?m)^PrivilegesRequired=lowest\s*$")
        self.assertNotRegex(self.src, r"(?m)^PrivilegesRequired=admin\s*$")

    def test_reads_previous_v17_install_path(self):
        self.assertIn("InstallLocation", self.src)
        self.assertIn("PreviousInstallDir", self.src)
        self.assertIn("RegQueryStringValue(HKCU", self.src)

    def test_prompts_for_admin_only_when_old_path_not_writable(self):
        self.assertIn("CanWriteDir", self.src)
        self.assertIn("InitializeSetup", self.src)
        self.assertIn("ShellExec('runas'", self.src)
        self.assertIn("继续原地升级", self.src)

    def test_explicit_dir_argument_is_respected(self):
        self.assertIn("HasDirParam", self.src)
        self.assertIn("/DIR=", self.src)
        self.assertIn("if not HasDirParam() then", self.src,
                      "显式 /DIR 时不能被旧 InstallLocation 覆盖")

    def test_write_probe_avoids_empty_char_datetime_separators(self):
        """Inno Pascal Script 对空 Char 分隔符会在运行时抛 Type Mismatch。"""
        self.assertNotIn("GetDateTimeString('yyyymmddhhnnss', '', '')", self.src)
        self.assertIn(".xuan_installer_write_test.tmp", self.src)

    def test_full_installer_replaces_runtime_and_versioned_dirs(self):
        """完整安装必须清理 runtime/app/deps/assets 旧目录。

        0.18.4 -> 0.18.5 实测旧 runtime 残留 charset_normalizer/cd*.pyd 会
        遮盖新文件，导致 requests/update_v18 导入失败；不能只覆盖复制。
        """
        for name in ("runtime", "app", "deps", "assets"):
            self.assertIn(f"(Name = '{name}')", self.src)
        # 用户数据目录仍必须在 BuildCleanupList/DeleteCleanup 排除列表中
        self.assertIn("(FindRec.Name = 'data')", self.src)
        self.assertIn("(FindRec.Name = 'state')", self.src)
        self.assertIn("(FindRec.Name = 'cache')", self.src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
