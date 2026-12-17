# -*- coding: utf-8 -*-
"""
rules —— 规则表 + 风格模板（A 段第 3 步，规则注入的单一真相源）

设计原则（老哥硬约束 + 两次踩坑教训）：
1. 规则分两层：基础层（全风格锁死不可关）+ 风格层（四模板切换）。
2. 台词容器 / 闭嘴兜底 / 零否定词 / 满框锚 / 禁音乐 / 字幕压制 / ref≤2 / 口型词清理
   —— 全部由代码注入，绝不交给 LLM 自觉（Subject 错配、口型回退两次栽在这）。
3. LLM 只翻开放描述；封闭集（角色 defs / 声线 / 运镜 / 风格色调 / 声场）查表。

【待补】角色 defs/声线/运镜词表/风格色调的通用化——本文件先给考城隍版词表作样例，
换项目时在 config 里提供映射表覆盖（见 PROJECT_WORDS 注入机制）。
"""
from __future__ import annotations
from typing import Dict, List

# ============ 基础层规则（全风格强制，不可关）============
BASE_RULES = {
    "dialogue_container": True,     # 台词进 <d>[Chinese]…，逐字不翻译
    "lips_closed_offscreen": True,  # 画外独白闭嘴兜底
    "zero_negative": True,          # 正文零否定词
    "full_frame_anchor": True,      # 满框锚 reaching every border
    "no_bgm": True,                 # non_diegetic_music: N/A + soundscape 写满现场声
    "subtitle_suppress": True,      # GNP 字幕负面词 + 正文肯定锚
    "ref_le_3": True,               # 单镜 ref ≤ 3（v3：三人同镜允许，4人拦；旧 ref_le_2 保留兼容读取）
    "ref_le_2": True,               # 向后兼容占位（旧配置读取不报错；实际阈值以 ref_le_3 为准）
    "mouth_word_clean": True,       # 清掉模糊口型词
    "cartoon_boost": True,         # 卡通加固（GNP 卡通负面词 + 正文写实锚），基础层全镜强制
    # 零慢动作已改可选层：config.zero_slow_motion（默认开），不写在 BASE_RULES
}

# ============ 通用 GNP（负面词，可写进 Global Negative Prompt）============
GNP_BASE = ("background music, musical instruments, singing, "
            "distorted face, identity drift, deformed hands, extra fingers, "
            "blurry, low quality, plain white background, plain grey background, "
            "empty background, white borders, black borders, letterbox, "
            "shaky camera, watermark, subtitle")
GNP_CARTOON_PREFIX = ("anime, cartoon animation, cel shading, flat color blocks, "
                      "black outlines, simplified figures, childish drawing, ")
GNP_SUBTITLE_EXTRA = ", subtitles, on-screen text, captions, written text, lettering"

# ============ 肯定锚（正文注入，零否定词）============
FULL_FRAME_ANCHOR = ("The frame is filled entirely with the scene from edge to edge, "
                     "the image reaching every border of the 16:9 frame.")
REAL_ANCHOR = ("Rendered as real photographic live-action footage with natural human "
               "proportions, genuine woven fabric texture, fine skin texture and "
               "detailed facial features, and natural cinematic light and shadow")
SPEECH_ONLY_ANCHOR = ("All dialogue is carried by natural spoken sound within the scene "
                      "while the visible image shows the physical world and the actors "
                      "as a clean live-action frame")
LIPS_CLOSED = "lips remain completely closed"

# 模糊口型词清理清单（正文出现这些=违规，替换为肯定锚）
MOUTH_BAD = ["mouth open", "lips moving", "voiceless", "soundlessly",
             "lips parted", "mouth agape", "mouth slightly open", "lip mov"]
NEGATIVE_BODY_WORDS = [" no ", " not ", " never ", " avoid ", " without ",
                       " ignore ", " prevent ", " strictly ", " must "]

# 否定结构 → 肯定表述（代码层兜底，不依赖模型自觉）
# 命中来源：Qwen3.5 把「固定机位不跟随旋转」「连贯无停顿」直译成 without …。
# H3 对否定指令理解差，容易反向画出被否定的东西，因此必须改写成正向画面描述。
# 顺序敏感：具体短语在前，通用兜底在最后。
NEGATIVE_REWRITES = [
    (r"\bseamlessly without (?:any |a |an )?(?:pause|pauses|interruption|interruptions|break|breaks|stop|stops|hesitation)\b",
     "seamlessly"),
    (r"\bwithout (?:any |a |an )?(?:pause|pauses|interruption|interruptions|break|breaks|stop|stops|hesitation)\b",
     "in one continuous flow"),
    (r"\bwithout (?:following|tracking|mirroring) (?:the |a |any )?(?:rotation|spin|movement|subject|dancer|action)\b",
     "with a fixed viewing angle"),
    (r"\bwithout (?:any )?camera movement(?: or handheld shake)?\b",
     "with a locked-off steady frame"),
    (r"\bwithout (?:any )?(?:handheld shake|camera shake|shakiness|shaking|shake)\b",
     "with a locked-off steady frame"),
    (r"\bwithout (?:any )?(?:following|tracking|panning|zooming|shifting|moving)[^,.;]*",
     "holding a steady frame"),
    (r"\bwithout [^,.;]*", "with a clean, steady frame"),  # 通用兜底：丢弃被否定对象
]

# ============ 风格模板（风格层）============
STYLE_PROFILES: Dict[str, Dict] = {
    "叙事现实类": {
        "desc": "写实叙事，古风/现代均可，考城隍、小官人这类",
        "rules": {
            "cartoon_boost": True,     # 基础层已强制，风格层保留标志位兼容
            "subtitle_suppress": True,
            "particle_fx": False,
            "rhythm_fx": False,
            "action_fx": False,
        },
        "cam_style": "steady",         # 运镜词表倾向
        "tone_words": "natural cinematic light and shadow, realistic texture",
    },
    "跳舞类": {
        "desc": "舞蹈/音乐表演，节奏与动作连贯优先",
        "rules": {
            "cartoon_boost": True,     # 基础层已强制（防止滑向卡通）
            "subtitle_suppress": True,
            "particle_fx": False,
            "rhythm_fx": True,         # 节奏强化
            "action_fx": False,
        },
        "cam_style": "dynamic_steady",
        "tone_words": "rhythmic movement flow, natural stage lighting, realistic texture",
    },
    "MV类": {
        "desc": "音乐片/意境短片，光效粒子氛围优先",
        "rules": {
            "cartoon_boost": True,     # 基础层已强制（风格化≠卡通）
            "subtitle_suppress": True,
            "particle_fx": True,       # 粒子/光效强化
            "rhythm_fx": False,
            "action_fx": False,
        },
        "cam_style": "flowing",
        "tone_words": "soft luminous particles, stylized but photographic light, realistic texture",
    },
    "打斗类": {
        "desc": "武打/动作，命中感与动作清晰度优先",
        "rules": {
            "cartoon_boost": True,
            "subtitle_suppress": True,
            "particle_fx": False,
            "rhythm_fx": False,
            "action_fx": True,         # 动作/命中感强化
        },
        "cam_style": "action",
        "tone_words": "crisp motion, clear impact, natural cinematic light, realistic texture",
    },
}


def get_profile(name: str) -> Dict:
    return STYLE_PROFILES.get(name, STYLE_PROFILES["叙事现实类"])


# ============ 通用词表（可被项目 config 的 PROJECT_WORDS 覆盖）============
# 结构：角色代号 -> def 模板 / retention 模板；说话人名 -> 声线 / 英文指代
DEFAULT_DEF = {
    # 由 config 提供，如 {'S': "<Subject {n}> is Song Tao, ..."}
}
DEFAULT_VOICE = {
    "旁白": "calm narrating male",
}
DEFAULT_WHO = {
    "旁白": "an off-screen narrator",
}
DEFAULT_CAM = {
    "固定": "The camera holds a steady frame",
    "推近": "A controlled push-in closes toward the subject",
    "推": "A controlled push-in closes toward the subject",
    "拉远": "A steady pull-back widens the frame",
    "横移": "A steady lateral tracking shot",
    "跟拍": "The camera follows steadily behind the figures",
    "上摇": "A steady tilt upward follows the subject",
    "下摇": "A steady tilt downward follows the subject",
    "环绕": "A controlled half-orbit moves around the subject",
    "特写": "A steady close-up holds on the subject",
    "低角度": "A low-angle shot looks up at the subject",
    "俯拍": "A high aerial push glides over the scene",
}
# 中文运镜关键词 -> 代号（最大匹配）
CAM_KEYWORDS = ["低角度", "俯拍", "环绕", "上摇", "下摇", "横移", "跟拍",
                "推近", "拉远", "特写", "固定", "推", "拉"]


def match_cam(cam_zh: str, words: Dict[str, str] = None) -> str:
    """中文运镜描述 -> 英文运镜句（取命中的关键词，默认 steady）。"""
    table = words or DEFAULT_CAM
    for kw in CAM_KEYWORDS:
        if kw in cam_zh:
            return table.get(kw, table.get("固定", "The camera holds a steady frame"))
    return table.get("固定", "The camera holds a steady frame")


if __name__ == "__main__":
    print("基础层规则:", list(BASE_RULES))
    print("风格模板:", list(STYLE_PROFILES))
    print("运镜匹配:", match_cam("固定机位，受控推近至面部特写"))
