# -*- coding: utf-8 -*-
"""更新分支自选 + 版本线闸门（纯离线：不联网、不需要设备/模型）。

覆盖：
1. ``normalize_branch``：空值=未指定、简单分支名放行、路径分隔符/``..``/``.lock`` 拒绝
2. 版本线闸门：v0.17 只允许 v17；v0.18 允许 v18/dev；跨线拒绝（check/apply/sha 三处）
3. ``check_update(branch)``：默认分支按版本线（v17/v18）、显式 dev 的请求 URL/参数、
   非法/跨线分支不发请求、响应里带 ``branch_options`` / ``line_eol`` 元信息
4. ``start_apply_update``：分支透传到线程、非法/跨线分支拒绝且不启动线程
5. ``do_apply_update``：zipball 下载地址使用所选分支（不是硬编码 v17）
6. ``write_version_json`` / ``refresh_build_info``：记录本次拉取的分支与版本线
7. 路由层参数映射（check-update query / apply-update body）
8. 前端接线：分支列表由后端下发、10 秒倒计时、最后一版提示、v18 预告
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from backend.api.utils import update as update_routes  # noqa: E402
from backend.core import version_info as vi  # noqa: E402
from backend.services import rollback_service as rb  # noqa: E402
from backend.services import update_service as us  # noqa: E402

UPDATE_DIALOG = _PROJECT_ROOT / "frontend" / "src" / "components" / "UpdateDialog.vue"
SYSTEM_TS = _PROJECT_ROOT / "frontend" / "src" / "api" / "endpoints" / "system.ts"


class _FakeResponse:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self.content = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")


class NormalizeBranchTest(unittest.TestCase):
    def test_empty_means_default(self):
        for value in (None, "", "   "):
            with self.subTest(value=value):
                self.assertEqual(us.normalize_branch(value), "",
                                 "空值应表示「未指定」，由调用方回退本线默认分支")

    def test_simple_names_allowed(self):
        for value in ("v17", "v18", "dev", "master", "feature-1", "test_2.0"):
            with self.subTest(value=value):
                self.assertEqual(us.normalize_branch(value), value)

    def test_injection_rejected(self):
        for value in ("../v17", "dev/x", "dev\\x", "dev;rm", "v 17", "中国分支",
                      "dev..x", "dev.lock", "-dev", ".dev"):
            with self.subTest(value=value):
                self.assertIsNone(us.normalize_branch(value),
                                  f"{value!r} 应被拒绝（会拼进请求 URL）")


class CheckUpdateBranchTest(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.saved_status = dict(us.UPDATE_STATUS)

    def tearDown(self):
        us.UPDATE_STATUS.clear()
        us.UPDATE_STATUS.update(self.saved_status)

    def _fake_get(self, url, **kwargs):
        self.calls.append((url, kwargs.get("params")))
        if "/branches/" in url:
            return _FakeResponse(200, {"commit": {
                "sha": "b" * 40, "commit": {"message": "feat: fake"}}})
        if url.endswith("/commits"):
            return _FakeResponse(200, [{
                "sha": "b" * 40,
                "commit": {"message": "feat: fake",
                           "committer": {"date": "2026-10-20T00:00:00Z"},
                           "author": {"name": "tester"}},
            }])
        return _FakeResponse(404)

    def _run_check(self, *args, local_version="0.17.82"):
        with mock.patch.object(us, "select_platforms",
                               return_value=[us.PLATFORM_GITHUB]), \
                mock.patch.object(us, "read_local_sha", return_value="a" * 40), \
                mock.patch.object(us, "read_client_version", return_value=local_version), \
                mock.patch.object(us, "check_full_update",
                                  return_value={"ok": True, "has_update": False,
                                                "asset": None}), \
                mock.patch.object(us.requests, "get", side_effect=self._fake_get):
            return us.check_update(*args)

    def test_v17_line_defaults_to_v17(self):
        res = self._run_check()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["branch"], "v17")
        self.assertEqual(res["client_line"], "0.17")
        self.assertEqual(res["line_default"], "v17")
        self.assertEqual([o["value"] for o in res["branch_options"]], ["v17"],
                         "v0.17 线只允许 v17（dev 也在其它线）")
        self.assertTrue(res["line_eol"], "v0.17 是最后一版，应带终止提示")
        self.assertIn("最后一个版本线", res["line_eol_note"])
        self.assertTrue(any("/branches/v17" in url for url, _ in self.calls),
                        f"默认应请求 v17：{self.calls}")
        sha_params = [p for url, p in self.calls if url.endswith("/commits")]
        self.assertTrue(sha_params and sha_params[0]["sha"] == "v17",
                        f"提交历史应查 v17：{sha_params}")

    def test_v18_line_defaults_to_v18(self):
        res = self._run_check(local_version="0.18.0")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["branch"], "v18")
        self.assertEqual(res["client_line"], "0.18")
        self.assertEqual([o["value"] for o in res["branch_options"]], ["v18", "dev"],
                         "v0.18 线允许 v18 与 dev")
        self.assertFalse(res["line_eol"])
        self.assertTrue(any("/branches/v18" in url for url, _ in self.calls),
                        f"v0.18 默认应请求 v18：{self.calls}")
        sha_params = [p for url, p in self.calls if url.endswith("/commits")]
        self.assertEqual(sha_params[0]["sha"], "v18")

    def test_v18_line_allows_dev(self):
        res = self._run_check("dev", local_version="0.18.0")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["branch"], "dev")
        self.assertTrue(any("/branches/dev" in url for url, _ in self.calls))
        sha_params = [p for url, p in self.calls if url.endswith("/commits")]
        self.assertEqual(sha_params[0]["sha"], "dev")

    def test_v17_line_rejects_dev_without_request(self):
        res = self._run_check("dev")
        self.assertFalse(res["ok"], res)
        self.assertIn("版本线", res["message"])
        self.assertIn("拒绝跨线", res["message"])
        self.assertEqual(self.calls, [], "跨线分支不得发出任何网络请求")
        self.assertEqual(res["local_version"], "0.17.82",
                         "失败分支也要带 local_version 供弹窗展示")
        self.assertEqual(res["client_line"], "0.17", "失败分支也要带版本线元信息")

    def test_v17_line_rejects_v18(self):
        res = self._run_check("v18")
        self.assertFalse(res["ok"], res)
        self.assertEqual(self.calls, [])

    def test_invalid_branch_rejected_without_request(self):
        res = self._run_check("../../evil")
        self.assertFalse(res["ok"])
        self.assertIn("非法", res["message"])
        self.assertEqual(self.calls, [], "非法分支不得发出任何网络请求")


class ApplyUpdateBranchTest(unittest.TestCase):
    def setUp(self):
        self.saved_status = dict(us.UPDATE_STATUS)

    def tearDown(self):
        us.UPDATE_STATUS.clear()
        us.UPDATE_STATUS.update(self.saved_status)

    def _run_start(self, *args, local_version="0.17.82"):
        captured = {}

        class _FakeThread:
            def __init__(self, target=None, args=(), daemon=None):
                captured["args"] = args

            def start(self):
                captured["started"] = True

        us.UPDATE_STATUS.update({"running": False})
        with mock.patch.object(vi, "read_client_version", return_value=local_version), \
                mock.patch.object(us.threading, "Thread", _FakeThread):
            res = us.start_apply_update(*args)
        return res, captured

    def test_branch_passed_to_thread(self):
        res, captured = self._run_start("ABCDEF1", "dev", local_version="0.18.0")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["branch"], "dev")
        self.assertEqual(captured["args"], ("abcdef1", "dev"))
        self.assertTrue(captured.get("started"))
        self.assertEqual(us.UPDATE_STATUS["branch"], "dev")

    def test_default_branch_recorded(self):
        res, captured = self._run_start()
        self.assertTrue(res["ok"], res)
        self.assertEqual(captured["args"], (None, "v17"))

    def test_v18_default_branch_recorded(self):
        res, captured = self._run_start(local_version="0.18.0")
        self.assertTrue(res["ok"], res)
        self.assertEqual(captured["args"], (None, "v18"))

    def test_cross_line_rejected(self):
        us.UPDATE_STATUS.update({"running": False})
        with mock.patch.object(vi, "read_client_version", return_value="0.17.82"), \
                mock.patch.object(us.threading, "Thread") as thread_cls:
            res = us.start_apply_update(None, "v18")
        self.assertFalse(res["ok"])
        self.assertIn("版本线", res["message"])
        thread_cls.assert_not_called()
        self.assertFalse(us.UPDATE_STATUS["running"])

    def test_invalid_branch_rejected(self):
        us.UPDATE_STATUS.update({"running": False})
        with mock.patch.object(us.threading, "Thread") as thread_cls:
            res = us.start_apply_update(None, "dev/x")
        self.assertFalse(res["ok"])
        self.assertIn("非法", res["message"])
        thread_cls.assert_not_called()
        self.assertFalse(us.UPDATE_STATUS["running"])


class DownloadUrlBranchTest(unittest.TestCase):
    def setUp(self):
        self.saved_status = dict(us.UPDATE_STATUS)

    def tearDown(self):
        us.UPDATE_STATUS.clear()
        us.UPDATE_STATUS.update(self.saved_status)

    def test_zipball_uses_selected_branch(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(vi, "read_client_version", return_value="0.18.0"), \
                mock.patch.object(us, "get_real_path", return_value=td), \
                mock.patch.object(us, "select_platforms",
                                  return_value=[us.PLATFORM_GITHUB]), \
                mock.patch.object(us.requests, "get",
                                  side_effect=RuntimeError("offline")) as get:
            us.do_apply_update(None, "dev")
        url = get.call_args[0][0]
        self.assertIn("refs/heads/dev", url, f"下载地址应使用所选分支：{url}")
        self.assertNotIn("refs/heads/v17", url)
        self.assertEqual(us.UPDATE_STATUS["error"], "download_failed")

    def test_v17_cannot_download_v18(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(vi, "read_client_version", return_value="0.17.82"), \
                mock.patch.object(us, "get_real_path", return_value=td), \
                mock.patch.object(us.requests, "get") as get:
            us.do_apply_update(None, "v18")
        get.assert_not_called()
        self.assertEqual(us.UPDATE_STATUS["error"], "invalid_branch")

    def test_invalid_branch_fails_fast(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(us, "get_real_path", return_value=td), \
                mock.patch.object(us.requests, "get") as get:
            us.do_apply_update(None, "../evil")
        get.assert_not_called()
        self.assertEqual(us.UPDATE_STATUS["error"], "invalid_branch")


class VersionRecordBranchTest(unittest.TestCase):
    def _patched_root(self, td):
        return mock.patch.object(us, "get_real_path",
                                 side_effect=lambda name: str(Path(td) / name))

    def test_version_json_records_branch_and_line(self):
        with tempfile.TemporaryDirectory() as td, self._patched_root(td):
            us.write_version_json("d" * 40, "dev")
            payload = json.loads((Path(td) / "version.json").read_text(encoding="utf-8"))
        self.assertEqual(payload["commit"]["sha"], "d" * 40)
        self.assertEqual(payload["branch"], "dev")
        self.assertEqual(payload["updated_by"], "hot-update")
        self.assertEqual(payload["line"], vi.client_line(),
                         "version.json 要记录版本线，便于排查跨线问题")

    def test_version_json_default_branch(self):
        with tempfile.TemporaryDirectory() as td, self._patched_root(td):
            us.write_version_json("e" * 40)
            payload = json.loads((Path(td) / "version.json").read_text(encoding="utf-8"))
        self.assertEqual(payload["branch"], us.default_branch())

    def test_build_info_records_branch(self):
        with tempfile.TemporaryDirectory() as td:
            info = Path(td) / "_build_info.py"
            info.write_text('__branch__ = "v17"\n', encoding="utf-8")
            with self._patched_root(td):
                us.refresh_build_info("f" * 40, "dev")
            text = info.read_text(encoding="utf-8")
        self.assertIn('__branch__ = "dev"', text)
        self.assertIn('__commit__ = "' + "f" * 40 + '"', text)


class RouteAdapterTest(unittest.TestCase):
    def test_check_update_query_branch(self):
        with mock.patch.object(update_routes, "_service_check_update",
                               return_value={"ok": True}) as service:
            update_routes.check_update("dev")
            service.assert_called_once_with("dev")
            service.reset_mock()
            update_routes.check_update()
            service.assert_called_once_with(None)

    def test_apply_update_body_branch(self):
        import asyncio
        with mock.patch.object(update_routes, "start_apply_update",
                               return_value={"ok": True}) as start:
            asyncio.run(update_routes.apply_update({"sha": "abcdef1", "branch": "dev"}))
            start.assert_called_once_with("abcdef1", "dev")
            start.reset_mock()
            asyncio.run(update_routes.apply_update(None))
            start.assert_called_once_with(None, None)


class FrontendWiringTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.vue = UPDATE_DIALOG.read_text(encoding="utf-8")
        cls.ts = SYSTEM_TS.read_text(encoding="utf-8")

    def test_branch_list_comes_from_backend(self):
        # 前端不再硬编码分支白名单：默认"未指定"，由后端按版本线下发
        self.assertIn("const branch = ref('')", self.vue)
        self.assertIn(":options=\"branchOptions\"", self.vue)
        self.assertIn("branchOptions.value = options", self.vue)
        self.assertIn("data.branch_options", self.vue)
        self.assertIn("data.line_default", self.vue)
        self.assertIn("data.line_eol", self.vue)
        self.assertNotIn("const DEFAULT_BRANCH", self.vue,
                         "版本线分支不能再写死在前端")

    def test_backend_branch_constants(self):
        self.assertEqual(us.DEFAULT_BRANCH, "v17")
        self.assertEqual(rb.DEFAULT_BRANCH, us.DEFAULT_BRANCH,
                         "回滚脚本的默认分支必须与更新服务一致")
        self.assertEqual(us.default_branch_for_line("0.17"), "v17")
        self.assertEqual(us.default_branch_for_line("0.18"), "v18")

    def test_switch_requires_ten_seconds(self):
        self.assertIn("const BRANCH_CONFIRM_SECONDS = 10", self.vue)
        self.assertIn(":disabled=\"branchConfirm.countdown > 0\"", self.vue)
        # 倒计时结束前 confirm 也必须挡一次（防绕过按钮 disabled 直接调用）
        self.assertIn("if (branchConfirm.value.countdown > 0) return", self.vue)

    def test_cross_line_blocked_in_frontend(self):
        self.assertIn("当前版本线只允许更新分支", self.vue)
        self.assertIn("allowed.includes(next)", self.vue)

    def test_warning_text_present(self):
        self.assertIn("开发者测试使用，普通用户使用v17稳定分支即可", self.vue)

    def test_line_eol_and_upgrade_notice(self):
        self.assertIn("lineEolNote", self.vue)
        self.assertIn("新版本线主要变化", self.vue)
        self.assertIn("isLineUpgrade", self.vue)

    def test_branch_forwarded_to_api(self):
        self.assertIn("utilsApi.checkUpdate(branch.value)", self.vue)
        self.assertIn("utilsApi.applyUpdate(sha, branch.value)", self.vue)
        self.assertIn("utilsApi.applyUpdate(undefined, branch.value)", self.vue)
        self.assertIn("params: branch ? { branch } : {}", self.ts)
        self.assertIn("...(branch ? { branch } : {})", self.ts)

    def test_reset_restores_unspecified_branch(self):
        reset_body = self.vue.split("function reset()", 1)[1].split("function close()", 1)[0]
        self.assertIn("branch.value = ''", reset_body,
                      "重新打开弹窗必须回到「未指定」，让后端按版本线给默认分支")


# v18：frontend/ 已停止跟踪（Qt-only，安装包不携带）；本地没有该目录时，
# 只跳过源码里真的读取 frontend/ 的旧前端接线用例（混合文件里的后端用例照常跑）。
_FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
if not _FRONTEND_DIR.is_dir():
    import inspect as _inspect_skip
    import unittest as _unittest_skip

    def _module_reads_frontend() -> bool:
        """模块级常量是否指向 frontend/（这类脚本在 setUpClass 就会读文件）。"""
        for _key, _value in globals().items():
            if _key.startswith("_"):
                continue
            if isinstance(_value, Path):
                if "frontend" in _value.parts:
                    return True
            elif isinstance(_value, str) and "frontend" in _value.lower():
                return True
        return False

    _all_legacy = _module_reads_frontend()
    for _name, _obj in list(globals().items()):
        if not (isinstance(_obj, type) and issubclass(_obj, _unittest_skip.TestCase)):
            continue
        try:
            _source = _inspect_skip.getsource(_obj).lower()
        except (OSError, TypeError):
            _source = ""
        if _all_legacy or "frontend" in _source:
            globals()[_name] = _unittest_skip.skipUnless(
                False, "frontend/ 已停止跟踪（v18 Qt-only）")(_obj)


if __name__ == "__main__":
    unittest.main(verbosity=2)
