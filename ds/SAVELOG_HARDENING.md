# savelog 日志暂存区硬化分析（工程/质量任务，2026-11-29）

> 状态：**只做分析，未改 kernel.ds**（UI agent 正在并发修改；本文件给出可直接照抄的改动清单）。
> 结论先行：暂存区从 `0x10000` 挪到 `0x1C000` 是**必要且安全**的，只需改 kernel.ds 两行常量；
> 任务描述里担心的「Python MBR 磁盘写逻辑从 0x10000 读日志，需要二进制补丁」——
> **经反汇编确认，现有 bootchain_big3.bin 里根本不存在这段逻辑**，因此不需要、也无法打这个补丁。

## 1. 现状（代码事实）

`ds/kernel.ds` 的 `savelog()`（UI agent 也在改这个文件，行号可能漂移，按函数名找）：

```ds
fn savelog() -> i32 {
    let i = 0
    while i < 3840 {
        store8(65536 + i, load8(16384 + i))   // 日志环 0x4000..0x4EFF → 0x10000..0x10EFF
        i = i + 1
    }
    store8(65552, 68) ... store8(65555, 71)   // 0x10010 写魔数 "DSLG"
    out8(100, 254)                            // 0x64 <- 0xFE：暖复位
    return 0
}
```

- 日志源：内存日志环 `0x4000..0x4EFF`（60 槽 × 64 B = 3,840 B）
- 暂存区：`0x10000..0x10EFF`（3,840 B），魔数 `"DSLG"` @ `0x10010`
- 触发：`out8(0x64, 0xFE)` 暖复位

## 2. 重叠风险（已量化）

T2 编译器把 `kernel_nostr.ds` 编成 **47,913 B**，加载基址 `0x9000`：

```
内核代码/数据：0x9000 .. 0x14B29
savelog 暂存区：0x10000 .. 0x10EFF     ← 完全落在内核体内
```

按 T2 产物函数边界（`_ci_savelog_risk.py` 的映射方法）逐函数比对，被覆盖的函数**只有 1 个**：

| 函数 | 代码范围（内存） | 被覆盖部分 |
|---|---|---|
| `str_setup` | `0xF2C5 .. 0x14B29` | `0x10000..0x10EFF`（整段暂存区都在它体内） |

`savelog` 自身代码在 `0xE47D..0xE54A`，**不在**暂存区内 —— 所以「边拷边覆盖自己」不会立刻崩。

**当前为什么"看起来没事"**：`savelog()` 拷完立刻暖复位，`str_setup` 是启动时一次性函数，
已经执行完；控制流只经过 `savelog` 自身和 `main loop` 尾部，没再进 `str_setup`。

**这仍然是个真风险**（潜伏期长、现象随机）：

1. 拷贝期间任何异常/NMI/SMI 走 `exc_*` 处理器 → 处理器代码或它调用的函数若在
   `0x10000..0x10EFF`（当前 `str_setup` 区间内）→ 二次故障/三重故障，日志和现场全丢。
2. 暖复位被取消或失败（BIOS 不清零低端内存、或将来改回调 BIOS 写盘后**返回内核**）→
   内核带着被日志覆盖的 `str_setup` 继续跑，任何后续字符串操作都会踩坏数据。
3. 内核继续增长/函数重排（UI 升级正在进行）时，`savelog` 自身或常用函数随时可能滑进
   `0x10000..0x10EFF`，从"巧合安全"变成"偶发崩溃"。
4. 连按两次 `savelog`（复位没生效时）第二次的日志源已被第一次的拷贝污染。

## 3. 目标地址 0x1C000 的安全性核查

建议暂存区：`0x1C000..0x1CEFF`（3,840 B），魔数 `"DSLG"` @ `0x1C010`。

低端内存地图（kernel.ds / stage2.ds 实际使用）：

| 范围 | 用途 |
|---|---|
| `0x1000..0x3FFF` | 页表（PML4/PDPT/PD，stage2 建立） |
| `0x4000..0x4EFF` | 内存日志环（60×64 B） |
| `0x4F00 / 0x4F08` | 日志条数 / tick 计数 |
| `0x5000..` | IDT（48 门 × 16 B = 768 B） |
| `0x5400..0x56F7` | 内嵌 8×8 字体表（760 B） |
| `0x5A00` | 显示参数区（stage2 写；VBE 升级候选） |
| `0x5B00..0x5FFF` | 内核状态区（mouse/keys/gui…） |
| `0x7000..0x8FFF` | 字符串池（`_gen_strpool.py` 生成） |
| `0x9000..0x17000` | 内核（MBR 容量上限 57,344 B = 0xE000） |
| **`0x17000..0x1FFFF`** | **空闲**（内核最大结束→堆起点之间，36 KiB） |
| `0x20000..` | 堆（`heap_init` 向上 bump） |
| `0x70000` | 内核栈（测试/运行约定） |

`0x1C000..0x1CEFF` 完整落在空闲区，且：

- 内核即使涨到 MBR 硬容量 57,344 B，结束地址也只有 `0x17000`，离 `0x1C000` 还有 **20 KiB**；
- 堆从 `0x20000` 向上增长，不向下侵入；
- `stage2.ds` 只清 `0x1000..0x3FFF`，不碰该区；
- kernel.ds 全文只有 `savelog()` 一处引用 `65536`，其他位置没有任何 `0x1Cxxx` 地址。

## 4. 需要改的文件（按依赖顺序）

### 4.1 kernel.ds（必须改：2 个常量 + 注释）——**等 UI agent 完成后由 kernel.ds 所有者改**

```diff
 // ---------- 日志落盘（热复位交接）----------
-// 把日志环 0x4000..0x4EFF（3840 B）拷到低端内存 0x10000，
-// 在 0x10010 写魔数 DSLG，然后软复位（端口 0x64 写 0xFE）。
+// 把日志环 0x4000..0x4EFF（3840 B）拷到 0x1C000（内核结束 0x17000 与堆 0x20000 之间的空闲区），
+// 在 0x1C010 写魔数 DSLG，然后软复位（端口 0x64 写 0xFE）。
 fn savelog() -> i32 {
     let i = 0
     while i < 3840 {
-        store8(65536 + i, load8(16384 + i))
+        store8(114688 + i, load8(16384 + i))     // 0x1C000
         i = i + 1
     }
-    store8(65552, 68)          // 'D' 0x10010
-    store8(65553, 83)          // 'S'
-    store8(65554, 76)          // 'L'
-    store8(65555, 71)          // 'G'
+    store8(114704, 68)         // 'D' 0x1C010
+    store8(114705, 83)         // 'S'
+    store8(114706, 76)         // 'L'
+    store8(114707, 71)         // 'G'
     out8(100, 254)             // 0x64 <- 0xFE：暖复位
     return 0
 }
```

> 注意：`114704 + i` 这类写法要留意 mcc10 无运算符优先级 —— 这里全是字面量，无风险；
> 改完必须跑 `python compiler/check_precedence.py`（verify_all 也会跑）。

### 4.2 mbr.ds（Ds MBR，只有 `--ds-mbr` 混合构建才用；当前产品路径不用）

```diff
-    set_ds(4096)                  // DS = 0x1000 → 线性 0x10000
+    set_ds(7168)                  // DS = 0x1C00 → 线性 0x1C000
     let magic = read8(16)         // 0x10010
     if magic == 68 {
-        disk_write_lba(6144, 8, 4096, 0)
+        disk_write_lba(6144, 8, 7168, 0)
```

### 4.3 thunk16.ds（长模式→实模式 trampoline 的 16 位写盘 thunk，尚未接入）

```diff
-    set_ds(4096)
+    set_ds(7168)
     write8(0, 68) ...             // 魔数 "DSLOG1" 写进 0x1C000 起
-    disk_write_lba(6144, 8, 4096, 0)
+    disk_write_lba(6144, 8, 7168, 0)
```

### 4.4 bootchain_big3.bin（Python 生成 MBR + Python stage2）——**经反汇编确认：不需要改**

任务描述假设「Python MBR 的磁盘写逻辑从 0x10000 读日志」。实测反汇编（capstone，16 位模式）
现有 `bootchain_big3.bin` 的 MBR（文件 0..511）与镜像里实际引导扇区：

```
7c00: cli; xor ax,ax; ... mov sp,0x7c00; sti
7c0d: mov [0x7df0], dl
7c11: mov ax,0x220 ; mov cx,2 ; mov dx,0 ; ... int 0x13     ← CHS 读 LBA1 起 32 扇区 → 0x8000
7c25: ... DAP@0x500: size=0x10, count=0x58(88), off=0, seg=0xC00, LBA=0x21(33) ...
7c52: mov ah,0x42 ; int 0x13                                 ← EDD 读 88 扇区 → 0xC000
7c58: ljmp 0:0x8000
7c5d: hlt ; jmp $
```

- 全文 **没有** `"DSLG"` 魔数比较（`44 53 4C 47` 0 处）；
- **没有** `int 13h AH=43`（写盘）路径（`b4 43` 0 处；`int 0x13` 只有 2 处，都是读盘）；
- 没有任何 `0x10000` 线性地址引用（`00 00 01 00` 立即数 0 处）。
- 镜像 MBR 与 bootchain 文件的**引导代码逐字节相同**（差异只有 build_dsos.py 写的分区表/磁盘签名）。

因此产品路径**当前根本不存在"从 0x10000 写日志到磁盘"的代码**，没有可打的补丁；
真正能落盘的方案早已在 `compiler/HANDOFF-next.md` 里被证伪/重定向：

```text
热复位方案：savelog 拷日志→0x10000，写魔数，0x64=0xFE 暖复位
实测：软复位后 0x10000 变全 0（BIOS POST 会清零低端内存），日志正文保不住 → 方案证伪
替代：长模式 → 32 位 → 16 位实模式 trampoline → int13h AH=43 写 LBA 6144（thunk16.ds 已打通真写盘）
```

附带发现（供集成负责人注意，不在本任务范围）：`mbr.ds` 是 12 KB 内核时代的版本，
只有第一次 CHS 32 扇区读、**没有** bootchain_big3 里的 EDD 大内核二次读；因此现在
`python build_dsos.py --ds-mbr` 配 47.9 KB 的 T2 内核会只载入前 12,288 B → 引导必然失败。
真要用 Ds MBR 必须先把 EDD 二次读移植进 mbr.ds。

## 5. 结论与验收建议

1. **风险成立**：暂存区 `0x10000..0x10EFF` 与 T2 内核 `str_setup`（`0xF2C5..0x14B29`）重叠；
   当前靠"拷完立刻复位 + 不再执行 str_setup"巧合安全，属典型潜伏故障。
2. **挪 0x1C000 安全**：落在内核最大结束（`0x17000`）与堆（`0x20000`）之间的空闲区，
   还能容纳约 20 KiB 的内核再增长（容量阈值：内核 > 77,824 B 时才会顶到 `0x1C000`）。
3. **改动面比任务描述小**：只需 kernel.ds 两行常量（+ 注释）；`mbr.ds` / `thunk16.ds` 各两行
   保持同步（非产品默认路径）；**bootchain_big3.bin 不需要二进制补丁**。
4. **落地顺序**（等 `ui-frontend` 交还 kernel.ds 后）：
   ```text
   kernel.ds 两行常量 → 根目录 python _gen_strpool.py（重建 kernel_nostr.ds）
   → python ds/build_dsos.py（T2 重编 → 镜像）→ python ds/verify_all.py
   ```
   验收最低要求：`verify_dsos`（25 项）、`verify_qemu_boot`、`verify_t2_kernel_bootlog` 全 PASS，
   且 `check_precedence` 0 风险；`verify_savelog.py` 在 trampoline 接入前仍无法端到端 PASS
   （它期望的 MBR 写盘逻辑不存在），因此**未纳入 `verify_all.py`**，等 trampoline 落地再加。
5. **临时缓解（不改代码）**：在 kernel.ds 未改之前，集成/真机验收应避免把 `savelog`
   作为必测项；任何在 savelog 之后继续运行内核的场景（例如取消暖复位）都应视为可能崩溃。
