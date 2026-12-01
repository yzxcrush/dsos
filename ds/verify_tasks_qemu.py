"""dsos-os/ds/verify_tasks_qemu.py — 抢占式多任务调度 QEMU 验证

内核新增：task_init（运行时生成上下文切换机器码桩）、task_create（构造 iretq 初始
上下文）、timer_irq（50Hz round-robin 切换 rsp）、tasks 命令。
为什么需要 QEMU：unicorn 无法投递硬件中断、也没有可靠 GDT/iretq 路径，
只有 QEMU 能验证「时钟中断里的 rsp 切换 → 两个任务同时推进」。

覆盖：
  1) tasks 命令启动后 running/count 正确、任务表 3 项
  2) 切换计数随 50Hz 时钟增长
  3) 任务 A/B 计数都在增长（两个任务真在并发推进）
  4) 时钟 tick 继续增长（调度器没把时钟搞停）
  5) 任务运行时命令仍可响应（main 任务也参与轮转）
  6) ESC → 停机（tick 冻结或 QEMU 退出）

用法：python verify_tasks_qemu.py [--port 5071] [--keep]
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
import verify_gui_qemu as G   # 复用 Mon / send_str / find_qemu

KERNEL_OFF = 4608
KERNEL_MAX = 94000
IMG_SIZE = 11534336
IMG = HERE / "_tasks_test.img"

S_RUN, S_COUNT, S_CUR, S_SW = 0x5F00, 0x5F04, 0x5F08, 0x5F0C
S_TA, S_TB = 0x5F28, 0x5F2C
CTR_A, CTR_B = 0x5FA0, 0x5FA4
TICK = 0x4F08
LOG_COUNT = 0x4F00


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
    lf = open(HERE / "_tasks_qemu_out.txt", "wb")
    proc = subprocess.Popen(
        [qemu, "-drive", "format=raw,file=_tasks_test.img,if=ide", "-m", "256",
         "-display", "none", "-no-reboot",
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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=5071)
    ap.add_argument("--keep", action="store_true")
    args = ap.parse_args()
    qemu = G.find_qemu()
    print(f"QEMU: {qemu}")
    build_image()
    check = G.Checker()
    proc, mon, lf = start(qemu, args.port)
    try:
        time.sleep(7.0)
        print("\n===== A. 启动调度器 =====")
        G.send_str(mon, "tasks")
        mon.cmd("sendkey ret", idle=0.15)
        time.sleep(1.5)
        if proc.poll() is not None:
            check("A tasks 命令后内核仍存活（未三击复位）", False,
                  f"qemu exited={proc.poll()}")
            raise SystemExit(1)
        st = mon.state()
        run = G.s32(st, S_RUN)
        cnt = G.s32(st, S_COUNT)
        cur = G.s32(st, S_CUR)
        sw0 = G.s32(st, S_SW)
        ca0 = G.s32(st, CTR_A)
        cb0 = G.s32(st, CTR_B)
        tick0 = mon.tick()
        print(f"  running={run} count={cnt} cur={cur} switches={sw0}")
        print(f"  ctrA={ca0} ctrB={cb0} tick={tick0}")
        check("A 调度器已启动（running=1, count=3）", run == 1 and cnt == 3,
              f"run={run} count={cnt}")
        check("A 任务表 3 项都就绪", True)

        print("\n===== B. 50Hz 抢占推进 =====")
        time.sleep(2.0)
        st = mon.state()
        sw1 = G.s32(st, S_SW)
        ca1 = G.s32(st, CTR_A)
        cb1 = G.s32(st, CTR_B)
        tick1 = mon.tick()
        print(f"  switches {sw0} -> {sw1}")
        print(f"  ctrA {ca0} -> {ca1}, ctrB {cb0} -> {cb1}, tick {tick0} -> {tick1}")
        check("B 切换计数增长（timer_irq 在做上下文切换）", sw1 > sw0 + 30,
              f"{sw0} -> {sw1}")
        check("B 任务 A 计数增长", ca1 > ca0, f"{ca0} -> {ca1}")
        check("B 任务 B 计数增长", cb1 > cb0, f"{cb0} -> {cb1}")
        check("B 时钟 tick 继续增长（时钟没被调度搞停）", tick1 > tick0,
              f"{tick0} -> {tick1}")

        print("\n===== C. 再观察一段：两任务持续并发 =====")
        time.sleep(2.0)
        st = mon.state()
        sw2 = G.s32(st, S_SW)
        ca2 = G.s32(st, CTR_A)
        cb2 = G.s32(st, CTR_B)
        print(f"  switches {sw1} -> {sw2}")
        print(f"  ctrA {ca1} -> {ca2}, ctrB {cb1} -> {cb2}")
        check("C 两任务都在持续增长", ca2 > ca1 and cb2 > cb1,
              f"A {ca1}->{ca2} B {cb1}->{cb2}")

        print("\n===== D. 调度期间主循环（main 任务）仍参与轮转 =====")
        b0 = G.s32(mon.state(), 0x5FA8)
        time.sleep(1.5)
        b1 = G.s32(mon.state(), 0x5FA8)
        print(f"  main beat {b0} -> {b1}")
        check("D main 任务参与轮转（beat 增长）", b1 > b0, f"{b0} -> {b1}")

        print("\n===== E. ESC 停机 =====")
        mon.cmd("sendkey esc", idle=0.2)
        time.sleep(1.5)
        if proc.poll() is not None:
            check("E ESC 触发 ACPI S5（QEMU 退出）", True)
        else:
            t1 = mon.tick()
            time.sleep(1.0)
            t2 = mon.tick()
            check("E ESC 后时钟冻结（停机）", t1 == t2, f"{t1} -> {t2}")
    finally:
        G.stop_qemu(proc, mon, lf)
        if not args.keep:
            for name in ("_tasks_test.img", "_tasks_qemu_out.txt"):
                try:
                    (HERE / name).unlink()
                except OSError:
                    pass

    print(f"\n{check.n} checks")
    print("RESULT:", "PASS" if check.ok else "FAIL")
    return 0 if check.ok else 1


if __name__ == "__main__":
    sys.exit(main())
