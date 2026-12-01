"""dsos-os/ds/verify_qemu_boot.py — 用 QEMU 真机级验证整条引导链

QEMU 是完整虚拟机（TCG 能真正切换 CPU 模式），因此：
  - 实模式 → 保护模式 → 长模式
  - IDT 异常投递、iretq 返回
这些在 unicorn 里验证不了的东西，这里全部能验证。

本工具不依赖图形界面：
  1. 用 -display none 启动
  2. 读取 stage2 写的视频参数块 0x5A00（flag/fb/w/h/pitch/bpp）：
     - flag == 1（VBE 640x480x32）：文本控制台镜像渲染在 LFB（0xFD000000），
       用 screendump(PPM) 抓显示画面，按内嵌 8x16 字体（font8x16_ascii.bin）
       逐字符解码 80x30 文本 → 断言横幅；
     - flag == 0（无 VBE / mode 13h 回退）：沿用 `xp` 读 VGA 文本缓冲 0xB8000。
  3. 逐字节比对内核槽（MBR 第一读 CHS + EDD 二读）→ 读盘容量回归。

用法：
    python3 verify_qemu_boot.py                  # 测当前 dsos-ds.img
    python3 verify_qemu_boot.py --img xxx.img
    python3 verify_qemu_boot.py --keep            # 保留截图与日志
"""
import argparse, pathlib, re, socket, struct, subprocess, sys, time

HERE = pathlib.Path(__file__).resolve().parent
DEFAULT_IMG = HERE / "dsos-ds.img"
KERNEL_OFF = 4608                       # 内核在磁盘上的偏移（内存 0x9000）

# stage2 视频参数块（kernel.ds / stage2_vbe 约定）
P_FLAG, P_FB, P_W, P_H, P_PITCH, P_BPP = 0x5A00, 0x5A04, 0x5A08, 0x5A0C, 0x5A10, 0x5A14
VGA_TEXT = 0xB8000
FONT16_BIN = HERE / "font8x16_ascii.bin"
FONT16_GUEST = 0x6000                   # font16_setup() 把 8x16 字模写到 0x6000
CH_MIN, CH_MAX = 32, 126

QEMU_CANDIDATES = [
    r"C:\Program Files\qemu\qemu-system-x86_64.exe",
    r"C:\Program Files (x86)\qemu\qemu-system-x86_64.exe",
    "qemu-system-x86_64",
]


def find_qemu():
    for p in QEMU_CANDIDATES:
        if p == "qemu-system-x86_64" or pathlib.Path(p).exists():
            return p
    raise FileNotFoundError("找不到 qemu-system-x86_64.exe")


def monitor_cmd(mon, cmd, idle=2.0, timeout=25.0):
    """发送命令，然后一直读到「连接空闲 idle 秒」为止（monitor 会回显带控制字符）。"""
    mon.sendall(cmd.encode() + b"\n")
    buf = b""
    t0 = time.time()
    last = time.time()
    mon.settimeout(0.3)
    while time.time() - t0 < timeout:
        try:
            chunk = mon.recv(65536)
        except socket.timeout:
            if time.time() - last > idle:
                break
            continue
        if not chunk:
            break
        buf += chunk
        last = time.time()
    return buf.decode("utf-8", "replace")


DUMP_LINE = re.compile(r"^\s*([0-9a-fA-F]{6,}):\s+(.*)$")


def read_vga_screen(mon):
    """非 VBE（mode 13h 回退/文本模式）路径：直接读 VGA 文本缓冲 0xB8000。"""
    out = monitor_cmd(mon, f"xp /4000xb {VGA_TEXT:#x}")
    bytes_ = []
    for line in out.splitlines():
        m = DUMP_LINE.match(line)
        if not m:
            continue          # 跳过 monitor 回显行（里面有地址，会污染解析）
        for h in re.findall(r"0x([0-9a-fA-F]{2})\b", m.group(2)):
            bytes_.append(int(h, 16))
    if len(bytes_) < 4000:
        return None
    rows = []
    for r in range(25):
        chars = []
        for c in range(80):
            ch = bytes_[(r * 80 + c) * 2]
            chars.append(chr(ch) if 32 <= ch < 127 else " ")
        rows.append("".join(chars).rstrip())
    return rows


def load_font16():
    """内嵌 8x16 字模（95 字符 × 16 行，bit7 = 最左像素）。"""
    if not FONT16_BIN.is_file():
        return None
    tbl = FONT16_BIN.read_bytes()
    if len(tbl) != (CH_MAX - CH_MIN + 1) * 16:
        return None
    return tbl


def ppm_pixels(path):
    """解析 P6 PPM，返回 (w, h, pixel_bytes RGB)。"""
    data = path.read_bytes()
    parts = data.split(b"\n", 3)
    if parts[0].strip() != b"P6":
        return None, None, None
    w, h = map(int, parts[1].split())
    return w, h, parts[3]


def decode_cell(px, w, x0, y0, font):
    """解码一个 8x16 单元 → (字符, 是否可信)。"""
    colors = {}
    for y in range(16):
        for x in range(8):
            p = px[((y0 + y) * w + (x0 + x)) * 3:((y0 + y) * w + (x0 + x)) * 3 + 3]
            k = (p[0] << 16) | (p[1] << 8) | p[2]
            colors[k] = colors.get(k, 0) + 1
    if len(colors) == 1:                       # 纯背景 → 空格
        return " ", True
    if len(colors) > 6:                        # 不是纯文本单元（图形区）
        return " ", False
    bg = max(colors.items(), key=lambda kv: kv[1])[0]
    fg_candidates = [k for k in colors if k != bg]
    if not fg_candidates:
        return " ", True
    fg = max(fg_candidates, key=lambda k: colors[k])
    rows = []
    for y in range(16):
        b = 0
        for x in range(8):
            p = px[((y0 + y) * w + (x0 + x)) * 3:((y0 + y) * w + (x0 + x)) * 3 + 3]
            k = (p[0] << 16) | (p[1] << 8) | p[2]
            if k == fg:
                b |= 1 << (7 - x)
        rows.append(b)
    best, best_d = "?", 999
    for idx in range(CH_MAX - CH_MIN + 1):
        d = 0
        off = idx * 16
        for y in range(16):
            d += bin(rows[y] ^ font[off + y]).count("1")
            if d > best_d:
                break
        if d < best_d:
            best_d = d
            best = chr(CH_MIN + idx)
            if d == 0:
                break
    return (best, True) if best_d <= 8 else ("?", False)


def decode_vbe_screen(mon, w, h, font):
    """VBE 路径：screendump 抓画面 → 80x30 文本解码。"""
    ppm = HERE / "_qemu_vbe_shot.ppm"
    try:
        ppm.unlink()
    except OSError:
        pass
    monitor_cmd(mon, f"screendump {ppm.name}", idle=0.8, timeout=15.0)
    for _ in range(60):
        try:
            if ppm.exists() and ppm.stat().st_size > w * h * 3:
                break
        except OSError:
            pass
        time.sleep(0.05)
    if not ppm.exists():
        return None
    pw, ph, px = ppm_pixels(ppm)
    if px is None or pw != w or ph != h:
        return None
    rows = []
    for r in range(h // 16):
        chars = []
        for c in range(w // 8):
            ch, _ok = decode_cell(px, pw, c * 8, r * 16, font)
            chars.append(ch)
        rows.append("".join(chars).rstrip())
    return rows


def get_video_params(mon):
    """读 0x5A00 视频参数块 → (flag, fb, w, h, pitch, bpp) 或 None。"""
    p = HERE / "_qemu_video_params.bin"
    try:
        p.unlink()
    except OSError:
        pass
    monitor_cmd(mon, f"pmemsave {P_FLAG:#x} 32 {p.name}", idle=0.8, timeout=10.0)
    for _ in range(40):
        try:
            if p.exists() and p.stat().st_size == 32:
                return struct.unpack_from("<6I", p.read_bytes(), 0)
        except OSError:
            pass
        time.sleep(0.05)
    return None


def get_guest_mem(mon, addr, size, name):
    p = HERE / name
    try:
        p.unlink()
    except OSError:
        pass
    monitor_cmd(mon, f"pmemsave {addr:#x} {size} {name}", idle=1.0, timeout=15.0)
    for _ in range(60):
        try:
            if p.exists() and p.stat().st_size == size:
                return p.read_bytes()
        except OSError:
            pass
        time.sleep(0.05)
    return None


def mbr_second_read_sectors(img_bytes):
    """从镜像 MBR 里读 EDD 二读扇区数（文件偏移 0x2F，2 字节小端）。"""
    if len(img_bytes) <= 0x31:
        return 0
    return int.from_bytes(img_bytes[0x2F:0x31], "little")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--img", default=str(DEFAULT_IMG))
    ap.add_argument("--port", type=int, default=4477)
    ap.add_argument("--boot-wait", type=float, default=8.0,
                    help="等待引导完成的秒数（VBE 模式最长再轮询 8 秒找横幅）")
    ap.add_argument("--keep", action="store_true")
    args = ap.parse_args()

    qemu = find_qemu()
    img = pathlib.Path(args.img)
    img_bytes = img.read_bytes()
    print(f"QEMU : {qemu}")
    print(f"镜像 : {img}  ({len(img_bytes)} B)")

    font = load_font16()
    log = HERE / "_qemu_stdout.txt"
    cmd = [
        qemu,
        "-drive", f"format=raw,file={img.name},if=ide",
        "-m", "256",
        "-display", "none",
        "-no-reboot",
        "-monitor", f"tcp:127.0.0.1:{args.port},server,nowait",
    ]
    with open(log, "wb") as lf:
        proc = subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT,
                                cwd=str(img.parent))
    try:
        mon = None
        for _ in range(50):
            time.sleep(0.2)
            try:
                mon = socket.create_connection(("127.0.0.1", args.port), timeout=2)
                break
            except OSError:
                continue
        if mon is None:
            print("FAIL: 连不上 QEMU monitor")
            return 1
        mon.settimeout(8.0)

        time.sleep(args.boot_wait)

        params = get_video_params(mon)
        flag = fb = w = h = pitch = bpp = None
        if params is not None:
            flag, fb, w, h, pitch, bpp = params
        print(f"视频参数: flag={flag} fb={fb if fb is None else hex(fb)} "
              f"{w}x{h} pitch={pitch} bpp={bpp}")

        results = {}
        vbe_mode = (flag == 1 and w and h and bpp == 32)
        rows = None
        if vbe_mode:
            # ---- VBE 640x480x32：文本控制台在 LFB，用 screendump + 8x16 字模解码 ----
            results["VBE 参数块 flag=1"] = True
            results["VBE 分辨率 640x480x32"] = (w, h, bpp) == (640, 480, 32)
            results["VBE pitch 合理"] = pitch is not None and pitch >= w * 4
            results["VBE 帧缓冲物理地址 > 2MB（页表扩展生效）"] = (
                fb is not None and fb > 0x200000)
            if font is None:
                print("FAIL: 缺少 ds/font8x16_ascii.bin，无法解码 VBE 文本")
                return 1
            # 轮询等待横幅出现（VBE stage2 启动可能比旧链稍慢）
            for _ in range(16):
                rows = decode_vbe_screen(mon, w, h, font)
                if rows and any("DsOS" in r for r in rows):
                    break
                time.sleep(0.5)
            # 额外断言：guest 0x6000 的内嵌 8x16 字模 == 参考表
            guest_font = get_guest_mem(mon, FONT16_GUEST, len(font), "_qemu_font16.bin")
            results["guest 0x6000 内嵌 8x16 字模 == 参考表"] = guest_font == font
        else:
            # ---- 无 VBE：沿用 VGA 文本缓冲 0xB8000（mode 13h 回退/文本模式）----
            results["VBE 参数块 flag=0（mode 13h 回退）"] = (flag == 0)
            rows = read_vga_screen(mon)
            if rows is None:
                print("FAIL: 没能读出 VGA 缓冲区")
                return 1

        if rows is None:
            print("FAIL: VBE 文本解码失败（screendump/PPM 未就绪）")
            return 1

        print("\n===== 屏幕内容（标准输出为解码文本）=====")
        for i, r in enumerate(rows):
            if r.strip():
                print(f"{i:2d}| {r}")
        print("====================")
        scr = "\n".join(rows)

        results["出现 DsOS 横幅"] = "DsOS" in scr
        results["出现版本号"] = bool(re.search(r"v\d+\.\d+", scr))
        results["没有 EXCEPTION"] = "EXCEPTION" not in scr

        # ---- 内核槽完整载入（MBR 读盘容量回归测试）----
        # MBR 引导链：CHS 读 32 扇区 → 0x8000..0xBFFF；EDD 读 N 扇区（镜像偏移
        # 0x2F 处的 DAP count）→ 0xC000..；内核从 0x9000 起，
        # 可用 = 12,288 + N*512。逐字节比对 guest 内存 vs 磁盘内核槽。
        secs = mbr_second_read_sectors(img_bytes)
        kfull = 12288 + secs * 512
        if kfull <= 0 or KERNEL_OFF + kfull > len(img_bytes):
            print(f"FAIL: 镜像里读不到合理的内核容量（0x2F={secs}）")
            return 1
        guest_kern = get_guest_mem(mon, 0x9000, kfull, "_qemu_boot_kern.bin")
        disk_kern = img_bytes[KERNEL_OFF:KERNEL_OFF + kfull]
        kern_ok = guest_kern is not None and guest_kern == disk_kern
        results[f"内核槽 {kfull} B 完整载入 0x9000"] = kern_ok
        if guest_kern is None:
            print("  [INFO] pmemsave 取内核内存失败")
        elif guest_kern != disk_kern:
            nd = sum(1 for a, b in zip(guest_kern, disk_kern) if a != b)
            print(f"  [INFO] 内核内存 vs 磁盘槽：{nd}/{kfull} 字节不同（MBR 读盘容量不足？）")

        ok = all(results.values())
        print()
        for k, v in results.items():
            print(f"[{'PASS' if v else 'FAIL'}] {k}")
        print("\nRESULT:", "PASS" if ok else "FAIL")
        return 0 if ok else 1
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        if not args.keep:
            time.sleep(0.5)
            for name in ("_qemu_stdout.txt", "_qemu_boot_kern.bin",
                         "_qemu_video_params.bin", "_qemu_vbe_shot.ppm",
                         "_qemu_font16.bin"):
                try:
                    (HERE / name).unlink()
                except OSError:
                    pass


if __name__ == "__main__":
    sys.exit(main())
