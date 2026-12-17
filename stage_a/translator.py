# -*- coding: utf-8 -*-
"""
translator —— 逐镜 LLM 翻译器（A 段第 4 步）

职责：把中文的开放描述（画面/运镜/特效）翻成英文，台词绝不翻译。

【关键设计】
1. LLM 只翻开放文本；台词原样保留中文（<d> 里的字一个不动），封闭集查表。
2. 逐镜独立请求 —— 上下文天然只装一镜，从源头防溢出卡死。
3. 失败重试 N 次（降 temperature）；仍失败标红跳过，不阻塞其他镜。
4. 检测输出截断/超时 -> 触发 model_launcher 升上下文档重启。
5. 强约束 JSON 输出，解析失败算一次失败。

【system prompt 固化】零否定词、肯定句、不翻译台词、不自己加口型词——
这些规则写进 system prompt 让 LLM 遵守，但最终仍由 assembler+selfcheck 代码兜底。
"""
from __future__ import annotations
import json
import re
from dataclasses import dataclass
from typing import Optional, Callable

from .zh_parser import Shot
from . import rules
from .placeholder import PlaceholderMap

# v1.1 起代号保护为默认流程：翻译前把画面诗句/台词容器换成 ⟦Sxx⟧/⟦Txx⟧，
# 译文生成后由 PlaceholderMap.restore 逐字还原；config 可显式关闭（默认开）。
PROTECT_DEFAULT = True


SYSTEM_PROMPT = """You are a professional translator for MiniMax H3 video prompts.
Translate the given Chinese shot description fields into natural, vivid English.

HARD RULES (must obey):
1. Output ONLY a JSON object with keys: scene, cam, fx, sound. No markdown, no explanation.
2. Use POSITIVE descriptive sentences only. Never use negative words: no, not, never, avoid, without, ignore, prevent, strictly, must. If you want to say "no smoke", describe the clear air positively.
3. Do NOT translate or touch any dialogue text. Dialogue is handled separately by code.
4. Do NOT add any lip/mouth movement descriptions (like "mouth open", "lips moving", "voiceless", "soundlessly").
5. Do NOT add "in slow motion". Keep motion controlled and natural.
6. Keep proper nouns and character names consistent; use the English names given in the glossary if provided.
7. Keep it concrete: real textures, natural light, physical space. Avoid vague artistic filler.
8. Tokens like ⟦S01⟧ and ⟦T01⟧ are PROTECTED placeholders for on-screen text and dialogue. Copy them EXACTLY letter-for-letter into your output; never translate, transliterate, reformat, or drop them. They are not English words.
9. Text shown inside the picture (calligraphy, poems, inscriptions, banners, subtitles) is SACRED: any Chinese text you still see must be copied verbatim, never translated.
10. Positive-only wording also applies to narrator descriptions: use "still air" instead of "without wind", "a faint glow" instead of "no light", "a controlled move" instead of "slowly".
11. NEVER write "without". Common Chinese phrasings and their required English: "固定机位不跟随旋转" -> "A fixed camera holds a steady angle"; "连贯无停顿" -> "one continuous unbroken flow"; "无手持晃动" -> "a locked-off steady frame". Describe what IS on screen, never what is absent.

Example input:
  scene: 宋焘仰卧在粗布被褥里，青布儒衫松敞，面色蜡黄
  cam: 固定机位，受控推近至面部特写
  fx: 淡灰雾气自画面四边渗入
Example output:
  {"scene":"Song Tao lies supine in coarse bedding, his blue scholar robe loose, face sallow and temples damp with sweat","cam":"A controlled push-in closes toward a facial close-up","fx":"Pale grey mist seeps in from the four edges of the frame"}"""


@dataclass
class Translated:
    scene: str = ""
    cam: str = ""
    fx: str = ""
    sound: str = ""
    ok: bool = True
    error: str = ""


def _build_user(shot: Shot, glossary: str = "", pmap: PlaceholderMap = None,
                protect: bool = PROTECT_DEFAULT):
    """构建发给 LLM 的 user 消息。

    默认开启代号保护：不可译中文（引号诗句/台词容器）先换成代号，模型看不到中文
    就不会翻译它，也不会因诗句里的否定语义污染正文。返回 (user_text, pmap)。
    """
    pmap = pmap if pmap is not None else PlaceholderMap()
    def _p(t):
        return pmap.protect(t) if protect else t
    parts = []
    if glossary:
        parts.append("Glossary (use these English names):\n" + glossary)
    parts.append(f"Translate these fields for shot {shot.n}:")
    parts.append("scene: " + _p(shot.get("画面", "")))
    parts.append("cam: " + _p(shot.get("运镜", "")))
    parts.append("fx: " + _p(shot.get("特效", "")))
    # 声音字段也交给 LLM 翻成英文现场声（去掉台词说话声与"无背景音乐"）
    s = shot.get("声音", "").replace("无背景音乐", "").replace("清晰的人物说话声", "").strip("、。， ")
    parts.append("sound: " + _p(s))
    return "\n".join(parts), pmap


def _parse_json(text: str) -> Optional[dict]:
    """从 LLM 输出里抠 JSON（容错：去掉 ```json 包裹、取第一个 {...}）。"""
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*", "", t)
    t = re.sub(r"\s*```$", "", t)
    m = re.search(r"\{.*\}", t, re.S)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


def _looks_truncated(text: str) -> bool:
    """粗判是否截断（无闭合括号 / 输出以逗号结尾）。"""
    t = text.strip()
    return (t.count("{") > t.count("}")) or t.endswith(",")


def translate_shot(shot: Shot, chat_fn: Callable[[str, str, float, int], str],
                   glossary: str = "", retry: int = 2,
                   on_ctx_overflow: Callable[[], None] = None,
                   log=None, protect: bool = PROTECT_DEFAULT) -> Translated:
    """
    翻译单镜。
    chat_fn(system, user, temperature, max_tokens) -> str 由 model_launcher.chat 提供。
    on_ctx_overflow() 在检测到溢出/截断时回调（升档重启），无则忽略。
    """
    log = log or (lambda m: print(m, flush=True))
    user, pmap = _build_user(shot, glossary, protect=protect)
    last_err = ""
    for attempt in range(retry + 1):
        temp = max(0.1, 0.3 - attempt * 0.1)
        try:
            out = chat_fn(SYSTEM_PROMPT, user, temp, 1024)
        except Exception as e:
            last_err = f"LLM调用异常: {e}"
            log(f"[镜{shot.n}] 尝试{attempt+1} 失败: {last_err}")
            continue
        if _looks_truncated(out):
            last_err = "输出疑似截断"
            log(f"[镜{shot.n}] 尝试{attempt+1} 截断，触发上下文升档")
            if on_ctx_overflow:
                on_ctx_overflow()
            continue
        obj = _parse_json(out)
        if not obj:
            last_err = "JSON解析失败"
            log(f"[镜{shot.n}] 尝试{attempt+1} JSON解析失败: {out[:120]}")
            continue
        # 还原代号: 译文里的 ⟦Sxx⟧/⟦Txx⟧ 换回中文诗句/台词容器
        return Translated(
            scene=pmap.restore(str(obj.get("scene", "")).strip()),
            cam=pmap.restore(str(obj.get("cam", "")).strip()),
            fx=pmap.restore(str(obj.get("fx", "")).strip()),
            sound=pmap.restore(str(obj.get("sound", "")).strip()),
            ok=True,
        )
    return Translated(ok=False, error=last_err)


def translate_all(shots: list, chat_fn: Callable, glossary: str = "",
                  retry: int = 2, on_ctx_overflow=None, log=None,
                  protect: bool = PROTECT_DEFAULT) -> dict:
    """批量翻译。返回 {镜号: Translated}；失败的镜 ok=False，不抛异常、不阻塞。"""
    log = log or (lambda m: print(m, flush=True))
    results = {}
    for s in shots:
        r = translate_shot(s, chat_fn, glossary, retry, on_ctx_overflow, log, protect=protect)
        results[s.n] = r
        log(f"[镜{s.n:03d}] {'OK' if r.ok else 'FAIL ' + r.error} | {r.scene[:50]}")
    ok = sum(1 for r in results.values() if r.ok)
    log(f"翻译完成: {ok}/{len(results)} 成功")
    return results


if __name__ == "__main__":
    # 离线自测：用假 chat_fn 验证解析/重试逻辑，不需要真的模型
    from .zh_parser import parse_file
    import os
    p = os.path.join(os.path.dirname(__file__), "..", "..", "..", "publicspace",
                     "prompt", "prompts", "kaochenghuang_v1_cn.md")
    shots = parse_file(p)[:2]

    def fake_chat(system, user, temp, max_tokens):
        return '{"scene":"A sallow scholar lies in coarse bedding","cam":"A controlled push-in","fx":"Pale grey mist seeps in"}'

    res = translate_all(shots, fake_chat, retry=1)
    for n, r in res.items():
        print(n, r.ok, r.scene)
