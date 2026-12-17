# -*- coding: utf-8 -*-
"""
selfcheck —— 全量自检（A 段最后一道关 + B 段跑前复用）

任何一项 FAIL，A 段不放行；阶段 B 提交前再跑一次。

检查项（对应团队铁律）：
1. 七段齐全
2. 编号连续（或严格递增不重复）
3. 台词容器成对 <d>…</d>
4. 台词逐字保留（中文原字未被翻译）
5. 画外独白闭嘴兜底（off-screen voiceover 数 == 闭嘴锚数，只数 detailed_description）
6. 正文零否定词
7. 零慢动作（可选层，默认开；config.zero_slow_motion=false 时跳过）
8. 模糊口型词清零
9. ref ≤ 3（v3：三人同镜允许，4人同镜直接拦）
10. Picture 数与 defs 一致
11. non_diegetic_music 全 N/A
12. 满框锚齐全
13. 翻译失败镜为 0（FAIL 时提示人工处理）
14. 代号零残留（⟦Sxx⟧/⟦Txx⟧ 必须全部还原成中文原文）
15. 卡通加固锚齐全（基础层：GNP 卡通负面词 + 正文写实锚）

其中 1/2/9/10/11 对整份 md 检查；6/7/8 只检查 detailed_description 段（正文），
避免 GNP 里的否定词（background music 等合法负面词）误报。
"""
from __future__ import annotations
import re
from dataclasses import dataclass
from typing import List, Tuple

from . import rules


@dataclass
class CheckResult:
    name: str
    ok: bool
    detail: str = ""
    warn: bool = False


def _blocks(text: str):
    """切出每个 ## 镜头 N 的正文块。"""
    parts = re.split(r"(?=^## 镜头 \d+\s*$)", text, flags=re.M)
    return [p for p in parts if re.match(r"^## 镜头 \d+", p)]


def _seg(block: str, name: str) -> str:
    m = re.search(rf"^{re.escape(name)}:\s*(.*)$", block, re.M)
    return m.group(1).strip() if m else ""


def _body_only(detailed: str) -> str:
    """剥掉正文中不可检查的文本层, 只留画面描写供否定词/慢动作/口型词检查。

    台词 <d>...</d> 与单引号 '...' 内的画面文字(书法/诗句/字幕)属文本层,
    按铁律逐字保留、不翻译, 其中的 without/no/slowly 等是剧情内容非生成瑕疵,
    必须豁免, 否则误报(如镜18'with heart, without heart'=有心无心)。
    """
    s = re.sub(r"<d>.*?</d>", " ", detailed, flags=re.S)       # 台词容器
    s = re.sub(r"'[^']*'", " ", s)                              # 单引号画面文字
    s = re.sub(r"\u201c[^\u201d]*\u201d", " ", s)               # 中文双引号
    return s


def check(text: str, expect_n: int = None, verbose: bool = True,
          zero_slow_motion: bool = True,
          require_length_note: bool = False) -> Tuple[bool, List[CheckResult]]:
    results: List[CheckResult] = []
    blocks = _blocks(text)
    nums = []
    segs_all = ["Global Negative Prompt", "subject_definitions", "summary",
                "retention_analysis", "detailed_description",
                "overall_soundscape", "non_diegetic_music"]

    # 1 七段齐全
    missing = []
    for b in blocks:
        for s in segs_all:
            if not re.search(rf"^{re.escape(s)}:", b, re.M):
                missing.append((re.search(r"## 镜头 (\d+)", b).group(1), s))
    results.append(CheckResult("七段齐全", not missing,
                               f"缺{missing[:5]}" if missing else f"{len(blocks)}镜×7段"))

    # 2 编号连续
    for b in blocks:
        nums.append(int(re.search(r"## 镜头 (\d+)", b).group(1)))
    if expect_n:
        ok = nums == list(range(1, expect_n + 1))
        detail = f"{len(nums)}镜，期望1-{expect_n}"
    else:
        ok = len(nums) == len(set(nums)) and nums == sorted(nums)
        detail = f"严格递增不重复，首{nums[:5]}尾{nums[-5:]}" if nums else "无镜头"
    results.append(CheckResult("编号连续", ok, detail))

    # detailed 段集合
    detailed = [_seg(b, "detailed_description") for b in blocks]

    # 3 台词容器成对（只数 detailed）
    d_open = sum(x.count("<d>[Chinese]") for x in detailed)
    d_close = sum(x.count("</d>") for x in detailed)
    results.append(CheckResult("台词容器成对", d_open == d_close, f"开{d_open}/闭{d_close}"))

    # 4 台词逐字保留：detailed 里不应出现翻译腔的英文台词（粗判：<d> 内容含中文字符）
    bad_talk = []
    for d in detailed:
        for m in re.finditer(r"<d>\[Chinese\]\s*(.*?)\s*</d>", d):
            inner = m.group(1)
            if not re.search(r"[\u4e00-\u9fff]", inner):
                bad_talk.append(inner[:30])
    results.append(CheckResult("台词逐字保留(中文)", not bad_talk,
                               f"疑似被翻译:{bad_talk[:3]}" if bad_talk else "全部中文原字"))

    # 5 画外独白闭嘴兜底（只数 detailed）
    vo = sum(len(re.findall(r"off-screen voiceover", x)) for x in detailed)
    lc = sum(len(re.findall(r"lips remain completely closed", x)) for x in detailed)
    results.append(CheckResult("画外闭嘴兜底", vo == lc, f"画外{vo}/闭嘴{lc}"))

    # 6 正文零否定词（只查画面描写, 豁免台词/引号内诗句）
    bodies = [_body_only(d) for d in detailed]
    neg_hits = []
    for i, body in enumerate(bodies, 1):
        for w in rules.NEGATIVE_BODY_WORDS:
            if w in (" " + body + " ").lower():
                neg_hits.append((i, w.strip()))
    results.append(CheckResult("正文零否定词", not neg_hits,
                               f"命中{neg_hits[:5]}" if neg_hits else "0"))

    # 7 零慢动作（可选层；关闭时不清理也不判 FAIL）
    if zero_slow_motion:
        slow = re.findall(r"in slow motion|slow-motion|slowly", "\n".join(bodies), re.I)
        results.append(CheckResult("零慢动作", not slow, f"命中{len(slow)}"))
    else:
        results.append(CheckResult("零慢动作(可选已关)", True, "已关闭，跳过检查"))

    # 8 模糊口型词清零（正文画面描写, 豁免台词）
    mouth = []
    for i, body in enumerate(bodies, 1):
        for w in rules.MOUTH_BAD:
            if re.search(re.escape(w), body, re.I):
                mouth.append((i, w))
    results.append(CheckResult("模糊口型词清零", not mouth,
                               f"命中{mouth[:5]}" if mouth else "0"))

    # 9 ref ≤ 3（v3 三人同镜允许，4人拦）+ 10 Picture 数一致
    over2, mismatch = [], []
    for b in blocks:
        n = re.search(r"## 镜头 (\d+)", b).group(1)
        defs = _seg(b, "subject_definitions")
        nsub = 0 if defs == "None" else len(re.findall(r"<Subject \d+>", defs))
        npic = len(re.findall(r"<Picture \d+>", b))
        if nsub > 3:
            over2.append(n)
        if nsub != npic:
            mismatch.append((n, nsub, npic))
    results.append(CheckResult("ref≤3", not over2, f"超限镜(>3){over2}"))
    results.append(CheckResult("Picture数一致", not mismatch, f"不一致{mismatch[:5]}"))

    # 11 禁音乐 N/A
    ndm = [_seg(b, "non_diegetic_music") for b in blocks]
    bad_ndm = [i + 1 for i, x in enumerate(ndm) if x != "N/A"]
    results.append(CheckResult("non_diegetic_music全N/A", not bad_ndm,
                               f"异常镜{bad_ndm[:8]}"))

    # 12 满框锚
    no_anchor = [i + 1 for i, d in enumerate(detailed)
                 if "reaching every border of the 16:9 frame" not in d]
    results.append(CheckResult("满框锚齐全", not no_anchor, f"缺锚镜{no_anchor[:8]}"))

    # 13 翻译失败占位
    failed = [i + 1 for i, d in enumerate(detailed) if "TRANSLATION FAILED" in d]
    results.append(CheckResult("无翻译失败镜", not failed,
                               f"失败镜{failed}" if failed else "0",
                               warn=bool(failed)))

    # 14 代号零残留
    leaks = re.findall(r"⟦[ST]\d+⟧", text)
    results.append(CheckResult("代号零残留", not leaks,
                               f"残留{leaks[:5]}" if leaks else "0"))

    # 15 卡通加固（基础层）：GNP 卡通负面词前缀 + 正文写实锚，逐镜检查
    no_cart = []
    for b in blocks:
        gnp_line = _seg(b, "Global Negative Prompt")
        dd = _seg(b, "detailed_description")
        if ("anime, cartoon animation" not in gnp_line or
                "Rendered as real photographic live-action footage" not in dd):
            no_cart.append(int(re.search(r"## 镜头 (\d+)", b).group(1)))
    results.append(CheckResult("卡通加固锚齐全(基础层)", not no_cart,
                               f"缺锚镜{no_cart[:8]}" if no_cart else f"{len(blocks)}镜齐全"))

    # 16 长度语句齐全（可选，仅模块化项目开启 require_length_note）：
    # 方案A——正文弱语义 "A single continuous shot" + 镜块注释行 "> 镜N | X frames | Y.YYs"。
    # 注释行供人核对、不进模型语义输入；默认关闭以兼容旧项目（旧稿无此注释不判 FAIL）。
    if require_length_note:
        weak = [i + 1 for i, d in enumerate(detailed)
                if "a single continuous shot" not in d.lower()]
        no_note = []
        for b in blocks:
            n = int(re.search(r"## 镜头 (\d+)", b).group(1))
            if not re.search(rf"^>\s*镜{n}\s*\|\s*\d+\s*frames\s*\|\s*\d+\.\d{{2}}s", b, re.M):
                no_note.append(n)
        results.append(CheckResult("长度语句齐全", not weak and not no_note,
                                   f"缺弱语义镜{weak[:6]} 缺注释镜{no_note[:6]}"
                                   if (weak or no_note) else f"{len(blocks)}镜齐全"))

    ok = all(r.ok for r in results)
    if verbose:
        print("=" * 60)
        print(f"自检: {'全绿' if ok else '有FAIL'}（{len(results)}项）")
        for r in results:
            flag = "FAIL" if not r.ok else ("WARN" if r.warn else "PASS")
            print(f"  [{flag}] {r.name}: {r.detail}")
        print("=" * 60)
    return ok, results


if __name__ == "__main__":
    import os
    p = os.path.join(os.path.dirname(__file__), "..", "output", "sample_en.md")
    if os.path.exists(p):
        check(open(p, encoding="utf-8").read())
    else:
        print("无样例输出，先跑 assembler 生成")
