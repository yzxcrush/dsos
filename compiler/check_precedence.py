"""compiler/check_precedence.py -- 扫描 Ds 源码里 mcc10 与 mini(C 优先级) 求值不一致的无括号表达式

背景（2026-11-29）：T2 内核 clear() 失效——源码写 `753664 + i * 2`，mcc10 **无运算符优先级**
（算术层 `* & | + -` 严格左结合）会算成 `(753664 + i) * 2`，而 mini.py 按 C 优先级算成
`753664 + (i * 2)`。于是 T2 产物往错误地址写，清屏无效。同一缺陷还影响 find_fadt() 的
ACPI 表偏移（`rsdt + 36 + i * 4`）。

规则：mcc10 求值 = 移位(`<< >>`)先于算术层；算术层 `* & | + -` 全部同级、严格左结合。
C 规则 = `*` > `+ -` > `<< >>` > `&` > `|`。
两者结果不一致（源码必须加括号）当且仅当存在算子对 i<j（i 先出现）使 C 下 j 优先级更高：
  · i∈{+,-} 且 j==*                （a + b * c）
  · i∈{&,|} 且 j∈{+,-}             （a & b + c）
  · i==| 且 j==&                   （a | b & c）
  · i∈{+,-,&,|,*} 且 j∈{<<,>>}    （a + b << c，mcc10 甚至会解析错位）
其余组合 mcc10 与 C 结果一致。

用法：python compiler/check_precedence.py [文件.ds ...]（默认 ds/kernel.ds）
      python compiler/check_precedence.py --json [文件.ds ...]   # 机器可读输出
退出码：0=无风险，1=发现风险（打印行号与原因）

对外 API（build_dsos.py / verify_all.py 用，不改变上面的 CLI 行为）：
  run_check(paths, quiet=False) -> (hits, missing)
    hits: [{file,line,why,ops,code}, ...]；missing: [Path, ...]（文件不存在）
  scan_text(src, name) / scan_file(path) -> hits
"""
import json
import pathlib
import re
import sys

HERE = pathlib.Path(__file__).resolve().parent
DEFAULT = HERE.parent / "ds" / "kernel.ds"


def strip_line(line):
    out, in_str, i = [], False, 0
    while i < len(line):
        c = line[i]
        if c == '"':
            in_str = not in_str
        if not in_str and c == "/" and i + 1 < len(line) and line[i + 1] == "/":
            break
        out.append(c)
        i += 1
    return "".join(out).rstrip()


def split_top_commas(s):
    parts, depth, cur = [], 0, []
    for ch in s:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return parts


def find_innermost(s):
    groups, depth, start = [], 0, None
    for i, ch in enumerate(s):
        if ch == "(":
            if depth == 0:
                start = i
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0 and start is not None:
                inner = s[start + 1:i]
                if "(" not in inner:
                    groups.append((inner, start, i + 1))
    return groups


def op_seq(expr):
    seq, i = [], 0
    while i < len(expr):
        for op in ("<<", ">>", "&&", "||"):
            if expr.startswith(op, i):
                seq.append(op)
                i += 2
                break
        else:
            if expr[i] in "*&|+-":
                seq.append(expr[i])
            i += 1
    return seq


def mismatch(seq):
    for i in range(len(seq)):
        for j in range(i + 1, len(seq)):
            a, b = seq[i], seq[j]
            if a in ("+", "-") and b == "*":
                return f"{a} 先于 {b}（mcc10 会算成左结合）"
            if a in ("&", "|") and b in ("+", "-"):
                return f"{a} 先于 {b}"
            if a == "|" and b == "&":
                return f"{a} 先于 {b}"
            if a in ("+", "-", "&", "|", "*") and b in ("<<", ">>"):
                return f"{a} 先于 {b}（mcc10 移位绑定更紧/会错位）"
    return None


def check(e):
    hits = []
    for inner, a, b in find_innermost(e):
        for arg in split_top_commas(inner):
            hits += check(arg)
    e2 = e
    while True:
        e3 = re.sub(r"\([^()]*\)", "P", e2)
        if e3 == e2:
            break
        e2 = e3
    seq = op_seq(e2)
    why = mismatch(seq) if len(seq) >= 2 else None
    if why:
        hits.append((why, "".join(seq), e2.strip()))
    return hits


def scan_text(src, name):
    """扫描源码文本，返回风险列表 [{file,line,why,ops,code}, ...]。"""
    hits = []
    for ln, raw in enumerate(src.splitlines(), 1):
        code = strip_line(raw)
        st = code.strip()
        if not st or st.startswith("//") or st.startswith("fn "):
            continue
        if not any(op in code for op in ("*", "&", "|", "+", "-", "<<", ">>")):
            continue
        for why, ops, simple in check(code):
            hits.append({"file": name, "line": ln, "why": why,
                         "ops": ops, "code": st})
    return hits


def scan_file(path):
    """扫描单个文件（path 可以是 str / Path），返回 hits。"""
    path = pathlib.Path(path)
    return scan_text(path.read_text(encoding="utf-8"), path.name)


def run_check(paths, quiet=False, emit=print):
    """供构建/验收脚本调用的入口。

    paths: 可迭代的源码路径。返回 (hits, missing)。
    quiet=True 时不打印逐条明细（调用方自己打印），退出语义不变。
    """
    hits, missing = [], []
    for p in paths:
        p = pathlib.Path(p)
        if not p.exists():
            missing.append(p)
            if not quiet:
                emit(f"SKIP: {p} 不存在")
            continue
        file_hits = scan_file(p)
        hits.extend(file_hits)
        if not quiet:
            for h in file_hits:
                emit(f"{h['file']}:{h['line']}: [{h['why']}] ops={h['ops']}")
                emit(f"    {h['code']}")
    return hits, missing


def main(argv):
    flags = {a for a in argv if a.startswith("-")}
    args = [a for a in argv if not a.startswith("-")]
    if "-h" in flags or "--help" in flags:
        print(__doc__)
        return 0
    targets = [pathlib.Path(a) for a in args] if args else [DEFAULT]
    hits, missing = run_check(targets, quiet="--json" in flags)
    if "--json" in flags:
        print(json.dumps({"hits": hits,
                          "missing": [str(m) for m in missing]},
                         ensure_ascii=False, indent=2))
    else:
        print(f"\n共 {len(hits)} 处 mcc10 求值不一致风险")
    return 0 if not hits else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
