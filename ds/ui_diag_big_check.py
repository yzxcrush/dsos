"""dsos-os/ds/_diag_big_test.py — 用 unicorn 验证诊断版 v2 的 mode13h 大字总结

假 BIOS：
  int 10h 4F00/4F01/4F02/4F03（同 ui_diag_emu）
  int 10h AX=1130 BH=03 → ES:BP 指向 0x7000（我们把自己内嵌的 8x8 字模放到 BP+256）
  int 10h AX=0013 → 记录 mode
  int 16h：按顺序返回 x → g → r
渲染 0xA0000 的 320x200x256 帧缓冲为 PNG（0=黑，15=白，其余灰）。
"""
import pathlib
import struct
import sys

from unicorn import Uc, UcError, UC_ARCH_X86, UC_MODE_16, UC_HOOK_INTR
from unicorn.x86_const import (
    UC_X86_REG_AX, UC_X86_REG_BX, UC_X86_REG_CX, UC_X86_REG_DX,
    UC_X86_REG_SI, UC_X86_REG_DI, UC_X86_REG_ES, UC_X86_REG_DS,
    UC_X86_REG_CS, UC_X86_REG_IP, UC_X86_REG_SP, UC_X86_REG_SS, UC_X86_REG_BP,
)

HERE = pathlib.Path(__file__).resolve().parent
S2 = HERE / "stage2_vbe_diag.bin"
FONT8 = HERE / "font8x8_ascii.bin"

MODE_LIST_OFF = 0x6400
MODES = [0x0115, 0x0118, 0x0111, 0xFFFF]
INFO = {
    0x0115: (0x009B, 2560, 640, 480, 32, 0xE0000000),
    0x0118: (0x009B, 4096, 1024, 768, 32, 0xE0001000),
    0x0111: (0x001B, 1280, 640, 480, 16, 0xE0002000),
}


def main():
    s2 = S2.read_bytes()
    if not FONT8.is_file():
        sys.exit("缺少 font8x8_ascii.bin")
    font = FONT8.read_bytes()
    uc = Uc(UC_ARCH_X86, UC_MODE_16)
    uc.mem_map(0, 0x110000)
    uc.mem_write(0x8000, s2)
    # 假 BIOS 8x8 字模：char0 起；char32 起放我们内嵌的 760 B 字模
    uc.mem_write(0x7000, b"\x00" * 256 + font)

    state = {"keys": ["x", "g", "r", "r"], "vga_mode": 3, "set_mode": 0,
             "set_ax": 0, "cur_mode": 0, "done": False, "big": False}

    def rd(reg):
        return uc.reg_read(reg) & 0xFFFF

    def wr(reg, v):
        uc.reg_write(reg, v & 0xFFFF)

    def hook(uc_, intno):
        if intno == 0x10:
            ax = rd(UC_X86_REG_AX)
            ah, al = ax >> 8, ax & 0xFF
            if ah in (0x11,) and al == 0x30:
                # 取 8x8 字模指针：返回 ES:BP = 0000:7000
                wr(UC_X86_REG_ES, 0)
                wr(UC_X86_REG_BP, 0x7000)
            elif ah == 0x00:
                state["vga_mode"] = al
            elif ah == 0x0E:
                pass
            elif ah == 0x0F:
                wr(UC_X86_REG_AX, (ax & 0xFF00) | (state["vga_mode"] & 0xFF))
            elif ah == 0x4F and al == 0x00:
                es, di = rd(UC_X86_REG_ES), rd(UC_X86_REG_DI)
                buf = bytearray(512)
                buf[0:4] = b"VBE2"
                struct.pack_into("<H", buf, 4, 0x0300)
                struct.pack_into("<H", buf, 14, MODE_LIST_OFF)
                struct.pack_into("<H", buf, 16, 0)
                struct.pack_into("<H", buf, 18, 64)
                uc.mem_write((es << 4) + di, bytes(buf))
                uc.mem_write(MODE_LIST_OFF, b"".join(struct.pack("<H", m) for m in MODES))
                wr(UC_X86_REG_AX, 0x004F)
            elif ah == 0x4F and al == 0x01:
                cx = rd(UC_X86_REG_CX)
                info = INFO.get(cx, (0, 0, 0, 0, 0, 0))
                es, di = rd(UC_X86_REG_ES), rd(UC_X86_REG_DI)
                buf = bytearray(256)
                struct.pack_into("<H", buf, 0, info[0])
                struct.pack_into("<H", buf, 16, info[1])
                struct.pack_into("<H", buf, 18, info[2])
                struct.pack_into("<H", buf, 20, info[3])
                buf[25] = info[4]
                struct.pack_into("<I", buf, 40, info[5])
                uc.mem_write((es << 4) + di, bytes(buf))
                wr(UC_X86_REG_AX, 0x004F)
            elif ah == 0x4F and al == 0x02:
                bx = rd(UC_X86_REG_BX)
                state["set_mode"] = bx & 0x3FFF
                state["set_ax"] = 0x004F
                wr(UC_X86_REG_AX, 0x004F)
            elif ah == 0x4F and al == 0x03:
                wr(UC_X86_REG_BX, state["set_mode"] | 0x4000)
                wr(UC_X86_REG_AX, 0x004F)
        elif intno == 0x16:
            keys = state["keys"]
            ch = keys.pop(0) if keys else "r"
            if ch == "g":
                state["big"] = True
            wr(UC_X86_REG_AX, (0x1E << 8) | ord(ch))
        elif intno == 0x19:
            state["done"] = True
            uc.emu_stop()

    uc.hook_add(UC_HOOK_INTR, lambda u, intno, ud: hook(u, intno))
    wr(UC_X86_REG_CS, 0)
    wr(UC_X86_REG_IP, 0x8000)
    wr(UC_X86_REG_SS, 0)
    wr(UC_X86_REG_SP, 0x7C00)
    wr(UC_X86_REG_DS, 0)
    wr(UC_X86_REG_ES, 0)
    try:
        uc.emu_start(0x8000, 0, count=4000000)
    except UcError as e:
        print("EMU ERR:", e)

    fb = bytes(uc.mem_read(0xA0000, 64000))
    nz = sum(1 for b in fb if b)
    print(f"mode13h: big={state['big']} vga_mode={state['vga_mode']} "
          f"nonzero_px={nz} done={state['done']}")
    from PIL import Image
    img = Image.new("RGB", (320, 200))
    px = img.load()
    for y in range(200):
        for x in range(320):
            v = fb[y * 320 + x]
            px[x, y] = (255, 255, 255) if v == 15 else ((80, 80, 80) if v else (0, 0, 0))
    img = img.resize((960, 600), Image.NEAREST)
    img.save(HERE / "_diag_big.png")
    print("saved _diag_big.png")
    return 0 if (state["big"] and nz > 3000) else 1


if __name__ == "__main__":
    sys.exit(main())
