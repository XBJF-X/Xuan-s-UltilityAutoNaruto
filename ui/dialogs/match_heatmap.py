# -*- coding: utf-8 -*-
"""场景识别失败时的模板匹配热力图对话框（非 modal）。

后端 ``GET /api/resource/scenes/{id}/match-heatmap/{element_id}`` 返回一张
JET 色图叠加在 ROI 原图上的 PNG：颜色越暖=相似度越高，红/绿框=最高响应位置。
本对话框只负责展示图片与指标，不阻塞主界面（调用方用 ``show()`` 而非 ``exec()``）。
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QHBoxLayout, QLabel, QVBoxLayout, QWidget

from ui.resources.theme import px
from ui.widgets.common import compact_button
from ui.widgets.controls import DenseDialog


class MatchHeatmapDialog(DenseDialog):
    """模板匹配热力图查看器（含元素名/相似度/阈值/ROI/最高响应框）。"""

    def __init__(self, pixmap: QPixmap, info: dict | None = None,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("模板匹配热力图")
        self.setModal(False)
        self._pixmap = pixmap
        info = dict(info or {})

        layout = QVBoxLayout(self)
        layout.setContentsMargins(px(14), px(12), px(14), px(12))
        layout.setSpacing(px(8))

        name = str(info.get("name") or info.get("element_name") or "")
        title = QLabel(f"模板匹配热力图 · {name}" if name else "模板匹配热力图")
        title.setProperty("role", "title")
        layout.addWidget(title)

        summary = self._summary_text(info)
        if summary:
            summary_label = QLabel(summary)
            summary_label.setWordWrap(True)
            summary_label.setTextInteractionFlags(
                Qt.TextInteractionFlag.TextSelectableByMouse)
            layout.addWidget(summary_label)

        image = QLabel()
        image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        image.setMinimumSize(px(320), px(200))
        if pixmap.isNull():
            image.setText("热力图加载失败（图片为空）")
        else:
            max_w, max_h = px(1000), px(620)
            scaled = pixmap
            if pixmap.width() > max_w or pixmap.height() > max_h:
                scaled = pixmap.scaled(
                    max_w, max_h,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation)
            image.setPixmap(scaled)
        layout.addWidget(image, 1)

        legend = QLabel(
            "颜色：蓝=相似度低 → 红=相似度高；红/绿框=最高响应位置。"
            "最高响应低于阈值时，可对照该位置适当下调阈值。")
        legend.setProperty("role", "tertiary")
        legend.setWordWrap(True)
        layout.addWidget(legend)

        footer = QHBoxLayout()
        footer.addStretch(1)
        close_btn = compact_button("关闭")
        close_btn.clicked.connect(self.close)
        footer.addWidget(close_btn)
        layout.addLayout(footer)

        self.resize(px(760), px(560))

    @staticmethod
    def _summary_text(info: dict) -> str:
        """把失败指标拼成人类可读摘要（缺字段时跳过）。"""
        lines: list[str] = []
        max_score = info.get("max_score", info.get("max_val"))
        threshold = info.get("threshold")
        if max_score is not None:
            line = f"最高相似度：{float(max_score):.3f}"
            if threshold is not None:
                line += f" / 当前阈值：{float(threshold):.3f}"
            lines.append(line)
        roi = info.get("roi")
        if isinstance(roi, (list, tuple)) and len(roi) == 4:
            lines.append(
                f"ROI：(x={int(roi[0])}, y={int(roi[1])}, "
                f"w={int(roi[2])}, h={int(roi[3])})")
        best_box = info.get("best_box")
        if isinstance(best_box, (list, tuple)) and len(best_box) == 4:
            box = [int(v) for v in best_box]
            lines.append(
                f"最高响应框：(x1={box[0]}, y1={box[1]}, x2={box[2]}, y2={box[3]})")
        if isinstance(max_score, (int, float)) and isinstance(threshold, (int, float)):
            if float(max_score) < float(threshold):
                lines.append(f"建议：阈值 ≤ {float(max_score):.3f} 才可能命中（注意误判）")
        return "\n".join(lines)


__all__ = ["MatchHeatmapDialog"]
