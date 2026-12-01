"""compiler/verify_shift_capacity.py — 移位运算符 + emit 缓冲容量验收（永久回归测试）

背景（2026-11-29）：
  · `<<` 的代码路径其实早已在 mcc10.ds 修好，但 compiler/T2.bin 是旧产物，
    导致"`a << b` 得到 1"的假象 → 本测试先做 T2.bin 新鲜度检查（防止再犯）。
  · emit 缓冲从 0x6000（0x6000..0x10000 只有 40,960 B）移到 0x100000，
    容量 192KiB（0x30000 = 196,608 B），位置/长度变量仍是 0x3000/0x3008。

测试内容：
  0) T2.bin == T1(mcc10.ds)（T2.bin 不得陈旧）
  1) `<<` / `>>` 功能 + 字节级检查（变量次数 shl/shr rbx,cl=48 D3 E3 / 48 D3 EB；
     立即数次数 shl/shr rax,imm8=48 C1 E0 / 48 C1 E8），产物实际执行
  2) 大源码（> 旧 128 KiB 源码缓冲上限）用 T2 编译：产物 > 100KiB 且 ≤192KiB，
     并且源码末尾的 `_start` 必须被编进去（执行产物得 42）——旧 mcc10 源码缓冲
     只有 128 KiB（0x20000..0x3FFFF），超长源码被**静默截断**会让尾部函数丢失。
  3) 源码缓冲容量守卫：源码 ≥ 2 MiB 时 mcc10 必须 `sys_exit(1201)` 显式报错，
     不允许静默截断。

约定：编译器 0x400000 / 源码 0x200000（2 MiB）/ 产物 0x100000 / 长度 0x3008 / 栈 0x1800000
"""
import hashlib
import pathlib, sys
from unicorn import *
from unicorn.x86_const import *

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from mini import compile_source

MCC_PATH = HERE / "mcc10.ds"
T2_PATH = HERE / "T2.bin"
MCC_SRC = MCC_PATH.read_bytes()

HOST = 0x400000
SRCBUF = 0x200000
SRC_CAP = 0x200000    # 源码缓冲 0x200000..0x3FFFFF（2 MiB）
OUTBUF = 0x100000
LENVAR = 0x3008
STACK = 0x1800000
CAP = 196608          # 192 KiB 新容量
OLD_CAP = 40960       # 旧 0x6000..0x10000 边界
OLD_SRC_CAP = 0x20000 # 旧源码缓冲 128 KiB（0x20000..0x3FFFF）
SRC_EXIT_OVERFLOW = 1201   # 源码超容量时 mcc10 sys_exit 的退出码

ok_all = True


def run_compile(compiler, src, label="", allow_full=False):
    """用 compiler 编译 src，返回 (产物, 长度, 退出码)；失败返回 (None, n, 退出码)。

    allow_full=True 用于容量守卫测试：允许源码恰好填满缓冲（此时不再追加结尾 0，
    否则 0 会写到 0x400000 覆盖 T2 装载区；mcc10 的守卫会在跑到容量时先报错）。
    """
    if len(src) > SRC_CAP:
        print(f"  [FAIL] {label}源码 {len(src)} B > 缓冲容量 {SRC_CAP} B")
        return None, -1, -1
    if len(src) >= SRC_CAP and not allow_full:
        print(f"  [FAIL] {label}源码 {len(src)} B >= 缓冲容量 {SRC_CAP} B")
        return None, -1, -1
    uc = Uc(UC_ARCH_X86, UC_MODE_64)
    uc.mem_map(0, 0x2000000)
    uc.mem_write(HOST, compiler)
    blob = src.encode()
    if len(blob) < SRC_CAP:
        blob = blob + b"\x00"
    uc.mem_write(SRCBUF, blob)
    uc.reg_write(UC_X86_REG_RSP, STACK)
    uc.reg_write(UC_X86_REG_RBP, STACK)
    uc.reg_write(UC_X86_REG_RIP, HOST)
    st = {"overflow": False, "exit": None}

    def on_code(u, addr, size, ud):
        n = int.from_bytes(bytes(u.mem_read(LENVAR, 4)), "little")
        if n > CAP:
            st["overflow"] = True
            u.emu_stop()

    def on_sc(u, ud):
        if u.reg_read(UC_X86_REG_RAX) == 60:
            st["exit"] = u.reg_read(UC_X86_REG_RDI)
            u.emu_stop()

    uc.hook_add(UC_HOOK_CODE, on_code)
    uc.hook_add(UC_HOOK_INSN, on_sc, None, 1, 0, UC_X86_INS_SYSCALL)
    err = None
    try:
        uc.emu_start(HOST, 0, count=400000000)
    except UcError as e:
        err = e
    n = int.from_bytes(bytes(uc.mem_read(LENVAR, 4)), "little")
    if st["overflow"] or err is not None or not (0 < n <= CAP) or st["exit"] not in (0, None):
        print(f"  [FAIL] {label}编译失败: err={err} n={n} overflow={st['overflow']}"
              f" exit={st['exit']}")
        return None, n, st["exit"]
    return bytes(uc.mem_read(OUTBUF, n)), n, st["exit"]


def exec_out(out, want, label):
    uc = Uc(UC_ARCH_X86, UC_MODE_64)
    uc.mem_map(0, 0x2000000)
    uc.mem_write(OUTBUF, out)
    uc.reg_write(UC_X86_REG_RSP, STACK)
    uc.reg_write(UC_X86_REG_RBP, STACK)
    exited = [False]

    def on_sc(u, ud):
        if u.reg_read(UC_X86_REG_RAX) == 60:
            exited[0] = True
            u.emu_stop()

    uc.hook_add(UC_HOOK_INSN, on_sc, None, 1, 0, UC_X86_INS_SYSCALL)
    err = None
    try:
        uc.emu_start(OUTBUF, 0, count=4000000)
    except UcError as e:
        err = e
    val = int.from_bytes(bytes(uc.mem_read(0x10000, 4)), "little")
    ok = (val == want) and exited[0] and err is None
    print(f"  [{'PASS' if ok else 'FAIL'}] {label:<14} result={val} want={want}"
          f"  exited={exited[0]} err={err}")
    return ok


# ---------- 0) T2.bin 新鲜度 ----------
print("=== 0) T2.bin freshness ===")
T2 = T2_PATH.read_bytes()
print(f"  T2.bin: {len(T2)} bytes  sha256={hashlib.sha256(T2).hexdigest()}")
T1 = compile_source(MCC_SRC.decode("utf-8"))
T2_fresh, n, _ = run_compile(T1, MCC_SRC.decode("utf-8"), label="T1(mcc10.ds): ")
fresh = T2_fresh is not None and T2_fresh == T2
print(f"  [{'PASS' if fresh else 'FAIL'}] T2.bin 与 mcc10.ds 当前产物一致"
      f"（不陈旧；现编 {n} B / 文件 {len(T2)} B）")
ok_all &= fresh
if not fresh:
    print("  提示: 运行 python regen_t2.py 重新生成 T2.bin")
    print("\nRESULT: FAIL")
    sys.exit(1)
T2 = T2_fresh

# ---------- 1) 移位 ----------
print("\n=== 1) << / >> functional + byte-level (via T2) ===")
SHIFT_SRC = ("fn _start() {\n"
             "    let a = 5\n"
             "    let b = 3\n"
             "    let c = %s\n"
             "    store32(65536, c)\n"
             "    sys_exit(0)\n"
             "}\n")
cases = [
    ("a << b", "a << b", 5 << 3, True, False),
    ("a >> 1", "a >> 1", 5 >> 1, False, True),
    ("1 << 8", "1 << 8", 1 << 8, True, False),
    ("200 << 9", "200 << 9", 200 << 9, True, False),
    ("(a << b)", "(a << b)", 5 << 3, True, False),
    ("a + (b << 9)", "a + (b << 9)", 5 + (3 << 9), True, False),
    ("(5 << 3) + 1", "(5 << 3) + 1", 41, True, False),
    ("a << b >> 1", "a << b >> 1", (5 << 3) >> 1, True, True),
]
for name, expr, want, want_shl, want_shr in cases:
    out, n, _ = run_compile(T2, SHIFT_SRC % expr, label=f"{name}: ")
    if out is None:
        ok_all = False
        continue
    # 2026-11-29 立即数优化：移位次数是字面量时发 shl/shr rax, imm8（48 C1 E0/E8），
    # 变量次数仍是 shl/shr rbx, cl（48 D3 E3/EB）。两种编码都接受，语义由下方实际执行校验。
    has_shl = (b"\x48\xd3\xe3" in out) or (b"\x48\xc1\xe0" in out)
    has_shr = (b"\x48\xd3\xeb" in out) or (b"\x48\xc1\xe8" in out)
    if has_shl != want_shl or has_shr != want_shr:
        print(f"  [FAIL] {name:<14} byte: shl={has_shl} shr={has_shr}"
              f" (want shl={want_shl} shr={want_shr})")
        ok_all = False
        continue
    ok_all &= exec_out(out, want, name)

# ---------- 2) 大源码（> 旧 128KiB 源码缓冲上限）----------
print("\n=== 2) 大源码 > 旧 128KiB 源码缓冲上限 → 产物 >100KiB 且尾部 _start 被编入 ===")


# 2026-11-29：源码缓冲从 128 KiB 扩到 2 MiB。这里用 4000 个函数让源码约 168 KiB
# （> 旧上限 131,072 B），`_start` 放在**源码最末尾**：旧实现会静默截断尾部，
# 导致 _start 丢失、产物执行结果不是 42。产物约 168 KiB，仍 < 192 KiB emit 容量。
def gen_source(nfns=4000, stmts=2, pad_to=170000):
    body = "".join("x = x + 1\n" for _ in range(stmts))
    parts = [f"fn f{i}(x) {{\n{body}return x\n}}\n" for i in range(nfns)]
    parts.append("fn _start() {\nstore32(65536, 42)\nsys_exit(0)\n}\n")
    src = "".join(parts)
    pad, k = [], 0
    while len(src) + sum(len(c) for c in pad) < pad_to:
        pad.append("// padding comment line %06d keeps source above 100KiB\n" % k)
        k += 1
    return src + "".join(pad)


src = gen_source()
print(f"  source size = {len(src)} bytes ({len(src)/1024:.1f} KiB), {src.count('fn f')} functions")
print(f"  旧源码缓冲上限 = {OLD_SRC_CAP} B（133,937B 这类源码在旧实现会被静默截断）")
out, n, _ = run_compile(T2, src, label="big-source: ")
if out is None:
    ok_all = False
else:
    print(f"  emitted size = {n} bytes ({n/1024:.1f} KiB)  旧 emit 边界 {OLD_CAP} B / 新容量 {CAP} B")
    bigger_than_old_src = len(src) > OLD_SRC_CAP
    big = n > 100000 and n > OLD_CAP
    cap = n <= CAP
    print(f"  [{'PASS' if bigger_than_old_src else 'FAIL'}] 源码 > 旧 128 KiB 缓冲上限"
          f"（{len(src)} > {OLD_SRC_CAP}）")
    print(f"  [{'PASS' if big else 'FAIL'}] 产物 > 100 KiB 且远超旧 40 KB 边界")
    print(f"  [{'PASS' if cap else 'FAIL'}] 产物 ≤ 新 192 KiB 容量")
    ok_all &= bigger_than_old_src and big and cap
    ok_all &= exec_out(out, 42, "big-program")

# ---------- 3) 源码缓冲容量守卫（超限必须显式报错，不能静默截断）----------
print("\n=== 3) 源码缓冲容量守卫：源码填满 2 MiB → mcc10 sys_exit(1201) 显式报错 ===")
# 用纯空格源码恰好填满 2 MiB 缓冲（不追加 0）：mcc10 的 _start 会先 skip 掉全部空格，
# 位置到达容量后由主循环守卫 sys_exit(1201)（旧实现会静默按截断源码继续编译）。
oversized = " " * SRC_CAP
out, n, code = run_compile(T2, oversized, label="oversized-source: ", allow_full=True)
guard_ok = (out is None) and (code == SRC_EXIT_OVERFLOW)
print(f"  编译器退出码 = {code}（期望 {SRC_EXIT_OVERFLOW} = 源码超容量）")
print(f"  [{'PASS' if guard_ok else 'FAIL'}] 超容量源码被显式拒绝（sys_exit(1201)）")
ok_all &= guard_ok

print("\nRESULT:", "PASS" if ok_all else "FAIL")
sys.exit(0 if ok_all else 1)
