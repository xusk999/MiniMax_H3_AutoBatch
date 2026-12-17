# -*- coding: utf-8 -*-
"""
frame_map —— 时长标注 -> 帧数（17n+5 合法档单一真源，2026-12-16 老哥拍板版）

【铁律】团队潜空间对齐要求帧数 = 17n+5。合法档只认这四档：
    73(17*4+5) / 90(17*5+5) / 107(17*6+5) / 124(17*7+5)
对应秒数（24fps，两位小数）：
    73=3.04s / 90=3.75s / 107=4.46s / 124=5.17s

【口径（v3 定稿，盖过前面所有）】
  - 有标注：按秒就近取合法档（如 3s->73、4s->90、5s->124、4.46s->107）；
  - 没标注：默认 107 帧（4.46s）；
  - 6s/7s 等超长标注：124 封顶（缩水接受，不再另想拉长方案）；
  - 秒数一律按帧数反算、两位小数展示（不用标注原值，杜绝矛盾）。

【单一真源】L0 上传解析把每镜帧数写进 manifest.frames；
assembler 的长度注释行、batch_engine 的 length 注入都从同一份帧数派生。
"""
from __future__ import annotations
import re
from typing import Dict, List

# 合法帧档 -> 秒数（24fps 反算，两位小数）
FRAME_TO_SEC: Dict[int, str] = {
    73: "3.04",
    90: "3.75",
    107: "4.46",
    124: "5.17",
}
LEGAL_FRAMES: List[int] = sorted(FRAME_TO_SEC)          # [73, 90, 107, 124]
DEFAULT_FRAMES = 107                                     # 没标注默认 4.46s
MAX_FRAMES = 124                                         # 封顶

# 中文稿时长标注：【5s】/【4.46秒】/5秒/5s/时长5秒 等
DUR_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:s|秒)", re.I)


def is_legal(frames: int) -> bool:
    """帧数是否符合 17n+5 且在合法档内。"""
    try:
        return int(frames) % 17 == 5 and int(frames) in FRAME_TO_SEC
    except (TypeError, ValueError):
        return False


def sec_to_frames(sec: float) -> int:
    """秒数 -> 就近合法帧档；超长按 124 封顶。

    就近按「该档秒数与标注秒数的绝对差」取最小；并列时取较小帧档。
    4.46s 精确命中 107；5s 命中 124（差0.17 < 107差0.54）。
    """
    try:
        s = float(sec)
    except (TypeError, ValueError):
        return DEFAULT_FRAMES
    if s <= 0:
        return DEFAULT_FRAMES
    best = min(LEGAL_FRAMES,
               key=lambda f: (abs(float(FRAME_TO_SEC[f]) - s), f))
    return best


def parse_duration(text: str) -> float | None:
    """从时长标注文本里抠出秒数（第一个数字+s/秒）。无则 None。"""
    if not text:
        return None
    m = DUR_RE.search(str(text))
    return float(m.group(1)) if m else None


def frames_from_annotation(annotation: str) -> int:
    """时长标注（如 '5s' / '4.46秒' / '【7s】'）-> 帧数；无标注默认 107。"""
    sec = parse_duration(annotation)
    return sec_to_frames(sec) if sec is not None else DEFAULT_FRAMES


def frames_to_sec(frames: int) -> str:
    """帧数 -> 秒数字符串（两位小数）。合法档查表；非标档按 24fps 反算。"""
    try:
        f = int(frames)
    except (TypeError, ValueError):
        f = DEFAULT_FRAMES
    if f in FRAME_TO_SEC:
        return FRAME_TO_SEC[f]
    return f"{f / 24:.2f}"


def build_frames_map(annotations: Dict[int, str]) -> Dict[str, int]:
    """按镜号标注表生成 manifest.frames（含 _default 与 _rule 元信息）。

    annotations: {镜号(int): 时长标注(str)}；没标注的镜不单列，走 _default=107。
    """
    out: Dict[str, int] = {"_default": DEFAULT_FRAMES}
    for n, ann in sorted(annotations.items()):
        f = frames_from_annotation(ann)
        if f != DEFAULT_FRAMES:             # 默认档不必逐镜写，减少清单体积
            out[str(n)] = f
    return out


def comment_line(n: int, frames: int) -> str:
    """生成镜块元数据注释行（供人核对，不进模型语义输入）。"""
    return f"> 镜{n} | {frames} frames | {frames_to_sec(frames)}s"


if __name__ == "__main__":
    print("合法档:", [(f, FRAME_TO_SEC[f]) for f in LEGAL_FRAMES])
    for ann in ["3s", "4s", "5s", "6s", "7s", "4.46秒", "【5s】", "", "3.5s"]:
        f = frames_from_annotation(ann)
        print(f"  {ann!r:10} -> {f} 帧 / {frames_to_sec(f)}s  {comment_line(1, f)}")
