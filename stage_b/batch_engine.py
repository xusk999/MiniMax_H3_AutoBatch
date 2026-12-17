# -*- coding: utf-8 -*-
"""
batch_engine —— 阶段 B 通用批量引擎（实机落地版 2026-12-15）

从 13 个成熟 batch_*.py 抽取并固化，逻辑已与实机验证版对齐：
  - flatten_subgraphs：UI 导出 workflow.json 的子图(Subgraph)展平成后端真实节点
    （ComfyUI 后端不认子图 UUID；API 直提必须先展平。补帧子图 mode=4 时保留透传）
  - build_api：展开 GetNode/SetNode/Primitive、剔除 bypass 并改接、widget 映射修正
  - 逐镜注入 prompt / 宽高 / 帧数 / seed / ref 图（ref0 复用工作流 node139，动态从 9001 起）
  - /prompt 提交 -> /history 轮询 -> /view 下载
  - 补帧开关 frame_interp：靠切换补帧子图 mode（开=展平参与 / 关=bypass mode=4 透传）
  - 单镜换 seed 入口 --seed-add N --force：seed 偏移重跑，换后写回 manifest 锁定
  - 跑前自检：七段式(复用 stage_a.selfcheck)、ref md5、ref 数一致、节点合法、ref 顺序不串脸

项目差异全部走 config.json / manifest.json，代码一份。两种入口兼容：
  python -m stage_b.batch_engine --config config.json --dry-run
  python stage_b/batch_engine.py --config config.json --dry-run   (web 后端亦走此逻辑)
"""
from __future__ import annotations
import os
import sys
import json
import re
import copy
import time
import shutil
import hashlib
import argparse
import urllib.request
import urllib.error
import urllib.parse
import threading
from typing import Dict, List

# 兼容两种入口（包方式 / 脚本方式）：工程根加入 sys.path，统一绝对导入
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


# ============ 默认参数（config.json 未给时的兜底；实机已核对）============
BASE = "http://127.0.0.1:8000"            # 默认 ComfyUI Desktop 端口；config.comfy_port 可覆盖（派活机端口不同）


def set_comfy_port(port=8000):
    """派活导入时按目标机端口重映射 BASE，其余逻辑不动。"""
    global BASE
    BASE = f"http://127.0.0.1:{int(port or 8000)}"
    return BASE


# ============ 停止/取消（Web「停止生成」用；命令行无停止端点不受影响）============
class BatchCancelled(Exception):
    """手动停止阶段 B：与真实失败区分，调用方据此记为 stopped 而非 fail。"""
    pass


_CANCEL_EVENT = threading.Event()


def request_cancel():
    _CANCEL_EVENT.set()


def reset_cancel():
    _CANCEL_EVENT.clear()


def is_cancelled():
    return _CANCEL_EVENT.is_set()


def interrupt_comfy():
    """硬中断 ComfyUI 当前任务并清队列。单次提交场景队列通常为空；失败不影响停止流程。"""
    done = []
    try:
        api_post("/interrupt", {}, timeout=10)
        done.append("interrupt")
    except Exception as e:
        print(f"[stop] /interrupt 失败: {e}", flush=True)
    try:
        api_post("/queue", {"clear": True}, timeout=10)
        done.append("queue.clear")
    except Exception as e:
        print(f"[stop] /queue 清队列失败: {e}", flush=True)
    return done


WF = "<COMFY_DIR>/user/default/workflows/H3_<WORKFLOW>_无补帧.json"  # 占位符，config.wf 覆盖
OUTDIR = "<OUTPUT_DIR>/autobatch"            # 占位符，config.outdir 覆盖
IMG_DIR = "<COMFY_DIR>/input"               # 占位符，config.img_dir 覆盖（ComfyUI 实际读图目录）
IMG_SRC = "<IMAGE_DIR>/角色图源"            # 占位符，config.img_src 覆盖（图源目录）
CLI = "h3_auto_batch"
REF0_NODE = "139"                          # 工作流内复用做 ref_image_0 的 LoadImage 节点

SEGMENTS = ["Global Negative Prompt:", "subject_definitions:", "summary:",
            "retention_analysis:", "detailed_description:",
            "overall_soundscape:", "non_diegetic_music:"]

VIRTUAL = {"Note", "MarkdownNote", "SetNode", "GetNode", "Reroute",
           "PrimitiveFloat", "PrimitiveInt", "PrimitiveString",
           "PrimitiveStringMultiline", "PrimitiveBoolean"}


# ============ HTTP 工具 ============
def api_get(path, timeout=20):
    with urllib.request.urlopen(BASE + path, timeout=timeout) as r:
        return json.load(r)


def api_post(path, payload, timeout=90):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(BASE + path, data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        print(f"[HTTP {e.code}] {e.read().decode('utf-8','replace')}", flush=True)
        raise


# ============ 英文提示词解析 ============
def parse_en_md(path: str) -> Dict[int, dict]:
    """从英文七段式 md 拆逐镜。seed/帧数/ref 由 config+manifest 注入。"""
    text = open(path, encoding="utf-8").read()
    blocks = [b for b in re.split(r"(?=^## 镜头 \d+\s*$)", text, flags=re.M)
              if re.match(r"^## 镜头 \d+", b)]
    shots = {}
    for b in blocks:
        n = int(re.search(r"## 镜头 (\d+)", b).group(1))
        code = re.search(r"```(?:text)?\s*\n(.*?)(?=\n\s*```|\Z)", b, re.S)
        if not code:
            raise RuntimeError(f"镜{n} 正文代码块解析失败")
        body = code.group(1).strip()
        for seg in SEGMENTS:
            if seg not in body:
                raise RuntimeError(f"镜{n} 缺段: {seg}")
        pics = sorted(set(int(x) for x in re.findall(r"<Picture (\d+)>", body)))
        shots[n] = {"n": n, "body": body, "pics": pics}
    if not shots:
        raise RuntimeError("英文版.md 未解析到任何镜头")
    return shots


# ============ 子图展平（真相源：从 base 模块移植）============
def flatten_subgraphs(wf):
    """ComfyUI 前端 Subgraph 展平成后端真实节点。后端不认子图 UUID(class_type)，
    API 直提会 HTTP 400 missing_node_type。mode=4(bypass) 的子图不展平、保留透传
    （无补帧工作流禁用补帧子图，让 CreateVideo 的 24fps 直通 SaveVideo）。"""
    wf = copy.deepcopy(wf)
    nodes = list(wf["nodes"]); links = list(wf.get("links", []))
    sgs = {s["id"]: s for s in wf.get("definitions", {}).get("subgraphs", [])}
    if not sgs:
        return wf
    next_id = max(n["id"] for n in nodes) + 1
    next_lid = max((l[0] for l in links), default=0) + 1
    out_nodes = []; out_links = []
    for node in nodes:
        sg = sgs.get(node["type"])
        if sg is None:
            out_nodes.append(node); continue
        if node.get("mode") == 4:
            out_nodes.append(node); continue   # bypass 子图: 保留, 由 build_api 透传
        sgn = sg["nodes"]; sgl = {l["id"]: l for l in sg["links"]}
        in_id = sg["inputNode"]["id"]; out_id = sg["outputNode"]["id"]
        remap = {n["id"]: next_id + i for i, n in enumerate(sgn)}; next_id += len(sgn)
        lmap = {}
        for l in sg["links"]:
            if l["origin_id"] in remap and l["target_id"] in remap:
                lmap[l["id"]] = next_lid
                out_links.append([next_lid, remap[l["origin_id"]], l["origin_slot"],
                                  remap[l["target_id"]], l["target_slot"], l.get("type", "IDENTITY")])
                next_lid += 1
        clones = {}
        for sn in sgn:
            nn = copy.deepcopy(sn); nn["id"] = remap[sn["id"]]
            for i in nn.get("inputs", []):
                lid = i.get("link")
                if lid in lmap:
                    i["link"] = lmap[lid]
                elif lid is not None and lid in sgl:
                    l = sgl[lid]
                    if l["origin_id"] == in_id:
                        pname = next((p["name"] for p in sg["inputs"] if lid in p.get("linkIds", [])), None)
                        ii = next((x for x in node.get("inputs", []) if x["name"] == pname), None)
                        ext = next((x for x in links if x[3] == node["id"] and x[0] == ii.get("link")), None) if ii else None
                        if ext:
                            i["link"] = next_lid
                            out_links.append([next_lid, ext[1], ext[2], nn["id"], nn["inputs"].index(i), "IDENTITY"])
                            next_lid += 1
                        else:
                            i["link"] = None
            for oi, o in enumerate(nn.get("outputs", [])):
                newlinks = []
                for oldlid in (o.get("links") or []):
                    l = sgl.get(oldlid)
                    if not l or l["target_id"] != out_id:
                        continue
                    pname = next((p["name"] for p in sg["outputs"] if oldlid in p.get("linkIds", [])), None)
                    io = next((x for x in node.get("outputs", []) if x["name"] == pname), None)
                    if io:
                        for elid in (io.get("links") or []):
                            el = next((x for x in links if x[0] == elid), None)
                            if el:
                                newlinks.append(next_lid)
                                out_links.append([next_lid, nn["id"], oi, el[3], el[4], "IDENTITY"])
                                for tnode in nodes:
                                    if tnode["id"] == el[3]:
                                        for ti in tnode.get("inputs", []):
                                            if ti.get("link") == elid:
                                                ti["link"] = next_lid
                                next_lid += 1
                o["links"] = newlinks
            clones[sn["id"]] = nn; out_nodes.append(nn)
    expanded_ids = {n["id"] for n in nodes if n["type"] in sgs and n.get("mode") != 4}
    for l in links:
        if l[1] in expanded_ids or l[3] in expanded_ids:
            continue
        out_links.append(l)
    wf2 = dict(wf); wf2["nodes"] = out_nodes; wf2["links"] = out_links
    wf2["definitions"] = {"subgraphs": []}
    return wf2


def set_frame_interp(wf, frame_interp: bool):
    """切换补帧子图参与状态。模板为"无补帧"版（补帧子图 mode=4）。
      False -> mode=4（bypass 透传，CreateVideo 直通 SaveVideo）
      True  -> mode=0（展平参与出片）
    返回被切换的子图实例节点信息，供日志/自检。"""
    sids = set()
    for s in wf.get("definitions", {}).get("subgraphs", []):
        nm = (s.get("name", "") + " " + s.get("id", "")).lower()
        if "interp" in nm or "补帧" in nm or "frame interpolation" in nm:
            sids.add(s["id"])
    changed = []
    for n in wf.get("nodes", []):
        if n["type"] in sids:
            n["mode"] = 0 if frame_interp else 4
            changed.append((n["id"], str(n["type"])[:8], n["mode"]))
    return changed


# ============ 工作流 UI -> API ============
def build_api(wf_path: str, frame_interp: bool = True):
    """把 UI 导出的 workflow.json 转成 ComfyUI /prompt 可提交的 API dict。"""
    wf = json.load(open(wf_path, encoding="utf-8"))
    sw = set_frame_interp(wf, frame_interp)
    wf = flatten_subgraphs(wf)
    nodes = {n["id"]: n for n in wf["nodes"]}
    links = {l[0]: l for l in wf.get("links", [])}
    set_by_name = {}
    for n in nodes.values():
        if n["type"] == "SetNode":
            set_by_name[n.get("widgets_values", [""])[0]] = n

    def resolve(oid, oslot, seen=None):
        if seen is None:
            seen = set()
        if oid in seen:
            raise RuntimeError(f"解析循环: node{oid}")
        seen.add(oid)
        n = nodes[oid]
        t = n["type"]
        if t == "GetNode":
            name = n.get("widgets_values", [""])[0]
            sn = set_by_name.get(name)
            if not sn:
                raise RuntimeError(f"GetNode {name} 无对应 SetNode")
            for inp in sn.get("inputs", []):
                lid = inp.get("link")
                if lid is not None and lid in links:
                    l = links[lid]
                    return resolve(l[1], l[2], seen)
            raise RuntimeError(f"SetNode {name} 无有效输入源")
        if t.startswith("Primitive"):
            wv = n.get("widgets_values", [])
            return ("__literal__", wv[0] if wv else None)
        return (oid, oslot)

    # bypass 节点（mode=4）剔除 + 改接
    bypass = {nid for nid, n in nodes.items() if n.get("mode") == 4}
    bypass_rewire = {}
    for bid in bypass:
        bn = nodes[bid]
        incoming = {}
        for inp in bn.get("inputs", []):
            lid = inp.get("link")
            if lid is not None and lid in links:
                l = links[lid]
                incoming[inp["name"]] = (l[1], l[2])
        for l in wf["links"]:
            if l[1] == bid:
                tgt, tslot = l[3], l[4]
                tnode = nodes.get(tgt)
                if not tnode:
                    continue
                for inp in tnode.get("inputs", []):
                    if inp.get("link") == l[0]:
                        src = next(iter(incoming.values())) if incoming else None
                        if src:
                            bypass_rewire[(str(tgt), inp["name"])] = [str(src[0]), src[1]]

    prompt = {}
    ref_node = noise_node = None
    for nid, n in nodes.items():
        if nid in bypass or n["type"] in VIRTUAL:
            continue
        inputs = {}
        for inp in n.get("inputs", []):
            name, lid = inp["name"], inp.get("link")
            if lid is not None and lid in links:
                l = links[lid]
                rid, rslot = resolve(l[1], l[2])
                inputs[name] = rslot if rid == "__literal__" else [str(rid), rslot]
            rw = bypass_rewire.get((str(nid), name))
            if rw:
                inputs[name] = rw
        wv = n.get("widgets_values")
        if isinstance(wv, list):
            wd = 0
            for inp in n.get("inputs", []):
                if "widget" in inp:
                    if inp["name"] not in inputs and wd < len(wv):
                        inputs[inp["name"]] = wv[wd]
                    wd += 1
        prompt[str(nid)] = {"class_type": n["type"], "inputs": inputs}
        if n["type"] == "MiniMaxH3ReferenceToVideo":
            ref_node = str(nid)
        elif n["type"] == "RandomNoise":
            noise_node = str(nid)

    if not ref_node or not noise_node:
        raise RuntimeError(f"关键节点缺失 ref={ref_node} noise={noise_node}")
    return prompt, ref_node, noise_node, {"switched": sw, "bypass_count": len(bypass)}


# ============ 逐镜注入 ============
def apply_shot(p: dict, ref_node: str, noise_node: str, shot: dict,
               cfg: dict, ref0_node: str = REF0_NODE) -> dict:
    """逐镜注入正文/宽高/帧数/seed/ref 图。ref 顺序按 manifest，串脸风险从源头挡。
    ref0 复用工作流已有 LoadImage(ref0_node)，其余从 9001 起动态新建。"""
    q = copy.deepcopy(p)
    ins = q[ref_node]["inputs"]
    ins["prompt"] = shot["body"]
    ins["width"] = cfg.get("width", 960)
    ins["height"] = cfg.get("height", 544)
    ins["length"] = shot["frames"]
    ins["ref_image_size"] = cfg.get("ref_image_size", "match")
    q[noise_node]["inputs"]["noise_seed"] = shot["seed"]

    for k in list(ins.keys()):
        if k.startswith("ref_images.ref_image_"):
            del ins[k]
    for k, img in enumerate(shot.get("refs", [])):
        if k == 0:
            if ref0_node not in q:
                raise RuntimeError(f"ref0 复用节点 {ref0_node} 不在 API 图中")
            q[ref0_node]["inputs"]["image"] = img
            ins["ref_images.ref_image_0"] = [ref0_node, 0]
        else:
            dyn = f"{9000 + k}"   # k>=1 -> 9001,9002...
            q[dyn] = {"class_type": "LoadImage", "inputs": {"image": img, "upload": "image"}}
            ins[f"ref_images.ref_image_{k}"] = [dyn, 0]
    return q


# ============ 下载与轮询 ============
def find_output(rec):
    for out in rec.get("outputs", {}).values():
        for key in ("gifs", "videos", "images"):
            for f in (out.get(key) or []):
                if f.get("filename", "").lower().endswith((".mp4", ".webm", ".mkv", ".mov")):
                    return f
    return None


def wait_result(pid, timeout=7200):
    t0 = time.time()
    while True:
        if is_cancelled():
            raise BatchCancelled(f"等待 {pid} 时手动停止")
        if time.time() - t0 > timeout:
            raise TimeoutError(f"等待 {pid} 超时")
        hist = api_get(f"/history/{pid}")
        if pid in hist:
            rec = hist[pid]
            st = rec.get("status", {})
            if st.get("status_str") == "error":
                raise RuntimeError(f"执行出错 {pid}: {st.get('messages',[])}")
            f = find_output(rec)
            if f:
                return f
        time.sleep(4)


# ============ 图源校验/同步 ============
def check_ref_images(shots, img_src, img_dir, ref_md5, do_sync=False):
    used = sorted(set(img for s in shots.values() for img in s.get("refs", [])))
    upload_dir = os.path.join(ROOT, "input", "images")   # 页面上传的图落这里，md5 与清单同源
    print("  --- 图源 md5 校验 ---")
    for img in used:
        src = os.path.join(img_src, img)
        if not os.path.exists(src) and os.path.exists(os.path.join(upload_dir, img)):
            src = os.path.join(upload_dir, img)
            print(f"  [图源回落] {img} 不在 img_src，改用 {upload_dir}")
        if not os.path.exists(src):
            raise RuntimeError(f"缺图(源): {os.path.join(img_src, img)}；也不在 {upload_dir}")
        want = ref_md5.get(img) if isinstance(ref_md5, dict) else None
        if isinstance(want, dict):
            want = want.get("md5")
        if want and "请" not in str(want):
            h = hashlib.md5(open(src, "rb").read()).hexdigest()
            if h.lower() != str(want).lower():
                raise RuntimeError(f"{img} 源md5不符: {h} 期望{want}")
        if do_sync:
            os.makedirs(img_dir, exist_ok=True)
            shutil.copy2(src, os.path.join(img_dir, img))
    if do_sync:
        print(f"  --- 已同步 {len(used)} 张图 -> {img_dir} ---")


# ============ 跑前自检 ============
def preflight(cfg: dict, manifest: dict, shots: Dict[int, dict], prompt, ref_node, noise_node,
              root: str = None) -> bool:
    from stage_a.selfcheck import check
    en_md = open(cfg["en_md"], encoding="utf-8").read()
    # A 段已按全片镜数锁定；这里只验"严格递增不重复"，不传 expect_n——
    # 否则 --only 单镜时全文仍是全片镜数，编号连续项会误判 FAIL。
    ok, _ = check(en_md, expect_n=None, verbose=True,
                 zero_slow_motion=cfg.get("zero_slow_motion", True))
    if not ok:
        return False
    # 语义层机检（config.semantic_check.enabled 才跑；默认只报告不阻断）
    from stage_a.semantic_check import check_from_cfg, is_blocking
    sc = cfg.get("semantic_check") or {}
    sok, sres = check_from_cfg(cfg, root or ROOT, en_md, verbose=True)
    if sres and not sok:
        print(f"  [语义机检] 有 {sum(1 for r in sres if not r.ok)} 项 FAIL（回归防线）")
        if is_blocking(sc):
            return False
    # ref md5 校验（从图源）
    check_ref_images(shots, cfg.get("img_src", IMG_SRC), cfg.get("img_dir", IMG_DIR),
                     manifest.get("images", {}), do_sync=False)
    # 逐镜 ref 数一致性 + ref 接线（串脸从源头挡）
    ref_ok = True
    for n, s in shots.items():
        want = len(s.get("pics", [])); got = len(s.get("refs", []))
        if want != got:
            print(f"[FAIL] 镜{n} ref数不符: 正文{want} 清单{got}")
            ref_ok = False
            continue
        q = apply_shot(prompt, ref_node, noise_node, s, cfg, cfg.get("ref0_node", REF0_NODE))
        ins = q[ref_node]["inputs"]
        keys = sorted(k for k in ins if k.startswith("ref_images.ref_image_"))
        expect = sorted(f"ref_images.ref_image_{k}" for k in range(got))
        if keys != expect:
            print(f"[FAIL] 镜{n} ref槽: 期望{expect} 实际{keys}")
            ref_ok = False
    # 角色映射强校验（2026-12-16 角色定义块版 / v3 ref≤3）：
    # 代号都有定义 / 图片存在且 md5 合法 / ref≤3（三人同镜允许、4人拦）/ 过渡镜单ref /
    # 配置与清单两表一致。上限在 role_defs.validate_mapping 写死为 3（MAX_REFS_PER_SHOT）。
    # 仅在配置启用 role_defs 时执行——向后兼容旧 C 代号项目（爵士舞等无此字段）。
    role_ok = True
    if cfg.get("role_defs"):
        try:
            from stage_a.role_defs import RoleDef, validate_mapping
            roles = [RoleDef(name=r["name"], code=r["code"], costume=r.get("costume", ""))
                     for r in cfg["role_defs"]]
            single = cfg.get("single_ref_shots") or []
            vok, verrs = validate_mapping(cfg, manifest, roles, single)
            if not vok:
                role_ok = False
                print("[FAIL] 角色映射强校验未过:")
                for e in verrs:
                    print("   -", e)
        except Exception as e:
            print(f"[WARN] 角色映射强校验跳过: {type(e).__name__}: {e}")

    # class_type 合法性（连 ComfyUI object_info）
    try:
        oi = api_get("/object_info", timeout=30)
        bad_ct = [(nid, d["class_type"]) for nid, d in prompt.items() if d["class_type"] not in oi]
        if bad_ct:
            print(f"[FAIL] 非法节点 class_type: {bad_ct[:5]}")
            return False
    except Exception as e:
        print(f"[WARN] object_info 校验跳过(ComfyUI未连通?): {type(e).__name__}")
    return bool(ok and ref_ok and role_ok)


# ============ seed 计算 ============
def calc_seed(manifest, cfg, n, seed_add=0):
    """优先 manifest.seed[str(n)]；否则 base_seed + n（base+N 公式）。"""
    ms = manifest.get("seed", {})
    if str(n) in ms and not str(n).startswith("_"):
        return int(ms[str(n)]) + seed_add
    base = cfg.get("base_seed")
    if base is not None:
        return int(base) + int(n) + seed_add
    raise RuntimeError(f"镜{n} 无 seed：manifest 未列且 config.base_seed 未填")


def lock_seeds(manifest_path, seeds: Dict[int, int]):
    mf = json.load(open(manifest_path, encoding="utf-8"))
    mf.setdefault("seed", {})
    mf["seed"]["_mode"] = "locked（单镜换seed后写回；默认全程不动）"
    for n, s in seeds.items():
        mf["seed"][str(n)] = s
    json.dump(mf, open(manifest_path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print(f"[lock] 已写回 {len(seeds)} 个 seed 到 manifest.json")


# ============ 主流程 ============
def run(config_path: str, dry_run: bool = False, only: List[int] = None,
        seed_add: int = 0, force: bool = False, lock: bool = True,
        progress_cb=None, frame_interp: bool = None):
    """progress_cb(done, total, phase, note)：给 WebUI 进度条用，命令行不传即可。"""
    from stage_a.pipeline import load_config
    cfg = load_config(config_path)
    set_comfy_port(cfg.get("comfy_port", 8000))
    print(f"ComfyUI = {BASE}", flush=True)
    # 派活包可带镜号范围（写进 config.shot_only）；命令行 --only 优先
    if not only and cfg.get("shot_only"):
        so = cfg["shot_only"]
        if isinstance(so, str):
            so = [x for x in re.findall(r"\d+", so)]
        try:
            only = [int(x) for x in so]
        except Exception:
            raise RuntimeError(f"config.shot_only 格式错误: {so}")
    root = os.path.dirname(os.path.abspath(config_path))
    en_md = cfg.get("en_md")
    if en_md and not os.path.isabs(en_md):
        en_md = os.path.join(root, en_md)
    if not en_md or not os.path.exists(en_md):
        en_md = os.path.join(root, "output", "英文版.md")
    cfg["en_md"] = en_md
    manifest_path = cfg.get("manifest") or os.path.join(root, "manifest.json")
    if not os.path.isabs(manifest_path):
        manifest_path = os.path.join(root, manifest_path)
    manifest = load_config(manifest_path)

    shots = parse_en_md(cfg["en_md"])
    if only:
        shots = {n: s for n, s in shots.items() if n in only}
        print(f"[派活镜号范围] {len(shots)} 镜: {sorted(shots)}", flush=True)

    mframes = manifest.get("frames", {})
    mrefs = manifest.get("shot_refs", {})
    # 过渡镜单 ref：程序侧强制（不是口头建议），开跑时按 single_ref_shots 裁剪，
    # 保证即便人工映射漏裁，实际提交的 ref 也 ≤1，杜绝双世图串脸。
    if cfg.get("single_ref_shots") and cfg.get("role_defs"):
        from stage_a.role_defs import enforce_single_ref
        mrefs, trimmed = enforce_single_ref(mrefs, cfg["single_ref_shots"])
        if trimmed:
            print(f"[过渡镜单ref] 已强制裁剪镜号: {trimmed}", flush=True)
    for n, s in shots.items():
        s["seed"] = calc_seed(manifest, cfg, n, seed_add)
        s["frames"] = mframes.get(str(n), mframes.get("_default", 107))
        s["refs"] = mrefs.get(str(n), mrefs.get(n, []))

    # 补帧：Web 界面本次选择（frame_interp 参数）优先；未传则退回配置值。
    # Web 已在 start 时把选择写回配置，这里再显式接收一层，双保险防止残留 true 顶掉界面选择。
    if frame_interp is None:
        frame_interp = bool(cfg.get("frame_interp", True))
    else:
        frame_interp = bool(frame_interp)
        cfg["frame_interp"] = frame_interp
    print("=" * 70)
    print(f"阶段 B 批量 | {len(shots)} 镜 | 补帧={'开' if frame_interp else '关'} "
          f"| seed偏移={seed_add} | 强制覆盖={force}")
    print("=" * 70)
    p, ref_node, noise_node, meta = build_api(cfg.get("wf", WF), frame_interp)
    print(f"API 节点数={len(p)} ref_node=#{ref_node} noise_node=#{noise_node} "
          f"补帧切换={meta['switched']}")

    if not preflight(cfg, manifest, shots, p, ref_node, noise_node, root=root):
        raise SystemExit("跑前自检未过，中止")

    if seed_add and lock and not dry_run:
        lock_seeds(manifest_path, {n: s["seed"] for n, s in shots.items()})

    if dry_run:
        print("[dry-run] 自检通过，未提交。确认后去掉 --dry-run 开跑。")
        return

    total_shots = len(shots)
    if progress_cb:
        progress_cb(0, total_shots, "跑前自检通过", "准备提交")
    outdir = cfg.get("outdir", OUTDIR)
    img_src = cfg.get("img_src", IMG_SRC)
    img_dir = cfg.get("img_dir", IMG_DIR)
    check_ref_images(shots, img_src, img_dir, manifest.get("images", {}), do_sync=True)
    os.makedirs(outdir, exist_ok=True)

    for idx, (n, s) in enumerate(shots.items(), 1):
        if is_cancelled():
            raise BatchCancelled(f"第 {idx} 镜提交前手动停止")
        dst = os.path.join(outdir, f"分镜{n:03d}.mp4")
        if progress_cb:
            progress_cb(idx - 1, total_shots, f"镜{n:03d} 生成中", os.path.basename(dst))
        if os.path.exists(dst) and os.path.getsize(dst) > 100000 and not force:
            print(f"[镜{n:03d}] 已存在，跳过", flush=True)
            if progress_cb:
                progress_cb(idx, total_shots, f"镜{n:03d} 已存在跳过", os.path.basename(dst))
            continue
        q = apply_shot(p, ref_node, noise_node, s, cfg, cfg.get("ref0_node", REF0_NODE))
        r = api_post("/prompt", {"prompt": q, "client_id": CLI})
        pid = r["prompt_id"]
        print(f"[镜{n:03d} {s['frames']}帧 seed={s['seed']} {len(s['refs'])}ref] 提交 {pid}", flush=True)
        f = wait_result(pid)
        qs = urllib.parse.urlencode({"filename": f["filename"],
                                     "subfolder": f.get("subfolder", ""),
                                     "type": f.get("type", "output")})
        with urllib.request.urlopen(BASE + "/view?" + qs, timeout=180) as resp, \
             open(dst, "wb") as out:
            shutil.copyfileobj(resp, out)
        print(f"  ✓ -> {dst}", flush=True)
        if progress_cb:
            progress_cb(idx, total_shots, f"镜{n:03d} 完成", os.path.basename(dst))
    if progress_cb:
        progress_cb(total_shots, total_shots, "全部完成", outdir)


def pending_shots(config_path, only=None):
    """当前配置下未完成的镜号列表与总镜数（成片缺失或 <100KB 视为未完成）。

    与 run() 用同一套 en_md/outdir 解析，供「继续剩余镜」直接复用；不覆盖任何成片。
    only : 可选，限定只在给定镜号集合内算剩余（Web「继续剩余」尊重用户自定义镜号）。
    """
    from stage_a.pipeline import load_config
    cfg = load_config(config_path)
    root = os.path.dirname(os.path.abspath(config_path))
    en_md = cfg.get("en_md")
    if en_md and not os.path.isabs(en_md):
        en_md = os.path.join(root, en_md)
    if not en_md or not os.path.exists(en_md):
        en_md = os.path.join(root, "output", "英文版.md")
    shots = parse_en_md(en_md)
    if only:
        only_set = {int(x) for x in only}
        shots = {n: s for n, s in shots.items() if n in only_set}
    outdir = cfg.get("outdir", OUTDIR)
    pending = []
    for n in sorted(shots):
        dst = os.path.join(outdir, f"分镜{n:03d}.mp4")
        if not (os.path.exists(dst) and os.path.getsize(dst) > 100000):
            pending.append(n)
    return pending, len(shots)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=os.path.join(ROOT, "config.json"))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--only", type=int, nargs="*")
    ap.add_argument("--seed-add", type=int, default=0,
                    help="单镜换seed偏移（A/B验证卡通镜；换后写回manifest锁定；默认0不动）")
    ap.add_argument("--force", action="store_true", help="覆盖已存在成片")
    ap.add_argument("--no-lock", action="store_true", help="换seed后不写回manifest")
    args = ap.parse_args()
    run(args.config, dry_run=args.dry_run, only=args.only,
        seed_add=args.seed_add, force=args.force, lock=not args.no_lock)
