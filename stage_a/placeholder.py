# -*- coding: utf-8 -*-
"""
placeholder —— 不可译中文的代号保护（老哥 2026-12-15 方案）

思路：翻译前把"不能被翻译的中文"（诗句/书法/字幕等画面文字、<d> 台词容器）
替换成唯一代号 ⟦S01⟧ / ⟦T01⟧，LLM 看不到中文就不会翻译、也不会因其中文字
引入 without/no 等否定词；英文版生成后按映射表把代号逐一替换回原文。

POC 已验证 ⟦S01⟧ 这类带标记代号在 llama 翻译中 100% 原样保真。

保护范围：
- "…" (U+201C/201D) 与 "…" 内的画面文字 -> ⟦S01⟧ 递增
- <d>[Chinese] …</d> 台词容器 -> ⟦T01⟧ 递增（双保险：本就由代码注入，
  但若画面字段混排了台词容器也要保护）

还原：对译文四字段做 str.replace(代号, 原文)。代号独特，不会误伤正常英文。
"""
from __future__ import annotations
import re
from dataclasses import dataclass, field
from typing import Dict

S_PREFIX = "⟦S"       # 画面文字代号
T_PREFIX = "⟦T"       # 台词容器代号
SUFFIX = "⟧"

# 中文引号对（全角/直角/半角都覆盖）
_QUOTE_PAIRS = [("\u201c", "\u201d"), ("「", "」"), ("『", "』"), ('"', '"')]


@dataclass
class PlaceholderMap:
    """单镜的代号->原文映射。S=画面文字, T=台词容器。"""
    smap: Dict[str, str] = field(default_factory=dict)
    tmap: Dict[str, str] = field(default_factory=dict)

    def protect(self, text: str) -> str:
        """把文本里的台词容器和引号中文换成代号。"""
        if not text:
            return text
        # 1 台词容器（优先，避免内部引号被二次处理）
        def _t(m):
            key = f"{T_PREFIX}{len(self.tmap)+1:02d}{SUFFIX}"
            self.tmap[key] = m.group(0)
            return key
        text = re.sub(r"<d>.*?</d>", _t, text, flags=re.S)
        # 2 引号内中文画面文字（要求含 CJK 才保护，纯英文引号不动）
        for lq, rq in _QUOTE_PAIRS:
            pattern = re.escape(lq) + r"([^" + re.escape(rq) + r"]*)" + re.escape(rq)
            def _s(m):
                inner = m.group(1)
                if not re.search(r"[\u4e00-\u9fff]", inner):
                    return m.group(0)  # 非中文引号内容保留原样
                key = f"{S_PREFIX}{len(self.smap)+1:02d}{SUFFIX}"
                self.smap[key] = inner   # 只存引号内文字, 还原时由 assembler/上下文补引号语义
                return key
            text = re.sub(pattern, _s, text)
        return text

    def restore(self, text: str) -> str:
        """把译文里的代号替换回中文原文。台词容器连 <d> 一起还原。"""
        if not text:
            return text
        # 先还原台词容器（完整含 <d>）
        for key, val in self.tmap.items():
            text = text.replace(key, val)
        # 再还原画面文字：加回中文引号，保持画面文字语义
        for key, val in self.smap.items():
            text = text.replace(key, f"\u201c{val}\u201d")
        return text

    def __bool__(self):
        return bool(self.smap or self.tmap)
