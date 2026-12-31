#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""read_supervisor.py —— 监督 AI 阅读的脚本

根据 AI 实际执行过的 shell 命令，还原它「真正看到」了文献的哪些行，
生成逐行高亮的可视化报告，量化「读了多少、读了哪些片段」。

核心思想
--------
AI 声称「读完了」时，往往只 grep 了几个关键词。本脚本把「阅读」降级为
一个可审计的代理指标：某一行内容是否进入过某条命令的 stdout（即 AI 可见输出）。

两条命令永远不相等：
    cat paper.txt              # 全文都进了输出 -> 算读全文
    grep -c "医疗" paper.txt   # 只输出数字 3      -> 一个字都没读

用法
----
    # 事后审计：一次性解析一批历史命令
    python3 read_supervisor.py audit -t paper.txt -c commands.log -o report.html

    # 实时监督：监听一个命令日志文件，报告自动刷新（浏览器 2s 自动重载）
    python3 read_supervisor.py watch -t paper.txt -l ~/.ai_cmd.log -o report.html

原文支持 txt / markdown / pdf（pdf 通过 pdftotext 抽取，需安装 poppler-utils）。
"""

import argparse
import html
import os
import re
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass, field

# --------------------------------------------------------------------------- #
# 常量
# --------------------------------------------------------------------------- #

READ_FULL = {"cat", "nl", "bat"}          # 顺序输出全文
HEAD = {"head"}
TAIL = {"tail"}
SED = {"sed"}
AWK = {"awk", "mawk", "gawk"}
GREP = {"grep", "egrep", "rg", "ripgrep"}
PYTHON = {"python", "python3", "python3.11", "python3.10", "ipython"}
PAGER = {"less", "more", "view", "vim", "vi", "nano", "emacs", "pg"}
META = {"wc", "ls", "file", "stat", "du", "md5sum", "sha1sum", "sha256sum", "find"}

# 需要从命令里剥掉的前缀（它们不改变读取语义）
PREFIXES = {"env", "sudo", "command", "nohup", "nice", "time", "xargs", "sh", "bash", "zsh", "-c"}

ALL_KNOWN = (READ_FULL | HEAD | TAIL | SED | AWK | GREP | PYTHON | PAGER | META)


# --------------------------------------------------------------------------- #
# 数据结构
# --------------------------------------------------------------------------- #

@dataclass
class ParsedCommand:
    idx: int = -1                       # 在命令日志中的序号（1-based）
    raw: str = ""                       # 清洗后的命令原文
    method: str = "none"                # cat/head/tail/sed/awk/grep/python/pager/meta/none/unknown
    ranges: list = field(default_factory=list)   # [(start, end), ...] 1-based 闭区间
    uncertain: bool = False             # 是否无法静态确定
    note: str = ""                      # 说明文字


# --------------------------------------------------------------------------- #
# 文本加载（自动识别格式）
# --------------------------------------------------------------------------- #

def load_text(path):
    """返回 (text_lines, total_lines, source_desc)。"""
    path = os.path.abspath(path)
    if not os.path.exists(path):
        raise FileNotFoundError(path)
    lower = path.lower()
    if lower.endswith(".pdf"):
        try:
            out = subprocess.run(
                ["pdftotext", "-layout", path, "-"],
                capture_output=True, text=True, timeout=120,
            )
            if out.returncode != 0:
                raise RuntimeError("pdftotext 失败: " + out.stderr.strip())
            text = out.stdout
            desc = "pdf (pdftotext 抽取)"
        except FileNotFoundError:
            raise RuntimeError("处理 PDF 需要 poppler-utils（pdftotext），请先安装")
    else:
        with open(path, "rb") as f:
            raw = f.read()
        text = None
        for enc in ("utf-8", "gbk", "latin-1"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            raise RuntimeError("无法识别文件编码")
        desc = os.path.splitext(path)[1] or "txt"
    lines = text.splitlines()
    return lines, len(lines), desc


# --------------------------------------------------------------------------- #
# 工具函数
# --------------------------------------------------------------------------- #

def clean_command_line(line):
    """清洗一条命令日志，去掉 history 编号 / zsh 时间戳等杂质。"""
    line = line.strip()
    if not line:
        return None
    # zsh extended history: ": 1700000000:0;cmd"
    m = re.match(r"^:\s*\d+:\d+;(.*)$", line)
    if m:
        line = m.group(1).strip()
    # bash history 编号: "  123  cmd"（编号后跟至少两个空格）
    m = re.match(r"^\s*\d{1,6}\s{2,}(.+)$", line)
    if m:
        line = m.group(1).strip()
    # 去掉常见的日志时间戳前缀 "2026-12-31 14:00:00 cmd"
    m = re.match(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}\s+(.+)$", line)
    if m:
        line = m.group(1).strip()
    return line or None


def split_tokens(s):
    try:
        return shlex.split(s)
    except ValueError:
        # 引号不匹配，退化为按空白切分
        return s.split()


def token_refers_target(tok, target_name):
    if not tok:
        return False
    tok = tok.rstrip("/")
    return tok == target_name or os.path.basename(tok) == target_name


def mentions_target(s, target_name):
    # 负向后顾只排除"文件名字符"（字母/数字/_/./-），不排除路径分隔符 /，
    # 这样绝对路径 /workspace/example/paper.txt 也能正确匹配 paper.txt
    return re.search(r"(?<![A-Za-z0-9_.\-])" + re.escape(target_name) + r"(?![A-Za-z0-9_.\-])", s) is not None


def extract_cmd_name(tokens):
    """从 token 列表里定位真正的命令名，剥掉 env/sudo 等前缀。"""
    for i, t in enumerate(tokens):
        if not t:
            continue
        base = os.path.basename(t)
        if base in PREFIXES:
            continue
        if base in ALL_KNOWN:
            return base
        # 遇到第一个看起来像命令的 token（非 flag）
        if not t.startswith("-"):
            return base
    return None


def split_pipeline(cmd):
    """把管道命令按 '|' 切成若干 stage。"""
    toks = split_tokens(cmd)
    if "|" not in toks:
        return [cmd]
    stages = []
    cur = []
    for t in toks:
        if t == "|":
            stages.append(" ".join(cur))
            cur = []
        else:
            cur.append(t)
    if cur:
        stages.append(" ".join(cur))
    return stages


# --------------------------------------------------------------------------- #
# 各命令解析
# --------------------------------------------------------------------------- #

def _numeric_head_tail(tokens, default=10):
    """解析 head/tail 的行数参数：-n N 或旧式 -N。"""
    for i, t in enumerate(tokens[1:]):
        if t == "-n" or t == "--lines":
            if i + 2 < len(tokens):
                v = tokens[i + 2]
                if v.isdigit():
                    return int(v)
        m = re.match(r"^--lines=(\d+)$", t)
        if m:
            return int(m.group(1))
        m = re.match(r"^-(\d+)$", t)
        if m:
            return int(m.group(1))
    return default


def parse_cat_head_tail(cmd_name, tokens, L):
    if cmd_name in READ_FULL:
        note = "分页输出可能被截断，按全文计" if cmd_name == "bat" else ""
        return "cat", [(1, L)], False, note
    if cmd_name in HEAD:
        n = _numeric_head_tail(tokens)
        return "head", [(1, min(n, L))], False, ""
    if cmd_name in TAIL:
        # tail -n +N 表示从第 N 行到最后
        for i, t in enumerate(tokens):
            m = re.match(r"^\+(\d+)$", t)
            if m:
                return "tail", [(min(int(m.group(1)), L), L)], False, ""
            m = re.match(r"^-n\+(\d+)$", t)
            if m:
                return "tail", [(min(int(m.group(1)), L), L)], False, ""
        n = _numeric_head_tail(tokens)
        return "tail", [(max(1, L - n + 1), L)], False, ""
    return None


def sed_ranges(script, L, print_mode):
    """提取 sed 脚本里的 A,Bp / Np（print_mode）或 A,Bd / Nd（delete）。"""
    letter = "p" if print_mode else "d"
    ranges = []
    # A,B 形式
    for m in re.finditer(r"(\d+|\$)\s*,\s*(\d+|\$)\s*" + letter + r"\b", script):
        a = L if m.group(1) == "$" else int(m.group(1))
        b = L if m.group(2) == "$" else int(m.group(2))
        ranges.append((min(a, b), max(a, b)))
    # 单行 Np / Nd（避免重复匹配已在 A,B 里的）
    for m in re.finditer(r"(?<![\d,])" + r"(\d+)\s*" + letter + r"\b", script):
        ranges.append((int(m.group(1)), int(m.group(1))))
    return ranges


def parse_sed(tokens, L):
    script = None
    for t in tokens[1:]:
        if t.startswith("-") and t != "-n" and t != "-e":
            continue
        if t == "-n" or t == "-e":
            continue
        script = t
        break
    if script is None:
        return "sed", [(1, L)], False, "sed 未指定脚本，按全读计"
    has_n = "-n" in tokens
    if has_n:
        r = sed_ranges(script, L, print_mode=True)
        if r:
            return "sed", r, False, ""
        # -n 但无显式 p：可能 s///p 或空输出，无法静态确定
        return "sed", [], True, "sed -n 无明确 p 地址，输出范围无法静态确定"
    # 无 -n：默认打印全部，减去被删除的 d 段
    d = sed_ranges(script, L, print_mode=False)
    if not d:
        return "sed", [(1, L)], False, ""
    # 用 d 段切割出保留的行
    kept = _complement(d, L)
    return "sed", kept, False, ""


def _complement(ranges, L):
    """返回 [1, L] 减去 ranges 后的行区间。"""
    if not ranges:
        return [(1, L)]
    ranges = sorted((max(1, s), min(e, L)) for s, e in ranges if s <= L and e >= 1)
    merged = []
    for s, e in ranges:
        if merged and s <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    out = []
    cur = 1
    for s, e in merged:
        if cur <= s - 1:
            out.append((cur, s - 1))
        cur = e + 1
    if cur <= L:
        out.append((cur, L))
    return out


def awk_ranges(script, L):
    """提取 awk 里 NR/FNR 的行号条件。"""
    ranges = []
    # 复合条件（含 &&）优先，避免与单条件正则重叠匹配
    if "&&" in script:
        for m in re.finditer(r"(?:NR|FNR)\s*(?:>=|>)\s*(\d+)\s*&&\s*(?:NR|FNR)\s*(?:<=|<)\s*(\d+)", script):
            ranges.append((max(1, int(m.group(1))), min(int(m.group(2)), L)))
        for m in re.finditer(r"(?:NR|FNR)\s*(?:<=|<)\s*(\d+)\s*&&\s*(?:NR|FNR)\s*(?:>=|>)\s*(\d+)", script):
            ranges.append((max(1, int(m.group(2))), min(int(m.group(1)), L)))
        return ranges
    # OR 条件（NR==A || NR==B）：多个单点
    if "||" in script:
        for m in re.finditer(r"(?:NR|FNR)\s*==\s*(\d+)", script):
            ranges.append((int(m.group(1)), int(m.group(1))))
        return ranges
    # 单条件
    for m in re.finditer(r"(?:NR|FNR)\s*==\s*(\d+)", script):
        ranges.append((int(m.group(1)), int(m.group(1))))
    for m in re.finditer(r"(?:NR|FNR)\s*>=\s*(\d+)", script):
        ranges.append((int(m.group(1)), L))
    for m in re.finditer(r"(?:NR|FNR)\s*<=\s*(\d+)", script):
        ranges.append((1, int(m.group(1))))
    for m in re.finditer(r"(?:NR|FNR)\s*>\s*(\d+)", script):
        ranges.append((int(m.group(1)) + 1, L))
    for m in re.finditer(r"(?:NR|FNR)\s*<\s*(\d+)", script):
        ranges.append((1, int(m.group(1)) - 1))
    return ranges


def parse_awk(tokens, L, text_lines):
    script = None
    for t in tokens[1:]:
        if t.startswith("-") and t != "--":
            continue
        script = t
        break
    if script is None:
        return "awk", [(1, L)], False, ""
    r = awk_ranges(script, L)
    if r:
        return "awk", r, False, ""
    # 形如 /pattern/ 的条件 -> 按 grep 匹配
    m = re.search(r"/([^/]+)/", script)
    if m:
        hits = _grep_hits(m.group(1), "", text_lines)
        return "awk", [(h, h) for h in hits], False, ""
    # 无条件（如 awk '{print}'）
    return "awk", [(1, L)], False, ""


def _grep_hits(pattern, flags, text_lines):
    """在 text_lines 上执行 grep 语义，返回命中行号列表。"""
    if "F" in flags:
        pat = re.escape(pattern)
    else:
        pat = pattern
    try:
        rx = re.compile(pat, re.IGNORECASE if "i" in flags else 0)
    except re.error:
        rx = re.compile(re.escape(pattern), re.IGNORECASE if "i" in flags else 0)
    if "w" in flags:
        rx = re.compile(r"(?<!\w)(?:" + pat + r")(?!\w)",
                        re.IGNORECASE if "i" in flags else 0)
    hits = [i + 1 for i, ln in enumerate(text_lines) if rx.search(ln)]
    if "v" in flags:
        allset = set(range(1, len(text_lines) + 1))
        hits = sorted(allset - set(hits))
    return hits


def _grep_pattern(tokens, target_name):
    """从 grep tokens 提取匹配模式，正确跳过 -A/-B/-C/-m 等带值 flag。"""
    i = 1
    n = len(tokens)
    while i < n:
        t = tokens[i]
        if t == "--":
            i += 1
            while i < n:
                if not token_refers_target(tokens[i], target_name):
                    return tokens[i]
                i += 1
            return None
        if t.startswith("--"):
            if "=" not in t and t in ("--after-context", "--before-context",
                                      "--context", "--max-count"):
                i += 2
            else:
                i += 1
            continue
        if t.startswith("-") and len(t) > 1:
            body = t[1:]
            if body == "e":
                return tokens[i + 1] if i + 1 < n else None
            if body[0] in "ABCm":
                # 带值 flag：-A3 内联，或 -A 3 下一个 token
                if len(body) > 1 and body[1:].isdigit():
                    i += 1
                else:
                    i += 2
                continue
            i += 1
            continue
        # 位置参数
        if token_refers_target(t, target_name):
            i += 1
            continue
        return t
    return None


def parse_grep(stage_str, tokens, target_name, L, text_lines):
    flags = set()
    for m in re.finditer(r"(?<![A-Za-z])-([niwvcloEF]+)", stage_str):
        flags.update(m.group(1))
    A = B = C = 0
    for key in ("C", "A", "B"):
        m = re.search(r"-" + key + r"\s*(\d+)", stage_str)
        if m:
            v = int(m.group(1))
            if key == "A":
                A = v
            elif key == "B":
                B = v
            else:
                C = v
    # pattern
    pattern = None
    m = re.search(r"-e\s*['\"]?([^'\"]+?)['\"]?(?=\s|$)", stage_str)
    if m:
        pattern = m.group(1)
    else:
        pattern = _grep_pattern(tokens, target_name)
    if pattern is None:
        return "grep", [], True, "无法提取 grep 匹配模式"
    if "c" in flags or "l" in flags:
        return "meta", [], False, "grep -c/-l 只输出计数或文件名，未读取正文内容"
    hits = _grep_hits(pattern, flags, text_lines)
    # 上下文扩展
    if A or B or C:
        before = B or C
        after = A or C
        expanded = set()
        for h in hits:
            lo = max(1, h - before)
            hi = min(L, h + after)
            expanded.update(range(lo, hi + 1))
        hits = sorted(expanded)
    note = "仅输出匹配片段，未输出整行" if "o" in flags else ""
    return "grep", [(h, h) for h in hits], False, note


def parse_python(cmd_str, target_name, L):
    """启发式解析 python 脚本的读取切片；无法确定则如实标注 uncertain。"""
    note = ""
    # .read()[:N] —— 按字符切片，不是行
    m = re.search(r"\.read\(\)\s*\[\s*:\s*(\d+)\s*\]", cmd_str)
    if m:
        return "python", [], True, f"脚本用 .read()[:{m.group(1)}] 按字符切片，行范围无法确定"
    # readlines()[A:B] / splitlines()[A:B]
    m = re.search(r"(?:readlines|splitlines)\(\)\s*\[\s*(\d*)\s*:\s*(\d*)\s*\]", cmd_str)
    if m:
        a = int(m.group(1)) if m.group(1) else 1
        b = int(m.group(2)) if m.group(2) else L
        a = max(1, a + 1)   # 0-based 索引转 1-based 行号
        b = min(L, b)
        return "python", [(a, b)], True, "python 行切片为启发式推断（0-based -> 1-based）"
    # lines[A:B]
    m = re.search(r"\blines\s*\[\s*(\d+)\s*:\s*(\d+)\s*\]", cmd_str)
    if m:
        a = max(1, int(m.group(1)) + 1)
        b = min(L, int(m.group(2)))
        return "python", [(a, b)], True, "python 行切片为启发式推断"
    # range(A, B) 用于行号遍历
    m = re.search(r"\brange\(\s*(\d+)\s*,\s*(\d+)\s*\)", cmd_str)
    if m:
        return "python", [(max(1, int(m.group(1))), min(L, int(m.group(2)) - 1))], True, "python range() 行号遍历为启发式推断"
    # islice(file, A, B)
    m = re.search(r"\bislice\s*\([^,]+,\s*(\d+)\s*,\s*(\d+)\s*\)", cmd_str)
    if m:
        return "python", [(max(1, int(m.group(1)) + 1), min(L, int(m.group(2))))], True, "python islice 切片为启发式推断"
    if "open(" in cmd_str or "readlines" in cmd_str or ".read(" in cmd_str:
        return "python", [], True, "python 脚本读取，覆盖范围无法静态确定，请人工核对"
    return "python", [], True, "python 脚本读取，覆盖范围无法静态确定"


def parse_pager(tokens):
    return "pager", [], True, "交互式分页（less/more/vim 等），无法追踪实际浏览范围"


# --------------------------------------------------------------------------- #
# 管道约束
# --------------------------------------------------------------------------- #

def merge_intervals(ranges):
    """合并重叠/相邻区间。"""
    if not ranges:
        return []
    ranges = sorted(ranges)
    merged = []
    for s, e in ranges:
        if merged and s <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return [tuple(x) for x in merged]


def apply_constraint(ranges, method, uncertain, note, stage, L, text_lines):
    """根据管道下游 stage 收缩/降级已读范围。"""
    toks = split_tokens(stage)
    if not toks:
        return ranges, method, uncertain, note
    cmd = extract_cmd_name(toks)
    if cmd in HEAD:
        n = _numeric_head_tail(toks)
        return _take_head(ranges, n), method, uncertain, note
    if cmd in TAIL:
        n = _numeric_head_tail(toks)
        return _take_tail(ranges, n), method, uncertain, note
    if cmd in ("wc",) or (cmd in GREP and _grep_count_flag(stage)):
        # 末端只输出计数 -> 内容没有到达 AI 可见输出
        return [], "meta", False, note + "（管道末端只输出计数，内容未进入可见输出）"
    if cmd in GREP:
        # 下游 grep 过滤
        stage_tokens = toks
        _m, hits_ranges, _unc, _n2 = parse_grep(stage, stage_tokens, "__none__", L, text_lines)
        hit_set = set()
        for s, e in hits_ranges:
            hit_set.update(range(s, e + 1))
        filtered = []
        for s, e in ranges:
            for ln in range(s, e + 1):
                if ln in hit_set:
                    filtered.append((ln, ln))
        return merge_intervals(filtered), method, uncertain, note
    if cmd in SED:
        # 下游 sed -n 'A,Bp'
        script = None
        for t in toks[1:]:
            if t == "-n" or t == "-e":
                continue
            if t.startswith("-"):
                continue
            script = t
            break
        if script and "-n" in toks:
            r = sed_ranges(script, L, print_mode=True)
            if r:
                keep = set()
                for s, e in r:
                    keep.update(range(s, e + 1))
                return [(ln, ln) for s, e in ranges for ln in range(s, e + 1) if ln in keep], method, uncertain, note
    if cmd in AWK:
        r = awk_ranges(_script_of(toks), L)
        if r:
            keep = set()
            for s, e in r:
                keep.update(range(s, e + 1))
            return [(ln, ln) for s, e in ranges for ln in range(s, e + 1) if ln in keep], method, uncertain, note
    # sort/uniq/tr/cut 等：改变的是呈现形式，行集合不变
    return ranges, method, uncertain, note


def _grep_count_flag(stage):
    return bool(re.search(r"(?<![A-Za-z])-[A-Za-z]*[cl][A-Za-z]*", stage))


def _script_of(toks):
    for t in toks[1:]:
        if not t.startswith("-"):
            return t
    return ""


def _take_head(ranges, n):
    out = []
    cnt = 0
    for s, e in ranges:
        if cnt >= n:
            break
        take = min(e - s + 1, n - cnt)
        out.append((s, s + take - 1))
        cnt += take
    return out


def _take_tail(ranges, n):
    out = []
    cnt = 0
    for s, e in reversed(ranges):
        if cnt >= n:
            break
        take = min(e - s + 1, n - cnt)
        out.append((e - take + 1, e))
        cnt += take
    return sorted(out)


# --------------------------------------------------------------------------- #
# 主解析入口
# --------------------------------------------------------------------------- #

def parse_one(raw, target_name, L, text_lines):
    """解析单条命令，返回 ParsedCommand。"""
    cmd_line = clean_command_line(raw)
    if not cmd_line:
        return None
    pc = ParsedCommand(raw=cmd_line, method="none", ranges=[], uncertain=False, note="")
    if not mentions_target(cmd_line, target_name):
        pc.note = "未引用目标文件"
        return pc

    stages = split_pipeline(cmd_line)

    # 定位引用目标文件的 stage（优先文件参数；其次 < target 重定向；再次 python 内联）
    read_i = None
    read_toks = None
    read_cmd = None
    for i, st in enumerate(stages):
        toks = split_tokens(st)
        # 文件参数或 < target 重定向
        if any(token_refers_target(t, target_name) for t in toks) or \
           re.search(r"<\s*" + re.escape(target_name), st):
            read_i = i
            read_toks = toks
            read_cmd = extract_cmd_name(toks)
            break
        if extract_cmd_name(toks) in PYTHON:
            read_i = i
            read_toks = toks
            read_cmd = "python"
            break

    if read_i is None:
        pc.method = "unknown"
        pc.uncertain = True
        pc.note = "命令引用了目标文件，但无法定位读取方式"
        return pc

    stage_str = stages[read_i]

    # ---- 分派解析 ----
    if read_cmd in READ_FULL | HEAD | TAIL:
        method, ranges, unc, note = parse_cat_head_tail(read_cmd, read_toks, L)
    elif read_cmd in SED:
        method, ranges, unc, note = parse_sed(read_toks, L)
    elif read_cmd in AWK:
        method, ranges, unc, note = parse_awk(read_toks, L, text_lines)
    elif read_cmd in GREP:
        method, ranges, unc, note = parse_grep(stage_str, read_toks, target_name, L, text_lines)
    elif read_cmd in PYTHON:
        method, ranges, unc, note = parse_python(stage_str, target_name, L)
    elif read_cmd in PAGER:
        method, ranges, unc, note = parse_pager(read_toks)
    elif read_cmd in META:
        method, ranges, unc, note = "meta", [], False, "仅元数据/计数，未读取正文内容"
    else:
        method, ranges, unc, note = "unknown", [], True, "未知命令类型"

    # 应用管道下游约束
    for st in stages[read_i + 1:]:
        ranges, method, unc2, note = apply_constraint(ranges, method, unc, note, st, L, text_lines)

    pc.method = method
    pc.ranges = merge_intervals(ranges)
    pc.uncertain = unc
    pc.note = note
    return pc


# --------------------------------------------------------------------------- #
# 覆盖合并与统计
# --------------------------------------------------------------------------- #

def build_coverage(parsed_list, L):
    """返回 (read_count, first_source, stats)。"""
    read_count = [0] * L
    first_source = [None] * L  # (cmd_idx, method)
    segments_all = []
    n_effective = 0
    n_meta = 0
    n_uncertain = 0
    n_none = 0
    for pc in parsed_list:
        if pc.method in ("none",):
            n_none += 1
            continue
        if pc.method == "meta":
            n_meta += 1
            continue
        if pc.uncertain:
            n_uncertain += 1
        else:
            n_effective += 1
        # uncertain 但带有启发式 ranges 的命令，其片段仍计入覆盖
        for s, e in pc.ranges:
            segments_all.append((s, e))
            for ln in range(s, e + 1):
                if 1 <= ln <= L:
                    read_count[ln - 1] += 1
                    if first_source[ln - 1] is None:
                        first_source[ln - 1] = (pc.idx, pc.method)

    read_lines = sum(1 for c in read_count if c > 0)
    coverage = (read_lines / L) if L else 0.0
    segments = merge_intervals(segments_all)
    stats = {
        "total": L,
        "read": read_lines,
        "unread": L - read_lines,
        "coverage": coverage,
        "segments": segments,
        "n_commands": len(parsed_list),
        "n_effective": n_effective,
        "n_meta": n_meta,
        "n_uncertain": n_uncertain,
        "n_none": n_none,
    }
    return read_count, first_source, stats


# --------------------------------------------------------------------------- #
# HTML 报告
# --------------------------------------------------------------------------- #

def _esc(s):
    return html.escape(s, quote=False)


def generate_report(target_name, text_lines, read_count, first_source, parsed_list, stats,
                    auto_refresh=False):
    L = stats["total"]
    cov_pct = stats["coverage"] * 100

    # 正文行
    body_rows = []
    for i, line in enumerate(text_lines):
        ln = i + 1
        cnt = read_count[i]
        src = first_source[i]
        if cnt == 0:
            cls = "ln unread"
            badge = ""
        else:
            cls = "ln read r" + str(min(cnt, 4))
            method = src[1] if src else ""
            tag = ""
            if method == "grep":
                tag = '<span class="hit-tag">关键词命中</span>'
            elif method == "python":
                tag = '<span class="py-tag">脚本</span>'
            badge = tag
        title = f"第 {ln} 行 · 被读取 {cnt} 次" + (f"（首次来自命令 #{src[0]}）" if src else "")
        body_rows.append(
            f'<div class="{cls}" title="{title}"><span class="num">{ln}</span>'
            f'<span class="txt">{_esc(line) if line else "&nbsp;"}</span>{badge}</div>'
        )
    body_html = "\n".join(body_rows)

    # 覆盖率 mini-bar（SVG，每行一个像素块）
    bar_cells = []
    for i in range(L):
        if read_count[i] > 0:
            bar_cells.append(f'<rect x="{i}" y="0" width="1" height="20"/>')
    bar_svg = (
        f'<svg class="minibar" viewBox="0 0 {max(L,1)} 20" preserveAspectRatio="none">'
        + "".join(bar_cells) + "</svg>"
    )

    # 已读片段表
    seg_rows = []
    for s, e in stats["segments"]:
        nlines = e - s + 1
        # 找来源
        srcs = sorted({first_source[ln - 1][0] for ln in range(s, e + 1)
                       if first_source[ln - 1]})
        src_str = ", ".join(f"#{x}" for x in srcs[:6]) + ("…" if len(srcs) > 6 else "")
        seg_rows.append(
            f"<tr><td>{s}–{e}</td><td>{nlines}</td><td>{src_str}</td></tr>"
        )
    seg_table = ("<table><thead><tr><th>行号区间</th><th>行数</th>"
                 "<th>来源命令</th></tr></thead><tbody>" +
                 "".join(seg_rows) + "</tbody></table>") if seg_rows else "<p class='muted'>无任何已读片段</p>"

    # 命令明细表
    cmd_rows = []
    for pc in parsed_list:
        if pc.method == "none":
            continue
        m = pc.method
        if m == "meta":
            verdict = '<span class="v-meta">未读内容</span>'
        elif pc.uncertain:
            verdict = '<span class="v-unc">范围不确定</span>'
        else:
            nlines = sum(e - s + 1 for s, e in pc.ranges)
            verdict = f'<span class="v-read">读 {nlines} 行</span>'
        rng = ", ".join(f"{s}–{e}" for s, e in pc.ranges[:4]) or "—"
        if len(pc.ranges) > 4:
            rng += "…"
        cmd_rows.append(
            f"<tr><td>{pc.idx}</td><td class='mono'>{_esc(pc.raw)}</td>"
            f"<td>{verdict}</td><td>{rng}</td><td class='muted'>{_esc(pc.note)}</td></tr>"
        )
    cmd_table = ("<table><thead><tr><th>#</th><th>命令</th><th>判定</th>"
                 "<th>覆盖行</th><th>说明</th></tr></thead><tbody>" +
                 "".join(cmd_rows) + "</tbody></table>") if cmd_rows else "<p class='muted'>无命令</p>"

    refresh = '<meta http-equiv="refresh" content="2">' if auto_refresh else ""

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{refresh}
<title>AI 阅读监督报告 · {_esc(target_name)}</title>
<style>
:root {{
  --bg: #f6f7f9; --card: #ffffff; --fg: #1f2328; --muted: #8b949e;
  --border: #e1e4e8; --unread-bg: #eef0f3; --unread-fg: #9aa1a9;
  --r1: #d9f1de; --r2: #b3e3bc; --r3: #8bd49a; --r4: #5ec477;
  --read-fg: #1a4d2e; --hit: #f59e0b; --py: #7c3aed; --mono-bg: #f0f2f5;
}}
body.dark {{
  --bg: #0d1117; --card: #161b22; --fg: #e6edf3; --muted: #8b949e;
  --border: #30363d; --unread-bg: #1c2128; --unread-fg: #6e7681;
  --r1: #123c24; --r2: #174a2c; --r3: #1e5c37; --r4: #2a7a47;
  --read-fg: #b8e6c6; --hit: #d29922; --py: #a371f7; --mono-bg: #1c2128;
}}
* {{ box-sizing: border-box; }}
body {{ margin: 0; font-family: -apple-system, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
  background: var(--bg); color: var(--fg); }}
.wrap {{ max-width: 980px; margin: 0 auto; padding: 24px 20px 60px; }}
h1 {{ font-size: 22px; margin: 0 0 4px; }}
.sub {{ color: var(--muted); font-size: 13px; margin-bottom: 18px; }}
.cards {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; margin-bottom: 16px; }}
.card {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; }}
.card .k {{ color: var(--muted); font-size: 12px; }}
.card .v {{ font-size: 26px; font-weight: 700; margin-top: 4px; }}
.card .v small {{ font-size: 14px; font-weight: 500; }}
.bar-wrap {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; margin-bottom: 18px; }}
.bar-label {{ display: flex; justify-content: space-between; color: var(--muted); font-size: 12px; margin-bottom: 8px; }}
.minibar {{ width: 100%; height: 20px; border-radius: 4px; background: var(--unread-bg); }}
.minibar rect {{ fill: var(--r3); }}
.legend {{ font-size: 12px; color: var(--muted); margin-top: 8px; display: flex; gap: 14px; flex-wrap: wrap; }}
.sw {{ width: 12px; height: 12px; border-radius: 3px; display: inline-block; vertical-align: -2px; margin-right: 4px; }}
.text {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; overflow: hidden; margin-bottom: 18px; }}
.ln {{ display: flex; gap: 12px; padding: 1px 12px; font-family: ui-monospace, "SFMono-Regular", Menlo, Consolas, monospace; font-size: 13px; line-height: 1.6; }}
.ln .num {{ width: 44px; flex: none; text-align: right; color: var(--muted); user-select: none; }}
.ln .txt {{ white-space: pre-wrap; word-break: break-word; }}
.ln.unread {{ background: var(--unread-bg); color: var(--unread-fg); }}
.ln.read {{ color: var(--read-fg); }}
.ln.r1 {{ background: var(--r1); }} .ln.r2 {{ background: var(--r2); }}
.ln.r3 {{ background: var(--r3); }} .ln.r4 {{ background: var(--r4); }}
.hit-tag, .py-tag {{ margin-left: 10px; align-self: center; font-size: 11px; padding: 0 6px; border-radius: 4px; color: #fff; white-space: nowrap; }}
.hit-tag {{ background: var(--hit); }} .py-tag {{ background: var(--py); }}
h2 {{ font-size: 16px; margin: 26px 0 10px; }}
table {{ width: 100%; border-collapse: collapse; background: var(--card); border: 1px solid var(--border); border-radius: 10px; overflow: hidden; font-size: 13px; }}
th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); vertical-align: top; }}
th {{ background: var(--mono-bg); color: var(--muted); font-weight: 600; }}
tr:last-child td {{ border-bottom: none; }}
.mono {{ font-family: ui-monospace, Menlo, Consolas, monospace; font-size: 12px; }}
.muted {{ color: var(--muted); }}
.v-read {{ color: #2ea043; }} .v-meta {{ color: var(--muted); }} .v-unc {{ color: var(--hit); }}
body.dark .v-read {{ color: #3fb950; }}
.top-btn {{ float: right; background: var(--card); border: 1px solid var(--border); color: var(--fg);
  border-radius: 8px; padding: 6px 12px; cursor: pointer; font-size: 13px; }}
</style>
</head>
<body>
<div class="wrap">
  <button class="top-btn" onclick="document.body.classList.toggle('dark')">深色 / 浅色</button>
  <h1>AI 阅读监督报告</h1>
  <div class="sub">目标文件：{_esc(target_name)} · 共 {L} 行 · 解析 {stats['n_commands']} 条命令</div>

  <div class="cards">
    <div class="card"><div class="k">总行数</div><div class="v">{L}</div></div>
    <div class="card"><div class="k">已读行数</div><div class="v">{stats['read']}</div></div>
    <div class="card"><div class="k">覆盖率</div><div class="v">{cov_pct:.1f}<small>%</small></div></div>
    <div class="card"><div class="k">已读片段数</div><div class="v">{len(stats['segments'])}</div></div>
    <div class="card"><div class="k">未读行数</div><div class="v">{stats['unread']}</div></div>
  </div>

  <div class="bar-wrap">
    <div class="bar-label"><span>逐行覆盖（绿色 = 已读，灰 = 未读）</span><span>{stats['read']}/{L}</span></div>
    {bar_svg}
    <div class="legend">
      <span><span class="sw" style="background:var(--unread-bg)"></span>未读</span>
      <span><span class="sw" style="background:var(--r2)"></span>已读（越深 = 读的次数越多）</span>
      <span><span class="sw" style="background:var(--hit)"></span>关键词命中（grep 扫到的行）</span>
      <span><span class="sw" style="background:var(--py)"></span>脚本读取</span>
    </div>
  </div>

  <h2>正文标注</h2>
  <div class="text">{body_html}</div>

  <h2>已读片段清单（{len(stats['segments'])} 段）</h2>
  {seg_table}

  <h2>命令明细</h2>
  {cmd_table}

  <p class="muted" style="margin-top:18px;font-size:12px;">
    说明：本报告统计的是「某一行内容是否进入过命令的可见输出」，是阅读的物理接触代理指标，
    不代表语义理解。标注为「范围不确定」的命令（交互式分页、python 脚本等）需要人工复核。
    共 {stats['n_meta']} 条命令只碰元数据（wc/grep -c 等）、{stats['n_uncertain']} 条命令范围不确定。
  </p>
</div>
</body>
</html>"""


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def _resolve_text_arg(args):
    lines, L, desc = load_text(args.text)
    target_name = os.path.basename(args.text)
    return lines, L, desc, target_name


def _analyze(target_name, L, text_lines, raw_commands):
    parsed = []
    for i, raw in enumerate(raw_commands, start=1):
        pc = parse_one(raw, target_name, L, text_lines)
        if pc:
            pc.idx = i
            parsed.append(pc)
    read_count, first_source, stats = build_coverage(parsed, L)
    return parsed, read_count, first_source, stats


def _write_report(args, target_name, L, text_lines, parsed, read_count, first_source, stats,
                  auto_refresh=False):
    html_out = generate_report(target_name, text_lines, read_count, first_source, parsed,
                               stats, auto_refresh=auto_refresh)
    out_path = args.output
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(html_out)
    return out_path


def cmd_audit(args):
    lines, L, desc, target_name = _resolve_text_arg(args)
    with open(args.commands, "r", encoding="utf-8", errors="replace") as f:
        raw_commands = [ln for ln in f.read().splitlines() if ln.strip()]
    parsed, read_count, first_source, stats = _analyze(target_name, L, lines, raw_commands)
    out = _write_report(args, target_name, L, lines, parsed, read_count, first_source, stats)
    _print_summary(target_name, L, desc, stats, out)


def cmd_watch(args):
    lines, L, desc, target_name = _resolve_text_arg(args)
    parsed, read_count, first_source, stats = _analyze(target_name, L, lines, [])
    log_path = args.log
    pos = 0
    if os.path.exists(log_path):
        pos = os.path.getsize(log_path)
    print(f"[watch] 监听命令日志 {log_path}，报告实时输出到 {args.output}（Ctrl+C 退出）")
    _write_report(args, target_name, L, lines, parsed, read_count, first_source, stats,
                  auto_refresh=True)
    try:
        while True:
            if args.once:
                break
            try:
                with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                    f.seek(pos)
                    data = f.read()
                    pos += len(data)
            except FileNotFoundError:
                data = ""
            if data:
                new_lines = [ln for ln in data.splitlines() if ln.strip()]
                if new_lines:
                    for raw in new_lines:
                        pc = parse_one(raw, target_name, L, lines)
                        if pc:
                            pc.idx = len(parsed) + 1
                            parsed.append(pc)
                    read_count, first_source, stats = build_coverage(parsed, L)
                    _write_report(args, target_name, L, lines, parsed, read_count,
                                  first_source, stats, auto_refresh=True)
                    print(f"[{time.strftime('%H:%M:%S')}] 新增 {len(new_lines)} 条命令，"
                          f"已读 {stats['read']}/{L}（{stats['coverage']*100:.1f}%）")
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\n[watch] 已停止。")


def _print_summary(target_name, L, desc, stats, out):
    print(f"目标文件：{target_name}（{desc}），共 {L} 行")
    print(f"已读行数：{stats['read']} / {L}（覆盖率 {stats['coverage']*100:.1f}%）")
    print(f"已读片段：{len(stats['segments'])} 段；未读 {stats['unread']} 行")
    print(f"命令统计：有效读取 {stats['n_effective']} 条，仅元数据 {stats['n_meta']} 条，"
          f"范围不确定 {stats['n_uncertain']} 条")
    print(f"报告已生成：{out}")


def main(argv=None):
    p = argparse.ArgumentParser(description="监督 AI 阅读：根据命令还原读过的片段并可视化")
    sub = p.add_subparsers(dest="cmd", required=True)

    pa = sub.add_parser("audit", help="事后审计：一次性解析命令日志")
    pa.add_argument("-t", "--text", required=True, help="被阅读的原文（txt/md/pdf）")
    pa.add_argument("-c", "--commands", required=True, help="命令日志文件（每行一条命令）")
    pa.add_argument("-o", "--output", default="report.html", help="输出 HTML 报告路径")
    pa.set_defaults(func=cmd_audit)

    pw = sub.add_parser("watch", help="实时监督：监听命令日志文件")
    pw.add_argument("-t", "--text", required=True, help="被阅读的原文（txt/md/pdf）")
    pw.add_argument("-l", "--log", required=True, help="要监听的命令日志文件路径")
    pw.add_argument("-o", "--output", default="report.html", help="输出 HTML 报告路径")
    pw.add_argument("--interval", type=float, default=0.5, help="轮询间隔秒数（默认 0.5）")
    pw.add_argument("--once", action="store_true", help="只处理当前已有日志后退出")
    pw.set_defaults(func=cmd_watch)

    args = p.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
