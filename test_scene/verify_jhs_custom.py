# -*- coding: utf-8 -*-
"""任务集会所(自选) 回归验证：DP+贪心决策、多账号隔离、生命周期、模板匹配与 OCR 兜底。"""
import importlib.util
import json
import logging
import random
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core.legacy.Exceptions import TaskCompleted  # noqa: E402

try:
    from backend.core.legacy.Task.RenWuJiHuiSuoCustom import (  # noqa: E402
        JhsDecisionEngine,
        RenWuJiHuiSuoCustom,
        ScannedSlot,
        _TEMPLATE_ROOT,
    )
except SyntaxError:
    # 兼容本地 Python 3.11 环境（Task/__init__.py 中个别既有任务使用了 3.12 f-string 语法）
    _pkg = types.ModuleType("backend.core.legacy.Task")
    _pkg.__path__ = [str(ROOT / "backend" / "core" / "legacy" / "Task")]
    sys.modules["backend.core.legacy.Task"] = _pkg
    _spec = importlib.util.spec_from_file_location(
        "backend.core.legacy.Task.RenWuJiHuiSuoCustom",
        ROOT / "backend" / "core" / "legacy" / "Task" / "RenWuJiHuiSuoCustom.py",
    )
    _mod = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    JhsDecisionEngine = _mod.JhsDecisionEngine
    RenWuJiHuiSuoCustom = _mod.RenWuJiHuiSuoCustom
    ScannedSlot = _mod.ScannedSlot
    _TEMPLATE_ROOT = _mod._TEMPLATE_ROOT


def _make_slots(tiers):
    return [
        ScannedSlot(
            slot_index=i + 1,
            name=f"待接行{i + 1}",
            tier=t,
            template_name=f"tpl{i + 1}",
            score=0.85 + i * 0.03,
            matched_scale=1.0,
            accept_xy_base=(1450, 330 + i * 140),
            row_roi=(640, 240 + i * 140, 915, 405 + i * 140),
        )
        for i, t in enumerate(tiers)
    ]


class TestJhsCustom(unittest.TestCase):
    def test_default_config_schema(self):
        cfg = json.loads((ROOT / "src" / "DefaultConfig.json").read_text(encoding="utf-8"))
        self.assertIn("任务集会所(自选)", cfg["任务"])
        params = cfg["任务"]["任务集会所(自选)"]["执行参数"]
        for key in ("每日目标接取数", "超影免费刷新次数", "模板匹配阈值", "整点半点避让分钟数", "一类任务出现概率"):
            self.assertIn(key, params)
            self.assertIn("当前值", params[key])
            self.assertEqual(params[key]["类型"], "INT")

    def test_dp_greedy_decisions(self):
        eng = JhsDecisionEngine(max_need=9, max_refresh=6, p_tier1=0.30)

        # 全二类且未来槽位充足 -> 0 接取 + 刷新
        d1 = eng.decide(_make_slots(["tier2", "tier2", "tier2"]), need=9, remaining_refreshes=6)
        self.assertEqual((d1.pick_tier1, d1.pick_tier2, d1.should_refresh_after), (0, 0, True))

        # 2 个一类 + 1 个二类 -> 贪心接 2 个一类（高置信度优先）
        d2 = eng.decide(_make_slots(["tier1", "tier2", "tier1"]), need=9, remaining_refreshes=6)
        self.assertEqual((d2.pick_tier1, d2.pick_tier2), (2, 0))
        self.assertEqual(d2.selected_slots[0].slot_index, 3)

        # 触发保底边界 need=7, r=2 (未来最多6槽) -> 全二类时精准补接 1 个二类
        d3 = eng.decide(_make_slots(["tier2", "tier2", "tier2"]), need=7, remaining_refreshes=2)
        self.assertEqual((d3.pick_tier1, d3.pick_tier2), (0, 1))

        # 同样 need=7, r=2，若有 1 个一类 -> 接 1 个一类后满足 6 <= 6，不再补二类
        d4 = eng.decide(_make_slots(["tier1", "tier2", "tier2"]), need=7, remaining_refreshes=2)
        self.assertEqual((d4.pick_tier1, d4.pick_tier2), (1, 0))

        # 最后一批 r=0 -> 全接以保证凑满 9 个
        d5 = eng.decide(_make_slots(["tier1", "tier2", "tier2"]), need=3, remaining_refreshes=0)
        self.assertEqual((d5.pick_tier1, d5.pick_tier2), (1, 2))

    def test_monte_carlo_beats_naive_and_always_fills(self):
        eng = JhsDecisionEngine(max_need=9, max_refresh=6, p_tier1=0.30)
        rng = random.Random(42)
        dp_t1 = 0
        naive_t1 = 0
        days = 1000
        for _ in range(days):
            batches = [["tier1" if rng.random() < 0.30 else "tier2" for _ in range(3)] for _ in range(7)]
            naive_t1 += sum(1 for b in batches[:3] for x in b if x == "tier1")
            need = 9
            for idx, b in enumerate(batches):
                dec = eng.decide(_make_slots(b), need=need, remaining_refreshes=6 - idx)
                dp_t1 += dec.pick_tier1
                need -= dec.pick_tier1 + dec.pick_tier2
            self.assertEqual(need, 0)
        self.assertGreater(dp_t1 / days, naive_t1 / days + 2.5)

    def test_multi_account_state_isolation(self):
        t_a = object.__new__(RenWuJiHuiSuoCustom)
        t_a.config = SimpleNamespace(config_path=Path("config/Config_Alpha.json"))
        t_b = object.__new__(RenWuJiHuiSuoCustom)
        t_b.config = SimpleNamespace(config_path=Path("config/Config_Beta.json"))
        self.assertEqual(t_a._state_file_path().name, "state_Config_Alpha.json")
        self.assertEqual(t_b._state_file_path().name, "state_Config_Beta.json")
        self.assertNotEqual(t_a._state_file_path(), t_b._state_file_path())

    def test_transition_early_exit_inside_lifecycle(self):
        t = object.__new__(RenWuJiHuiSuoCustom)
        t._precheck_done = False
        t.avoid_margin = 0
        t.target_total = 9
        t.state = {"accepted_count": 9}
        t.logger = logging.getLogger("test_jhs_custom")
        with self.assertRaises(TaskCompleted):
            t.transition()

    def test_multiscale_tier1_templates(self):
        task = object.__new__(RenWuJiHuiSuoCustom)
        tpls = task._load_templates(_TEMPLATE_ROOT / "tier1")
        self.assertGreaterEqual(len(tpls), 9)
        for tpl_name, tpl_img in tpls.items():
            scaled = cv2.resize(
                tpl_img,
                (int(round(tpl_img.shape[1] * 0.85)), int(round(tpl_img.shape[0] * 0.85))),
                interpolation=cv2.INTER_AREA,
            )
            canvas = np.full((165, 275, 3), 40, dtype=np.uint8)
            y0, x0 = 10, 15
            canvas[y0 : y0 + scaled.shape[0], x0 : x0 + scaled.shape[1]] = scaled
            name, score, sc = task._match_best_multiscale(canvas, tpls)
            self.assertEqual(name, tpl_name)
            self.assertGreater(score, 0.95)
            self.assertAlmostEqual(sc, 0.85, places=2)

    def test_ocr_promote_sharingan(self):
        fake_ocr = SimpleNamespace(
            ocr=lambda img, box=None, size=None, raw_json=True: [{"text": "写轮眼", "score": 0.98}]
        )
        task = object.__new__(RenWuJiHuiSuoCustom)
        task.logger = logging.getLogger("test_jhs_ocr")
        task.tier1_templates = {}
        task._ocr_warned = False
        task.operationer = SimpleNamespace(recognizer=SimpleNamespace(_onnx_ocr=fake_ocr))

        fake_screen = np.full((900, 1600, 3), 60, dtype=np.uint8)
        fake_row = fake_screen[240:405, 640:915]
        tmp_file = _TEMPLATE_ROOT / "tier1" / "写轮眼.png"
        pre_exists = tmp_file.exists()
        try:
            res = task._try_ocr_promote_tier1(fake_row, fake_screen, 345.0, 1.0, 1.0)
            self.assertEqual(res, ("写轮眼", 0.99))
            self.assertIn("写轮眼", task.tier1_templates)
            self.assertEqual(task.tier1_templates["写轮眼"].shape[1], 202)
            self.assertTrue(tmp_file.exists())
        finally:
            if not pre_exists and tmp_file.exists():
                tmp_file.unlink()


if __name__ == "__main__":
    unittest.main()
