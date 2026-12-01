"""dsos-os/ds/verify_serial_qemu.py — COM1 串口调试输出 QEMU 验证

背景：内核新增 serial_init/serial_put/serial_write，log() 双路输出（屏幕 + COM1 0x3F8）。
本脚本用 QEMU `-serial file:_serial.log` 收集串口字节，验证：

  1) 16550 初始化后，启动日志（[boot] ... / entering main loop）出现在串口
  2) 串口换行是 CRLF（串口终端需要）
  3) 文本屏幕不受串口输出影响（横幅正常）
  4) `serial` 命令可关闭串口：关闭期间的 log 不再进串口
  5) 再次 `serial` 恢复后日志回到串口

用法：python verify_serial_qemu.py [--port 5051] [--keep]
只打印 ASCII。
"""
import argparse
import pathlib
import struct
import subprocess
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "compiler"))
from mini import compile_source
sys.path.insert(0, str(HERE))
import verify_gui_qemu as G   # 复用 Mon / px32 / send_str

KERNEL_OFF = 4608
KERNEL_MAX = 94000
IMG_SIZE = 11534336
IMG = HERE / "_serial_test.img"
SERIAL = HERE / "_serial.log"
LOG_COUNT, LOG_BASE = 0x4F00, 0x4000


def log_slots(mon):
    """读内存日志环（VBE 下 0xB8000 是 VGA 显存窗口，不能用文本方式读屏）。"""
    n = struct.unpack_from("<i", mon.save(LOG_COUNT, 4, "_s_logc.bin"), 0)[0]
    blob = mon.save(LOG_BASE, 60 * 64, "_s_log.bin")
    out = []
    for k in range(max(0, n - 60), n):
        slot = blob[(k & 63) * 64:(k & 63) * 64 + 64]
        s = "".join(chr(c) if 32 <= c < 127 else " " for c in slot)
        out.append(s.split("\x00")[0].strip())
    return n, out


def lfb_white(mon):
    """VBE 下文本控制台是镜像到 LFB 的（8x16 字体），数白色字形像素证明屏上有字。"""
    fbm = mon.lfb()
    return sum(1 for y in range(0, 120, 2) for x in range(0, 320, 2)
               if G.px32(fbm, x, y) == (255, 255, 255))



def build_image():
    src = (HERE / "kernel.ds").read_text(encoding="utf-8")
    kern = compile_source(src, target="bare")
    print(f"kernel.ds compile: {len(kern)} bytes (limit {KERNEL_MAX})")
    if len(kern) > KERNEL_MAX:
        raise SystemExit("FAIL: kernel exceeds limit")
    boot = (HERE / "bootchain_big4.bin").read_bytes()
    assert len(boot) == KERNEL_OFF
    img = bytearray(IMG_SIZE)
    img[0:KERNEL_OFF] = boot
    img[KERNEL_OFF:KERNEL_OFF + len(kern)] = kern
    IMG.write_bytes(bytes(img))
    return kern


def start(qemu, port):
    lf = open(HERE / "_serial_qemu_out.txt", "wb")
    proc = subprocess.Popen(
        [qemu, "-drive", "format=raw,file=_serial_test.img,if=ide", "-m", "256",
         "-display", "none", "-no-reboot",
         "-serial", "file:_serial.log",
         "-monitor", f"tcp:127.0.0.1:{port},server,nowait"],
        cwd=str(HERE), stdout=lf, stderr=subprocess.STDOUT)
    mon = None
    for _ in range(60):
        time.sleep(0.25)
        try:
            mon = G.Mon(port, HERE)
            break
        except OSError:
            continue
    if mon is None:
        proc.kill()
        raise RuntimeError("cannot connect QEMU monitor")
    return proc, mon, lf


def serial_text():
    try:
        return SERIAL.read_bytes().decode("latin-1", "replace")
    except OSError:
        return ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=5051)
    ap.add_argument("--keep", action="store_true")
    args = ap.parse_args()
    qemu = G.find_qemu()
    print(f"QEMU: {qemu}")
    build_image()
    try:
        SERIAL.unlink()
    except OSError:
        pass

    check = G.Checker()
    proc, mon, lf = start(qemu, args.port)
    try:
        time.sleep(7.5)
        print("\n===== A. 启动串口日志 =====")
        txt = serial_text()
        print(f"  serial.log: {len(txt)} bytes")
        print(f"  head: {txt[:160]!r}")
        check("A 串口收到启动日志（[boot] ...）", "[boot]" in txt)
        check("A 串口到达 entering main loop", "entering main loop" in txt)
        check("A 串口日志为 CRLF 换行", "\r\n" in txt)
        check("A 屏幕文本控制台同时正常（LFB 字形像素）", lfb_white(mon) > 50,
              f"white px={lfb_white(mon)}")

        print("\n===== B. serial 命令关闭串口 =====")
        G.send_str(mon, "serial")
        mon.cmd("sendkey ret", idle=0.15)
        time.sleep(1.2)
        n_off = len(serial_text())
        ln, slots = log_slots(mon)
        check("B 关闭命令已执行（内存日志）",
              any("[serial] COM1 off" in s for s in slots), f"n={ln}")
        # 关闭后执行 help：日志只上屏，不应进串口
        G.send_str(mon, "help")
        mon.cmd("sendkey ret", idle=0.15)
        time.sleep(1.5)
        txt_off = serial_text()
        check("B 关闭期间 log 不进串口",
              "[cmd] help" not in txt_off and len(txt_off) <= n_off + 8,
              f"len {n_off} -> {len(txt_off)}")
        ln, slots = log_slots(mon)
        check("B 关闭期间屏幕日志正常（help 已输出）",
              any("this text" in s for s in slots), f"n={ln}")

        print("\n===== C. 再次 serial 恢复 =====")
        G.send_str(mon, "serial")
        mon.cmd("sendkey ret", idle=0.15)
        time.sleep(1.5)
        txt_on = serial_text()
        check("C 恢复串口后出现 COM1 on 日志",
              "[serial] COM1 on" in txt_on, repr(txt_on[-80:]))
        G.send_str(mon, "help")
        mon.cmd("sendkey ret", idle=0.15)
        time.sleep(1.5)
        txt_on2 = serial_text()
        check("C 恢复后 log 重新进串口",
              txt_on2.count("[cmd] help") >= 1 and len(txt_on2) > len(txt_on),
              f"len {len(txt_on)} -> {len(txt_on2)}")
    finally:
        G.stop_qemu(proc, mon, lf)
        for name in ("_serial_test.img", "_serial.log", "_serial_qemu_out.txt"):
            if not args.keep:
                try:
                    (HERE / name).unlink()
                except OSError:
                    pass

    print(f"\n{check.n} checks")
    print("RESULT:", "PASS" if check.ok else "FAIL")
    return 0 if check.ok else 1


if __name__ == "__main__":
    sys.exit(main())
