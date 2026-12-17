# -*- coding: utf-8 -*-
"""
autofix —— 机检 FAIL 一键修复（2026-12-16 v3，人工点击触发，绝不自动修/落盘）

【纪律】
  - 只修本次自检/机检报出的 FAIL，不碰 PASS 项；
  - 返回修后文本给编辑器，**不写文件**——人工看过、手动点"保存修订"才落盘；
  - 绝不自动触发、绝不自动开跑；
  - 涉及"缺内容/改真源/要重跑"的 FAIL 一律留人工，程序只给提示不动手。

【可自动修（确定性，10 项）】——都有明确锚可加/明确替换规则：
  1  台词容器成对      <d>[Chinese]…</d> 缺闭合时补
  3  画外闭嘴兜底      off-screen voiceover 后补 lips remain completely closed
  4  零否定词          rules.NEGATIVE_REWRITES 肯定改写
  5  零慢动作          clean_slow_words（仅 config.zero_slow_motion=true 才修，否则跳过）
  6  模糊口型词清零    clean_mouth_words
  9  禁音乐 N/A        non_diegetic_music 非 N/A -> N/A
  11 满框锚齐全        detailed_description 补 reaching every border of the 16:9 frame
  14 卡通加固锚        GNP 补卡通负面词前缀 + 正文补写实锚
  15 长度语句齐全      正文补弱语义句 + 镜块补帧数/秒数注释行（需 frames map）

【必须人工（6 项）】——缺内容/改真源/要重跑：
  2  七段齐全         缺整段，程序无从生成内容
  8  编号连续         要增删镜块
  10 ref≤3            要改 manifest 真源/重挂图
  12 Picture数一致    要改 subject_definitions/ref
  13 无翻译失败镜      TRANSLATION FAILED 要重跑 A 段翻译
  14 代号零残留        ⟦Sxx⟧/⟦Txx⟧ 需原文映射表，程序无从还原具体中文
"""
from __future__ import annotations
import re
from typing import Dict, List, Tuple

from . import rules
from .assembler import clean_negative_words, clean_mouth_words, clean_slow_words


# selfcheck 检查项名 -> 可修函数键
MANUAL_ITEMS = {
    "七段齐全", "编号连续", "ref≤3", "ref≤2",
    "Picture数一致", "无翻译失败镜", "代号零残留",
}
FIXABLE_ITEMS = {
    "台词容器成对", "画外闭嘴兜底", "零否定词", "零慢动作", "零慢动作(可选已关)",
    "模糊口型词清零", "non_diegetic_music全N/A", "满框锚齐全",
    "卡通加固锚齐全(基础层)", "长度语句齐全",
}

SEGS = ["Global Negative Prompt", "subject_definitions", "summary",
        "retention_analysis", "detailed_description",
        "overall_soundscape", "non_diegetic_music"]
BLOCK_RE = re.compile(r"(?=^## 镜头 \d+\s*$)", re.M)
N_RE = re.compile(r"## 镜头 (\d+)")


def _split_blocks(text: str):
    parts = BLOCK_RE.split(text)
    head = parts[0] if parts else ""
    blocks = [p for p in parts[1:]]
    return head, blocks


def _get_seg(block: str, name: str) -> Tuple[str, int, int]:
    """返回 (段值, 值起始位置, 值结束位置)；未找到返回 ('', -1, -1)。"""
    m = re.search(rf"^({re.escape(name)}:\s*)(.*)$", block, re.M)
    if not m:
        return "", -1, -1
    return m.group(2).strip(), m.start(2), m.end(2)


def _set_seg(block: str, name: str, value: str) -> str:
    pat = re.compile(rf"^({re.escape(name)}:\s*)(.*)$", re.M)
    if not pat.search(block):
        return block
    return pat.sub(lambda m: m.group(1) + value, block, count=1)


def _fix_dialogue_container(block: str) -> Tuple[str, bool]:
    """补 <d>[Chinese]…</d> 闭合：detailed 段里 <d> 开>闭时，在段尾补闭标签。"""
    val, s, e = _get_seg(block, "detailed_description")
    if not val:
        return block, False
    opens = val.count("<d>[Chinese]")
    closes = val.count("</d>")
    if opens <= closes:
        return block, False
    fixed = val + " </d>" * (opens - closes)
    return block[:s] + fixed + block[e:], True


def _fix_lips(block: str) -> Tuple[str, bool]:
    """画外闭嘴兜底：off-screen voiceover 数>闭嘴锚数时，给每条 voiceover 补闭嘴句。"""
    val, s, e = _get_seg(block, "detailed_description")
    if not val:
        return block, False
    vo = len(re.findall(r"off-screen voiceover", val))
    lc = len(re.findall(r"lips remain completely closed", val))
    if vo <= lc:
        return block, False
    fixed = val
    # 在每个 off-screen voiceover 短语后补闭嘴句（避开已带闭嘴的）
    def _add(m):
        seg = m.group(0)
        tail = fixed[m.end(): m.end() + 90]
        if "lips remain completely closed" in tail:
            return seg
        return seg + " while the visible person's lips remain completely closed"
    fixed = re.sub(r"off-screen voiceover", _add, fixed)
    return block[:s] + fixed + block[e:], True


def _fix_negative(block: str) -> Tuple[str, bool]:
    val, s, e = _get_seg(block, "detailed_description")
    if not val:
        return block, False
    fixed = clean_negative_words(val)
    return (block[:s] + fixed + block[e:], True) if fixed != val else (block, False)


def _fix_slow(block: str, enabled: bool) -> Tuple[str, bool]:
    if not enabled:
        return block, False
    val, s, e = _get_seg(block, "detailed_description")
    if not val:
        return block, False
    fixed = clean_slow_words(val)
    return (block[:s] + fixed + block[e:], True) if fixed != val else (block, False)


def _fix_mouth(block: str) -> Tuple[str, bool]:
    val, s, e = _get_seg(block, "detailed_description")
    if not val:
        return block, False
    fixed = clean_mouth_words(val)
    return (block[:s] + fixed + block[e:], True) if fixed != val else (block, False)


def _fix_ndm(block: str) -> Tuple[str, bool]:
    val, _, _ = _get_seg(block, "non_diegetic_music")
    if val == "N/A":
        return block, False
    return _set_seg(block, "non_diegetic_music", "N/A"), True


def _fix_full_frame(block: str) -> Tuple[str, bool]:
    val, s, e = _get_seg(block, "detailed_description")
    if not val or rules.FULL_FRAME_ANCHOR in val:
        return block, False
    return block[:s] + val.rstrip(" .") + ". " + rules.FULL_FRAME_ANCHOR + block[e:], True


def _fix_cartoon(block: str) -> Tuple[str, bool]:
    changed = False
    gnp, gs, ge = _get_seg(block, "Global Negative Prompt")
    if gnp and "anime, cartoon animation" not in gnp:
        gnp = rules.GNP_CARTOON_PREFIX + gnp
        block = block[:gs] + gnp + block[ge:]
        changed = True
    val, s, e = _get_seg(block, "detailed_description")
    if val and "Rendered as real photographic live-action footage" not in val:
        val = val.rstrip(" .") + ". " + rules.REAL_ANCHOR
        block = block[:s] + val + block[e:]
        changed = True
    return block, changed


def _fix_length(block: str, frames: int = 0) -> Tuple[str, bool]:
    """长度语句：正文补弱语义句 + 镜块补帧数/秒数注释行。需 frames，缺则跳过留人工。"""
    changed = False
    val, s, e = _get_seg(block, "detailed_description")
    if val and "a single continuous shot" not in val.lower():
        val = val.replace("[Shot ", "A single continuous shot from start to finish. [Shot ", 1)
        if "A single continuous shot" not in val:
            val = "A single continuous shot from start to finish. " + val
        block = block[:s] + val + block[e:]
        changed = True
    if frames:
        try:
            from .frame_map import comment_line
            m = N_RE.search(block)
            n = int(m.group(1)) if m else 0
            if n and not re.search(rf"^>\s*镜{n}\s*\|", block, re.M):
                block = block.rstrip() + "\n" + comment_line(n, int(frames)) + "\n"
                changed = True
        except Exception:
            pass
    return block, changed


def autofix(text: str, failed_names: List[str], cfg: dict = None,
            frames_map: dict = None) -> Tuple[str, dict]:
    """按报出的 FAIL 名做确定性修复。

    参数：
      text         英文版全文（编辑器当前内容）
      failed_names selfcheck 报出的 FAIL 项名列表（只修这些）
      cfg          配置（zero_slow_motion 控制慢动作修复开关）
      frames_map   镜号->帧数（长度注释行用，可选）
    返回：
      (修后文本, report)  report={fixed:[{name,shots}], manual:[{name,reason}], skipped:[...]}
    绝不写文件、绝不自动触发。
    """
    cfg = cfg or {}
    frames_map = frames_map or {}
    zero_slow = cfg.get("zero_slow_motion", True)
    head, blocks = _split_blocks(text)
    fixed: List[dict] = []
    manual: List[dict] = []
    skipped: List[dict] = []
    want = set(failed_names or [])

    # 人工项：只报不修
    for nm in sorted(want & MANUAL_ITEMS):
        manual.append({"name": nm, "reason": {
            "七段齐全": "缺整段，程序无从生成内容，请对照中文稿补齐",
            "编号连续": "需要增删镜块，请人工核对镜号",
            "ref≤3": "需改 manifest 真源/重挂图，4人同镜请拆镜或减ref",
            "ref≤2": "需改 manifest 真源/重挂图",
            "Picture数一致": "需改 subject_definitions/ref，属真源",
            "无翻译失败镜": "TRANSLATION FAILED 需重跑 A 段翻译",
            "代号零残留": "⟦Sxx⟧/⟦Txx⟧ 需原文映射表，程序无法还原具体中文",
        }.get(nm, "需人工处理")})

    new_blocks = []
    for block in blocks:
        m = N_RE.search(block)
        n = int(m.group(1)) if m else 0
        touched: List[str] = []
        # 逐项修（顺序敏感：否定词/慢动作/口型在正文层，先做；容器/锚后补）
        if "零否定词" in want:
            block, ch = _fix_negative(block); touched += ["零否定词"] if ch else []
        if ("零慢动作" in want or "零慢动作(可选已关)" in want) and zero_slow:
            block, ch = _fix_slow(block, True); touched += ["零慢动作"] if ch else []
        if "模糊口型词清零" in want:
            block, ch = _fix_mouth(block); touched += ["模糊口型词清零"] if ch else []
        if "画外闭嘴兜底" in want:
            block, ch = _fix_lips(block); touched += ["画外闭嘴兜底"] if ch else []
        if "non_diegetic_music全N/A" in want:
            block, ch = _fix_ndm(block); touched += ["禁音乐N/A"] if ch else []
        if "满框锚齐全" in want:
            block, ch = _fix_full_frame(block); touched += ["满框锚"] if ch else []
        if "卡通加固锚齐全(基础层)" in want:
            block, ch = _fix_cartoon(block); touched += ["卡通加固锚"] if ch else []
        if "长度语句齐全" in want:
            block, ch = _fix_length(block, frames_map.get(str(n), frames_map.get(n, 0)))
            touched += ["长度语句"] if ch else []
        if "台词容器成对" in want:
            block, ch = _fix_dialogue_container(block); touched += ["台词容器成对"] if ch else []
        for t in touched:
            fixed.append({"name": t, "shot": n})
        new_blocks.append(block)

    report = {"fixed": fixed, "manual": manual, "skipped": skipped,
              "total_fixed": len(fixed), "total_manual": len(manual)}
    return head + "".join(new_blocks), report


if __name__ == "__main__":
    sample = """## 镜头 1
```text
Global Negative Prompt: background music, blurry
subject_definitions: None
summary: A shot.
retention_analysis: None
detailed_description: [Shot 1] A scene without any wind. A person moves slowly with lips moving.
overall_soundscape: ambient.
non_diegetic_music: gentle piano music
```
"""
    fixed, rep = autofix(sample, ["零否定词", "零慢动作", "模糊口型词清零",
                                  "non_diegetic_music全N/A", "满框锚齐全",
                                  "卡通加固锚齐全(基础层)"], {"zero_slow_motion": True})
    print(fixed)
    print("报告:", rep)
