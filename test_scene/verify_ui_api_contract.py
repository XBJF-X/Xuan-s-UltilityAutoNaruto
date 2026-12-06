# -*- coding: utf-8 -*-
"""UI ↔ 后端 API 契约检查（静态）。

2026-12-06 真机事故：UI 调 `PUT /configs/{id}/rename` 时发的体是 `{"username": ...}`，
而后端要求 `UpdateConfigRequest{key, value}` → 422，改名直接失败。同类的"参数名/方法
对不上"问题不止一处（新建按钮甚至根本没接线），所以用静态检查把它们钉住：

1. **路径 + 方法**：扫 ``ui/**.py`` 里所有 ``self._http.get/post/put/delete(...)`` 的
   第一个参数（含 f-string），和 ``backend.main:app`` 的 OpenAPI 路径逐条比对；
2. **必填体字段**：调用里若给了 dict 字面量作为 body，检查它是否覆盖该接口
   requestBody 的 required 字段（rename 那次就是漏了 key/value）。
"""

import ast
import re
import sys
import unittest
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

_METHODS = {"get", "post", "put", "delete"}


def _openapi():
    from backend.main import app

    return app.openapi()


def _path_regex(template: str) -> re.Pattern:
    """把 ``/a/{x}/b`` 或 ``/a/{}/b`` 变成可比较的正则。"""
    pattern = re.sub(r"\{[^}]*\}", "[^/]+", re.escape(template).replace("\\{", "{").replace("\\}", "}"))
    pattern = re.sub(r"\{[^}]*\}", "[^/]+", pattern)
    return re.compile("^" + pattern + "$")


def _ast_path(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.split("?")[0]
    if isinstance(node, ast.JoinedStr):
        out = []
        for part in node.values:
            if isinstance(part, ast.Constant):
                out.append(str(part.value))
            else:
                out.append("{}")
        return "".join(out).split("?")[0]
    return None


def _collect_calls() -> list[dict]:
    """收集 UI 里的 HTTP 调用：方法 / 路径模板 / body 的字符串键 / 位置。"""
    calls: list[dict] = []
    for path in sorted((_PROJECT_ROOT / "ui").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            method = node.func.attr.lower()
            if method not in _METHODS:
                continue
            owner = node.func.value
            if not (isinstance(owner, ast.Attribute) and owner.attr == "_http"):
                continue
            if not node.args:
                continue
            url = _ast_path(node.args[0])
            if url is None or not url.startswith("/api/"):
                continue
            keys: list[str] = []
            payload = node.args[1] if len(node.args) > 1 else None
            if isinstance(payload, ast.Dict):
                for key in payload.keys:
                    if isinstance(key, ast.Constant) and isinstance(key.value, str):
                        keys.append(key.value)
            calls.append({
                "method": method,
                "url": url,
                "keys": keys,
                "where": f"{path.relative_to(_PROJECT_ROOT)}:{node.lineno}",
            })
    return calls


class UiApiContractTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.spec = _openapi()
        cls.routes: list[tuple[str, str, list[str]]] = []
        for template, ops in cls.spec.get("paths", {}).items():
            regex = _path_regex(template)
            for method, op in ops.items():
                if method.lower() not in _METHODS:
                    continue
                body = (op.get("requestBody") or {}).get("content") or {}
                required: list[str] = []
                for media in body.values():
                    schema = (media.get("schema") or {})
                    ref = schema.get("$ref")
                    if ref:
                        name = ref.rsplit("/", 1)[-1]
                        schema = cls.spec["components"]["schemas"].get(name, {})
                    required = list((schema.get("properties") or {}).keys()) and \
                        list(schema.get("required") or [])
                    if required:
                        break
                cls.routes.append((method.lower(), regex, required))
        cls.calls = _collect_calls()

    @staticmethod
    def _match(url: str, method: str, routes) -> list:
        """匹配路由；``/x{}`` 这种是 f-string 拼的 query 后缀，允许去掉尾部 {} 再试。"""
        candidates = [url]
        trimmed = re.sub(r"/?\{\}$", "", url)
        if trimmed and trimmed != url:
            candidates.append(trimmed)
        for candidate in candidates:
            matched = [(regex, required) for m, regex, required in routes
                       if m == method and regex.match(candidate)]
            if matched:
                return matched
        return []

    def test_calls_were_found(self):
        self.assertGreater(len(self.calls), 15, "没扫到 UI 的 HTTP 调用，检查提取逻辑")

    def test_every_call_matches_a_route(self):
        problems = []
        for call in self.calls:
            if not self._match(call["url"], call["method"], self.routes):
                problems.append(f"{call['where']} {call['method'].upper()} {call['url']} "
                                "在后端路由里不存在")
        self.assertEqual(problems, [], "\n".join(problems))

    def test_body_covers_required_fields(self):
        problems = []
        for call in self.calls:
            if not call["keys"]:
                continue
            matched = self._match(call["url"], call["method"], self.routes)
            for _regex, required in matched:
                if not required:
                    continue
                missing = sorted(set(required) - set(call["keys"]))
                if missing:
                    problems.append(
                        f"{call['where']} {call['method'].upper()} {call['url']} "
                        f"缺少必填字段 {missing}（发了 {call['keys']}）")
                    break
        self.assertEqual(problems, [], "\n".join(problems))

    def test_rename_uses_key_value(self):
        """点名回归：改名接口要求 {key, value}（旧实现发 {username} → 422）。"""
        renames = [c for c in self.calls if c["url"].endswith("/rename")]
        self.assertTrue(renames, "UI 里找不到改名调用")
        for call in renames:
            self.assertIn("key", call["keys"], f"{call['where']} 改名缺少 key")
            self.assertIn("value", call["keys"], f"{call['where']} 改名缺少 value")

    def test_new_config_is_wired(self):
        """「新建账号配置」按钮必须接线，并且用 POST /api/configs/ 带 username/config_type。"""
        source = (_PROJECT_ROOT / "ui" / "app.py").read_text(encoding="utf-8")
        self.assertIn("self.new_btn.clicked.connect(self._on_new_config)", source)
        creates = [c for c in self.calls
                   if c["method"] == "post" and c["url"].rstrip("/") == "/api/configs"]
        self.assertTrue(creates, "没找到新建配置的调用")
        keys = set(creates[0]["keys"])
        self.assertTrue({"username", "config_type"} <= keys,
                        f"新建配置要发 username/config_type，实际 {sorted(keys)}")

    def test_config_page_reads_setting_dics(self):
        """配置设置页必须从 setting_dics 取字段（GET /configs/{id} 的顶层只有 id/username/...）。"""
        source = (_PROJECT_ROOT / "ui" / "views" / "config_page.py").read_text(encoding="utf-8")
        self.assertIn('raw.get("setting_dics")', source)


if __name__ == "__main__":
    unittest.main(verbosity=2)
