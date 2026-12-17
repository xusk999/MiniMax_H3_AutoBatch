# -*- coding: utf-8 -*-
"""
l1_semantics —— 模块化中文稿 L1 语义润色（2026-12-16 v3，A 段 llama 复用会话）

【分工】L0（zh_parser）只做确定性格式活；L1 调本地 llama 补三处语义活：
  1. 运镜从镜头名剥离：'远景推镜'->'推近'、'高空俯拍下坠'->'俯拍下坠'、'最终远景'->'固定'
  2. 音效栏 BGM 洗成现场声：'悲伤配乐'->'低沉的风声，无背景音乐'；结尾统一 '无背景音乐'
  3. 字幕栏丢弃：字幕不进台词、不进画面（L0 已丢，L1 再确认不回灌）

【纪律】
  - 复用 A 段同一个 chat_fn，不新启 llama（守两阶段显存纪律，一次启停）；
  - 5 镜一块（16k 上下文绰绰有余）；
  - 台词 <d> 绝不交给模型——只让模型返回 cam/sound 两个字段，按镜回填；
  - 单块校验失败 -> 单块重试 1 次 -> 仍失败该块回退 L0 原文、告警不阻塞全片；
  - 只对模块化稿（detect_format != 'title'）生效；标题式稿直接跳过。
"""
from __future__ import annotations
import json
import re
from typing import Callable, List

from .zh_parser import Shot, detect_format

SYSTEM_PROMPT = """You polish Chinese video shot notes. Return ONLY a JSON object, no markdown, no explanation.
For each shot key (the shot number as a string), return two fields:
  "cam": strip the framing/shot-size words (远景/中景/近景/特写/全景/镜头/慢镜头/慢放) from the camera-name, keep ONLY the pure camera movement in Chinese (e.g. 推近/拉远/跟拍/横移/俯拍/环绕/固定). If no movement remains, output 固定.
  "sound": rewrite the audio note into concrete on-location live sound in Chinese. Replace any background-music term (背景音乐/配乐/仙乐/轻音乐/音乐/BGM/乐声) with an equivalent natural ambient sound, keep the non-music live sounds, and ALWAYS end with ，无背景音乐.
Do NOT output dialogue, do NOT translate, do NOT add any other field.
Example input: {"3":{"cam":"高空俯拍下坠","sound":"悲伤配乐"},"4":{"cam":"最终远景","sound":"悠扬仙乐"}}
Example output: {"3":{"cam":"俯拍下坠","sound":"低沉的风声，无背景音乐"},"4":{"cam":"固定","sound":"轻柔的风声与远处鸟鸣，无背景音乐"}}"""


def _looks_valid(obj, keys: List[str]) -> bool:
    return (isinstance(obj, dict)
            and all(str(k) in obj and isinstance(obj[str(k)], dict)
                    and "cam" in obj[str(k)] and "sound" in obj[str(k)]
                    for k in keys))


def _parse_json(text: str):
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*", "", t)
    t = re.sub(r"\s*```$", "", t)
    m = re.search(r"\{.*\}", t, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return None


def _need_l1(shot: Shot) -> bool:
    """该镜是否需要 L1（模块化镜：有镜头名运镜字段且非标题式 duration）。"""
    return bool(getattr(shot, "frames", 0)) or shot.fields.get("_had_bgm") == "1"


def polish_shots(shots: List[Shot], md_text: str, chat_fn: Callable,
                 chunk: int = 5, retry: int = 1, log=None) -> dict:
    """对模块化稿做 L1 语义润色，返回 {镜号: {'cam','sound'}}（只含成功项）。

    chat_fn(system, user, temperature, max_tokens) -> str，复用 A 段 llama 会话。
    标题式稿不做 L1，直接返回 {}。
    """
    log = log or (lambda m: print(m, flush=True))
    if detect_format(md_text) == "title":
        log("[L1] 标题式稿，跳过语义润色")
        return {}
    targets = [s for s in shots if _need_l1(s)]
    if not targets:
        log("[L1] 无需要语义润色的镜")
        return {}
    out = {}
    for start in range(0, len(targets), chunk):
        batch = targets[start:start + chunk]
        payload = {str(s.n): {"cam": s.get("运镜") or "固定",
                              "sound": s.get("声音") or "现场环境声"}
                   for s in batch}
        user = json.dumps(payload, ensure_ascii=False)
        ok = False
        for attempt in range(retry + 1):
            try:
                raw = chat_fn(SYSTEM_PROMPT, user, max(0.1, 0.2 - attempt * 0.1), 1024)
                obj = _parse_json(raw)
                if _looks_valid(obj, [s.n for s in batch]):
                    for s in batch:
                        v = obj[str(s.n)]
                        out[s.n] = {"cam": str(v["cam"]).strip(),
                                    "sound": str(v["sound"]).strip()}
                    ok = True
                    break
                log(f"[L1] 块 {batch[0].n}-{batch[-1].n} 尝试{attempt+1} 输出不合格")
            except Exception as e:
                log(f"[L1] 块 {batch[0].n}-{batch[-1].n} 尝试{attempt+1} 异常: {e}")
        if not ok:
            log(f"[L1] 块 {batch[0].n}-{batch[-1].n} 回退 L0 原文（不阻塞全片）")
    log(f"[L1] 语义润色完成: {len(out)}/{len(targets)} 镜")
    return out


def apply_semantics(shots: List[Shot], polished: dict):
    """把 L1 结果回填到 shot.fields（只改 cam/sound，绝不碰台词 <d>）。"""
    for s in shots:
        v = polished.get(s.n)
        if not v:
            continue
        if v.get("cam"):
            s.fields["运镜"] = v["cam"]
        if v.get("sound"):
            s.fields["声音"] = v["sound"]
    return shots


if __name__ == "__main__":
    from .zh_parser import parse
    raw = open("Y:/prompt/prompts/三生三世test.md", encoding="utf-8").read()
    shots = parse(raw)
    def fake_chat(system, user, temp, max_tokens):
        obj = json.loads(user)
        return json.dumps({k: {"cam": "推近", "sound": "现场风声，无背景音乐"} for k in obj},
                          ensure_ascii=False)
    poly = polish_shots(shots, raw, fake_chat)
    print("L1 润色镜数:", len(poly), "样例:", list(poly.items())[:2])
