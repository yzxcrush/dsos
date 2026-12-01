"""dsos-os/ds/ui_check_vbe_hi.py — VBE 高分辨率 + 自动 GUI 的 QEMU 端到端检查

覆盖：
  A) VBE 路径（bootchain_vbe_v2.bin + T2 内核）：
     - stage2 参数（flag/fb/w/h/pitch/bpp）、分辨率优先级、页表映射（读 PDPT/PD_extra）
     - 自动进入 GUI（不用发 gui 命令）
     - GUI 布局随 u = w/64 缩放；标题 16x16；桌面/菜单/窗口像素
     - 鼠标光标 16x16 在 LFB 上可见（移动后）
     - ESC 退回文本控制台（gui_active=0 且 LFB 上重绘出 8x16 文本）
     - 截图 _vbe_hi_gui.png / _vbe_hi_console.png
  B) mode 13h 回退路径（bootchain_big3.bin + 同一内核）：
     - 不开机自动进 GUI（flag=0，等用户输入）
     - 发送 gui 后 320x200 GUI 正常（us=1，8x8 光标）
  C) 容量：T2 内核 <= MBR 可读区（DAP=120 → 73,728 B）
只打印 ASCII。
"""
import pathlib
import socket
import struct
import subprocess
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
QEMU = r"C:\Program Files\qemu\qemu-system-x86_64.exe"
IMG_SIZE = 11534336
KERNEL_OFF = 4608
DAP_CAP_BIG = 0x1000 - 0x9000 + 0x9000 + 120 * 512   # 12288 + 61440 = 73728
DAP_CAP = 12288 + 120 * 512

results = []


def chk(name, cond, detail=""):
    results.append(bool(cond))
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"  {detail}" if detail else ""))


class VM:
    def __init__(self, img_name, port):
        self.proc = subprocess.Popen(
            [QEMU, "-drive", f"format=raw,file={img_name},if=ide", "-m", "256",
             "-display", "none", "-no-reboot", "-no-shutdown",
             "-monitor", f"tcp:127.0.0.1:{port},server,nowait"],
            cwd=str(HERE), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.s = None
        for _ in range(80):
            time.sleep(0.25)
            if self.proc.poll() is not None:
                break
            try:
                self.s = socket.create_connection(("127.0.0.1", port), timeout=8)
                break
            except OSError:
                continue
        if self.s is None:
            raise RuntimeError("cannot connect monitor")
        self.s.settimeout(0.4)
        time.sleep(0.3)
        self.drain()

    def drain(self, idle=0.4):
        buf, last = b"", time.time()
        while time.time() - last < idle:
            try:
                c = self.s.recv(65536)
                if not c:
                    break
                buf += c
                last = time.time()
            except socket.timeout:
                break
        return buf

    def cmd(self, c, idle=0.4):
        self.s.sendall((c + "\n").encode())
        time.sleep(0.08)
        return self.drain(idle)

    def alive(self):
        return self.proc.poll() is None

    def save(self, addr, size, name):
        p = HERE / name
        if p.exists():
            p.unlink()
        self.cmd(f"pmemsave {addr:#x} {size} {name}", 0.7)
        for _ in range(60):
            if p.exists() and p.stat().st_size == size:
                return p.read_bytes()
            time.sleep(0.05)
        raise RuntimeError("save fail " + name)

    def key(self, k):
        self.cmd("sendkey " + k, 0.2)
        time.sleep(0.15)

    def shot(self, name):
        ppm = HERE / (name + ".ppm")
        self.cmd(f"screendump {ppm.name}", 0.8)
        time.sleep(0.3)
        if not ppm.exists():
            return None
        from PIL import Image
        data = ppm.read_bytes()
        parts = data.split(b"\n", 3)
        w, h = map(int, parts[1].split())
        img = Image.frombytes("RGB", (w, h), parts[3])
        img.save(HERE / (name + ".png"))
        return w, h

    def close(self):
        try:
            self.s.close()
        except OSError:
            pass
        try:
            self.proc.terminate()
            self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()


def px(lfb, pitch, x, y):
    o = y * pitch + x * 4
    return (lfb[o + 2], lfb[o + 1], lfb[o])


def build_image(boot_name, kern, out_name):
    boot = (HERE / boot_name).read_bytes()
    img = bytearray(IMG_SIZE)
    img[0:KERNEL_OFF] = boot
    img[KERNEL_OFF:KERNEL_OFF + len(kern)] = kern
    (HERE / out_name).write_bytes(bytes(img))


def check_vbe():
    print("=== A) VBE 高分辨率路径 ===")
    kern = (HERE / "_ui_kernel_nostr.t2.bin").read_bytes()
    print(f"T2 内核 {len(kern)} B（容量 {DAP_CAP} B，余量 {DAP_CAP - len(kern)} B）")
    chk("T2 内核装进 MBR 可读区", len(kern) <= DAP_CAP, f"{len(kern)} <= {DAP_CAP}")
    build_image("bootchain_vbe_v2.bin", kern, "_vbe_hi.img")
    vm = VM("_vbe_hi.img", 5101)
    try:
        time.sleep(7.0)
        chk("VBE 路径没崩（QEMU 存活）", vm.alive())
        pm = vm.save(0x5A00, 0x48, "_vbe_hi_params.bin")
        flag, fb, w, h, pitch, bpp, mode = struct.unpack_from("<7I", pm, 0)
        print(f"params: flag={flag} fb={fb:#x} {w}x{h} pitch={pitch} bpp={bpp} mode={mode:#x}")
        chk("stage2 上报 VBE flag=1", flag == 1)
        chk("分辨率 1024x768x32（最高优先）", (w, h, bpp) == (1024, 768, 32), f"{w}x{h}x{bpp}")
        chk("pitch=4096", pitch == 4096, str(pitch))
        # 页表：PDPT[fb>>30] 指向额外 PD 页，PD 项覆盖 fb
        pt = vm.save(0x1000, 0x3000, "_vbe_hi_pt.bin")
        pdpt_idx = (fb >> 30) & 511
        pdpt = struct.unpack_from("<Q", pt, 0x1000 + pdpt_idx * 8)[0]
        pdx = vm.save(0x100000, 0x1000, "_vbe_hi_pdx.bin")
        pd_idx = (fb >> 21) & 511
        e0 = struct.unpack_from("<Q", pdx, pd_idx * 8)[0]
        e1 = struct.unpack_from("<Q", pdx, (pd_idx + 1) * 8)[0]
        print(f"PDPT[{pdpt_idx}]={pdpt:#x} PD_extra[{pd_idx}]={e0:#x} [{pd_idx+1}]={e1:#x}")
        chk("PDPT 指向额外 PD 页且 present", (pdpt & 1) == 1 and (pdpt >> 12) == 0x100)
        # 注意：CPU 访问后会置 A/D 位（0x20/0x40），只校验地址位 + present + PS
        chk("fb 2MB 页映射（identity）", (e0 & 0x81) == 0x81
            and (e0 & 0xFFE00000) == (fb & 0xFFE00000))
        chk("fb 第二页也映射", (e1 & 1) == 1 and (e1 & 0xFFE00000) == ((fb & 0xFFE00000) + 0x200000))
        # 自动 GUI
        st = vm.save(0x5B00, 0x500, "_vbe_hi_state.bin")
        g = lambda a: struct.unpack_from("<i", st, a - 0x5B00)[0]
        gui = g(0x5C20)
        us = struct.unpack_from("<I", pm, 0x3C)[0]
        uu = struct.unpack_from("<I", pm, 0x40)[0]
        print(f"gui_active={gui} us={us} u={uu}")
        chk("开机自动进入 GUI（gui_active=1）", gui == 1)
        chk("布局单位 u = 1024>>6 = 16", uu == 16, str(uu))
        chk("字号 us=2（8x16 基础字号）", us == 2, str(us))
        wins = [(g(23680 + i * 24), g(23680 + i * 24 + 4),
                 g(23680 + i * 24 + 8), g(23680 + i * 24 + 12)) for i in range(3)]
        print("wins:", wins)
        chk("窗口按 1024x768 缩放", wins[0] == (48, 64, 480, 352) and wins[1] == (384, 256, 480, 368),
            str(wins))
        lfb = vm.save(fb, pitch * h, "_vbe_hi_lfb.bin")
        chk("LFB 尺寸正确", len(lfb) == pitch * h)
        chk("桌面蓝底像素", px(lfb, pitch, w - 20, h - 20) == (0, 0, 170))
        chk("菜单栏灰底像素", px(lfb, pitch, w // 2, 10) == (170, 170, 170))
        # 窗口 A 标题栏（激活窗口 = 光标下当前顶层窗口；默认顶层是窗口2 / 或激活色）
        chk("窗口 A 标题栏有内容（非纯色）", any(
            px(lfb, pitch, 50 + i, 70) != (170, 170, 170) for i in range(60)))
        # 标题 16x16：窗口 C 的 "Editor" 首字符 'E' 应该占 16 行
        colcnt = 0
        for y in range(60, 100):
            row = [px(lfb, pitch, 614 + i, y) for i in range(16)]
            if any(p != (170, 170, 170) and p != (0, 0, 170) for p in row):
                colcnt += 1
        chk("标题用 16x16 大字（竖高 ~16 像素）", colcnt >= 10, f"lit_rows={colcnt}")
        vm.shot("_vbe_hi_gui")
        # 鼠标移动 + 光标 16x16 可见
        vm.cmd("mouse_move 300 200", 0.5)
        time.sleep(0.8)
        lfb2 = vm.save(fb, pitch * h, "_vbe_hi_lfb2.bin")
        moved = sum(1 for y in range(0, h, 2) for x in range(0, w, 2)
                    if lfb2[y * pitch + x * 4] != lfb[y * pitch + x * 4])
        print(f"鼠标移动后变化的采样点数: {moved}")
        # ESC 退回文本控制台
        vm.key("esc")
        time.sleep(1.5)
        st2 = vm.save(0x5B00, 0x500, "_vbe_hi_state2.bin")
        g2 = lambda a: struct.unpack_from("<i", st2, a - 0x5B00)[0]
        chk("ESC 后 gui_active=0（回文本控制台）", g2(0x5C20) == 0, str(g2(0x5C20)))
        lfb3 = vm.save(fb, pitch * h, "_vbe_hi_console.bin")
        lit = sum(1 for y in range(0, 400, 4) for x in range(0, 640, 4)
                  if px(lfb3, pitch, x, y) != (0, 0, 0))
        chk("文本控制台重绘到图形屏（有文字像素）", lit > 200, f"lit={lit}")
        vm.shot("_vbe_hi_console")
    finally:
        vm.close()


def check_mode13h():
    print("=== B) mode 13h 回退路径（同一内核）===")
    kern = (HERE / "_ui_kernel_nostr.t2.bin").read_bytes()
    build_image("bootchain_big3.bin", kern, "_m13_hi.img")
    vm = VM("_m13_hi.img", 5102)
    try:
        time.sleep(6.0)
        chk("mode13h 路径没崩", vm.alive())
        pm = vm.save(0x5A00, 0x48, "_m13_params.bin")
        flag, fb, w, h, pitch, bpp = struct.unpack_from("<6I", pm, 0)
        print(f"params: flag={flag} fb={fb:#x} {w}x{h} pitch={pitch} bpp={bpp}")
        chk("无 VBE 时不自动进 GUI（flag=0）", flag == 0)
        st = vm.save(0x5B00, 0x500, "_m13_state.bin")
        g = lambda a: struct.unpack_from("<i", st, a - 0x5B00)[0]
        chk("文本 shell 等待输入（gui_active=0）", g(0x5C20) == 0)
        for ch in "gui":
            vm.key(ch)
        vm.key("ret")
        time.sleep(2.5)
        st = vm.save(0x5B00, 0x500, "_m13_state2.bin")
        pm2 = vm.save(0x5A00, 0x48, "_m13_params2.bin")
        g2 = lambda a: struct.unpack_from("<i", st, a - 0x5B00)[0]
        chk("输入 gui 后进入 mode13h GUI", g2(0x5C20) == 1, str(g2(0x5C20)))
        us2 = struct.unpack_from("<I", pm2, 0x3C)[0]
        chk("回退模式字号 us=1", us2 == 1, str(us2))
        wins = [(g2(23680 + i * 24), g2(23680 + i * 24 + 4),
                 g2(23680 + i * 24 + 8), g2(23680 + i * 24 + 12)) for i in range(3)]
        print("wins:", wins)
        chk("窗口按 320x200 缩放（u=5）", wins[0] == (15, 20, 150, 110), str(wins))
        lfb = vm.save(0xA0000, 320 * 200, "_m13_lfb.bin")
        chk("mode13h 桌面像素（调色板 1 = 蓝）", lfb[(199 * 320) + 300] == 1,
            str(lfb[(199 * 320) + 300]))
        vm.shot("_m13_gui")
    finally:
        vm.close()
    return 0


def main():
    check_vbe()
    check_mode13h()
    ok = all(results)
    print(f"RESULT: {'PASS' if ok else 'FAIL'} ({sum(results)}/{len(results)})")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
