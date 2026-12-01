"""dsos-os/ds/ui_t2_check.py — 检查新 kernel.ds 能否被自举编译器 T2 编译（产品路径预检）

产品构建链（build_dsos.py 默认）用 _gen_strpool 的方式把字符串字面量换成数据区
地址（0x7000）+ 生成 str_setup()，再用 compiler/T2.bin 编译。本脚本做同样的转换，
产物用独立文件名（_ui_kernel_nostr.ds / _ui_kernel_nostr.t2.bin），不覆盖产品用的
kernel_nostr.ds，避免与集成流程互相踩。只打印 ASCII。

用法：python ui_t2_check.py
"""
import pathlib
import re
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
COMP = HERE.parent / "compiler"
sys.path.insert(0, str(COMP))
from unicorn import Uc, UcError, UC_ARCH_X86, UC_MODE_64
from unicorn.x86_const import UC_X86_REG_RSP, UC_X86_REG_RBP, UC_X86_REG_RIP

POOL_BASE = 28672          # 0x7000
CAP = 400000
OUT_DS = HERE / "_ui_kernel_nostr.ds"
OUT_BIN = HERE / "_ui_kernel_nostr.t2.bin"


def compile_with_t2(srcb, comp_bytes=None):
    t2 = comp_bytes or (COMP / "T2.bin").read_bytes()
    uc = Uc(UC_ARCH_X86, UC_MODE_64)
    uc.mem_map(0, 0x2000000)
    uc.mem_write(0x400000, t2)
    uc.mem_write(0x200000, srcb + b"\x00")   # 与 build_dsos.compile_with_t2 一致：mcc10 源码缓冲在 2 MiB
    uc.reg_write(UC_X86_REG_RSP, 0x1800000)
    uc.reg_write(UC_X86_REG_RBP, 0x1800000)
    uc.reg_write(UC_X86_REG_RIP, 0x400000)

    def on_code(u, a, s, ud):
        n = int.from_bytes(bytes(u.mem_read(12296, 4)), "little")
        if n > CAP:
            u.emu_stop()

    from unicorn import UC_HOOK_CODE
    uc.hook_add(UC_HOOK_CODE, on_code)
    err = None
    try:
        uc.emu_start(0x400000, 0, count=400000000)
    except UcError as e:
        err = str(e)[:60]
    n = int.from_bytes(bytes(uc.mem_read(12296, 4)), "little")
    out = bytes(uc.mem_read(0x100000, n)) if 0 < n <= CAP else b""
    return out, n, err


def main():
    t0 = time.time()
    orig = (HERE / "kernel.ds").read_text(encoding="utf-8")
    lits = re.findall(r'"[^"]*"', orig)
    uniq, seen = [], {}
    for l in lits:
        if l not in seen:
            seen[l] = len(uniq)
            uniq.append(l)
    pool, off, addr_of = [], 0, {}
    for l in uniq:
        raw = l[1:-1]
        addr_of[l] = off
        pool.append(raw.encode("utf-8") + b"\x00")
        off += len(raw) + 1
    blob = b"".join(pool)
    print(f"kernel.ds: {len(orig)} 字符；字符串 {len(lits)} 处 / 去重 {len(uniq)}，"
          f"数据池 {off} B（{POOL_BASE:#x}..{POOL_BASE + off:#x}）")
    if off > 3500:
        print(f"WARN: 字符串池 {off} B 偏大（0x7000 区到 0x8000 stage2 区只有 4096 B）")

    lines = ["", "// 自动生成：把字符串池写入数据区（mcc10 不支持字符串字面量）",
             "fn str_setup() -> i32 {"]
    for i, byte in enumerate(blob):
        if byte:
            lines.append(f"    store8({POOL_BASE + i}, {byte})")
    lines += ["    return 0", "}"]
    str_setup = "\n".join(lines) + "\n"

    def repl(m):
        return f"({POOL_BASE + addr_of[m.group(0)]})"

    nostr = re.sub(r'"[^"]*"', repl, orig)
    i = nostr.index("fn _start")
    j = nostr.index("{", i) + 1
    nostr = nostr[:j] + "\n    str_setup()" + nostr[j:] + str_setup
    OUT_DS.write_text(nostr, encoding="utf-8", newline="\n")

    kern, n, err = compile_with_t2(nostr.encode())
    print(f"T2 编译 kernel_nostr.ds -> {n} 字节（{time.time() - t0:.1f}s）err={err}")
    if kern:
        OUT_BIN.write_bytes(kern)
        print(f"已保存 {OUT_BIN.name}")
        print(f"T2 内核 {n} B；MBR 容量上限 94,208 B（DAP=160 时）；余量 {94208 - n} B")
        ok = n <= 94208
        print("RESULT:", "PASS" if ok else "FAIL (T2 内核超出 94,208 B)")
        return 0 if ok else 1
    print("RESULT: FAIL（T2 编译失败）")
    return 1


if __name__ == "__main__":
    sys.exit(main())
