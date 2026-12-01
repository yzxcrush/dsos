"""compiler/regen_t2.py — 重新生成自举编译器 T2.bin（自举链的固定点产物）

链条：
  T0 = Python mini.py
  T1 = T0(mcc10.ds)
  T2 = T1(mcc10.ds)     ← 写入 T2.bin
  T3 = T2(mcc10.ds)     ← 必须与 T2 逐字节相同（固定点自检）

约定（2026-11-29 起）：
  HOST=0x10000 编译器入口 / SRCBUF=0x200000 源码 / OUTBUF=0x100000 产物 / LEN=0x3008
"""
import hashlib
import pathlib, sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from unicorn import *
from unicorn.x86_const import *
from mini import compile_source

HERE = pathlib.Path(__file__).resolve().parent
SRC = (HERE / "mcc10.ds").read_bytes()
HOST, SRCBUF, OUTBUF, LENVAR, STACK = 0x10000, 0x200000, 0x100000, 0x3008, 0x800000
SRC_CAP = 0x200000          # mcc10 源码缓冲 0x200000..0x3FFFFF（2 MiB）
T2_PATH = HERE / "T2.bin"
if len(SRC) >= SRC_CAP:
    print(f"FAIL: mcc10.ds {len(SRC)} B >= 源码缓冲容量 {SRC_CAP} B")
    sys.exit(2)


def compile_with(compiler, label):
    uc = Uc(UC_ARCH_X86, UC_MODE_64)
    uc.mem_map(0, 0x2000000)
    uc.mem_write(HOST, compiler)
    uc.mem_write(SRCBUF, SRC + b"\x00")
    uc.reg_write(UC_X86_REG_RSP, STACK)
    uc.reg_write(UC_X86_REG_RBP, STACK)
    uc.reg_write(UC_X86_REG_RIP, HOST)
    st = {"halt": None, "syscall": None, "overflow": False}

    def on_code(u, addr, size, ud):
        if addr == OUTBUF:
            st["halt"] = addr
            u.emu_stop()

    def on_sc(u, ud):
        if u.reg_read(UC_X86_REG_RAX) == 60:
            st["syscall"] = u.reg_read(UC_X86_REG_RDI)
            u.emu_stop()

    def on_wr(u, access, addr, size, value, ud):
        if addr == 0x3008 and value > 196608:
            st["overflow"] = True
            u.emu_stop()

    uc.hook_add(UC_HOOK_MEM_WRITE, on_wr, None, 0x3008, 0x300B)
    uc.hook_add(UC_HOOK_CODE, on_code)
    uc.hook_add(UC_HOOK_INSN, on_sc, None, 1, 0, UC_X86_INS_SYSCALL)
    err = None
    try:
        uc.emu_start(HOST, 0, count=300000000)
    except UcError as e:
        err = e
    n = int.from_bytes(bytes(uc.mem_read(LENVAR, 4)), "little")
    if st["overflow"] or err is not None or not (0 < n <= 196608):
        print(f"  {label}: FAIL n={n} err={err} overflow={st['overflow']}")
        return b""
    # 显式超容量报错（mcc10 主循环 sys_exit(1201)）不能被当成"编译成功"
    if st["syscall"] not in (0, None):
        print(f"  {label}: FAIL 编译器异常退出 exit={st['syscall']}"
              f"（1201 = 源码超出 2 MiB 缓冲容量）")
        return b""
    out = bytes(uc.mem_read(OUTBUF, n))
    print(f"  {label}: 生成 {n} 字节  stop={'outbuf' if st['halt'] else st['syscall']}")
    return out


T1 = compile_source(SRC.decode("utf-8"))
print(f"T1 = T0(mcc10.ds): {len(T1)} 字节")
T2 = compile_with(T1, "T2 = T1(mcc10.ds)")
T3 = compile_with(T2, "T3 = T2(mcc10.ds)") if T2 else b""
if not T2 or T2 != T3:
    print("FAIL: 固定点不成立，不写 T2.bin")
    sys.exit(1)
T2_PATH.write_bytes(T2)
sha = hashlib.sha256(T2).hexdigest()
print(f"\n已写 {T2_PATH}")
print(f"T2 长度: {len(T2)}")
print(f"T2 sha256: {sha}")
print("RESULT: PASS (T2 == T3)")
