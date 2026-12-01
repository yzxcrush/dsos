"""dsos-os/ds/ui_gen_font16.py — 从 QEMU VGA BIOS 提取 8x16 字体并生成 Ds 内嵌表

背景：内核原本只有内嵌 8x8 字体（0x5400，760 B，8x8 表）。本文件负责 8x16 字体：
  - 数据来源：`QEMU/share/vgabios-stdvga.bin` 里的标准 VGA 8x16 字模（vgafont16，
    256 字符 × 16 B）。用已知的 'B' 字形（8x16 经典位图）定位表基址，再按
    ASCII 32..126 取 95 字符 × 16 B = 1520 B。
  - 产物：
      ds/font8x16_ascii.bin    参考/比对用原始表（1520 B）
      Ds 代码片段（stdout）：fn font16_setup()，用 store32 把表写到 0x6000
        （与现存 8x8 字体 font_setup() 同样的做法：mcc10 不支持数据段，只能逐
         4 字节用 store32 立即数写）

用法：
  python ui_gen_font16.py                 # 打印 Ds 代码片段
  python ui_gen_font16.py --bin-only      # 只重写 font8x16_ascii.bin
只打印 ASCII。
"""
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
OUT_BIN = HERE / "font8x16_ascii.bin"
FONT16_ADDR = 0x6000
CH_MIN, CH_MAX = 32, 126

VGA_BIOS_CANDIDATES = [
    r"C:\Program Files\qemu\share\vgabios-stdvga.bin",
    r"C:\Program Files (x86)\qemu\share\vgabios-stdvga.bin",
    r"C:\Program Files\qemu\share\vgabios.bin",
]
# 经典 VGA 8x16 字体里 'B'（0x42）的字形，用于在 VGA BIOS 里定位整张表
PAT_B = bytes([0x00, 0x00, 0xFC, 0x66, 0x66, 0x66, 0x7C, 0x66,
               0x66, 0x66, 0x66, 0xFC, 0x00, 0x00, 0x00, 0x00])


def find_vgabios():
    for p in VGA_BIOS_CANDIDATES:
        if pathlib.Path(p).is_file():
            return pathlib.Path(p)
    return None


def extract():
    rom_path = find_vgabios()
    if rom_path is None:
        raise SystemExit("FAIL: 找不到 QEMU vgabios（用于提取 8x16 字体）")
    rom = rom_path.read_bytes()
    hit = rom.find(PAT_B)
    if hit < 0:
        raise SystemExit("FAIL: 在 VGA BIOS 里找不到 8x16 'B' 字形")
    base = hit - 0x42 * 16
    tbl = b"".join(rom[base + ch * 16: base + (ch + 1) * 16]
                   for ch in range(CH_MIN, CH_MAX + 1))
    assert len(tbl) == (CH_MAX - CH_MIN + 1) * 16
    assert tbl[0:16] == b"\x00" * 16, "space 字模应为空"
    return tbl, rom_path, base


def gen_ds(tbl):
    lines = []
    lines.append("// >>> FONT16_TABLE_BEGIN（由 ui_gen_font16.py 生成，勿手改）")
    lines.append("// ---------- 内嵌 8x16 字体表（ASCII 32..126，95 字符 × 16 行 = 1520 B）----------")
    lines.append("// 数据来源：QEMU vgabios-stdvga.bin 的标准 VGA 8x16 字模（vgafont16）。")
    lines.append("// 启动时 font16_setup() 把字模写到 0x6000；gfx_char 在字号 2/3 时读这张表。")
    lines.append("fn font16_setup() -> i32 {")
    for k in range(0, len(tbl), 4):
        v = int.from_bytes(tbl[k:k + 4], "little")
        ch = CH_MIN + k // 16
        if k % 16 == 0:
            rows = " ".join(f"{b:02x}" for b in tbl[k:k + 16])
            # 注释里不能出现双引号/反斜杠：_gen_strpool 用正则切字符串字面量
            disp = chr(ch) if (32 <= ch < 127 and ch not in (34, 92)) else "?"
            lines.append(f"    // ch {ch:3d} 0x{ch:02x} {disp} rows: {rows}")
        lines.append(f"    store32({FONT16_ADDR + k}, {v})")
    lines.append("    return 0")
    lines.append("}")
    lines.append("// <<< FONT16_TABLE_END")
    return "\n".join(lines) + "\n"


def main():
    tbl, rom, base = extract()
    print(f"// VGA 8x16 字体来源: {rom.name}  表基址=0x{base:x}  "
          f"{len(tbl)} B（ASCII {CH_MIN}..{CH_MAX}）", file=sys.stderr)
    OUT_BIN.write_bytes(tbl)
    print(f"// 已写 {OUT_BIN.name}", file=sys.stderr)
    if "--bin-only" not in sys.argv:
        sys.stdout.write(gen_ds(tbl))
    return 0


if __name__ == "__main__":
    sys.exit(main())
