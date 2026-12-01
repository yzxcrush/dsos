# DsOS

> **一个用 Ds 语言家族从零写起的操作系统内核。**
> 不是移植，不是绑定 C 库——内核每一字节机器码都由 Ds 编译器生成；构建链里没有 C、没有 nasm、没有 gcc。

---

## 一、它现在是什么

DsOS **v1.2**：一个能在真实 PC 上启动、跑进 **VBE 1024×768 图形界面**、并且**鼠标/触摸板可用**的 x86-64 裸机系统。

| 指标 | 数值 |
|---|---|
| 产品内核（T2 自举编译器编译） | **51,967 字节** |
| 内核源码 | `ds/kernel.ds`，127,529 字节（约 128 KB） |
| 引导链 | MBR 512 B + stage2 4,096 B（共 4,608 B） |
| MBR 可载入内核上限 | 73,728 B（余量 21,761 B） |
| 自举编译器 | `compiler/T2.bin`，18,769 字节（由 Ds 源码自举生成，编译内核即产品路径） |
| 图形模式 | **1024×768×32**（VBE 线性帧缓冲），可自动降级 800×600 / 640×480 |
| 回退模式 | **VGA mode 13h 320×200×256**（真机已验证可用） |
| 字体 | 内嵌 8×8 / 8×16 / 16×16 三档，逐像素可控，不依赖 BIOS 字模 |
| 真机最终镜像 | `dsos-vbe-mousefix.img`，sha256 `83e0ae70…`（真机确认："能用"） |

插上 U 盘、开机，内核会打印约 3 秒启动日志，然后**自动进入图形桌面**：

- 蓝色桌面 + 顶部菜单栏（File / Edit / View，可下拉）
- 三个窗口：**System Monitor**（系统信息 + 复选框）、**Log**（日志列表 + 滚动条）、**Editor**（可输入文本框 + 闪烁光标）
- 窗口可点选置顶、拖动标题栏、点 ✕ 关闭
- PS/2 鼠标：IRQ12 + **轮询兜底**（真机 IRQ12 异常也能动）；16×16 软件光标
- 键盘（IRQ1/轮询）
- **ESC** 随时退回文本控制台（图形屏上用 8×16 字体重绘 80×25）

```text
+--------------------------------------------------------------+
| File  Edit  View                              DsOS Desktop  |
|  +---------------------+      +---------------------+        |
|  | System Monitor    x |      | Editor            x |        |
|  | kernel   Ds compiled|      | Type here           |        |
|  | heap     bump ...   |      | [________________]  |        |
|  | video    VBE hi-res |      | cmd:                |        |
|  | mouse    IRQ12 n=…  |      +---------------------+        |
|  | kbd      IRQ1  n=…  |      +---------------------+        |
|  | [ ] Check           |      | Log               x |        |
|  +---------------------+      | [boot] clear ... ok |        |
|                               | [boot] VGA ...   ok |        |
|                               |        (scroll)     |        |
+--------------------------------------------------------------+
```

![DsOS v1.2 图形桌面：1024×768×32，三窗口 + 菜单栏 + 鼠标光标](docs/img/gui-1024x768.png)

> 截图来自最终真机验证版镜像（`83e0ae70…`）在 QEMU 的 1024×768×32 生产链输出；
> 同一镜像已在真机验证：GUI 显示 ✓、1024×768 ✓、鼠标/触摸板 ✓、文字清晰 ✓。

## 二、现在真的能跑什么

内核 v1.2 功能（全部由 `ds/kernel.ds` 编译而来）：

| 子系统 | 内容 |
|---|---|
| 引导 | MBR（CHS 首读 32 扇区 + EDD 二读 120 扇区）→ stage2 → 保护模式 → PAE 分页 → **x86-64 长模式** → 内核 0x9000 |
| 分页 | PML4/PDPT/PD 页表；恒等映射 0–16 MiB；帧缓冲用 **2 MiB 页** 精确映射（不再用 1 GB 大页） |
| 视频 | VBE `int 10h 4F00/4F01/4F02` 选模；32 bpp 线性帧缓冲；RAM 后台缓冲 + 整屏 blit |
| 控制台 | 80×25 文本（写 0xB8000）+ 图形屏 8×16 镜像；VBE 下用 RAM 文本影子保证可重绘 |
| 字体 | 内嵌 8×8（760 B）、8×16（1,520 B）真字模；16×16 = 8×16 横向 2× |
| 中断 | IDT 256 项；异常 #DE/#BP/#UD/#DF/#GP/#PF 等可打印错误屏；PIC 重映射、PIT 50 Hz |
| 键盘/鼠标 | 8042 键盘轮询 + IRQ1；PS/2 鼠标 IRQ12 + **轮询兜底**（`mouse_poll`）、复位/ACK 重试、触摸板兼容时序 |
| GUI | 桌面、菜单栏+下拉、窗口 Z 序、标题栏拖动、关闭、复选框、日志滚动列表、可编辑文本框（光标闪烁、退格、回车提交） |
| 自动进 GUI | VBE 可用时打印启动日志约 3 秒后自动 `gui_enter()`；期间按 ESC 留在文本 shell |
| 回文本 | GUI 内 ESC → 恢复光标、关 GUI、把 80×25 控制台重绘回图形屏（并屏蔽 IRQ1 让文本 shell 轮询收键） |
| 内存 | 64 KiB 内核栈 @0x70000；free-list 堆（分配/释放/相邻合并），VBE 路径堆基址 4 MiB、上限 16 MiB |
| 多任务 | 抢占式 round-robin（PIT 驱动上下文切换，3 个任务） |
| ring3 | 用户态代码段 + TSS + `int 0x80` 系统调用 |
| 存储 | ATA PIO 读 LBA0（校验 0xAA55）；日志分区工具 `logtool.py` |
| 调试 | COM1 串口双路日志；内存日志环 0x4000（60 槽 × 64 B）+ `log` 命令回放；`mousetest` 鼠标诊断 |

文本 shell 命令：
`help` / `log` / `shutdown` / `off` / `exc` / `irq` / `mem` / `kbd` / `mousetest` / `mouseinit` / `gui` / `serial` / `memtest` / `tasks` / `disk` / `ring3` / `savelog`，ESC = 停机。

## 三、为什么这件事有意思

写一个能启动的操作系统不新鲜。**用 Ds 写**，才让它变成一个实验：

> 一门为裸机设计的语言，究竟能不能把自己的运行时地基（驱动、中断、终端、图形）也写出来？

传统 OS 是「C + 汇编启动 + C 内核 + 驱动 + libc」；
DsOS 的目标结构是：

```text
Ds/Cut   16 个 token 的裸机子语言         启动、异常向量、最底层驱动
   ⊂
Ds Base  77 个关键字（已冻结 ds-base-v1）  内核主体：内存、调度、模块、shell、GUI
   ⊂
Ds+      77 + 16 个 @ 令牌                编译器/工具链自身
```

当前达到的程度（详见 [ROADMAP.md](ROADMAP.md)）：

- ✅ 内核全部由 Ds 编译：mini.py（bootstrap 参考实现）与 **T2 自举编译器**（产品路径）都能编译出可启动内核
- ✅ T2 自举固定点：T2 由 Ds 源码（`compiler/mcc10.ds`）编译而来，固定点校验见 `compiler/verify_selfhost.py`
- ✅ VBE 1024×768 图形 GUI 已在**真机验证**（含自动进 GUI、ESC 回文本、鼠标/触摸板）
- ⏳ 引导链（MBR/stage2）仍是 Python 生成器产出的**冻结二进制**（真机验证过）
- ⏳ 字符串池预处理（`str_setup()` 生成）仍是一个 Python 步骤
- ⏳ 多任务/ring3/ATA/串口/`savelog` 等子系统只在 QEMU / unicorn 验收，真机未单独确认

## 四、快速开始

```bash
cd ds

# 1) 若改过内核：先做字符串池预处理（字符串字面量 → 0x7000 数据区）
#    ui_t2_check.py 会生成 _ui_kernel_nostr.ds，并用 T2 预编译 + 检查体积
python ui_t2_check.py
copy _ui_kernel_nostr.ds kernel_nostr.ds          # Windows（bash: cp）
copy _ui_kernel_nostr.t2.bin kernel_nostr.t2.bin
#    （仓库里 kernel_nostr.ds / kernel_nostr.t2.bin 已是最终版，只改内核源码时才需要这一步）

# 2) 构建镜像：dsos-ds.img（11 MiB，含引导链 + 内核槽 + 双分区表）
python build_dsos.py --t2-kernel

# 3) 无硬件验证（unicorn = QEMU 的 TCG CPU 核心）
python verify_dsos.py          # 内核指令级功能
python verify_gui_qemu.py      # QEMU 图形/鼠标/控件完整验收
python verify_font.py          # 字体逐像素
python verify_all.py           # 一键跑全部验收

# 4) 写 U 盘（先确认 DISK 号！）
python flash_dsos.py
```

内核槽容量：MBR 二读 `DAP=120` → 12,288 + 120×512 = **73,728 B**；构建脚本会自检。
当前 T2 内核 51,967 B，余量 21,761 B。

## 五、目录

| 路径 | 内容 |
|---|---|
| `ds/` | **内核源码与构建/验证**：`kernel.ds`、`build_dsos.py`、引导链、QEMU/unicorn 验收脚本 |
| `compiler/` | Ds→x86-64 编译器：`mini.py`（bootstrap）、`mcc10.ds`（T2 源码）、`T2.bin`（自举产物）、golden 回归 |
| `docs/` | [AI-GUIDE.md](docs/AI-GUIDE.md)（语言/工具链）、[MANUAL.md](docs/MANUAL.md)（使用手册）、[VERIFICATION.md](docs/VERIFICATION.md)（验收矩阵）、[VBE-GUI.md](docs/VBE-GUI.md)（高分辨率图形实现与真机修复）、[MOUSE-PS2.md](docs/MOUSE-PS2.md)（PS/2 鼠标/触摸板修复与诊断）、[P0-VERIFICATION.md](docs/P0-VERIFICATION.md)（历史 P0 证据） |
| `spec/` | ABI v1 / IR 规范 |
| `verify/` | P0 交接包的独立执行验证脚本（历史） |
| `dsos/` | DsOS ARM 架构骨架（RP2350 / Pi Zero 2W，路线图阶段） |
| `bootstrap/` | 自举 seed 决策记录（历史） |

## 六、当前状态（2026-12-01）

| 项 | 状态 |
|---|---|
| 真机 mode 13h 内核（v1.0 基线） | ✅ 真机启动、键盘、心跳、help/log/shutdown/off 已验证（镜像 `d0e93dc4`） |
| 真机 VBE 高分辨率（1024×768×32） | ✅ **真机已验证**：1024×768 GUI、自动进 GUI、文字清晰（镜像 `83e0ae70`） |
| 真机鼠标 / 触摸板 | ✅ **真机已验证**：IRQ12 + 轮询兜底，外接鼠标与笔记本触摸板均可用（镜像 `83e0ae70`） |
| 真机黑屏/鼠标问题根因 | ✅ 共 5 个真机 bug：VBE 3 类（`int 10h 4F01` 未置 ES=0/顺序、1 GB 大页映射、fb 映射与回退）+ 鼠标 2 类（8042 残留导致初始化被跳过、0x20 读配置字节被 ACK 污染） |
| T2 自举编译器产品路径 | ✅ 内核 51,967 B 由 T2 编译；T2 固定点校验通过 |
| GUI / 鼠标 / 控件 | ✅ QEMU 64 项验收通过（640×480 基准 + 1024×768 生产链） |
| 字体逐像素 | ✅ 40 项通过（含"BIOS 字模清零"对照，证明只用内嵌字体） |
| 多任务 / ring3 / ATA / 串口 | ✅ QEMU / unicorn 指令级验收通过；⚠️ **真机未单独确认** |
| 引导链用 Ds 写 | ⏳ 路线图 |
| 去掉字符串池 Python 预处理 | ⏳ 路线图 |

> 真实性约定：标注"真机已验证"的都有对应 U 盘镜像哈希（真机确认记录：`a61a4b50` → `d0e93dc4` → `83e0ae70`）；
> 多任务 / ring3 / ATA / 串口 / savelog 目前只有 QEMU / unicorn 验收，**不声称真机可用**。

## 七、许可

MIT，见 [LICENSE](LICENSE)。
