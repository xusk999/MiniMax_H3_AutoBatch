# -*- coding: utf-8 -*-
"""
normalizer —— 中文版提示词改写为团队标准写法（代号保护之前的第一道工序）

其他 chat 生成的中文版没有团队写法，直接进代号保护会丢台词：
    - 台词：侯方域：此扇赠卿，以寄心意
改为：
    - 台词：**侯方域**：<d>[Chinese] 此扇赠卿，以寄心意</d>

同时把画面/特效字段里"视频中需要出现的中文"统一成标准中文引号 “…”，
这样 placeholder.PlaceholderMap 才能把它换成 ⟦Sxx⟧ 代号保护、翻译后原样还原。

纪律：本模块只改写「写法」，不改任何一个中文字；已是团队写法时幂等不动。
"""
from __future__ import annotations
import os
import re
import shutil
import datetime
from typing import Tuple, Dict

DIALOGUE_FIELD = re.compile(
    r"^(\s*[-*]?\s*(?:台词|对白|line)\s*[：:]\s*)(.*)$", re.I)
PICTURE_FIELD = re.compile(
    r"^(\s*[-*]?\s*(?:画面|场景|特效|氛围|运镜|镜头|scene|image|fx|cam)\s*[：:]\s*)(.*)$", re.I)
D_CONTAINER = re.compile(r"<d>\s*\[Chinese\]\s*.*?\s*</d>", re.I | re.S)
SPEAKER_HEAD = re.compile(
    r"^(?:\*\*)?\s*([^：:（(\*]{1,12}?)\s*(?:[（(]([^）)]*)[）)])?\s*(?:\*\*)?\s*[：:]\s*(.+)$", re.S)
NO_LINE = re.compile(r"^(无|无台词|没有|none|n/a|null|—|-|\s*)$", re.I)
OFFSCREEN = ("画外", "旁白", "voiceover", "off-screen", "offscreen")
CJK = re.compile(r"[\u4e00-\u9fff]")

# 各种引号对 -> 标准中文双引号（placeholder 保护的就是这一对）
QUOTE_PAIRS = [("「", "」"), ("『", "』"), ("《", "》"),
               ("\u201c", "\u201d"), ('"', '"'), ("‘", "’"), ("'", "'")]


def _normalize_dialogue(value: str) -> Tuple[str, bool]:
    """把一条台词字段值改成 **说话人（声线）**：<d>[Chinese] 原文</d>。"""
    v = value.strip()
    if NO_LINE.match(v) or D_CONTAINER.search(v):
        return value, False  # 已是团队写法或无台词，幂等
    m = SPEAKER_HEAD.match(v)
    if m:
        name = m.group(1).strip().strip("*")
        style = (m.group(2) or "").strip()
        line = m.group(3).strip()
    else:
        name, style, line = "旁白", "画外", v
    if not line or not CJK.search(line):
        return value, False
    off = any(k.lower() in v.lower() for k in OFFSCREEN)
    bits = [name]
    if style:
        bits.append(style)
    if off and "画外" not in style and "voiceover" not in style.lower():
        bits.append("画外")
    head = "**" + name + ("（" + "，".join(bits[1:]) + "）" if len(bits) > 1 else "") + "**"
    # 去掉可能重复的容器/尾注括号，只保留台词原字
    line = re.sub(r"（(?:画外独白|闭嘴兜底)[^）]*）\s*$", "", line).strip()
    return f"{head}：<d>[Chinese] {line}</d>", True


def _normalize_picture_text(value: str) -> Tuple[str, int]:
    """把引号内中文画面文字统一成标准 “…”，便于代号保护。"""
    out, hits = value, 0
    for lq, rq in QUOTE_PAIRS:
        if lq == "\u201c":
            continue  # 已是标准引号
        pat = re.escape(lq) + r"([^" + re.escape(rq) + r"]*)" + re.escape(rq)

        def _rep(m):
            nonlocal hits
            inner = m.group(1)
            if not CJK.search(inner):
                return m.group(0)
            hits += 1
            return "\u201c" + inner + "\u201d"
        out = re.sub(pat, _rep, out)
    return out, hits


def normalize_text(md_text: str) -> Tuple[str, Dict[str, int]]:
    """整份 md 改写，返回 (新文本, 统计)。幂等。"""
    stats = {"dialogue": 0, "picture": 0}
    lines = md_text.splitlines(keepends=True)
    out = []
    for line in lines:
        nl = "\n" if line.endswith("\n") else ""
        body = line.rstrip("\r\n")
        dm = DIALOGUE_FIELD.match(body)
        if dm:
            new, changed = _normalize_dialogue(dm.group(2))
            if changed:
                stats["dialogue"] += 1
                out.append(dm.group(1) + new + nl)
                continue
        pm = PICTURE_FIELD.match(body)
        if pm:
            new, hits = _normalize_picture_text(pm.group(2))
            if hits:
                stats["picture"] += hits
                out.append(pm.group(1) + new + nl)
                continue
        out.append(line)
    return "".join(out), stats


def normalize_file(path: str, backup: bool = True) -> Tuple[bool, Dict[str, str]]:
    """原地修好中文版 .md；改前备份一份，返回 (是否改动, 统计描述)。"""
    src = open(path, encoding="utf-8").read()
    new, stats = normalize_text(src)
    if new == src:
        return False, {"note": "已是团队标准写法，无需改动",
                       "dialogue": "0", "picture": "0", "backup": ""}
    bak = ""
    if backup:
        stamp = datetime.datetime.now().strftime("%Y%m%d")
        bak = f"{path}.bak_原格式_{stamp}.md"
        if not os.path.exists(bak):
            shutil.copy2(path, bak)
    open(path, "w", encoding="utf-8").write(new)
    return True, {"note": "已改写并备份原稿",
                 "dialogue": str(stats["dialogue"]), "picture": str(stats["picture"]),
                 "backup": os.path.basename(bak)}


if __name__ == "__main__":
    import sys
    p = sys.argv[1] if len(sys.argv) > 1 else "Y:/autobatch/input/桃花扇.md"
    txt = open(p, encoding="utf-8").read()
    new, st = normalize_text(txt)
    print(st)
    for a, b in zip(txt.splitlines(), new.splitlines()):
        if a != b:
            print("-", a)
            print("+", b)
