# -*- coding: utf-8 -*-
"""
zh_parser —— 中文版提示词解析器（A 段第 1 步）

把团队写法的中文版 .md 拆成逐镜结构化字段，供后续 LLM 翻译 / 英文组装使用。

【支持的输入格式】（团队现有《考城隍》《小官人》中文版写法）：
    ### 镜头 1｜4.46秒｜引·阴差来召

    - 画面：宋焘仰卧在粗布被褥里……
    - 运镜：固定机位，受控推近至面部特写……
    - 特效：淡灰雾气自画面四边渗入……
    - 台词：**宋焘（画外，清朗沉稳男声）**：<d>[Chinese] 这场病……</d> （画外独白·闭嘴兜底……）
    - 声音：清晰的人物说话声、清晨旧宅的轻风……无背景音乐。

【兼容设计】：
    - 标题允许 `### 镜头 N`、`## 镜头 N`、`### 第N镜`、`### 镜头N` 等变体；
    - 时长/段落是可选的（用 ｜、| 分隔，取第一段数字为镜号）；
    - 字段名支持同义：画面/场景、运镜/镜头、特效/氛围、台词/对白、声音/声场/音效；
    - 缺字段不报错，留空字符串，组装阶段按默认值处理；
    - 台词里的 `<d>[Chinese]…</d>` 原样抽出（绝不翻译），并解析说话人、是否画外。

【输出】List[Shot]，Shot 是 dataclass：
    n, title, para, duration, 画面, 运镜, 特效, 台词原文(含<d>), 声音,
    speakers=[{name, style, line, offscreen}], has_dialogue
"""
from __future__ import annotations
import re
from dataclasses import dataclass, field
from typing import List, Dict, Optional

# 标题：### 镜头 1｜4.46秒｜引·阴差来召  /  ## 镜头 1  /  ### 第1镜 等
TITLE_RE = re.compile(r"^#{2,5}\s*(?:镜头|第)\s*(\d+)\s*镜?\s*(?:[｜|].*)?$")
# 管道符行（三生三世test.md 格式）：
#   1【5s】远景推镜｜画面内容｜光影氛围｜音效｜字幕
#   字段顺序：镜头名｜画面｜光影｜音效｜字幕（镜号+【时长】在最前）
PIPE_RE = re.compile(r"^\s*(\d+)\s*[【\[]\s*(\d+(?:\.\d+)?)\s*(?:s|秒)\s*[】\]]\s*(.+)$", re.I)
# 编号列表式（无 ### 镜头 标题、纯列表）：
#   1. 画面｜光影｜音效｜字幕  或  1、画面...
NUMLIST_RE = re.compile(r"^\s*(\d+)\s*[.、．)）]\s*(.+)$")
# 台词容器：台词行里抽 <d>[Chinese] ... </d>
D_RE = re.compile(r"<d>\s*\[Chinese\]\s*(.*?)\s*</d>", re.S)
# 台词行说话人：**宋焘（画外，清朗沉稳男声）**：
SPEAKER_RE = re.compile(r"\*\*(.+?)\*\*\s*[：:]?\s*(.*)")
PAREN_RE = re.compile(r"[（(](.+?)[）)]")

# 字段同义词 -> 标准字段名
FIELD_ALIAS = {
    "画面": "画面", "场景": "画面", "image": "画面", "scene": "画面",
    "运镜": "运镜", "镜头": "运镜", "cam": "运镜",
    "特效": "特效", "氛围": "特效", "fx": "特效",
    "台词": "台词", "对白": "台词", "line": "台词",
    "声音": "声音", "声场": "声音", "音效": "声音", "sound": "声音",
}
STD_FIELDS = ["画面", "运镜", "特效", "台词", "声音"]


@dataclass
class Speaker:
    name: str                 # 说话人（如 宋焘 / 阴差 / 旁白）
    style: str = ""           # 声线/语气（如 清朗沉稳男声）
    line: str = ""            # 台词纯文本（<d> 内容，逐字保留）
    offscreen: bool = False   # 是否画外独白（需闭嘴兜底）


@dataclass
class Shot:
    n: int
    title: str = ""
    para: str = ""
    duration: str = ""
    fields: Dict[str, str] = field(default_factory=dict)
    speakers: List[Speaker] = field(default_factory=list)
    raw_line: str = ""        # 台词字段原文（含 <d> 与括号说明）
    frames: int = 0           # L0 时长标注映射的合法帧档（17n+5），0=未标注/标题式稿

    @property
    def has_dialogue(self) -> bool:
        return bool(self.speakers)

    def get(self, name: str, default: str = "") -> str:
        return self.fields.get(name, default)


def _parse_title(line: str) -> Optional[tuple]:
    m = TITLE_RE.match(line.strip())
    if not m:
        return None
    n = int(m.group(1))
    # 拆 ｜ / | 后的段：4.46秒、引·阴差来召
    rest = line.strip().split("｜")[1:] or line.strip().split("|")[1:]
    duration, para = "", ""
    for seg in rest:
        seg = seg.strip()
        if not seg:
            continue
        if re.search(r"\d+(\.\d+)?\s*秒", seg) and not duration:
            duration = seg
        elif not para:
            para = seg
    return n, duration, para


# ============ 模块化中文稿：L0 纯程序解析分支（2026-12-16 v3）============
# L0 纪律：只做确定性格式活（拆镜/拆字段/剥离运镜/BGM兜底/字幕丢弃），
# 语义润色（运镜措辞、BGM→现场声措辞）属 L1，调 llama；绝不凭画面正文猜角色。
BGM_WORDS = ("背景音乐", "配乐", "仙乐", "轻音乐", "音乐", "BGM", "bgm", "乐声", "乐曲", "仙音")
SLOW_WORDS = ("慢镜头", "慢放", "慢动作", "slow motion", "slowly")


def _clean_bgm(sound_zh: str) -> Tuple[str, bool]:
    """L0 确定性兜底：音效栏含 BGM/配乐词 -> 清洗成现场声描述 +「无背景音乐」。

    真正的语义改写（把"悲伤配乐"翻成对应现场声措辞）属 L1；这里只保证
    "无背景音乐"这句硬锚在位，避免 BGM 混进 soundscape。
    返回 (清洗后文本, 是否命中BGM)。
    """
    s = (sound_zh or "").strip()
    hit = any(w.lower() in s.lower() for w in BGM_WORDS)
    if not hit:
        return s, False
    # 去掉整段纯音乐短语（逗号/顿号分隔），保留真实现场声片段
    parts = re.split(r"[，,、；;]", s)
    kept = [p.strip() for p in parts
            if p.strip() and not any(w.lower() in p.lower() for w in BGM_WORDS)]
    base = "、".join(kept) if kept else "现场环境声"
    return f"{base}，无背景音乐", True


def _strip_slow(cam_zh: str) -> str:
    """L0 兜底：镜头名/运镜里的慢动作词去掉（零慢动作铁律的源头兜底）。"""
    s = cam_zh or ""
    for w in SLOW_WORDS:
        s = re.sub(re.escape(w), "", s, flags=re.I)
    return re.sub(r"\s{2,}", " ", s).strip()


def _parse_pipe_line(line: str) -> Optional[Shot]:
    """解析一行管道符镜：`N【Xs】镜头名｜画面｜光影｜音效｜字幕`。

    字段映射：
      镜头名 -> 暂存入 fields['运镜']（L1 再剥离出真正运镜，如"远景推镜"->推镜）
      画面   -> fields['画面']
      光影   -> fields['特效']
      音效   -> _clean_bgm 兜底后 -> fields['声音']
      字幕   -> 按定稿丢弃（不进台词、不进画面）——L0 不保留
    时长【Xs】-> duration，并按帧数映射写 duration_frames（供 L0 落 manifest.frames）。
    """
    m = PIPE_RE.match(line)
    if not m:
        return None
    n = int(m.group(1))
    sec = m.group(2)
    tail = m.group(3).strip()
    cells = [c.strip() for c in re.split(r"[｜|]", tail)]
    # cells[0]=镜头名, [1]=画面, [2]=光影, [3]=音效, [4]=字幕(丢弃)
    cam_name = cells[0] if cells else ""
    picture = cells[1] if len(cells) > 1 else ""
    light = cells[2] if len(cells) > 2 else ""
    sound = cells[3] if len(cells) > 3 else ""
    sound_clean, had_bgm = _clean_bgm(sound)
    s = Shot(n=n, title=cam_name, duration=f"{sec}s")
    s.fields["运镜"] = _strip_slow(cam_name)   # L1 再润色剥离
    s.fields["画面"] = picture
    s.fields["特效"] = light
    s.fields["声音"] = sound_clean
    s.fields["_had_bgm"] = "1" if had_bgm else ""   # 标记给 L1/验收，不进英文正文
    # 帧数：单一真源映射（sec 已是纯秒数字符串，直接按就近取合法档）
    try:
        from .frame_map import sec_to_frames
        s.frames = sec_to_frames(sec)
    except Exception:
        s.frames = 0
    return s


def _parse_numlist(md_text: str) -> List[Shot]:
    """编号列表式解析：全文无 ### 镜头 标题时，按 `N. 画面｜光影｜音效｜字幕` 拆镜。

    兼容字段写法：若某行是 `1. 画面：xxx` 这类带字段名，则交由通用字段行逻辑处理。
    """
    shots: List[Shot] = []
    for line in md_text.splitlines():
        m = NUMLIST_RE.match(line)
        if not m:
            continue
        n = int(m.group(1))
        tail = m.group(2).strip()
        # 带字段名（画面：/镜头：）的行不当纯管道镜，跳过让通用逻辑处理
        if re.match(r"^(画面|场景|运镜|镜头|特效|氛围|声音|音效|台词|对白)\s*[：:]", tail):
            continue
        cells = [c.strip() for c in re.split(r"[｜|]", tail)]
        if len(cells) < 2:
            continue
        cam_name = cells[0]
        picture = cells[1] if len(cells) > 1 else ""
        light = cells[2] if len(cells) > 2 else ""
        sound = cells[3] if len(cells) > 3 else ""
        sound_clean, had_bgm = _clean_bgm(sound)
        s = Shot(n=n, title=cam_name)
        s.fields["运镜"] = _strip_slow(cam_name)
        s.fields["画面"] = picture
        s.fields["特效"] = light
        s.fields["声音"] = sound_clean
        s.fields["_had_bgm"] = "1" if had_bgm else ""
        shots.append(s)
    return shots


def detect_format(md_text: str) -> str:
    """探测中文稿格式：'pipe'（管道符）/ 'title'（### 镜头）/ 'numlist'（编号列表）。"""
    for line in md_text.splitlines():
        if PIPE_RE.match(line):
            return "pipe"
    if re.search(r"^#{2,5}\s*(?:镜头|第)\s*\d+\s*镜?", md_text, re.M):
        return "title"
    if re.search(r"^\s*\d+\s*[.、．)）]\s*.+[｜|]", md_text, re.M):
        return "numlist"
    return "title"


def _parse_speakers(line: str) -> List[Speaker]:
    """从台词字段解析说话人/声线/台词/画外标记。"""
    out: List[Speaker] = []
    # 一行可能多个 <d>，先按 <d> 切；这里团队写法通常一行一个说话人
    ds = D_RE.findall(line)
    if not ds:
        return out
    # 取第一个 **…** 作为说话人描述
    m = SPEAKER_RE.search(line)
    head = ""
    if m:
        head = m.group(1).strip()
    name, style, offscreen = head, "", False
    if head:
        # 去掉声线括号，如 宋焘（画外，清朗沉稳男声）
        pm = PAREN_RE.search(head)
        if pm:
            inner = pm.group(1)
            name = head[:pm.start()].strip()
            style = inner
            if "画外" in inner or "voiceover" in inner.lower():
                offscreen = True
        if "画外" in line or "voiceover" in line.lower() or "off-screen" in line.lower():
            offscreen = True
    for d in ds:
        out.append(Speaker(name=name or "旁白", style=style,
                           line=d.strip(), offscreen=offscreen))
    return out


def parse(md_text: str) -> List[Shot]:
    """自动分流：管道符/编号列表走 L0 模块化分支，其余走团队标题式分支。"""
    fmt = detect_format(md_text)
    if fmt == "pipe":
        out: Dict[int, Shot] = {}
        for line in md_text.splitlines():
            s = _parse_pipe_line(line)
            if s is not None:
                out[s.n] = s
        return [out[k] for k in sorted(out)]
    if fmt == "numlist":
        nl = _parse_numlist(md_text)
        if nl:
            dedup: Dict[int, Shot] = {}
            for s in nl:
                dedup[s.n] = s
            return [dedup[k] for k in sorted(dedup)]

    # ---- 团队标题式（原逻辑）----
    shots: List[Shot] = []
    cur: Optional[Shot] = None
    for line in md_text.splitlines():
        t = _parse_title(line)
        if t is not None:
            n, duration, para = t
            cur = Shot(n=n, title=line.strip().strip("#").strip(),
                       duration=duration, para=para)
            shots.append(cur)
            continue
        if cur is None:
            continue
        # 字段行：- 画面：xxx
        fm = re.match(r"^\s*[-*]?\s*([^：:]{1,8})\s*[：:]\s*(.*)$", line)
        if not fm:
            continue
        key_raw, val = fm.group(1).strip(), fm.group(2).strip()
        key = FIELD_ALIAS.get(key_raw)
        if not key:
            continue
        # 一个字段可能被续行，简单处理：追加到上一次 key
        cur.fields[key] = (cur.fields.get(key, "") + " " + val).strip()
    # 解析台词
    for s in shots:
        s.raw_line = s.fields.get("台词", "")
        s.speakers = _parse_speakers(s.raw_line)
    # 去重镜号（保留最后一个），按镜号排序
    dedup: Dict[int, Shot] = {}
    for s in shots:
        dedup[s.n] = s
    return [dedup[k] for k in sorted(dedup)]


def parse_file(path: str) -> List[Shot]:
    with open(path, encoding="utf-8") as f:
        return parse(f.read())


if __name__ == "__main__":
    import sys
    import os
    path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        os.path.dirname(__file__), "..", "..", "..", "publicspace",
        "prompt", "prompts", "kaochenghuang_v1_cn.md")
    shots = parse_file(path)
    print(f"解析镜头数: {len(shots)}")
    for s in shots[:3]:
        print(f"\n--- 镜{s.n} {s.duration} {s.para} ---")
        for k in STD_FIELDS:
            print(f"  {k}: {s.get(k)[:60]}")
        print(f"  说话人: {[(sp.name, sp.line[:12], sp.offscreen) for sp in s.speakers]}")
    print(f"\n有台词镜数: {sum(1 for s in shots if s.has_dialogue)}/{len(shots)}")
