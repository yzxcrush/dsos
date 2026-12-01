"""compiler/verify_mcc10.py — 自举预备：Ds 写的编译器开始支持它自己需要的内建

链条：
  mcc10.ds  --(T0: Python mini.py)-->  T1
  T1 编译一段使用 store8/load8/sys_exit 的源码 → 生成机器码 → harness 执行 → 断言结果

注：mcc10 现在是"纯编译器"（只发射、不执行产物，见 sys_exit(0)），
    执行产物由本脚本负责（两阶段）。
"""
import pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from unicorn import *
from unicorn.x86_const import *
from mini import compile_source

HERE = pathlib.Path(__file__).resolve().parent
MCC_SRC = (HERE / "mcc10.ds").read_text(encoding="utf-8")
T1 = compile_source(MCC_SRC)
print(f"mcc10.ds 由 T0(Python) 编译 → T1: {len(T1)} 字节")

HOST = 0x10000
SRCBUF = 0x200000
SRC_CAP = 0x200000      # 源码缓冲 0x200000..0x3FFFFF（2 MiB，2026-11-29 扩容）
OUTBUF = 0x100000      # 生成代码缓冲基址（mcc10 约定，2026-11-29 从 0x6000 上移）
LENVAR = 0x3008
STACK = 0x800000

CASES = [
    ("store8 + load8", """
    store8(32768, 65)
    let x = load8(32768)
    sys_exit(x)
""", 65),
    ("store32 + load32", """
    store32(32768, 4242)
    let x = load32(32768)
    sys_exit(x)
""", 4242),
    ("内建 + 算术", """
    store8(32768, 40)
    store8(12289, 2)
    let a = load8(32768)
    let b = load8(12289)
    sys_exit(a + b)
""", 42),
    # 回归：同一函数多个分支重复 let 同名变量必须复用同一槽位（2026-11-29 gui_key 野写根因）
    ("重名 let 槽位复用", """
    let x = 2
    let r = 0
    if x == 1 {
        let n = 11
        r = n
    } else {
        let n = 22
        r = n
    }
    sys_exit(r)
""", 22),
    # 回归：32 位负值不能零扩展成正数（2026-11-29 ui-frontend 发现）：
    # 旧实现用 64 位 cmp，-10 在寄存器里是 0x00000000FFFFFFF6 → `x < 0` 永假。
    ("负值比较 x<0", """
    let x = 0 - 10
    let r = 2
    if x < 0 { r = 1 }
    sys_exit(r)
""", 1),
    # 回归：负值循环条件（`while i >= 0` 旧实现死循环）
    ("负值循环 while i>=0", """
    let i = 3
    let n = 0
    while i >= 0 {
        n = n + 1
        i = i - 1
    }
    sys_exit(n)
""", 4),
    # 回归：负值经函数参数/返回值传递后比较（imm 与非 imm 两条比较路径都覆盖）
    ("负值参数/返回值", """
    fn f(v: i32) -> i32 {
        if v < 0 { return 0 - 1 }
        return 1
    }
    fn _start() {
        let a = 0 - 5
        let r = f(a)
        if r < 0 { sys_exit(1) }
        sys_exit(2)
    }
""", 1),
    # 回归：高位数按 i32 有符号比较（2026-11-29 VBE 帧缓冲 0xFD000000 误判）：
    # 0xFD000000 作为 i32 = -50331648，< 0 应为真、> 65536 应为假。
    # 旧实现 64 位 cmp + 零扩展会把它当正数（r 变成 99）。
    ("高位数按 i32 有符号比较", """
    store32(32768, 0 - 50331648)
    let fb = load32(32768)
    let r = 0
    if fb < 0 { r = 1 }
    if fb > 65536 { r = 99 }
    sys_exit(r)
""", 1),
    # 回归：无符号地址判断应使用逻辑右移（推荐模式，替代 `< 65536` 这类有符号比较）：
    # (0xFD000000 >> 20) = 0xFD0 != 0 → 帧缓冲地址 >= 1MB，判定可用。
    ("无符号判断用右移", """
    store32(32768, 0 - 50331648)
    let fb = load32(32768)
    let ok = 0
    if (fb >> 20) != 0 { ok = 1 }
    sys_exit(ok)
""", 1),
]


def run_t1(src):
    """两阶段：① 用 T1 编译 src（纯发射）；② 执行发射出的代码并取返回值。"""
    if len(src) >= SRC_CAP:
        return None, f"源码 {len(src)} B >= 缓冲容量 {SRC_CAP} B", -1, b""
    uc = Uc(UC_ARCH_X86, UC_MODE_64)
    uc.mem_map(0, 0x1000000)
    uc.mem_write(HOST, T1)
    uc.mem_write(SRCBUF, src.encode() + b"\x00")
    uc.reg_write(UC_X86_REG_RSP, STACK)
    uc.reg_write(UC_X86_REG_RBP, STACK)
    uc.reg_write(UC_X86_REG_RIP, HOST)
    st = {}

    def on_sc(u, ud):
        if u.reg_read(UC_X86_REG_RAX) == 60:
            st["exit"] = u.reg_read(UC_X86_REG_RDI)
            u.emu_stop()

    uc.hook_add(UC_HOOK_INSN, on_sc, None, 1, 0, UC_X86_INS_SYSCALL)
    err = None
    # 阶段 ①：编译
    try:
        uc.emu_start(HOST, 0, count=60000000)
    except UcError as e:
        err = f"compile: {e}"
    # 编译阶段 exit 非 0 = 显式错误（1201 = 源码超 2 MiB 缓冲容量）
    if err is None and st.get("exit") not in (0, None):
        err = f"编译器异常退出 exit={st['exit']}（1201=源码超容量）"
    n = int.from_bytes(bytes(uc.mem_read(LENVAR, 4)), "little")
    gen = bytes(uc.mem_read(OUTBUF, min(max(n, 0), 48))) if 0 < n <= 0x30000 else b""
    if err or not gen:
        return None, err, n, gen
    # 阶段 ②：执行产物
    st.pop("exit", None)
    uc.reg_write(UC_X86_REG_RSP, STACK)
    uc.reg_write(UC_X86_REG_RBP, STACK)
    uc.reg_write(UC_X86_REG_RIP, OUTBUF)
    try:
        uc.emu_start(OUTBUF, 0, count=20000000)
    except UcError as e:
        err = f"exec: {e}"
    return st.get("exit"), err, n, gen


ok_all = True
for name, src, want in CASES:
    got, err, n, gen = run_t1(src)
    ok = got == want
    ok_all &= ok
    print(f"  [{'PASS' if ok else 'FAIL'}] {name:16} want={want:<5} got={got}  "
          f"生成={n}B {gen.hex(' ')[:46]}")
    if err:
        print(f"          stopped: {err}")

# ---- 内建 codegen 字节级回归（2026-11-29 发现 out8 参数顺序反转，必须长期防回归）----
# out8(port, val) 必须发射：mov eax,port ; push rax ; mov eax,val ; pop rdx ; out dx,al
# halt 必须发射：FA F4 EB FE（cli; hlt; jmp $-2）
def codegen_bytes(src):
    uc = Uc(UC_ARCH_X86, UC_MODE_64)
    uc.mem_map(0, 0x1000000)
    uc.mem_write(HOST, T1)
    uc.mem_write(SRCBUF, src.encode() + b"\x00")
    uc.reg_write(UC_X86_REG_RSP, STACK)
    uc.reg_write(UC_X86_REG_RBP, STACK)
    uc.reg_write(UC_X86_REG_RIP, HOST)

    def on_sc(u, ud):
        if u.reg_read(UC_X86_REG_RAX) == 60:
            u.emu_stop()

    uc.hook_add(UC_HOOK_INSN, on_sc, None, 1, 0, UC_X86_INS_SYSCALL)
    try:
        uc.emu_start(HOST, 0, count=60000000)
    except UcError:
        return b""
    n = int.from_bytes(bytes(uc.mem_read(LENVAR, 4)), "little")
    return bytes(uc.mem_read(OUTBUF, n)) if 0 < n <= 0x30000 else b""


GEN = codegen_bytes("fn _start() {\n    out8(962, 99)\n    in8(980)\n    halt()\n}\n")
# 2026-11-29 小常量短编码：值 99 发 push imm8(6A 63) ; pop rax(58)，语义与 mov eax,99 相同。
OUT8_SEQ = bytes([0xB8, 0xC2, 0x03, 0x00, 0x00,   # mov eax, 0x3C2（端口）
                  0x50,                           # push rax
                  0x6A, 0x63, 0x58,               # push 99 ; pop rax（值）
                  0x5A,                           # pop rdx（端口）
                  0xEE])                          # out dx, al
# 值也可能仍用 mov eax,imm32（若体积优化策略变化），两种编码都接受
OUT8_SEQ_ALT = bytes([0xB8, 0xC2, 0x03, 0x00, 0x00,
                      0x50,
                      0xB8, 0x63, 0x00, 0x00, 0x00,
                      0x5A, 0xEE])
IN8_SEQ = bytes([0xB8, 0xD4, 0x03, 0x00, 0x00,   # mov eax, 0x3D4（端口）
                 0x48, 0x89, 0xC2,                # mov rdx, rax
                 0xEC,                            # in al, dx
                 0x0F, 0xB6, 0xC0])               # movzx eax, al
HALT_SEQ = bytes([0xFA, 0xF4, 0xEB, 0xFE])
ok_out8 = (OUT8_SEQ in GEN) or (OUT8_SEQ_ALT in GEN)
ok_in8 = IN8_SEQ in GEN
ok_halt = HALT_SEQ in GEN
ok_all &= ok_out8 and ok_in8 and ok_halt
print(f"  [{'PASS' if ok_out8 else 'FAIL'}] 内建 out8(port,val) 参数顺序（端口→RDX、值→AL）")
print(f"  [{'PASS' if ok_in8 else 'FAIL'}] 内建 in8(port) 参数顺序")
print(f"  [{'PASS' if ok_halt else 'FAIL'}] 内建 halt -> cli;hlt;jmp $-2 (FA F4 EB FE)")

print("\nRESULT:", "PASS" if ok_all else "FAIL")
sys.exit(0 if ok_all else 1)
