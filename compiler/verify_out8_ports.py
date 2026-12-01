"""compiler/verify_out8_ports.py — 产品路径 out8 端口写回归测试（2026-11-29 out8 参数顺序 bug 固化）

背景：mcc10 的 intr_out8 曾把端口/数据互换（rdx=值、AL=端口低字节），导致 T2 编译的
      GUI 内核里 VGA mode 13h / PIC / PIT / PS2 / ACPI 全部写到错误端口。
      该 bug 自 mcc10 诞生就存在，直到自举链第一次真正调用 out8（GUI 内核）才暴露。
      教训：自举编译器必须被真实项目的全部内建覆盖测试。

本测试（端到端，不占 QEMU 端口）：
  1) 用 compiler/T2.bin 编译官方 ds/kernel_nostr.ds
  2) unicorn 加载到 0x9000，注入 "gui\\n" 键盘，运行到 gui_active=1
  3) 捕获所有 out8(port, value)，断言关键 VGA/PS2/PIC/PIT 端口写正确，
     且不存在"交换后"的错误写
  4) 对照 mini.py 产物（同一 kernel_nostr.ds）应有同样的正确端口写

前置：ds/kernel_nostr.ds 存在（`python _gen_strpool.py` 生成）；不存在则 SKIP。
"""
import hashlib, pathlib, sys, time
from unicorn import *
from unicorn.x86_const import *

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from mini import compile_source

NOSTR = HERE.parent / "ds" / "kernel_nostr.ds"
T2 = (HERE / "T2.bin").read_bytes()
HOST, SRCBUF, OUTBUF, LENVAR, STACK = 0x10000, 0x200000, 0x100000, 0x3008, 0x800000
BASE = 0x9000
KEY = {"g": 0x22, "u": 0x16, "i": 0x17, "\n": 0x1C}

if not NOSTR.exists():
    print(f"SKIP: {NOSTR} 不存在（先运行 python _gen_strpool.py）")
    sys.exit(0)
SRC = NOSTR.read_text(encoding="utf-8")
SRC_CAP = 0x200000
if len(SRC) >= SRC_CAP:
    print(f"FAIL: kernel_nostr.ds {len(SRC)} B >= mcc10 源码缓冲容量 {SRC_CAP} B")
    sys.exit(2)
print(f"kernel_nostr.ds: {len(SRC)} B；T2.bin: {len(T2)} B sha256={hashlib.sha256(T2).hexdigest()}")


def t2_compile(src):
    uc = Uc(UC_ARCH_X86, UC_MODE_64)
    uc.mem_map(0, 0x2000000)
    uc.mem_write(HOST, T2)
    uc.mem_write(SRCBUF, src.encode() + b"\x00")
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
    out = bytes(uc.mem_read(OUTBUF, n)) if 0 < n <= 196608 else b""
    return out, n, err, st["ovf"]


def run_gui(code, label):
    uc = Uc(UC_ARCH_X86, UC_MODE_64)
    uc.mem_map(0, 0x200000)
    uc.mem_write(BASE, code)
    uc.reg_write(UC_X86_REG_RSP, 0x70000)
    uc.reg_write(UC_X86_REG_RBP, 0x70000)
    uc.reg_write(UC_X86_REG_RIP, BASE)
    keys = [KEY[c] for c in "gui\n"]
    outs = []

    def on_in(u, *args):
        port = args[0]
        if port == 0x64:
            return 1 if keys else 0
        if port == 0x60:
            return keys.pop(0) if keys else 0
        return 0

    def on_out(u, *args):
        outs.append((args[0], args[2] & 0xFF))

    uc.hook_add(UC_HOOK_INSN, on_in, None, 1, 0, UC_X86_INS_IN)
    uc.hook_add(UC_HOOK_INSN, on_out, None, 1, 0, UC_X86_INS_OUT)
    err = None
    total = 0
    gui = 0
    while total < 40000000:
        try:
            uc.emu_start(uc.reg_read(UC_X86_REG_RIP), 0, count=2000000)
        except UcError as e:
            err = e
            break
        total += 2000000
        gui = int.from_bytes(bytes(uc.mem_read(23584, 4)), "little")
        if gui == 1 and total >= 4000000:
            break
    return outs, gui, err, total


t0 = time.time()
code, n, err, ovf = t2_compile(SRC)
print(f"T2 编译: {n} B, err={err}, overflow={ovf} ({time.time()-t0:.0f}s)")
if not code:
    print("RESULT: FAIL (T2 编译失败)")
    sys.exit(1)

# 未解析调用（call $+5）应为 0：若有说明缺内建/函数没登记
disp0 = sum(1 for k in range(len(code) - 4) if code[k] == 0xE8 and code[k + 1:k + 5] == b"\x00\x00\x00\x00")
print(f"未解析调用 call $+5: {disp0} 处（应为 0）")

outs, gui, gerr, instrs = run_gui(code, "T2")
print(f"T2 内核注入 gui\\n: instrs≈{instrs} err={gerr} gui_active={gui}")
print(f"  捕获 out8 端口写 {len(outs)} 次")

EXPECT = [(0x3C2, 0x63), (0x3C4, 0x00), (0x3C5, 0x03), (0x3D4, 0x11), (0x3D5, 0x5F),
          (0x3CE, 0x00), (0x3C0, 0x00), (0x64, 0xA8), (0x64, 0x20), (0x64, 0x60),
          (0x64, 0xD4), (0x60, 0xF6), (0x20, 0x11), (0x21, 0x20), (0xA0, 0x11),
          (0xA1, 0x28), (0x21, 0xF8), (0xA1, 0xEF), (0x43, 0x36), (0x40, 0x37)]
# out8 参数顺序反转时会出现这些"端口=值/数据=端口低字节"的错误写
SWAPPED = [(0x63, 0xC2), (0x11, 0xD4), (0xA8, 0x64), (0x20, 0x21)]

missing = [p for p in EXPECT if p not in outs]
bad = [p for p in SWAPPED if p in outs]
ok = gui == 1 and gerr is None and disp0 == 0 and not missing and not bad
# mini 对照
mini = compile_source(SRC, target="bare")
outs_m, gui_m, gerr_m, _ = run_gui(mini, "mini")
missing_m = [p for p in EXPECT if p not in outs_m]
ok = ok and gui_m == 1 and not missing_m

print(f"  正确端口写: 期望 {len(EXPECT)} 个；缺失 {len(missing)} {missing}")
print(f"  交换后的错误写（必须为空）: {bad}")
print(f"  mini 对照: gui_active={gui_m} 期望写缺失 {len(missing_m)} {missing_m}")
print(f"  [{'PASS' if ok else 'FAIL'}] out8 端口写正确（T2 与 mini 语义一致）")
print("\nRESULT:", "PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
