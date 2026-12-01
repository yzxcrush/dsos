"""compiler/verify_codegen_size.py — 代码体积预算：T2 编译 kernel_nostr.ds 的大小

用法：
  python verify_codegen_size.py            # 只报告（无阈值，恒 exit 0，除非编译失败）
  python verify_codegen_size.py --max 40000  # 断言 <= 40000 B

对照：mini.py 编译同一源码的产物大小（当前 ~26,763 B），用来衡量 mcc10/T2 的 codegen 差距。
"""
import hashlib
import pathlib
import sys
import time

from unicorn import *
from unicorn.x86_const import *

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

NOSTR = HERE.parent / "ds" / "kernel_nostr.ds"
T2PATH = HERE / "T2.bin"
HOST, SRCBUF, OUTBUF, LENVAR, STACK = 0x10000, 0x200000, 0x100000, 0x3008, 0x800000


def t2_compile(src_bytes):
    t2 = T2PATH.read_bytes()
    uc = Uc(UC_ARCH_X86, UC_MODE_64)
    uc.mem_map(0, 0x2000000)
    uc.mem_write(HOST, t2)
    uc.mem_write(SRCBUF, src_bytes + b"\x00")
    uc.reg_write(UC_X86_REG_RSP, STACK)
    uc.reg_write(UC_X86_REG_RBP, STACK)
    uc.reg_write(UC_X86_REG_RIP, HOST)
    st = {"ovf": False}

    def on_code(u, addr, size, ud):
        n = int.from_bytes(bytes(u.mem_read(LENVAR, 4)), "little")
        if n > 196608:
            st["ovf"] = True
            u.emu_stop()

    def on_sc(u, ud):
        if u.reg_read(UC_X86_REG_RAX) == 60:
            u.emu_stop()

    uc.hook_add(UC_HOOK_CODE, on_code)
    uc.hook_add(UC_HOOK_INSN, on_sc, None, 1, 0, UC_X86_INS_SYSCALL)
    err = None
    try:
        uc.emu_start(HOST, 0, count=400000000)
    except UcError as e:
        err = e
    n = int.from_bytes(bytes(uc.mem_read(LENVAR, 4)), "little")
    prod = bytes(uc.mem_read(OUTBUF, n)) if 0 < n <= 196608 and not st["ovf"] else b""
    return prod, n, err, t2


def main(argv):
    limit = None
    if "--max" in argv:
        limit = int(argv[argv.index("--max") + 1])
    srcpath = NOSTR
    if "--src" in argv:
        srcpath = pathlib.Path(argv[argv.index("--src") + 1])
    if not srcpath.exists():
        print(f"SKIP: {srcpath} 不存在")
        return 0
    src = srcpath.read_text(encoding="utf-8")
    t0 = time.time()
    prod, n, err, t2 = t2_compile(src.encode())
    # 对照：mini.py
    sys.path.insert(0, str(HERE))
    from mini import compile_source
    mini = compile_source(src, target="bare")
    print(f"{srcpath.name} = {len(src)} B")
    print(f"T2.bin = {len(t2)} B sha256={hashlib.sha256(t2).hexdigest()}")
    print(f"mini.py 产物 = {len(mini)} B")
    print(f"T2 产物      = {n} B  err={err}  ({time.time()-t0:.0f}s)")
    if n and len(mini):
        print(f"T2 / mini = {n/len(mini):.3f}x")
    ok = bool(prod) and err is None
    if limit is not None:
        print(f"阈值 <= {limit} B: {'PASS' if n <= limit else 'FAIL'}")
        ok = ok and n <= limit
    print("RESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
