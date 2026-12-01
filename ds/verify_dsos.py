"""dsos-os/ds/verify_dsos.py — 验证「全 Ds 源码编译出的内核」在裸机下真的运行。

场景：
  A. 启动：横幅 + 日志 + 心跳推进 + ESC 停机
  B. 输入 "help" + Enter → 帮助文本落屏
  C. 输入 "shutdown" + Enter → ACPI S5 写 PM1a_CNT（0x604 = 0x3400）并停机
  D. 输入未知命令 → 提示 unknown
"""
import pathlib, struct, sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "compiler"))
from unicorn import *
from unicorn.x86_const import *
from mini import compile_source

SRC = (HERE / "kernel.ds").read_text(encoding="utf-8")
CODE = compile_source(SRC, target="bare")
HALT_SEQ = bytes([0xFA, 0xF4, 0xEB, 0xFE])
# 内核里有多处 halt()（ESC 分支、shutdown 分支），全部收集
halt_offs = [i for i in range(len(CODE)) if CODE.startswith(HALT_SEQ, i)]


def at_halt(off):
    for h in halt_offs:
        if h <= off <= h + 4:
            return True
    return False
print(f"kernel.ds 编译: {len(CODE)} 字节（上限 73000：MBR 读盘容量 73728）")
if len(CODE) > 73000:
    print("FAIL: 超出 73000 字节（MBR 读盘容量 73728）")
    sys.exit(1)

BASE = 0x9000
KEY = {"h": 0x23, "e": 0x12, "l": 0x26, "p": 0x19, "s": 0x1F, "u": 0x16,
       "t": 0x14, "d": 0x20, "o": 0x18, "w": 0x11, "n": 0x31,
       "\n": 0x1C, "\x1b": 0x01, "g": 0x22, "f": 0x21, "c": 0x2E, "x": 0x2D,
       "i": 0x17, "r": 0x13, "q": 0x10, "m": 0x32, "k": 0x25, "a": 0x1E,
       "3": 0x04}


def keys_of(s):
    return [KEY[c] for c in s]


def boot(with_acpi=False, with_ata=False):
    uc = Uc(UC_ARCH_X86, UC_MODE_64)
    uc.mem_map(0, 0x200000)
    uc.mem_write(BASE, CODE)
    uc.reg_write(UC_X86_REG_RSP, 0x70000)
    uc.reg_write(UC_X86_REG_RBP, 0x70000)
    uc.reg_write(UC_X86_REG_RIP, BASE)

    if with_acpi:
        rsdp = bytearray(36)
        rsdp[0:8] = b"RSD PTR "
        rsdp[16:20] = (0xF0000).to_bytes(4, "little")
        uc.mem_write(0xE0000, bytes(rsdp))
        rsdt = bytearray(40)
        rsdt[0:4] = b"RSDT"
        rsdt[4:8] = (40).to_bytes(4, "little")
        rsdt[36:40] = (0xF1000).to_bytes(4, "little")
        uc.mem_write(0xF0000, bytes(rsdt))
        fadt = bytearray(256)
        fadt[0:4] = b"FACP"
        fadt[4:8] = (244).to_bytes(4, "little")
        fadt[64:68] = (0x604).to_bytes(4, "little")
        uc.mem_write(0xF1000, bytes(fadt))

    st = {"keys": [], "outs": [], "halted": False}
    # 假 ATA 主设备：扇区内容带 0x55AA 签名 + 自校验标记
    sector = bytearray(512)
    sector[0] = 0xAB
    sector[1] = 0xCD
    sector[2] = 0x12
    sector[3] = 0x34
    for i in range(4, 446):
        sector[i] = (i * 7) & 0xFF
    sector[446] = 0x80
    sector[510] = 0x55
    sector[511] = 0xAA
    st["ata_sector"] = bytes(sector)
    st["ata"] = {"idx": 0, "drq": False}

    def on_in(uc, *args):
        port = args[0]
        if with_ata:
            if port == 0x1F7:
                return 0x58 if st["ata"]["drq"] else 0x40
            if port == 0x1F0:
                idx = st["ata"]["idx"]
                if idx < 256:
                    off = idx * 2
                    word = sector[off] | (sector[off + 1] << 8)
                    st["ata"]["idx"] = idx + 1
                    if st["ata"]["idx"] >= 256:
                        st["ata"]["drq"] = False
                    return word
                return 0
            if 0x1F1 <= port <= 0x1F6:
                return 0
        if port == 0x64:
            return 1 if st["keys"] else 0
        if port == 0x60:
            return st["keys"].pop(0) if st["keys"] else 0
        return 0

    def on_out(uc, *args):
        port, val = args[0], args[2] & 0xFF
        st["outs"].append((port, val))
        if with_ata and port == 0x1F7 and val == 0x20:
            st["ata"]["drq"] = True
            st["ata"]["idx"] = 0

    uc.hook_add(UC_HOOK_INSN, on_in, None, 1, 0, UC_X86_INS_IN)
    uc.hook_add(UC_HOOK_INSN, on_out, None, 1, 0, UC_X86_INS_OUT)
    return uc, st


def row(uc, r):
    raw = bytes(uc.mem_read(0xB8000 + r * 160, 160))
    return "".join(chr(raw[i]) if 32 <= raw[i] < 127 else " " for i in range(0, 160, 2)).rstrip()


def screen(uc, n=25):
    return "\n".join(row(uc, r) for r in range(n))


def run(uc, n):
    try:
        uc.emu_start(uc.reg_read(UC_X86_REG_RIP), 0, count=n)
    except UcError as e:
        print("  stop:", e)


results = {}

# ---------- A. 启动 + 日志 + 心跳 + ESC ----------
uc, st = boot()
run(uc, 2000000)
hb1 = row(uc, 21)
run(uc, 2000000)
hb2 = row(uc, 21)
st["keys"] = keys_of("\x1b")
run(uc, 1000000)
rip_off = uc.reg_read(UC_X86_REG_RIP) - BASE
scr = screen(uc, 25)
print("=== A. 启动 ===")
print(scr)
results["A 横幅"] = "DsOS v1.1" in row(uc, 0) and "Ds toolchain" in row(uc, 1)
results["A 日志"] = "entering main loop" in scr and "ACPI S5" in scr
results["A 心跳推进"] = hb1.startswith("[beat") and hb1 != hb2
results["A ESC 停机"] = at_halt(rip_off)
print(f"  心跳: {hb1!r} -> {hb2!r}")

# ---------- B. help ----------
uc, st = boot()
st["keys"] = keys_of("help\n")
run(uc, 12000000)
scr = screen(uc, 25)
print("\n=== B. help ===")
print(scr)
results["B help 生效"] = "this text" in scr and "same as shutdown" in scr
results["B 命令行回显"] = "cmd>" in scr

# ---------- C. shutdown（ACPI） ----------
uc, st = boot(with_acpi=True)
st["keys"] = keys_of("shutdown\n")
run(uc, 20000000)
scr = screen(uc, 25)
outs = st["outs"]
pm_writes = [(p, v) for p, v in outs if p in (0x604, 0x605)]
print("\n=== C. shutdown ===")
print(scr)
print(f"  端口写入: {[(hex(p), hex(v)) for p, v in pm_writes]}")
results["C shutdown 日志"] = "shutdown -> ACPI S5" in scr
results["C ACPI 0x604=0x3400"] = (0x604, 0x00) in pm_writes and (0x605, 0x34) in pm_writes
rip_off = uc.reg_read(UC_X86_REG_RIP) - BASE
results["C 停机"] = at_halt(rip_off)
print(f"  halt 位置 {halt_offs}, 最终 RIP 偏移 {rip_off}")

# ---------- E. log（内存日志环） ----------
uc, st = boot()
st["keys"] = keys_of("log\n")
run(uc, 12000000)
scr = screen(uc, 25)
print("\n=== E. log ===")
print(scr)
results["E log 翻出历史"] = "memory log ring" in scr or "[boot] clear screen" in scr
results["E log 结束标记"] = "end of log" in scr

# ---------- F. off（关机快捷键） ----------
uc, st = boot(with_acpi=True)
st["keys"] = keys_of("off\n")
run(uc, 20000000)
scr = screen(uc, 25)
outs = st["outs"]
pm_writes = [(p, v) for p, v in outs if p in (0x604, 0x605)]
print("\n=== F. off ===")
print(scr)
print(f"  端口写入: {[(hex(p), hex(v)) for p, v in pm_writes]}")
results["F off 日志"] = "off -> ACPI S5" in scr
results["F off ACPI 0x3400"] = (0x604, 0x00) in pm_writes and (0x605, 0x34) in pm_writes
rip_off = uc.reg_read(UC_X86_REG_RIP) - BASE
results["F off 停机"] = at_halt(rip_off)

# ---------- G. 异常（IDT） ----------
# 注意：unicorn 不执行 IDT 处理器（int 指令只触发 UC_HOOK_INTR）。
# 因此分三层验证：IDT 表结构 / int3 是否执行 / 处理器代码本身能否跑通。
uc, st = boot()
intnos = []
uc.hook_add(UC_HOOK_INTR, lambda u, intno, ud: intnos.append(intno))
st["keys"] = keys_of("exc\n")
run(uc, 20000000)

# 1) IDT 表结构：读 vector 3 的门描述符
gate = bytes(uc.mem_read(0x5000 + 3 * 16, 16))
g_off = (int.from_bytes(gate[0:2], "little")
         | (int.from_bytes(gate[6:8], "little") << 16)
         | (int.from_bytes(gate[8:12], "little") << 32))
g_sel = int.from_bytes(gate[2:4], "little")
g_type = gate[5]
idt_ok = g_type == 0x8E and g_sel == 0x18 and 0x9000 <= g_off < 0x9000 + len(CODE)
print(f"\n=== G. 异常 ===")
print(f"  IDT[3]: type={g_type:#x} sel={g_sel:#x} handler={g_off:#x}")
print(f"  int3 触发的 intno: {intnos}")

# 2) 处理器代码单独跑通（模拟 CPU 已进入处理器）
uc2 = Uc(UC_ARCH_X86, UC_MODE_64)
uc2.mem_map(0, 0x200000)
uc2.mem_write(0x9000, CODE)
uc2.reg_write(UC_X86_REG_RSP, 0x70000)
uc2.reg_write(UC_X86_REG_RBP, 0x70000)
uc2.reg_write(UC_X86_REG_RIP, g_off)
try:
    uc2.emu_start(g_off, 0, count=200000)
except UcError:
    pass
raw = bytes(uc2.mem_read(0xB8000 + 22 * 160, 160))
line22 = "".join(chr(raw[i]) if 32 <= raw[i] < 127 else " " for i in range(0, 160, 2)).rstrip()
raw23 = bytes(uc2.mem_read(0xB8000 + 23 * 160, 160))
line23 = "".join(chr(raw23[i]) if 32 <= raw23[i] < 127 else " " for i in range(0, 160, 2)).rstrip()
handler_screen = line22 + " | " + line23
handler_ok = "EXCEPTION" in line22 and at_halt(uc2.reg_read(UC_X86_REG_RIP) - 0x9000)
print(f"  处理器直接输出: {handler_screen!r}")

results["G IDT 门描述符正确"] = idt_ok
results["G int3 已执行"] = 3 in intnos
results["G 处理器代码可跑通"] = handler_ok
results["G 命名异常"] = "BP breakpoint" in handler_screen

# ---------- H. PIC/PIT 与时钟中断处理器 ----------
uc, st = boot()
st["keys"] = keys_of("irq\n")
run(uc, 20000000)
outs = st["outs"]
print("\n=== H. IRQ 武装 ===")
print(f"  端口写: {[(hex(p), hex(v)) for p, v in outs if p in (0x20,0x21,0xA0,0xA1,0x43,0x40)][:14]}")
pic_ok = ((0x20, 0x11) in outs and (0x21, 0x20) in outs and
          (0xA0, 0x11) in outs and (0xA1, 0x28) in outs and
          (0x21, 0xFE) in outs)
pit_ok = (0x43, 0x36) in outs and (0x40, 0x37) in outs and (0x40, 0x5D) in outs
iflag = (uc.reg_read(UC_X86_REG_EFLAGS) >> 9) & 1
results["H PIC 重映射到 0x20/0x28"] = pic_ok
results["H PIT 50Hz 已编程"] = pit_ok
results["H 中断已开启 (IF=1)"] = iflag == 1
print(f"  PIC={pic_ok} PIT={pit_ok} IF={iflag}")

# 用假中断帧直接调用时钟处理器，验证 iretq 返回路径
gate32 = bytes(uc.mem_read(0x5000 + 32 * 16, 16))
h_off = (int.from_bytes(gate32[0:2], "little")
         | (int.from_bytes(gate32[6:8], "little") << 16)
         | (int.from_bytes(gate32[8:12], "little") << 32))
halt_addr = 0x9000 + halt_offs[0]
FRAME = 0x6F00
uc.mem_write(FRAME, halt_addr.to_bytes(8, "little"))          # iretq -> RIP
uc.mem_write(FRAME + 8, (0x18).to_bytes(8, "little"))         # CS
uc.mem_write(FRAME + 16, (0x202).to_bytes(8, "little"))       # RFLAGS (IF=1)
tick_before = int.from_bytes(bytes(uc.mem_read(0x4F08, 4)), "little")
outs.clear()
uc.reg_write(UC_X86_REG_RSP, FRAME)
uc.reg_write(UC_X86_REG_RBP, FRAME)
uc.reg_write(UC_X86_REG_RIP, h_off)
try:
    uc.emu_start(h_off, 0, count=20000)
except UcError:
    pass
tick_after = int.from_bytes(bytes(uc.mem_read(0x4F08, 4)), "little")
eoi = (0x20, 0x20) in st["outs"]
rip_now = uc.reg_read(UC_X86_REG_RIP)
print(f"\n  时钟处理器: handler={h_off:#x} tick {tick_before} -> {tick_after} EOI={eoi} RIP={rip_now:#x} @RIP={bytes(uc.mem_read(rip_now,2)).hex()}")
results["H 时钟处理器递增 tick"] = tick_after == tick_before + 1
results["H 时钟处理器发 EOI"] = eoi
# 注：unicorn 无 GDT，iretq 的特权级返回会抛异常（与 IDT 投递同类限制）。
# 这里验证的是"处理器体执行完毕并到达 iretq"，返回路径标为未验证。
rip_bytes = bytes(uc.mem_read(rip_now, 2))
results["H 处理器执行到 iretq"] = rip_bytes == bytes([0x48, 0xCF])

# ---------- D. 未知命令 ----------
uc, st = boot()
st["keys"] = keys_of("h\n")   # 单字母 h：未映射成命令 -> unknown
run(uc, 12000000)
scr = screen(uc, 25)
print("\n=== D. 未知命令 ===")
print(scr)
results["D unknown 提示"] = "unknown, type" in scr

# ---------- J. COM1 串口双路输出 ----------
uc, st = boot()
run(uc, 2500000)
outs = st["outs"]
ser_ports = {(p, v) for p, v in outs}
init_ok = ((0x3F9, 0) in ser_ports and (0x3FB, 0x80) in ser_ports
           and (0x3F8, 1) in ser_ports and (0x3FB, 3) in ser_ports
           and (0x3FC, 11) in ser_ports)
ser_bytes = bytes(v for p, v in outs if p == 0x3F8)
ser_text = ser_bytes.decode("latin-1", "replace")
print("\n=== J. COM1 串口 ===")
print(f"  串口寄存器写: {sorted((hex(p), hex(v)) for p, v in ser_ports if 0x3F8 <= p <= 0x3FD)}")
print(f"  串口收到 {len(ser_bytes)} 字节，前 120: {ser_text[:120]!r}")
results["J 串口 16550 初始化"] = init_ok
results["J 串口双路日志（[boot] + entering main loop）"] = (
    "[boot]" in ser_text and "entering main loop" in ser_text)
results["J 串口 CRLF 换行"] = "\r\n" in ser_text

# ---------- K. 堆 kfree：分配/释放/复用/合并（memtest 命令） ----------
uc, st = boot()
st["keys"] = keys_of("memtest\n")
run(uc, 25000000)
scr = screen(uc, 25)
ov, reused, merged, used_after = struct.unpack(
    "<4i", bytes(uc.mem_read(0x5340, 16)))
print("\n=== K. 堆 kfree / memtest ===")
print(f"  结果: overlap={ov} reused={reused} merged={merged} used_after={used_after}")
print("\n".join(scr.splitlines()[:16]))
results["K memtest 10 块活块无重叠"] = ov == 0
results["K memtest 释放块被复用（>=5）"] = reused >= 5
results["K memtest 相邻合并 + 释放后账面归零"] = (merged == 1 and used_after == 0)

# ---------- L. 多任务调度 ----------
# unicorn 不投递硬件中断，无法验证时间片抢占（QEMU 脚本负责）；这里验证：
#   1) task_init 生成的两段切换机器码字节正确
#   2) tasks 命令构造的任务表/iretq 初始上下文正确
uc, st = boot()
run(uc, 1500000)
sw = bytes(uc.mem_read(22560, 21))   # 切换桩已从 0x5800 挪到 0x5820（0x5800 留给 IDT[0x80]）
bootstub = bytes(uc.mem_read(22592, 24))
park = bytes(uc.mem_read(22624, 2))
mov_abs = bytes([139, 4, 37])           # mov eax, [disp32]
stub_ok = (sw[0] == 85
           and sw[1:4] == mov_abs and sw[4:8] == (24336).to_bytes(4, "little")
           and sw[8:10] == bytes([137, 32])
           and sw[10:13] == mov_abs and sw[13:17] == (24340).to_bytes(4, "little")
           and sw[17:19] == bytes([139, 32])
           and sw[19:21] == bytes([93, 195])
           and bootstub[0:2] == bytes([65, 95]) and bootstub[22:24] == bytes([72, 207])
           and park == bytes([235, 254]))
cs_stored = int.from_bytes(bytes(uc.mem_read(0x5F18, 4)), "little")
ss_stored = int.from_bytes(bytes(uc.mem_read(0x5F1C, 4)), "little")
st["keys"] = keys_of("tasks\n")
run(uc, 15000000)
mem = bytes(uc.mem_read(0x5F00, 32))
running, count, cur, switches = struct.unpack("<4i", mem[:16])
t1_base = 24408                         # 0x5F58: task1 表项
t1 = bytes(uc.mem_read(t1_base, 24))
t1_rsp, _, t1_id, t1_state, t1_stack, t1_ctr = struct.unpack("<6i", t1)
t2_base = 24432
t2 = bytes(uc.mem_read(t2_base, 24))
t2_rsp, _, t2_id, t2_state, t2_stack, t2_ctr = struct.unpack("<6i", t2)
ta_addr = int.from_bytes(bytes(uc.mem_read(0x5F28, 4)), "little")
tb_addr = int.from_bytes(bytes(uc.mem_read(0x5F2C, 4)), "little")
# iretq 帧：任务表 [0]=初始 rsp（指向切换桩保存区），帧在 +128..+167
ta_rip = int.from_bytes(bytes(uc.mem_read(t1_rsp + 128, 4)), "little")
tb_rip = int.from_bytes(bytes(uc.mem_read(t2_rsp + 128, 4)), "little")
ta_fl = int.from_bytes(bytes(uc.mem_read(t1_rsp + 144, 4)), "little")
ta_rsp = int.from_bytes(bytes(uc.mem_read(t1_rsp + 152, 4)), "little")
ta_ss = int.from_bytes(bytes(uc.mem_read(t1_rsp + 160, 4)), "little")
ca = int.from_bytes(bytes(uc.mem_read(0x5FA0, 4)), "little")
print("\n=== L. 多任务 ===")
print(f"  stub_ok={stub_ok} cs={cs_stored} ss={ss_stored}")
print(f"  running={running} count={count} cur={cur} switches={switches}")
print(f"  task1: rsp={t1_rsp} id={t1_id} state={t1_state} stack={t1_stack} ctr={t1_ctr}")
print(f"  task2: rsp={t2_rsp} id={t2_id} state={t2_state} stack={t2_stack} ctr={t2_ctr}")
print(f"  task_a: addr={ta_addr} iretq_rip={ta_rip} rflags={ta_fl} rsp={ta_rsp} "
      f"ss={ta_ss} ctrA={ca}")
results["L 切换桩机器码正确"] = stub_ok and cs_stored == 24 and ss_stored == 16
results["L 任务表 3 项 + iretq 初始上下文正确"] = (
    count == 3 and t1_state == 1 and t2_state == 1
    and ta_rip == ta_addr and tb_rip == tb_addr and ta_fl == 514
    and t1_stack != t2_stack and ta_rsp == (t1_stack + 16384) and ta_ss == 16)

# ---------- M. ATA PIO 磁盘驱动（假 IDE 主设备：扇区含 0x55AA）----------
uc, st = boot(with_ata=True)
st["keys"] = keys_of("disk\n")
run(uc, 25000000)
present = struct.unpack("<i", bytes(uc.mem_read(0x5F90, 4)))[0]
read_ok = struct.unpack("<i", bytes(uc.mem_read(0x5F94, 4)))[0]
sig16 = struct.unpack("<i", bytes(uc.mem_read(0x5F98, 4)))[0]
buf = struct.unpack("<i", bytes(uc.mem_read(0x5F9C, 4)))[0]
data = bytes(uc.mem_read(buf, 512)) if 0 < buf < 0x1F0000 else b""
scr = screen(uc, 25)
print("\n=== M. ATA PIO 磁盘 ===")
print(f"  present={present} read_ok={read_ok} sig16={sig16:#x} buf={buf:#x}")
print("  " + " | ".join(r for r in scr.splitlines() if "[disk]" in r))
results["M ATA 主设备检测"] = present == 1
results["M ATA PIO 读 LBA0 得到 0xAA55 签名"] = (read_ok == 1 and sig16 == 0xAA55)
results["M ATA PIO 16 位搬运 512B 数据正确"] = (data == st["ata_sector"])

# ---------- N. 用户态 ring3 + int 0x80（静态结构；真实 CPL3 执行由 QEMU 脚本验证）----------
uc, st = boot()
st["keys"] = keys_of("ring3\n")
run(uc, 25000000)
gdt = bytes(uc.mem_read(20288, 64))


def gd(i, off):
    return int.from_bytes(gdt[i * 8 + off:i * 8 + off + 4], "little")


gdtr_limit = int.from_bytes(bytes(uc.mem_read(20268, 2)), "little")
gdtr_base = int.from_bytes(bytes(uc.mem_read(20270, 4)), "little")
tss_rsp0 = int.from_bytes(bytes(uc.mem_read(20356, 4)), "little")
tss_iopb = int.from_bytes(bytes(uc.mem_read(20454, 2)), "little")
gate = bytes(uc.mem_read(0x5800, 16))       # IDT[0x80] 门
gate_off = int.from_bytes(gate[0:2], "little") | (int.from_bytes(gate[6:8], "little") << 16)
gate_cs = int.from_bytes(gate[2:4], "little")
gate_type = gate[5]
ucode = bytes(uc.mem_read(0x60000, 12))
umsg = bytes(uc.mem_read(0x60600, 6))
pt_u = [(int.from_bytes(bytes(uc.mem_read(a, 4)), "little") & 4) != 0
        for a in (4096, 8192, 12288)]
print("\n=== N. ring3 / int 0x80 ===")
print(f"  GDTR limit={gdtr_limit} base={gdtr_base:#x} TSS.rsp0={tss_rsp0:#x} iopb={tss_iopb}")
print(f"  GDT hi: data={gd(2, 4):#x} code={gd(3, 4):#x} ucode={gd(4, 4):#x} "
      f"udata={gd(5, 4):#x} tss_hi={gd(6, 4):#x}")
print(f"  IDT[0x80]: off={gate_off:#x} cs={gate_cs} type={gate_type:#x}")
print(f"  user code={ucode.hex()} msg={umsg!r} page_U={pt_u}")
results["N ring3 GDT/TSS 结构正确"] = (
    gdtr_limit == 63 and gdtr_base == 20288
    and gd(2, 4) == 0x00CF9200 and gd(3, 4) == 0x00AF9A00
    and gd(4, 4) == 0x00AFFA00 and gd(5, 4) == 0x00CFF200
    and gd(6, 4) in (0x00008900, 0x00008B00)   # ltr 后 busy 位会置 1
    and gd(6, 0) == ((103 & 0xFFFF) | (20352 << 16))
    and tss_rsp0 == 131072 and tss_iopb == 104)
results["N ring3 IDT[0x80] DPL3 门 + 用户代码 + 页表 U 位"] = (
    gate_off == 22880 and gate_cs == 24 and gate_type == 0xEE
    and ucode[0] == 0xB8 and ucode[1] == 1 and ucode[5] == 0xBB
    and ucode[6:10] == (0x60600).to_bytes(4, "little")
    and umsg == b"ring3:" and pt_u == [True, True, True])

print("\n=== 结论 ===")
ok_all = True
for k, v in results.items():
    ok_all &= v
    print(f"[{'PASS' if v else 'FAIL'}] {k}")
print("RESULT:", "PASS" if ok_all else "FAIL")
sys.exit(0 if ok_all else 1)
