# -*- coding: utf-8 -*-
"""
model_launcher —— llama.cpp server 进程生命周期管理（A 段第 2 步，风险最高模块）

职责：start -> 就绪探测 -> 提供服务 -> stop（终止进程 + 确认显存释放）。

【为什么不用 LocModel GUI】
LocModel 本质是 llama.cpp 的 GUI 封装；我们要程序化自动启停 + 动态上下文，
直接用 llama.cpp 的 llama-server 更干净：一条命令、一个 PID、原生 OpenAI 兼容 API。

【两个阶段的显存纪律】（老哥硬约束）
阶段 A 只有 llama-server 在显存里；全量英文生成+自检通过后 stop，
并用 nvidia-smi 确认显存回落到基线，才放行阶段 B（H3）。两者绝不共存。

【实测待办 —— 小六/实施时在目标机器确认】
- llama-server.exe 的实际路径（Windows：f:\\llama 下，具体可执行文件名）
- GGUF 模型目录（f:\\llama\\models，8 个模型，界面手选具体哪个）
- --ctx-size / --n-gpu-layers 的参数名与取值范围（不同 llama.cpp 版本略有差异）
- /health 端点是否可用（新版有；老版可用 GET / 或 /v1/models 探测）
"""
from __future__ import annotations
import os
import subprocess
import time
import signal
import json
import urllib.request
import urllib.error
from dataclasses import dataclass
from typing import Optional, List


@dataclass
class LaunchConfig:
    exe_path: str              # llama-server.exe 绝对路径
    model_path: str            # GGUF 模型绝对路径
    port: int = 8080
    ctx_size: int = 16384      # 8K/16K/32K/64K
    n_gpu_layers: int = -1     # -1=全部放GPU；按显存调（0=纯CPU）
    host: str = "127.0.0.1"
    extra_args: List[str] = None

    def command(self) -> List[str]:
        cmd = [
            self.exe_path,
            "--model", self.model_path,
            "--port", str(self.port),
            "--host", self.host,
            "--ctx-size", str(self.ctx_size),
            "--n-gpu-layers", str(self.n_gpu_layers),
        ]
        if self.extra_args:
            cmd += self.extra_args
        return cmd


class LlamaServer:
    """llama.cpp server 进程管理器。"""

    def __init__(self, cfg: LaunchConfig, logger=None):
        self.cfg = cfg
        self.proc: Optional[subprocess.Popen] = None
        self.log = logger or (lambda msg: print(msg, flush=True))
        self.base_url = f"http://{cfg.host}:{cfg.port}"

    # ---------- 启动 ----------
    def start(self, wait_timeout: int = 180) -> None:
        if self.proc and self.proc.poll() is None:
            self.log("[llama] 已在运行，跳过启动")
            return
        cmd = self.cfg.command()
        self.log(f"[llama] 启动: {' '.join(cmd)}")
        # Windows 下不要 CREATE_NO_WINDOW 以外的复杂处理；标准启动即可
        self.proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.log(f"[llama] PID={self.proc.pid}，等待就绪…")
        t0 = time.time()
        while time.time() - t0 < wait_timeout:
            if self.proc.poll() is not None:
                out = self.proc.stdout.read() if self.proc.stdout else ""
                raise RuntimeError(f"[llama] 进程提前退出(code={self.proc.returncode}):\n{out[-2000:]}")
            if self.health():
                self.log(f"[llama] 就绪（耗时 {time.time()-t0:.1f}s）")
                return
            time.sleep(2)
        raise TimeoutError(f"[llama] {wait_timeout}s 内未就绪")

    def health(self) -> bool:
        """探测服务是否就绪。优先 /health，退回 /v1/models。"""
        for path in ("/health", "/v1/models"):
            try:
                with urllib.request.urlopen(self.base_url + path, timeout=3) as r:
                    return r.status == 200
            except Exception:
                continue
        return False

    # ---------- OpenAI 兼容调用 ----------
    def chat(self, system: str, user: str, temperature: float = 0.3,
             max_tokens: int = 2048, timeout: int = 120) -> str:
        """调 /v1/chat/completions，返回 assistant 文本。"""
        payload = {
            "model": "local-model",
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
            # 推理模型(Qwen3.5 等)默认把输出全放进 reasoning_content、
            # content 为空且 tokens 被思考耗尽 -> 翻译全废。实测关闭思考后
            # content 直接返回干净 JSON。该字段对非推理模型无副作用(被忽略)。
            "chat_template_kwargs": {"enable_thinking": False},
        }
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.base_url + "/v1/chat/completions", data=data,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                obj = json.load(r)
            msg = obj["choices"][0]["message"]
            content = (msg.get("content") or "").strip()
            # 兜底: 万一某些模板仍把结果放 reasoning_content, 取用它
            if not content:
                content = (msg.get("reasoning_content") or "").strip()
            return content
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            raise RuntimeError(f"[llama] HTTP {e.code}: {body[:500]}")

    # ---------- 上下文升档重启 ----------
    def bump_context_and_restart(self) -> None:
        """检测到溢出/截断时升一档 ctx-size 并重启。8K->16K->32K->64K。"""
        ladder = [8192, 16384, 32768, 65536]
        cur = self.cfg.ctx_size
        nxt = next((x for x in ladder if x > cur), None)
        if nxt is None:
            self.log("[llama] 已是最大上下文档(64K)，无法再升")
            return
        self.log(f"[llama] 上下文升档 {cur} -> {nxt}，重启服务")
        self.stop()
        self.cfg.ctx_size = nxt
        self.start()

    # ---------- 停止 + 显存回收 ----------
    def stop(self, verify_vram: bool = True) -> None:
        if not self.proc or self.proc.poll() is not None:
            self.log("[llama] 进程未运行")
            return
        self.log(f"[llama] 停止 PID={self.proc.pid}")
        try:
            if os.name == "nt":
                # Windows：taskkill 强杀进程树
                subprocess.run(["taskkill", "/PID", str(self.proc.pid),
                                "/T", "/F"], capture_output=True)
            else:
                self.proc.send_signal(signal.SIGTERM)
                try:
                    self.proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
        except Exception as e:
            self.log(f"[llama] 停止异常(忽略继续): {e}")
        self.proc = None
        time.sleep(2)  # 给驱动释放显存的时间
        if verify_vram:
            self.log(f"[llama] 显存状态:\n{vram_snapshot()}")

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *a):
        self.stop()


def vram_snapshot() -> str:
    """取当前 GPU 显存占用快照（nvidia-smi），供交接点核验。"""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=index,memory.used,memory.total",
             "--format=csv,noheader"],
            capture_output=True, text=True, timeout=10).stdout.strip()
        return out or "(nvidia-smi 无输出)"
    except FileNotFoundError:
        return "(未找到 nvidia-smi，可能无 NVIDIA GPU)"
    except Exception as e:
        return f"(nvidia-smi 失败: {e})"


def wait_vram_baseline(baseline_mb: int, tol_mb: int = 512,
                       timeout: int = 60, logger=None) -> bool:
    """阶段切换前：等待显存回落到基线附近。baseline_mb 由 start 前采样。"""
    log = logger or print
    t0 = time.time()
    while time.time() - t0 < timeout:
        used = _used_vram_mb()
        if used is not None and used <= baseline_mb + tol_mb:
            log(f"[vram] 已回落到基线 {used}MB（基线{baseline_mb}MB）")
            return True
        time.sleep(3)
    log("[vram] 超时未回落到基线，禁止进入阶段 B")
    return False


def _used_vram_mb() -> Optional[int]:
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10).stdout.strip().splitlines()
        return max(int(line.strip()) for line in out if line.strip())
    except Exception:
        return None


if __name__ == "__main__":
    # 冒烟测试：不真的起服务，只打印命令与显存基线
    cfg = LaunchConfig(
        exe_path=r"f:\llama\llama-server.exe",
        model_path=r"f:\llama\models\qwen.gguf",
        ctx_size=16384,
    )
    print("命令预览:", " ".join(cfg.command()))
    print("显存基线:", vram_snapshot())
