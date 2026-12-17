# -*- coding: utf-8 -*-
"""
romanizer —— 角色英文名自动转写（A 段模型起来后、翻译前跑一次）

「英文名」不该由用户在翻译前手工猜：它不是翻译产物，而是项目术语表里的固定
拼音转写（李香君 -> Li Xiangjun）。本模块在阶段 A 启动 llama 后、逐镜翻译前，
把图片清单里缺 en 的中文角色名一次性交给同一个模型转写，写回 manifest 的
images[*].en 和 config 的 who/defs/retentions，之后 build_glossary 与组装就能用上。

纪律：
- 只补缺的、不覆盖人工填好的 en；
- 只重建 C1/C2… 这类「生成角色映射」自动产出的 defs，考城隍 S/M 手工 defs
  （带外观描述）保持不动，只同步 who；
- 不额外启停模型，复用 A 段已运行的 llama，不违反两阶段显存纪律。
"""
from __future__ import annotations
import os
import re
import json
from typing import Callable, Dict

from .translator import _parse_json

SYS = ("You are a Chinese name transliterator. Output ONLY a single JSON object, "
       "no explanation, no markdown fences.")
USR_TPL = ("Transliterate each Chinese character name below into standard Hanyu Pinyin "
           "English spelling without tone marks. Rules: family name as one capitalized "
           "word, given name capitalized and joined into one word (李香君 -> \"Li Xiangjun\", "
           "侯方域 -> \"Hou Fangyu\"). Titles/roles use plain English nouns "
           "(宋母 -> \"Song Tao's Mother\" is NOT wanted; use \"The Mother\"). "
           "Return a JSON object mapping each exact Chinese name to its English form.\n"
           "Names: {names}")


def _valid_en(v) -> bool:
    return isinstance(v, str) and bool(v.strip()) and not v.startswith("Character ")


def ensure_role_english(cfg_path: str, chat_fn: Callable, log=None) -> Dict[str, str]:
    """补英文名并落盘，返回 {中文名: 英文名}；全部已有则直接返回 {}。"""
    log = log or (lambda m: print(m, flush=True))
    root = os.path.dirname(os.path.abspath(cfg_path))
    cfg = json.load(open(cfg_path, encoding="utf-8"))
    mp = cfg.get("manifest") or os.path.join(root, "manifest.json")
    if not os.path.isabs(mp):
        mp = os.path.join(root, mp)
    if not os.path.exists(mp):
        return {}
    mf = json.load(open(mp, encoding="utf-8"))
    imgs = mf.get("images", {})
    need = sorted({info.get("name") or fname for fname, info in imgs.items()
                   if not _valid_en(info.get("en"))})
    if not need:
        return {}
    out = chat_fn(SYS, USR_TPL.format(names=json.dumps(need, ensure_ascii=False)), 0.1, 512)
    got = _parse_json(out) or {}
    en_map = {k: str(v).strip() for k, v in got.items()
              if k in need and isinstance(v, str) and v.strip()
              and not re.search(r"[\u4e00-\u9fff]", v)}
    if not en_map:
        log(f"角色英文名自动转写: 模型未返回可用结果，沿用占位符（可手填后点生成角色映射）")
        return {}
    for info in imgs.values():
        name = info.get("name")
        if name in en_map and not _valid_en(info.get("en")):
            info["en"] = en_map[name]
    cfg.setdefault("who", {})
    # 2026-12-16 角色定义块版：人工/角色块产出的 F/M/S/N 代号（如 F11/M1）不匹配
    # C\d+，故 auto_defs=False，本模块只补 who/英文名、绝不重建覆盖人工 defs。
    # 这里保留纯 C\d+ 判定是为了向后兼容旧项目（爵士舞等仍用 C1/C2）。
    auto_defs = cfg.get("defs", {}) and all(re.fullmatch(r"C\d+", k) for k in cfg["defs"])
    order = sorted(imgs.items(), key=lambda kv: kv[1].get("pic", 999))
    for i, (fname, info) in enumerate(order, 1):
        name, en = info.get("name"), info.get("en")
        if name in en_map:
            cfg["who"][name] = en_map[name]
        if auto_defs and _valid_en(en):
            code = f"C{i}"
            cfg["defs"][code] = (f"<Subject {{n}}> is {en}, from <Picture {{n}}>, "
                                 "featuring an identical face to the reference picture.")
            cfg.setdefault("retentions", {})[code] = (
                f"<Subject {{n}}>'s face and features perfectly preserved.")
    json.dump(cfg, open(cfg_path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    json.dump(mf, open(mp, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    log(f"角色英文名自动转写: {en_map}（已写回 {os.path.basename(cfg_path)} + {os.path.basename(mp)}）")
    return en_map
