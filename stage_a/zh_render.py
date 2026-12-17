# -*- coding: utf-8 -*-
"""
zh_render —— 规范化中文版渲染（2026-12-16 标题式五字段定稿版）

承接小薇 4 条意见 / 老哥 14:27 约定的规范格式，纯 L0、秒级、不启 llama、不写盘。

【目标格式】
  ## 角色定义
  角色名 | 代号 | 服装描述            （从原稿末尾「已明确写出但不规范的角色说明段」识别转换）
  > 画外/旁白：…                     （只进 who/voice，不建 ref）
  > 群演（不进角色表）：…             （群演不进表）
  > 别名归一：…                      （白浅/素素 等归一）

  ##### 镜头 N｜*.**秒｜分镜主题
  > 镜N | XXX frames | X.XXs
  - 画面：
  - 运镜：
  - 特效：
  - 台词：
  - 声音：

【纪律】
  - 帧数/秒数取自 manifest.frames 单一真源（17n+5 合法档、两位小数）；
  - 5 镜一块用 `>` 注释行，注释不进模型语义输入；
  - 绝不读 config.role_defs（那是 3b 产物、会串项目），角色唯一真源 = 原稿文档；
  - 只识别稿中明确写出的角色说明段，绝不从画面正文凭空猜角色；
  - 原稿一字不改，同目录加后缀另存，input_md 不自动切。
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from .frame_map import (DEFAULT_FRAMES, comment_line, frames_to_sec, is_legal)
from .role_defs import loose_roles_to_defs, parse_loose_role_list
from .zh_parser import PIPE_RE

BLOCK_SIZE = 5
SUFFIX = "_规范化中文版"
HEAD_TAG = "> [规范稿]"
_SKIP_BLOCK_RE = re.compile(r"^> ── 分镜块")
_SKIP_FRAME_RE = re.compile(r"^> 镜\d+ \|")
_TITLE_RE = re.compile(r"^#{2,5}\s*镜头\s*\d+｜")
_FIELD_RE = re.compile(r"^\s*[-*]?\s*(画面|运镜|特效|台词|声音)\s*[：:]")

# 确定性运镜词表（L0 只做格式活，不启 llama 做语义润色）
CAM_WORDS = ("远景", "中景", "近景", "特写", "全景", "俯拍", "仰拍", "跟拍", "推镜",
             "拉镜", "平移", "摇镜", "环绕", "固定", "长镜头", "蒙太奇", "组合",
             "落镜", "转场", "对望", "下坠", "升格", "空镜", "微距", "过肩",
             "慢镜头", "慢放", "慢动作")


def _clean_cell(text: str) -> str:
    s = str(text or "").replace("\r", " ").replace("\n", " ")
    s = s.replace("｜", "，").replace("|", "，")
    return " ".join(s.split()).strip()


def _frames_for(n: int, shot, frames_map: Dict) -> int:
    fm = frames_map or {}
    raw = fm.get(str(n))
    if raw is None:
        raw = fm.get("_default")
    try:
        f = int(raw)
    except (TypeError, ValueError):
        f = int(getattr(shot, "frames", 0) or 0) or DEFAULT_FRAMES
    return f if is_legal(f) else DEFAULT_FRAMES


def _split_cam(title: str) -> Tuple[str, str]:
    """从镜头名确定性拆出运镜词；剩余作分镜主题，空则沿用原名。"""
    cams = [w for w in CAM_WORDS if w in title]
    rest = title
    for w in cams:
        rest = rest.replace(w, "")
    rest = re.sub(r"[\s、·/]+", "", rest).strip()
    return "、".join(cams), (rest or title)


def _dialogue_text(shot) -> str:
    raw = str(getattr(shot, "raw_line", "") or "").strip()
    if raw:
        return _clean_cell(raw)
    speakers = getattr(shot, "speakers", None) or []
    if speakers:
        parts = []
        for sp in speakers:
            parts.append(f"**{getattr(sp, 'name', '')}**：<d>[Chinese] {getattr(sp, 'line', '')}</d>")
        return _clean_cell(" ".join(parts))
    return "无"


def _head_lines(meta: Dict, nshot: int, source: str) -> List[str]:
    head = [f"项目：{meta.get('project', '')}", f"来源：{source}",
            f"原格式：{meta.get('format', '')}", f"镜数：{nshot}",
            f"生成：{datetime.now():%Y-%m-%d %H:%M:%S}"]
    return [
        HEAD_TAG + " " + " ｜ ".join(head),
        HEAD_TAG + " 本文件由 WebUI「规范化中文版」生成（纯 L0，未启 llama）；当前中文稿未改动，确认后手动点「设为当前中文稿」。",
        HEAD_TAG + " 帧数档位来自 manifest.frames 单一真源；`> 镜N | …` 注释行仅供人核对，不进模型语义输入。",
        HEAD_TAG + " 角色信息从原稿写明的说明段识别转换，不读配置、不从画面正文猜；角色映射仍走 3b 人工确认。",
        "",
    ]


def _role_lines(source_text: str) -> List[str]:
    """从原稿末尾不规范角色说明段 -> 规范角色定义块 + 画外/群演/别名注释。"""
    loose = parse_loose_role_list(source_text or "")
    roles, _ = loose_roles_to_defs(loose)
    if not roles:
        return []
    out = ["## 角色定义", "", "角色名 | 代号 | 服装描述"]
    alias_notes = []
    for r in roles:
        name = r.name
        if r.aliases:
            name = f"{r.name}（{'/'.join(r.aliases)}）"
            for a in r.aliases:
                alias_notes.append(f"{a} → {r.name}")
        out.append(f"{name} | {r.code} | {_clean_cell(r.costume)}")
    for lr in loose.roles:
        if lr.offscreen:
            out.append(f"> 画外/旁白：{lr.name}（只进 who/voice，不建 ref）")
    if loose.group_cast:
        out.append("> 群演（不进角色表）：" + "、".join(loose.group_cast))
    if alias_notes:
        out.append("> 别名归一：" + "；".join(alias_notes))
    out.append("")
    return out


def _shot_lines(n: int, shot, frames_map: Dict, idx: int,
                block_start: int, block_end: int) -> List[str]:
    f = _frames_for(n, shot, frames_map)
    sec = frames_to_sec(f)
    cam, topic = _split_cam(_clean_cell(getattr(shot, "title", "") or shot.get("运镜", "")) or f"镜{n}")
    out: List[str] = []
    if idx % BLOCK_SIZE == 0:
        out.append(f"> ── 分镜块 {idx // BLOCK_SIZE + 1}（镜 {block_start}-{block_end}） ──")
    out.append(f"##### 镜头 {n}｜{sec}秒｜{topic}")
    out.append(comment_line(n, f))
    out.append("- 画面：" + _clean_cell(shot.get("画面", "")))
    out.append("- 运镜：" + (cam or "无"))
    out.append("- 特效：" + (_clean_cell(shot.get("特效", "")) or "无"))
    out.append("- 台词：" + _dialogue_text(shot))
    out.append("- 声音：" + (_clean_cell(shot.get("声音", "")) or "无"))
    out.append("")
    return out


def _is_generated_line(st: str) -> bool:
    return (st.startswith(HEAD_TAG) or st == "## 角色定义" or
            st.startswith("> 画外/旁白：") or st.startswith("> 群演（不进角色表）：") or
            st.startswith("> 别名归一：") or st == "角色名 | 代号 | 服装描述" or
            bool(_SKIP_BLOCK_RE.match(st)) or bool(_SKIP_FRAME_RE.match(st)) or
            bool(_TITLE_RE.match(st)) or bool(_FIELD_RE.match(st)))


def render_standard_md(shots: List, meta: Optional[Dict] = None,
                       frames_map: Optional[Dict] = None,
                       source_text: Optional[str] = None) -> str:
    """渲染规范中文稿全文；纯函数，不写盘、不启模型、不读 config。"""
    meta = meta or {}
    fm = frames_map or {}
    by_n = {int(getattr(s, "n", 0)): s for s in shots}
    src = meta.get("source", "")
    if source_text:
        m = re.search(r"^> (?:\[规范稿\] )?项目：.*?｜ 来源：(\S+)", source_text, re.M)
        if m:
            src = m.group(1)
    lines = _head_lines(meta, len(shots), src)
    lines.extend(_role_lines(source_text or ""))
    lines.append("")

    shot_ns = [int(getattr(s, "n", i + 1)) for i, s in enumerate(shots)]
    for i, s in enumerate(shots):
        n = shot_ns[i]
        a, b = n, shot_ns[min(i + BLOCK_SIZE - 1, len(shots) - 1)]
        lines.extend(_shot_lines(n, s, fm, i, a, b))
    return "\n".join(lines).rstrip() + "\n"


def standard_filename(src_path: str) -> str:
    import os
    stem = os.path.splitext(os.path.basename(src_path))[0]
    if stem.endswith(SUFFIX):
        return stem + ".md"
    return stem + SUFFIX + ".md"


if __name__ == "__main__":
    import sys
    from .zh_parser import parse, detect_format
    p = sys.argv[1] if len(sys.argv) > 1 else "input/三生三世test.md"
    txt = open(p, encoding="utf-8").read()
    out = render_standard_md(parse(txt), {"project": "test", "source": p,
                                          "format": detect_format(txt)}, source_text=txt)
    print(f"{p}: {len(parse(txt))} 镜 -> {len(out.splitlines())} 行")
    print(out[:1400])
