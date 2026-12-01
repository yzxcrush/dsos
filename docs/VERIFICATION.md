# 验收矩阵（VERIFICATION）

> 本文件记录 **v1.2（2026-12-01）** 工作区的全部验收项、命令与最近一次结果。
> 所有验收都是**本地可复现**的：不依赖云端、不依赖真机（真机项单独标注）。

## 0. 环境

| 项 | 值 |
|---|---|
| 宿主 | Windows 11 / AMD64 |
| Python | 3.13（工作区自带运行时；`python` 指向它即可） |
| QEMU | `C:\Program Files\qemu\qemu-system-x86_64.exe`（`verify_*.py` 自带探测） |
| 模拟器 | unicorn（= QEMU 的 TCG CPU 核心），用于指令级/内核级验收 |
| 编译器 | `compiler/mini.py`（bootstrap 参考）、`compiler/T2.bin`（自举产品编译器） |

## 1. 一键全跑

```bash
cd ds
python verify_all.py              # 全部套件（约 3~6 分钟）
python verify_all.py --fast      # 跳过 QEMU 类
python verify_all.py --list      # 看清单
```

`verify_all.py` 会输出每个套件的 PASS/FAIL/SKIP/TIMEOUT、耗时、工作区快照（文件大小+sha256），
失败时打印日志尾部；完整日志在 `ds/_verify_all_logs/`。任一 FAIL 返回非 0。

## 2. 当前结果（v1.2 实测）

| 套件 | 命令 | 结果 |
|---|---|---|
| 内核指令级功能（unicorn） | `python verify_dsos.py` | **PASS 38/38** |
| 整链 QEMU 启动 + 内核槽逐字节载入 | `python verify_qemu_boot.py` | **PASS 5/5** |
| QEMU GUI 全流程（VBE 640 主路径 + mode 13h 回退 + 文本 shutdown） | `python verify_gui_qemu.py` | **PASS 64/64** |
| 字体逐像素（8×8/8×16、16×16 标题、BIOS 字模清零对照） | `python verify_font.py` | **PASS 40/40**（两轮 BIOS 对照） |
| VBE 1024×768 生产链 + 回退（页表/自动 GUI/布局/光标/ESC 控制台） | `python ui_check_vbe_hi.py` | **PASS 26/26** |
| stage2 诊断版 v2 文本阶段自检（假 BIOS 模拟） | `python ui_diag_emu.py` | PASS 11/11 |
| 诊断版 v2 mode 13h 大字阶段（渲染 PNG 检查） | `python ui_diag_big_check.py` | PASS（_diag_big.png） |
| 真机鼠标修复（PS/2 初始化/IRQ12/轮询兜底/触摸板时序） | `verify_gui_qemu.py` + QEMU 屏蔽 IRQ12 专项 | PASS |
| mousetest 诊断命令（rows 17-20：ini/dat/x/y/btn/irq/cfg/raw/st） | 手工/QEMU | PASS |
| T2 生产内核启动 + GUI + 鼠标（big5 链） | QEMU | PASS |
| 编译器：mini.py 后端 | `python ../compiler/verify_mini.py` | PASS（17 用例） |
| 编译器：20 内建 × 2 编译器 golden | `python ../compiler/golden_builtins.py` | PASS（40/40） |
| 编译器：自举固定点 T2 == T3 | `python ../compiler/verify_selfhost.py` | PASS |
| T2 内核 out8 端口顺序回归 | `python ../compiler/verify_out8_ports.py` | PASS |
| T2 内核启动日志 + clear() 清屏回归 | `python ../compiler/verify_t2_kernel_bootlog.py` | PASS |
| 编译前静态守卫（mcc10 无运算符优先级） | `python ../compiler/check_precedence.py kernel.ds kernel_nostr.ds` | **0 处风险** |
| MBR 内核槽容量 | `python check_mbr_capacity.py` | **PASS 51,967 / 73,728 B（余 21,761）** |

> `verify_gui_qemu.py` 的 640×480 主路径使用 `bootchain_vbe_v2_640.bin`（VBE 修复版 stage2 的 640 优先测试链），
> 以便逐像素断言沿用 640 基准坐标；生产链 `bootchain_big5.bin` 是 1024×768 优先，用 `ui_check_vbe_hi.py` 验收。

## 3. 关键数值（构建产物）

| 产物 | 大小 | 说明 |
|---|---|---|
| `ds/kernel.ds` | 122,541 B | 内核源码（Ds 语言） |
| `ds/kernel_nostr.ds` | 172,658 B | 字符串池预处理后的 T2 输入 |
| `ds/kernel_nostr.t2.bin` | **51,967 B** | T2 自举编译器产物（产品内核） |
| mini.py 编译内核 | 66,805 B | bootstrap 路径（验证脚本用） |
| `compiler/T2.bin` | 18,769 B | 自举编译器 |
| `ds/bootchain_big3.bin` | 4,608 B | 真机验证过的 mode 13h 引导链（MBR + stage2） |
| `ds/bootchain_big5.bin` | 4,608 B | VBE 高分辨率引导链（MBR 同 big3；stage2 修复版） |
| MBR 内核容量 | 73,728 B | CHS 首读 12,288 + EDD 二读 120×512 |

## 4. 真机项（单独标注，不在上面的自动化里）

| 代 | 镜像 sha256（前 8 位） | 内容 | 真机结果 |
|---|---|---|---|
| 1 | `a61a4b50` | 早期真机验证版 | ✅ 真机确认（历史） |
| 2 | `d0e93dc4` | mode 13h 320×200×256 基线 | ✅ 启动 / 键盘 / 心跳 / help/log/shutdown/off |
| 3 | `0df23ea9` | VBE 640×480×32 首版 | ❌ 黑屏（暴露 1 GB 大页映射、`int 10h 4F01` 未置 ES=0 等真机 bug） |
| 4 | `9366ac3c` | VBE 1024×768×32 首个真机可用版 | ✅ GUI 显示；鼠标不动（进入鼠标修复） |
| 5 | **`83e0ae70`** | **最终版**：VBE 1024×768×32 + 自动进 GUI + 鼠标 IRQ12/轮询兜底 + 触摸板兼容 | ✅ **GUI / 1024×768 / 鼠标+触摸板 / 文字清晰 全部真机确认（用户："能用"）** |

最终版镜像：`dsos-vbe-mousefix.img`（11,534,336 B，sha256 `83e0ae70…`），T2 内核 51,967 B。

**真机确认结论**：Ds 自举编译器（T2）产出的内核可在真机启动；VBE 1024×768 图形 GUI、
开机自动进 GUI、ESC 回文本、PS/2 鼠标与笔记本触摸板均可用。

> 多任务 / ring3 / ATA / 串口 / `savelog` / 文件系统工具目前只有 QEMU / unicorn 验收，**未声称真机可用**。

### 真机 bug 根因（共 5 个）

VBE 3 类：
1. `int 10h 4F01` 调用时 ES 仍指向模式表段（真机非 0）→ 模式信息写进 ROM、读回全 0；
2. 用 1 GB 大页 PDPTE 映射帧缓冲（CPU 不支持 1 GB 页）→ 一开分页 #PF → triple fault；
3. `4F01` 在 `4F02` 之后读取不可靠 + fb < 1 GiB 时映射不安全 → 顺序调整 + 回退 mode 13h。

鼠标 2 类：
4. `mouse_init` 开头"输出缓冲有键盘字节就 return"→ 真机开机时几乎必现，整只鼠标未初始化；
5. 0x20 读配置字节前没清控制器 ACK → 读回 0xFA 当配置字节写回，IRQ12/aux 时钟被写错。

诊断版说明：`ds/ui_vbe_diag.py` 生成 `dsos-vbe-diag.img`——MBR 与真机可用 big3 逐字节相同，
stage2 只查询/打印/停机（不设模式、不进保护模式、不跳内核）。三张照片：
① 开机不按键：4F00/VbeVersion/CPUID(1G/PSE/PAE)/模式表/SEL；
② 按任意键：多分辨率实测（1024/800/640 依次 4F02，4F03 读 CurMode，打印 set/cur/WxH/fb/pitch）；
③ 按 G：VGA mode 13h 大字总结（8x8 字模 2x = 16x16）。
参考输出：`docs/img/vbe-diag.png`、`docs/img/vbe-diag-multi.png`、`docs/img/vbe-diag-big.png`。

### 开发注意事项：T2 内核栈约束

T2 为**每个函数分配固定 4 KiB 栈帧**，而内核栈只有约 **31 KiB**（SP=0x7C00 向下）。
这意味着：

- 调用链深度最多约 7 层（entry + 6 个函数）；
- 若在这些深层调用期间发生中断（IRQ12/IRQ0）插入中断处理帧，会栈下溢 → triple fault 黑屏；
- 因此：GUI/鼠标初始化期间必须先屏蔽 IRQ12，初始化完再开；
- 函数内局部变量要少（如 `mouse_init` 只用 3 个局部变量），复杂逻辑拆小函数或复写；
- 真机上曾出现"复杂版鼠标初始化"在 QEMU mini 内核正常、T2 内核黑屏的案例，根因即此。

## 5. 复现建议

1. 先 `python verify_all.py --fast`（约 1~2 分钟）确认源码/编译器侧无回归；
2. 再 `python verify_gui_qemu.py`、`python verify_font.py` 做图形侧验收；
3. 生产链用 `python ui_check_vbe_hi.py`（1024×768）与 `python verify_qemu_boot.py`；
4. 刷盘前必须构建 + 容量自检：`python build_dsos.py --t2-kernel`。

## 6. 环境注意事项

- QEMU 套件会自己起/停 QEMU 实例；端口从脚本默认值递增，跑之前建议先清掉残留 `qemu-system-x86_64` 进程。
- `ui_t2_check.py` 与 `build_dsos.py` 的 mcc10 源码缓冲地址必须是 **0x200000**（2 MiB 扩版）；
  写错成 0x20000 会得到 14 字节空产物（本仓库已修正并有注释）。
- 所有 QEMU 套件都带超时和 `-no-reboot`；黑屏/三连异常会以"QEMU 提前退出"暴露。
