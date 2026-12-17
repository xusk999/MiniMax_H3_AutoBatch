# -*- coding: utf-8 -*-
"""
assembler —— 英文七段式组装器（A 段第 5 步，质量保证核心）

职责：把「翻译后的开放字段 + 解析出的台词/说话人 + 规则表」拼成 MiniMax H3 七段式。

【分工铁律】（两次踩坑换来的）：
- LLM 只翻了 scene/cam/fx；台词、角色 defs、声线、声场、运镜封闭集、所有规则
  —— 全部由本模块用代码注入，不依赖 LLM 自觉。
- 台词 <d>[Chinese]…</d> 逐字原样，绝不翻译（翻译了 H3 配不出中文音）。
- 画外独白自动加闭嘴兜底；模糊口型词自动清理；正文零否定词。

【七段式结构】
Global Negative Prompt / subject_definitions / summary / retention_analysis /
detailed_description / overall_soundscape / non_diegetic_music

【规则注入点】
- GNP: 基础负面词 + 字幕负面词 + (卡通加固镜的卡通负面词前置)
- subject_definitions/retention_analysis: 按 manifest 的 ref 顺序生成
- detailed_description: [Shot N] 满框句 + scene + fx + act + 台词从句 + cam + style
                        + (写实锚) + (字幕肯定锚) + 满框锚
- soundscape: 逐镜现场声 + 说话声，写满，不留白给 BGM
- non_diegetic_music: N/A（基础层锁死）
"""
from __future__ import annotations
import re
from typing import Dict, List, Callable

from .zh_parser import Shot, Speaker
from .translator import Translated
from . import rules


def clean_mouth_words(text: str) -> str:
    """清掉模糊口型词（稳妥起见——正常翻译器不该产出，这是兜底）。"""
    for w in rules.MOUTH_BAD:
        text = re_sub_i(w, "", text)
    return re.sub(r"\s{2,}", " ", text).strip()


def clean_slow_words(text: str) -> str:
    """兜底清掉慢动作词（代码层保证 selfcheck 零慢动作，不依赖模型自觉）。"""
    text = re.sub(r"\bin slow motion\b", "with controlled motion", text, flags=re.I)
    text = re.sub(r"\bslow-motion\b", "controlled motion", text, flags=re.I)
    text = re.sub(r"\bslowly\b", "steadily", text, flags=re.I)
    return re.sub(r"\s{2,}", " ", text).strip()


def clean_negative_words(text: str) -> str:
    """把正文里的否定结构改写成肯定表述（代码层保证正文零否定词）。

    台词容器 <d>…</d> 与引号内画面文字属文本层，按铁律逐字保留、不参与清洗，
    因此先暂存再回填。规则表见 rules.NEGATIVE_REWRITES。
    """
    hold = []

    def _stash(m):
        hold.append(m.group(0))
        return f" \ue000{len(hold) - 1}\ue001 "

    s = re.sub(r"<d>.*?</d>|'[^']*'|\u201c[^\u201d]*\u201d", _stash, text, flags=re.S)
    for pat, repl in rules.NEGATIVE_REWRITES:
        s = re.sub(pat, repl, s, flags=re.I)
    s = re.sub(r"\s{2,}", " ", s).strip()
    for i, v in enumerate(hold):
        s = s.replace(f"\ue000{i}\ue001", v)
    return s


def re_sub_i(pattern: str, repl: str, text: str) -> str:
    return re.sub(re.escape(pattern), repl, text, flags=re.I)


def strip_summary_rule_phrases(summary: str, phrases) -> str:
    """治本①（config 开关）：summary 不得带规则注入短语。

    这类短语（with a clean, steady frame 等）源自 rules.py 兜底替换/translator 写法，
    不是剧情内容；出现在 detailed 无妨，漏进 summary 就是污染（镜67/70）。
    这里在取句末尾按表剥离，属取句层治本；断源在规则层，selfcheck/S1 是回归防线。
    """
    s = summary
    for p in (phrases or []):
        if not p:
            continue
        # 去掉 ", with ..." / " with ..." / 句首 "With ..." 及其后多余标点
        s = re.sub(r",?\s*" + re.escape(p) + r"\s*\.?", "", s, flags=re.I)
    s = re.sub(r"\s{2,}", " ", s).strip().rstrip(" ,;.")
    return (s + ".") if s else summary


def morph_lead_sentence(scene_en: str, cn_picture: str, who: dict,
                        markers, role_names) -> str:
    """治本②（config 开关）：形变镜把含终态角色的英文分句提到 summary 首句。

    规范稿画面含「变成/化为X」，X 是登记角色；translator 把该信息写在 scene 第二句
    之后，assembler.旧取句 scene.split('.')[0] 恰好截掉，导致关键信息降级（镜6）。
    这里改成：若命中形变+终态角色，优先取 scene 中含该角色英文名的整句作为 summary。
    """
    mi = next((m for m in (markers or []) if m and m in (cn_picture or "")), "")
    if not mi:
        return ""
    tail = cn_picture.split(mi, 1)[1][:24]
    term = next((r for r in (role_names or []) if r and r in tail), "")
    if not term:
        return ""
    en_names = [v for k, v in (who or {}).items() if k == term and v]
    if not en_names:
        return ""
    sents = re.split(r"(?<=[.!?])\s+", scene_en or "")
    for s in sents:
        if any(e.lower() in s.lower() for e in en_names):
            return s.strip()
    return ""


def build_talk_clause(speakers: List[Speaker], voice_map: Dict[str, str],
                      who_map: Dict[str, str]) -> str:
    """构造台词从句：说话人 + 声线 + <d> 容器；画外独白加闭嘴兜底。"""
    if not speakers:
        return ""
    clauses = []
    for sp in speakers:
        voice = voice_map.get(sp.name, "natural")
        who = who_map.get(sp.name, sp.name)
        # 台词逐字原样（含 <d> 容器无需重建，这里用纯文本重包标准容器）
        line = sp.line.strip()
        d = f"<d>[Chinese] {line}</d>"
        if sp.offscreen:
            clauses.append(
                f"a {voice} voice speaks in an off-screen voiceover saying {d} "
                f"while the visible person's lips remain completely closed")
        else:
            clauses.append(f"a {voice} voice of {who} speaks saying {d}")
    return " " + " ".join(clauses)


def build_gnp(profile: Dict, cartoon_boost: bool, subtitle: bool) -> str:
    gnp = rules.GNP_BASE
    if subtitle:
        gnp = gnp.replace("subtitle", "subtitle" + rules.GNP_SUBTITLE_EXTRA)
    if cartoon_boost:
        gnp = rules.GNP_CARTOON_PREFIX + gnp
    return gnp


def build_soundscape(shot: Shot, speakers: List[Speaker],
                     voice_map: Dict[str, str], para_sound_map: Dict[str, str],
                     sound_en: str = "") -> str:
    """声场写满：现场声（优先用 LLM 翻译的 sound_en）+ 说话声。禁 BGM 是基础层。"""
    sounds = []
    # 优先用 LLM 翻译的英文现场声；没有则退回中文词典替换
    if sound_en:
        sounds.append(sound_en)
    else:
        s_zh = shot.get("声音", "")
        s_zh = s_zh.replace("无背景音乐", "").replace("清晰的人物说话声", "").strip("、。， ")
        if s_zh:
            sounds.append(_to_english_sound(s_zh))
    # 段落默认现场声兜底
    para = shot.para
    if para in para_sound_map:
        sounds.append(para_sound_map[para])
    # 说话声
    for sp in speakers:
        voice = voice_map.get(sp.name, "natural")
        if sp.offscreen:
            sounds.append(f"a {voice} voice speaking in an off-screen voiceover")
        else:
            sounds.append(f"a {voice} voice speaking")
    # 去重保序
    seen, uniq = set(), []
    for x in sounds:
        if x and x not in seen:
            seen.add(x)
            uniq.append(x)
    return ", ".join(uniq) + "." if uniq else "natural ambient sound of the scene."


def _to_english_sound(s_zh: str) -> str:
    """现场声中文->英文：优先查词典；未收录的原样留给 LLM 阶段无法覆盖时的兜底。
    实际项目应在 config 的 sound_dict 提供映射；这里给常见词样例。"""
    common = {
        "轻风": "a faint breeze", "油灯微响": "the soft tick of an oil lamp",
        "马蹄声": "distant horse hoofbeats", "布鞋": "cloth footsteps",
        "烛火": "candle flicker", "虫鸣": "insects", "念珠": "prayer beads clicking",
        "呼吸": "calm breathing", "脚步": "footsteps", "风": "wind",
        "雾": "drifting mist", "香火": "incense crackle", "衣料": "fabric rustle",
    }
    out = s_zh
    for zh, en in common.items():
        out = out.replace(zh, en)
    # 若还残留中文，标注待补（不阻塞，selfcheck 会报警）
    return out


def assemble_shot(shot: Shot, tr: Translated, profile: Dict,
                  cfg: dict, log=None) -> str:
    """组装单镜七段式文本。cfg 提供 def/voice/who/cam/style/para_sound 映射 + ref。"""
    log = log or (lambda m: print(m, flush=True))
    n = shot.n

    # ---- 风格层规则 ----
    pr = profile["rules"]
    # 卡通加固 = 基础层（老哥 2026-12-15）：每镜都挂 GNP 卡通负面词 + 正文写实锚，
    # 不再靠 cartoon_boost_shots 镜号列表或风格模板开关，防止滑向卡通动画风。
    cartoon_boost = bool(rules.BASE_RULES.get("cartoon_boost", True))
    subtitle = bool(pr.get("subtitle_suppress")) and rules.BASE_RULES["subtitle_suppress"]

    # ---- ① GNP ----
    gnp = build_gnp(profile, cartoon_boost, subtitle)

    # ---- ② subject_definitions / ⑤ retention ----
    # shot_refs 键来自 JSON，必为字符串；这里兼容 int/str 两种键，
    # 否则换项目时整数镜号取不到 ref，全片 defs 会静默变成 None（零 ref 崩脸）。
    _sr = cfg.get("shot_refs", {}) or {}
    refs = _sr.get(n, _sr.get(str(n), []))  # 代号列表，如 ['S','M']
    def_map = cfg.get("defs", rules.DEFAULT_DEF)
    ret_map = cfg.get("retentions", {})
    if refs:
        defs = " ".join(def_map[r](i + 1) for i, r in enumerate(refs))
        retention = " ".join(ret_map[r](i + 1) for i, r in enumerate(refs)) if ret_map else "None"
    else:
        defs, retention = "None", "None"

    # ---- ③ summary（简短中文画面意译的英文，取 scene 第一句）----
    # 取句层治本（config.semantic_check 开关，默认关，不影响其它项目）：
    #   fix_morph_lead：形变镜把含终态角色的句子提到首句（镜6 素素降级）
    #   fix_summary_phrase：summary 剥离规则注入短语（镜67/70 污染）
    sc = cfg.get("semantic_check") or {}
    lead = ""
    if sc.get("fix_morph_lead", False):
        lead = morph_lead_sentence(
            tr.scene, shot.get("画面", ""), cfg.get("who", {}),
            sc.get("morph_markers"), [r.get("name") for r in cfg.get("role_defs", []) or []])
    if lead:
        summary = clean_negative_words(lead.strip()) + "."
    else:
        summary = (clean_negative_words(tr.scene.split(".")[0].strip()) + "."
                   if tr.scene else "A cinematic live-action shot.")
    if sc.get("fix_summary_phrase", False):
        summary = strip_summary_rule_phrases(
            summary, sc.get("rule_phrases"))

    # ---- ④ detailed_description ----
    # 零慢动作为可选层（config.zero_slow_motion，默认开）：关掉就保留 slowly 等原词
    def _slow(t):
        return clean_slow_words(t) if cfg.get("zero_slow_motion", True) else t
    # 否定结构改写：LLM 常把「不跟随旋转」「无停顿」直译成 without …，代码层兜底
    def _pos(t):
        return clean_negative_words(_slow(t))
    cam_en = _pos(tr.cam or rules.DEFAULT_CAM.get("固定", "The camera holds a steady frame"))
    fx_en = _pos(tr.fx.strip())
    act_en = tr.scene.strip()
    # 清理口型词/慢动作词/否定词（兜底，保证 selfcheck 全绿；慢动作随可选层开关）
    act_en = clean_mouth_words(_pos(act_en))
    talk = build_talk_clause(shot.speakers, cfg.get("voice", rules.DEFAULT_VOICE),
                             cfg.get("who", rules.DEFAULT_WHO))
    style_tone = profile["tone_words"]
    # v3 方案A（老哥拍板）：正文首句注入弱语义长度句 "A single continuous shot from
    # start to finish."——给模型"一镜到底"的语义感；帧数/秒数不进正文（数字对 CLIP
    # 无意义且与 length 参数重复），改放镜块注释行供人核对（见下方 lines）。
    parts = [f"[Shot {n}] Horizontal full-frame shot, 16:9.",
             "A single continuous shot from start to finish."]
    if act_en:
        parts.append(act_en.rstrip(" .") + ".")
    if fx_en:
        parts.append(fx_en.rstrip(" .") + ".")
    parts.append(talk.strip() + "." if talk.strip() else "The scene carries natural live-action motion.")
    parts.append(cam_en.rstrip(" .") + ".")
    parts.append(f"Chinese cinematic live-action style, {style_tone}.")
    if cartoon_boost:
        parts.append(rules.REAL_ANCHOR + ".")
    if subtitle:
        parts.append(rules.SPEECH_ONLY_ANCHOR + ".")
    if rules.BASE_RULES["full_frame_anchor"]:
        parts.append(rules.FULL_FRAME_ANCHOR)
    detailed = clean_negative_words(" ".join(parts))

    # ---- ⑥ soundscape / ⑦ non_diegetic_music ----
    soundscape = build_soundscape(shot, shot.speakers,
                                  cfg.get("voice", rules.DEFAULT_VOICE),
                                  cfg.get("para_sound", {}),
                                  sound_en=clean_negative_words(tr.sound))
    ndm = "N/A"

    lines = [
        f"## 镜头 {n}",
        "```text",
        "Global Negative Prompt: " + gnp,
        "subject_definitions: " + defs,
        "summary: " + summary,
        "retention_analysis: " + retention,
        "detailed_description: " + detailed,
        "overall_soundscape: " + soundscape,
        "non_diegetic_music: " + ndm,
        "```",
    ]
    # v3 方案A：帧数/秒数注释行（供人核对，不进模型语义输入）。
    # 单一真源：优先 shot.frames（L0 从时长标注映射），其次 cfg.frames 映射，最后默认 107。
    frames = getattr(shot, "frames", 0) or 0
    if not frames:
        fmap = cfg.get("frames", {}) or {}
        frames = fmap.get(n, fmap.get(str(n), fmap.get("_default", 107)))
    if cfg.get("length_note", True) and frames:   # 默认开；旧项目可设 length_note=false 关注释
        try:
            from .frame_map import comment_line
            lines.append(comment_line(n, int(frames)))
        except Exception:
            pass
    return "\n".join(lines)


def assemble_all(shots: list, translated: dict, profile_name: str,
                 cfg: dict, log=None) -> str:
    profile = rules.get_profile(profile_name)
    blocks = []
    header = [
        f"# {cfg.get('project_name','未命名项目')} 英文提示词（MiniMax H3 七段式 · 自动组装）",
        "",
        f"> 风格模板：{profile_name}。{profile['desc']}。",
        "> 台词写法：`<d>[Chinese] 逐字原文</d>`；画外独白 off-screen voiceover + lips remain completely closed。",
        "> 禁音乐：`non_diegetic_music: N/A` 全片写死；soundscape 逐镜写满现场声。",
        "> 所有规则由代码注入，LLM 仅翻译画面开放描述。",
    ]
    for s in shots:
        tr = translated.get(s.n)
        if tr is None or not tr.ok:
            # 翻译失败的镜：保留占位，selfcheck 会报警；人工抽查阶段处理
            tr = Translated(scene="[TRANSLATION FAILED - EDIT MANUALLY]", cam="", fx="")
        blocks.append(assemble_shot(s, tr, profile, cfg, log))
    return "\n\n".join(header + blocks) + "\n"


if __name__ == "__main__":
    from .zh_parser import parse_file
    from .translator import Translated
    import os
    p = os.path.join(os.path.dirname(__file__), "..", "..", "..", "publicspace",
                     "prompt", "prompts", "kaochenghuang_v1_cn.md")
    shots = parse_file(p)[:2]
    tr = {s.n: Translated(scene="Song Tao lies supine in coarse bedding, face sallow",
                          cam="A controlled push-in closes toward the face",
                          fx="Pale grey mist seeps from the frame edges") for s in shots}
    cfg = {"project_name": "测试", "shot_refs": {}, "para_sound": {},
           "cartoon_boost_shots": []}
    print(assemble_all(shots, tr, "叙事现实类", cfg))
