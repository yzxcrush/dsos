"""dsos-os/ds/ui_diag_emu.py — 用 unicorn 模拟诊断版 stage2（16 位实模式 + 假 BIOS），
检查打印顺序 / 控制流是否正确（不需要真机/QEMU）。

假 BIOS：
  int 10h: AH=0x0E 电传输出（收集字符）；AH=0x0F 返回模式 3；AH=0x00 设文本模式；
           AH=0x4F00/4F01/4F02/4F03 返回一份假 VBE（2 个候选模式，含 1024x768x32）
  int 16h: AH=0 返回按键（第 1 次 'x'，之后 'r'）
  int 19h: 停止模拟
只打印 ASCII。
"""
import pathlib
import struct
import sys

from unicorn import Uc, UcError, UC_ARCH_X86, UC_MODE_16, UC_HOOK_INTR
from unicorn.x86_const import (
    UC_X86_REG_AX, UC_X86_REG_BX, UC_X86_REG_CX, UC_X86_REG_DX,
    UC_X86_REG_SI, UC_X86_REG_DI, UC_X86_REG_ES, UC_X86_REG_DS,
    UC_X86_REG_CS, UC_X86_REG_IP, UC_X86_REG_SP, UC_X86_REG_SS, UC_X86_REG_FLAGS,
)

HERE = pathlib.Path(__file__).resolve().parent
S2 = HERE / "stage2_vbe_diag.bin"
S2_BASE = 0x8000

# 假 VBE 控制器信息（0x6000）与模式信息（0x6200）
MODE_LIST_OFF = 0x6400
MODES = [0x0115, 0x0118, 0x0111]     # 640x480x32, 1024x768x32, 640x480x16
MODE_INFO = {
    0x0115: dict(attr=0x009B, pitch=2560, w=640, h=480, bpp=32, fb=0xE0000000),
    0x0118: dict(attr=0x009B, pitch=4096, w=1024, h=768, bpp=32, fb=0xE0001000),
    0x0111: dict(attr=0x001B, pitch=1280, w=640, h=480, bpp=16, fb=0xE0002000),
}


def main():
    s2 = S2.read_bytes()
    uc = Uc(UC_ARCH_X86, UC_MODE_16)
    uc.mem_map(0, 0x110000)
    uc.mem_write(S2_BASE, s2)
    out = []
    state = {"keys": ["x", "r"], "mode": 3, "set_mode": None, "reboot": False,
             "vbe_calls": [], "done": False}

    def rd(reg):
        return uc.reg_read(reg) & 0xFFFF

    def wr(reg, v):
        uc.reg_write(reg, v & 0xFFFF)

    def set_ax(v):
        wr(UC_X86_REG_AX, v & 0xFFFF)

    def hook_intr(uc_, intno):
        if intno == 0x10:
            ah = rd(UC_X86_REG_AX) >> 8
            al = rd(UC_X86_REG_AX) & 0xFF
            state["vbe_calls"].append(ah)
            if ah == 0x0E:
                out.append(al)
            elif ah == 0x0F:
                set_ax((rd(UC_X86_REG_AX) & 0xFF00) | state["mode"])
            elif ah == 0x00:
                state["mode"] = al
            elif (ah == 0x4F) and (al == 0x00):
                di = rd(UC_X86_REG_DI)
                es = rd(UC_X86_REG_ES)
                base = (es << 4) + di
                buf = bytearray(512)
                buf[0:4] = b"VBE2"
                struct.pack_into("<H", buf, 4, 0x0300)      # VbeVersion 3.0
                struct.pack_into("<I", buf, 10, 0)
                struct.pack_into("<H", buf, 14, MODE_LIST_OFF)  # VideoModePtr off
                struct.pack_into("<H", buf, 16, 0x0000)         # seg
                struct.pack_into("<H", buf, 18, 64)             # TotalMem
                uc.mem_write(base, bytes(buf))
                # 模式列表
                lst = b"".join(struct.pack("<H", m) for m in MODES) + b"\xff\xff"
                uc.mem_write(MODE_LIST_OFF, lst)
                set_ax(0x004F)
            elif (ah == 0x4F) and (al == 0x01):
                cx = rd(UC_X86_REG_CX)
                info = MODE_INFO.get(cx, dict(attr=0, pitch=0, w=0, h=0, bpp=0, fb=0))
                di = rd(UC_X86_REG_DI)
                es = rd(UC_X86_REG_ES)
                base = (es << 4) + di
                buf = bytearray(256)
                struct.pack_into("<H", buf, 0, info["attr"])
                struct.pack_into("<H", buf, 16, info["pitch"])
                struct.pack_into("<H", buf, 18, info["w"])
                struct.pack_into("<H", buf, 20, info["h"])
                buf[25] = info["bpp"]
                struct.pack_into("<I", buf, 40, info["fb"])
                uc.mem_write(base, bytes(buf))
                set_ax(0x004F)
            elif (ah == 0x4F) and (al == 0x02):
                bx = rd(UC_X86_REG_BX) & 0x3FFF
                state["set_mode"] = bx
                set_ax(0x004F)
            elif (ah == 0x4F) and (al == 0x03):
                wr(UC_X86_REG_BX, state["set_mode"] or 3)
                set_ax(0x004F)
            # 其余忽略
        elif intno == 0x16:
            ah = rd(UC_X86_REG_AX) >> 8
            if ah == 0x00:
                ch = state["keys"].pop(0) if state["keys"] else "r"
                set_ax((0x1E << 8) | ord(ch))
            elif ah == 0x01:
                wr(UC_X86_REG_AX, (0x1E << 8) | (ord(state["keys"][0]) if state["keys"] else 0))
        elif intno == 0x19:
            state["reboot"] = True
            state["done"] = True
        else:
            state["done"] = True

    uc.hook_add(UC_HOOK_INTR, lambda u, intno, ud: hook_intr(u, intno))
    # 起始寄存器（MBR 远跳到 0x8000）
    wr(UC_X86_REG_CS, 0x0000)
    wr(UC_X86_REG_IP, S2_BASE)
    wr(UC_X86_REG_SS, 0x0000)
    wr(UC_X86_REG_SP, 0x7C00)
    wr(UC_X86_REG_DS, 0x0000)
    wr(UC_X86_REG_ES, 0x0000)

    def on_code(u, addr, size, ud):
        if state["done"]:
            u.emu_stop()

    from unicorn import UC_HOOK_CODE
    uc.hook_add(UC_HOOK_CODE, on_code)
    try:
        uc.emu_start(S2_BASE, 0, count=30000000)
    except UcError as e:
        print("EMU STOP:", e)

    # 渲染输出（处理 CR/LF）
    rows, line = [], []
    for ch in out:
        if ch == 13:
            rows.append("".join(line))
            line = []
        elif ch == 10:
            pass
        elif 32 <= ch < 127:
            line.append(chr(ch))
        else:
            line.append("?")
    if line:
        rows.append("".join(line))
    print(f"emu: printed {len(out)} chars, {len(rows)} lines; "
          f"vbe_calls={[hex(x) for x in state['vbe_calls']]}; "
          f"set_mode={state['set_mode']!r}; reboot={state['reboot']}")
    for i, r in enumerate(rows[:40]):
        print(f"{i:2d}| {r}")
    if len(rows) > 40:
        print(f"... {len(rows) - 40} more lines")
    ok = True
    text = "\n".join(rows)
    checks = [
        ("4F00 成功", "4F00 AX=0x004F" in text),
        ("VbeVersion 打印", "VbeVersion=0x0300" in text),
        ("CPU 1G 位打印", "1G=" in text),
        ("模式清单打印", "M=0x0115" in text),
        ("1024x768 选中", "SEL mode=0x0118" in text),
        ("照片提示", "PHOTO THIS SCREEN NOW" in text),
        ("多分辨率 TRY1(1024) OK", "TRY 1 mode=0x0118 set=0x004F cur=0x0118  OK" in text),
        ("TRY2(800 不存在) 标 FAIL", "TRY 2 mode=0x0000 set=0x0000 cur=0x0000  FAIL" in text),
        ("TRY3(640) OK", "TRY 3 mode=0x0115 set=0x004F cur=0x0115  OK" in text),
        ("照片 step2 提示", "PHOTO THIS SCREEN (step 2 results)" in text),
        ("提示重启", "PRESS R TO REBOOT" in text),
    ]
    for name, cond in checks:
        print(f"[{'PASS' if cond else 'FAIL'}] {name}")
        ok = ok and cond
    print("RESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
