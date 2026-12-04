# -*- coding: utf-8 -*-
"""版本线闸门回归（v0.17 / v0.18 隔离）—— 纯离线、无网络、无设备。

为什么需要它：v0.18 引入 psutil 等新依赖，热更新只替换代码不装依赖；
一旦 v17 客户端拉到 v18 代码就会缺库。本脚本锁定三件事：

1. ``core/version_info`` 的版本线函数（client_line / 默认分支 / 白名单 / 终止提示）；
2. ``update_service`` 的闸门出口（client_update_meta / resolve_branch / get_latest_sha）；
3. 关键行为：跨线分支在**发请求之前**就被拒绝。
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from backend.core import version_info as vi  # noqa: E402
from backend.services import update_service as us  # noqa: E402


class ClientLineTest(unittest.TestCase):
    def test_parse_variants(self):
        cases = {
            "0.17.88": "0.17",
            "0.18.0": "0.18",
            "v1.2.3": "1.2",
            "0.18.0-beta.1": "0.18",
            "": "",
            "unknown": "",
            "abc": "",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(vi.client_line(raw), expected)

    def test_none_reads_local_version(self):
        with mock.patch.object(vi, "read_client_version", return_value="0.18.9"):
            self.assertEqual(vi.client_line(), "0.18")

    def test_default_branch_per_line(self):
        self.assertEqual(vi.default_branch_for_line("0.17"), "v17")
        self.assertEqual(vi.default_branch_for_line("0.18"), "v18")
        self.assertEqual(vi.default_branch_for_line(""), "v17",
                         "未知版本线必须保守回退 v17，不能去拉 v18")
        self.assertEqual(vi.default_branch_for_line("0.19"), "v17")

    def test_allowed_branches(self):
        self.assertEqual(vi.allowed_branches("0.17"), ("v17",))
        self.assertEqual(vi.allowed_branches("0.18"), ("v18", "dev"))
        self.assertEqual(vi.allowed_branches(""), ("v17",))
        self.assertEqual(vi.allowed_branches("0.19"), ("v17",))

    def test_branch_allowed_matrix(self):
        self.assertTrue(vi.branch_allowed("v17", "0.17"))
        for branch in ("v18", "dev", "master"):
            self.assertFalse(vi.branch_allowed(branch, "0.17"),
                             f"v0.17 线不得拉取 {branch}")
        for branch in ("v18", "dev"):
            self.assertTrue(vi.branch_allowed(branch, "0.18"))
        self.assertFalse(vi.branch_allowed("v17", "0.18"),
                         "v0.18 客户端回退到 v17 会丢依赖，必须拒绝")

    def test_line_eol_note(self):
        self.assertIn("最后一个版本线", vi.line_eol_note("0.17"))
        self.assertEqual(vi.line_eol_note("0.18"), "")
        self.assertEqual(vi.line_eol_note(""), "")


class UpdateMetaTest(unittest.TestCase):
    def test_meta_v17(self):
        meta = us.client_update_meta("0.17")
        self.assertEqual(meta["client_line"], "0.17")
        self.assertEqual(meta["line_default"], "v17")
        self.assertEqual([o["value"] for o in meta["branch_options"]], ["v17"])
        self.assertTrue(meta["line_eol"])
        self.assertTrue(meta["line_eol_note"])

    def test_meta_v18(self):
        meta = us.client_update_meta("0.18")
        self.assertEqual(meta["line"], "0.18")
        self.assertEqual(meta["line_default"], "v18")
        self.assertEqual([o["value"] for o in meta["branch_options"]], ["v18", "dev"])
        self.assertFalse(meta["line_eol"])
        self.assertEqual(meta["line_eol_note"], "")

    def test_meta_uses_local_version_when_no_line(self):
        with mock.patch.object(vi, "read_client_version", return_value="0.18.3"):
            meta = us.client_update_meta()
        self.assertEqual(meta["client_line"], "0.18")
        self.assertEqual(meta["line_default"], "v18")


class ResolveBranchTest(unittest.TestCase):
    def test_empty_falls_back_to_line_default(self):
        self.assertEqual(us.resolve_branch("", "0.17"), ("v17", ""))
        self.assertEqual(us.resolve_branch(None, "0.18"), ("v18", ""))

    def test_same_line_branches_pass(self):
        self.assertEqual(us.resolve_branch("v17", "0.17"), ("v17", ""))
        self.assertEqual(us.resolve_branch("v18", "0.18"), ("v18", ""))
        self.assertEqual(us.resolve_branch("dev", "0.18"), ("dev", ""))

    def test_cross_line_rejected_with_reason(self):
        for value, line in (("dev", "0.17"), ("v18", "0.17"), ("v17", "0.18")):
            with self.subTest(value=value, line=line):
                branch, error = us.resolve_branch(value, line)
                self.assertEqual(branch, "")
                self.assertIn("版本线", error)
                self.assertIn("拒绝跨线", error)

    def test_invalid_name_rejected(self):
        branch, error = us.resolve_branch("../evil", "0.17")
        self.assertEqual(branch, "")
        self.assertIn("非法", error)


class ShaGateTest(unittest.TestCase):
    def test_cross_line_returns_none_without_request(self):
        # 当前版本线 0.18：v17 属于上一条线，必须在发请求前拒绝
        with mock.patch.object(us.requests, "get") as get:
            self.assertIsNone(us.get_latest_sha("v17"))
        get.assert_not_called()

    def test_invalid_branch_returns_none_without_request(self):
        with mock.patch.object(us.requests, "get") as get:
            self.assertIsNone(us.get_latest_sha("../evil"))
        get.assert_not_called()

    def test_same_line_branch_requests_branch(self):
        class _Resp:
            status_code = 200
            content = b'{"commit": {"sha": "' + b"a" * 40 + b'"}}'

        with mock.patch.object(vi, "read_client_version", return_value="0.18.0"), \
                mock.patch.object(us, "select_platforms",
                                  return_value=[us.PLATFORM_GITHUB]), \
                mock.patch.object(us.requests, "get", return_value=_Resp()) as get:
            sha = us.get_latest_sha("dev")
        self.assertEqual(sha, "a" * 40)
        self.assertIn("/branches/dev", get.call_args[0][0])


class CheckUpdateGateTest(unittest.TestCase):
    """跨线请求必须在任何网络请求之前被拒绝（check_update 入口）。"""

    def test_cross_line_rejected_before_network(self):
        with mock.patch.object(us, "read_client_version", return_value="0.17.82"), \
                mock.patch.object(us.requests, "get") as get:
            res = us.check_update("dev")
        self.assertFalse(res["ok"])
        self.assertIn("拒绝跨线", res["message"])
        self.assertEqual(res["client_line"], "0.17")
        get.assert_not_called()

    def test_invalid_branch_rejected_before_network(self):
        with mock.patch.object(us, "read_client_version", return_value="0.18.0"), \
                mock.patch.object(us.requests, "get") as get:
            res = us.check_update("../evil")
        self.assertFalse(res["ok"])
        self.assertIn("非法", res["message"])
        get.assert_not_called()


class NoNewEndpointsTest(unittest.TestCase):
    """端点数量守卫：防止改版本线闸门时顺手多挂端点。

    基线会随"有意的功能新增"上调，改这里必须同时改 `verify_layering_rules`
    的 `test_endpoints_preserved`（两处数字保持一致）：
    - 13 原有 + 3 离线回滚（v0.17.82）
    - + 2 OCR 加速设备（ocr-devices / ocr-engine/rebuild，v0.18.2）
    """

    _EXPECTED_UTILS_ENDPOINTS = 18

    def test_utils_endpoint_count_unchanged(self):
        import backend.main as main_module
        spec = main_module.app.openapi()
        utils_paths = [p for p in spec["paths"] if p.startswith("/api/utils")]
        self.assertEqual(len(utils_paths), self._EXPECTED_UTILS_ENDPOINTS,
                         f"utils 端点数变化（改动需同步两处基线）：{sorted(utils_paths)}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
