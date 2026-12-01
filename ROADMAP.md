# ROADMAP — 让 DsOS 完全由 Ds 家族语言编写

> 目标不是"再写点裸机代码"，而是让 **DsOS 的每一个字节都溯源到 `.ds` 源码**，且构建链里不出现 C / nasm / gcc / Python 生成器。
>
> 现状（2026-12-01）：内核主体已经做到；**自举编译器 T2 已落地并成为产品路径**；**VBE 1024×768 GUI 与鼠标/触摸板已在真机验证**。
> 剩余四块：引导链 Ds 化、字符串池预处理、表达式/运算符优先级硬化、savelog 与用户态完善。

---

## 0. 终局定义（四条硬指标）

| 指标 | 含义 | 现状 |
|---|---|---|
| **无外部工具** | 构建链只调 Ds 工具链，不出现 C / nasm / gcc / Python 生成器 | ⏳ 内核编译已用 T2；字符串池生成与引导链仍是 Python |
| **字节可溯源** | 镜像 → 目标文件 → `.ds` 源码，逐层可追 | ✅ 内核 100% 可溯源；引导链是冻结二进制 |
| **固定点** | 编译器编译自己，两次产出**逐字节相同** | ✅ `compiler/verify_selfhost.py`：T2 固定点通过 |
| **可复现** | 同源码同工具链，多次构建 hash 一致 | ✅ 内核/编译器产物可复现（golden + selfhost 校验） |

## 1. 自举三段式：进度

```text
T0   历史：Python 解释器 + Python 机器码发射器（compiler/mini.py，bootstrap 参考实现）
       ↓  用 Ds 写编译器（compiler/mcc10.ds，已迭代到 mcc10）
T1   交叉编译出的 Ds 编译器（由 T0/mini 编译 mcc10.ds，跑在宿主上）
       ↓  用 T1 编译 T1 自己的源码
T2   自举编译器 compiler/T2.bin（18,769 B，Ds 源码产物）
       ↓  校验：固定点（verify_selfhost.py）
产品  ds/kernel.ds --(T2)--> 51,967 B 内核 --> 可启动镜像（真机验证）
```

| 步骤 | 状态 | 证据 |
|---|---|---|
| mini.py（bootstrap 参考后端） | ✅ 完成 | `compiler/verify_mini.py` 17 用例、`golden_builtins.py` 字节级 golden |
| mcc10.ds（T2 源码，Ds 写的编译器） | ✅ 完成 | `compiler/verify_mcc10.py` |
| T2.bin 自举产物 | ✅ 冻结 | `compiler/T2.bin`，`regen_t2.py` 可重建 |
| 固定点（T2 编译 mcc10.ds 得 T3 == T2） | ✅ 通过 | `compiler/verify_selfhost.py` |
| T2 作为**产品路径**编译内核 | ✅ 通过 | `ds/build_dsos.py --t2-kernel` → 51,967 B 内核；真机启动验证 |
| 去掉字符串池 Python 预处理 | ⏳ | 现在 `str_setup()` 由 Python 把字符串字面量搬到 0x7000 区；需要 Ds 侧字符串/数据段能力 |
| 引导链（MBR/stage2）用 Ds 写 | ⏳ | 现在是 Python 生成器产出的冻结二进制（真机验证过）；`mbr.ds`/`stage2.ds`/`thunk16.ds` 有 Ds 版本但真机未验证 |
| 完全自举的发布链 | ⏳ | 目前 `bootstrap/SEED.md` 的 seed 方案仍保留 |

## 2. 已完成的系统能力（v1.2）

| 里程碑 | 状态 |
|---|---|
| 真机启动（MBR → stage2 → 长模式 → 内核） | ✅ 真机验证（mode 13h 与 VBE 两条路径） |
| 文本控制台 / 日志环 / 命令行 / 心跳 / ACPI S5 | ✅ 真机（mode 13h 基线） |
| 内嵌字体（8×8 / 8×16 / 16×16）+ 逐像素验证 | ✅ QEMU 逐像素；真机文字清晰 |
| VBE 高分辨率（1024×768×32）+ 双缓冲 + 回退 800×600 / 640×480 / mode 13h | ✅ **真机验证**（镜像 `83e0ae70`） |
| 多窗口 GUI：菜单/下拉/窗口 Z 序/拖动/关闭/复选框/滚动列表/文本框+光标 | ✅ QEMU 64 项验收；真机 GUI 显示 ✓ |
| 开机自动进 GUI + ESC 回文本控制台 | ✅ **真机验证** |
| 鼠标（IRQ12 + 轮询兜底）/ 触摸板 | ✅ **真机验证**（外接鼠标 + 笔记本触摸板均可用） |
| 抢占式多任务（PIT 调度 3 任务） | ✅ QEMU / unicorn；真机未单独确认 |
| ring3 + `int 0x80` 系统调用 | ✅ QEMU / unicorn；真机未单独确认 |
| ATA PIO 读盘 / 日志分区工具 | ✅ QEMU / unicorn；真机未单独确认 |
| COM1 串口双路日志 | ✅ QEMU / unicorn；真机未单独确认 |
| free-list 堆（分配/释放/合并） | ✅ QEMU / unicorn |

## 3. 下一阶段（按优先级）

| 优先级 | 任务 | 验收标准 |
|---|---|---|
| P0 | **运算符优先级 / 表达式求值硬化** | 继续用 `compiler/check_precedence.py` 扫描内核源码（当前 0 处 mcc10 求值不一致风险），并补回归用例，防止 T2 与 mini 行为分叉 |
| P1 | **savelog 硬化** | 热复位落盘方案定型（见 `ds/SAVELOG_HARDENING.md`），多次写盘/异常断电不损坏日志分区 |
| P1 | **Ds 引导链** | `mbr.ds`/`stage2.ds` 编译产物在真机启动成功，与冻结二进制逐字节替代 |
| P2 | **字符串池 Ds 化** | 去掉 `str_setup()` Python 生成步骤，T2 编译完整 `kernel.ds` 直接产出镜像 |
| P2 | **用户态完善** | 更多 `int 0x80` 系统调用、用户程序加载/隔离、简单文件系统 |
| P2 | 更完整 GUI（窗口 resize、更多控件、剪贴板） | QEMU + 真机 |
| P3 | 网络 / 进程隔离 / 多核 | 路线图阶段 |
| P3 | ARM 目标（RP2350 / Pi Zero 2W） | `dsos/` 骨架 + Ds/Cut 启动代码 |

## 4. 五个必须先定的架构契约（与 v0.1 一致）

| 契约 | 内容 | 状态 |
|---|---|---|
| **ABI** | 调用约定、栈对齐、结构体布局、中断帧格式 | ✅ `spec/ABI-v1.md` |
| **段/重定位模型** | `@section` / `@at` / `@align` 的落地语义 | ✅ 内核布局固定（0x1000 页表、0x5000 IDT、0x9000 内核……） |
| **bare 运行时契约** | panic → abort；allocator 由用户提供；无 GC、无异常展开 | ✅ |
| **编译期求值** | `comptime` 能力边界 | ⏳ 字符串池/表生成仍靠 Python |
| **诊断模型** | 错误码、位置信息、恢复策略 | ✅ 编译器错误码 + 内核异常错误屏 |

## 5. 已知技术债务

- `kernel.ds` 里带 `pre_*` 历史备份（不入库，见 `.gitignore`）
- **T2 内核栈约束**：T2 为每个函数分配 **4 KiB 栈帧**，内核栈约 **31 KiB**（0x7C00 向下）。
  深层调用链 + 中断重入会栈下溢 → triple fault 黑屏。禁止在中断可重入路径上做深初始化；
  GUI/鼠标初始化期间必须屏蔽 IRQ12，并保持函数局部变量少（详见 `docs/MOUSE-PS2.md`）。
- GUI 每次进出会重新 `kmalloc` 后台缓冲（多次进出会累积占用；当前上限 16 MiB，够用但应改为复用）
- `savelog`（热复位落盘）方案待定型，见 `ds/SAVELOG_HARDENING.md`
- 多任务 / ring3 / ATA / 串口 / `savelog` 仅有 QEMU / unicorn 验收，真机未逐项确认
