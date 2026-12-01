"""dsos-os/ds/check_mbr_capacity.py — MBR 内核槽容量余量检查

背景：MBR 引导链能读进内存的内核字节数是有硬上限的，超出就会出现
「内核最后一段没载入 → 三重故障 → 真机/QEMU 复位」这种极难查的故障
（2026-11-29 就踩过一次：47,913 B 的 T2 内核最后 809 B 没载入）。

容量公式（与 build_dsos.py 一致）：
    第一次读（CHS 32 扇区 → 内存 0x8000..0xBFFF）覆盖内核 0x9000..0xBFFF = 12,288 B
    第二次读（EDD LBA N 扇区 → 内存 0xC000..）            = N * 512 B
    内核可用容量 = 12,288 + N * 512
其中 N 存在**产品实际使用的 bootchain** 文件偏移 0x2F（MBR 里 `mov word [0x502], imm16`
的立即数低字节）——本脚本从 build_dsos.py 的 `BOOTCHAIN_BIG` 动态解析 bootchain 文件名，
不再硬编码（历史：UI 升级后产品切到 bootchain_big4.bin / 120 扇区，旧脚本硬编码 big3 会误报）。
当前 bootchain_big4.bin = 120 扇区 → 73,728 B。

本脚本检查：
  1) bootchain 的 N / 实际容量
  2) build_dsos.py 的声明上限 KERNEL_MAX_BIG（防止两边不同步）
  3) 实际内核产物大小（kernel_nostr.t2.bin > kernel.t2.bin > 镜像内核槽）
  4) 余量 < 2,000 B → WARN；< 0 → FAIL
  5) 镜像里的 MBR 与 bootchain 文件的 N 是否一致（防止改了 bootchain 忘了重建镜像）

用法：
  python ds/check_mbr_capacity.py            # 人类可读
  python ds/check_mbr_capacity.py --json     # 机器可读
  python ds/check_mbr_capacity.py --strict   # 余量 <2000 B 也算失败（CI 用）
退出码：0=OK/WARN，1=超容量/不一致/严格模式下余量不足。
"""
import argparse
import json
import pathlib
import re
import sys

HERE = pathlib.Path(__file__).resolve().parent          # dsos-os/ds
sys.path.insert(0, str(HERE))

BOOTCHAIN = HERE / "bootchain_big3.bin"     # 会被 _bootchain_from_build() 覆盖
IMAGE = HERE / "dsos-ds.img"
BUILD_SCRIPT = HERE / "build_dsos.py"


def _bootchain_from_build():
    """从 build_dsos.py 读 BOOTCHAIN_BIG 实际指向的引导链文件（避免与产品脱节）。"""
    try:
        text = BUILD_SCRIPT.read_text(encoding="utf-8")
    except OSError:
        return HERE / "bootchain_big3.bin"
    m = re.search(r'BOOTCHAIN_BIG\s*=\s*HERE\s*/\s*"([^"]+)"', text)
    if m:
        return HERE / m.group(1)
    return HERE / "bootchain_big3.bin"


BOOTCHAIN = _bootchain_from_build()

CHS_FIRST_KERNEL_BYTES = 12288               # 0x9000..0xBFFF
CAPACITY_WARN_BYTES = 2000
MBR_DAP_COUNT_OFF = 0x2F                     # bootchain 文件偏移：DAP count 立即数低字节

KERNEL_CANDIDATES = [
    ("kernel_nostr.t2.bin（T2 编译 kernel_nostr.ds）", HERE / "kernel_nostr.t2.bin"),
    ("kernel.t2.bin（旧 T2 产物）", HERE / "kernel.t2.bin"),
]


def parse_declared_max():
    """从 build_dsos.py 读出 KERNEL_MAX_BIG / KERNEL_MAX_SMALL 的声明值。"""
    out = {}
    try:
        text = BUILD_SCRIPT.read_text(encoding="utf-8")
    except OSError:
        return out
    for name in ("KERNEL_MAX_SMALL", "KERNEL_MAX_BIG"):
        m = re.search(rf"^{name}\s*=\s*(\d+)", text, re.M)
        if m:
            out[name] = int(m.group(1))
    return out


def second_read_sectors(data):
    """读 DAP count。bootchain 偏移 0x2F 起 2 字节小端（与 build_dsos.py 一致）。

    注意只读 2 字节：0x2F 是 `c7 06 02 05 58 00` 里的立即数低字节，
    后面 0x31 起是下一条指令，读 4 字节会得到 0x06C70058 这种垃圾值。
    """
    if len(data) <= MBR_DAP_COUNT_OFF + 1:
        return None
    secs = int.from_bytes(data[MBR_DAP_COUNT_OFF:MBR_DAP_COUNT_OFF + 2], "little")
    return secs if 0 < secs < 0xFFFF else None


def image_kernel_size():
    """镜像内核槽里实际用到的字节数（去掉尾部 0 填充）。"""
    try:
        data = IMAGE.read_bytes()
    except OSError:
        return None
    slot = data[4608:4608 + 60000]
    used = len(slot.rstrip(b"\x00"))
    return used or None


def main(argv=None):
    ap = argparse.ArgumentParser(description="MBR 内核槽容量余量检查")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--strict", action="store_true",
                    help="余量 < 2000 B 也返回非 0（CI 用）")
    args = ap.parse_args(argv)

    checks = []          # (ok, label, detail)
    warns = []
    info = {}

    # ---- 1) bootchain 容量 ----
    if not BOOTCHAIN.exists():
        checks.append((False, "bootchain 文件存在", f"缺少 {BOOTCHAIN.name}"))
        capacity = secs = None
    else:
        data = BOOTCHAIN.read_bytes()
        secs = second_read_sectors(data)
        if secs is None:
            checks.append((False, "读取 DAP count", f"{BOOTCHAIN.name}:0x2F 读不出扇区数"))
            capacity = None
        else:
            capacity = CHS_FIRST_KERNEL_BYTES + secs * 512
            info.update(second_read_sectors=secs, capacity=capacity)
            checks.append((True, "bootchain 容量公式",
                           f"{CHS_FIRST_KERNEL_BYTES} + {secs}*512 = {capacity} B "
                           f"（{capacity/1024:.1f} KiB）"))

    # ---- 2) 声明上限 ----
    declared = parse_declared_max()
    info["declared"] = declared
    dmax = declared.get("KERNEL_MAX_BIG")
    if capacity is None:
        pass
    elif dmax is None:
        checks.append((False, "build_dsos.py 声明上限", "没找到 KERNEL_MAX_BIG"))
    elif dmax > capacity:
        checks.append((False, "声明上限 ≤ 实际容量",
                       f"KERNEL_MAX_BIG={dmax} > 容量 {capacity}（构建会放行装不进的内核）"))
    else:
        margin_d = capacity - dmax
        checks.append((True, "声明上限 ≤ 实际容量",
                       f"KERNEL_MAX_BIG={dmax}，距物理容量还有 {margin_d} B"
                       f"（构建闸门留的安全余量）"))

    # ---- 3) 实际内核大小 ----
    kernel_name, kernel_size = None, None
    for label, p in KERNEL_CANDIDATES:
        if p.exists():
            kernel_name, kernel_size = label, p.stat().st_size
            break
    if kernel_size is None:
        used = image_kernel_size()
        if used:
            kernel_name, kernel_size = "镜像内核槽（去尾零）", used
    info["kernel_name"] = kernel_name
    info["kernel_size"] = kernel_size

    margin = None
    if capacity is None:
        checks.append((False, "内核大小 vs 容量", "容量未知"))
    elif kernel_size is None:
        checks.append((False, "内核大小 vs 容量", "找不到内核产物（先跑 build_dsos.py）"))
    else:
        margin = capacity - kernel_size
        info["margin"] = margin
        ok = margin >= 0
        checks.append((ok, "内核大小 vs 容量",
                       f"{kernel_size} B（{kernel_size/1024:.1f} KiB）→ 余量 {margin} B "
                       f"（{margin/1024:.1f} KiB）"))
        if margin < 0:
            checks.append((False, "内核装得进 MBR 可读区", "内核超过容量！必须扩 MBR 读盘"))
        elif margin < CAPACITY_WARN_BYTES:
            warns.append(f"内核余量只剩 {margin} B（< {CAPACITY_WARN_BYTES} B），"
                         f"再加功能就要扩 MBR（每 +1 扇区 = +512 B）")
        if dmax is not None and kernel_size > dmax:
            checks.append((False, "内核 ≤ build_dsos 声明上限",
                           f"{kernel_size} > KERNEL_MAX_BIG={dmax}（构建会 FAIL）"))
        else:
            checks.append((True, "内核 ≤ build_dsos 声明上限",
                           f"{kernel_size} ≤ {dmax}" if dmax else "（未声明）"))

    # ---- 4) 镜像 MBR 一致性 ----
    if IMAGE.exists() and BOOTCHAIN.exists():
        img_mbr = IMAGE.read_bytes()[0:512]
        boot_mbr = BOOTCHAIN.read_bytes()[0:512]
        img_secs = second_read_sectors(img_mbr)
        boot_secs = second_read_sectors(boot_mbr)
        if img_secs != boot_secs:
            warns.append(f"镜像 MBR 的 DAP count={img_secs} 与 bootchain 文件={boot_secs} "
                         f"不一致（改了 bootchain 但没重建镜像？）")
        else:
            checks.append((True, "镜像 MBR 与 bootchain 一致",
                           f"DAP count={img_secs}"))
    else:
        warns.append("没有 dsos-ds.img，跳过镜像 MBR 一致性检查")

    # ---- 输出 ----
    ok_all = all(ok for ok, _, _ in checks)
    if args.json:
        print(json.dumps({"ok": ok_all, "checks": [
            {"ok": ok, "label": label, "detail": detail}
            for ok, label, detail in checks], "warnings": warns, **info},
            ensure_ascii=False, indent=2))
    else:
        print("=== MBR 内核槽容量检查 ===")
        for ok, label, detail in checks:
            print(f"[{'PASS' if ok else 'FAIL'}] {label}: {detail}")
        for w in warns:
            print(f"[WARN] {w}")
        if margin is not None and capacity is not None:
            bar = "#" * max(0, min(40, int(40 * kernel_size / capacity)))
            print(f"\n占用 [{bar:<40}] {kernel_size}/{capacity} B")
        print()
        print("RESULT:", "PASS" if ok_all else "FAIL",
              "（有 WARN）" if (warns and ok_all) else "")

    if not ok_all:
        return 1
    if args.strict and warns:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
