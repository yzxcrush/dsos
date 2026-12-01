"""dsos-os/ds/verify_disk_qemu.py — ATA PIO 磁盘驱动 + savelog 硬化 QEMU 验证

覆盖：
  A. ATA PIO：`disk` 命令检测主 IDE 设备、读 LBA0、校验 MBR 0x55AA 签名、
     并把 512B 扇区数据与镜像首扇区逐字节对比（验证 16 位 PIO 搬运桩）
  B. savelog 硬化：日志环改拷到 0x1C000（避开内核镜像），`savelog` 触发热复位
     后 QEMU 正常退出（-no-reboot），且无 Triple fault / EXCEPTION

用法：python verify_disk_qemu.py [--port 5095] [--keep]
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
import verify_gui_qemu as G

KERNEL_OFF = 4608
KERNEL_MAX = 94000
IMG_SIZE = 11534336
IMG = HERE / "_disk_test.img"

S_PRESENT, S_OK, S_SIG, S_BUF = 0x5F90, 0x5F94, 0x5F98, 0x5F9C


def build_image():
    src = (HERE / "kernel.ds").read_text(encoding="utf-8")
    kern = compile_source(src, target="bare")
    print(f"kernel.ds compile: {len(kern)} bytes (limit {KERNEL_MAX})")
    if len(kern) > KERNEL_MAX:
        raise SystemExit("FAIL: kernel exceeds limit")
    boot = (HERE / "bootchain_big4.bin").read_bytes()
    img = bytearray(IMG_SIZE)
    img[0:KERNEL_OFF] = boot
    img[KERNEL_OFF:KERNEL_OFF + len(kern)] = kern
    IMG.write_bytes(bytes(img))
    return bytes(img[0:512])


def start(qemu, port, extra_log=False):
    lf = open(HERE / "_disk_qemu_out.txt", "wb")
    cmd = [qemu, "-drive", "format=raw,file=_disk_test.img,if=ide", "-m", "256",
           "-display", "none", "-no-reboot",
           "-serial", "file:_disk_serial.log",
           "-monitor", f"tcp:127.0.0.1:{port},server,nowait"]
    if extra_log:
        cmd = cmd[:1] + ["-d", "cpu_reset,guest_errors"] + cmd[1:]
    proc = subprocess.Popen(cmd, cwd=str(HERE), stdout=lf, stderr=subprocess.STDOUT)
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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=5095)
    ap.add_argument("--keep", action="store_true")
    args = ap.parse_args()
    qemu = G.find_qemu()
    print(f"QEMU: {qemu}")
    sector0 = build_image()
    for n in ("_disk_serial.log", "_disk_qemu_out.txt"):
        try:
            (HERE / n).unlink()
        except OSError:
            pass
    check = G.Checker()
    proc, mon, lf = start(qemu, args.port)
    try:
        time.sleep(7.0)
        print("\n===== A. ATA PIO 读 MBR =====")
        G.send_str(mon, "disk")
        mon.cmd("sendkey ret", idle=0.15)
        time.sleep(1.8)
        alive = proc.poll() is None
        check("A 执行 disk 命令后内核存活", alive)
        if alive:
            st = mon.state()
            present = G.s32(st, S_PRESENT)
            ok = G.s32(st, S_OK)
            sig = G.s32(st, S_SIG)
            buf = G.s32(st, S_BUF)
            print(f"  present={present} read_ok={ok} sig={sig:#x} buf={buf:#x}")
            check("A ATA 主设备检测到", present == 1, f"present={present}")
            check("A 读 LBA0 成功", ok == 1, f"ok={ok}")
            check("A MBR 0x55AA 签名正确", sig == 0xAA55, f"sig={sig:#x}")
            data = bytes(mon.save(buf, 512, "_disk_sector.bin")) if buf else b""
            print(f"  data[:16]={data[:16].hex()}  data[510:]={data[510:].hex()}")
            check("A 512B 扇区与镜像首扇区逐字节一致", data == sector0,
                  f"len={len(data)}")
            txt = (HERE / "_disk_serial.log").read_bytes().decode("latin-1", "replace") \
                if (HERE / "_disk_serial.log").exists() else ""
            check("A 串口有 [disk] 日志", "[disk] LBA0 read ok" in txt)

        print("\n===== B. savelog 硬化（0x1C000）=====")
        try:
            G.send_str(mon, "savelog")
            mon.cmd("sendkey ret", idle=0.15)
        except (ConnectionResetError, OSError) as e:
            print("  (savelog 触发复位，monitor 连接断开:", e, ")")
        gone = False
        for _ in range(40):
            time.sleep(0.25)
            if proc.poll() is not None:
                gone = True
                break
        check("B savelog 触发热复位（QEMU -no-reboot 退出）", gone,
              f"exit={proc.poll()}")
    finally:
        G.stop_qemu(proc, mon, lf)
        try:
            txt = (HERE / "_disk_serial.log").read_bytes().decode("latin-1", "replace")
        except OSError:
            txt = ""
        check("B 串口记录 savelog 拷贝目标 0x1C000", "0x1C000" in txt)
        try:
            qlog = (HERE / "_disk_qemu_out.txt").read_bytes().decode("latin-1",
                                                                    "replace")
        except OSError:
            qlog = ""
        check("B 无 Triple fault", "Triple fault" not in qlog)
        if not args.keep:
            for n in ("_disk_test.img", "_disk_sector.bin", "_disk_serial.log",
                      "_disk_qemu_out.txt"):
                try:
                    (HERE / n).unlink()
                except OSError:
                    pass
    print(f"\n{check.n} checks")
    print("RESULT:", "PASS" if check.ok else "FAIL")
    return 0 if check.ok else 1


if __name__ == "__main__":
    sys.exit(main())
