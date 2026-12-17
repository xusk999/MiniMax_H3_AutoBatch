# MiniMax H3 AutoBatch

一份写清楚的**中文分镜提示词**，自动完成 **中文规范化 → 英文七段式 → 语义机检 → ComfyUI H3 批量出片** 的全流程工具链。两阶段严格串行，全程本地运行，大模型用完即停，不常驻显存。

纯 Python 标准库实现（`http.server` / `urllib` / `json` 等），**无需 pip 安装任何第三方依赖**。带一个本地网页控制台，配置、传图、翻译、抽查、批量出片、停止/续跑都在浏览器里点。

> 面向 MiniMax H3（参考图生视频）工作流。提示词采用固定的七段式结构，规则（台词容器、零否定词、禁音乐、闭嘴兜底、ref≤2 等）由代码注入，不交给模型自觉。

---

## 目录

- [它能做什么](#它能做什么)
- [核心设计](#核心设计)
- [目录结构](#目录结构)
- [运行环境](#运行环境)
- [llama.cpp 配置](#llamacpp-配置)
- [ComfyUI 工作流要求](#comfyui-工作流要求)
- [快速开始](#快速开始)
- [配置与清单](#配置与清单)
- [网页控制台](#网页控制台)
- [命令行用法](#命令行用法)
- [派活机制（多机分工）](#派活机制多机分工)
- [常见问题](#常见问题)
- [许可](#许可)

---

## 它能做什么

1. **阶段 A（提示词生成）**：把 `input/中文版.md` 逐镜解析 → 用本地 llama.cpp 翻译成英文画面描述 → 套七段式 → 注入规则 → 13+ 项自检 + 语义机检 → 产出唯一权威的 `output/英文版.md`。
2. **阶段 B（批量出片）**：把英文版逐镜注入 ComfyUI H3 工作流（prompt / 宽高 / 帧数 / seed / 参考图 / 补帧开关）→ 提交 → 轮询 → 下载成片 `分镜NNN.mp4`。
3. **网页控制台**：选项目配置、传角色图（自动编号 + md5）、角色矩阵、勾选规则、跑 A 段、逐镜抽查修订、跑 B 段、手动停止、继续剩余、看日志。
4. **派活**：把出片所需的配置 / 清单 / 英文版 / 参考图 / 工作流打成 zip，另一台机器导入后只重映射路径和端口，锁定 seed / 帧数 / ref / 提示词，两台机器同镜号出同样的片。

## 核心设计

- **两阶段严格串行，显存不打架**：阶段 A 只有 llama.cpp 在显存；阶段 B 只有 ComfyUI/H3 在显存。A 段全绿并人工抽查后才放行 B 段；A 段结束自动停模型并确认显存回落。
- **七段式结构**（每镜固定字段）：`Global Negative Prompt` / `subject_definitions` / `summary` / `retention_analysis` / `detailed_description` / `overall_soundscape` / `non_diegetic_music`。
- **规则代码注入**：台词原样保留在 `<d>...</d>`（翻译不得改中文）、画外独白闭嘴兜底、零否定词、满框锚、禁背景音乐、字幕压制、ref≤2、口型清理、零慢动作等，作为基础层锁定不可关；风格层按模板（叙事现实 / 跳舞 / MV / 打斗）切换。
- **代号保护法**：中文诗句/台词送模型前替换成 `⟦Sxx⟧`/`⟦Txx⟧` 唯一代号，译文落盘后逐字还原，模型看不到中文就不会误译诗句、不会把诗句里的"无/虽"误当否定词。
- **ref 顺序固化**：参考图按 `defs` 顺序注入 `ref_image_0/1/2`，配合 md5 校验，防止串脸。
- **补帧开关**：控制工作流里 Frame Interpolation 子图是否参与。开=插帧到 48fps；关=SaveVideo 直连 24fps 节点，帧数与时长不变。**网页上选的补帧值会随"开始批量生成"一起提交并写回配置**，无需先点"保存配置"。

## 目录结构

```
MiniMax_H3_AutoBatch/
├── README.md                    本文件
├── requirements.txt             依赖说明（仅标准库）
├── config.example.json          项目配置模板（复制成 <项目名>_config.json 再改）
├── manifest.example.json        图片清单/分镜映射模板
├── stage_a/                     A 段：中文→英文
│   ├── zh_parser.py             中文版.md 解析（逐镜拆字段）
│   ├── model_launcher.py        llama.cpp server 启停 + 显存回收
│   ├── rules.py                 规则表 + 风格模板（单一真相源）
│   ├── translator.py            逐镜 LLM 翻译 + 重试 + 上下文升档
│   ├── assembler.py             七段式组装 + 规则注入
│   ├── semantic_check.py        语义机检（规则短语污染/同镜同脸/具名零ref/形变首句等）
│   ├── selfcheck.py             结构自检
│   ├── pipeline.py              A 段主编排
│   ├── role_defs.py / role_matrix.py / zh_render.py / ...
│   └── autofix.py               机检 FAIL 一键修复建议
├── stage_b/
│   └── batch_engine.py          通用批量引擎（工作流 UI→API、逐镜注入、停止/选镜/续跑）
├── web/
│   ├── app.py                   本地网页服务（标准库 ThreadingHTTPServer，端口 5000）
│   └── jobpack.py               派活包导出/导入
├── templates/index.html         网页界面
├── prompt/H3_译法术语表.json     译法术语表（默认关闭剧情特例，保持通用）
├── examples/                    最小可跑样例（5 镜中文 + 对应英文）
├── docs/实现逻辑技术手册_v0.2.md 设计手册（机制细节、seed 策略、音乐压制经验等）
└── .gitignore
```

## 运行环境

| 项 | 要求 |
|---|---|
| 操作系统 | Windows（路径/盘符按 Windows 写；代码本身是标准库，改路径后 Linux/macOS 亦可） |
| Python | 3.9+（仅标准库，无需 pip install） |
| 本地大模型 | llama.cpp 的 `llama-server`，配一个中文能力较好的 GGUF 模型（如 Qwen 系列） |
| 出片 | ComfyUI + MiniMax H3 参考图生视频自定义节点，且已能手动跑通目标工作流 |
| 浏览器 | 任意现代浏览器，访问 `http://127.0.0.1:5000` |

**显存提醒**：A 段 llama.cpp 与 B 段 ComfyUI/H3 不要同时驻留显存；同一台机器按阶段启停，或用两台机器分工（见派活机制）。

## llama.cpp 配置

在配置文件（如 `示例项目_config.json`）的 `llamacpp` 段填：

```json
"llamacpp": {
  "exe_path": "f:\\llama\\llama-server.exe",        // llama-server 可执行文件绝对路径
  "model_path": "f:\\llama\\models\\Qwen3.5-9B-Q4_K_M.gguf",  // GGUF 模型绝对路径
  "port": 8080,                                     // 本地 API 端口
  "ctx_size": 16384,                                // 上下文档：8192/16384/32768/65536
  "n_gpu_layers": -1                                // 显存分层：-1=全部放 GPU；按显存调
}
```

- 程序会拉起 `llama-server --port ... --ctx-size ... --n-gpu-layers ...`，轮询 `/health`（退回 `/v1/models`）判断就绪，调 `/v1/chat/completions` 翻译。
- 逐镜独立请求，天然只装一镜上下文；检测输出截断/超时会自动升一档 ctx-size 并重启重试。
- A 段结束主动终止进程并用 `nvidia-smi` 确认显存回落到基线。
- 模型下载与 llama.cpp 安装需自行完成（官方 release）；网页里也有输入框可以直接改这些路径。

## ComfyUI 工作流要求

- 目标工作流：**`H3 sigma强化+潜空间放大-x1.5_聊斋小官人v1_无补帧.json`**（即"无补帧版"模板；补帧由程序按开关切换子图 mode，不需要另存一份带补帧的工作流）。
- 工作流必须包含：
  - `MiniMaxH3ReferenceToVideo` 节点（程序注入 prompt / width / height / length / ref 图）；
  - `RandomNoise` 节点（注入 seed）；
  - 一个 `LoadImage` 节点作为 `ref0_node`（默认节点 id `139`，第一张参考图复用它，其余动态新建）；
  - `CreateVideo` → `SaveVideo` 输出链；
  - 一个名为 **Frame Interpolation** 的子图（补帧开关靠切换它的 mode：开=展平参与，关=bypass 透传，SaveVideo 直连 24fps 的 `CreateVideo`）。
- 子图会被程序展平（展开 GetNode/SetNode/Primitive、剔除 bypass、修正 widget 映射）后再提交 `/prompt`，所以 UI 导出的 json 可直接用，不必手动改后端格式。
- 配置里 `wf` 填该 json 的绝对路径；`ref0_node` 必须与工作流里那个 LoadImage 的 id 一致；`img_dir` 填 ComfyUI 的实际读图目录（跑前会把参考图同步过去）。

## 快速开始

### 1. 准备项目

```bash
# 复制配置模板，改成自己的项目名
cp config.example.json 我的项目_config.json
cp manifest.example.json 我的项目_manifest.json
# 把中文分镜提示词放到 input/我的项目.md
```

按上文[配置与清单](#配置与清单)填好路径、llama.cpp、角色定义、逐镜参考图映射。

### 2. 启动网页控制台

```bash
python web/app.py
# 浏览器打开 http://127.0.0.1:5000
```

在网页里选配置 → 填中文版路径 → 传图 → 生成角色矩阵 → 跑阶段 A → 抽查修订 → 跑阶段 B。

### 3. 先离线自测（不启动模型，先验流程）

```bash
python -m stage_a.pipeline --config 我的项目_config.json --offline
```

应产出 `output/英文版.md` 且自检全绿。

## 配置与清单

**`*_config.json`（配置）** 关键字段：

| 字段 | 说明 |
|---|---|
| `input_md` | 中文版提示词路径（相对项目根） |
| `wf` | ComfyUI 工作流 json 绝对路径 |
| `outdir` | 成片保存目录 |
| `img_dir` / `img_src` | ComfyUI 读图目录 / 参考图源目录 |
| `ref0_node` | 复用做第一张 ref 的 LoadImage 节点 id |
| `llamacpp` | 见[llama.cpp 配置](#llamacpp-配置) |
| `style_profile` | 风格模板：叙事现实类 / 跳舞类 / MV 类 / 打斗类 |
| `defs` / `retentions` / `voice` / `who` | 角色定义模板、保留锚、声线、角色代称 |
| `seed_mode` / `base_seed` | `base+N`：每镜 seed = 基数 + 镜号；一经确定全程不动 |
| `frame_interp` | 补帧开关（网页选择会写回这里） |
| `width` / `height` / `upscale` / `ref_image_size` | 出片宽高、潜空间放大倍数、ref 尺寸策略 |
| `zero_slow_motion` | 零慢动作（清掉 slowly / slow motion） |

**`*_manifest.json`（清单，真源）**：
- `images`：文件名 → `{pic, en, md5}`，稳定编号 + md5 锁。
- `shot_refs`：镜号 → 参考图代号列表，顺序 = defs 顺序 = Subject1→Picture1；空 = 零 ref。
- `frames`：镜号 → 帧数（对齐规则 17n+5；默认 107，124 封顶）。
- `seed`：基数锁定；`seed_add` 单镜 A/B 验证用（换后写回 manifest 锁定）。

> seed / 补帧 / ref 顺序一经确定全程不动，这是人物与画面一致性的前提。

## 网页控制台

界面分区：
1. 项目与文件：选配置、填中文版路径、保存配置。
2. 模型设置：llama.cpp 路径、GGUF 模型、ctx 档、GPU 层数。
3. 角色矩阵 / 图片库 / 角色表：上传参考图、映射镜号、人工覆盖。
4. 规则面板：基础层锁定 + 风格层勾选 + 补帧开关。
5. 阶段 A：启动模型 → 生成英文 → 自检 → 停模型；抽查修订英文版；机检。
6. 阶段 B：开始批量生成 / 停止生成 / 继续剩余；只跑指定镜号；自定义成片保存位置。
7. 派活 / 接活；8. 日志。

- **选镜**：阶段 B 输入框支持 `4,6,16`、`1-30`、`4, 20-25`，留空=全片。
- **停止**：硬中断 ComfyUI（`/interrupt` + 清队列）+ 软停标志；正在跑的那镜作废，已完成成片不受影响。
- **继续剩余**：只跑缺失（或 <100KB）的镜，尊重输入框里的自定义镜号。

## 命令行用法

```bash
# A 段离线自测
python -m stage_a.pipeline --config 我的项目_config.json --offline

# A 段真实翻译（需 llama.cpp）
python -m stage_a.pipeline --config 我的项目_config.json

# B 段 dry-run（只跑自检不提交）
python -m stage_b.batch_engine --config 我的项目_config.json --dry-run

# B 段单镜验证 / 全量
python -m stage_b.batch_engine --config 我的项目_config.json --only 1
python -m stage_b.batch_engine --config 我的项目_config.json

# 单镜换 seed 重跑（A/B 验证卡通镜），换后写回 manifest 锁定
python -m stage_b.batch_engine --config 我的项目_config.json --only 24 --seed-add 888888 --force
```

命令行 `--only` / `--seed-add` / `--force` / `--dry-run` 与网页入口一致；网页里选的镜号、补帧值通过 `/api/stage_b/start` 传入。

## 派活机制（多机分工）

一台机器跑阶段 A 后，把出片所需数据打包给另一台机器只跑阶段 B：

1. 网页"派活"填镜号范围（如 `1-10` 或 `1,3,5-8`，留空=整片）→ 生成派活 zip。
   包内：`job.json` + 配置 + 清单 + 英文版全文 + 参考图实体 + 工作流 json（英文版始终整份带，镜号范围写进包里）。
2. 另一台机器导入 zip，只重映射路径/端口；seed、帧数、ref 顺序、提示词、补帧由 md5 校验锁定不动。
3. 导入后自动跑一次等价 dry-run 自检，通过后下拉自动切到派入配置，直接点"开始批量生成"即可（派入方无需再跑翻译）。

## 常见问题

- **私有仓库/拉取报 404**：与本工具无关，多为 GitHub 连接器未装 App；按连接器指引装 `codebuddy-connector` App 并授权对应仓库。
- **关了补帧还是 48fps**：本版本已修复——网页选择的补帧值随开跑一起提交并写回配置。重跑验证前先移走旧 `分镜NNN.mp4`，否则"已存在且 >100KB 自动跳过"会挡住，看到的仍是旧片；关补帧后应为 24fps、时长不变。
- **阶段 A 不放行**：自检/语义机检有 FAIL，按提示逐镜修订英文版后重跑机检。
- **显存没释放**：网页"强制停模型"按钮终止残留 llama 进程；确认显存回落再进阶段 B。
- **串脸**：检查 `manifest.shot_refs` 顺序是否与 `defs` 一致、ref 图 md5 是否匹配；ref≤2。
- **成片跳过不重跑**：默认已存在且 >100KB 的成片会跳过，单镜重跑用 `--force` 或移走旧片。

## 许可

见 `LICENSE`（MIT）。本工具依赖的 llama.cpp、ComfyUI、MiniMax H3 及对应工作流模型各有其自身许可，请遵守各自条款。
