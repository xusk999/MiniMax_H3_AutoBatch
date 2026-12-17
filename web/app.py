# -*- coding: utf-8 -*-
"""
web/app.py —— 本地网页界面（两阶段操作台）

跑法：python web/app.py，浏览器开 http://127.0.0.1:5000

零第三方依赖版（2026-12-15）：本机 Python 无 flask 且离线装不了，改用标准库
http.server.ThreadingHTTPServer 实现同一套 /api 接口，页面 templates/index.html 不变。
支持在页面顶部切换 config.json / config_试跑5镜.json；保存配置为“合并写回”，
不会再把 defs/retentions/shot_refs 等界面未展示字段整份覆盖掉。
"""
from __future__ import annotations
import os
import sys
import json
import glob
import threading
import subprocess
import hashlib
import time
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
# 既支持 python web/app.py 脚本直跑，也支持 import web.app
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import jobpack

STATE = {"stage_a": "idle", "stage_b": "idle", "log": [],
         "llama": "stopped", "vram_ok": False, "config": "config.json",
         "stage_a_log_offset": 0, "stage_a_start_ts": None,
         "stage_a_elapsed_final": 0, "stage_a_total": 0, "stage_a_done_count": 0,
         "stage_b_start_ts": None, "stage_b_elapsed_final": 0,
         "stage_b_progress": {"done": 0, "total": 0, "phase": "未开始", "note": "", "pct": 0, "elapsed": 0}}

# 控制台重启后恢复上次选中的配置，避免默默回到 config.json 跑错项目
_LAST_CFG = os.path.join(ROOT, "output", ".last_config")
if os.path.exists(_LAST_CFG):
    try:
        _n = os.path.basename(open(_LAST_CFG, encoding="utf-8").read().strip())
        if _n and os.path.exists(os.path.join(ROOT, _n)):
            STATE["config"] = _n
    except Exception:
        pass


def _save_last_config():
    try:
        os.makedirs(os.path.dirname(_LAST_CFG), exist_ok=True)
        open(_LAST_CFG, "w", encoding="utf-8").write(_active_config_name())
    except Exception:
        pass


def _b_progress_cb(done, total, phase, note=""):
    """batch_engine 逐镜回调 -> WebUI 进度条。"""
    ts = STATE.get("stage_b_start_ts")
    STATE["stage_b_progress"] = {
        "done": done, "total": total, "phase": phase, "note": note,
        "pct": int(100 * done / total) if total else 0,
        "elapsed": int(time.time() - ts) if ts else 0}
    log(f"[B {done}/{total}] {phase} {note}")
STATE_LOCK = threading.Lock()


def log(msg):
    line = f"[{datetime.now():%H:%M:%S}] {msg}"
    with STATE_LOCK:
        STATE["log"].append(line)
    print(line, flush=True)


def _active_config_name():
    return os.path.basename(STATE.get("config") or "config.json")


def _active_config_path():
    return os.path.join(ROOT, _active_config_name())


def _load_active_cfg():
    p = _active_config_path()
    return json.load(open(p, encoding="utf-8")) if os.path.exists(p) else {}


def _en_md_path():
    """当前配置对应的英文版文件；未指定或指定的文件还不存在时回落到默认 output/英文版.md。"""
    en = _load_active_cfg().get("en_md")
    if en and not os.path.isabs(en):
        en = os.path.join(ROOT, en)
    default = os.path.join(ROOT, "output", "英文版.md")
    if en and os.path.exists(en):
        return en
    return default


def _manifest_path():
    """当前配置对应的图片清单；未指定 manifest 时默认根目录 manifest.json。"""
    m = _load_active_cfg().get("manifest")
    if m and not os.path.isabs(m):
        m = os.path.join(ROOT, m)
    return m or os.path.join(ROOT, "manifest.json")


def _stage_a_progress():
    """从 logs/stage_a.log 本次运行的增量推算进度，不侵入 pipeline 代码。"""
    lp = os.path.join(ROOT, "logs", "stage_a.log")
    off = int(STATE.get("stage_a_log_offset") or 0)
    txt = ""
    if os.path.exists(lp):
        try:
            with open(lp, "rb") as f:
                f.seek(off)
                txt = f.read().decode("utf-8", "replace")
        except Exception:
            txt = ""
    total = int(STATE.get("stage_a_total") or 0)
    m = re.search(r"解析\s+(\d+)\s+镜", txt)
    if m:
        total = int(m.group(1))
        STATE["stage_a_total"] = total
    done = len(re.findall(r"\[镜\d+\]\s+(?:OK|FAIL)", txt))
    STATE["stage_a_done_count"] = done
    phase, pct = "准备中", 3
    if "解析" in txt:
        phase, pct = "解析完成", 10
    if done:
        phase = "翻译中"
        pct = min(80, 10 + int(70 * done / total)) if total else 30
    if "翻译完成" in txt:
        phase, pct = "组装中", 85
    if "英文版已落盘" in txt:
        phase, pct = "落盘完成", 90
    if "自检:" in txt:
        phase, pct = "自检中", 96
    if "阶段 A 完成" in txt:
        phase, pct = "完成", 100
    st = STATE.get("stage_a")
    if st == "done":
        phase, pct = "完成", 100
    elif st == "fail":
        phase, pct = "失败", 100
    elif st == "idle":
        # 未开跑时不读历史日志增量，避免 "786/108镜" 这类累计误显
        phase, pct, total, done, elapsed = "未开始", 0, 0, 0, 0
    ts = STATE.get("stage_a_start_ts")
    if st != "idle":
        elapsed = int(STATE.get("stage_a_elapsed_final") or 0)
    if st == "running" and ts:
        elapsed = int(time.time() - ts)
    note = f"{phase} · {done}/{total}镜" if total else phase
    return {"pct": pct, "phase": phase, "total": total, "done": done,
            "elapsed": elapsed, "note": note}


_EN_READY = {"path": "", "mtime": 0, "ok": False}


def _parse_only_spec(raw):
    """把选镜规格解析成升序镜号列表：支持 '4,6,16' / '1-30' / '4, 6, 20-25' 混合。

    与派活 web/jobpack.parse_range、前端 parseOnly 口径一致；空/非法返回 None(=全片)。
    """
    if isinstance(raw, (list, tuple)):
        nums = [int(x) for x in raw if str(x).strip().isdigit()]
        return sorted(set(n for n in nums if n > 0)) or None
    if not isinstance(raw, str) or not raw.strip():
        return None
    want = set()
    for part in re.split(r"[,，\s]+", raw.strip()):
        if not part:
            continue
        m = re.match(r"^(\d+)\s*[-~—－]\s*(\d+)$", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if a > b:
                a, b = b, a
            want.update(range(a, b + 1))
        elif part.isdigit():
            want.add(int(part))
        else:
            return None
    return sorted(n for n in want if n > 0) or None


def _en_ready():
    """英文版存在且 15 项机检全绿 → 允许直接开 B 段。

    控制台重启后 STATE.stage_a 会回到 idle，派入的配置也没跑过 A 段；
    这两类情况只要英文版本身合格就不该被按钮拦住。按 mtime 缓存。
    """
    p = _en_md_path()
    if not os.path.exists(p):
        return False
    try:
        mt = os.path.getmtime(p)
        if _EN_READY["path"] == p and _EN_READY["mtime"] == mt:
            return _EN_READY["ok"]
        from stage_a.selfcheck import check
        cfg = _load_active_cfg()
        ok, _ = check(open(p, encoding="utf-8").read(), expect_n=None, verbose=False,
                      zero_slow_motion=cfg.get("zero_slow_motion", True))
        _EN_READY.update({"path": p, "mtime": mt, "ok": ok})
        return ok
    except Exception:
        return False


def _list_configs():
    paths = glob.glob(os.path.join(ROOT, "config*.json")) + glob.glob(os.path.join(ROOT, "*_config.json"))
    names = []
    for p in paths:
        b = os.path.basename(p)
        if ".bak" in b:
            continue
        if b not in names:
            names.append(b)
    names.sort(key=lambda x: (x != "config.json", x))
    return names


def _apply_mapping_text(text):
    """映射文本唯一落盘链路（3b 人工覆盖 与 3a 角色矩阵 共用）。

    parse_manual_map -> manifest.shot_refs(真源) -> config.shot_refs(派生)
    -> validate_mapping 强校验。不新增第二套写盘逻辑。

    2026-12-17：过渡镜单 ref 特殊处理已整体移除——所有镜一视同仁，
    不再按 @single 裁剪、不再写 config.single_ref_shots。变身镜（如白浅→素素）
    本就需要前后两张 ref 同镜，强制单 ref 反而破坏正确表现。
    """
    cfg = _load_active_cfg()
    cp, mp = _active_config_path(), _manifest_path()
    mf = json.load(open(mp, encoding="utf-8")) if os.path.exists(mp) else {"images": {}, "shot_refs": {}}
    try:
        from stage_a.role_defs import (
            parse_manual_map, sync_shot_refs, validate_mapping, RoleDef)
        saved = cfg.get("role_defs") or []
        roles = [RoleDef(name=r["name"], code=r["code"], costume=r.get("costume", ""),
                         aliases=r.get("aliases", []) or []) for r in saved]
        if not roles:
            return {"ok": False, "error": "配置尚无 role_defs，请先点「生成角色映射」"}
        sheet, errs, _ignored_single = parse_manual_map(text, roles, mf)
        if errs:
            return {"ok": False, "error": "映射文本有误", "errors": errs}
        mf["shot_refs"] = sheet
        cfg_refs, w2 = sync_shot_refs(cfg, mf, roles)
        cfg["shot_refs"] = cfg_refs
        cfg.pop("single_ref_shots", None)
        json.dump(cfg, open(cp, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
        json.dump(mf, open(mp, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
        valid, verrs = validate_mapping(cfg, mf, roles, [])
        log(f"角色映射已落盘: {len(sheet)}镜，强校验{'通过' if valid else '未过'}")
        return {"ok": True, "shots": len(sheet), "valid": valid,
                "errors": verrs, "warnings": w2}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def _parse_multipart(ctype, body):
    """用标准库 email 解析 multipart/form-data，返回 (fields, files)。"""
    from email.parser import BytesParser
    from email.policy import HTTP
    msg = BytesParser(policy=HTTP).parsebytes(
        b"Content-Type: " + ctype.encode("utf-8", "replace") +
        b"\r\nMIME-Version: 1.0\r\n\r\n" + body)
    fields, files = {}, {}
    if not msg.is_multipart():
        return fields, files
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if filename:
            files[name] = (filename, payload)
        elif name:
            fields[name] = payload.decode("utf-8", "replace")
    return fields, files


class Handler(BaseHTTPRequestHandler):
    server_version = "AutobatchWeb/1.1"

    def log_message(self, fmt, *args):
        pass  # 安静运行，日志进 STATE

    # ---------- 基础工具 ----------
    def _send_json(self, obj, status=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_binary(self, payload, ctype, filename=None):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        if filename:
            # http.server 的 header 走 latin-1，中文名必须走 RFC 5987 filename*
            from urllib.parse import quote
            m = re.search(r"(\d{8}_\d{6})\.zip$", filename)
            ascii_name = f"job_{m.group(1)}.zip" if m else "job_package.zip"
            self.send_header("Content-Disposition",
                             f'attachment; filename="{ascii_name}"; '
                             f"filename*=UTF-8''{quote(filename)}")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _send_html(self, html):
        data = html.encode("utf-8") if isinstance(html, str) else html
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n > 0 else b""

    def _json_body(self):
        raw = self._body()
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    # ---------- 路由 ----------
    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def _dispatch(self, method):
        try:
            u = urlparse(self.path)
            path, qs = u.path, parse_qs(u.query)

            if method == "GET" and path in ("/", "/index.html"):
                p = os.path.join(ROOT, "templates", "index.html")
                return self._send_html(open(p, "rb").read())

            if method == "GET" and path == "/api/state":
                with STATE_LOCK:
                    snap = dict(STATE)
                    snap["log"] = list(STATE["log"])
                snap["progress"] = _stage_a_progress()
                bp = dict(STATE.get("stage_b_progress") or {})
                if STATE.get("stage_b") == "running" and STATE.get("stage_b_start_ts"):
                    bp["elapsed"] = int(time.time() - STATE["stage_b_start_ts"])
                snap["bprogress"] = bp
                snap["job_imported"] = bool(_load_active_cfg().get("_job_imported"))
                snap["input_md"] = _load_active_cfg().get("input_md", "")
                try:
                    from stage_a.role_matrix import std_status
                    snap["std_active"], snap["std_reason"] = std_status(_load_active_cfg(), ROOT)
                except Exception as e:
                    snap["std_active"], snap["std_reason"] = False, f"判定失败: {e}"
                snap["en_ready"] = _en_ready()
                # 控制台重启/切换配置后，英文版已合格就不该再拦住第6步按钮
                if snap["stage_a"] == "idle" and snap["en_ready"]:
                    snap["stage_a"] = "done"
                return self._send_json(snap)

            if method == "GET" and path == "/api/configs":
                return self._send_json({"configs": _list_configs(),
                                        "current": _active_config_name()})

            if method == "POST" and path == "/api/select_config":
                data = self._json_body()
                name = os.path.basename(data.get("file", ""))
                if name not in _list_configs():
                    return self._send_json({"ok": False, "error": f"未知配置: {name}"})
                STATE["config"] = name
                STATE["stage_a"] = "idle"
                STATE["stage_b"] = "idle"
                _save_last_config()
                log(f"切换配置: {name}")
                return self._send_json({"ok": True, "current": name})

            if path == "/api/config":
                if method == "GET":
                    fname = os.path.basename((qs.get("file") or [_active_config_name()])[0])
                    p = os.path.join(ROOT, fname)
                    cfg = json.load(open(p, encoding="utf-8")) if os.path.exists(p) else {}
                    return self._send_json(cfg)
                data = self._json_body()
                fname = os.path.basename(data.pop("_file", None) or _active_config_name())
                p = os.path.join(ROOT, fname)
                old = json.load(open(p, encoding="utf-8")) if os.path.exists(p) else {}
                # 合并而非整份覆盖：保住 defs/retentions/shot_refs 等界面未展示的字段
                for k, v in data.items():
                    if k == "llamacpp" and isinstance(v, dict):
                        old.setdefault("llamacpp", {}).update(v)
                    else:
                        old[k] = v
                json.dump(old, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
                log(f"已保存配置: {fname}")
                return self._send_json({"ok": True, "file": fname})

            if method == "POST" and path == "/api/set_outdir":
                """自定义阶段 B 成片保存位置，写入当前配置的 outdir（只影响当前配置）。"""
                data = self._json_body() or {}
                raw = str(data.get("outdir", "")).strip().strip('"').strip()
                if not raw:
                    return self._send_json({"ok": False, "error": "保存位置不能为空"})
                if any(ch in raw for ch in '<>?|*"'):
                    return self._send_json({"ok": False, "error": "路径含非法字符"})
                p = os.path.normpath(raw if os.path.isabs(raw) else os.path.join(ROOT, raw))
                drive = os.path.splitdrive(p)[0]
                if drive and not os.path.isdir(drive + os.sep):
                    return self._send_json({"ok": False, "error": f"盘符不存在: {drive}"})
                try:
                    existed = os.path.isdir(p)
                    os.makedirs(p, exist_ok=True)
                    probe = os.path.join(p, ".autobatch_write_test")
                    open(probe, "w").close()
                    os.remove(probe)
                except Exception as e:
                    return self._send_json({"ok": False, "error": f"目录不可写: {e}"})
                cp = _active_config_path()
                cfg = json.load(open(cp, encoding="utf-8")) if os.path.exists(cp) else {}
                cfg["outdir"] = p
                json.dump(cfg, open(cp, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
                log(f"成片保存位置: {os.path.basename(cp)} -> {p}")
                return self._send_json({"ok": True, "outdir": p, "created": not existed,
                                        "config": os.path.basename(cp)})

            if method == "POST" and path == "/api/upload_image":
                ctype = self.headers.get("Content-Type", "")
                body = self._body()
                fields, files = _parse_multipart(ctype, body)
                fname, payload = next(iter(files.values()), (None, None))
                if not fname:
                    return self._send_json({"ok": False, "error": "无文件"})
                name = fields.get("name", "") or fname
                img_dir = os.path.join(ROOT, "input", "images")
                os.makedirs(img_dir, exist_ok=True)
                dst = os.path.join(img_dir, os.path.basename(fname))
                open(dst, "wb").write(payload)
                md5 = hashlib.md5(payload).hexdigest()
                mf_path = _manifest_path()
                mf = json.load(open(mf_path, encoding="utf-8")) if os.path.exists(mf_path) else {"images": {}, "shot_refs": {}}
                codes = list(mf.get("images", {}).values())
                key = os.path.basename(fname)
                old = (mf.get("images") or {}).get(key)
                # 同名重传沿用旧 Picture 号，避免重复选图后编号跳号（shot_refs 存文件名，本就能对上）
                pic = int(old.get("pic")) if old and old.get("pic") else max(
                    [int(x.get("pic", 0)) for x in codes], default=0) + 1
                mf.setdefault("images", {})[key] = {
                    "name": name, "md5": md5, "pic": pic}
                json.dump(mf, open(mf_path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
                log(f"图片上传: {name} = {os.path.basename(fname)} → Picture {pic} (md5 {md5[:8]})")
                return self._send_json({"ok": True, "file": os.path.basename(fname),
                                        "md5": md5, "picture": f"Picture {pic}",
                                        "manifest": os.path.basename(mf_path)})

            if method == "POST" and path == "/api/reset_images":
                """清空当前配置的图片库与分镜映射（换项目时用，不动其他配置）。"""
                mp = _manifest_path()
                mf = json.load(open(mp, encoding="utf-8")) if os.path.exists(mp) else {}
                old = list(mf.get("images", {}).keys())
                mf["images"] = {}
                mf["shot_refs"] = {}
                os.makedirs(os.path.dirname(mp), exist_ok=True)
                json.dump(mf, open(mp, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
                cp = _active_config_path()
                cfg = json.load(open(cp, encoding="utf-8")) if os.path.exists(cp) else {}
                cfg["shot_refs"] = {}
                json.dump(cfg, open(cp, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
                log(f"图片库映射已清空（不删任何图片文件）: {os.path.basename(mp)} / {os.path.basename(cp)}（{len(old)}条）")
                return self._send_json({"ok": True, "cleared": old, "files_deleted": 0})

            if method == "POST" and path == "/api/new_config":
                """按项目名复制当前配置为 <项目名>_config.json，并同步复制图片清单。"""
                data = self._json_body() or {}
                name = str(data.get("name", "")).strip()
                if not name or any(ch in name for ch in '\\/:*?"<>|'):
                    return self._send_json({"ok": False, "error": "项目名不合法"})
                new_cfg, new_mf = f"{name}_config.json", f"{name}_manifest.json"
                cp = _active_config_path()
                if not os.path.exists(cp):
                    return self._send_json({"ok": False, "error": "当前配置不存在"})
                dst = os.path.join(ROOT, new_cfg)
                if os.path.exists(dst):
                    return self._send_json({"ok": False, "error": f"{new_cfg} 已存在"})
                cfg = json.load(open(cp, encoding="utf-8"))
                cfg["project_name"] = name
                cfg["manifest"] = new_mf
                cfg["en_md"] = f"output/英文版_{name}.md"
                # seed 按 config.base_seed 固化：换项目自动换新基数，避免与上项目逐镜同 seed
                cfg["base_seed"] = int(datetime.now().strftime("%Y%m%d%H%M") + "000")
                json.dump(cfg, open(dst, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
                mp = _manifest_path()
                mf = json.load(open(mp, encoding="utf-8")) if os.path.exists(mp) else {"images": {}, "shot_refs": {}}
                mdst = os.path.join(ROOT, new_mf)
                if not os.path.exists(mdst):
                    json.dump(mf, open(mdst, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
                STATE["config"] = new_cfg
                STATE["stage_a"] = "idle"
                STATE["stage_b"] = "idle"
                _save_last_config()
                log(f"已生成并切换新配置: {new_cfg}（图片清单 {new_mf} 同步复制，原配置未动）")
                return self._send_json({"ok": True, "config": new_cfg, "manifest": new_mf})

            if method == "POST" and path == "/api/upload_md":
                """上传中文提示词 md 到 input/，并写入当前配置的 input_md。"""
                ctype = self.headers.get("Content-Type", "")
                body = self._body()
                _fields, files = _parse_multipart(ctype, body)
                fname, payload = next(iter(files.values()), (None, None))
                if not fname:
                    return self._send_json({"ok": False, "error": "无文件"})
                base = os.path.basename(fname)
                if not base.lower().endswith(".md"):
                    return self._send_json({"ok": False, "error": "只接受 .md 文件"})
                idir = os.path.join(ROOT, "input")
                os.makedirs(idir, exist_ok=True)
                open(os.path.join(idir, base), "wb").write(payload)
                rel = "input/" + base
                cp = _active_config_path()
                cfg = json.load(open(cp, encoding="utf-8")) if os.path.exists(cp) else {}
                cfg["input_md"] = rel
                json.dump(cfg, open(cp, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
                log(f"中文提示词已上传: {rel} -> {os.path.basename(cp)}.input_md")

                # L0 上传即结构化（2026-12-16 v3）：探测格式、解析时长->帧数写 manifest.frames。
                # 纪律：不改写用户原稿 .md（三生三世test.md 保持原样作验收样本），只写 frames 真源。
                fmt, nshot, fmap, fmt_err = "title", 0, {}, ""
                try:
                    from stage_a.zh_parser import parse, detect_format
                    from stage_a.frame_map import DEFAULT_FRAMES
                    txt = open(os.path.join(idir, base), encoding="utf-8").read()
                    fmt = detect_format(txt)
                    shots = parse(txt)
                    nshot = len(shots)
                    if fmt != "title":
                        mp = _manifest_path()
                        mf = json.load(open(mp, encoding="utf-8")) if os.path.exists(mp) else {}
                        frames = mf.setdefault("frames", {})
                        written = 0
                        for s in shots:
                            fr = getattr(s, "frames", 0) or 0
                            if fr and str(s.n) not in frames:
                                frames[str(s.n)] = fr
                                written += 1
                        frames.setdefault("_default", DEFAULT_FRAMES)
                        json.dump(mf, open(mp, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
                        fmap = {"written": written, "default": DEFAULT_FRAMES,
                                "dist": {str(k): sum(1 for s in shots if s.frames == k)
                                         for k in sorted({s.frames for s in shots if s.frames})}}
                        log(f"[L0] 上传即结构化: 格式={fmt} {nshot}镜，帧数写回 {written} 镜 -> {os.path.basename(mp)}")
                except Exception as e:
                    fmt_err = f"{type(e).__name__}: {e}"
                    log(f"[L0] 结构化跳过: {fmt_err}")
                return self._send_json({"ok": True, "file": rel, "config": os.path.basename(cp),
                                        "format": fmt, "shots": nshot,
                                        "frames": fmap, "l0_error": fmt_err})

            if path == "/api/stage_a/result":
                p = _en_md_path()
                if method == "GET":
                    if not os.path.exists(p):
                        return self._send_json({"ok": False, "text": ""})
                    return self._send_json({"ok": True, "text": open(p, encoding="utf-8").read(),
                                            "file": p})
                text = (self._json_body() or {}).get("text", "")
                if not text.strip():
                    return self._send_json({"ok": False, "error": "拒绝把英文版写成空文件"})
                os.makedirs(os.path.dirname(p), exist_ok=True)
                open(p, "w", encoding="utf-8").write(text)
                log(f"英文版已人工修订保存: {p}")
                return self._send_json({"ok": True})

            if method == "POST" and path == "/api/stage_a/start":
                if STATE["stage_a"] == "running":
                    return self._send_json({"ok": False, "error": "阶段 A 正在运行"})
                lp0 = os.path.join(ROOT, "logs", "stage_a.log")
                STATE["stage_a_log_offset"] = os.path.getsize(lp0) if os.path.exists(lp0) else 0
                STATE["stage_a_start_ts"] = time.time()
                STATE["stage_a_elapsed_final"] = 0
                STATE["stage_a_total"] = 0
                STATE["stage_a_done_count"] = 0
                def work():
                    STATE["stage_a"] = "running"
                    log("阶段 A 启动")
                    try:
                        from stage_a.pipeline import run
                        ok = run(_active_config_path(), offline=False)
                        STATE["stage_a"] = "done" if ok else "fail"
                        STATE["llama"] = "stopped"
                        log(f"阶段 A 结束: {'全绿' if ok else '有FAIL'}")
                    except Exception as e:
                        STATE["stage_a"] = "fail"
                        log(f"阶段 A 异常: {e}")
                    finally:
                        STATE["llama"] = "stopped"
                        if STATE.get("stage_a_start_ts"):
                            STATE["stage_a_elapsed_final"] = int(time.time() - STATE["stage_a_start_ts"])
                threading.Thread(target=work, daemon=True).start()
                return self._send_json({"ok": True})

            if method == "POST" and path == "/api/stage_b/start":
                # 派活导入的配置已带完整英文版与自检结果，无需本机再跑 A 段
                if (STATE["stage_a"] != "done"
                        and not _load_active_cfg().get("_job_imported")
                        and not _en_ready()):
                    return self._send_json({"ok": False, "error": "阶段 A 未完成/未通过自检"})
                if STATE["stage_b"] == "running":
                    return self._send_json({"ok": False, "error": "阶段 B 正在运行"})
                # 选镜：前端逗号串 / 范围串('1-30') / 数组；留空=全片。命令行 --only 不受影响
                body = self._json_body()
                only = _parse_only_spec(body.get("only"))
                # 补帧开关：以本次界面选择为准写回当前配置，确保 run() 读到的就是用户刚选的值。
                # 修复：此前「开始批量生成」只传镜号、不传补帧，界面选"关"但配置仍残留 true，
                # 导致关补帧不生效、成片仍 48fps。派活导入等未传该字段时保持配置不动。
                if "frame_interp" in body and isinstance(body.get("frame_interp"), bool):
                    fi = body["frame_interp"]
                    cp = _active_config_path()
                    cfg_now = json.load(open(cp, encoding="utf-8")) if os.path.exists(cp) else {}
                    if bool(cfg_now.get("frame_interp", True)) != fi:
                        cfg_now["frame_interp"] = fi
                        json.dump(cfg_now, open(cp, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
                    log(f"本次补帧选择：{'开' if fi else '关'}（已同步到 {os.path.basename(cp)}）")
                from stage_b import batch_engine as be
                be.reset_cancel()   # 每次开跑先清掉上一次的停止标志
                STATE["stage_b_start_ts"] = time.time()
                STATE["stage_b_elapsed_final"] = 0
                STATE["stage_b_progress"] = {"done": 0, "total": 0, "phase": "启动中",
                                              "note": "", "pct": 0, "elapsed": 0}
                STATE["stage_b_only"] = only
                def work():
                    STATE["stage_b"] = "running"
                    log(f"阶段 B 启动（{'指定镜 ' + ','.join(map(str, only)) if only else '全片'}）")
                    try:
                        from stage_b.batch_engine import run
                        fi = body.get("frame_interp")
                        fi = bool(fi) if isinstance(fi, bool) else None
                        run(_active_config_path(), dry_run=False, only=only,
                            progress_cb=_b_progress_cb, frame_interp=fi)
                        STATE["stage_b"] = "done"
                        log("阶段 B 结束")
                    except be.BatchCancelled as bc:
                        STATE["stage_b"] = "stopped"
                        STATE["stage_b_progress"]["phase"] = "已手动停止"
                        log(f"阶段 B 已手动停止：{bc}")
                    except Exception as e:
                        STATE["stage_b"] = "fail"
                        STATE["stage_b_progress"]["phase"] = "失败"
                        log(f"阶段 B 异常: {e}")
                    finally:
                        STATE["stage_b_elapsed_final"] = int(time.time() - STATE["stage_b_start_ts"])
                        STATE["stage_b_progress"]["elapsed"] = STATE["stage_b_elapsed_final"]
                threading.Thread(target=work, daemon=True).start()
                return self._send_json({"ok": True, "only": only})

            if method == "POST" and path == "/api/stage_b/stop":
                # 软停（置取消标志）+ 硬中断（打断当前镜 + 清队列）
                if STATE["stage_b"] != "running":
                    return self._send_json({"ok": False, "error": "阶段 B 未在运行"})
                try:
                    from stage_b import batch_engine as be
                    be.request_cancel()
                    done = []
                    try:
                        be.set_comfy_port(_load_active_cfg().get("comfy_port", 8000))
                        done = be.interrupt_comfy()
                    except Exception as ie:
                        log(f"ComfyUI 中断调用异常: {ie}")
                    log("已请求停止阶段 B（当前镜一并中断）"
                        + (f"，已执行 {','.join(done)}" if done else ""))
                    return self._send_json({"ok": True, "interrupt": done})
                except Exception as e:
                    return self._send_json({"ok": False, "error": str(e)})

            if method == "GET" and path == "/api/stage_b/remaining":
                try:
                    # only：尊重前端选镜框里用户填的自定义镜号（支持 '1-30' 范围）；留空=全片
                    only = _parse_only_spec(qs.get("only", [""])[0])
                    from stage_b.batch_engine import pending_shots
                    pending, total = pending_shots(_active_config_path(), only=only)
                    return self._send_json({"ok": True, "pending": pending, "total": total,
                                            "scope": "自定义" if only else "全片",
                                            "text": ",".join(str(x) for x in pending)})
                except Exception as e:
                    return self._send_json({"ok": False, "error": str(e)})

            if method == "POST" and path == "/api/gen_role_map":
                """角色映射生成（B 阶段 2026-12-16 拍板版）：
                   角色定义块为权威 -> F/M/S/N 代号 + 服装描述 -> defs/who/voice；
                   manifest.shot_refs 为逐镜挂图单一真源，config.shot_refs 由它派生；
                   "程序自动判断哪些镜出现"(别名匹配画面)属阶段 A，本轮不做。"""
                data = self._json_body() or {}
                cfg = _load_active_cfg()
                cp, mp = _active_config_path(), _manifest_path()
                mf = json.load(open(mp, encoding="utf-8")) if os.path.exists(mp) else {"images": {}, "shot_refs": {}}
                imgs = mf.setdefault("images", {})
                order = sorted(imgs.items(), key=lambda kv: kv[1].get("pic", 999))
                if not order:
                    return self._send_json({"ok": False, "error": "当前图片清单为空，先上传角色图"})
                en_names = [x.strip() for x in
                            str(data.get("en_names", "")).replace("，", ",").split(",") if x.strip()]
                im = cfg.get("input_md")
                if not im:
                    return self._send_json({"ok": False, "error": "当前配置没有 input_md"})
                p = im if os.path.isabs(im) else os.path.join(ROOT, im)
                if not os.path.exists(p):
                    return self._send_json({"ok": False, "error": f"中文版不存在: {p}"})
                raw_cn = open(p, encoding="utf-8").read()
                try:
                    from stage_a.role_defs import (
                        parse_role_defs, role_index, norm_name,
                        sync_shot_refs, count_appearances,
                        RoleDef, CODE_SPEC)
                    rep = parse_role_defs(raw_cn)
                    roles = rep.roles
                except Exception as e:
                    return self._send_json({"ok": False, "error": f"解析角色定义块失败: {e}"})
                fallback_no_defs = False
                loose_report = None
                alias_table: Dict[str, List[str]] = {}
                if not roles:
                    # 无规范定义块：先试识别旧稿末尾「不规范角色说明」（v3 授权第2条）——
                    # 只识别稿中明确写出的角色清单段，绝不从画面正文凭空猜角色。
                    from stage_a.role_defs import parse_loose_role_list, loose_roles_to_defs
                    loose_report = parse_loose_role_list(raw_cn)
                    if loose_report.roles:
                        # 用图片登记名给角色匹配 tentative 代号（能对应上图片的用图片序，
                        # 对不上的留 F{i} 待人工确认）；别名表全局唯一、写进 config.role_aliases。
                        code_hint = {}
                        img_names = {norm_name((info or {}).get("name") or f) for f, info in order}
                        for lr in loose_report.roles:
                            if norm_name(lr.name) in img_names:
                                code_hint[lr.name] = None  # 稍后按图片序填
                        loose_roles, _ = loose_roles_to_defs(loose_report, code_hint)
                        # 按图片登记名把代号对齐（图片名 == 角色名/别名者）
                        for i, (fname, info) in enumerate(order, 1):
                            nm = norm_name((info or {}).get("name") or fname)
                            for r in loose_roles:
                                if nm == norm_name(r.name) or any(nm == norm_name(a) for a in r.aliases):
                                    r.code = f"F{i}"
                                    break
                        roles = loose_roles
                        alias_table = {r.name: r.aliases for r in roles if r.aliases}
                        log(f"[L0] 识别旧稿角色说明: {len(roles)} 角色（画外{len(loose_report.roles)-len(roles)}剔除）"
                            f" · 别名组 {len(alias_table)}")
                    else:
                        # 仍未识别：向后兼容，按图片顺序生成 F{i}（不再 C{i}）
                        fallback_no_defs = True
                        roles = [RoleDef(name=(info.get("name") or fname), code=f"F{i}", costume="")
                                 for i, (fname, info) in enumerate(order, 1)]
                else:
                    # 规范定义块里的别名也收进全局别名表
                    alias_table = {r.name: r.aliases for r in roles if getattr(r, "aliases", None)}
                by_name, by_code = role_index(roles)

                # 英文名：en_names > images.en > 留空（A 段 romanizer 补）
                defs, ret, voice_map, who = {}, {}, {}, {}
                who["旁白"] = "an off-screen narrator"
                voice_map["旁白"] = "calm narrating male"
                roles_detail = []
                for i, (fname, info) in enumerate(order, 1):
                    name = info.get("name") or fname
                    code = by_name.get(name) or by_name.get(norm_name(name)) or f"F{i}"
                    en = (en_names[i - 1] if i <= len(en_names) else
                          info.get("en") or "")
                    if en:
                        imgs[fname]["en"] = en
                    else:
                        imgs[fname].pop("en", None)
                    rd = by_code.get(code)
                    costume = rd.costume if rd else ""
                    en_for_def = en or f"Character {i}"
                    wear = f"wearing {costume}, " if costume else ""
                    defs[code] = (f"<Subject {{n}}> is {en_for_def}, {wear}from <Picture {{n}}>, "
                                  "featuring an identical face to the reference picture.")
                    ret[code] = "<Subject {n}>'s face and features perfectly preserved."
                    voice_map.setdefault(name, "natural clear voice")
                    who[name] = en_for_def
                    roles_detail.append({"code": code, "name": name, "en": en or "",
                                         "file": fname, "costume": costume})
                # 说话人补进词表（不覆盖角色）
                try:
                    from stage_a.normalizer import normalize_text
                    from stage_a.zh_parser import parse
                    shots = parse(normalize_text(raw_cn)[0])
                    for s in shots:
                        for sp in s.speakers:
                            if sp.name and sp.name not in voice_map:
                                voice_map[sp.name] = "natural clear voice"
                                who.setdefault(sp.name, "a supporting character")
                except Exception:
                    shots = []

                # 画外角色只进 who/voice，不建 ref（resolve 到名字即可）
                if loose_report:
                    for lr in loose_report.roles:
                        if lr.offscreen:
                            who.setdefault(lr.name, lr.name)
                            voice_map.setdefault(lr.name, "calm narrating voice")
                cfg.update({
                    "defs": defs, "retentions": ret, "voice": voice_map, "who": who,
                    "role_defs": [{"name": r.name, "code": r.code, "costume": r.costume,
                                   "aliases": r.aliases} for r in roles],
                    "role_aliases": alias_table,   # 全局别名表单一真源（A 阶段读同一处）
                })
                cfg.pop("single_ref_shots", None)   # 过渡镜单ref 特殊处理已移除

                # 单一真源：manifest.shot_refs 为真源；派生 config.shot_refs（不再强制单ref）
                warns = []
                has_refs = bool(mf.get("shot_refs"))
                if has_refs:
                    cfg["shot_refs"], w2 = sync_shot_refs(cfg, mf, roles)
                    warns.extend(w2)
                else:
                    cfg["shot_refs"] = {}
                    warns.append("尚未逐镜挂图：请在下方角色表人工确认每镜 ref 后开跑；自动映射属阶段A，本轮未做")
                json.dump(cfg, open(cp, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
                json.dump(mf, open(mp, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
                ca = count_appearances(mf, roles)
                for d in roles_detail:
                    a = ca.get(d["code"], {})
                    d["count"] = a.get("count", 0)
                    d["shots"] = a.get("shots", [])
                log(f"角色映射已生成: {len(roles)}角色/{len(order)}图，代号规格 F/M/S/N -> "
                    f"{os.path.basename(cp)} + {os.path.basename(mp)}")
                return self._send_json({"ok": True, "roles": len(roles),
                                        "shots": len(mf.get("shot_refs", {})),
                                        "roles_detail": roles_detail, "warnings": warns,
                                        "fallback_no_defs": fallback_no_defs, "code_spec": CODE_SPEC,
                                        "from_loose": bool(loose_report and loose_report.roles),
                                        "role_aliases": alias_table,
                                        "loose_group_cast": loose_report.group_cast if loose_report else [],
                                        "config": os.path.basename(cp), "manifest": os.path.basename(mp)})

            if method == "POST" and path == "/api/role_table":
                """角色表只读汇总：角色定义块 + 图片绑定 + 出镜次数 + 强校验。供人工确认。"""
                cfg = _load_active_cfg()
                cp, mp = _active_config_path(), _manifest_path()
                mf = json.load(open(mp, encoding="utf-8")) if os.path.exists(mp) else {"images": {}, "shot_refs": {}}
                try:
                    from stage_a.role_defs import (
                        parse_role_defs, count_appearances,
                        validate_mapping, norm_name, RoleDef, CODE_SPEC)
                    im = cfg.get("input_md")
                    raw_cn = ""
                    if im:
                        pp = im if os.path.isabs(im) else os.path.join(ROOT, im)
                        if os.path.exists(pp):
                            raw_cn = open(pp, encoding="utf-8").read()
                    saved = cfg.get("role_defs") or []
                    rep = parse_role_defs(raw_cn)
                    roles = rep.roles or [RoleDef(name=r["name"], code=r["code"],
                                                  costume=r.get("costume", "")) for r in saved]
                    ca = count_appearances(mf, roles)
                    imgs = mf.get("images") or {}
                    rows = []
                    for r in roles:
                        a = ca.get(r.code, {})
                        files = [f for f, info in imgs.items()
                                 if (info or {}).get("name") == r.name
                                 or norm_name((info or {}).get("name")) == norm_name(r.name)]
                        rows.append({"name": r.name, "code": r.code, "costume": r.costume,
                                     "files": files, "count": a.get("count", 0),
                                     "shots": a.get("shots", []),
                                     "en": next(((imgs[f] or {}).get("en", "") for f in files), "")})
                    ok, errs = validate_mapping(cfg, mf, roles, [])
                    return self._send_json({"ok": True, "roles": rows, "single_ref_shots": [],
                                            "valid": ok, "errors": errs, "code_spec": CODE_SPEC,
                                            "parse_errors": rep.errors})
                except Exception as e:
                    return self._send_json({"ok": False, "error": f"{type(e).__name__}: {e}"})

            if method == "POST" and path == "/api/apply_manual_map":
                """3b 人工覆盖：映射文本 -> 唯一落盘链路（与角色矩阵共用）。"""
                data = self._json_body() or {}
                return self._send_json(_apply_mapping_text(str(data.get("text", ""))))

            if method == "POST" and path == "/api/role_matrix":
                """3a 角色矩阵只读汇总：角色定义块 + 分镜正文扫描 + 图片绑定 + 启用判定。"""
                cfg = _load_active_cfg()
                mp = _manifest_path()
                mf = json.load(open(mp, encoding="utf-8")) if os.path.exists(mp) else {"images": {}, "shot_refs": {}}
                try:
                    from stage_a.role_matrix import std_status, scan_matrix
                    enabled, reason = std_status(cfg, ROOT)
                    im = cfg.get("input_md")
                    txt = ""
                    if enabled and im:
                        p = im if os.path.isabs(im) else os.path.join(ROOT, im)
                        txt = open(p, encoding="utf-8").read()
                    m = scan_matrix(txt, mf) if enabled else {"roles": [], "total_shots": 0,
                                                              "covered": 0, "zero_ref": [],
                                                              "ref_dist": {}, "over_ref": [],
                                                              "parse_errors": []}
                    m.update({"ok": True, "enabled": enabled, "reason": reason,
                              "input_md": im or "", "config": _active_config_name()})
                    return self._send_json(m)
                except Exception as e:
                    return self._send_json({"ok": False, "error": f"{type(e).__name__}: {e}"})

            if method == "POST" and path == "/api/apply_role_matrix":
                """3a 角色矩阵落盘：编辑后的行 -> 按角色映射文本 -> 唯一落盘链路。"""
                data = self._json_body() or {}
                try:
                    from stage_a.role_matrix import std_status, matrix_to_text
                    cfg = _load_active_cfg()
                    enabled, reason = std_status(cfg, ROOT)
                    if not enabled:
                        return self._send_json({"ok": False, "error": reason or "请先点「设为当前中文稿」"})
                    text = matrix_to_text(data.get("rows") or [], data.get("single") or [])
                    # 零命中镜人工补挂：按镜写法（10: F3），与矩阵行一起交给同一落盘链路
                    patch = str(data.get("patch", "") or "").strip()
                    if patch:
                        text = text + "\n" + patch
                    if not text.strip():
                        return self._send_json({"ok": False, "error": "矩阵里没有可落盘的镜号"})
                    r = _apply_mapping_text(text)
                    if r.get("ok"):
                        r["text"] = text
                    return self._send_json(r)
                except Exception as e:
                    return self._send_json({"ok": False, "error": f"{type(e).__name__}: {e}"})

            if method == "POST" and path == "/api/normalize_dialogue":
                """启动模型前手动跑一次台词格式修复（与流水线自动执行的同一套逻辑）。"""
                cfg = _load_active_cfg()
                im = cfg.get("input_md")
                if not im:
                    return self._send_json({"ok": False, "error": "当前配置没有 input_md"})
                p = im if os.path.isabs(im) else os.path.join(ROOT, im)
                if not os.path.exists(p):
                    return self._send_json({"ok": False, "error": f"中文版不存在: {p}"})
                try:
                    from stage_a.normalizer import normalize_file
                    changed, st = normalize_file(p)
                    shots = 0
                    if changed:
                        from stage_a.zh_parser import parse_file
                        shots = sum(1 for s in parse_file(p) if s.has_dialogue)
                    log(f"台词格式修复: 台词{st['dialogue']}行 / 画面文字{st['picture']}行 · {st['note']}")
                    return self._send_json({"ok": True, "changed": changed, **st,
                                           "dialogue_shots": shots})
                except Exception as e:
                    return self._send_json({"ok": False, "error": f"{type(e).__name__}: {e}"})

            if method == "POST" and path == "/api/selfcheck":
                """对英文版文本（优先用编辑器当前内容）再跑机器自检；返回 fails 列表供前端逐条列。"""
                data = self._json_body() or {}
                text = data.get("text") or ""
                if not text:
                    p = _en_md_path()
                    text = open(p, encoding="utf-8").read() if os.path.exists(p) else ""
                if not text.strip():
                    return self._send_json({"ok": False, "error": "没有可检查的英文版文本"})
                try:
                    from stage_a.selfcheck import check
                    from stage_a.zh_parser import parse, detect_format
                    cfg = _load_active_cfg()
                    im = cfg.get("input_md")
                    expect_n, modular = None, False
                    if im:
                        if not os.path.isabs(im):
                            im = os.path.join(ROOT, im)
                        if os.path.exists(im):
                            cn = open(im, encoding="utf-8").read()
                            expect_n = len(parse(cn))
                            modular = detect_format(cn) != "title"
                    need_len = bool(cfg.get("require_length_note", modular))
                    ok, results = check(text, expect_n=expect_n, verbose=False,
                                       zero_slow_motion=cfg.get("zero_slow_motion", True),
                                       require_length_note=need_len)
                    # 语义层机检（config.semantic_check.enabled 才跑）：并入结果列表供前端逐条列。
                    # 默认 blocking=false，语义 FAIL 计入 rows/fails 展示，但不改变整体 ok。
                    from stage_a.semantic_check import check_from_cfg, is_blocking
                    sok, sres = check_from_cfg(cfg, ROOT, text, verbose=False)
                    if sres:
                        results = list(results) + list(sres)
                        if not sok and is_blocking(cfg.get("semantic_check") or {}):
                            ok = False
                    rows = [{"name": r.name, "ok": r.ok, "detail": r.detail, "warn": r.warn}
                            for r in results]
                    fails = [{"name": r.name, "detail": r.detail} for r in results if not r.ok]
                    return self._send_json({"ok": ok, "expect_n": expect_n,
                                            "results": rows, "fails": fails, "count": len(rows)})
                except Exception as e:
                    return self._send_json({"ok": False, "error": f"{type(e).__name__}: {e}"})

            if method == "POST" and path == "/api/autofix":
                """一键修复（人工点触发，绝不自动）：按报出的 FAIL 修后文本返回编辑器，不写盘。
                前端拿到 fixed 文本填回编辑器、自动复检，人工看过再手动保存。"""
                data = self._json_body() or {}
                text = str(data.get("text", ""))
                fails = data.get("fails") or []
                if not isinstance(fails, list):
                    fails = []
                # 前端传的是 [{name,detail}] 或名字字符串，统一成名字列表给 autofix
                fail_names = [f.get("name") if isinstance(f, dict) else f for f in fails]
                fail_names = [x for x in fail_names if isinstance(x, str)]
                if not text.strip():
                    return self._send_json({"ok": False, "error": "没有可修复的文本"})
                try:
                    from stage_a.autofix import autofix
                    cfg = _load_active_cfg()
                    # frames map：从 manifest.frames 读（长度注释行单一真源）
                    mp = _manifest_path()
                    frames_map = {}
                    if os.path.exists(mp):
                        mf = json.load(open(mp, encoding="utf-8"))
                        frames_map = mf.get("frames", {}) or {}
                    fixed, report = autofix(text, fail_names, cfg, frames_map)
                    log(f"一键修复: 修 {report['total_fixed']} 项 / 留人工 {report['total_manual']} 项（未写盘）")
                    return self._send_json({"ok": True, "fixed_text": fixed, "report": report})
                except Exception as e:
                    return self._send_json({"ok": False, "error": f"{type(e).__name__}: {e}"})

            if method == "POST" and path == "/api/normalize_zh":
                """规范化中文版（补块 2026-12-16，方案甲）：人工点触发，纯 L0 秒级出稿。
                读当前 input_md（已是规范稿则按元信息回溯原始原稿重算）-> detect_format + parse
                -> render_standard_md 按行原位规范化 -> 原稿同目录加后缀另存 -> 返回全文预览。
                纪律：不写 config.input_md、不启 llama、不动 manifest.frames、不读 config.role_defs，原稿一字不改。
                """
                cfg = _load_active_cfg()
                im = cfg.get("input_md")
                if not im:
                    return self._send_json({"ok": False, "error": "当前配置没有 input_md"})
                p = im if os.path.isabs(im) else os.path.join(ROOT, im)
                if not os.path.exists(p) or not p.lower().endswith(".md"):
                    return self._send_json({"ok": False, "error": f"中文版不存在或非 .md: {im}"})
                idir = os.path.join(ROOT, "input")
                if os.path.normcase(os.path.dirname(os.path.abspath(p))) != os.path.normcase(os.path.abspath(idir)):
                    return self._send_json({"ok": False, "error": "中文稿不在 input/ 目录，未另存"})
                try:
                    from stage_a.zh_parser import parse, detect_format
                    from stage_a.zh_render import render_standard_md, standard_filename
                    txt = open(p, encoding="utf-8").read()
                    src_rel = str(im).replace("\\", "/")
                    # 当前中文稿已是规范稿时，回溯到元信息记录的原始原稿重算，
                    # 避免「从派生稿再派生」把旧角色定义块等脏数据带进新稿。
                    m = re.search(r"^> (?:\[规范稿\] )?项目：.*?｜ 来源：(\S+)", txt, re.M)
                    if m:
                        orig = m.group(1)
                        op = orig if os.path.isabs(orig) else os.path.join(ROOT, orig)
                        if (os.path.exists(op) and op.lower().endswith(".md") and
                                os.path.normcase(os.path.dirname(os.path.abspath(op))) ==
                                os.path.normcase(os.path.abspath(idir))):
                            p, txt, src_rel = op, open(op, encoding="utf-8").read(), orig.replace("\\", "/")
                            log(f"规范化中文版: 回溯原稿 {src_rel} 重算（当前中文稿已是规范稿）")
                    fmt = detect_format(txt)
                    shots = parse(txt)
                    if not shots:
                        return self._send_json({"ok": False, "error": "未解析出任何分镜，未另存"})
                    mp = _manifest_path()
                    mf = json.load(open(mp, encoding="utf-8")) if os.path.exists(mp) else {}
                    frames_map = mf.get("frames", {}) or {}
                    meta = {"project": cfg.get("project_name", ""),
                            "source": src_rel,
                            "format": fmt, "config": _active_config_name()}
                    # 角色信息唯一真源是中文稿本身：按行原位规范化，绝不读 config.role_defs
                    body = render_standard_md(shots, meta, frames_map=frames_map,
                                              source_text=txt)
                    out_name = standard_filename(p)
                    out_path = os.path.join(idir, out_name)
                    refreshed = os.path.exists(out_path)
                    open(out_path, "w", encoding="utf-8").write(body)
                    rel = "input/" + out_name
                    log(f"规范化中文版: {meta['source']} -> {rel}（{len(shots)}镜 / 原格式 {fmt} / "
                        f"{'刷新' if refreshed else '新建'}；input_md 与 manifest.frames 未动）")
                    return self._send_json({"ok": True, "file": rel, "shots": len(shots),
                                            "format": fmt, "project": meta["project"],
                                            "source": meta["source"], "refreshed": refreshed,
                                            "preview": body, "input_md": im})
                except Exception as e:
                    return self._send_json({"ok": False, "error": f"{type(e).__name__}: {e}"})

            if method == "POST" and path == "/api/set_input_md":
                """人工确认后把规范稿设为当前中文稿：只改 config.input_md，日志留痕旧值便于回退。"""
                data = self._json_body() or {}
                rel = str(data.get("file", "")).strip().replace("\\", "/")
                if not rel.lower().endswith(".md") or rel.startswith("/") or ".." in rel.split("/"):
                    return self._send_json({"ok": False, "error": "路径不合法"})
                if os.path.isabs(rel) or os.path.splitdrive(rel)[0] or not rel.startswith("input/"):
                    return self._send_json({"ok": False, "error": "只接受 input/ 下的相对路径"})
                if not os.path.exists(os.path.join(ROOT, rel)):
                    return self._send_json({"ok": False, "error": f"文件不存在: {rel}"})
                cp = _active_config_path()
                cfg = json.load(open(cp, encoding="utf-8")) if os.path.exists(cp) else {}
                prev = cfg.get("input_md", "")
                cfg["input_md"] = rel
                json.dump(cfg, open(cp, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
                log(f"当前中文稿已切换（人工确认）: {prev} -> {rel} · {os.path.basename(cp)}")
                return self._send_json({"ok": True, "file": rel, "previous": prev,
                                        "config": os.path.basename(cp)})

            if method == "POST" and path == "/api/save_zh_md":
                """保存人工修订的规范稿（2026-12-17）。前端 zhtext 由只读改为可编辑。

                只接受 input/ 下的 .md 相对路径；写入前同目录留一份 .bak_时间戳 备份，
                不写 config.input_md、不动 manifest、不动原稿。
                """
                data = self._json_body() or {}
                rel = str(data.get("file", "")).strip().replace("\\", "/")
                text = data.get("text", "")
                if not rel.lower().endswith(".md") or rel.startswith("/") or ".." in rel.split("/"):
                    return self._send_json({"ok": False, "error": "路径不合法"})
                if os.path.isabs(rel) or os.path.splitdrive(rel)[0] or not rel.startswith("input/"):
                    return self._send_json({"ok": False, "error": "只接受 input/ 下的相对路径"})
                p = os.path.join(ROOT, rel)
                if not os.path.exists(p):
                    return self._send_json({"ok": False, "error": f"规范稿不存在: {rel}"})
                if not isinstance(text, str) or not text.strip():
                    return self._send_json({"ok": False, "error": "拒绝把规范稿写成空文件"})
                try:
                    import datetime
                    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
                    bak = p + ".bak_" + stamp
                    with open(bak, "w", encoding="utf-8") as f:
                        f.write(open(p, encoding="utf-8").read())
                    with open(p, "w", encoding="utf-8") as f:
                        f.write(text)
                    log(f"规范稿人工修订已保存: {rel}（{len(text)}字符，备份 {os.path.basename(bak)}）")
                    return self._send_json({"ok": True, "file": rel, "backup": os.path.basename(bak),
                                            "chars": len(text)})
                except Exception as e:
                    return self._send_json({"ok": False, "error": f"{type(e).__name__}: {e}"})

            if method == "POST" and path == "/api/force_stop_llama":
                try:
                    if os.name == "nt":
                        subprocess.run(["taskkill", "/IM", "llama-server.exe", "/T", "/F"],
                                       capture_output=True)
                    else:
                        subprocess.run(["pkill", "-f", "llama-server"], capture_output=True)
                    STATE["llama"] = "stopped"
                    log("已强制停止 llama-server")
                    return self._send_json({"ok": True})
                except Exception as e:
                    return self._send_json({"ok": False, "error": str(e)})

            # ---------------- 派活 / 接活 ----------------
            if method == "GET" and path == "/api/job_download":
                name = os.path.basename((qs.get("name") or [""])[0])
                p = os.path.join(jobpack.JOB_DIR, name)
                if not name or not os.path.exists(p):
                    return self._send_json({"ok": False, "error": f"派活包不存在: {name}"}, status=404)
                return self._send_binary(open(p, "rb").read(), "application/zip", name)

            if method == "POST" and path == "/api/export_job":
                data = self._json_body() or {}
                try:
                    r = jobpack.export_job(
                        _active_config_path(),
                        shot_range=str(data.get("shot_range", "")).strip(),
                        include_workflow=data.get("include_workflow", True) is not False,
                        include_images=data.get("include_images", True) is not False,
                        log=log)
                    return self._send_json(r)
                except Exception as e:
                    log(f"派活包导出失败: {e}")
                    return self._send_json({"ok": False, "error": f"{type(e).__name__}: {e}"})

            if method == "POST" and path == "/api/import_job":
                ctype = self.headers.get("Content-Type", "")
                fields, files = _parse_multipart(ctype, self._body())
                fname, payload = next(iter(files.values()), (None, None))
                if not fname:
                    return self._send_json({"ok": False, "error": "请选择派活包 .zip"})
                try:
                    r = jobpack.import_job(payload, fields, log=log)
                    if r.get("ok"):
                        STATE["config"] = r["config"]
                        STATE["stage_a"] = "done"
                        STATE["stage_b"] = "idle"
                        _save_last_config()
                        log(f"已切换到派入配置: {r['config']}")
                    return self._send_json(r)
                except Exception as e:
                    log(f"派活包导入失败: {e}")
                    return self._send_json({"ok": False, "error": f"{type(e).__name__}: {e}"})

            return self._send_json({"ok": False, "error": f"not found: {method} {path}"}, status=404)
        except Exception as e:
            try:
                self._send_json({"ok": False, "error": f"{type(e).__name__}: {e}"}, status=500)
            except Exception:
                pass


if __name__ == "__main__":
    print("H3 流水线控制台: http://127.0.0.1:5000", flush=True)
    # 重启后恢复 A 段状态：英文版 15 项自检全绿即视为已完成，避免「开始批量生成」灰掉
    try:
        if STATE["stage_a"] == "idle" and _en_ready():
            STATE["stage_a"] = "done"
            log("重启恢复: 英文版自检全绿，阶段 A 已恢复为完成，可直接开跑")
    except Exception:
        pass
    ThreadingHTTPServer(("127.0.0.1", 5000), Handler).serve_forever()
