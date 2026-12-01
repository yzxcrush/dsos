# ds/ — DsOS 内核源码与构建/验收

> **内核 100% 由 Ds 源码编译而来。** 产品内核 51,967 字节（T2 自举编译器产物，真机验证），
> 一行 C、一行手写汇编都没有——全部由 `compiler/` 里的 Ds 编译器生成。

## 文件

| 文件 | 作用 |
|---|---|
| `kernel.ds` | 内核源码（约 122 KB）：boot 后初始化、控制台、日志环、堆、中断、GUI、多任务、ring3、ATA、串口 |
| `kernel_nostr.ds` | 字符串池预处理后的 T2 输入（由 `str_setup()` 把字符串搬到 0x7000 数据区） |
| `kernel_nostr.t2.bin` | **T2 自举编译器产物（51,967 B，产品内核）** |
| `build_dsos.py` | 编译内核 + 拼接冻结引导链 + 打 MBR 分区表 → `dsos-ds.img` |
| `check_mbr_capacity.py` | 打印 MBR 可载入容量 vs 内核大小余量（刷盘前必跑） |
| `flash_dsos.py` | 写 U 盘：守卫 → 清零 → 写入 → 回读比对 |
| `logtool.py` | 日志分区工具：info / list / read / clear / selftest |
| `mbr.ds` / `stage2.ds` / `thunk16.ds` | Ds 写的 MBR/stage2/16 位 thunk（真机未验证，stage2 目前用冻结 Python 版） |
| `bootchain.bin` / `bootchain16.bin` | 历史冻结引导链（16/32 扇区版） |
| `bootchain_big3.bin` | **真机验证可用的 mode 13h 引导链**（MBR + stage2，EDD 120 扇区，4608 B） |
| `bootchain_big5.bin` | **VBE 高分辨率引导链**（MBR 与 big3 完全一致；stage2 增量加 VBE 初始化，1024×768 优先） |
| `bootchain_vbe_diag.bin` | VBE 诊断链 v2（打印 VBE/CPUID/模式表；按键后多分辨率实测；按 G 出 mode 13h 大字总结） |
| `stage2_vbe_v2.bin` | big5 的 stage2 槽位内容（4096 B） |
| `font8x8_ascii.bin` / `font8x16_ascii.bin` | 内嵌字模（760 B / 1520 B；16×16 = 8×16 横向 2×） |
| `verify_*.py` | QEMU/unicorn 验收脚本（见下） |
| `ui_*.py` | 图形栈工具：VBE 引导链生成、诊断链生成、1024 生产链验收、字体提取、T2 预检 |
| `SAVELOG_HARDENING.md` | 日志热复位落盘方案笔记 |

## 内核功能（v1.2）

```text
引导：MBR(CHS 32 扇区 + EDD 120 扇区) → stage2 → 保护模式 → PAE → x86-64 长模式 → 0x9000
视频：VBE 1024×768×32（回退 800×600 / 640×480）双缓冲 GUI
      mode 13h 320×200×256 回退（真机已验证）
控制台：80×25 文本 + 图形屏 8×16 镜像 + 文本影子（VBE 下可重绘）
字体：内嵌 8×8 / 8×16 / 16×16，逐像素可控，不依赖 BIOS 字模
GUI：桌面/菜单栏+下拉/三窗口(Z 序/拖动/关闭)/复选框/滚动列表/可编辑文本框+闪烁光标
      PS/2 鼠标 IRQ12 + 16×16 软件光标；开机自动进 GUI（约 3 秒），ESC 回文本控制台
日志：屏幕日志区（4–19 行，上滚）+ 内存环 0x4000（60 槽 × 64 B），log 命令回放
心跳：第 21 行 [beat NNNN] + 旋转字符
命令行（第 22 行）：help / log / shutdown / off / exc / irq / mem / kbd / gui / serial
                    / memtest / tasks / disk / ring3 / savelog，ESC = 停机
ACPI S5 真关机（RSDP → RSDT → FADT → PM1a_CNT）
内存：free-list 堆（分配/释放/相邻合并）；VBE 路径堆 4–16 MiB
多任务：PIT 抢占 round-robin（3 任务）；ring3 + int 0x80 系统调用
存储：ATA PIO 读 LBA0；COM1 串口双路日志
```

## 构建与验证

```bash
# 0) 若改过 kernel.ds：重新做字符串池预处理（生成 kernel_nostr.ds）
#    ui_t2_check.py 做与产品链一致的转换，并用 T2 预编译 + 检查体积
python ui_t2_check.py
copy _ui_kernel_nostr.ds kernel_nostr.ds          # Windows（bash: cp）
copy _ui_kernel_nostr.t2.bin kernel_nostr.t2.bin

# 1) 构建镜像（默认 T2；--mini-gui 走 mini.py）
python build_dsos.py --t2-kernel

# 2) 容量自检
python check_mbr_capacity.py

# 3) 验收（无硬件）
python verify_dsos.py          # 38 项内核指令级
python verify_qemu_boot.py     # 整链 QEMU 启动 + 内核槽逐字节
python verify_gui_qemu.py      # 64 项 GUI（VBE 640 主路径 + mode 13h 回退）
python verify_font.py          # 40 项字体逐像素（含 BIOS 字模清零对照）
python ui_check_vbe_hi.py      # 26 项 1024×768 生产链
python ui_diag_emu.py          # 诊断链文本阶段自检（假 BIOS）
python ui_diag_big_check.py    # 诊断链 mode13h 大字阶段自检（渲染 PNG）
python verify_all.py           # 一键全部

# 4) 写 U 盘（先确认 DISK 号！）
python flash_dsos.py
```

实测输出（v1.2）：

```text
kernel_nostr.ds 用 T2 编译: 51967 字节（上限 60000）
MBR 容量: 12288(第一读) + 120*512(EDD 二读) → 内核可用 73728 字节，余量 24065 B
[image] 引导签名 0x55AA:        PASS
[image] 内核槽字节 == Ds 输出:   PASS
[image] 双分区表(引导+日志):      PASS
```

## 引导链选择

| 场景 | 引导链 | 说明 |
|---|---|---|
| 真机（当前验证基线） | `bootchain_big3.bin` | mode 13h；真机启动/键盘/心跳/命令已验证 |
| 真机 VBE 高分辨率 | `bootchain_big5.bin` | 1024×768×32 优先，自动降档；**真机已验证（83e0ae70）** |
| 真机诊断 | `bootchain_vbe_diag.bin` | 只打印 VBE/CPUID/模式表后停机，安全拍照用 |
| 640 基准验证 | `bootchain_vbe_v2_640.bin` | VBE 修复版 640 优先测试链（给固定坐标的验收脚本） |

`build_dsos.py` 里 `BOOTCHAIN_BIG` 指向哪个链，就构建哪个版本（big5 时内核容量按 DAP=120 自检）。

## 磁盘分区

| 分区 | 类型 | 起始 LBA | 大小 | 用途 |
|---|---|---|---|---|
| 1 | 0x0C | 2048 | 2 MiB | 引导（含 VBR 副本） |
| 2 | 0xDA | 6144 | 8 MiB | 日志：256 槽 × 32 KiB，`logtool.py` 读写 |

## 内嵌字体来源

`font8x8_ascii.bin` 与 `font8x16_ascii.bin` 由 `ui_gen_font16.py` 从 QEMU VGA BIOS 的标准
VGA 字模提取（8×8 为 ASCII 95 字符 × 8 行；8×16 为 vgafont16 95 × 16 行）。
`verify_font.py` 会做"把 BIOS 字模区清零"的对照运行，证明内核**只用内嵌字模**。
