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
3. 日志渲染上限 ≤ 1000 行（缓存仍是 3000，复制/查看不受影响）；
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
        self.assertIn("MAX_LOG_PER_CONFIG = 3000", src,
                      "缓存上限保持 3000（复制/查看靠它，不是靠渲染）")


if __name__ == "__main__":
    unittest.main(verbosity=2)
