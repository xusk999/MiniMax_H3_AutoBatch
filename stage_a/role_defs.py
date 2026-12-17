# -*- coding: utf-8 -*-
"""
role_defs —— 角色定义块解析 + 单一真源映射（阶段 B 前置，2026-12-16 老哥拍板版）

【为什么有这个模块】
老哥 2026-12-16 拍板：中文版分镜列表「前」单独放一块「角色定义」，程序解析出
角色清单，配合人工上传图片与人工确认映射；"程序自己判断哪些镜出现"（别名匹配
画面）属阶段 A，本轮不做。本模块只做确定性的纯程序活：

  1. parse_role_defs()     解析「角色定义」块 -> [RoleDef(name, code, costume)]
  2. 代号规则（写死规格，见 CODE_RE / CODE_SPEC）
  3. count_appearances()   从单一真源反算每个角色的实际出镜镜数
  4. enforce_single_ref()  过渡镜强制单 ref（程序执行，不是口头建议）
  5. sync_shot_refs()      以 manifest.shot_refs（文件名）为真源，同步 config.shot_refs（代号）
  6. parse_manual_map()    人工确认映射文本 -> 逐镜文件名（支持两种写法 + 区间展开）
  7. validate_mapping()    跑前强校验：代号有定义/图片存在/≤2ref/过渡镜单ref/两表一致

【代号规格（写死，勿随意改）】
  类别字母：F=女主  M=男主  S=配角  N=中立/群众
  单角色换装：X1/X2/X3  —— 末位数字=换装序号，角色代号=X
  同类多角色：X11/X12/X13 + X21/X22/X23
              —— 倒数第2位=组内角色序号，末位=换装序号
  例：F1 女主换装1；F11 女主①换装1；F21 女主②换装1；M1 男主换装1
  「世代」只是换装的示例语义，普适语义=同一角色在不同镜的不同服装。

【单一真源】
  manifest.shot_refs（镜号->文件名列表）是唯一真源；
  config.shot_refs（镜号->代号列表）由它经 images[file].name -> 角色代号 派生。
  两份表不再各写各的，杜绝串脸。
"""
from __future__ import annotations
import re
from dataclasses import dataclass, field
from typing import Dict, List, Tuple

# ============ 代号规格 ============
CODE_RE = re.compile(r"^[FMSN]\d{1,2}$")
CODE_SPEC = (
    "类别字母：F=女主 M=男主 S=配角 N=中立/群众；"
    "单角色换装 X1/X2/X3（末位=换装号）；"
    "同类多角色 X11/X12/X13 + X21/X22/X23（倒数第2位=角色序号，末位=换装号）。"
)
CATEGORY_NAME = {"F": "女主", "M": "男主", "S": "配角", "N": "中立/群众"}

# 角色定义块标题：## 角色定义 / # 角色定义 / ## 一、角色定义 等
ROLE_HEAD_RE = re.compile(r"^#{1,5}\s*[〇零一二三四五六七八九十\d、.\s]*角色定义[^\n]*$")
ANY_HEAD_RE = re.compile(r"^#{1,5}\s")
SHOT_HEAD_RE = re.compile(r"^#{2,5}\s*(?:镜头|第)\s*\d+\s*镜?")


@dataclass
class RoleDef:
    name: str            # 角色名（与上传图片时登记的中文名一致）
    code: str            # 完整代号 F1/F11/M1...
    costume: str = ""    # 服装描述（注入 def，强化换装/同脸锚）
    aliases: List[str] = field(default_factory=list)  # 备用别名（供阶段 A 用，本轮不参与映射）

    @property
    def category(self) -> str:
        return self.code[0]

    @property
    def role_key(self) -> str:
        """角色组 key：单角色 F1->F；多角色 F11->F1（供按角色统计）。"""
        return self.code[:2] if len(self.code) == 3 else self.code[0]


@dataclass
class ParseReport:
    roles: List[RoleDef]
    errors: List[str] = field(default_factory=list)


def _split_row(line: str) -> List[str]:
    """把 '| A | B | C |' 或 'A | B | C' 拆成 ['A','B','C']。"""
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [x.strip() for x in s.split("|")]


def _is_sep_row(cells: List[str]) -> bool:
    return bool(cells) and all(re.fullmatch(r":?-{2,}:?", c or "") for c in cells)


def _is_header_row(cells: List[str]) -> bool:
    if not cells:
        return True
    head = cells[0]
    return ("角色名" in head or "角色" == head.strip()) and ("代号" in "".join(cells) or "服装" in "".join(cells))


def parse_role_defs(md_text: str) -> ParseReport:
    """解析中文版.md 中的「角色定义」块，返回角色清单。

    识别规则：
      - 找到匹配 ROLE_HEAD_RE 的标题行，从下一行开始收集；
      - 遇到镜头标题或另一个非「角色定义」的标题即停止；
      - 每行按 | 切成 2~3 段：角色名 | 代号 [| 服装描述]；
      - 跳过表头行与 --- 分隔行；代号不合规的行记 error 并跳过。
    """
    lines = md_text.splitlines()
    roles: List[RoleDef] = []
    errors: List[str] = []
    i = 0
    found = False
    while i < len(lines):
        if ROLE_HEAD_RE.match(lines[i].strip()):
            found = True
            i += 1
            break
        i += 1
    if not found:
        return ParseReport(roles, ["未找到「角色定义」块（本轮 B 允许缺失，走旧逻辑）"])

    while i < len(lines):
        line = lines[i].rstrip()
        st = line.strip()
        if not st:
            i += 1
            continue
        if SHOT_HEAD_RE.match(st) or (ANY_HEAD_RE.match(st) and not ROLE_HEAD_RE.match(st)):
            break
        if "|" not in st:
            i += 1
            continue
        cells = _split_row(st)
        if _is_sep_row(cells) or _is_header_row(cells):
            i += 1
            continue
        if len(cells) < 2:
            i += 1
            continue
        name, code = cells[0].strip(), cells[1].strip()
        costume = cells[2].strip() if len(cells) >= 3 else ""
        # @single 控制行：单ref镜声明（可在任意列），不进角色表，由调用方另取
        if name.startswith("@") or code.startswith("@") or any(c.startswith("@") for c in cells):
            i += 1
            continue
        if not CODE_RE.match(code):
            errors.append(f"代号格式非法: {name} -> {code}（应为 {CODE_SPEC}）")
            i += 1
            continue
        # 规范稿里「白浅（素素）」这类括号别名归一：主名入表、别名进 aliases，
        # 供 gen_role_map 写 config.role_aliases（A 段全局别名表单一直源）。
        main_name, aliases = _split_name_aliases(name)
        roles.append(RoleDef(name=main_name, code=code, costume=costume, aliases=aliases))
        i += 1
    if not roles and not errors:
        errors.append("「角色定义」块解析到 0 个角色")
    return ParseReport(roles, errors)


def parse_single_ref_shots(md_text: str) -> List[int]:
    """从角色定义块的 @single 行解析过渡镜号，如 '@single | 39,57-60'。"""
    out: List[int] = []
    in_block = False
    for line in md_text.splitlines():
        st = line.strip()
        if ROLE_HEAD_RE.match(st):
            in_block = True
            continue
        if in_block and (SHOT_HEAD_RE.match(st) or (ANY_HEAD_RE.match(st) and not ROLE_HEAD_RE.match(st))):
            break
        if not in_block or "|" not in st:
            continue
        cells = _split_row(st)
        if any(c.strip().startswith("@single") for c in cells):
            spec = cells[-1].strip()
            out.extend(_expand_shot_spec(spec))
    return sorted(set(out))


def _expand_shot_spec(spec: str) -> List[int]:
    """'39,57-60' -> [39,57,58,59,60]。"""
    nums: List[int] = []
    for part in re.split(r"[,，\s]+", spec.strip()):
        part = part.strip()
        if not part:
            continue
        m = re.fullmatch(r"(\d+)\s*[-~至]\s*(\d+)", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if a <= b and b - a <= 200:
                nums.extend(range(a, b + 1))
            continue
        if part.isdigit():
            nums.append(int(part))
    return nums


# ============ 角色名归一化（括号后缀/空格/间隔号） ============
# 场景：定义块写「女主·第一世（幽冥戏仙）」，上传图片登记名写「女主·第一世」，
# 两者本意同一角色，但严格相等匹配会判「未登记」。归一化后统一比对。
_PAREN_RE = re.compile(r"[（(][^）)]*[）)]")          # 中文/英文括号及其内容
_SEP_CHARS = "·・.．・•"                            # 常见间隔号，统一成 ·


def norm_name(s: str) -> str:
    """角色名归一化：去括号后缀、去所有空白、间隔号统一成 ·、全角转半角数字字母。

    例：'女主·第一世（幽冥戏仙）' -> '女主·第一世'
        '女主·第一世'            -> '女主·第一世'   （两者归一后相等）
        '女主 第一世'            -> '女主·第一世'   （空格当间隔号）
    """
    s = str(s or "").strip()
    s = _PAREN_RE.sub("", s)                         # 去括号及其中内容
    for ch in _SEP_CHARS:
        if ch != "·":
            s = s.replace(ch, "·")
    s = re.sub(r"\s+", "·", s)                       # 空白也当间隔号
    s = re.sub(r"·+", "·", s).strip("·")
    # 全角字母数字 -> 半角
    s = "".join(chr(ord(c) - 0xFEE0) if 0xFF01 <= ord(c) <= 0xFF5E else c for c in s)
    return s


# ============ 旧稿末尾「不规范角色说明」识别（L0 纯程序，2026-12-16 v3）============
# 边界（老哥授权第2条）：只识别稿子里【明确写出来的角色说明段】，
# 绝不从画面正文凭空猜角色。三生三世test.md 末尾长这样：
#   1. **白浅 / 素素**（同一人，两个身份）
#   2. **夜华**
#   5. **阿离（糯米团子）**
#   8. **年长上仙（旁白交代真相）** 配角群演：仙娥、仙官……
#   👉 核心出镜主角：**6 位**（白浅、夜华、……） 加上天君、上仙就是 8 个……
#   如果你做 AI 视频，优先保证：白浅、夜华、…… 这 5 个统一脸……

# 角色说明段标题（# 这份…主要角色清单： / ## 角色清单 / 主要角色： 等）
ROLE_LIST_HEAD_RE = re.compile(r"^#{0,4}\s*.*(?:主要角色|角色清单|人物清单|角色列表)[^\n]*$")
# 编号列表项：1. **白浅 / 素素**（同一人） / 2、**夜华**
ROLE_ITEM_RE = re.compile(r"^\s*\d+\s*[.、．)）]\s*\*\*(.+?)\*\*(.*)$")
ROLE_ITEM_PLAIN_RE = re.compile(r"^\s*\d+\s*[.、．)）]\s*([^\s（(]+)\s*(.*)$")
# 群演/背景行（不单独建模）
EXTRA_RE = re.compile(r"群演|配角群演|背景|群众|不用单独建模|不需要建模")
# 旁白/画外信号
OFFSCREEN_HINT = ("旁白", "画外", "voiceover", "off-screen", "交代真相")


@dataclass
class LooseRole:
    name: str                # 主名（规范名，如 白浅）
    aliases: List[str]       # 别名（如 素素、糯米团子）
    offscreen: bool = False  # 疑似画外/旁白 -> 进 who/voice 不建 ref
    priority: str = ""       # 优先级标注（核心主角/按需），供人工确认
    raw: str = ""


@dataclass
class LooseRoleReport:
    roles: List[LooseRole]
    group_cast: List[str]    # 群演名单（不进角色表）
    errors: List[str] = field(default_factory=list)


def _split_name_aliases(head: str) -> Tuple[str, List[str]]:
    """'白浅 / 素素' -> ('白浅', ['素素'])；'阿离（糯米团子）' -> ('阿离', ['糯米团子'])。

    括号里若是说明句（同一人/旁白交代真相/位 等）不当别名；短词（<=8字）才当别名。
    """
    # 先把说明性括号剥掉，别名性括号（如糯米团子）留着拆
    def _keep_alias_paren(m):
        inner = m.group(1)
        if len(inner) <= 8 and not any(k in inner for k in
                                       ("同一人", "身份", "交代", "旁白", "主角", "统一脸", "位")):
            return "（" + inner + "）"     # 留作别名，下面一并拆
        return ""                          # 说明句：丢弃
    cleaned = re.sub(r"[（(]([^）)]+)[）)]", _keep_alias_paren, head)
    parts = [p.strip() for p in re.split(r"[/／、,，]|[（(]|[）)]", cleaned) if p.strip()]
    if not parts:
        return "", []
    name = parts[0]
    aliases = [p for p in parts[1:] if p and p != name]
    return name, aliases


def _extract_offscreen_note(tail: str) -> Tuple[bool, List[str]]:
    """从编号项尾部抽画外信号与括号别名。返回 (offscreen, 括号里像别名的词)。"""
    off = any(k.lower() in tail.lower() for k in OFFSCREEN_HINT)
    parenthetical = re.findall(r"[（(]([^）)]+)[）)]", tail)
    aliases = []
    for p in parenthetical:
        # 括号里是「同一人，两个身份」「旁白交代真相」这类说明——不当别名；
        # 只有短词（<=6字且不含说明动词）才可能是别名，如（糯米团子）
        if len(p) <= 8 and not any(k in p for k in ("同一人", "身份", "交代", "旁白", "主角", "统一脸", "位")):
            aliases.append(p.strip())
    return off, aliases


def parse_loose_role_list(md_text: str) -> LooseRoleReport:
    """解析中文稿末尾不规范角色说明段，输出结构化角色候选（L0，不建 ref）。

    识别规则：
      - 定位「主要角色/角色清单」标题，从其下开始收集编号列表项；非列表内容跳过；
      - 加粗名（**白浅 / 素素**）拆主名+斜杠别名；括号短词补别名；
      - 含旁白/画外词的项标 offscreen（进 who/voice，不建 ref）；
      - 「群演：仙娥、仙官…」行单独收集，不进角色表；
      - 「核心主角 N 位」「优先保证…统一脸」行解析优先级标注。
    边界：只看说明段里明确列出的角色，绝不扫描正文画面。
    """
    lines = md_text.splitlines()
    roles: List[LooseRole] = []
    group_cast: List[str] = []
    errors: List[str] = []
    in_block = False
    priority_line = ""

    for line in lines:
        st = line.strip()
        if ROLE_LIST_HEAD_RE.match(st):
            in_block = True
            continue
        if not in_block:
            continue
        # 遇到明显的正文/新章节标题就停
        if re.match(r"^#{1,5}\s*(?:镜头|第|第一段|第二段|第三段)", st):
            break
        # 优先级/核心主角说明行（整行是说明句，不含编号角色项时才当优先级行）
        if ("核心" in st or "优先" in st or "统一脸" in st) and not ROLE_ITEM_RE.match(st):
            priority_line += " " + st
            continue

        def _collect_groupcast(text: str):
            """从『群演：仙娥、仙官…』里抽群演名，去掉括号注解。"""
            gc = re.split(r"群演|配角群演|：|:", text)
            gtail = gc[-1].strip() if gc else ""
            for nm in re.split(r"[、,，]", gtail):
                nm = re.sub(r"[（(][^）)]*[）)]", "", nm).strip("（）。() 、")  # 去括号注解
                if nm and len(nm) <= 8 and not re.search(r"\d|位|建模|统一脸", nm):
                    group_cast.append(nm)

        # 编号角色项（优先于纯群演行：一行可能既是角色项又带群演说明）
        m = ROLE_ITEM_RE.match(st) or ROLE_ITEM_PLAIN_RE.match(st)
        if m:
            head, tail = m.group(1).strip(), (m.group(2) or "").strip()
            name, aliases = _split_name_aliases(head)
            if name:
                # 画外判定看 head+tail（含 head 括号"旁白交代真相"）；
                # 但别名只从 head 抽——tail 里的括号可能是同行群演说明（如"侍女（素锦侍女）"），
                # 不该混进角色别名。head 的括号别名已在 _split_name_aliases 里抽过。
                off, _ = _extract_offscreen_note(head + " " + tail)
                priority = ""
                if name in priority_line or any(a in priority_line for a in aliases):
                    priority = "优先统一脸" if "优先" in priority_line else "核心"
                roles.append(LooseRole(name=name, aliases=aliases, offscreen=off,
                                       priority=priority, raw=st))
            # 本行若同时带群演说明，单独抽群演（不覆盖角色）
            if EXTRA_RE.search(tail):
                _collect_groupcast(tail)
            continue
        # 纯群演/配角行（无编号角色项）
        if EXTRA_RE.search(st):
            _collect_groupcast(st)
            continue

    group_cast = list(dict.fromkeys(group_cast))

    if not roles and in_block:
        errors.append("找到角色说明段但未解析出任何编号角色项")
    return LooseRoleReport(roles=roles, group_cast=group_cast, errors=errors)


def loose_roles_to_defs(loose: LooseRoleReport, code_hint: Dict[str, str] = None) -> Tuple[List[RoleDef], List[str]]:
    """把旧稿识别出的角色候选转成规范 RoleDef（代号需人工/调用方确认）。

    - offscreen 角色不建 ref（返回时剔除），由调用方放进 who/voice；
    - 别名写进 RoleDef.aliases 供 A 阶段全局别名表用；
    - code_hint 提供 {name: code} 时用之，否则按出现顺序 F/M/N  tentative 代号（待人工确认）。
    """
    code_hint = code_hint or {}
    out: List[RoleDef] = []
    notes: List[str] = []
    for i, lr in enumerate(loose.roles, 1):
        if lr.offscreen:
            notes.append(f"{lr.name}（画外/旁白）-> 只进 who/voice，不建 ref")
            continue
        code = code_hint.get(lr.name) or f"F{i}"
        out.append(RoleDef(name=lr.name, code=code, costume="", aliases=list(lr.aliases)))
    for nm in loose.group_cast:
        notes.append(f"群演 {nm} -> 不单独建模，不进角色表")
    return out, notes


def role_index(roles: List[RoleDef]) -> Tuple[Dict[str, str], Dict[str, RoleDef]]:
    """返回 (name->code, code->RoleDef)。

    name->code 的 key 同时含【原名】与【归一化名】，两套都能查到：
    严格相等的旧调用不受影响；带括号后缀/空格差异的新数据走归一化命中。
    """
    by_name: Dict[str, str] = {}
    by_code: Dict[str, RoleDef] = {}
    for r in roles:
        by_name[r.name] = r.code
        k = norm_name(r.name)
        if k and k not in by_name:
            by_name[k] = r.code
        by_code[r.code] = r
    return by_name, by_code


def _image_name_to_code(manifest: dict, by_name: Dict[str, str]) -> Tuple[Dict[str, str], List[str]]:
    """images[file].name -> code；返回 (file->code, 未映射文件名)。"""
    file2code: Dict[str, str] = {}
    missing: List[str] = []
    for fname, info in (manifest.get("images") or {}).items():
        nm = (info or {}).get("name") or fname
        code = by_name.get(nm) or by_name.get(norm_name(nm))
        if code:
            file2code[fname] = code
        else:
            missing.append(fname)
    return file2code, missing


def sync_shot_refs(cfg: dict, manifest: dict, roles: List[RoleDef]) -> Tuple[dict, List[str]]:
    """以 manifest.shot_refs（文件名）为真源，派生 config.shot_refs（代号）。

    返回 (cfg_refs, warnings)。不修改入参。
    """
    by_name, _ = role_index(roles)
    file2code, missing = _image_name_to_code(manifest, by_name)
    cfg_refs: Dict[str, List[str]] = {}
    warns = [f"图片未绑定角色定义（不进映射）: {m}" for m in missing]
    for n, files in (manifest.get("shot_refs") or {}).items():
        codes = [file2code[f] for f in (files or []) if f in file2code]
        cfg_refs[str(n)] = codes
    return cfg_refs, warns


def count_appearances(manifest: dict, roles: List[RoleDef]) -> Dict[str, dict]:
    """从单一真源反算每个角色的出镜次数（实际挂图镜数，映射后的产物）。"""
    by_name, by_code = role_index(roles)
    file2code, _ = _image_name_to_code(manifest, by_name)
    shots: Dict[str, List[int]] = {c: [] for c in by_code}
    for n, files in (manifest.get("shot_refs") or {}).items():
        try:
            ni = int(n)
        except (ValueError, TypeError):
            continue
        for f in (files or []):
            c = file2code.get(f)
            if c:
                shots.setdefault(c, []).append(ni)
    return {
        c: {"code": c, "name": by_code[c].name, "count": len(v),
            "shots": sorted(v), "costume": by_code[c].costume}
        for c, v in shots.items()
    }


def enforce_single_ref(shot_refs: Dict[str, List], single_shots: List[int]) -> Tuple[dict, List[int]]:
    """过渡镜强制单 ref：对 single_shots 里的镜号，只保留第 1 个 ref。

    返回 (新 shot_refs, 被裁剪的镜号列表)。入参不变。
    """
    ss = set(int(x) for x in single_shots)
    out: Dict[str, List] = {}
    trimmed: List[int] = []
    for n, refs in shot_refs.items():
        try:
            ni = int(n)
        except (ValueError, TypeError):
            out[str(n)] = list(refs or [])
            continue
        refs = list(refs or [])
        if ni in ss and len(refs) > 1:
            out[str(n)] = refs[:1]
            trimmed.append(ni)
        else:
            out[str(n)] = refs
    return out, trimmed


def parse_manual_map(text: str, roles: List[RoleDef], manifest: dict) -> Tuple[dict, List[str], List[int]]:
    """解析人工确认的映射文本，返回 (sheet_refs 镜号->文件名, errors, single_shots)。

    支持两种行写法，可混用；镜号支持 '5-8' 区间：
      A) 按镜：  '3: F1, M1'        —— 第3镜挂 女主换装1 + 男主换装1
      B) 按角色：'F1: 1,2,3,5-8'    —— 女主换装1 出现在这些镜
      C) 单ref： '@single: 39,57-60' —— 过渡镜声明
    代号->图片：从 manifest.images 里 name 与角色名一致的文件取；一个代号多图取第一张并告警。
    """
    by_name, by_code = role_index(roles)
    code2file: Dict[str, str] = {}
    errs: List[str] = []
    for fname, info in (manifest.get("images") or {}).items():
        nm = (info or {}).get("name") or fname
        c = by_name.get(nm) or by_name.get(norm_name(nm))
        if c and c not in code2file:
            code2file[c] = fname

    sheet: Dict[int, List[str]] = {}
    single_shots: List[int] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("//"):
            continue
        if ":" not in line and "：" not in line:
            continue
        sep = ":" if ":" in line else "："
        left, right = line.split(sep, 1)
        left, right = left.strip(), right.strip()
        if left.startswith("@single"):
            single_shots.extend(_expand_shot_spec(right))
            continue
        # 判断是"按镜"还是"按角色"
        if left.isdigit():
            shots = [int(left)]
            codes = [c.strip() for c in re.split(r"[,，\s]+", right) if c.strip()]
            mode = "shot"
        elif CODE_RE.match(left):
            codes = [left]
            shots = _expand_shot_spec(right)
            mode = "role"
        else:
            errs.append(f"无法解析行: {raw}")
            continue
        for c in codes:
            if not CODE_RE.match(c):
                errs.append(f"非法代号: {c}（{raw}）")
                continue
            if c not in by_code:
                errs.append(f"代号未在角色定义块中声明: {c}（{raw}）")
                continue
            f = code2file.get(c)
            if not f:
                errs.append(f"代号 {c} 无对应图片（检查图片登记的角色名）")
                continue
            for n in shots:
                if f not in sheet.setdefault(n, []):
                    sheet[n].append(f)
    out = {str(k): v for k, v in sorted(sheet.items())}
    return out, errs, sorted(set(single_shots))


# 单镜 ref 硬上限（2026-12-16 老哥拍板 v3）：三人同镜不拆镜，ComfyUI 工作流物理上限 3 张图；
# 4 人同镜直接拦。旧铁律是 ≤2，v3 起写死封顶 3（放宽到 3，超过即拦）。
MAX_REFS_PER_SHOT = 3


def validate_mapping(cfg: dict, manifest: dict, roles: List[RoleDef],
                     single_shots: List[int], max_refs: int = MAX_REFS_PER_SHOT) -> Tuple[bool, List[str]]:
    """跑前强校验：代号有定义 / 图片存在 / md5 / ≤3ref / 过渡镜单ref / 两表一致。

    纯数据层校验，不依赖 ComfyUI。返回 (ok, errors)。
    max_refs 默认 3（v3 写死封顶）；传入更小值可收紧（旧项目回归测试用 2）。
    """
    errs: List[str] = []
    by_name, by_code = role_index(roles)
    images = manifest.get("images") or {}
    file2code, unbound = _image_name_to_code(manifest, by_name)
    mf_refs = manifest.get("shot_refs") or {}
    cfg_refs = cfg.get("shot_refs") or {}
    ss = set(int(x) for x in single_shots)

    if roles and unbound:
        errs.append("以下图片角色名未在角色定义块声明: " + ",".join(unbound))

    for n in sorted(set(list(mf_refs.keys()) + list(cfg_refs.keys())), key=lambda x: int(x) if str(x).isdigit() else 9999):
        files = list(mf_refs.get(str(n), mf_refs.get(n, [])) or [])
        codes = list(cfg_refs.get(str(n), cfg_refs.get(n, [])) or [])
        ni = int(n) if str(n).isdigit() else -1

        # 1) ref ≤ 3（v3：三人同镜允许，4人直接拦）
        if len(files) > max_refs:
            errs.append(f"镜{n} ref={len(files)} > {max_refs}（单镜最多 {max_refs} 人，4人同镜工作流接不了）")
        # 2) 过渡镜单 ref
        if ni in ss and len(files) > 1:
            errs.append(f"镜{n} 为过渡镜（单ref），实际 {len(files)} ref")
        # 3) 文件名存在 + md5 形态
        for f in files:
            if f not in images:
                errs.append(f"镜{n} 引用的图片 {f} 不在 manifest.images")
                continue
            info = images[f] or {}
            md5 = str(info.get("md5") or "")
            if md5 and ("请" in md5 or len(md5) < 8) and len(md5) != 32:
                errs.append(f"镜{n} 图片 {f} 的 md5 异常: {md5}")
        # 4) 代号都有定义
        for c in codes:
            if roles and c not in by_code:
                errs.append(f"镜{n} 代号 {c} 在角色定义块无定义")
        # 5) 两表一致（单一真源）
        expect_codes = [file2code.get(f) for f in files if f in file2code]
        if roles and codes != expect_codes:
            errs.append(f"镜{n} 两表不一致: manifest->代号 {expect_codes} vs config {codes}")

    return (not errs), errs


if __name__ == "__main__":
    sample = """## 角色定义
| 角色名 | 代号 | 服装描述 |
|---|---|---|
| 女主·一世 | F11 | 浅粉纱裙，长发银步摇 |
| 女主·二世 | F12 | 素白道袍，玉簪束发 |
| 男主 | M1 | 玄色锦袍，束发 |
| 老者 | S1 | 灰布长衫 |
| @single | 39,57-60 |

## 镜头 1
- 画面：略
"""
    rep = parse_role_defs(sample)
    print("角色:", [(r.name, r.code, r.costume) for r in rep.roles])
    print("错误:", rep.errors)
    print("单ref镜:", parse_single_ref_shots(sample))
