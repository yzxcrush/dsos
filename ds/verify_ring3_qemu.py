"""dsos-os/ds/verify_ring3_qemu.py — 用户态 ring3 + int 0x80 系统调用 QEMU 验证

内核新增：自建 GDT（ring3 代码段 0x23 / 数据段 0x2B / TSS 0x30）、TSS(RSP0 栈)、
页表 0..2MB 加 U/S 位（单页表弱隔离）、IDT[0x80] DPL=3 门、raw 机器码 syscall 入口、
`ring3` 命令：iretq 进 CPL3 → 用户代码 sys_write(串口) / sys_kmalloc / sys_exit → 回 ring0。

验证点：
  1) QEMU 存活（GDT/TSS/iretq/特权切换没有三击复位）
  2) 串口出现 ring3 程序输出（证明 CPL3 里 sys_write 生效）
  3) last_cs == 0x23（syscall 记录的帧 CS 来自 ring3，证明真的在 CPL3）
  4) syscall 计数 >= 3（write/kmalloc/exit 都进过内核）
  5) 串口出现 "[ring3] back in ring0 (sys_exit)"（sys_exit 正常返回内核）
  6) 之后内核仍响应命令（log 计数增长）

用法：python verify_ring3_qemu.py [--port 5097] [--keep]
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
import verify_gui_qemu as G

KERNEL_OFF = 4608
KERNEL_MAX = 94000
IMG_SIZE = 11534336
IMG = HERE / "_ring3_test.img"
SERIAL = HERE / "_ring3_serial.log"
S_LAST_CS, S_CNT = 0x53A8, 0x53AC


def build_image(extra_nostr=False):
    if extra_nostr:
        sys.path.insert(0, str(HERE))
        import _t2_size_probe as P
        src = (HERE / "kernel.ds").read_text(encoding="utf-8")
        nostr, pool, nstr = P.gen_nostr(src)
        kern, n, err = P.compile_t2(nostr.encode())
        print(f"T2 product kernel: {n} bytes err={err}")
        if not kern:
            raise SystemExit("T2 compile failed")
    else:
        src = (HERE / "kernel.ds").read_text(encoding="utf-8")
        kern = compile_source(src, target="bare")
        print(f"kernel.ds compile: {len(kern)} bytes (limit {KERNEL_MAX})")
    boot = (HERE / "bootchain_big4.bin").read_bytes()
    img = bytearray(IMG_SIZE)
    img[0:KERNEL_OFF] = boot
    img[KERNEL_OFF:KERNEL_OFF + len(kern)] = kern
    IMG.write_bytes(bytes(img))
    return kern


def start(qemu, port):
    lf = open(HERE / "_ring3_qemu_out.txt", "wb")
    proc = subprocess.Popen(
        [qemu, "-drive", "format=raw,file=_ring3_test.img,if=ide", "-m", "256",
         "-display", "none", "-no-reboot", "-serial", "file:_ring3_serial.log",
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


def log_slots(mon):
    n = struct.unpack_from("<i", mon.save(0x4F00, 4, "_r3_logc.bin"), 0)[0]
    blob = mon.save(0x4000, 60 * 64, "_r3_log.bin")
    out = []
    for k in range(max(0, n - 60), n):
        slot = blob[(k & 63) * 64:(k & 63) * 64 + 64]
        s = "".join(chr(c) if 32 <= c < 127 else " " for c in slot)
        out.append(s.split("\x00")[0].strip())
    return n, out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=5097)
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--t2", action="store_true", help="用 T2 产品编译路径测")
    args = ap.parse_args()
    qemu = G.find_qemu()
    print(f"QEMU: {qemu}")
    build_image(extra_nostr=args.t2)
    for n in ("_ring3_serial.log", "_ring3_qemu_out.txt"):
        try:
            (HERE / n).unlink()
        except OSError:
            pass
    check = G.Checker()
    proc, mon, lf = start(qemu, args.port)
    try:
        time.sleep(7.0)
        print("\n===== A. ring3 命令 =====")
        G.send_str(mon, "ring3")
        mon.cmd("sendkey ret", idle=0.15)
        time.sleep(2.0)
        alive = proc.poll() is None
        check("A 执行 ring3 后内核存活（无三击复位）", alive, f"exit={proc.poll()}")
        txt = serial_text()
        print(f"  serial ({len(txt)} B) tail: {txt[-160:]!r}")
        check("A 串口出现 ring3 用户态输出",
              "ring3: hello from CPL3 via int 0x80" in txt)
        check("A sys_exit 返回内核（串口日志）", "back in ring0 (sys_exit)" in txt)
        if alive:
            st = mon.state()
            last_cs = G.s32(st, S_LAST_CS)
            cnt = G.s32(st, S_CNT)
            print(f"  last_cs={last_cs:#x} syscall_cnt={cnt}")
            check("A syscall 帧 CS = 0x23（确实来自 CPL3）", last_cs == 0x23,
                  f"cs={last_cs:#x}")
            check("A syscall 计数 >= 3（write/kmalloc/exit）", cnt >= 3, f"cnt={cnt}")
            n, slots = log_slots(mon)
            print("  log tail:", slots[-4:])
            check("A 内核日志有 ring3 返回记录",
                  any("sys_exit -> back in ring0 ok" in s for s in slots))
            n0 = mon.logcount()
            G.send_str(mon, "mem")
            mon.cmd("sendkey ret", idle=0.15)
            time.sleep(1.5)
            n1 = mon.logcount()
            check("A ring3 之后内核仍响应命令", n1 > n0, f"log {n0} -> {n1}")
    finally:
        G.stop_qemu(proc, mon, lf)
        try:
            qlog = (HERE / "_ring3_qemu_out.txt").read_bytes().decode("latin-1",
                                                                     "replace")
        except OSError:
            qlog = ""
        check("A 无 Triple fault", "Triple fault" not in qlog)
        if not args.keep:
            for n in ("_ring3_test.img", "_ring3_serial.log", "_ring3_qemu_out.txt",
                      "_r3_logc.bin", "_r3_log.bin"):
                try:
                    (HERE / n).unlink()
                except OSError:
                    pass
    print(f"\n{check.n} checks")
    print("RESULT:", "PASS" if check.ok else "FAIL")
    return 0 if check.ok else 1


if __name__ == "__main__":
    sys.exit(main())
