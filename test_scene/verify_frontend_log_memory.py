# -*- coding: utf-8 -*-
"""前端日志内存回归（2026-12-05）

背景（docs/optimization-plan-memory-ocr-adb.md §1.4③）：`api/ws/index.ts` 里曾有一个
`logMessages`（"全局日志"镜像）——它**没有被任何组件读取**，却每 200ms 把 6 个配置 ×
3000 条 = 1.8 万条日志合并、全量排序、整体赋给一个深层响应式 `ref`（触发上万个 Proxy
重建）。同时 `logMap` 是深层 `ref`，每条日志都被包成 Proxy；`LogPanel` 还把最多
3000 行 DOM 全量渲染。

本脚本钉住修复后的形态：
1. `logMessages` / `syncGlobalLogs` 必须保持删除（防回退）；
2. `logMap` 用 `shallowRef`，并在批次落地/清空/历史合并后 `triggerRef(logMap)`
   （浅引用下"就地 push"不会自动通知，漏了 triggerRef 日志面板就不刷新）；
3. 日志渲染上限 ≤ 1000 行（缓存 800，复制/查看不受影响）；
4. `flushLogs` 不得再"合并所有配置 + 全量排序"（那就是被删掉的死镜像干的事）。
"""
import re
import sys
import unittest
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_PROJECT_ROOT))

WS_INDEX = _PROJECT_ROOT / "frontend" / "src" / "api" / "ws" / "index.ts"
LOG_PANEL = _PROJECT_ROOT / "frontend" / "src" / "components" / "LogPanel.vue"
WS_DIR = _PROJECT_ROOT / "frontend" / "src" / "api" / "ws"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


class DeadLogMirrorRemovedTest(unittest.TestCase):

    def test_log_messages_removed(self):
        for path in WS_DIR.rglob("*.ts"):
            src = _read(path)
            for token in ("logMessages", "syncGlobalLogs"):
                self.assertNotIn(
                    token, src,
                    f"{path.name} 里仍有 {token}：那是每 200ms 重建 1.8 万条日志的死代码")

    def test_flush_does_not_merge_all_configs(self):
        src = _read(WS_INDEX)
        flush = src.split("function flushLogs()", 1)[1].split("function dispatch", 1)[0]
        self.assertNotIn("Object.values(logMap.value)", flush,
                         "flushLogs 不得再合并所有配置的日志")
        self.assertNotIn(".sort(", flush, "flushLogs 不得再做全量排序")
        self.assertIn("triggerRef(logMap)", flush,
                      "浅引用下必须 triggerRef 才会刷新日志面板")


class ShallowLogMapTest(unittest.TestCase):

    def test_log_map_is_shallow_ref(self):
        src = _read(WS_INDEX)
        self.assertIn("const logMap = shallowRef<Record<string, LogEntry[]>>({})", src)
        self.assertIn("triggerRef", src.split("from 'vue'", 1)[0] + "from 'vue'")

    def test_trigger_after_every_mutation_point(self):
        src = _read(WS_INDEX)
        # 四个改动点：批次落地 / 按配置清空 / 合并历史 / 断线时的残留批次
        self.assertGreaterEqual(src.count("triggerRef(logMap)"), 5,
                                "每次改动 logMap 后都要 triggerRef（否则界面不刷新）")
        for func in ("function flushLogs()", "export function clearLogsByConfig",
                     "export function mergeHistory"):
            body = src.split(func, 1)[1][:1200]
            self.assertIn("triggerRef(logMap)", body, f"{func} 缺少 triggerRef")

    def test_clear_all_relies_on_new_object(self):
        src = _read(WS_INDEX)
        # clearLogs / clearLogsByConfig(空参) 直接换新对象，天然触发
        self.assertIn("logMap.value = {}", src)


class RenderCapTest(unittest.TestCase):

    def test_render_cap_lowered(self):
        src = _read(LOG_PANEL)
        self.assertIn("maxLines: 800", src, "日志面板默认渲染上限应降到 800 行")
        limit_line = [line for line in src.splitlines() if "props.maxLines > 0" in line]
        self.assertTrue(limit_line, "找不到渲染上限的取值逻辑")
        match = re.search(r":\s*(\d+)", limit_line[0])
        self.assertIsNotNone(match, limit_line[0])
        self.assertLessEqual(int(match.group(1)), 1000,
                             "渲染上限超过 1000 行时 WebView2 的 DOM 开销会明显变大")

    def test_cache_cap_still_allows_copy(self):
        src = _read(WS_INDEX)
        self.assertIn("MAX_LOG_PER_CONFIG = 800", src,
                         "缓存上限为 800（v0.18.2 起：战斗任务 30 分钟 2.1 万行，6 配置 ×3000 会在渲染进程累积）")


class RenderWindowTest(unittest.TestCase):
    """第 2 档：默认只渲染 200 行 + "显示更多"逐段展开（2026-12-06）。

    实测（`%TEMP%\\xuan_probe\\wv_inject_rows.py`）：每 600 行日志 DOM 约占渲染进程
    12MB。800 行 ≈ 15MB，200 行 ≈ 4MB，所以默认窗口降到 200、需要时再展开。
    """

    def test_default_window_is_200(self):
        src = _read(LOG_PANEL)
        self.assertIn("DEFAULT_RENDER_ROWS = 200", src)
        self.assertIn("RENDER_STEP = 200", src)
        self.assertIn("renderLimit = ref(DEFAULT_RENDER_ROWS)", src)

    def test_renders_window_not_full_list(self):
        src = _read(LOG_PANEL)
        self.assertIn('v-for="(line, i) in renderedLogs"', src,
                      "模板必须渲染 renderedLogs（窗口），而不是 filteredLogs（全量）")
        self.assertNotIn('v-for="(line, i) in filteredLogs"', src)
        self.assertIn("const renderedLogs = computed", src)
        self.assertIn("const hiddenCount = computed", src)

    def test_expand_more_keeps_viewport(self):
        src = _read(LOG_PANEL)
        self.assertIn("async function expandMore", src)
        body = src.split("async function expandMore", 1)[1][:600]
        self.assertIn("renderLimit.value", body)
        self.assertIn("scrollTop", body,
                      "展开时必须补偿 scrollTop，否则视口会跳走")

    def test_hint_bar_and_css_present(self):
        src = _read(LOG_PANEL)
        self.assertIn('class="log-more"', src)
        self.assertIn("更早的", src)
        self.assertIn("显示更多", src)
        self.assertIn(".log-more {", src, "提示条需要自己的样式（sticky 置顶）")

    def test_watch_is_not_deep(self):
        src = _read(LOG_PANEL)
        self.assertIn("watch(renderedLogs, async () => {", src)
        self.assertNotIn("{ deep: true })", src.split("watch(renderedLogs", 1)[1][:400],
                         "对新数组做 deep watch 会每次遍历上千条日志")

    def test_global_history_uses_same_bucket(self):
        src = _read(LOG_PANEL)
        self.assertIn("mergeHistory(cid,", src,
                      "全局日志在前端存于 ''，历史必须合并到同一个键"
                      "（曾透传 data.config_id='__global__' → 历史永远不显示）")
        self.assertNotIn("mergeHistory(data.config_id", src)


class DashboardPollingTest(unittest.TestCase):
    """WS 健康时不再每 5s 轮询任务状态（快照已是实时的）。"""

    DASHBOARD = _PROJECT_ROOT / "frontend" / "src" / "views" / "Dashboard.vue"

    def test_poll_gated_on_ws_connection(self):
        src = _read(self.DASHBOARD)
        self.assertIn("if (!connected.value) loadTaskStatus();", src,
                      "轮询必须只在 WebSocket 断线时兜底")
        self.assertIn("const { onMessage, connected } = useWebSocket();", src)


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
