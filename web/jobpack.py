# -*- coding: utf-8 -*-
"""
web/jobpack.py —— 派活包（导出 / 导入）

目的：把「出片所需的全部数据」打成一个 zip，另一台机子导入后自动落位到对应位置，
只重映射机器相关的路径/端口，锁定参数（seed/帧数/ref/提示词）一字不动，
因此两台机子同镜号出同样的片。

包内结构（平铺 + job.json 记录每个文件的角色与落位规则）：
    job.json
    <项目名>_config.json
    <项目名>_manifest.json
    英文版_<项目名>.md
    images/<ref 文件名>
    workflow/<workflow 文件名>.json

B 段只读 config / manifest / 英文版 md / ref 图 / workflow UI json，
不依赖 llama、A 段与中文版，所以派入方无需再跑翻译。
"""
from __future__ import annotations
import os
import re
import io
import json
import time
import shutil
import hashlib
import zipfile
import socket
import contextlib
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FORMAT = "h3job/1"
JOB_DIR = os.path.join(ROOT, "output", "派活包")
CORE_FILES = ["stage_a/selfcheck.py", "stage_a/assembler.py", "stage_a/pipeline.py",
             "stage_b/batch_engine.py", "web/app.py", "web/jobpack.py"]

# 决定画面一致性的字段：导入时一律不重映射，并在 job.json 里留档比对
LOCKED_KEYS = ["base_seed", "seed_mode", "width", "height", "upscale", "frame_interp",
               "ref0_node", "ref_image_size", "zero_slow_motion", "style_profile",
               "defs", "retentions", "voice", "who", "para_sound", "shot_refs", "rules"]


def _md5(data):
    return hashlib.md5(data).hexdigest() if isinstance(data, bytes) else hashlib.md5(open(data, "rb").read()).hexdigest()


def fingerprint(root=ROOT):
    """流水线代码指纹：核心文件拼接后取前16位，用于导入时提示版本漂移。"""
    h = hashlib.md5()
    for rel in CORE_FILES:
        p = os.path.join(root, rel)
        if os.path.exists(p):
            h.update(_md5(p).encode())
    return h.hexdigest()[:16]


def _abs(p):
    return p if os.path.isabs(p) else os.path.join(ROOT, p)


def parse_range(s, all_nums):
    """解析 '1-10' / '1,3,5-8'，返回实际命中的镜号列表；空=全部(None)。"""
    if not s or not str(s).strip():
        return None
    want = set()
    for part in re.split(r"[,，]", str(s)):
        part = part.strip()
        if not part:
            continue
        m = re.match(r"^(\d+)\s*[-~－—]\s*(\d+)$", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if a > b:
                a, b = b, a
            want.update(range(a, b + 1))
        elif part.isdigit():
            want.add(int(part))
        else:
            raise ValueError(f"镜号范围无法解析: {part}")
    hit = [n for n in all_nums if n in want]
    if not hit:
        raise ValueError(f"镜号范围与英文版无交集（英文版镜号 {all_nums[:5]}…）")
    return hit


def shot_numbers(en_path):
    t = open(en_path, encoding="utf-8").read()
    return [int(x) for x in re.findall(r"^## 镜头 (\d+)", t, re.M)]


def _probe_comfy_input(cfg_hint=""):
    """自动探测本机 ComfyUI 读图目录（LoadImage 节点从 ComfyUI/input 取图）。"""
    cands = []
    if cfg_hint and os.path.isdir(cfg_hint):
        cands.append(cfg_hint)
    base = json.load(open(os.path.join(ROOT, "config.json"), encoding="utf-8")) \
        if os.path.exists(os.path.join(ROOT, "config.json")) else {}
    hint = base.get("img_dir")
    if hint and os.path.isdir(hint):
        cands.append(hint)
    for d in "CDEFG":
        cands.append(f"{d}:\\ComfyUI\\input")
        cands.append(f"{d}:\\ComfyUI\\ComfyUI\\input")
    for c in cands:
        if os.path.isdir(c):
            return os.path.normpath(c)
    return ""


def export_job(config_path, shot_range="", include_workflow=True, include_images=True, log=print):
    """按当前配置打派活包，返回 {ok, file, size, job}。"""
    cfg = json.load(open(config_path, encoding="utf-8"))
    project = cfg.get("project_name") or os.path.basename(config_path).replace("_config.json", "")
    mp = _abs(cfg.get("manifest") or os.path.join(ROOT, "manifest.json"))
    mf = json.load(open(mp, encoding="utf-8")) if os.path.exists(mp) else {"images": {}, "shot_refs": {}}

    en = cfg.get("en_md")
    enp = _abs(en) if en else os.path.join(ROOT, "output", "英文版.md")
    if not os.path.exists(enp):
        alt = os.path.join(ROOT, "output", "英文版.md")
        if os.path.exists(alt):
            enp = alt
    if not os.path.exists(enp):
        raise RuntimeError(f"英文版不存在: {enp}")
    nums = shot_numbers(enp)
    if not nums:
        raise RuntimeError("英文版里没有 '## 镜头 N' 段落，先跑阶段 A")
    shot_list = parse_range(shot_range, nums)

    wfp = _abs(cfg.get("wf")) if cfg.get("wf") else ""
    entries = []          # (arcname, abs_path, role)
    files = {}            # arcname -> md5
    entries.append((os.path.basename(config_path), os.path.abspath(config_path), "config"))
    entries.append((os.path.basename(mp), os.path.abspath(mp), "manifest"))
    entries.append((os.path.basename(enp), os.path.abspath(enp), "english"))

    # ref 图实体：从图源取，按 manifest md5 校验（只带 shot_refs 实际用到的）
    used = sorted({img for refs in (mf.get("shot_refs") or {}).values() for img in (refs or [])})
    if not used:
        used = sorted((mf.get("images") or {}).keys())
    img_src = _abs(cfg.get("img_src") or "")
    upload_dir = os.path.join(ROOT, "input", "images")   # 页面上传的图落这里，md5 与清单同源
    image_meta = {}
    for img in used:
        base = os.path.basename(img)
        src = os.path.join(img_src, base)
        if not os.path.exists(src) and os.path.exists(os.path.join(upload_dir, base)):
            src = os.path.join(upload_dir, base)
        if not os.path.exists(src):
            raise RuntimeError(f"缺 ref 图(源): {img_src}\\{base}，也不在 {upload_dir}；先确认 img_src 或重新上传")
        want = (mf.get("images", {}).get(base) or {}).get("md5")
        got = _md5(src)
        if want and str(want).lower() != got.lower():
            raise RuntimeError(f"{img} 源 md5 不符: {got} 期望 {want}")
        image_meta[base] = {"md5": got,
                           "name": (mf.get("images", {}).get(base) or {}).get("name"),
                           "source": "img_src" if src.startswith(img_src) else "input/images"}
        if include_images:
            entries.append(("images/" + base, src, "image"))
    if include_workflow:
        if not wfp or not os.path.exists(wfp):
            raise RuntimeError(f"工作流 json 不存在: {wfp or cfg.get('wf')}")
        entries.append(("workflow/" + os.path.basename(wfp), wfp, "workflow"))

    for arc, p, _ in entries:
        files[arc] = _md5(p)

    job = {
        "format": FORMAT,
        "project_name": project,
        "created": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source_host": socket.gethostname(),
        "pipeline_fp": fingerprint(),
        "config_file": os.path.basename(config_path),
        "manifest_file": os.path.basename(mp),
        "en_file": os.path.basename(enp),
        "workflow_file": os.path.basename(wfp) if (include_workflow and wfp) else None,
        "shot_count": len(nums),
        "shot_list": shot_list,
        "shot_range": str(shot_range or "").strip() or None,
        "comfy_port": cfg.get("comfy_port", 8000),
        "images": image_meta,
        "files": files,
        "locked_params": {k: cfg.get(k) for k in LOCKED_KEYS if k in cfg},
        "roles": {arc: role for arc, _, role in entries},
        "notes": "英文版为整份全片；仅派部分镜时由 shot_list 写进 config.shot_only。",
    }
    # 导出时把英文版机检结果留档，派入方自检会同样判 FAIL，避免派过去才发现
    try:
        from stage_a.selfcheck import check
        sc_ok, sc_res = check(open(enp, encoding="utf-8").read(), expect_n=None,
                              verbose=False, zero_slow_motion=cfg.get("zero_slow_motion", True))
        job["english_selfcheck"] = {"ok": sc_ok,
                                   "fails": [r.name for r in sc_res if not r.ok]}
        if not sc_ok:
            log(f"警告: 英文版机检未全绿（{', '.join(job['english_selfcheck']['fails'])}），"
                "派活前建议先重跑阶段 A")
    except Exception as e:
        job["english_selfcheck"] = {"ok": None, "error": str(e)}
    os.makedirs(JOB_DIR, exist_ok=True)
    fname = f"{project}_派活_{datetime.now():%Y%m%d_%H%M%S}.zip"
    fpath = os.path.join(JOB_DIR, fname)
    with zipfile.ZipFile(fpath, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("job.json", json.dumps(job, ensure_ascii=False, indent=2))
        for arc, p, _ in entries:
            z.write(p, arc)
    size = os.path.getsize(fpath)
    log(f"派活包已生成: {fname}（{size/1048576:.1f} MB，{len(nums)}镜，"
        f"派活镜{len(shot_list) if shot_list else len(nums)}，{len(image_meta)}张ref图）")
    return {"ok": True, "file": fname, "path": fpath, "size": size, "job": job}


def _unique_name(path):
    """同名不覆盖：自动加 _派入2/_派入3 后缀；后缀插在 _config/_manifest 之前以保证能被配置列表识别。"""
    if not os.path.exists(path):
        return path, False
    d, b = os.path.dirname(path), os.path.basename(path)
    stem, ext = os.path.splitext(b)
    kind = ""
    for k in ("_config", "_manifest"):
        if stem.endswith(k):
            kind, stem = k, stem[:-len(k)]
            break
    i = 2
    while True:
        cand = f"{stem}_派入{i}{kind}{ext}"
        p = os.path.join(d, cand)
        if not os.path.exists(p):
            return p, True
        i += 1


def import_job(zip_bytes, opts=None, log=print):
    """导入派活包：校验 → 落位 → 只重映射机器字段 → B 段等价 dry-run 自检。"""
    opts = opts or {}
    result = {"ok": False, "placed": [], "remap": {}, "warnings": [], "selfcheck": {}}
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as z:
        names = z.namelist()
        if "job.json" not in names:
            return {"ok": False, "error": "包内缺 job.json，不是有效派活包"}
        job = json.loads(z.read("job.json").decode("utf-8"))
        if job.get("format") != FORMAT:
            return {"ok": False, "error": f"派活包格式不符: {job.get('format')}（期望 {FORMAT}）"}
        result["job"] = job
        # md5 全量校验
        for arc, want in (job.get("files") or {}).items():
            if arc not in names:
                return {"ok": False, "error": f"包内缺文件: {arc}"}
            got = _md5(z.read(arc))
            if got.lower() != str(want).lower():
                return {"ok": False, "error": f"文件 md5 不符: {arc}（可能被改动/传输出错）"}
        data = {n: z.read(n) for n in names if n != "job.json"}

    esc = job.get("english_selfcheck") or {}
    if esc.get("ok") is False:
        result["warnings"].append(
            f"源机英文版机检未全绿：{', '.join(esc.get('fails') or [])}；派入后跑前自检同样会 FAIL，"
            "建议源机重跑阶段 A 再导出（或点第5步「机检」确认）")

    fp_local = fingerprint()
    if fp_local != job.get("pipeline_fp"):
        result["warnings"].append(
            f"流水线代码指纹不一致（源机 {job.get('pipeline_fp')} / 本机 {fp_local}）；"
            "建议两边部署同一套 autobatch 代码，否则同 seed 也可能出不同片")
    project = job["project_name"]
    result["project"] = project

    # ---- 落位（同名自动加后缀，不覆盖本机在跑的项目）----
    cfg_name = job["config_file"]
    mf_name = job["manifest_file"]
    en_name = job["en_file"]
    cfgp, suffixed = _unique_name(os.path.join(ROOT, cfg_name))
    if suffixed:
        result["warnings"].append(f"同名配置已存在，改用 {os.path.basename(cfgp)}（原配置未动）")
        mfp = os.path.join(ROOT, os.path.basename(cfgp).replace("_config.json", "_manifest.json"))
        enp = os.path.join(ROOT, "output", "英文版_" + os.path.basename(cfgp).replace("_config.json", "") + ".md")
    else:
        mfp, enp = os.path.join(ROOT, mf_name), os.path.join(ROOT, "output", en_name)
    mfp, s2 = _unique_name(mfp)
    enp, s3 = _unique_name(enp)
    if s2 or s3:
        result["warnings"].append("清单/英文版同名，已自动加后缀避免覆盖")

    def _put(path, arc, role):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data[arc])
        result["placed"].append({"role": role, "path": path, "bytes": len(data[arc])})

    _put(cfgp, cfg_name, "config")
    _put(mfp, mf_name, "manifest")
    _put(enp, en_name, "english")

    # 图片实体 -> 独立目录，不依赖目标机已有素材库
    imgdir = os.path.join(ROOT, "input", "job_images", project)
    os.makedirs(imgdir, exist_ok=True)
    for arc, role in (job.get("roles") or {}).items():
        if role == "image":
            _put(os.path.join(imgdir, os.path.basename(arc)), arc, "image")
    if not (job.get("images") or {}):
        result["warnings"].append("包内无 ref 图，派入方需自行保证图源一致")

    # 工作流 json -> 本地 workflows 备份目录（API 直接提交 prompt dict，不需要 ComfyUI 里存该文件）
    wf_dst = ""
    if job.get("workflow_file"):
        arc = "workflow/" + job["workflow_file"]
        if arc in data:
            wf_dst = os.path.join(ROOT, "input", "workflows", job["workflow_file"])
            _put(wf_dst, arc, "workflow")

    # ---- 只重映射机器相关字段 ----
    cfg = json.load(open(cfgp, encoding="utf-8"))
    before = {k: cfg.get(k) for k in ("wf", "img_src", "img_dir", "outdir", "en_md", "manifest", "comfy_port")}
    if wf_dst:
        cfg["wf"] = wf_dst
    cfg["img_src"] = imgdir
    probed = _probe_comfy_input(str(opts.get("img_dir") or "").strip())
    if probed:
        cfg["img_dir"] = probed
    else:
        result["warnings"].append("未探测到本机 ComfyUI\\input 目录；导入时请填「ComfyUI 读图目录」，否则 LoadImage 读不到 ref 图")
    cfg["en_md"] = os.path.relpath(enp, ROOT).replace("\\", "/")
    cfg["manifest"] = os.path.basename(mfp)
    cfg["comfy_port"] = int(opts.get("comfy_port") or job.get("comfy_port") or 8000)
    outdir = str(opts.get("outdir") or "").strip().strip('"').strip()
    if not outdir:
        base_cfg = json.load(open(os.path.join(ROOT, "config.json"), encoding="utf-8")) \
            if os.path.exists(os.path.join(ROOT, "config.json")) else {}
        hint = base_cfg.get("outdir") or ""
        drive = os.path.splitdrive(hint)[0]
        outdir = os.path.join(drive + os.sep + "video_output", project + "_派入") if drive and os.path.isdir(drive + os.sep) \
            else os.path.join(ROOT, "output", "派入成片", project)
    outdir = os.path.normpath(re.sub(r"[\\/]+", r"\\", outdir))
    try:
        os.makedirs(outdir, exist_ok=True)
        probe = os.path.join(outdir, ".autobatch_write_test")
        open(probe, "w").close()
        os.remove(probe)
    except Exception as e:
        return {"ok": False, "error": f"成片目录不可写: {outdir} ({e})", **result}
    cfg["outdir"] = outdir
    if job.get("shot_list"):
        cfg["shot_only"] = job["shot_list"]
    else:
        cfg.pop("shot_only", None)
    cfg["_job_imported"] = {"from": job.get("source_host"), "created": job.get("created"),
                            "package_fp": job.get("pipeline_fp"), "shot_list": job.get("shot_list")}
    json.dump(cfg, open(cfgp, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    after = {k: cfg.get(k) for k in before}
    result["remap"] = {k: {"from": before[k], "to": after[k]} for k in before if before[k] != after[k]}
    result["config"] = os.path.basename(cfgp)
    result["manifest"] = os.path.basename(mfp)
    result["english"] = os.path.basename(enp)
    result["outdir"] = outdir
    result["shot_only"] = job.get("shot_list")

    # 锁定参数与 job.json 留档比对（防手工篡改）
    for k, v in (job.get("locked_params") or {}).items():
        if cfg.get(k) != v:
            result["warnings"].append(f"锁定参数 {k} 与包内留档不一致（本机 {str(cfg.get(k))[:60]}）")

    # ---- B 段等价 dry-run 自检（不提交、不烧显卡）----
    buf = io.StringIO()
    try:
        from stage_b.batch_engine import run
        with contextlib.redirect_stdout(buf):
            run(cfgp, dry_run=True)
        result["selfcheck"] = {"ok": True, "log": buf.getvalue()[-3000:]}
    except BaseException as e:
        result["selfcheck"] = {"ok": False, "error": f"{type(e).__name__}: {e}",
                               "log": buf.getvalue()[-3000:]}
        result["warnings"].append("跑前自检未过，先修好再点开始批量生成")

    result["ok"] = True
    log(f"派活包已导入: {os.path.basename(cfgp)}（{job['shot_count']}镜 / "
        f"{len(job.get('shot_list') or [])}派活镜 / {len(job.get('images') or {})}张图）"
        f" · 自检{'通过' if result['selfcheck'].get('ok') else '未过'}")
    return result
