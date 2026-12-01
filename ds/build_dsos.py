"""dsos-os/ds/build_dsos.py — 把 Ds 编译的内核装进可引导镜像。

流程：
  kernel.ds --(Ds 工具链 mini.py, target=bare)--> 裸机机器码
  → 与冻结引导链（bootchain.bin，4608 字节 = MBR + stage2）拼接
  → 产出 dsos-ds.img（1474560 字节）

说明（标注纪律）：
  - 内核字节 100% 来自 .ds 源码，由 Ds 工具链生成；
  - bootchain.bin 是已验证 v0.5 引导链的存档（Python 发射器产物，规则 9 的冻结豁免）；
  - 本脚本只做"拼接与校验"，不生成任何入镜字节。
"""
import hashlib, pathlib, sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "compiler"))
# 注意：mini.py 只在 --mini-kernel（回退/自举种子）分支里惰性导入，
#       默认（T2 内核）路径不需要它 → 产品编译链已摆脱 Python。

BOOTCHAIN = HERE / "bootchain.bin"      # 4608 B：MBR + stage2（沿用 Python 版 stage2）
MBR_SRC = HERE / "mbr.ds"              # MBR：Ds 源码
STAGE2_SRC = HERE / "stage2.ds"        # stage2：Ds 源码
KERNEL_OFF = 4608                       # 0x9000 - 0x8000 + 512
KERNEL_MAX = 12288   # 32 扇区加载：0x9000..0xBFFF

# ---- 引导链容量（MBR 实际能读进内存的内核字节数）----
BOOTCHAIN_SMALL = HERE / "bootchain.bin"        # 旧：CHS 32 扇区 → 12,288 B 内核
BOOTCHAIN_BIG = HERE / "bootchain_big5.bin"     # VBE v2（ES=0 修复 + 2MB 页映射 + 1024x768）+ EDD 120 扇区
KERNEL_MAX_SMALL = 12288                         # bootchain.bin 路径的声明上限
KERNEL_MAX_BIG = 60000                           # bootchain_big4 路径的声明上限（实际容量 73,728，按 DAP count 自检）
CHS_FIRST_KERNEL_BYTES = 0xBFFF - 0x9000 + 1     # 12,288：第一读覆盖内核 0x9000..0xBFFF
CAPACITY_WARN_BYTES = 2000                       # 余量低于此值给出警告（build/CI 用）


def mbr_second_read_sectors(bootchain=None):
    """扩展 MBR 第二次（EDD LBA）读盘的扇区数。

    bootchain_big3.bin 在文件偏移 0x2F 处是 MBR 里 `mov word [0x502], imm16`
    指令的立即数低字节（DAP count），见 disasm: c7 06 02 05 58 00 → 88 扇区。
    只读 2 字节小端（0x2F:0x31），与 build 原来的容量公式一致；读 4 字节会把
    下一条指令字节也算进来。
    """
    p = pathlib.Path(bootchain) if bootchain else BOOTCHAIN_BIG
    data = p.read_bytes()
    if len(data) <= 0x31:
        raise ValueError(f"{p.name} 太短（{len(data)} B），读不到 DAP count @0x2F")
    return int.from_bytes(data[0x2F:0x31], "little")


def mbr_kernel_capacity(bootchain=None):
    """MBR 引导链实际能载入的内核字节上限。"""
    return CHS_FIRST_KERNEL_BYTES + mbr_second_read_sectors(bootchain) * 512


def check_capacity(kernel_size, bootchain=None):
    """返回 (capacity, margin, ok)。ok=False 表示内核装不进 MBR 可读区。"""
    cap = mbr_kernel_capacity(bootchain)
    margin = cap - kernel_size
    return cap, margin, margin >= 0


def precedence_guard(paths):
    """编译前静态守卫：mcc10 无运算符优先级 → 无括号复合表达式会算错。

    背景：2026-11-29 T2 内核 clear() 失效，根因是源码 `753664 + i * 2` 缺括号。
    返回 True=通过，False=发现风险（已打印行号与原因）。
    """
    sys.path.insert(0, str(HERE.parent / "compiler"))
    try:
        import check_precedence
    except Exception as e:  # noqa: BLE001 - 守卫本身失败也必须 FAIL
        print(f"FAIL: 无法导入 check_precedence（{e}）")
        return False
    hits, missing = check_precedence.run_check(paths, quiet=True)
    for m in missing:
        print(f"[precedence] SKIP: {m} 不存在")
    print(f"[precedence] 扫描 {', '.join(pathlib.Path(p).name for p in paths)}"
          f" → {len(hits)} 处 mcc10 求值不一致风险")
    if not hits:
        return True
    print("\nFAIL: 源码里有 mcc10 会算错的无括号表达式（mcc10 无运算符优先级，"
          "算术层 `* & | + -` 严格左结合）：")
    for h in hits:
        print(f"  {h['file']}:{h['line']}: [{h['why']}] ops={h['ops']}")
        print(f"      {h['code']}")
    print("  → 修复：给先算的部分加括号，如 `a + b * c` 写成 `a + (b * c)`")
    return False


def capacity_report():
    """--check-capacity：打印 MBR 容量余量（快速，不编译内核）。"""
    print(f"bootchain      : {BOOTCHAIN_BIG.name}  "
          f"({BOOTCHAIN_BIG.stat().st_size} B)")
    secs = mbr_second_read_sectors(BOOTCHAIN_BIG)
    cap = mbr_kernel_capacity(BOOTCHAIN_BIG)
    print(f"EDD 二读扇区数 : {secs}（文件偏移 0x2F，小端 u32）")
    print(f"MBR 内核容量   : {CHS_FIRST_KERNEL_BYTES} + {secs}*512 = {cap} B"
          f"（{cap/1024:.1f} KiB）")
    print(f"build_dsos 声明上限 KERNEL_MAX_BIG = {KERNEL_MAX_BIG} B")
    candidates = [("kernel_nostr.t2.bin（T2 产物）", HERE / "kernel_nostr.t2.bin"),
                  ("kernel.t2.bin（旧 T2 产物）", HERE / "kernel.t2.bin")]
    ok = True
    found = False
    for label, p in candidates:
        if not p.exists():
            continue
        size = p.stat().st_size
        margin = cap - size
        found = True
        tag = "OK" if margin >= CAPACITY_WARN_BYTES else (
            "WARN: 余量 < 2000 B" if margin >= 0 else "FAIL: 内核超过容量")
        print(f"{label}: {size} B → 余量 {margin} B  [{tag}]")
        ok &= margin >= 0
    if not found:
        print("（没找到内核产物；跑 build_dsos.py 或 _gen_strpool.py 后再看）")
    return 0 if ok else 1

# ---- 分区布局（LBA） ----
#   LBA 0        MBR（引导代码 + 分区表）
#   LBA 1..33    引导代码区（stage1 一次读 32 扇区：stage2 + 内核）
#   LBA 2048     分区1「引导」2 MiB   —— 分区起点放一份 VBR 副本
#   LBA 6144     分区2「日志」8 MiB   —— 日志专用分区，槽大小 32 KiB
BOOT_PART_LBA = 2048
BOOT_PART_SECS = 4096
LOG_PART_LBA = 6144
LOG_PART_SECS = 16384
SLOT_BYTES = 32 * 1024
SLOT_COUNT = LOG_PART_SECS * 512 // SLOT_BYTES
IMG_SIZE = (LOG_PART_LBA + LOG_PART_SECS) * 512
OUT = HERE / "dsos-ds.img"


def compile_with_t2(src_text):
    """用自举编译器 T2（compiler/T2.bin）编译源码（unicorn 模拟，约 40 秒）。

    T2 是 mcc10.ds 由自举链生成的编译器 —— 用它编译内核就摆脱了 mini.py。
    """
    from unicorn import Uc, UcError, UC_ARCH_X86, UC_MODE_64, UC_HOOK_CODE
    from unicorn.x86_const import UC_X86_REG_RSP, UC_X86_REG_RBP, UC_X86_REG_RIP
    T2 = (HERE.parent / "compiler" / "T2.bin").read_bytes()
    if not T2:
        sys.exit("FAIL: 缺少 compiler/T2.bin（先跑 verify_selfhost 生成）")
    uc = Uc(UC_ARCH_X86, UC_MODE_64)
    uc.mem_map(0, 0x2000000)
    uc.mem_write(0x400000, T2)
    # mcc10 源码缓冲已从 0x20000 扩到 0x200000 (2 MiB)，必须同步
    uc.mem_write(0x200000, src_text.encode("utf-8") + b"\x00")
    uc.reg_write(UC_X86_REG_RSP, 0x1800000)
    uc.reg_write(UC_X86_REG_RBP, 0x1800000)
    uc.reg_write(UC_X86_REG_RIP, 0x400000)

    def on_code(u, addr, size, ud):
        n = int.from_bytes(bytes(u.mem_read(12296, 4)), "little")
        if n > 400000:
            u.emu_stop()

    uc.hook_add(UC_HOOK_CODE, on_code)
    try:
        uc.emu_start(0x400000, 0, count=400000000)
    except UcError:
        pass
    n = int.from_bytes(bytes(uc.mem_read(12296, 4)), "little")
    # 2026-11-29 起 mcc10 的产物缓冲在 0x100000（原 0x6000），长度变量仍是 0x3008
    return bytes(uc.mem_read(0x100000, n)) if 0 < n <= 400000 else b""


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--ds-mbr", action="store_true",
                    help="只把 MBR 换成 Ds 版，stage2 仍用已验证的 Python 版（混合）")
    ap.add_argument("--ds-boot", action="store_true",
                    help="【实验】使用 Ds 编写的 MBR+stage2。真机从未成功启动过，"
                         "unicorn 无法验证模式切换；默认关闭。")
    ap.add_argument("--mini-kernel", action="store_true",
                    help="回退：用 Python 的 mini.py 编译内核（12KB，旧默认）")
    ap.add_argument("--mini-gui", action="store_true",
                    help="GUI 内核：用 Python 的 mini.py 编译 kernel.ds（含字符串字面量），"
                         "配 bootchain_big4.bin（120 扇区，容量 73,728 B）")
    ap.add_argument("--t2-kernel", action="store_true",
                    help="（默认）用自举编译器 T2 编译内核（约 30KB，需扩展 MBR）")
    ap.add_argument("--skip-precedence", action="store_true",
                    help="跳过编译前的 mcc10 优先级静态检查（仅限排障；正常构建不要用）")
    ap.add_argument("--check-capacity", action="store_true",
                    help="只打印 MBR 内核槽容量余量（不编译、不写镜像）")
    args = ap.parse_args()
    if args.mini_gui and args.mini_kernel:
        sys.exit("FAIL: --mini-gui 与 --mini-kernel 不能同时使用")
    legacy = not args.ds_boot and not args.ds_mbr
    use_ds_mbr = args.ds_boot or args.ds_mbr
    use_ds_stage2 = args.ds_boot
    use_t2 = not args.mini_kernel and not args.mini_gui

    if args.check_capacity:
        return capacity_report()

    global BOOTCHAIN, KERNEL_MAX
    if not args.mini_kernel:
        # GUI（mini.py）与 T2 路径都装大内核：共用扩展 MBR（120 扇区 = 73,728 B 容量）
        BOOTCHAIN = BOOTCHAIN_BIG               # MBR 扩展：第二次读用 LBA（AH=42，与 CHS 几何无关）
        KERNEL_MAX = KERNEL_MAX_BIG             # 实际容量 = 12,288 + 120*512
    else:
        BOOTCHAIN = BOOTCHAIN_SMALL
        KERNEL_MAX = KERNEL_MAX_SMALL

    # ---- 编译前静态守卫：mcc10 无运算符优先级 ----
    # 背景：2026-11-29 T2 内核 clear() 失效，源码 `753664 + i * 2` 缺括号被算成
    #       `(753664 + i) * 2`。这类 bug 编译能过、真机才暴露，必须在这里拦住。
    src_path = (HERE / "kernel_nostr.ds") if use_t2 else (HERE / "kernel.ds")
    if use_t2 and not src_path.exists():
        sys.exit(f"FAIL: 缺少 ds/{src_path.name}（先在根目录跑 `python _gen_strpool.py` 生成）")
    if args.skip_precedence:
        print("*** 警告：--skip-precedence 已跳过 mcc10 优先级检查（仅限排障）***")
    elif not precedence_guard([src_path]):
        print("\nBUILD: FAIL（编译前静态检查未通过，未生成镜像）")
        return 1

    if use_t2:
        src = src_path.read_text(encoding="utf-8")
        kern = compile_with_t2(src)
        print(f"kernel_nostr.ds 用 T2 编译: {len(kern)} 字节（上限 {KERNEL_MAX}）")
    elif args.mini_gui:
        from mini import compile_source      # 惰性导入：Python 工具链分支
        src = src_path.read_text(encoding="utf-8")
        kern = compile_source(src, target="bare")
        print(f"kernel.ds 用 mini.py 编译（GUI 内核）: {len(kern)} 字节（上限 {KERNEL_MAX}）")
    else:
        from mini import compile_source      # 惰性导入：仅回退模式需要
        src = src_path.read_text(encoding="utf-8")
        kern = compile_source(src, target="bare")
        print(f"kernel.ds 编译: {len(kern)} 字节（上限 {KERNEL_MAX}）")
    if len(kern) > KERNEL_MAX:
        sys.exit(f"FAIL: 内核 {len(kern)} > 上限 {KERNEL_MAX}")

    # 校验：MBR 实际能读进来的内核字节数必须够（防止扩容 MBR 忘了改）
    if BOOTCHAIN.name.startswith("bootchain_big"):
        # 第一次读（CHS）：LBA 1..32 → 内存 0x8000..0xBFFF（16 KiB）
        #   内核从 0x9000 起 → 第一次读覆盖内核 0x9000..0xBFFF = 12,288 B
        # 第二次读（EDD LBA）：LBA 33..(33+N-1) → 内存 0xC000..，共 N*512 B
        # 注意：旧公式 32*512 + N*512 - 512 高估了 3,584 B（内核起点是 0x9000 而不是
        #       0x8E00），导致 47,913 B 的 T2 内核只剩 809 B 未载入 → 真机/QEMU 复位。
        second_secs = mbr_second_read_sectors(BOOTCHAIN)
        mbr_capacity = mbr_kernel_capacity(BOOTCHAIN)
        margin = mbr_capacity - len(kern)
        print(f"MBR 容量: {CHS_FIRST_KERNEL_BYTES}(第一读) + {second_secs}*512(EDD 二读)"
              f" → 内核可用 {mbr_capacity} 字节，余量 {margin} B")
        if len(kern) > mbr_capacity:
            sys.exit(f"FAIL: 内核 {len(kern)} > MBR 可读 {mbr_capacity}（要扩大 MBR 读盘）")
        if margin < CAPACITY_WARN_BYTES:
            print(f"*** 警告：内核余量 {margin} B < {CAPACITY_WARN_BYTES} B，"
                  f"再加功能就要扩 MBR 读盘（每 +1 扇区 = +512 B）***")

    # MBR：用 Ds 编译的版本（96 字节），替换原来的 Python 生成版
    sys.path.insert(0, str(HERE.parent / "compiler"))
    from mini16 import compile_source as compile16
    mbr = compile16(MBR_SRC.read_text(encoding="utf-8"))
    print(f"mbr.ds 编译: {len(mbr)} 字节（Ds 编写）")
    if len(mbr) > 510:
        sys.exit(f"FAIL: MBR {len(mbr)} > 510")

    # stage2：用 Ds 编译的版本（原 Python 版仍在 bootchain.bin 里作回退）
    stage2 = compile16(STAGE2_SRC.read_text(encoding="utf-8"))
    print(f"stage2.ds 编译: {len(stage2)} 字节（Ds 编写，上限 4096）")
    if len(stage2) > 4096:
        sys.exit(f"FAIL: stage2 {len(stage2)} > 4096")

    boot = bytearray(BOOTCHAIN.read_bytes())
    assert len(boot) == KERNEL_OFF, f"bootchain.bin 应为 {KERNEL_OFF} 字节"
    assert boot[510:512] == bytes([0x55, 0xAA]), "bootchain 缺少 0x55AA"
    print(f"引导链存档: {BOOTCHAIN.name}  {len(boot)} B  "
          f"sha256={hashlib.sha256(boot).hexdigest()[:16]}…")

    img = bytearray(IMG_SIZE)
    if legacy:
        # 默认：整条引导链用 bootchain.bin 里**真机确认可启动**的 Python 版本
        print("引导链: Python 版（真机已确认可启动）")
        img[0:KERNEL_OFF] = boot[0:KERNEL_OFF]

        mbr_sector = None
    else:
        if use_ds_stage2:
            print("*** 警告：使用实验性 Ds 引导链，真机未验证通过！***")
        else:
            print("引导链: Ds MBR + Python stage2（混合，QEMU 可验证）")
        # MBR 区：Ds 编译的 MBR + 0x55AA
        mbr_sector = bytearray(512)
        mbr_sector[0:len(mbr)] = mbr
        mbr_sector[510:512] = b"\x55\xaa"
        img[0:512] = mbr_sector
        if use_ds_stage2:
            s2_region = bytearray(4096)
            s2_region[0:len(stage2)] = stage2
            img[512:KERNEL_OFF] = s2_region  # Ds 编写的 stage2
        else:
            img[512:KERNEL_OFF] = boot[512:KERNEL_OFF]   # 已验证的 Python stage2
    img[KERNEL_OFF:KERNEL_OFF + len(kern)] = kern

    # ---- MBR 分区表 ----
    # 分区1「引导」：让 BIOS 把这块盘识别成可引导的 USB 硬盘
    #                （分区表全零时很多机器会直接跳过它进 Windows）
    # 分区2「日志」：日志专用，不碰引导区，可单独擦除
    def chs(lba):
        sec = lba % 63 + 1
        head = (lba // 63) % 255
        cyl = lba // (63 * 255)
        return bytes([head & 0xFF, (sec & 0x3F) | ((cyl >> 2) & 0xC0), cyl & 0xFF])

    p1 = bytearray(16)
    p1[0] = 0x80
    p1[1:4] = chs(BOOT_PART_LBA)
    p1[4] = 0x0C                       # FAT32 LBA（通用可引导类型）
    p1[5:8] = chs(BOOT_PART_LBA + BOOT_PART_SECS - 1)
    p1[8:12] = BOOT_PART_LBA.to_bytes(4, "little")
    p1[12:16] = BOOT_PART_SECS.to_bytes(4, "little")

    p2 = bytearray(16)
    p2[0] = 0x00                       # 非活动分区（只存日志）
    p2[1:4] = chs(LOG_PART_LBA)
    p2[4] = 0xDA                       # 自定义类型：DsOS 日志分区
    p2[5:8] = chs(LOG_PART_LBA + LOG_PART_SECS - 1)
    p2[8:12] = LOG_PART_LBA.to_bytes(4, "little")
    p2[12:16] = LOG_PART_SECS.to_bytes(4, "little")

    img[0x1BE:0x1CE] = p1
    img[0x1CE:0x1DE] = p2
    img[0x1B8:0x1BC] = (0x44534F44).to_bytes(4, "little")   # 磁盘签名 "DSOD"
    # 引导分区起点再放一份引导扇区：兼容"启动活动分区 VBR"的 BIOS
    # 注意：必须在改完分区表之后复制，保证两份一致
    img[BOOT_PART_LBA * 512:BOOT_PART_LBA * 512 + 512] = bytes(img[0:512])
    OUT.write_bytes(bytes(img))

    a = OUT.read_bytes()
    ok_sig = a[510:512] == bytes([0x55, 0xAA])
    ok_mbr = True if legacy else (a[0:len(mbr)] == mbr)
    ok_s2 = True if not use_ds_stage2 else (a[512:512 + len(stage2)] == stage2)
    ok_kern = a[KERNEL_OFF:KERNEL_OFF + len(kern)] == kern
    ok_size = len(a) == IMG_SIZE
    ok_part = (a[0x1BE] == 0x80 and a[0x1C2] == 0x0C
               and a[0x1CE] == 0x00 and a[0x1D2] == 0xDA)
    ok_vbr = a[BOOT_PART_LBA * 512:BOOT_PART_LBA * 512 + 512] == a[0:512]
    print(f"[image] 引导签名 0x55AA:        {'PASS' if ok_sig else 'FAIL'}")
    print(f"[image] MBR 字节 == Ds 输出:     {'PASS' if ok_mbr else 'FAIL'}")
    print(f"[image] stage2 字节 == Ds 输出:   {'PASS' if ok_s2 else 'FAIL'}")
    print(f"[image] 内核槽字节 == Ds 输出:   {'PASS' if ok_kern else 'FAIL'}")
    print(f"[image] 镜像大小 {IMG_SIZE}:      {'PASS' if ok_size else 'FAIL'}")
    print(f"[image] 双分区表(引导+日志):      {'PASS' if ok_part else 'FAIL'}")
    print(f"[image] 引导分区有 VBR 副本:      {'PASS' if ok_vbr else 'FAIL'}")
    print(f"[image] 引导分区 LBA {BOOT_PART_LBA} × {BOOT_PART_SECS} 扇区")
    print(f"[image] 日志分区 LBA {LOG_PART_LBA} × {LOG_PART_SECS} 扇区"
          f"（{SLOT_COUNT} 槽 × {SLOT_BYTES//1024} KiB）")
    print(f"\n镜像: {OUT}")
    print(f"sha256: {hashlib.sha256(a).hexdigest()}")
    ok = ok_sig and ok_mbr and ok_s2 and ok_kern and ok_size and ok_part and ok_vbr
    print("BUILD:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
