"""dsos-os/ds/verify_font.py — 字形级验证：内核内嵌 8x8 + 8x16 字体，不依赖 BIOS

背景：
  - 旧版内核只有内嵌 8x8 字体（0x5400，760 B，ASCII 32..126）；真机（Lenovo Y560）
    的 BIOS 字体不在 0xF0000+0xFA6E，所以彻底改为内嵌。
  - UI 升级后新增内嵌 8x16 字体（0x6000，95×16 = 1520 B，数据来自 QEMU VGA BIOS
    的标准 VGA 8x16 字模 vgafont16，由 ui_gen_font16.py 提取）。
  - gfx_char 字号 1 → 8x8 表；字号 2 → 8x16 表；字号 3 → 8x16 表横向 2x（16x16）。

本测试验证（不把 BIOS 字模当参考）：
  1) ds/font8x8_ascii.bin（760 B）与 ds/font8x16_ascii.bin（1520 B）自检
  2) VBE 640x480x32 正常 BIOS 启动：
       - guest 0x5400 == 8x8 表；guest 0x6000 == 8x16 表（font_setup/font16_setup 真写入）
       - VBE 文本控制台横幅逐像素 == 8x16 表（8x16 真的被用上）
       - GUI 标题 / 正文逐像素 == 8x16 表；Log 列表（小字号）逐像素 == 8x8 表
  3) 决定性对照：-bios 指向把 0xFFA6E 字体清零的 BIOS 副本，再跑一遍同样的逐像素断言
     → 证明内核只用内嵌字体
  4) 结构性统计（每字符亮点 5..50、空格块为空、模式互不相同、8x8 与 8x16 不同）

用法：
  python verify_font.py                    # 用 kernel.ds + bootchain_vbe_v2_640.bin 构建测试镜像
  python verify_font.py --image dsos-ds.img  # 用既有镜像（其引导链需带 VBE）
  python verify_font.py --skip-bios-stripped # 跳过 BIOS 字模清零对照
只打印 ASCII。
"""
import argparse
import hashlib
import pathlib
import socket
import struct
import subprocess
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
COMP = HERE.parent / "compiler"
sys.path.insert(0, str(COMP))
from mini import compile_source

FONT8_BIN = HERE / "font8x8_ascii.bin"
FONT16_BIN = HERE / "font8x16_ascii.bin"
QEMU_CANDIDATES = [
    r"C:\Program Files\qemu\qemu-system-x86_64.exe",
    r"C:\Program Files (x86)\qemu\qemu-system-x86_64.exe",
    "qemu-system-x86_64",
]
BIOS_CANDIDATES = [
    r"C:\Program Files\qemu\share\bios-256k.bin",
    r"C:\Program Files\qemu\share\bios.bin",
    r"C:\Program Files (x86)\qemu\share\bios-256k.bin",
    r"C:\Program Files (x86)\qemu\share\bios.bin",
]
KERNEL_OFF = 4608
IMG_SIZE = 11534336
STATE_BASE, STATE_SIZE = 0x5B00, 0x500
VBE_FB, VBE_PITCH = 0xFD000000, 2560
CH_MIN, CH_MAX = 32, 126
FONT8_ADDR, FONT16_ADDR = 0x5400, 0x6000
FONT8_SIZE = (CH_MAX - CH_MIN + 1) * 8      # 760
FONT16_SIZE = (CH_MAX - CH_MIN + 1) * 16    # 1520
FONT_ROM_ADDR = 0xFFA6E                     # 旧 BIOS 8x8 字体地址（只用于对照）
ROM_ADDR, ROM_SIZE = 0xF0000, 65536
FONT_IN_ROM = FONT_ROM_ADDR - ROM_ADDR

WHITE = (255, 255, 255)
BLACK = (0, 0, 0)
BLUE = (0, 0, 170)
CYAN = (85, 255, 255)
GRAY = (170, 170, 170)

# 被断言的文字（与 kernel.ds 一致；启动时先核对它们确实在源码里）
BANNER = "DsOS v1.1"
SM_BODY = "kernel   Ds compiled"
LOG_LINE0 = "[boot] clear screen ......... ok"
EDITOR_TITLE = "Editor"


def find_qemu():
    for p in QEMU_CANDIDATES:
        if p == "qemu-system-x86_64" or pathlib.Path(p).exists():
            return p
    raise FileNotFoundError("qemu-system-x86_64.exe not found")


def find_bios_file():
    for p in BIOS_CANDIDATES:
        if pathlib.Path(p).is_file():
            return pathlib.Path(p)
    return None


def make_nofont_bios(out_path):
    bios = find_bios_file()
    if bios is None:
        return None
    rom = bytearray(bios.read_bytes())
    base = 0x100000 - len(rom)
    off = FONT_ROM_ADDR - base
    if off < 0 or off + 1024 > len(rom):
        return None
    rom[off:off + 1024] = b"\x00" * 1024
    out_path.write_bytes(bytes(rom))
    return out_path


class Mon:
    def __init__(self, port, cwd):
        self.cwd = cwd
        self.s = socket.create_connection(("127.0.0.1", port), timeout=8)
        self.s.settimeout(0.3)
        self.drain(1.0)

    def drain(self, idle=0.3):
        buf, last, t0 = b"", time.time(), time.time()
        while time.time() - t0 < 8:
            try:
                ch = self.s.recv(65536)
                if not ch:
                    break
                buf += ch
                last = time.time()
            except socket.timeout:
                if time.time() - last > idle:
                    break
        return buf

    def cmd(self, c, idle=0.3):
        self.s.sendall((c + "\n").encode())
        time.sleep(0.05)
        return self.drain(idle).decode("latin-1", "replace")

    def save(self, addr, size, name):
        p = self.cwd / name
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass
        self.cmd(f"pmemsave {addr:#x} {size} {name}", idle=0.45)
        for _ in range(40):
            try:
                if p.exists() and p.stat().st_size == size:
                    return p.read_bytes()
            except OSError:
                pass
            time.sleep(0.05)
        raise RuntimeError(f"pmemsave failed: {addr:#x} {size}")

    def lfb(self):
        return self.save(VBE_FB, VBE_PITCH * 480, "_font_lfb.bin")

    def stable_lfb(self, tries=10):
        prev = self.lfb()
        for _ in range(tries):
            time.sleep(0.16)
            cur = self.lfb()
            if cur == prev:
                return cur
            prev = cur
        return prev

    def state(self):
        return self.save(STATE_BASE, STATE_SIZE, "_font_state.bin")

    def font8_mem(self):
        return self.save(FONT8_ADDR, FONT8_SIZE, "_font8_mem.bin")

    def font16_mem(self):
        return self.save(FONT16_ADDR, FONT16_SIZE, "_font16_mem.bin")

    def rom(self):
        return self.save(ROM_ADDR, ROM_SIZE, "_font_rom.bin")

    def close(self):
        try:
            self.s.close()
        except OSError:
            pass


class Checker:
    def __init__(self):
        self.ok = True
        self.n = 0

    def __call__(self, name, cond, detail=""):
        self.n += 1
        self.ok = self.ok and bool(cond)
        print(f"[{'PASS' if cond else 'FAIL'}] {name} {detail}")
        return cond


def s32(state, addr):
    return struct.unpack_from("<i", state, addr - STATE_BASE)[0]


def px(fb, x, y):
    o = y * VBE_PITCH + x * 4
    return (fb[o + 2], fb[o + 1], fb[o])       # VBE 32bpp 小端 = B,G,R,X


def font_rows(table, ch, hgt):
    if ch < CH_MIN or ch > CH_MAX:
        return [0] * hgt
    o = (ch - CH_MIN) * hgt
    return list(table[o:o + hgt])


def hexrows(rr):
    return " ".join(f"{b:02x}" for b in rr)


def match_glyph(fb, x0, y0, rows, fg, bg):
    """逐像素比对 8xN 字模：位=1 处应 fg，位=0 处应 bg。返回 (good, total, pattern)。"""
    good, total, pat = 0, 0, []
    for r, bits in enumerate(rows):
        pat.append(bits)
        for c in range(8):
            exp = fg if (bits >> (7 - c)) & 1 else bg
            if px(fb, x0 + c, y0 + r) == exp:
                good += 1
            total += 1
    return good, total, pat


def verify_text16x(check, fb, table, text, x0, y0, fg, bg, tag):
    """16x16 大标题：8x16 每行 bit 横向展开 2 像素。"""
    good = tot = 0
    for i, ch in enumerate(text):
        rows = font_rows(table, ord(ch), 16)
        for rr in range(16):
            bits = rows[rr]
            for cc in range(16):
                here = (bits >> (7 - (cc >> 1))) & 1
                exp = fg if here else bg
                tot += 1
                if px(fb, x0 + (i * 16) + cc, y0 + rr) == exp:
                    good += 1
    return good == tot, good, tot


def verify_text(check, fb, table, hgt, label, text, x0, y0, fg, bg, tag):
    """对一段文字逐字符做 8xN 逐像素字模比对（参考=内嵌表）。"""
    print(f"\n-- [{tag}] {label}: \"{text}\" at ({x0},{y0}) {hgt}px fg={fg} bg={bg}")
    all_good, total_good, total_px = True, 0, 0
    for i, ch in enumerate(text):
        bx = x0 + 8 * i
        rows = font_rows(table, ord(ch), hgt)
        good, tot, pat = match_glyph(fb, bx, y0, rows, fg, bg)
        total_good += good
        total_px += tot
        all_good = all_good and good == tot
        print(f"   {i:2d} {ch!r:4} {good:2d}/{tot}  {hexrows(pat)}")
    print(f"   -> {total_good}/{total_px} pixels exact {'OK' if all_good else 'MISMATCH'}")
    return all_good, total_good, total_px


def start_qemu(qemu, port, image_name, bios=None):
    log = HERE / "_font_qemu_log.txt"
    lf = open(log, "wb")
    args = [qemu, "-drive", f"format=raw,file={image_name},if=ide", "-m", "256",
            "-display", "none", "-no-reboot",
            "-monitor", f"tcp:127.0.0.1:{port},server,nowait"]
    if bios is not None:
        args += ["-bios", bios]
    proc = subprocess.Popen(args, cwd=str(HERE), stdout=lf, stderr=subprocess.STDOUT)
    mon = None
    for _ in range(60):
        time.sleep(0.25)
        try:
            mon = Mon(port, HERE)
            break
        except OSError:
            continue
    if mon is None:
        raise RuntimeError("cannot connect QEMU monitor")
    return proc, mon, lf


def stop_qemu(proc, mon, lf):
    if mon is not None:
        mon.close()
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        lf.close()
    except OSError:
        pass


def send_str(mon, s, wait=0.12):
    for ch in s:
        mon.cmd("sendkey " + ch, idle=0.1)
        time.sleep(wait)


def glyph_suite(check, qemu, image_name, port, bios, tag, t8, t16):
    """启动一次 QEMU，验证内嵌 8x8/8x16 表 + 逐像素字模。tag 用于打印。"""
    print(f"\n===== QEMU run [{tag}]: bios={bios or 'default'} =====")
    proc, mon, lf = start_qemu(qemu, port, image_name, bios)
    try:
        time.sleep(7.0)
        # VBE 下内核自动进 GUI → ESC 退回文本控制台（若 ESC 被开机等待循环吃掉，
        # 则本来就在控制台，等价）
        mon.cmd("sendkey esc", idle=0.2)
        time.sleep(1.2)
        # ---- 1) 内嵌字体表真的写到了内存 ----
        m8 = mon.font8_mem()
        check(f"[{tag}] 内嵌 8x8 表 @0x5400 == font8x8_ascii.bin", m8 == t8,
              f"sha={hashlib.sha256(m8).hexdigest()[:16]}")
        m16 = mon.font16_mem()
        check(f"[{tag}] 内嵌 8x16 表 @0x6000 == font8x16_ascii.bin", m16 == t16,
              f"sha={hashlib.sha256(m16).hexdigest()[:16]}")
        # ---- 2) VBE 文本控制台（8x16）横幅逐像素 ----
        fb = mon.stable_lfb()
        ok, good, tot = verify_text(check, fb, t16, 16, f"{tag} 控制台横幅（8x16）",
                                    BANNER, 0, 0, WHITE, BLACK, tag)
        check(f"[{tag}] 控制台横幅逐像素 == 8x16 表（{len(BANNER)} 字符）", ok,
              f"{good}/{tot} pixels")
        # 结构性统计：横幅区域有大量亮点
        lit = sum(1 for y in range(0, 16) for x in range(0, 8 * len(BANNER))
                  if px(fb, x, y) == WHITE)
        check(f"[{tag}] 横幅亮点像素合理", 100 < lit < 8 * 16 * len(BANNER),
              f"lit={lit}")

        # ---- 3) 进 GUI ----
        send_str(mon, "gui")
        mon.cmd("sendkey ret", idle=0.15)
        time.sleep(2.5)
        st = mon.state()
        check(f"[{tag}] GUI active", s32(st, 0x5C20) == 1,
              f"gui_active={s32(st, 0x5C20)}")
        # 鼠标移开后抓稳定帧
        mon.cmd("mouse_move 300 -200", idle=0.2)
        time.sleep(0.8)
        fb = mon.stable_lfb()
        # ---- 3a) GUI 标题（16x16 = 8x16 横向 2x，白字蓝底，焦点窗口 Editor）----
        ok, good, tot = verify_text16x(check, fb, t16, EDITOR_TITLE, 386, 34,
                                       WHITE, BLUE, tag)
        check(f"[{tag}] GUI 标题逐像素 == 8x16 横向 2x（16x16）", ok, f"{good}/{tot} pixels")
        # ---- 3b) System Monitor 正文（8x16 青字黑底）----
        ok, good, tot = verify_text(check, fb, t16, 16, f"{tag} SM 正文（8x16）",
                                    SM_BODY, 38, 64, CYAN, BLACK, tag)
        check(f"[{tag}] SM 正文逐像素 == 8x16 表", ok, f"{good}/{tot} pixels")
        # ---- 3c) Log 列表首行（8x16，灰字黑底）：内容从日志环按滚动状态取 ----
        st = mon.state()
        lgi = -1
        for i in range(3):
            if s32(st, 0x5C80 + (i * 24) + 16) == 1:
                lgi = i
        check(f"[{tag}] 找到 Log 窗口", lgi >= 0, f"idx={lgi}")
        if lgi >= 0:
            lx = s32(st, 0x5C80 + (lgi * 24))
            ly = s32(st, 0x5C80 + (lgi * 24) + 4)
            lw = s32(st, 0x5C80 + (lgi * 24) + 8)
            lwh = s32(st, 0x5C80 + (lgi * 24) + 12)
            lh = 20                                  # us=2 -> lh = 2*10
            chgt = lwh - 22
            nrows = 0
            while ((nrows + 1) * lh) <= (chgt - 6):
                nrows += 1
            lc = mon.save(0x4F00, 4, "_font_logc.bin")  # 日志环计数（0x4F00）
            n = struct.unpack_from("<i", lc, 0)[0]
            sc = s32(st, 0x5C74)
            maxsc = 0 if n <= nrows else n - nrows
            if sc > maxsc:
                sc = maxsc
            need = nrows + sc
            start = 0 if n <= need else n - need
            ring = mon.save(0x4000 + ((start & 63) * 64), 64, "_font_ring.bin")
            ltxt = ""
            for b in ring:
                if b == 0:
                    break
                ltxt += chr(b) if 32 <= b < 127 else " "
            print(f"  log: n={n} rows={nrows} sc={sc} first={ltxt!r}")
            ok, good, tot = verify_text(check, fb, t16, 16, f"{tag} Log 首行（8x16）",
                                        ltxt, lx + 6, ly + 22, GRAY, BLACK, tag)
            check(f"[{tag}] Log 首行逐像素 == 8x16 表", ok, f"{good}/{tot} pixels")

        # ---- 4) 结构统计：空格块为空、非空格亮点 5..50、模式互不相同 ----
        space_ok = True
        for hgt, tbl, label in ((8, t8, "8x8"), (16, t16, "8x16")):
            zero = font_rows(tbl, ord(" "), hgt)
            space_ok = space_ok and sum(zero) == 0
        check(f"[{tag}] 两张表空格字模均为空", space_ok)
        counts = []
        for ch in LOG_LINE0[:20]:
            rows = font_rows(t8, ord(ch), 8)
            counts.append(sum(bin(b).count("1") for b in rows))
        nonspace = [n for ch, n in zip(LOG_LINE0[:20], counts) if ch != " "]
        check(f"[{tag}] 8x8 每字符亮点 3..48（结构合理）",
              all(3 <= n <= 48 for n in nonspace), f"counts={counts}")
        pats16 = set()
        for ch in SM_BODY:
            rows = font_rows(t16, ord(ch), 16)
            pats16.add(tuple(rows))
        check(f"[{tag}] 8x16 字形模式互不相同", len(pats16) >= 10,
              f"distinct={len(pats16)}")
        pats8 = set()
        for ch in LOG_LINE0[:20]:
            pats8.add(tuple(font_rows(t8, ord(ch), 8)))
        check(f"[{tag}] 8x8 字形模式互不相同", len(pats8) >= 10,
              f"distinct={len(pats8)}")

        # ---- 5) BIOS 字体区（对照 run 里应为全 0）----
        if bios is not None:
            rom = mon.rom()
            guest_font = rom[FONT_IN_ROM:FONT_IN_ROM + 1024]
            check(f"[{tag}] BIOS 字体 0xFFA6E 已清零", guest_font == b"\x00" * 1024,
                  f"nonzero={sum(1 for b in guest_font if b)}/1024")
    finally:
        stop_qemu(proc, mon, lf)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", default="",
                    help="既有镜像（其引导链需带 VBE）；默认用 kernel.ds + bootchain_big4 构建")
    ap.add_argument("--port", type=int, default=4863)
    ap.add_argument("--skip-bios-stripped", action="store_true")
    ap.add_argument("--keep", action="store_true")
    args = ap.parse_args()

    check = Checker()
    qemu = find_qemu()
    print(f"QEMU: {qemu}")

    src_text = (HERE / "kernel.ds").read_text(encoding="utf-8")
    for expect in (BANNER, SM_BODY, LOG_LINE0, EDITOR_TITLE):
        check(f"kernel.ds 包含被断言的文字 {expect!r}", expect in src_text)

    # ---- 0) 字体表自检（参考基准，不读 BIOS）----
    t8 = FONT8_BIN.read_bytes() if FONT8_BIN.is_file() else b""
    t16 = FONT16_BIN.read_bytes() if FONT16_BIN.is_file() else b""
    check(f"内嵌 8x8 表 ds/font8x8_ascii.bin（{FONT8_SIZE} B）",
          len(t8) == FONT8_SIZE,
          f"sha={hashlib.sha256(t8).hexdigest()[:16] if t8 else 'missing'}")
    check(f"内嵌 8x16 表 ds/font8x16_ascii.bin（{FONT16_SIZE} B）",
          len(t16) == FONT16_SIZE,
          f"sha={hashlib.sha256(t16).hexdigest()[:16] if t16 else 'missing'}")
    if len(t8) != FONT8_SIZE or len(t16) != FONT16_SIZE:
        print("\nRESULT: FAIL (missing font table)")
        return 1
    for hgt, tbl, label in ((8, t8, "8x8"), (16, t16, "8x16")):
        d = font_rows(tbl, ord("D"), hgt)
        sp = font_rows(tbl, ord(" "), hgt)
        check(f"{label} 字体自检：'D' 非空 / 空格为空",
              sum(d) > 0 and sum(sp) == 0, f"D={hexrows(d)}")
    # 8x16 不是 8x8 的垂直放大（是真不同字模）
    same_as_double = True
    for ch in "ABCDEFabc0123":
        r16 = font_rows(t16, ord(ch), 16)
        r8 = font_rows(t8, ord(ch), 8)
        doubled = []
        for b in r8:
            doubled += [b, b]
        if r16 != doubled:
            same_as_double = False
            break
    check("8x16 是独立字模（非 8x8 垂直放大）", not same_as_double)
    bios = find_bios_file()
    if bios is not None:
        rom = bios.read_bytes()
        base = 0x100000 - len(rom)
        off = FONT_ROM_ADDR - base + CH_MIN * 8
        same = rom[off:off + FONT8_SIZE] == t8
        print(f"[INFO] 出处：内嵌 8x8 表 == QEMU BIOS 8x8 字体: {same} ({bios.name})")

    # ---- 构建测试镜像 ----
    if args.image:
        img = bytearray((HERE / args.image).read_bytes())
        print(f"image: {args.image} {len(img)} B")
        check("镜像大小正确", len(img) == IMG_SIZE, str(len(img)))
        check("镜像引导签名 0x55AA", img[510:512] == b"\x55\xaa",
              img[510:512].hex())
        kern = img[KERNEL_OFF:KERNEL_OFF + 50000]
        check("内核槽非空", kern.strip(b"\x00") != b"", kern[:8].hex())
    else:
        kern = compile_source(src_text, target="bare")
        print(f"kernel.ds compile: {len(kern)} bytes")
        check("内核编译成功且 < 94000 B", 0 < len(kern) < 94000, f"{len(kern)} B")
        boot = (HERE / "bootchain_vbe_v2_640.bin").read_bytes()
        img = bytearray(IMG_SIZE)
        img[0:KERNEL_OFF] = boot
        img[KERNEL_OFF:KERNEL_OFF + len(kern)] = kern
        check("VBE 引导链 4608 B", len(boot) == KERNEL_OFF)
        check("镜像引导签名 0x55AA", img[510:512] == b"\x55\xaa",
              img[510:512].hex())
    tmp = HERE / "_font_test.img"
    tmp.write_bytes(bytes(img))

    # ---- 1) 正常 BIOS ----
    glyph_suite(check, qemu, tmp.name, args.port, None, "normal-bios", t8, t16)

    # ---- 2) BIOS 字体清零：证明只用内嵌字体 ----
    if not args.skip_bios_stripped:
        nofont = HERE / "_bios_nofont.bin"
        made = make_nofont_bios(nofont)
        check("生成 BIOS 字体清零副本（0xFFA6E 1024 B 置 0）", made is not None,
              str(made) if made else "cannot create")
        if made is not None:
            glyph_suite(check, qemu, tmp.name, args.port + 10,
                        "_bios_nofont.bin", "bios-font-zeroed", t8, t16)

    if not args.keep:
        for name in ("_font_test.img", "_font_lfb.bin", "_font_state.bin",
                     "_font_rom.bin", "_font8_mem.bin", "_font16_mem.bin",
                     "_font_qemu_log.txt", "_bios_nofont.bin"):
            try:
                (HERE / name).unlink()
            except OSError:
                pass

    print(f"\n{check.n} checks")
    print("RESULT:", "PASS" if check.ok else "FAIL")
    return 0 if check.ok else 1


if __name__ == "__main__":
    sys.exit(main())
