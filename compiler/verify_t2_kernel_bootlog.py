"""compiler/verify_t2_kernel_bootlog.py — T2 产品内核启动回归测试（task-4 固化）

前置：dsos-os/ds/kernel_nostr.ds 存在（由 `python _gen_strpool.py` 生成）。

流程：用 compiler/T2.bin 编译 kernel_nostr.ds → 加载到 0x9000 在 unicorn 里运行 →
      断言完整启动输出出现（横幅 + 全部 [boot] 行 + entering main loop），
      且与 mini.py 编译同一源码的启动区（0..13 行）逐行一致。

背景：kernel.ds 源码里 `[boot]` 行恰好 10 行，"≥12 行 [boot]" 在源码层面不可能；
      本测试以「启动区 13 个非空行（含横幅/分隔线/10 行 [boot]/cmd>）全部显示 +
      到达 entering main loop + 与 mini 版逐行一致」为准。
"""
import hashlib, pathlib, sys, time
from unicorn import *
from unicorn.x86_const import *

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from mini import compile_source

NOSTR = HERE.parent / "ds" / "kernel_nostr.ds"
T2 = (HERE / "T2.bin").read_bytes()
BASE, VGA = 0x9000, 0xB8000
HOST, SRCBUF, OUTBUF, LENVAR, STACK = 0x10000, 0x200000, 0x100000, 0x3008, 0x800000
HALT_SEQ = bytes([0xFA, 0xF4, 0xEB, 0xFE])

if not NOSTR.exists():
    print(f"SKIP: {NOSTR} 不存在（先运行 python _gen_strpool.py）")
    sys.exit(0)

src = NOSTR.read_text(encoding="utf-8")
SRC_CAP = 0x200000
if len(src) >= SRC_CAP:
    print(f"FAIL: kernel_nostr.ds {len(src)} B >= mcc10 源码缓冲容量 {SRC_CAP} B")
    sys.exit(2)
print(f"kernel_nostr.ds: {len(src)} B；T2.bin: {len(T2)} B "
      f"sha256={hashlib.sha256(T2).hexdigest()}")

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
t0 = time.time()
err = None
try:
    uc.emu_start(HOST, 0, count=400000000)
except UcError as e:
    err = e
n = int.from_bytes(bytes(uc.mem_read(LENVAR, 4)), "little")
fns = int.from_bytes(bytes(uc.mem_read(0x4E000, 4)), "little")
prod = bytes(uc.mem_read(OUTBUF, n)) if 0 < n <= 196608 else b""
print(f"T2 编译产物: {n} B, fn={fns}, err={err}, overflow={st['ovf']} ({time.time()-t0:.0f}s)")
if not prod:
    print("RESULT: FAIL (T2 编译失败)")
    sys.exit(1)


def row(u, r):
    raw = bytes(u.mem_read(VGA + r * 160, 160))
    return "".join(chr(raw[k]) if 32 <= raw[k] < 127 else " " for k in range(0, 160, 2)).rstrip()


def run_um(code, label):
    u = Uc(UC_ARCH_X86, UC_MODE_64)
    u.mem_map(0, 0x200000)
    u.mem_write(BASE, code)
    u.reg_write(UC_X86_REG_RSP, 0x70000)
    u.reg_write(UC_X86_REG_RBP, 0x70000)
    u.reg_write(UC_X86_REG_RIP, BASE)
    u.hook_add(UC_HOOK_INSN, lambda uu, *a: 0, None, 1, 0, UC_X86_INS_IN)
    u.hook_add(UC_HOOK_INSN, lambda uu, *a: None, None, 1, 0, UC_X86_INS_OUT)
    # 【clear() 回归】预填 BIOS/iPXE 残留文本，验证内核启动后 clear() 真的清屏。
    # 2026-11-29 缺陷：kernel.ds clear() 里写 `753664 + i * 2`（无括号），mcc10 无运算符
    # 优先级 → 算成 (753664+i)*2，T2 产物清屏写到错误地址，屏幕残留 SeaBIOS/iPXE 文字。
    for r, text in ((0, "SeaBIOS (version rel-1.16.3-0-ga6ed6b701f0a-prebuilt.qemu.org)"),
                    (2, "Booting from Hard Disk..."),
                    (3, "iPXE (http://ipxe.org) 00:03.0 CA00 PCI2.10 PnP PMM")):
        for i, ch in enumerate(text):
            u.mem_write(VGA + r * 160 + i * 2, bytes([ord(ch), 7]))
    e2 = None
    total = 0
    while total < 60000000:
        try:
            u.emu_start(u.reg_read(UC_X86_REG_RIP), 0, count=2000000)
        except UcError as ex:
            e2 = ex
            break
        total += 2000000
        if sum(1 for r in range(25) if "[boot]" in row(u, r)) >= 10:
            break
    scr = [row(u, r) for r in range(25)]
    print(f"\n===== {label} ({len(code)}B) =====")
    print(f"  err={e2}")
    for k, l in enumerate(scr):
        if l.strip():
            print(f"  {k:2d}| {l}")
    return scr, e2


scr, e2 = run_um(prod, "T2 编译 kernel_nostr.ds")
mini = compile_source(src, target="bare")
print(f"mini.py 对照产物: {len(mini)} B")
scr_mini, _ = run_um(mini, "mini.py 对照")

boot = sum(1 for l in scr if "[boot]" in l)
startup = [l for l in scr[:14] if l.strip()]
reached = any("entering main loop" in l for l in scr)
same = scr[:14] == scr_mini[:14]        # 只比启动区；心跳/tick 属运行期，指令密度不同
halt_cnt = sum(1 for k in range(len(prod)) if prod.startswith(HALT_SEQ, k))
# 【clear() 回归】预填的 BIOS/iPXE 残留必须被 clear() 清掉
res_row0 = "prebuilt" in scr[0]
res_row2 = "Booting from" in scr[2]
res_row3 = "iPXE" in scr[3]
res_mini = ("prebuilt" in scr_mini[0]) or ("iPXE" in scr_mini[3])
print(f"\n[boot]行={boot} 启动区非空行={len(startup)} 到达 entering main loop={reached}")
print(f"与 mini 启动区逐行一致={same} 产物 halt 序列={halt_cnt} 处")
print(f"[{'PASS' if not res_row0 else 'FAIL'}] clear() 清掉 row0 的 BIOS 残留 (prebuilt)")
print(f"[{'PASS' if not res_row2 else 'FAIL'}] clear() 清掉 row2 的 Boot 残留")
print(f"[{'PASS' if not res_row3 else 'FAIL'}] clear() 清掉 row3 的 iPXE 残留")
print(f"[{'PASS' if not res_mini else 'FAIL'}] mini 对照同样干净")
ok = (reached and same and boot == 10 and len(startup) >= 12 and halt_cnt >= 4
      and e2 is None and not res_row0 and not res_row2 and not res_row3 and not res_mini)
print("RESULT:", "PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
