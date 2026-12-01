# VBE 高分辨率图形与 GUI 实现

> 本文记录 v1.2 的图形栈：如何从 VGA mode 13h（320×200×256）升级到 **VBE 1024×768×32**
> 双缓冲 GUI，以及真机首版黑屏的根因分析与修复过程。

## 1. 目标与约束

| 项 | 要求 |
|---|---|
| 分辨率 | 1024×768×32 优先；不可用时 800×600×32 → 640×480×32 |
| 回退 | 全不可用 → **mode 13h 320×200×256**（真机已确认可用的路径，必须保留） |
| 引导链 | 不能改坏真机已验证的 MBR；stage2 只做增量 |
| 内核 | 仍由 Ds 编译；不能引入 C/汇编；16 位/32 位/64 位切换不能碰坏 |
| 字体 | 内嵌字模，逐像素可控，不依赖 BIOS ROM 字体 |

## 2. 内存布局（物理地址）

| 地址 | 用途 |
|---|---|
| 0x1000 | PML4 页表 |
| 0x2000 | PDPT 页表 |
| 0x3000 | PD 页表（恒等映射 0–16 MiB） |
| 0x4000–0x4EFF | 内存日志环（60 槽 × 64 B），计数 0x4F00 |
| 0x5000 | IDT（256 项 × 16 B，IDTR @0x4F20） |
| 0x5400 | 内嵌 8×8 字体表（95 字符 × 8 B） |
| 0x5700 | 软件光标保存区（旧 8×8；现用 0x8000） |
| 0x5A00 | **stage2 视频参数块**（flag/fb/w/h/pitch/bpp/mode） |
| 0x5A20–0x5A5F | 内核视频状态（G_READY / 后台缓冲 / 裁剪矩形 / 字号） |
| 0x5B00 | 堆状态（base/brk/used/…） |
| 0x5C00–0x5EFF | GUI 状态（鼠标、窗口表、编辑缓冲、日志滚动） |
| 0x5F00+ | 任务/ring3/串口等状态 |
| 0x6000 | 内嵌 8×16 字体表（95 × 16 B） |
| 0x7000 | 字符串池（T2 构建时由 `str_setup()` 写入，约 2.4 KB） |
| 0x8000 | GUI 光标保存区（16×16×4 B） |
| 0x9000 | 内核镜像入口（T2 产物 49,663 B → 结束于 ~0x15FD0） |
| 0x70000 | 64 KiB 内核栈 |
| 0x100000 | **额外 PD 页**（帧缓冲 2 MiB 页映射用） |
| 0x1E000 | 80×25 文本影子（VBE 下 0xB8000 读不可靠，GUI 退回文本时从这里重绘） |
| 0x400000 | VBE 路径堆基址（后台缓冲/分配），上限 16 MiB |
| 0xFD000000 | （示例）VBE 线性帧缓冲物理地址——真机/QEMU 各不相同，以 stage2 探测为准 |

## 3. 引导链：stage2 的 VBE 初始化

stage2 = 冻结 Python 生成器产出的 4,096 B 二进制 + 增量插入的 16 位 VBE 代码：

```text
0x8000 入口：jmp 0x8200（trampoline：cli / 段寄存器清零 / sp=0x7C00 / A20）
0x8200 trampoline：call VBE 初始化 → jmp 0x800C（回到冻结流程：A20/GDT/保护模式）
0x8220 VBE 16 位代码（413 B）：
         int 10h 4F00 取 VbeInfoBlock（0x6000，签 "VBE2"）
         遍历模式表（4F01，**每次先把 ES 置 0**）
         过滤：ModeAttributes bit0+bit4+bit7（present + graphics + linear）
               bpp == 32
               分辨率优先级 1024×768 > 800×600 > 640×480
         选中后：读 PhysBasePtr/pitch/w/h（**在 4F02 之前读**）
         检查 fb >= 1 GiB（否则回退 mode 13h，避免用低地址映射复杂化）
         写参数块 0x5A00；int 10h 4F02 设模式（BX = mode | 0x4000 线性）
         失败 → flag=0（内核自动回退 mode 13h）
0x8430 map32（32 位，打开分页前调用）：
         1) PD[1..7] 恒等映射 2–16 MiB（后台缓冲/堆）
         2) 若 flag==1：PDPT[fb>>30] = 0x100000|0x3（额外 PD 页）
           清零该 PD 页，按 ((fb & 0x1FFFFF) + pitch*h + 2MiB-1) >> 21 算页数（上限 8）
           PD_extra[(fb>>21)&511 + i] = (fb & 0xFFE00000 + i*2MiB) | 0x9B
           即用 **2 MiB 页** 精确映射帧缓冲（**不再用 1 GiB 大页**）
0x8062 原 `mov eax,0x1000` → `call map32`（其余冻结流程不动）
```

关键点：

- **1 GiB 大页不可依赖**：`PDPTE.PS=1` 需要 CPU 支持 1G pages（CPUID 0x80000001:EDX[26]）。
  QEMU 诊断显示该位为 0；在真机上不支持时，一开分页就 #PF → triple fault → 黑屏。
  改成 2 MiB 页后 x86-64 必备功能，且映射更精确。
- **`int 10h 4F01` 前必须 `ES=0`**：VBE 模式信息结构（ModeInfoBlock）要写到 ES:DI。
  旧版代码 ES 还停在「模式表段」（真机通常 0xC000，QEMU SeaBIOS 恰好是 0），
  真机上结构被写进 ROM/写保护区、读回全 0 → 选不到模式 → 下一步用错误参数。
- **先 4F01 再 4F02**：部分 BIOS 设模式后 4F01 返回值不可靠；先读信息再设模式。
- **参数块**（内核 `video_init` 读，地址 0x5A00）：

| 偏移 | 内容 |
|---|---|
| +0x00 | flag（1=VBE 可用） |
| +0x04 | 帧缓冲物理地址（u32） |
| +0x08 | 宽 |
| +0x0C | 高 |
| +0x10 | pitch（行字节数） |
| +0x14 | bpp（32） |
| +0x18 | VBE 模式号 |

## 4. 内核图形栈

### 4.1 参数与状态

`video_init()` 读 0x5A00；不满足（flag≠1 / bpp≠32 / w<320 / h<200 / pitch<640 / fb<1 MiB）
则整体回退 mode 13h 参数：

| 变量 | VBE 路径 | 回退 mode 13h |
|---|---|---|
| 帧缓冲 | 探测值 | 0xA0000 |
| 分辨率 | 1024×768（或降档） | 320×200 |
| pitch | 探测值（如 4096） | 320 |
| bpp | 4 | 1 |
| 布局单位 u = w>>6 | 16 | 5 |
| 字号 us | 2（8×16 基础字号） | 1（8×8 基础字号） |

### 4.2 绘制原语

| 函数 | 作用 |
|---|---|
| `gfx_rect(x, y, p)` | 填充矩形；`p = w + h*1024 + color*1048576`（w/h 各 10 位 → **宽度最大 1023**） |
| `gfx_char(x, y, q)` | 单字符；`q = ch + color*256 + scale*65536`；scale 1=8×8、2=8×16、3=16×16（8×16 横向 2× 真展开） |
| `gfx_text(x, y, s)` | 字符串；`s = 字符串地址 + 颜色*2^24`，高 4 位颜色 = 字号 |
| `gfx_blit()` | RAM 后台缓冲 → 显存整屏拷贝（行跨度不同：显存 pitch vs 后台 w*bytespp） |
| `gfx_clipfull()` / 裁剪状态 0x5A2C | 窗口内容绘制时裁剪到内容区 |

> ⚠️ 1024 宽会溢出 10 位宽字段：每次清屏/桌面/菜单栏都必须**分左右两半**画
> （`gfx_rect(0,0,half+…)` + `gfx_rect(half,0,(w-half)+…)`），否则 `w & 1023 == 0`，什么都不画。
> 这是 1024×768 下"黑屏但内核没崩"的经典坑，代码里已有注释。

### 4.3 双缓冲与光标

- GUI 进入时 `kmalloc(w*h*bytespp)` 分配 RAM 后台缓冲（1024×768×4 = 3 MiB）；
  之后所有绘制写后台缓冲，`gfx_blit()` 一次性拷到显存 → 无撕裂。
- 软件光标直接画在显存上：绘制前 `cursor_save()` 保存 16×16 区域（0x8000），
  移动/重绘时 `cursor_restore()` 还原，再在新位置 `cursor_draw()`。
- 光标尺寸 = `us * 8`（VBE 16×16，回退 8×8）；鼠标坐标夹取用 `w - (us*8+1)`。

### 4.4 控制台镜像与 ESC 回文本

- 文本 console 仍写 0xB8000（保持文本模式/老工具兼容），同时 `con_cell()` 把每个 80×25 单元
  用 8×16 字体重绘到图形屏（行高 16，x=col*8, y=row*16）。
- **VBE 线性帧缓冲模式下 0xB8000 "能写但读不可靠"**（QEMU 实测读回空白/垃圾），
  所以内核在 0x1E000 维护一份 **80×25 文本影子**：`vga_put2()` 同步写、`scroll_log()` 同步滚、
  `clear()` 同步清；GUI 内按 ESC 时 `con_redraw()` 从影子把整屏重绘回图形屏。
- 退出 GUI 时 `gui_leave()` 还会**屏蔽 IRQ1**：文本 shell 靠轮询 8042，如果 IRQ1 还开着，
  `kbd_irq` 会先把扫描码取走（GUI 关掉后只读不投递）→ 文本里输命令丢键。

## 5. 自动进 GUI 与交互模型

- `_start`：VBE 可用时先打日志，再 `auto_gui()` 等待约 3 秒（`in8(0x64)` 轮询）：
  - 期间按 **ESC** → 留在文本 shell（调试用）
  - 否则 `gui_enter()`（初始化鼠标/PIC/PIT、分配后台缓冲、布局窗口、开中断）
- 主循环：`gui_active != 0` → `gui_iter()`（事件+脏矩形重绘+blit+光标），否则文本 shell。
- `gui_iter()` 每轮：消费键盘 IRQ1 投递的扫描码、鼠标按键变化、悬停命中、光标闪烁、
  拖拽移动，脏了才 `gui_draw()+gfx_blit()`。
- ESC（GUI 内）：VBE → `gui_leave()`（回文本控制台）；mode 13h → 关机（保留旧行为）。

## 6. 窗口/控件清单

| 窗口 | 内容 |
|---|---|
| System Monitor | 系统信息（kernel/heap/video/mouse/kbd 计数）+ 复选框（可点） |
| Log | 内存日志环列表（8×16 灰字）+ 右侧滚动条（上下箭头/轨道/滑块） |
| Editor | 白色文本框（可点击聚焦、输入、退格、回车提交）、闪烁光标、cmd: 回显 |

交互：标题栏拖动、✕ 关闭、点击窗口置顶（Z 序重排）、菜单栏 File/Edit/View 下拉
（New/Close、Check/About、Log/Info/Editor）。

## 7. 真机黑屏的根因与修复（时间线）

| 步骤 | 发现 |
|---|---|
| 1 | mode 13h 版真机可用；VBE 版 QEMU 全过但真机黑屏 → 差异只在 stage2 |
| 2 | 做**诊断版 stage2**（只打印不设模式，MBR 与可用版逐字节相同）→ 用户拍照拿到真机数据 |
| 3 | 修复：ES=0、2 MiB 页映射、先 4F01 后 4F02、fb<1 GiB 回退、PD 表项 8 字节步长 |
| 4 | 用 unicorn **直接模拟 map32** 逐条指令验证页表写入，发现并修掉自己的三个 bug（PD 步长、索引没加迭代、fb 少 2 MiB） |
| 5 | QEMU 端到端：1024×768×32 自动 GUI、鼠标、按钮、ESC 控制台全过（26 项） |
| 6 | 修好后仍准备**诊断版 v2**：一次刷盘、三张照片，定位"哪档分辨率/哪一步"在黑屏机器上失败 |

### 诊断版 v2（三张照片）

`ds/ui_vbe_diag.py` 生成 `dsos-vbe-diag.img`（MBR 与真机可用 big3 逐字节相同；
stage2 只查询/打印/停机，**不设模式、不进保护模式、不跳内核**）：

| 照片 | 触发 | 内容 |
|---|---|---|
| 1 | 开机后不按键 | 4F00/VbeVersion/TotalMem/ModePtr、CPUID（**1G=** 大页支持、PSE、PAE）、模式清单、SEL 选中模式 |
| 2 | 按任意键 | **多分辨率实测**：依次对 1024/800/640 调 `4F02`，再 `4F03` 读实际 CurMode，恢复文本后统一打印 `TRY n mode=0x.. set=0x.. cur=0x.. OK/FAIL` + `WxH bpp fb p`（一张照片看哪档可用） |
| 3 | 按 G | VGA **mode 13h 大字总结**：用 BIOS 8×8 字模 2 倍放大（16×16）重画 1G/PSE/PAE、VBE 版本、SEL、三档 set 结果，手机极易拍清；按任意键回文本，按 R 重启 |

要点：每次 `4F02` 后切回文本模式会清屏，所以结果先存结构数组（`0x6360 + i*20`），
全部试完再统一打印；mode 13h 大字用 `int 10h AX=1130h BH=03` 取 BIOS 字模
（拷到 0x9000，char32 起 760 B），直接按 1 B/像素写 0xA0000。
QEMU 参考输出：`docs/img/vbe-diag.png`（照片1）、`docs/img/vbe-diag-multi.png`（照片2）、
`docs/img/vbe-diag-big.png`（照片3）。

## 8. 如何重新生成引导链

```bash
cd ds
python ui_vbe_stage2_v2.py            # → stage2_vbe_v2.bin + bootchain_vbe_v2.bin
python ui_vbe_stage2_v2.py --prefer640  # 640 优先测试链（640 基准验证脚本用）
python ui_vbe_diag.py                 # 诊断链 v2（文本+多分辨率+mode13h 大字）
python ui_diag_emu.py                 # 诊断链文本阶段自检（假 BIOS）
python ui_diag_big_check.py           # 诊断链大字阶段自检（渲染 PNG）
python ui_check_vbe_hi.py             # 1024 生产链端到端 QEMU 验收（26 项）
```

引导链文件长度固定 4,608 B = MBR 512 B + stage2 4,096 B；MBR 与 `bootchain_big3.bin` 完全一致
（真机验证过的 MBR 原样复用），只在 stage2 槽位内加 VBE 代码。


## 9. 真机验证结果（2026-12-01）

最终版镜像 `dsos-vbe-mousefix.img`（sha256 `83e0ae70…`，T2 内核 51,967 B，引导链 `bootchain_big5.bin`）
在联想 Y560 真机确认：

- ✅ VBE **1024×768×32** 图形界面正常显示（IBM VGA 兼容 BIOS 环境）
- ✅ 开机自动进 GUI；ESC 回文本控制台正常
- ✅ 文字清晰（内嵌 8×16/16×16 字体，不依赖 BIOS 字模）
- ✅ 鼠标（外接）与笔记本触摸板均可用（IRQ12 + 轮询兜底，见 `docs/MOUSE-PS2.md`）

真机黑屏的 3 类根因（均为 1024×768 版修复）：
1. `int 10h 4F01` 调用前 ES 未置 0（真机 ES 指向模式表段）→ 模式信息写进 ROM、读回全 0；
2. 帧缓冲用 1 GB 大页 PDPTE 映射（CPU 不支持 1 GB 页）→ 一开分页 triple fault；
3. `4F01` 在 `4F02` 之后读取不可靠，且 fb < 1 GiB 时映射不安全 → 调整顺序 + 回退 mode 13h。

1024×768 生产链验收（QEMU）：`ui_check_vbe_hi.py` PASS 26/26；
GUI 全流程（640 基准 + 1024 生产链 + mode 13h 回退）：`verify_gui_qemu.py` PASS 64/64。
