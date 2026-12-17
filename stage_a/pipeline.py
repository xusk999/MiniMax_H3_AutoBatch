# -*- coding: utf-8 -*-
"""
pipeline —— 阶段 A 主编排（中文.md -> 英文七段式，llama.cpp 在线）

把 6 个模块串成完整流程：
  zh_parser -> model_launcher(start) -> translator -> assembler -> selfcheck
             -> 人工抽查(落盘) -> model_launcher(stop, 确认显存) -> 放行阶段 B

【两阶段纪律】本模块结束时 llama.cpp 必须已停止、显存已回落；
阶段 B 由 stage_b 接手，二者不共存。

【运行方式】
  python -m stage_a.pipeline --config config.json
  python -m stage_a.pipeline --config config.json --offline   # 离线自测（假翻译，验流程）

【输出】output/英文版.md + output/selfcheck_report.txt + logs/stage_a.log
"""
from __future__ import annotations
import os
import sys
import json
import argparse
import datetime

from . import zh_parser, rules
from .normalizer import normalize_file
from .model_launcher import LlamaServer, LaunchConfig, vram_snapshot, wait_vram_baseline
from .translator import translate_all, Translated, PROTECT_DEFAULT
from .assembler import assemble_all
from .selfcheck import check
from .frame_map import DEFAULT_FRAMES

# FAIL 逐条醒目打印（2026-12-16 v3：有 FAIL 才逐条列、全绿只摘要）
def print_fails(results, logger, title="自检 FAIL 清单"):
    fails = [r for r in results if not r.ok]
    if not fails:
        logger(f"自检全绿（{len(results)} 项），无 FAIL")
        return 0
    logger("=" * 60)
    logger(f"===== {title}（{len(fails)} 项）=====")
    for r in fails:
        logger(f"  ✗ {r.name}: {r.detail}")
    logger("=" * 60)
    return len(fails)


def sync_manifest_frames(cfg_path: str, cfg: dict, shots: list, log):
    """L0 时长标注映射的帧数写进 manifest.frames（单一真源），并回注 cfg.frames。

    - 只写有标注的镜（frames>0），没标注的走 _default=107；
    - 保留 manifest 其它字段；不存在 manifest 则跳过；
    - batch_engine 从 manifest.frames 读帧数注入 length，全程一份真源。
    """
    mf_path = cfg.get("manifest")
    if not mf_path:
        return
    if not os.path.isabs(mf_path):
        mf_path = os.path.join(os.path.dirname(os.path.abspath(cfg_path)), mf_path)
    if not os.path.exists(mf_path):
        log(f"[frames] manifest 不存在，跳过帧数写回: {mf_path}")
        return
    try:
        with open(mf_path, encoding="utf-8") as f:
            mf = json.load(f)
    except Exception as e:
        log(f"[frames] manifest 读取失败: {e}")
        return
    fmap = mf.setdefault("frames", {})
    written = 0
    for s in shots:
        fr = getattr(s, "frames", 0) or 0
        if fr and str(s.n) not in fmap:
            fmap[str(s.n)] = fr
            written += 1
    fmap.setdefault("_default", DEFAULT_FRAMES)
    with open(mf_path, "w", encoding="utf-8") as f:
        json.dump(mf, f, ensure_ascii=False, indent=2)
    cfg["frames"] = dict(fmap)
    log(f"[frames] 已写回 {written} 镜帧数到 manifest.frames（默认 {DEFAULT_FRAMES}，124封顶）")


def load_config(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def make_logger(log_path: str):
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    def log(msg: str):
        line = f"[{datetime.datetime.now():%H:%M:%S}] {msg}"
        print(line, flush=True)
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    return log


def make_defs(def_map: dict):
    """把 config 里的 def 字符串模板编译成 lambda n -> str。"""
    out = {}
    for code, tmpl in def_map.items():
        out[code] = (lambda n, t=tmpl: t.replace("{n}", str(n)))
    return out


def build_glossary(cfg: dict) -> str:
    """给 LLM 的角色名/声线术语表，保证翻译用词一致。"""
    lines = []
    who = cfg.get("who", {})
    voice = cfg.get("voice", {})
    for name in who:
        lines.append(f"- {name} -> {who[name]} (voice: {voice.get(name,'natural')})")
    return "\n".join(lines)


def run_offline(cfg: dict, log) -> str:
    """离线自测：用假翻译跑完全流程，验证解析->组装->自检链路。"""
    if cfg.get("normalize_dialogue", True):
        normalize_file(cfg["input_md"])
    shots = zh_parser.parse_file(cfg["input_md"])
    log(f"[offline] 解析 {len(shots)} 镜")
    def fake_chat(system, user, temp, max_tokens):
        # 从 user 里抠 scene 做最小翻译演示
        import re
        m = re.search(r"scene:\s*(.+)", user)
        scene = m.group(1)[:30] if m else "A cinematic live-action shot"
        return json.dumps({"scene": scene + " in natural light", "cam": "A controlled push-in",
                           "fx": "Soft natural light", "sound": "ambient breeze and footsteps"},
                          ensure_ascii=False)
    translated = translate_all(shots, fake_chat, glossary=build_glossary(cfg),
                               retry=cfg.get("llm", {}).get("retry", 2), log=log,
                               protect=cfg.get("placeholder_protection", PROTECT_DEFAULT))
    text = assemble_all(shots, translated, cfg.get("style_profile", "叙事现实类"), cfg, log)
    return text


def run(cfg_path: str, offline: bool = False):
    cfg = load_config(cfg_path)
    root = os.path.dirname(os.path.abspath(cfg_path))
    log = make_logger(os.path.join(root, "logs", "stage_a.log"))

    # 解析绝对/相对路径
    input_md = cfg["input_md"]
    if not os.path.isabs(input_md):
        input_md = os.path.join(root, input_md)
    cfg["input_md"] = input_md
    log("=" * 60)
    log("阶段 A 开始" + ("（离线自测）" if offline else ""))

    # 0 台词格式修复 + 画面中文字标准化（代号保护之前，默认自动、幂等）
    if cfg.get("normalize_dialogue", True):
        changed, st = normalize_file(input_md)
        log(f"台词格式修复: 台词{st['dialogue']}行 / 画面文字{st['picture']}行 · {st['note']}"
            + (f" · 备份{st['backup']}" if st.get("backup") else ""))

    # 1 解析
    raw_md = open(input_md, encoding="utf-8").read()
    shots = zh_parser.parse(raw_md)
    log(f"解析 {len(shots)} 镜（格式 {zh_parser.detect_format(raw_md)}），"
        f"有台词 {sum(1 for s in shots if s.has_dialogue)} 镜")

    # L0 帧数单一真源：把时长标注映射的帧数写进 manifest.frames，回注 cfg.frames
    sync_manifest_frames(cfg_path, cfg, shots, log)

    # 编译项目词表（defs/retentions 是字符串模板 -> lambda n->str）
    defs_str = cfg.get("defs", {})
    cfg["defs"] = make_defs(defs_str) if defs_str else {}
    ret_str = cfg.get("retentions", {})
    cfg["retentions"] = make_defs(ret_str) if ret_str else {}

    # 2~4 起模型 + 翻译 + 组装
    if offline:
        text = run_offline(cfg, log)
    else:
        lc = cfg["llamacpp"]
        exe = lc["exe_path"]
        model = lc["model_path"]
        if not os.path.exists(exe):
            raise FileNotFoundError(f"llama-server 不存在: {exe}")
        if not os.path.exists(model):
            raise FileNotFoundError(f"GGUF 模型不存在: {model}")
        launch = LaunchConfig(
            exe_path=exe, model_path=model, port=lc.get("port", 8080),
            ctx_size=lc.get("ctx_size", 16384),
            n_gpu_layers=lc.get("n_gpu_layers", -1),
        )
        baseline = None  # 真实环境 start 前采样显存基线
        try:
            with LlamaServer(launch, log) as server:
                # 采样显存基线（服务起来后，记下作为回落参考）
                import subprocess
                try:
                    out = subprocess.run(
                        ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                        capture_output=True, text=True, timeout=10).stdout
                    baseline = max(int(x) for x in out.strip().splitlines() if x.strip())
                except Exception:
                    baseline = None

                def chat_fn(sys, usr, temp, max_tokens):
                    return server.chat(sys, usr, temp, max_tokens)

                def on_overflow():
                    server.bump_context_and_restart()
                    # bump 后 chat_fn 内部会用新的 server.cfg，端口不变

                # 2.5 角色英文名自动转写（英文名留空时，用同一个模型一次补齐并落盘）
                from .romanizer import ensure_role_english
                if cfg.get("auto_romanize", True) and ensure_role_english(cfg_path, chat_fn, log):
                    cfg = load_config(cfg_path)
                    cfg["input_md"] = input_md
                    cfg["defs"] = make_defs(cfg.get("defs", {}))
                    cfg["retentions"] = make_defs(cfg.get("retentions", {}))

                # 2.6 L1 语义润色（复用同一 llama 会话，不新启模型）：
                # 运镜从镜头名剥离 / BGM 洗成现场声 / 字幕丢弃；5镜一块，台词绝不交模型。
                if cfg.get("l1_semantics", True):
                    from .l1_semantics import polish_shots, apply_semantics
                    polished = polish_shots(shots, raw_md, chat_fn,
                                            chunk=cfg.get("l1_chunk", 5),
                                            retry=cfg.get("l1_retry", 1), log=log)
                    apply_semantics(shots, polished)

                translated = translate_all(
                    shots, chat_fn, glossary=build_glossary(cfg),
                    retry=cfg.get("llm", {}).get("retry", 2),
                    on_ctx_overflow=on_overflow, log=log,
                    protect=cfg.get("placeholder_protection", PROTECT_DEFAULT))
                text = assemble_all(shots, translated,
                                    cfg.get("style_profile", "叙事现实类"), cfg, log)
            # with 退出已 stop；再确认显存
            if baseline is not None:
                wait_vram_baseline(baseline, logger=log)
        except Exception as e:
            log(f"阶段 A 异常: {e}")
            raise

    # 5 落盘英文版（按配置 en_md，换项目时不再一律覆盖 output/英文版.md）
    out_md = cfg.get("en_md") or os.path.join(root, "output", "英文版.md")
    if not os.path.isabs(out_md):
        out_md = os.path.join(root, out_md)
    os.makedirs(os.path.dirname(out_md), exist_ok=True)
    with open(out_md, "w", encoding="utf-8") as f:
        f.write(text)
    log(f"英文版已落盘: {out_md}")

    # 6 自检（模块化稿开启长度语句检查）
    modular = zh_parser.detect_format(raw_md) != "title"
    need_len = bool(cfg.get("require_length_note", modular))
    ok, results = check(text, expect_n=len(shots), verbose=False,
                        zero_slow_motion=cfg.get("zero_slow_motion", True),
                        require_length_note=need_len)
    report_lines = [f"[{'FAIL' if not r.ok else 'PASS'}] {r.name}: {r.detail}" for r in results]
    report = "\n".join(report_lines)
    rpt_path = os.path.join(root, "output", "selfcheck_report.txt")
    with open(rpt_path, "w", encoding="utf-8") as f:
        f.write(report + "\n")
    # 6.5 语义层机检（config.semantic_check.enabled 才跑；默认关，不影响其它项目）
    # 分层：规范稿给信号、语义层只拦截、治本在 rules.py/assembler.py（小薇 2026-12-17 建议）。
    # 默认 blocking=false：语义 FAIL 只报告不阻断流水线；老哥要硬拦时设 blocking=true。
    from .semantic_check import check_from_cfg, is_blocking
    sok, sresults = check_from_cfg(cfg, root, text, cn_text=raw_md, verbose=False)
    if sresults:
        sem_lines = [f"[{'FAIL' if not r.ok else 'PASS'}] {r.name}: {r.detail}" for r in sresults]
        with open(rpt_path, "a", encoding="utf-8") as f:
            f.write("\n" + "\n".join(sem_lines) + "\n")
        print_fails(sresults, log, "阶段 A 语义层机检 FAIL 清单（回归防线，非阻断）")
        if not sok and is_blocking(cfg.get("semantic_check") or {}):
            ok = False

    # FAIL 逐条醒目打印（有 FAIL 才列、全绿只摘要）——老哥 v3 第6条更正
    print_fails(results, log, "阶段 A 翻译末尾自检 FAIL 清单")
    log(f"阶段 A 完成，自检{'全绿，可进阶段 B' if ok else '有 FAIL，请人工抽查后重试'}")
    return ok


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=os.path.join(os.path.dirname(__file__), "..", "config.json"))
    ap.add_argument("--offline", action="store_true", help="离线自测（假翻译）")
    args = ap.parse_args()
    run(args.config, offline=args.offline)
