"""金币招财的进度解析，供任务和离线 OCR 校验共用。"""
import re
from collections import Counter

from backend.core.legacy.Exceptions import StepFailedError


_NUMBER_PAIR_RE = re.compile(r'(\d+)\s*/\s*(\d+)')
_EXTRA_NUMBER_RE = re.compile(r"[\d/／+＋−－.-]")
_FIELDS = {
    "招财轮次": re.compile(rf"第\s*{_NUMBER_PAIR_RE.pattern}\s*轮"),
    "累积投币": re.compile(rf"投币\s*[:：]?\s*{_NUMBER_PAIR_RE.pattern}"),
}


def extract_number_pairs(ocr_list) -> list:
    """仅按 OCR 返回顺序抽取数字对，不推断数字对所属字段。"""
    return [(int(a), int(b)) for item in ocr_list or []
            for a, b in _NUMBER_PAIR_RE.findall(item.text)]


def single_number_pair(ocr_list):
    """单区域识别：必须正好一个数字对，否则返回 None。"""
    pairs = extract_number_pairs(ocr_list)
    return pairs[0] if len(pairs) == 1 else None


def _read_subregion(recognize, name):
    rows = list(recognize(name) or [])
    text = "，".join(item.text for item in rows)
    other_label = "投币" if name == "招财轮次" else "轮"
    pair = single_number_pair(rows)
    # 子区允许只读出数字，但不能混入另一字段、负数、残缺分数或额外数字。
    if (pair is None or other_label in text
            or _EXTRA_NUMBER_RE.search(_NUMBER_PAIR_RE.sub("", text))):
        raise StepFailedError(f"无法确认{name}，停止招财")
    return pair


def parse_fortune_progress(recognize) -> tuple[tuple[int, int], tuple[int, int]]:
    """返回 (轮次, 投币) 两个数字对。recognize 按区域名返回带 text 的 OCR 条目。"""
    # Operationer 按置信度排序；场景中的两栏左右并排，不能按返回顺序认领。
    rows = list(recognize("已招财次数") or [])
    text = "，".join(item.text for item in rows)
    combined = extract_number_pairs(rows)
    if len(combined) > 2 or re.search(r"[+＋−－-]\s*\d", text):
        raise StepFailedError("招财合并区域含有多余数字对或带符号的读数，停止招财")
    labelled = {}
    for name, pattern in _FIELDS.items():
        matches = pattern.findall(text)
        if len(matches) > 1:
            raise StepFailedError(f"识别到多组{name}，停止招财")
        if matches:
            labelled[name] = tuple(map(int, matches[0]))

    if len(labelled) == 2:
        remainder = _NUMBER_PAIR_RE.sub("", text)
        if _EXTRA_NUMBER_RE.search(remainder):
            raise StepFailedError("招财合并区域含有多余或残缺的数字，停止招财")
        fields = labelled
    else:
        # 无标签时重读两个独立区域；有一栏可以确认时，禁止以冲突结果覆盖它。
        fields = {name: _read_subregion(recognize, name) for name in _FIELDS}
        # 即使合并区读数没有标签，也必须能与子区一一对应（允许返回顺序相反）。
        if (any(fields[name] != pair for name, pair in labelled.items())
                or Counter(combined) - Counter(fields.values())):
            raise StepFailedError("招财合并区域和子区域读数冲突，停止招财")

    current_round, total_round = fields["招财轮次"]
    current_coin, total_coin = fields["累积投币"]
    if not (1 <= current_round <= total_round and total_coin > 0 and 0 <= current_coin <= total_coin):
        raise StepFailedError(f"招财轮次或投币数越界，停止招财：{fields}")
    return fields["招财轮次"], fields["累积投币"]
