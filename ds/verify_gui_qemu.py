"""dsos-os/ds/verify_gui_qemu.py — 在 QEMU 里验证 DsOS VBE 高分辨率 GUI

覆盖（UI 升级后）：
  A. VBE 640x480x32 主路径（bootchain_vbe_v2_640.bin：修复版 stage2，640 优先测试链）
     - stage2 写入的视频参数块 0x5A00（flag/fb/w/h/pitch/bpp）
     - VBE 帧缓冲物理地址 > 2MB（QEMU 是 0xFD000000）→ 页表扩展真的生效
     - 文本模式控制台在 VBE 下镜像渲染到 LFB（8x16 字体）
     - 菜单栏 / 桌面 / 三个窗口 / 焦点标题栏 / 内容区 / 复选框 / 编辑框 / 滚动条
     - 鼠标 IRQ12：光标绘制/恢复、悬停高亮、移动与夹取
     - 控件交互：下拉菜单、关闭窗口、Z 序置顶、拖动标题栏、复选框、编辑框输入
     - 多字号：8x16（正文）与 8x8（日志列表）同屏
     - ESC → ACPI S5 / 停机（tick 冻结或 QEMU 退出）
  B. mode 13h 回退路径（bootchain_big3.bin，无 VBE）
     - 参数块 flag=0（内核据此回退）
     - 文本模式启动正常（0xB8000 有横幅）
     - 320x200x256 图形 GUI 正常（0xA0000 像素断言）+ 鼠标/控件可用
  C. 文本模式 shutdown（VBE 下不进 GUI 直接 shutdown，不得 #PF）

用法：python verify_gui_qemu.py [--port 4991] [--keep]
只打印 ASCII。
"""
import argparse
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

QEMU_CANDIDATES = [
    r"C:\Program Files\qemu\qemu-system-x86_64.exe",
    r"C:\Program Files (x86)\qemu\qemu-system-x86_64.exe",
    "qemu-system-x86_64",
]
KERNEL_OFF = 4608
KERNEL_MAX = 94000            # bootchain_big4: DAP=120 → 12,288+120*512 = 73,728；
IMG_SIZE = 11534336           # 这里留到 94,000 以便扩 DAP 时只改 stage2 脚本
STATE_BASE, STATE_SIZE = 0x5B00, 0x500

# 视频参数块（stage2 写，内核 video_init 读）
P_FLAG, P_FB, P_W, P_H, P_PITCH, P_BPP = 0x5A00, 0x5A04, 0x5A08, 0x5A0C, 0x5A10, 0x5A14
# 绘制/视频状态（kernel.ds）
G_BACK, G_BPPB = 0x5A24, 0x5A28
# GUI 状态
S_MX, S_MY = 0x5C10, 0x5C14
S_GUI, S_ITER, S_DIRTY, S_HOVER = 0x5C20, 0x5C38, 0x5C3C, 0x5C40
S_FOCUS, S_DRAG, S_MENU = 0x5C48, 0x5C4C, 0x5C58
S_INPUTLEN, S_MOUSEIRQ, S_CARET = 0x5C5C, 0x5C60, 0x5C6C
S_CHECK, S_SCROLL = 0x5C70, 0x5C74
WIN_BASE = 0x5C80           # 3 窗口 × 6 dword：x y w h kind visible
INPUT_BUF, LAST_BUF = 0x5E00, 0x5E40

VBE_FB, VBE_W, VBE_H, VBE_PITCH = 0xFD000000, 640, 480, 2560
VGA_FB, VGA_W, VGA_H, VGA_PITCH = 0xA0000, 320, 200, 320

# 16 色调色板（与 kernel.ds gfx_rgb 一致）
PAL = []
for _i in range(16):
    _base = 85 if (_i >> 3) else 0
    PAL.append((_base + ((_i >> 2) & 1) * 170,     # R
                _base + ((_i >> 1) & 1) * 170,     # G
                _base + (_i & 1) * 170))           # B


def find_qemu():
    for p in QEMU_CANDIDATES:
        if p == "qemu-system-x86_64" or pathlib.Path(p).exists():
            return p
    raise FileNotFoundError("qemu-system-x86_64.exe not found")


class Mon:
    """QEMU monitor over TCP。内存读取统一走 pmemsave 快照（避免 xp 逐字节读取的竞态）。"""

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

    def save(self, addr, size, name="_gui_snap.bin"):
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

    def stable_lfb(self, tries=10):
        """帧缓冲快照：取两次一致的结果，避免撞上 blit/光标重绘中间态。"""
        prev = self.lfb()
        for _ in range(tries):
            time.sleep(0.16)
            cur = self.lfb()
            if cur == prev:
                return cur
            prev = cur
        return prev

    def state(self):
        return self.save(STATE_BASE, STATE_SIZE, "_gui_state.bin")

    def lfb(self):
        return self.save(VBE_FB, VBE_PITCH * VBE_H, "_gui_lfb.bin")

    def vga(self):
        return self.save(VGA_FB, VGA_PITCH * VGA_H, "_gui_vga.bin")

    def text(self):
        return self.save(0xB8000, 4000, "_gui_text.bin")

    def tick(self):
        return struct.unpack_from("<i", self.save(0x4F08, 4, "_gui_tick.bin"), 0)[0]

    def logcount(self):
        return struct.unpack_from("<i", self.save(0x4F00, 4, "_gui_logc.bin"), 0)[0]

    def close(self):
        try:
            self.s.close()
        except OSError:
            pass


def s32(state, addr):
    return struct.unpack_from("<i", state, addr - STATE_BASE)[0]


def px32(fb, x, y):
    o = y * VBE_PITCH + x * 4
    b, g, r = fb[o], fb[o + 1], fb[o + 2]
    return (r, g, b)


def px8(fb, x, y):
    return fb[y * VGA_PITCH + x]


def rows(blob):
    out = []
    for r in range(25):
        raw = blob[r * 160:(r + 1) * 160]
        out.append("".join(chr(raw[i]) if 32 <= raw[i] < 127 else " "
                           for i in range(0, len(raw), 2)).rstrip())
    return out


class Checker:
    def __init__(self):
        self.ok = True
        self.n = 0

    def __call__(self, name, cond, detail=""):
        self.n += 1
        self.ok = self.ok and bool(cond)
        print(f"[{'PASS' if cond else 'FAIL'}] {name} {detail}")
        return cond


def build_image(bootchain_name):
    src = (HERE / "kernel.ds").read_text(encoding="utf-8")
    kern = compile_source(src, target="bare")
    print(f"kernel.ds compile: {len(kern)} bytes (limit {KERNEL_MAX})")
    if len(kern) > KERNEL_MAX:
        raise SystemExit(f"FAIL: kernel exceeds {KERNEL_MAX} bytes")
    boot = (HERE / bootchain_name).read_bytes()
    assert len(boot) == KERNEL_OFF, f"{bootchain_name} 应为 {KERNEL_OFF} 字节"
    img = bytearray(IMG_SIZE)
    img[0:KERNEL_OFF] = boot
    img[KERNEL_OFF:KERNEL_OFF + len(kern)] = kern
    out = HERE / "_gui_test.img"
    out.write_bytes(bytes(img))
    return kern


def start_qemu(qemu, port):
    log = HERE / "_gui_qemu_log.txt"
    lf = open(log, "wb")
    proc = subprocess.Popen(
        [qemu, "-drive", "format=raw,file=_gui_test.img,if=ide", "-m", "256",
         "-display", "none", "-no-reboot",
         "-monitor", f"tcp:127.0.0.1:{port},server,nowait"],
        cwd=str(HERE), stdout=lf, stderr=subprocess.STDOUT)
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


def stop_qemu(proc, mon, lf=None):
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
    if lf is not None:
        try:
            lf.close()
        except OSError:
            pass


def click(mon, wait=0.7):
    mon.cmd("mouse_button 1", idle=0.15)
    time.sleep(0.3)
    mon.cmd("mouse_button 0", idle=0.15)
    time.sleep(wait)


def send_str(mon, s, wait=0.12):
    for ch in s:
        mon.cmd("sendkey " + ch, idle=0.1)
        time.sleep(wait)


def move_to(mon, tx, ty, tries=10):
    """把鼠标移动到 (tx,ty)（QEMU monitor mouse_move 与屏幕坐标同向）。"""
    for _ in range(tries):
        st = mon.state()
        mx, my = s32(st, S_MX), s32(st, S_MY)
        dx, dy = tx - mx, ty - my
        if abs(dx) <= 2 and abs(dy) <= 2:
            return mx, my
        dx = max(-100, min(100, dx))
        dy = max(-100, min(100, dy))
        mon.cmd(f"mouse_move {dx} {dy}", idle=0.2)
        time.sleep(0.4)
    st = mon.state()
    return s32(st, S_MX), s32(st, S_MY)


def win_field(state, idx, field):
    return s32(state, WIN_BASE + idx * 24 + field * 4)


def win_by_kind(state, kind):
    for i in range(3):
        if win_field(state, i, 4) == kind:
            return i
    return -1


# ---------------------------------------------------------------- VBE 主路径
def vbe_suite(qemu, check, port):
    print("\n===== A. VBE 640x480x32 主路径（bootchain_vbe_v2_640.bin）=====")
    print(f"image kernel: {len(build_image('bootchain_vbe_v2_640.bin'))} B")
    proc, mon, lf = start_qemu(qemu, port)
    try:
        time.sleep(7.0)
        # 内核在 VBE 下会先显示日志再自动进 GUI；按 ESC 退回文本控制台
        # （若 ESC 被开机等待循环吃掉，则本来就在文本控制台，等价）
        mon.cmd("sendkey esc", idle=0.2)
        time.sleep(1.2)
        # ---- 1) stage2 视频参数块 ----
        pm = mon.save(P_FLAG, 32, "_gui_params.bin")
        flag, fbaddr, w, h, pitch, bpp = struct.unpack_from("<6I", pm, 0)
        print(f"  params: flag={flag} fb={fbaddr:#x} {w}x{h} pitch={pitch} bpp={bpp}")
        check("VBE: stage2 参数块 flag=1", flag == 1, f"flag={flag}")
        check("VBE: 640x480x32", (w, h, bpp) == (640, 480, 32), f"{w}x{h}x{bpp}")
        check("VBE: pitch 合理", pitch >= 640 * 4, f"pitch={pitch}")
        check("VBE: 帧缓冲物理地址 > 2MB（页表扩展生效）", fbaddr > 0x200000,
              f"fb={fbaddr:#x}")

        # ---- 2) VBE 下的文本控制台（8x16 镜像到 LFB）----
        fbm = mon.lfb()
        lit = sum(1 for y in range(0, 120, 2) for x in range(0, 320, 2)
                  if px32(fbm, x, y) == (255, 255, 255))
        check("VBE: 文本控制台镜像到 LFB（有白色字形像素）", lit > 50,
              f"white px={lit}")
        check("VBE: LFB 快照尺寸正确", len(fbm) == VBE_PITCH * VBE_H,
              f"{len(fbm)}")

        # ---- 3) 进入 GUI ----
        send_str(mon, "gui")
        mon.cmd("sendkey ret", idle=0.15)
        time.sleep(2.5)
        st = mon.state()
        check("GUI: gui_active = 1", s32(st, S_GUI) == 1,
              f"gui_active={s32(st, S_GUI)}")
        check("GUI: 初始焦点在顶层窗口（focus=2）", s32(st, S_FOCUS) == 2,
              f"focus={s32(st, S_FOCUS)}")
        check("GUI: 窗口表 3 个窗口", win_field(st, 0, 4) == 0
              and win_field(st, 1, 4) == 1 and win_field(st, 2, 4) == 2,
              f"kinds={[win_field(st, i, 4) for i in range(3)]}")

        move_to(mon, 620, 460)           # 光标移到角落，避免挡断言
        time.sleep(0.6)
        fbm = mon.lfb()
        check("GUI: 桌面蓝色背景", px32(fbm, 620, 400) == PAL[1],
              f"px={px32(fbm, 620, 400)}")
        check("GUI: 菜单栏灰色", px32(fbm, 300, 10) == PAL[7],
              f"px={px32(fbm, 300, 10)}")
        # 菜单文字（黑）在 File 区域有字形像素
        menu_dark = sum(1 for y in range(4, 18) for x in range(6, 44)
                        if px32(fbm, x, y) == PAL[0])
        check("GUI: 菜单栏文字已渲染", menu_dark > 10, f"dark px={menu_dark}")
        # 三个窗口：焦点窗口（Editor, kind 2）标题栏蓝、非焦点灰
        ed = win_by_kind(st, 2)
        ex, ey = win_field(st, ed, 0), win_field(st, ed, 1)
        sm = win_by_kind(st, 0)
        sx0, sy0 = win_field(st, sm, 0), win_field(st, sm, 1)
        check("GUI: 焦点标题栏蓝色", px32(fbm, ex + 260, ey + 8) == PAL[1],
              f"px={px32(fbm, ex + 260, ey + 8)}")
        check("GUI: 非焦点标题栏灰色", px32(fbm, sx0 + 260, sy0 + 8) == PAL[7],
              f"px={px32(fbm, sx0 + 260, sy0 + 8)}")
        check("GUI: 窗口外框存在", px32(fbm, sx0 + 1, sy0 + 60) in (PAL[7], PAL[8]),
              f"px={px32(fbm, sx0 + 1, sy0 + 60)}")
        check("GUI: 窗口内容区黑色", px32(fbm, sx0 + 200, sy0 + 100) == PAL[0],
              f"px={px32(fbm, sx0 + 200, sy0 + 100)}")
        # Info 正文（浅青色 11）有字形
        info_lit = sum(1 for y in range(sy0 + 24, sy0 + 40) for x in range(sx0 + 6, sx0 + 200)
                       if px32(fbm, x, y) == PAL[11])
        check("GUI: System Monitor 正文已渲染（8x16）", info_lit > 20,
              f"cyan px={info_lit}")
        # 日志列表（8x8 小字号，浅灰 7）
        lg = win_by_kind(st, 1)
        lx, ly = win_field(st, lg, 0), win_field(st, lg, 1)
        log_lit = sum(1 for y in range(ly + 22, ly + 32) for x in range(lx + 6, lx + 220)
                      if px32(fbm, x, y) == PAL[7])
        check("GUI: Log 列表已渲染（8x8 小字号）", log_lit > 20,
              f"gray px={log_lit}")
        # 滚动条
        check("GUI: 滚动条存在", px32(fbm, lx + win_field(st, lg, 2) - 8,
                                      ly + 60) in (PAL[7], PAL[11], PAL[15]),
              f"px={px32(fbm, lx + win_field(st, lg, 2) - 8, ly + 60)}")
        # 复选框（灰底 + 黑字标签）
        chk_dark = sum(1 for y in range(sy0 + 120, sy0 + 140) for x in range(sx0 + 20, sx0 + 80)
                       if px32(fbm, x, y) == PAL[15])
        check("GUI: 复选框标签已渲染", chk_dark > 10, f"white px={chk_dark}")
        # 编辑框（白底）
        check("GUI: 编辑框白底", px32(fbm, ex + 100, ey + 60) == PAL[15],
              f"px={px32(fbm, ex + 100, ey + 60)}")

        # ---- 4) 软件光标 + IRQ12 ----
        move_to(mon, 160, 120)
        time.sleep(0.7)
        irq0 = s32(mon.state(), S_MOUSEIRQ)
        fbm = mon.lfb()
        check("光标: 初始位置画出白色光标", px32(fbm, 167, 127) == PAL[15],
              f"px={px32(fbm, 167, 127)}")
        mon.cmd("mouse_move 40 30", idle=0.2)
        time.sleep(0.8)
        st = mon.state()
        irq1 = s32(st, S_MOUSEIRQ)
        check("鼠标: IRQ12 已投递", irq1 > irq0, f"{irq0} -> {irq1}")
        check("鼠标: 移动 +40,+30", (s32(st, S_MX), s32(st, S_MY)) == (200, 150),
              f"({s32(st, S_MX)},{s32(st, S_MY)})")
        fbm = mon.stable_lfb()
        check("光标: 旧位置已恢复", px32(fbm, 167, 127) != PAL[15],
              f"px={px32(fbm, 167, 127)}")
        fn = mon.stable_lfb()
        check("光标: 新位置已绘制", px32(fn, 207, 157) == PAL[15],
              f"px={px32(fn, 207, 157)}")
        mon.cmd("mouse_move -40 -30", idle=0.2)
        time.sleep(0.8)
        st = mon.state()
        check("鼠标: 负增量正确（无夹取跳变）",
              (s32(st, S_MX), s32(st, S_MY)) == (160, 120),
              f"({s32(st, S_MX)},{s32(st, S_MY)})")

        # ---- 5) 菜单：悬停 / 下拉 / 关闭窗口 ----
        move_to(mon, 20, 10)
        time.sleep(0.6)
        st = mon.state()
        check("菜单: 悬停 File（hover=1）", s32(st, S_HOVER) == 1,
              f"hover={s32(st, S_HOVER)}")
        fbm = mon.lfb()
        check("菜单: 悬停高亮（蓝底）", px32(fbm, 47, 15) == PAL[1],
              f"px={px32(fbm, 47, 15)}")
        click(mon)
        st = mon.state()
        check("菜单: 点击 File 打开下拉", s32(st, S_MENU) == 1,
              f"menu={s32(st, S_MENU)}")
        fbm = mon.lfb()
        check("菜单: 下拉面板可见（覆盖窗口）", px32(fbm, 60, 30) == PAL[7],
              f"px={px32(fbm, 60, 30)}")
        # File→Close：关闭焦点窗口（Editor）
        move_to(mon, 30, 50)
        time.sleep(0.3)
        click(mon)
        st = mon.state()
        ed = win_by_kind(st, 2)
        check("窗口: File→Close 关闭焦点窗口", win_field(st, ed, 5) == 0,
              f"vis={win_field(st, ed, 5)}")
        fbm = mon.lfb()
        check("窗口: 关闭后露出桌面", px32(fbm, 450, 40) == PAL[1],
              f"px={px32(fbm, 450, 40)}")

        # ---- 6) Z 序：View→Info 置顶 System Monitor ----
        move_to(mon, 120, 10)
        click(mon)
        time.sleep(0.3)
        move_to(mon, 130, 52)
        time.sleep(0.3)
        click(mon)
        st = mon.state()
        sm = win_by_kind(st, 0)
        sx0, sy0 = win_field(st, sm, 0), win_field(st, sm, 1)
        check("窗口: View→Info 把 System Monitor 置顶",
              s32(st, S_FOCUS) == 2 and win_field(st, 2, 4) == 0,
              f"focus={s32(st, S_FOCUS)} top_kind={win_field(st, 2, 4)}")
        fbm = mon.lfb()
        check("窗口: 置顶后标题栏蓝色", px32(fbm, sx0 + 260, sy0 + 8) == PAL[1],
              f"px={px32(fbm, sx0 + 260, sy0 + 8)}")

        # ---- 7) 复选框 ----
        move_to(mon, 45, 170)
        time.sleep(0.3)
        click(mon)
        st = mon.state()
        check("控件: 点击复选框置位", s32(st, S_CHECK) == 1,
              f"checkbox={s32(st, S_CHECK)}")
        fbm = mon.lfb()
        check("控件: 复选框显示勾选色（绿）", px32(fbm, 44, 172) == PAL[10],
              f"px={px32(fbm, 44, 172)}")

        # ---- 8) 拖动窗口标题栏 ----
        move_to(mon, 400, 170)          # Log 标题栏
        time.sleep(0.3)
        mon.cmd("mouse_button 1", idle=0.15)
        time.sleep(0.3)
        before = win_field(mon.state(), 2, 0)
        for _ in range(3):
            mon.cmd("mouse_move 20 10", idle=0.2)
            time.sleep(0.35)
        mon.cmd("mouse_button 0", idle=0.15)
        time.sleep(0.8)
        st = mon.state()
        after = win_field(st, 2, 0)
        check("窗口: 拖动标题栏移动窗口", after == before + 60,
              f"x {before} -> {after}")
        fbm = mon.lfb()
        check("窗口: 拖动后新标题栏位置变蓝",
              px32(fbm, after + 260, win_field(st, 2, 1) + 8) == PAL[1],
              f"px={px32(fbm, after + 260, win_field(st, 2, 1) + 8)}")

        # ---- 9) View→Editor 重新打开编辑器，编辑框输入 ----
        move_to(mon, 120, 10)
        click(mon)
        time.sleep(0.3)
        move_to(mon, 130, 72)
        time.sleep(0.3)
        click(mon)
        st = mon.state()
        ed = win_by_kind(st, 2)
        check("窗口: View→Editor 重新打开编辑器", win_field(st, ed, 5) == 1,
              f"vis={win_field(st, ed, 5)}")
        ex, ey = win_field(st, ed, 0), win_field(st, ed, 1)
        move_to(mon, ex + 60, ey + 58)   # 编辑框内
        time.sleep(0.3)
        click(mon)
        send_str(mon, "abc")
        time.sleep(0.6)
        st = mon.state()
        check("编辑框: 键盘输入 len=3", s32(st, S_INPUTLEN) == 3,
              f"len={s32(st, S_INPUTLEN)}")
        mon.cmd("sendkey backspace", idle=0.15)
        time.sleep(0.6)
        st = mon.state()
        check("编辑框: 退格 len=2", s32(st, S_INPUTLEN) == 2,
              f"len={s32(st, S_INPUTLEN)}")
        send_str(mon, "c")
        mon.cmd("sendkey ret", idle=0.15)
        time.sleep(0.9)
        st = mon.state()
        lb = st[LAST_BUF - STATE_BASE:LAST_BUF - STATE_BASE + 4]
        check("编辑框: Enter 提交", s32(st, S_INPUTLEN) == 0 and list(lb[:3]) == [97, 98, 99],
              f"len={s32(st, S_INPUTLEN)} last={list(lb)}")

        # ---- 10) 光标闪烁（编辑框应聚焦在最上层）----
        vals = []
        for _ in range(8):
            vals.append(s32(mon.state(), S_CARET))
            time.sleep(0.5)
        check("编辑框: 光标闪烁状态会切换", len(set(vals)) >= 2, f"{vals}")

        # ---- 11) ESC → 退回文本控制台；再输入 shutdown → ACPI S5 退出 ----
        mon.cmd("sendkey esc", idle=0.2)
        time.sleep(1.5)
        st = mon.state()
        check("退出: ESC 退回文本控制台（gui_active=0）", s32(st, S_GUI) == 0,
              f"gui_active={s32(st, S_GUI)}")
        n0 = mon.logcount()
        send_str(mon, "shutdown")
        mon.cmd("sendkey ret", idle=0.2)
        time.sleep(2.0)
        gone = proc.poll() is not None
        if gone:
            check("退出: shutdown 触发 ACPI S5（QEMU 退出）", True)
            check("退出: 无重启循环（-no-reboot 下直接退出）", True)
        else:
            n1 = mon.logcount()
            check("退出: shutdown 命令已识别（日志增加）", n1 > n0, f"{n0} -> {n1}")
            t1 = mon.tick()
            time.sleep(1.0)
            t2 = mon.tick()
            check("退出: 无 FADT 时停机（tick 冻结，无重启循环）", t1 == t2,
                  f"{t1} -> {t2}")
    finally:
        stop_qemu(proc, mon, lf)


# ---------------------------------------------------------------- 回退路径
def fallback_suite(qemu, check, port):
    print("\n===== B. mode 13h 回退路径（bootchain_big3.bin，无 VBE）=====")
    print(f"image kernel: {len(build_image('bootchain_big3.bin'))} B")
    proc, mon, lf = start_qemu(qemu, port)
    try:
        time.sleep(7.0)
        scr = rows(mon.text())
        check("回退: 文本模式启动横幅", "DsOS" in scr[0], repr(scr[0]))
        check("回退: 启动日志进屏幕", any("[boot] entering main loop" in r for r in scr))
        pm = mon.save(P_FLAG, 32, "_gui_params.bin")
        flag, fbaddr, w, h, pitch, bpp = struct.unpack_from("<6I", pm, 0)
        print(f"  params: flag={flag} fb={fbaddr:#x} {w}x{h} pitch={pitch} bpp={bpp}")
        check("回退: 无 VBE 时 flag=0", flag == 0, f"flag={flag}")
        check("回退: 回退参数 320x200x8", (w, h, bpp) == (320, 200, 8),
              f"{w}x{h}x{bpp}")

        send_str(mon, "gui")
        mon.cmd("sendkey ret", idle=0.15)
        time.sleep(2.5)
        st = mon.state()
        check("回退: gui_active = 1", s32(st, S_GUI) == 1)
        move_to(mon, 300, 30)
        time.sleep(0.6)
        fb = mon.vga()
        check("回退: 桌面蓝色背景（320x200 8bpp）", px8(fb, 5, 150) == 1,
              f"px={px8(fb, 5, 150)}")
        check("回退: 菜单栏灰色", px8(fb, 160, 10) == 7, f"px={px8(fb, 160, 10)}")
        check("回退: 窗口外框存在", px8(fb, 16, 80) == 7, f"px={px8(fb, 16, 80)}")
        # 悬停 File
        move_to(mon, 20, 10)
        time.sleep(0.6)
        st = mon.state()
        check("回退: 菜单悬停 hover=1", s32(st, S_HOVER) == 1,
              f"hover={s32(st, S_HOVER)}")
        fb = mon.vga()
        check("回退: 悬停高亮（蓝底）", px8(fb, 47, 15) == 1, f"px={px8(fb, 47, 15)}")
        click(mon)
        st = mon.state()
        check("回退: 点击 File 打开下拉", s32(st, S_MENU) == 1,
              f"menu={s32(st, S_MENU)}")
        fb = mon.vga()
        check("回退: 下拉面板可见", px8(fb, 60, 30) == 7, f"px={px8(fb, 60, 30)}")
        # 关掉下拉 + 点复选框
        move_to(mon, 290, 190)
        click(mon)
        move_to(mon, 30, 101)
        time.sleep(0.3)
        click(mon)
        st = mon.state()
        check("回退: 复选框可点", s32(st, S_CHECK) == 1,
              f"checkbox={s32(st, S_CHECK)}")
        # 鼠标移动
        mx0, my0 = s32(mon.state(), S_MX), s32(mon.state(), S_MY)
        mon.cmd("mouse_move 20 10", idle=0.2)
        time.sleep(0.7)
        st = mon.state()
        check("回退: 鼠标移动生效",
              (s32(st, S_MX), s32(st, S_MY)) == (mx0 + 20, my0 + 10),
              f"({mx0},{my0}) -> ({s32(st, S_MX)},{s32(st, S_MY)})")
        fb = mon.vga()
        lit = sum(1 for y in range(0, 20) for x in range(0, 320) if fb[y * 320 + x] != 0)
        check("回退: 8bpp 文字/控件像素已渲染", lit > 50, f"lit={lit}")
    finally:
        stop_qemu(proc, mon, lf)


# ---------------------------------------------------------------- 文本模式 shutdown
def text_shutdown_suite(qemu, check, port):
    """VBE 引导链 + 文本模式（不进 GUI）直接 shutdown：不得 #PF，最终停机/关机。"""
    print("\n===== C. 文本模式 shutdown（VBE 引导链，不进 GUI）=====")
    print(f"image kernel: {len(build_image('bootchain_vbe_v2_640.bin'))} B")
    proc, mon, lf = start_qemu(qemu, port)
    try:
        time.sleep(7.0)
        # VBE 下内核会自动进 GUI → 先 ESC 退回文本控制台
        mon.cmd("sendkey esc", idle=0.2)
        time.sleep(1.2)
        n0 = mon.logcount()
        send_str(mon, "shutdown")
        mon.cmd("sendkey ret", idle=0.15)
        time.sleep(2.0)
        if proc.poll() is not None:
            check("文本 shutdown: ACPI S5 生效（QEMU 退出）", True)
            check("文本 shutdown: 无重启（no-reboot）", True)
        else:
            n1 = mon.logcount()
            check("文本 shutdown: 记录了 S5 尝试", n1 > n0, f"log {n0} -> {n1}")
            t1 = mon.tick()
            time.sleep(0.8)
            t2 = mon.tick()
            check("文本 shutdown: 停机（tick 冻结）", t1 == t2, f"{t1} -> {t2}")
    finally:
        stop_qemu(proc, mon, lf)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=4991)
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--only", default="", help="只跑某套：vbe/fallback/shutdown")
    args = ap.parse_args()
    qemu = find_qemu()
    print(f"QEMU: {qemu}")
    check = Checker()
    only = args.only
    if only in ("", "vbe"):
        vbe_suite(qemu, check, args.port)
    if only in ("", "fallback"):
        fallback_suite(qemu, check, args.port + 20)
    if only in ("", "shutdown"):
        text_shutdown_suite(qemu, check, args.port + 40)

    if not args.keep:
        for name in ("_gui_test.img", "_gui_snap.bin", "_gui_state.bin",
                     "_gui_lfb.bin", "_gui_vga.bin", "_gui_text.bin",
                     "_gui_tick.bin", "_gui_logc.bin", "_gui_params.bin",
                     "_gui_qemu_log.txt"):
            try:
                (HERE / name).unlink()
            except OSError:
                pass

    print(f"\n{check.n} checks")
    print("RESULT:", "PASS" if check.ok else "FAIL")
    return 0 if check.ok else 1


if __name__ == "__main__":
    sys.exit(main())
