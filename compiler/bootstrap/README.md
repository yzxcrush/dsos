# compiler/bootstrap/ — 自举种子

这两个文件是 DsOS 工具链的**自举种子（bootstrap seed）**，
是 Python 参与的最后一环。它们的存在符合 AGENTS 规则 9 的"自举种子豁免"。

## 文件

| 文件 | 作用 | 大小 |
|---|---|---|
| `mini.py` | 64 位 Ds 编译器（T0）——把 mcc10.ds 编译成 T1 | 33,098 B |
| `mini16.py` | 16 位 Ds 编译器——编译 MBR / stage2 / thunk16 | 21,110 B |

## 它们现在只用于三件事

1. **生成自举种子 T2.bin**
   `T0(mini.py) → T1 = mini.py(mcc10.ds) → T2 = T1(mcc10.ds)`
   （`verify_selfhost.py` 里验证 T2 == T3 固定点）

2. **验收脚本本身**
   `verify_mini.py`（17 用例，验证 mini.py 语义）
   `verify_mcc10.py` / `verify_selfhost.py` / `verify_mbr16.py`

3. **回退路径**
   `build_dsos.py --mini-kernel`（用 mini.py 编 12KB 内核，真机已验证）

## 它们**不**参与的部分（已证明）

- **默认产品构建**：`python build_dsos.py` 现在用 **T2** 编内核，
  已实测把 `compiler/mini.py` 移走仍能 BUILD: PASS。
- 内核编译、镜像生成、刷盘脚本：都不依赖它们。

## 迁移计划（可选，不影响功能）

当前 `compiler/mini.py` 与 `compiler/mini16.py` 仍是脚本导入的规范位置，
`bootstrap/` 里是本轮建立的副本。要彻底"删除"：

1. 让所有导入 mini/mini16 的脚本改为
   `sys.path.insert(0, HERE.parent / "compiler" / "bootstrap")`
2. 确认 `verify_mini / verify_mcc10 / verify_selfhost / verify_mbr16`
   全部 PASS
3. 删除 `compiler/mini.py` 与 `compiler/mini16.py`

## 设计原则

```
产品链（内核 → 镜像 → 刷盘）：100% Ds 工具链
自举种子（一次性，可离线审计）：Python
—— 这是标准的 trusting-trust 自举模型
   （和 GCC / Rust 的 bootstrap 编译链同一思路）
```
