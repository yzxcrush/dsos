"""compiler/golden_builtins.py — 内建 codegen 字节级 golden 回归测试（mini.py vs T2.bin）

背景（2026-11-29 out8 事故教训）：
  mcc10 的 intr_out8 曾把「端口/值」写反（rdx=值、AL=端口低字节），这个 bug
  在自举链诞生时就存在，却潜伏了整个自举周期 —— 直到 GUI 内核第一次真正调用
  out8 才暴露（VGA/PIC/PIT/PS2/ACPI 全部打到错误端口）。
  根因：没有任何测试逐字节检查**每个内建**的发射序列。

本测试做什么：
  对每个内建，用一个**只包含该内建**的最小 Ds 源码，分别用
  · mini.py（自举种子，Python 编译器）
  · compiler/T2.bin（自举后的 Ds 编译器）
  编译，然后：
    1) capstone 反汇编产物，断言关键指令序列/操作数（字节级语义）
    2) 能在 unicorn 里跑的，再执行产物断言真实副作用
       （store/load 的字节、端口读写、EFLAGS、sys_exit 返回值、int3 中断号…）
  两个编译器都必须 PASS 同一套语义断言 → 等价于「mini 与 T2 的关键指令序列一致」。

覆盖内建（20 个，mcc10.ds 的 intr 分发表 + hlt）：
  store8/16/32, load8/16/32, out8, in8, cli, sti, halt, hlt, int3, lidt,
  read_cs, push_all, pop_all, irq_return, fnaddr, sys_exit

设计原则（对 codegen 优化友好，与 compiler-opt 协调过）：
  · 只锁**语义不变量**（哪个操作数是端口、哪个是值、movzx 宽度、push/pop 集合…），
    不锁完整字节串 —— 窥孔优化/常量折叠/栈帧收缩可以合法改变周围指令。
  · 固定字节序列只用于**约定已冻结**的指令：halt=FA F4 EB FE、cli=FA、sti=FB、
    hlt=F4、int3=CC、out dx,al=EE、in al,dx=EC、iretq=48 CF。
  · 数据类内建以 **unicorn 实际执行结果** 为准（最能抓住参数顺序反转类 bug）。

用法：
  python compiler/golden_builtins.py              # 人类可读表格
  python compiler/golden_builtins.py --json       # 机器可读 JSON（CI 用）
  python compiler/golden_builtins.py -v           # 打印每个内建的反汇编
退出码：0=全 PASS，1=任一 FAIL。
"""
import argparse
import hashlib
import json
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from mini import compile_source  # noqa: E402

try:
    from capstone import Cs, CS_ARCH_X86, CS_MODE_64
    from capstone.x86_const import X86_OP_REG, X86_OP_IMM, X86_OP_MEM
except ImportError:  # pragma: no cover
    print("FAIL: 缺少 capstone（pip install capstone）")
    sys.exit(1)

T2_PATH = HERE / "T2.bin"
BASE = 0x9000            # 产品内核约定加载基址（mini 与 mcc10 的 fnaddr 都基于它）
STACK = 0x70000
SCRATCH = 0x38000        # store/load 的测试地址（在 2 MiB 测试内存内）
HALT_SEQ = bytes([0xFA, 0xF4, 0xEB, 0xFE])


# --------------------------------------------------------------------------
# 编译：同一份源码 → mini.py 产物 / T2 产物
# --------------------------------------------------------------------------
def compile_mini(src):
    return compile_source(src, target="bare")


def compile_t2(src):
    """用 compiler/T2.bin 在 unicorn 里编译（与 build_dsos.py 的约定一致）。"""
    import unicorn as ucmod
    from unicorn.x86_const import (UC_X86_REG_RSP, UC_X86_REG_RBP,
                                   UC_X86_REG_RIP, UC_X86_INS_SYSCALL)
    Uc, UcError = ucmod.Uc, ucmod.UcError
    HOST, SRCBUF, OUTBUF, LENVAR, STACK2 = 0x400000, 0x200000, 0x100000, 0x3008, 0x1800000
    t2 = T2_PATH.read_bytes()
    uc = Uc(ucmod.UC_ARCH_X86, ucmod.UC_MODE_64)
    uc.mem_map(0, 0x2000000)
    uc.mem_write(HOST, t2)
    uc.mem_write(SRCBUF, src.encode() + b"\x00")
    uc.reg_write(UC_X86_REG_RSP, STACK2)
    uc.reg_write(UC_X86_REG_RBP, STACK2)
    uc.reg_write(UC_X86_REG_RIP, HOST)

    def on_code(u, addr, size, ud):
        n = int.from_bytes(bytes(u.mem_read(LENVAR, 4)), "little")
        if n > 400000:          # 越界保护（正常产物 < 192 KiB）
            u.emu_stop()

    def on_sc(u, ud):
        u.emu_stop()

    uc.hook_add(ucmod.UC_HOOK_CODE, on_code)
    uc.hook_add(ucmod.UC_HOOK_INSN, on_sc, None, 1, 0, UC_X86_INS_SYSCALL)
    try:
        uc.emu_start(HOST, 0, count=400000000)
    except UcError:
        pass
    n = int.from_bytes(bytes(uc.mem_read(LENVAR, 4)), "little")
    return bytes(uc.mem_read(OUTBUF, n)) if 0 < n <= 400000 else b""


def disasm(code):
    md = Cs(CS_ARCH_X86, CS_MODE_64)
    md.detail = True
    return list(md.disasm(code, BASE))


# --------------------------------------------------------------------------
# 反汇编断言小工具
# --------------------------------------------------------------------------
def reg_name(insn, op):
    return insn.reg_name(op.reg) if op.type == X86_OP_REG else None


def imms(insn):
    return [op.imm for op in insn.operands if op.type == X86_OP_IMM]


def has_insn(insns, mnemonic):
    return any(i.mnemonic == mnemonic for i in insns)


def const_loaded(insns, value):
    """某条指令的立即数（含内存操作数 disp）= value。"""
    for i in insns:
        for op in i.operands:
            if op.type == X86_OP_IMM and op.imm == value:
                return True
            if op.type == X86_OP_MEM and op.mem.disp == value:
                return True
    return False


def writes_mem(insns, size):
    """存在写内存指令，且目的操作数是 size 字节。"""
    for i in insns:
        if i.mnemonic not in ("mov", "movzx", "movsx", "movsxd"):
            continue
        if not i.operands or i.operands[0].type != X86_OP_MEM:
            continue
        if i.operands[0].size == size:
            return True
    return False


def loads_mem(insns, size, zero_extend=None):
    """存在读内存指令，源操作数 size 字节；zero_extend=True 时要求 movzx。"""
    for i in insns:
        if zero_extend is True and i.mnemonic != "movzx":
            continue
        if zero_extend is False and i.mnemonic != "mov":
            continue
        for op in i.operands:
            if op.type == X86_OP_MEM and op.size == size:
                return True
    return False


def insn_operands_named(insns, mnemonic):
    """返回所有指定指令的操作数寄存器名列表。"""
    out = []
    for i in insns:
        if i.mnemonic == mnemonic:
            out.append(tuple(reg_name(i, op) for op in i.operands))
    return out


def push_pop_regs(insns, mnemonic, exclude=("rbp",)):
    regs = []
    for i in insns:
        if i.mnemonic != mnemonic or len(i.operands) != 1:
            continue
        r = reg_name(i, i.operands[0])
        if r and r not in exclude:
            regs.append(r)
    return regs


# --------------------------------------------------------------------------
# 执行：在 unicorn 里跑产物，观察真实副作用
# --------------------------------------------------------------------------
def execute(code, prefill=None, in_port=None, in_value=0, limit=400000):
    """运行产物到 sys_exit（或异常）。返回观察结果 dict。"""
    import unicorn as ucmod
    from unicorn.x86_const import (UC_X86_REG_RSP, UC_X86_REG_RBP, UC_X86_REG_RIP,
                                   UC_X86_REG_RDI, UC_X86_REG_EFLAGS,
                                   UC_X86_INS_SYSCALL, UC_X86_INS_OUT, UC_X86_INS_IN)
    Uc, UcError = ucmod.Uc, ucmod.UcError
    uc = Uc(ucmod.UC_ARCH_X86, ucmod.UC_MODE_64)
    uc.mem_map(0, 0x200000)
    uc.mem_write(BASE, code)
    uc.reg_write(UC_X86_REG_RSP, STACK)
    uc.reg_write(UC_X86_REG_RBP, STACK)
    uc.reg_write(UC_X86_REG_RIP, BASE)
    if prefill:
        for addr, blob in prefill:
            uc.mem_write(addr, blob)
    st = {"exit": None, "err": None, "outs": [], "intrs": [],
          "if_flag": None, "cs": None}

    def on_sc(u, ud):
        st["exit"] = u.reg_read(UC_X86_REG_RDI) & 0xFFFFFFFF
        st["if_flag"] = (u.reg_read(UC_X86_REG_EFLAGS) >> 9) & 1
        u.emu_stop()

    def on_out(u, *a):
        st["outs"].append((a[0], a[2] & 0xFF))

    def on_in(u, *a):
        return in_value if in_port is not None and a[0] == in_port else 0

    def on_intr(u, intno, ud):
        st["intrs"].append(intno)

    uc.hook_add(ucmod.UC_HOOK_INSN, on_sc, None, 1, 0, UC_X86_INS_SYSCALL)
    uc.hook_add(ucmod.UC_HOOK_INSN, on_out, None, 1, 0, UC_X86_INS_OUT)
    uc.hook_add(ucmod.UC_HOOK_INSN, on_in, None, 1, 0, UC_X86_INS_IN)
    uc.hook_add(ucmod.UC_HOOK_INTR, on_intr)
    try:
        uc.emu_start(BASE, 0, count=limit)
    except UcError as e:
        st["err"] = e
    return uc, st


# --------------------------------------------------------------------------
# 每个内建：源码 + 反汇编断言 + 执行断言
#   检查函数签名：fn(insns, code, ctx) -> (ok, detail)
#   ctx: dict(compiler=..., uc=..., st=..., code=...)
# --------------------------------------------------------------------------
def chk_store(size, value, addr):
    def chk(insns, code, ctx):
        parts = {
            "写内存": writes_mem(insns, size),
            f"立即数{value:#x}": const_loaded(insns, value),
            f"地址{addr:#x}": const_loaded(insns, addr),
        }
        return all(parts.values()), " ".join(f"{k}={'ok' if v else 'MISSING'}"
                                             for k, v in parts.items())
    return chk


def chk_load(size, movzx):
    def chk(insns, code, ctx):
        ok = loads_mem(insns, size, zero_extend=movzx)
        kind = "movzx" if movzx else "mov"
        return ok, f"读内存{size}B via {kind}={'ok' if ok else 'MISSING'}"
    return chk


def chk_out8(insns, code, ctx):
    outs = insn_operands_named(insns, "out")
    ok_oper = ("dx", "al") in outs
    idx = next((k for k, i in enumerate(insns) if i.mnemonic == "out"), len(insns))
    before = insns[:idx]
    ok_port = const_loaded(before, 0x3C2)
    ok_val = const_loaded(before, 0x63)
    return (ok_oper and ok_port and ok_val,
            f"out操作数(dx,al)={'ok' if ok_oper else outs} "
            f"端口0x3c2={'ok' if ok_port else 'MISSING'} "
            f"值0x63={'ok' if ok_val else 'MISSING'}")


def chk_in8(insns, code, ctx):
    ins = insn_operands_named(insns, "in")
    ok = ("al", "dx") in ins
    return ok, f"in操作数(al,dx)={'ok' if ok else ins}"


def chk_mnem(mnemonic):
    def chk(insns, code, ctx):
        ok = has_insn(insns, mnemonic)
        return ok, f"{mnemonic}指令={'ok' if ok else 'MISSING'}"
    return chk


def chk_halt(insns, code, ctx):
    ok = HALT_SEQ in code
    return ok, f"halt序列FA F4 EB FE={'ok' if ok else 'MISSING'}"


def chk_lidt(insns, code, ctx):
    lidts = [i for i in insns if i.mnemonic == "lidt"]
    ok_mem = any(i.operands and i.operands[0].type == X86_OP_MEM for i in lidts)
    ok_addr = const_loaded(insns, 0x5000)
    return ok_mem and ok_addr, (f"lidt[mem]={'ok' if ok_mem else 'MISSING'} "
                                f"地址0x5000={'ok' if ok_addr else 'MISSING'}")


def chk_read_cs(insns, code, ctx):
    ok = False
    for i in insns:
        for op in i.operands:
            if op.type == X86_OP_REG and i.reg_name(op.reg) == "cs":
                ok = True
    return ok, f"读CS段寄存器={'ok' if ok else 'MISSING'}"


def chk_push_all(insns, code, ctx):
    regs = push_pop_regs(insns, "push")
    want = {"rax", "rbx", "rcx", "rdx", "rsi", "rdi",
            "r8", "r9", "r10", "r11", "r12", "r13", "r14", "r15"}
    ok = len(regs) == 14 and set(regs) == want
    return ok, f"push {len(regs)} 个（应为14，集合一致={set(regs) == want}）"


def chk_pop_all(insns, code, ctx):
    regs = push_pop_regs(insns, "pop")
    want = {"rax", "rbx", "rcx", "rdx", "rsi", "rdi",
            "r8", "r9", "r10", "r11", "r12", "r13", "r14", "r15"}
    ok = len(regs) == 14 and set(regs) == want
    return ok, f"pop {len(regs)} 个（应为14，集合一致={set(regs) == want}）"


def chk_irq_return(insns, code, ctx):
    ok_iret_q = has_insn(insns, "iretq")
    ok_restore = False
    for k, i in enumerate(insns):
        if i.mnemonic != "iretq" or k < 2:
            continue
        prev1, prev2 = insns[k - 1], insns[k - 2]
        pop_ok = (prev1.mnemonic == "pop" and prev1.operands
                  and reg_name(prev1, prev1.operands[0]) == "rbp")
        mov_ok = (prev2.mnemonic == "mov" and len(prev2.operands) == 2
                  and reg_name(prev2, prev2.operands[0]) == "rsp"
                  and reg_name(prev2, prev2.operands[1]) == "rbp")
        ok_restore = pop_ok and mov_ok
    return ok_iret_q and ok_restore, (f"iretq={'ok' if ok_iret_q else 'MISSING'} "
                                      f"栈恢复(mov rsp,rbp;pop rbp)="
                                      f"{'ok' if ok_restore else 'MISSING'}")


def chk_fnaddr(insns, code, ctx):
    found = None
    for i in insns:
        if i.mnemonic != "mov" or len(i.operands) != 2:
            continue
        if reg_name(i, i.operands[0]) != "eax":
            continue
        if i.operands[1].type != X86_OP_IMM:
            continue
        v = i.operands[1].imm
        if BASE <= v < BASE + len(code):
            found = v
    ok = found is not None and code[found - BASE:found - BASE + 4] == b"\x55\x48\x89\xe5"
    tgt = f"{found:#x}" if found is not None else "MISSING"
    return ok, f"函数地址立即数={tgt}（应指向函数序言 55 48 89 e5）"


def chk_sys_exit(insns, code, ctx):
    ok_nr = const_loaded(insns, 60) and has_insn(insns, "syscall")
    ok_rdi = any(i.mnemonic == "mov" and len(i.operands) == 2
                 and reg_name(i, i.operands[0]) == "rdi"
                 and reg_name(i, i.operands[1]) == "rax" for i in insns)
    return ok_nr and ok_rdi, (f"mov eax,60+syscall={'ok' if ok_nr else 'MISSING'} "
                              f"mov rdi,rax={'ok' if ok_rdi else 'MISSING'}")


def mk_exec(expect):
    """执行断言工厂：expect(ctx) -> (ok, detail)。"""
    def chk(insns, code, ctx):
        return expect(ctx)
    return chk


def exec_exit(want):
    def expect(ctx):
        st = ctx["st"]
        ok = st["exit"] == want and st["err"] is None
        return ok, f"sys_exit={st['exit']}（期望{want}） err={st['err']}"
    return mk_exec(expect)


def exec_store(size, want_bytes, addr):
    def expect(ctx):
        uc, st = ctx["uc"], ctx["st"]
        got = bytes(uc.mem_read(addr, size)) if st["exit"] is not None else b""
        ok = got == want_bytes and st["exit"] == 0
        return ok, f"内存[{addr:#x}]={got.hex()}（期望{want_bytes.hex()}） exit={st['exit']}"
    return mk_exec(expect)


def exec_out8():
    def expect(ctx):
        st = ctx["st"]
        ok = st["outs"] == [(0x3C2, 0x63)] and st["exit"] == 0
        return ok, f"OUT 写={[(hex(p), hex(v)) for p, v in st['outs']]}（期望[(0x3c2,0x63)]）"
    return mk_exec(expect)


def exec_in8():
    def expect(ctx):
        st = ctx["st"]
        ok = st["exit"] == 0x5A
        return ok, f"IN→sys_exit={st['exit']:#x}（期望0x5a） err={st['err']}"
    return mk_exec(expect)


def exec_if(want):
    def expect(ctx):
        st = ctx["st"]
        ok = st["exit"] == 0 and st["if_flag"] == want
        return ok, f"IF={st['if_flag']}（期望{want}） exit={st['exit']}"
    return mk_exec(expect)


def exec_int3():
    def expect(ctx):
        st = ctx["st"]
        ok = 3 in st["intrs"]
        return ok, f"触发中断号={st['intrs']}（应含3）"
    return mk_exec(expect)


def exec_read_cs():
    def expect(ctx):
        from unicorn.x86_const import UC_X86_REG_CS
        uc, st = ctx["uc"], ctx["st"]
        cs = uc.reg_read(UC_X86_REG_CS)
        ok = st["exit"] is not None and st["exit"] in (cs & 0xFFFF, cs & 0xFFFFFFFF)
        return ok, f"sys_exit={st['exit']:#x} CS={cs:#x}" if st["exit"] is not None \
            else f"未到达 sys_exit（err={st['err']}）"
    return mk_exec(expect)


def exec_fnaddr():
    def expect(ctx):
        st = ctx["st"]
        code = ctx["code"]
        v = st["exit"]
        ok = (v is not None and BASE <= v < BASE + len(code)
              and code[v - BASE:v - BASE + 4] == b"\x55\x48\x89\xe5")
        return ok, f"fnaddr→sys_exit={v if v is None else hex(v)}（应指向函数序言）"
    return mk_exec(expect)


# --------------------------------------------------------------------------
# 内建清单：源码 + 检查
# --------------------------------------------------------------------------
def stmt_src(stmt):
    return "fn _start() {\n    %s\n    sys_exit(0)\n}\n" % stmt


def expr_src(expr, tail="sys_exit(a)"):
    return "fn _start() {\n    let a = %s\n    %s\n}\n" % (expr, tail)


TARGET_SRC = "fn target() {\n    return 1\n}\n"

BUILTINS = [
    # ---- 内存读写 ----
    dict(name="store8", src=stmt_src("store8(229376, 65)"),
         disasm=chk_store(1, 0x41, SCRATCH),
         exec=(exec_store(1, b"\x41", SCRATCH), None)),
    dict(name="store16", src=stmt_src("store16(229378, 4660)"),
         disasm=chk_store(2, 0x1234, SCRATCH + 2),
         exec=(exec_store(2, b"\x34\x12", SCRATCH + 2), None)),
    dict(name="store32", src=stmt_src("store32(229380, 305419896)"),
         disasm=chk_store(4, 0x12345678, SCRATCH + 4),
         exec=(exec_store(4, b"\x78\x56\x34\x12", SCRATCH + 4), None)),
    dict(name="load8", src=expr_src("load8(229376)"),
         disasm=chk_load(1, True),
         exec=(exec_exit(0xA5), [(SCRATCH, b"\xA5")])),
    dict(name="load16", src=expr_src("load16(229376)"),
         disasm=chk_load(2, True),
         exec=(exec_exit(0xBEEF), [(SCRATCH, b"\xEF\xBE")])),
    dict(name="load32", src=expr_src("load32(229376)"),
         disasm=chk_load(4, False),
         exec=(exec_exit(0xDEADBEEF), [(SCRATCH, b"\xEF\xBE\xAD\xDE")])),
    # ---- 端口 ----
    dict(name="out8", src=stmt_src("out8(962, 99)"),
         disasm=chk_out8, exec=(exec_out8(), None)),
    dict(name="in8", src=expr_src("in8(980)"),
         disasm=chk_in8, exec=(exec_in8(), None)),
    # ---- 中断/停机 ----
    dict(name="cli", src=stmt_src("cli()"), disasm=chk_mnem("cli"),
         exec=(exec_if(0), None)),
    dict(name="sti", src=stmt_src("sti()"), disasm=chk_mnem("sti"),
         exec=(exec_if(1), None)),
    dict(name="halt", src=stmt_src("halt()"), disasm=chk_halt, exec=None),
    dict(name="hlt", src=stmt_src("hlt()"), disasm=chk_mnem("hlt"), exec=None),
    dict(name="int3", src=stmt_src("int3()"), disasm=chk_mnem("int3"),
         exec=(exec_int3(), None)),
    dict(name="lidt", src=stmt_src("lidt(20480)"), disasm=chk_lidt,
         exec=(exec_exit(0), None)),
    # ---- 段/栈/函数地址/退出 ----
    dict(name="read_cs", src=expr_src("read_cs()"), disasm=chk_read_cs,
         exec=(exec_read_cs(), None)),
    dict(name="push_all", src=stmt_src("push_all()"), disasm=chk_push_all, exec=None),
    dict(name="pop_all", src=stmt_src("pop_all()"), disasm=chk_pop_all, exec=None),
    dict(name="irq_return", src=stmt_src("irq_return()"),
         disasm=chk_irq_return, exec=None),
    dict(name="fnaddr", src=TARGET_SRC + expr_src("fnaddr(target)"),
         disasm=chk_fnaddr, exec=(exec_fnaddr(), None)),
    dict(name="sys_exit", src="fn _start() {\n    sys_exit(42)\n}\n",
         disasm=chk_sys_exit, exec=(exec_exit(42), None)),
]


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------
def check_one(builtin, compiler_name, compile_fn, verbose):
    src = builtin["src"]
    res = {"builtin": builtin["name"], "compiler": compiler_name,
           "compiled": 0, "disasm_ok": False, "exec_ok": None,
           "details": []}
    try:
        code = compile_fn(src)
    except Exception as e:  # noqa: BLE001
        res["details"].append(f"编译异常: {e}")
        return res
    res["compiled"] = len(code)
    if not code:
        res["details"].append("产物为空")
        return res
    insns = disasm(code)
    ok, detail = builtin["disasm"](insns, code, {"code": code})
    res["disasm_ok"] = ok
    res["details"].append(f"disasm: {detail}")
    if verbose:
        for i in insns:
            res["details"].append(f"    {i.address:04x}: {i.bytes.hex(' '):<24} "
                                  f"{i.mnemonic} {i.op_str}")
    if builtin.get("exec"):
        expect_fn, prefill = builtin["exec"]
        in_port = 980 if builtin["name"] == "in8" else None
        in_value = 0x5A if builtin["name"] == "in8" else 0
        try:
            uc, st = execute(code, prefill=prefill, in_port=in_port,
                             in_value=in_value)
            eok, edetail = expect_fn(insns, code,
                                     {"code": code, "uc": uc, "st": st})
        except Exception as e:  # noqa: BLE001
            eok, edetail = False, f"执行异常: {e}"
        res["exec_ok"] = eok
        res["details"].append(f"exec: {edetail}")
    return res


def main(argv=None):
    ap = argparse.ArgumentParser(description="内建 codegen 字节级 golden 回归")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("-v", "--verbose", action="store_true", help="打印反汇编")
    ap.add_argument("--builtins", default="", help="只测指定内建（逗号分隔）")
    args = ap.parse_args(argv)

    if not T2_PATH.exists():
        print(f"FAIL: 缺少 {T2_PATH}")
        return 1
    t2 = T2_PATH.read_bytes()
    print(f"mini.py: {HERE / 'bootstrap' / 'mini.py'}")
    print(f"T2.bin : {len(t2)} B  sha256={hashlib.sha256(t2).hexdigest()}")

    todo = BUILTINS
    if args.builtins:
        want = {s.strip() for s in args.builtins.split(",") if s.strip()}
        todo = [b for b in BUILTINS if b["name"] in want]
        if not todo:
            print(f"FAIL: 没有匹配的内建 {sorted(want)}")
            return 1

    results = []
    for b in todo:
        for cname, cfn in (("mini", compile_mini), ("T2", compile_t2)):
            r = check_one(b, cname, cfn, args.verbose)
            results.append(r)
            status = "PASS" if (r["disasm_ok"] and r["exec_ok"] is not False) else "FAIL"
            print(f"  [{status}] {b['name']:<10} {cname:<4} "
                  f"{r['compiled']:>4}B")
            for d in r["details"]:
                if d.startswith("    "):
                    if args.verbose:
                        print(d)
                else:
                    print(f"         {d}")

    # push_all / pop_all 交叉检查：同一编译器里 pop 顺序必须是 push 的严格逆序
    by_name = {b["name"]: b for b in BUILTINS}
    cross_ok = True
    cross_detail = []
    for cname, cfn in (("mini", compile_mini), ("T2", compile_t2)):
        try:
            push_regs = push_pop_regs(disasm(cfn(by_name["push_all"]["src"])), "push")
            pop_regs = push_pop_regs(disasm(cfn(by_name["pop_all"]["src"])), "pop")
            ok = len(push_regs) == 14 and pop_regs == list(reversed(push_regs))
            cross_ok &= ok
            cross_detail.append(f"{cname}: push={len(push_regs)} pop={len(pop_regs)} "
                                f"严格逆序={'ok' if ok else 'FAIL'}")
        except Exception as e:  # noqa: BLE001
            cross_ok = False
            cross_detail.append(f"{cname}: 交叉检查异常 {e}")
    print(f"  [{'PASS' if cross_ok else 'FAIL'}] push_all/pop_all 严格逆序  "
          + " | ".join(cross_detail))

    failed = [r for r in results
              if not (r["disasm_ok"] and r["exec_ok"] is not False)]
    ok = not failed and cross_ok
    print(f"\n内建 {len(todo)} 个 × 2 编译器 = {len(results)} 项；"
          f"FAIL {len(failed)} 项")
    print("RESULT:", "PASS" if ok else "FAIL")
    if args.json:
        print(json.dumps({"t2_sha256": hashlib.sha256(t2).hexdigest(),
                          "results": results, "cross_ok": cross_ok,
                          "ok": ok}, ensure_ascii=False, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
