# -*- coding: utf-8 -*-
"""3a/3b 合并「名称-代号-镜号-图片」角色矩阵（2026-12-16 老哥四点敲定版）。

纯 L0 确定性、只读扫描：不启 llama、不跑 A 段、不写任何文件、不从画面正文猜角色。
匹配范围只扫分镜正文（标题 + 画面/运镜/特效/台词/声音五字段），
元信息/帧注释/分块注释/角色定义块由 zh_parser.parse 天然排除。

落盘不在这里：矩阵编辑结果经 matrix_to_text() 转成既有「按角色」映射文本，
复用 web/app.py 的唯一落盘链路（parse_manual_map -> manifest.shot_refs 真源
-> config.shot_refs 派生 -> validate_mapping 强校验）。过渡镜单 ref 处理已移除。
"""
from __future__ import annotations
import os
import re
from typing import Dict, List, Tuple

from .zh_parser import parse, STD_FIELDS
from .role_defs import parse_role_defs, norm_name, CODE_RE, MAX_REFS_PER_SHOT

# 已知类型词 + 分隔符前缀：'女主-白浅' -> '白浅'
CATEGORY_PREFIX_RE = re.compile(r"^(女主|男主|配角|中立|群演)\s*[-－·:：]\s*(.+)$")
_STD_TAG = "[规范稿]"
_STD_SUFFIX = "_规范化中文版.md"


def match_names(role) -> List[str]:
    """一个角色的匹配名集合 = 主名 + 别名 + 剥类型前缀形式。

    剥完只剩单个 ASCII 字母（女主-g -> g）的不当匹配词，防单字母满屏误命中；
    该行按零命中处理，走人工补挂（次代号属前期命名约定，不是程序机制）。
    """
    out: List[str] = []
    for x in [getattr(role, "name", "")] + list(getattr(role, "aliases", None) or []):
        x = str(x or "").strip()
        if x and x not in out:
            out.append(x)
    m = CATEGORY_PREFIX_RE.match(str(getattr(role, "name", "") or "").strip())
    if m:
        t = m.group(2).strip()
        if t and t not in out:
            out.append(t)
    return [x for x in out if x and not (len(x) == 1 and x.isascii() and x.isalpha())]


def shot_body(shot) -> Dict[str, str]:
    """只取分镜正文：标题 + 五个标准字段。内部标记（_ 前缀）与注释行一律不进。"""
    d = {"标题": str(getattr(shot, "title", "") or "")}
    for k in STD_FIELDS:
        d[k] = str(shot.get(k) or "")
    return d


def _snippet(text: str, key: str, radius: int = 12) -> str:
    i = text.find(key)
    if i < 0:
        return ""
    a, b = max(0, i - radius), min(len(text), i + len(key) + radius)
    return ("…" if a > 0 else "") + text[a:b].strip() + ("…" if b < len(text) else "")


# 疑似空镜判据（通用规则，不针对任何一部剧）：
# 运镜字段命中「蒙太奇/空镜/航拍空镜/延时」，或画面字段含时间流逝句式时，
# 即使正文出现角色名（多为概括旁白，无角色具体动作），也不自动挂角色 ref，
# 改列入 suspected_empty 交人工核对——避免整张 3+1 四视图拼图被复刻进景物镜。
_EMPTY_MOTION_KW = ("蒙太奇", "空镜", "航拍", "延时", "time-lapse", "timelapse")
_EMPTY_SCENE_KW = ("四季流转", "时光流逝", "时光缓缓流逝", "花开花落", "斗转星移",
                   "春去秋来", "四季更迭", "岁月流转", "光阴荏苒", "岁月如梭",
                   "日升月落", "寒来暑往")


def is_suspected_empty(body: Dict[str, str]) -> Tuple[bool, str]:
    """判疑似空镜，返回 (是否, 命中原因)。纯确定性关键词，不猜语义。"""
    motion = str(body.get("运镜", "") or "")
    scene = str(body.get("画面", "") or "")
    for k in _EMPTY_MOTION_KW:
        if k in motion:
            return True, f"运镜含「{k}」"
    for k in _EMPTY_SCENE_KW:
        if k in scene:
            return True, f"画面含「{k}」"
    return False, ""


def scan_matrix(raw_cn: str, manifest: dict = None) -> dict:
    """只读扫描，返回矩阵行 + 汇总。绝不写盘。"""
    manifest = manifest or {}
    rep = parse_role_defs(raw_cn or "")
    roles = rep.roles
    shots = parse(raw_cn or "")
    imgs = manifest.get("images") or {}

    bodies = {s.n: shot_body(s) for s in shots}
    # 疑似空镜：正文命中角色名也不挂图，交人工核对（镜号 -> 原因 + 画面摘要）
    empty_info = {n: is_suspected_empty(b) for n, b in bodies.items()}
    suspected_empty = [{"shot": n, "reason": why, "画面": bodies[n].get("画面", "")[:70]}
                       for n, (is_e, why) in sorted(empty_info.items()) if is_e]

    rows = []
    per_shot: Dict[int, int] = {n: 0 for n in bodies}
    for r in roles:
        keys = match_names(r)
        hits = []
        ns: List[int] = []
        for n in sorted(bodies):
            if empty_info[n][0]:     # 疑似空镜：跳过角色命中，不挂图
                continue
            for field, text in bodies[n].items():
                k = next((x for x in keys if x and x in text), "")
                if not k:
                    continue
                ns.append(n)
                per_shot[n] = per_shot.get(n, 0) + 1
                hits.append({"shot": n, "field": field, "key": k,
                             "snippet": _snippet(text, k)})
                break   # 同一镜同角色只记一条
        files = [f for f, info in imgs.items()
                 if norm_name((info or {}).get("name") or f) == norm_name(r.name)]
        rows.append({
            "name": r.name, "code": r.code, "costume": r.costume,
            "aliases": list(r.aliases or []), "match_names": keys,
            "shots": ns, "hits": hits, "files": files,
            "pic": next(((imgs[f] or {}).get("pic") for f in files), None),
        })

    empty_nums = {z["shot"] for z in suspected_empty}
    # 零命中镜里剔除疑似空镜（后者单列），避免同一镜在两个清单重复出现
    zero = [{"shot": n, "画面": bodies[n].get("画面", "")[:60]}
            for n, c in sorted(per_shot.items()) if c == 0 and n not in empty_nums]
    dist: Dict[str, int] = {}
    for n, c in per_shot.items():
        dist[str(c)] = dist.get(str(c), 0) + 1
    over = sorted([n for n, c in per_shot.items() if c > MAX_REFS_PER_SHOT])
    return {
        "roles": rows, "total_shots": len(shots),
        "covered": sum(1 for c in per_shot.values() if c > 0),
        "zero_ref": zero, "suspected_empty": suspected_empty,
        "ref_dist": dist, "over_ref": over,
        "max_refs": MAX_REFS_PER_SHOT, "parse_errors": rep.errors,
    }


def std_status(cfg: dict, root: str) -> Tuple[bool, str]:
    """后端判定「是否已设为当前中文稿且是带角色定义块的规范稿」。

    不依赖前端变量：控制台重启 / 刷新页面 / 切换配置后都重新判定。
    """
    im = str(cfg.get("input_md") or "")
    if not im:
        return False, "当前配置没有 input_md"
    p = im if os.path.isabs(im) else os.path.join(root, im)
    if not os.path.exists(p):
        return False, f"中文稿不存在: {im}"
    try:
        txt = open(p, encoding="utf-8").read()
    except Exception as e:
        return False, f"中文稿读取失败: {e}"
    is_std = (_STD_TAG in txt) or os.path.basename(p).endswith(_STD_SUFFIX)
    if not is_std:
        return False, "当前中文稿不是规范稿，请先点「规范化中文版」再点「设为当前中文稿」"
    if not parse_role_defs(txt).roles:
        return False, "规范稿里没有角色定义块（矩阵以角色定义块为前提）"
    return True, ""


def matrix_to_text(rows: List[dict], extra_single: List[int] = None) -> str:
    """矩阵编辑结果 -> 既有「按角色」人工映射文本（交给唯一落盘链路）。

    extra_single 参数保留仅为兼容旧调用；过渡镜单 ref 处理已移除，
    不再输出 @single 行。
    """
    lines: List[str] = []
    for r in rows or []:
        code = str(r.get("code", "")).strip()
        sh = r.get("shots", "")
        if isinstance(sh, (list, tuple)):
            sh = ",".join(str(x) for x in sh)
        sh = str(sh or "").strip()
        if not code or not sh or not CODE_RE.match(code):
            continue
        lines.append(f"{code}: {sh}")
    return "\n".join(lines)


if __name__ == "__main__":
    import json, sys
    path = sys.argv[1] if len(sys.argv) > 1 else "input/三生三世test_规范化中文版.md"
    mf_path = sys.argv[2] if len(sys.argv) > 2 else "三生三世test_manifest.json"
    txt = open(path, encoding="utf-8").read()
    mf = json.load(open(mf_path, encoding="utf-8")) if os.path.exists(mf_path) else {}
    out = scan_matrix(txt, mf)
    print(f"镜数 {out['total_shots']} · 角色 {len(out['roles'])} · 覆盖 {out['covered']} · 零ref {len(out['zero_ref'])} · 疑似空镜 {len(out['suspected_empty'])}")
    print("ref 分布", out["ref_dist"], "| 超限镜", out["over_ref"], "| 解析错误", out["parse_errors"])
    for r in out["roles"]:
        print(f"  {r['code']} {r['name']} 匹配名{r['match_names']} -> {len(r['shots'])}镜 图{r['files']}")
    print("零命中镜", [z["shot"] for z in out["zero_ref"]])
    print("疑似空镜", [(z["shot"], z["reason"]) for z in out["suspected_empty"]])
