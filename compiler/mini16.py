"""compiler/mini16.py — 转发壳：真正的实现已归位到 bootstrap/mini16.py（自举种子）

保留此文件仅为兼容既有脚本的 `from mini16 import compile_source as compile16` 写法。
实现位于：compiler/bootstrap/mini16.py（21,110 字节，可离线审计）
"""
import importlib.util as _il
import pathlib as _pl
import sys as _sys

_SEED = _pl.Path(__file__).resolve().parent / "bootstrap" / "mini16.py"
if not _SEED.is_file():
    raise ImportError(f"缺少自举种子: {_SEED}")

_spec = _il.spec_from_file_location("_mini16_seed", str(_SEED))
_mod = _il.module_from_spec(_spec)
_sys.modules["_mini16_seed"] = _mod
_spec.loader.exec_module(_mod)

for _name in dir(_mod):
    if not _name.startswith("__"):
        globals()[_name] = getattr(_mod, _name)
