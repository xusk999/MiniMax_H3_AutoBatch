# -*- coding: utf-8 -*-
"""
semantic_check —— 语义层机检（独立于 selfcheck 的格式层 15 项）

设计原则（小薇 2026-12-17 四条建议 + 老哥裁定）：
- 分层：规范稿负责"给信号"，本模块负责"拦截"，治本在 rules.py（规则短语断源）
  与 assembler.py（形变句取句），机检绝不堆成兜底补丁。
- 全部由 config.semantic_check 开关控制，默认关闭；只有显式开启的项目才跑，
  不影响其它项目。
- 词表/同脸对/术语表都不写死在代码里：从 config 或外部术语表文件读。

五项检查（对应归因报告的机检点 1/2/3/4/5）：
  S1 summary 规则短语污染   —— 扫 summary 行，命中规则注入短语即 FAIL（镜67/70）
  S2 同镜同脸双身份         —— subject_definitions 的 Character 编号同时命中同脸对即 FAIL（镜6/34/47）
  S3 具名角色却零 ref       —— 规范稿点名登记具名角色、该镜 shot_refs 为空即 FAIL（泛指/旁白不算）
  S4 形变镜首句缺终态角色   —— 规范稿形变标记 + 终态角色，英文 summary 首句未点名即 FAIL（镜6）
  S5 译后术语校验（默认关） —— 内容语义型检查，需按故事维护专用词表，与通用流水线定位冲突；
                             仅项目显式开启并自带词表时才跑，通用流水线恒关。

输入：
  en_text : 英文七段式全文
  cn_text : 规范稿中文全文（S3/S4/S5 需要；None 则跳过这三项）
  cfg     : 项目配置 dict（读 semantic_check / who / role_defs / role_aliases / shot_refs）

S1/S2 只需 en_text + cfg；S3/S4/S5 还需 cn_text。缺输入时相应项标记 SKIP（记 PASS+warn）。
返回与 selfcheck.check 同构的 (ok, List[CheckResult])，便于三处接入点统一消费。
"""
from __future__ import annotations
import os
import re
import json
from typing import List, Tuple

from .selfcheck import CheckResult, _blocks, _seg


# 默认规则注入短语（config.semantic_check.rule_phrases 可覆盖）
DEFAULT_RULE_PHRASES = [
    "with a clean, steady frame",
    "with a locked-off steady frame",
    "holding a steady frame",
    "in one continuous flow",
    "A single continuous shot from start to finish",
]
# 默认形变标记（config.semantic_check.morph_markers 可覆盖）
DEFAULT_MORPH_MARKERS = ["变成", "化为", "变身", "化作", "化为原型"]
# 泛指/画外旁白词——按老哥裁定，不进机检、不穷举（镜16 二人、镜67 年长上仙）
GENERIC_TERMS = ["二人", "两人", "两个人", "他们", "众", "一行人", "年长上仙",
                 "旁白", "画外", "画外音", "画外旁白"]


def _load_term_table(cfg: dict, root: str) -> dict:
    """读外部术语表（JSON）。路径取 config.semantic_check.term_table，相对 config 根目录。"""
    sc = cfg.get("semantic_check") or {}
    rel = sc.get("term_table")
    if not rel:
        return {}
    p = rel if os.path.isabs(rel) else os.path.join(root, rel)
    if not os.path.exists(p):
        return {}
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _role_names(cfg: dict) -> List[str]:
    """登记具名角色：role_defs[].name + role_aliases 的别名。不含泛指/旁白。"""
    names: List[str] = []
    for r in cfg.get("role_defs", []) or []:
        nm = str(r.get("name", "") or "").strip()
        if nm and nm not in names:
            names.append(nm)
    for k, als in (cfg.get("role_aliases") or {}).items():
        if k not in names:
            names.append(k)
        for a in als or []:
            if a and a not in names:
                names.append(a)
    return [n for n in names if n not in GENERIC_TERMS]


def _en_names(cfg: dict, zh_name: str) -> List[str]:
    """中文角色名 -> who 表里的英文指代（可能多个别名各一行）。"""
    who = cfg.get("who") or {}
    return [v for k, v in who.items() if k == zh_name and v]


def _cn_shot_bodies(cn_text: str):
    """用 zh_parser 解析规范稿，返回 {镜号: 五字段拼接正文}。"""
    try:
        from .zh_parser import parse, STD_FIELDS
        out = {}
        for s in parse(cn_text or ""):
            fields = " ".join(str(s.get(k) or "") for k in STD_FIELDS)
            out[int(s.n)] = fields
        return out
    except Exception:
        return {}


def check_semantic(en_text: str, cfg: dict, cn_text: str = None,
                   root: str = "", verbose: bool = True) -> Tuple[bool, List[CheckResult]]:
    sc = cfg.get("semantic_check") or {}
    results: List[CheckResult] = []
    blocks = _blocks(en_text or "")
    by_n = {}
    for b in blocks:
        m = re.search(r"## 镜头 (\d+)", b)
        if m:
            by_n[int(m.group(1))] = b

    # ---------- S1 summary 规则短语污染 ----------
    if sc.get("s1_rule_phrase", True):
        phrases = sc.get("rule_phrases") or DEFAULT_RULE_PHRASES
        hits = []
        for n, b in by_n.items():
            summ = _seg(b, "summary").lower()
            for p in phrases:
                if p.lower() in summ:
                    hits.append((n, p))
        results.append(CheckResult(
            "语义/S1 summary无规则短语", not hits,
            f"命中{hits[:6]}" if hits else f"扫{len(by_n)}镜 summary 干净"))
    else:
        results.append(CheckResult("语义/S1 summary无规则短语(关)", True, "配置关闭，跳过"))

    # ---------- S2 同镜同脸双身份 ----------
    if sc.get("s2_same_face", True):
        pairs = sc.get("same_face_pairs") or []
        if pairs:
            hits = []
            for n, b in by_n.items():
                defs = _seg(b, "subject_definitions")
                chars = set(int(x) for x in re.findall(r"Character\s+(\d+)", defs))
                for pair in pairs:
                    if len(pair) == 2 and pair[0] in chars and pair[1] in chars:
                        hits.append((n, tuple(pair)))
            results.append(CheckResult(
                "语义/S2 同镜同脸双身份", not hits,
                f"命中镜{hits[:8]}" if hits else f"同脸对{pairs} 未同镜出现"))
        else:
            results.append(CheckResult("语义/S2 同镜同脸双身份(无对表)", True,
                                       "config 未声明 same_face_pairs，跳过", warn=True))
    else:
        results.append(CheckResult("语义/S2 同镜同脸双身份(关)", True, "配置关闭，跳过"))

    # 中文侧三项：缺 cn_text 则跳过
    cn_bodies = _cn_shot_bodies(cn_text) if cn_text else {}
    need_cn = bool(cn_text) and bool(cn_bodies)
    role_names = _role_names(cfg) if need_cn else []

    # ---------- S3 具名角色却零 ref ----------
    if sc.get("s3_named_zero_ref", True):
        if need_cn:
            shot_refs = cfg.get("shot_refs") or {}
            hits = []
            for n, body in sorted(cn_bodies.items()):
                refs = shot_refs.get(n, shot_refs.get(str(n), []))
                if refs:  # 有 ref 不算
                    continue
                named = [r for r in role_names if r in body]
                if named:
                    hits.append((n, named[:3]))
            results.append(CheckResult(
                "语义/S3 具名角色零ref", not hits,
                f"命中镜{hits[:8]}" if hits else "泛指/旁白不计，具名角色零ref=0"))
        else:
            results.append(CheckResult("语义/S3 具名角色零ref(缺中文稿)", True,
                                       "未提供规范稿，跳过", warn=True))
    else:
        results.append(CheckResult("语义/S3 具名角色零ref(关)", True, "配置关闭，跳过"))

    # ---------- S4 形变镜首句缺终态角色 ----------
    if sc.get("s4_morph_lead", True):
        if need_cn:
            markers = sc.get("morph_markers") or DEFAULT_MORPH_MARKERS
            hits = []
            for n, body in sorted(cn_bodies.items()):
                mi = next((m for m in markers if m in body), "")
                if not mi:
                    continue
                # 形变标记后面的片段里找终态角色（登记角色名）
                tail = body.split(mi, 1)[1][:24]
                term = next((r for r in role_names if r in tail), "")
                if not term:
                    continue
                ens = _en_names(cfg, term)
                b = by_n.get(n, "")
                summ = _seg(b, "summary").lower()
                if ens and not any(e.lower() in summ for e in ens):
                    hits.append((n, f"{term}->{ens[0]}"))
            results.append(CheckResult(
                "语义/S4 形变镜首句含终态角色", not hits,
                f"命中镜{hits[:8]}" if hits else "形变镜首句均点名终态角色"))
        else:
            results.append(CheckResult("语义/S4 形变镜首句(缺中文稿)", True,
                                       "未提供规范稿，跳过", warn=True))
    else:
        results.append(CheckResult("语义/S4 形变镜首句(关)", True, "配置关闭，跳过"))

    # ---------- S5 译后术语校验 ----------
    # S5 为「内容语义」型检查：需按故事维护专用词表，违背通用流水线原则，默认关。
    # 仅当某项目显式 s5_term_check=true 且自带词表时才启用；通用流水线应保持关闭。
    if sc.get("s5_term_check", False):
        table = _load_term_table(cfg, root)
        terms = table.get("terms", []) if isinstance(table, dict) else []
        if terms and need_cn:
            hits = []
            for t in terms:
                zh = str(t.get("zh", "") or "")
                if not zh:
                    continue
                req = [x for x in (t.get("required_any") or [])]
                req_re = [x for x in (t.get("required_regex") or [])]
                forb = [x for x in (t.get("forbidden") or [])]
                forb_re = [x for x in (t.get("forbidden_regex") or [])]
                for n, body in sorted(cn_bodies.items()):
                    if zh not in body:
                        continue
                    b = by_n.get(n, "")
                    en = (_seg(b, "summary") + " " + _seg(b, "detailed_description")).lower()
                    bad = [x for x in forb if x.lower() in en]
                    bad += [x for x in forb_re if re.search(x, en, re.I)]
                    if bad:
                        hits.append((n, zh, "禁用词:" + "/".join(bad)))
                        continue
                    got = any(x.lower() in en for x in req) or any(re.search(x, en, re.I) for x in req_re)
                    if (req or req_re) and not got:
                        hits.append((n, zh, "缺必含译法"))
            results.append(CheckResult(
                "语义/S5 译后术语", not hits,
                f"命中{hits[:8]}" if hits else f"{len(terms)}条术语校验通过"))
        else:
            results.append(CheckResult("语义/S5 译后术语(无表/缺中文稿)", True,
                                       "术语表为空或未提供规范稿，跳过", warn=True))
    else:
        results.append(CheckResult("语义/S5 译后术语(关)", True, "配置关闭，跳过"))

    ok = all(r.ok for r in results)
    if verbose:
        print("=" * 60)
        print(f"语义自检: {'全绿' if ok else '有FAIL'}（{len(results)}项）")
        for r in results:
            flag = "FAIL" if not r.ok else ("WARN" if r.warn else "PASS")
            print(f"  [{flag}] {r.name}: {r.detail}")
        print("=" * 60)
    return ok, results


def semantic_label(sc: dict) -> bool:
    """语义机检是否启用（config.semantic_check.enabled，默认 False=不影响其它项目）。"""
    return bool((sc or {}).get("enabled", False))


def is_blocking(sc: dict) -> bool:
    """语义 FAIL 是否阻断流水线。默认 False=只报告不阻断（回归防线定位）。"""
    return bool((sc or {}).get("blocking", False))


def check_from_cfg(cfg: dict, root: str, en_text: str, cn_text: str = None,
                   verbose: bool = False) -> Tuple[bool, List[CheckResult]]:
    """统一入口：按 config 决定是否跑语义机检。未启用直接返回 (True, [])。

    cn_text 不传时，自动从 cfg.input_md（相对 root）读取规范稿。
    这样三处接入点（A段末尾/B段跑前/Web自检）调用方式一致。
    """
    sc = cfg.get("semantic_check") or {}
    if not semantic_label(sc):
        return True, []
    if cn_text is None:
        im = cfg.get("input_md") or ""
        if im:
            p = im if os.path.isabs(im) else os.path.join(root, im)
            if os.path.exists(p):
                cn_text = open(p, encoding="utf-8").read()
    return check_semantic(en_text, cfg, cn_text, root=root, verbose=verbose)


if __name__ == "__main__":
    import sys
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cfg = json.load(open(os.path.join(root, "三生三世test_config.json"), encoding="utf-8"))
    en = open(os.path.join(root, cfg.get("en_md", "output/英文版_三生三世test.md")), encoding="utf-8").read()
    cn_path = cfg.get("input_md", "input/三生三世test_规范化中文版.md")
    cn = open(os.path.join(root, cn_path), encoding="utf-8").read() if os.path.exists(os.path.join(root, cn_path)) else None
    check_semantic(en, cfg, cn, root=root)
