"""compiler/mini.py — 转发壳：真正的实现已归位到 bootstrap/mini.py（自举种子）

保留此文件仅为兼容既有脚本的 `from mini import compile_source` 写法。
**产品构建路径不使用它**（build_dsos.py 默认用 T2.bin 编译内核）。

实现位于：compiler/bootstrap/mini.py（33,098 字节，可离线审计）
"""
import importlib.util as _il
import pathlib as _pl
import sys as _sys

_SEED = _pl.Path(__file__).resolve().parent / "bootstrap" / "mini.py"
if not _SEED.is_file():
    raise ImportError(f"缺少自举种子: {_SEED}")

_spec = _il.spec_from_file_location("_mini_seed", str(_SEED))
_mod = _il.module_from_spec(_spec)
_sys.modules["_mini_seed"] = _mod
_spec.loader.exec_module(_mod)

# 把种子的公开符号转发进本模块
for _name in dir(_mod):
    if not _name.startswith("__"):
        globals()[_name] = getattr(_mod, _name)
