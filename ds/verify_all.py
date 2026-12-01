"""dsos-os/ds/verify_all.py — 统一验收入口（一键跑全部验收 + 汇总表）

为什么需要它：DsOS 的验收脚本散落在 compiler/ 与 ds/ 两个目录（11+ 个），
刷盘前要逐个跑、逐个看输出，很容易漏。本脚本把它们串成一条命令：

    cd dsos-os/ds
    python verify_all.py            # 跑全部（约 3~6 分钟）
    python verify_all.py --fast     # 跳过 QEMU 类（约 1~2 分钟）
    python verify_all.py --list     # 只看清单
    python verify_all.py --json out.json --keep-logs

输出：
  · 每个套件的 PASS/FAIL/SKIP/TIMEOUT + 耗时
  · 工作区快照（kernel.ds / kernel_nostr.ds / T2.bin / 镜像 的大小+sha256），
    便于解释「这次 FAIL 是否因为别的 agent 正在改文件」
  · 失败套件的日志尾部（完整日志在 ds/_verify_all_logs/<name>.log）
  · 汇总表；任一 FAIL / TIMEOUT 返回非 0

约定：
  · 只读验收：本脚本不修改任何源码/镜像（QEMU 套件自己负责临时文件）。
  · 子进程用当前 Python（sys.executable），环境强制 PYTHONIOENCODING=utf-8。
  · 某个套件依赖的输入缺失时 → SKIP（并打印原因）；--strict-skips 可把 SKIP 当失败。
  · verify_savelog.py 暂不纳入：热复位落盘方案已被证伪（见 ds/SAVELOG_HARDENING.md），
    等长模式→实模式 trampoline 落地后再加回来。
"""
import argparse
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent          # dsos-os/ds
COMP = HERE.parent / "compiler"                          # dsos-os/compiler
LOG_DIR = HERE / "_verify_all_logs"

PY = sys.executable

# ---------------------------------------------------------------------------
# 套件清单（顺序 = 执行顺序：便宜/关键的先跑，失败的早点暴露）
#   name     汇总表里的名字
#   script   相对 dsos-os/ds 的路径（../compiler/... 也行）
#   cwd      子进程工作目录
#   args     额外参数
#   timeout  秒
#   requires 依赖的输入文件（缺失 → SKIP）
#   note     打印在清单/失败时的提示
# ---------------------------------------------------------------------------
SUITES = [
    dict(name="check_precedence", script=COMP / "check_precedence.py",
         cwd=COMP, args=["../ds/kernel.ds", "../ds/kernel_nostr.ds"],
         timeout=60, requires=[HERE / "kernel.ds"],
         note="mcc10 无运算符优先级：无括号复合表达式会算错（clear() 类 bug）"),
    dict(name="mbr_capacity", script=HERE / "check_mbr_capacity.py",
         cwd=HERE, args=[], timeout=60, requires=[],
         note="MBR 读盘容量 vs 内核大小余量（<2000 B 警告）"),
    dict(name="verify_mini", script=COMP / "verify_mini.py",
         cwd=COMP, args=[], timeout=120, requires=[], note="mini.py 后端 18 用例"),
    dict(name="golden_builtins", script=COMP / "golden_builtins.py",
         cwd=COMP, args=[], timeout=180, requires=[COMP / "T2.bin"],
         note="20 个内建 codegen 字节级 golden（mini.py vs T2）"),
    dict(name="verify_mcc10", script=COMP / "verify_mcc10.py",
         cwd=COMP, args=[], timeout=420,
         requires=[COMP / "mcc10.ds"], note="T1 编译内建 + 字节级回归"),
    dict(name="verify_selfhost", script=COMP / "verify_selfhost.py",
         cwd=COMP, args=[], timeout=600,
         requires=[COMP / "mcc10.ds"], note="自举固定点 T2 == T3"),
    dict(name="verify_shift_capacity", script=COMP / "verify_shift_capacity.py",
         cwd=COMP, args=[], timeout=1500,
         requires=[COMP / "T2.bin", COMP / "mcc10.ds"],
         note="T2.bin 新鲜度 + << / >> + 192KiB emit 容量"),
    dict(name="verify_out8_ports", script=COMP / "verify_out8_ports.py",
         cwd=COMP, args=[], timeout=420,
         requires=[HERE / "kernel_nostr.ds"],
         note="T2 内核 out8 端口写（out8 参数顺序事故回归）"),
    dict(name="verify_t2_kernel_bootlog", script=COMP / "verify_t2_kernel_bootlog.py",
         cwd=COMP, args=[], timeout=420,
         requires=[HERE / "kernel_nostr.ds"],
         note="T2 内核启动日志 + clear() 清屏回归"),
    dict(name="verify_dsos", script=HERE / "verify_dsos.py",
         cwd=HERE, args=[], timeout=180,
         requires=[HERE / "kernel.ds"], note="mini.py 内核 25 项功能（unicorn）"),
    dict(name="verify_qemu_boot", script=HERE / "verify_qemu_boot.py",
         cwd=HERE, args=[], timeout=180, requires=[HERE / "dsos-ds.img"],
         note="QEMU 真机级整链启动 + 内核槽逐字节载入"),
    dict(name="verify_gui_qemu", script=HERE / "verify_gui_qemu.py",
         cwd=HERE, args=[], timeout=420,
         requires=[HERE / "kernel.ds"], note="QEMU GUI 42 项（鼠标/控件/重绘）"),
    dict(name="verify_font", script=HERE / "verify_font.py",
         cwd=HERE, args=[], timeout=420,
         requires=[HERE / "dsos-ds.img", HERE / "font8x8_ascii.bin"],
         note="内嵌 8x8 字体逐像素 + BIOS 字体清零对照"),
]

SNAPSHOT_FILES = [
    HERE / "kernel.ds",
    HERE / "kernel_nostr.ds",
    COMP / "mcc10.ds",
    COMP / "T2.bin",
    HERE / "dsos-ds.img",
    HERE / "bootchain_big3.bin",
]

STATUS_ORDER = {"FAIL": 0, "TIMEOUT": 1, "SKIP": 2, "PASS": 3}


def file_sha256(path):
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    except OSError:
        return "MISSING"


def snapshot_dict():
    snap = {}
    for p in SNAPSHOT_FILES:
        if p.exists():
            st = p.stat()
            snap[p.name] = {"size": st.st_size, "sha256": file_sha256(p),
                            "mtime": time.strftime("%H:%M:%S",
                                                   time.localtime(st.st_mtime))}
        else:
            snap[p.name] = {"size": None, "sha256": "MISSING", "mtime": "-"}
    return snap


def print_snapshot(snap):
    print("工作区快照（解释并发改动导致的临时 FAIL）：")
    for name, s in snap.items():
        if s["size"] is None:
            print(f"  {name:<20} MISSING")
        else:
            print(f"  {name:<20} {s['size']:>8} B  sha256={s['sha256']}…  "
                  f"mtime={s['mtime']}")
    print()


def run_suite(suite, log_dir, show_tail=30):
    name = suite["name"]
    script = pathlib.Path(suite["script"])
    if not script.exists():
        return dict(name=name, status="FAIL", seconds=0.0, exit=-1,
                    log="", reason=f"脚本不存在: {script}", note=suite["note"])
    missing = [p for p in suite["requires"] if not pathlib.Path(p).exists()]
    if missing:
        return dict(name=name, status="SKIP", seconds=0.0, exit=None,
                    log="", reason="缺少输入: " + ", ".join(p.name for p in missing),
                    note=suite["note"])

    log_dir.mkdir(exist_ok=True)
    log_path = log_dir / f"{name}.log"
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    cmd = [PY, str(script)] + [str(a) for a in suite.get("args", [])]
    t0 = time.time()
    status, reason, tail = "PASS", "", ""
    try:
        with open(log_path, "wb") as lf:
            proc = subprocess.run(cmd, cwd=str(suite["cwd"]), env=env,
                                  stdout=lf, stderr=subprocess.STDOUT,
                                  timeout=suite["timeout"])
        seconds = time.time() - t0
        if proc.returncode != 0:
            status = "FAIL"
            reason = f"exit={proc.returncode}"
    except subprocess.TimeoutExpired:
        seconds = time.time() - t0
        status, reason = "TIMEOUT", f"> {suite['timeout']}s"
    log_text = ""
    try:
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
        tail = "\n".join(log_text.splitlines()[-show_tail:])
    except OSError:
        pass
    return dict(name=name, status=status, seconds=seconds,
                exit=None if status == "TIMEOUT" else (
                    proc.returncode if status in ("PASS", "FAIL") else None),
                log=str(log_path), tail=tail, reason=reason, note=suite["note"])


def print_summary(results, elapsed):
    print("\n" + "=" * 78)
    print("验收汇总")
    print("=" * 78)
    print(f"{'状态':<8}{'套件':<26}{'耗时':>9}  说明")
    for r in sorted(results, key=lambda x: STATUS_ORDER.get(x["status"], 9)):
        dur = f"{r['seconds']:6.1f}s" if r["seconds"] else "     -"
        extra = r.get("reason") or r.get("note") or ""
        print(f"{r['status']:<8}{r['name']:<26}{dur:>9}  {extra}")
    n_fail = sum(1 for r in results if r["status"] in ("FAIL", "TIMEOUT"))
    n_skip = sum(1 for r in results if r["status"] == "SKIP")
    n_pass = sum(1 for r in results if r["status"] == "PASS")
    print("-" * 78)
    print(f"PASS {n_pass} / FAIL {n_fail} / SKIP {n_skip} / 共 {len(results)}"
          f"   总耗时 {elapsed:.1f}s")
    if n_fail:
        print("\n失败套件日志尾部：")
        for r in results:
            if r["status"] in ("FAIL", "TIMEOUT"):
                print(f"\n----- {r['name']} ({r['status']} {r.get('reason', '')}) -----")
                print(r.get("tail") or "（无日志）")
                if r.get("log"):
                    print(f"完整日志: {r['log']}")
    print()
    print("RESULT:", "PASS" if n_fail == 0 else "FAIL")
    return 0 if n_fail == 0 else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description="DsOS 统一验收入口")
    ap.add_argument("--list", action="store_true", help="只列出套件，不执行")
    ap.add_argument("--filter", default="", help="只跑名字包含该子串的套件")
    ap.add_argument("--fast", action="store_true", help="跳过 QEMU 类套件")
    ap.add_argument("--json", default="", help="把结果写到 JSON 文件")
    ap.add_argument("--keep-logs", action="store_true", help="保留全部日志（默认也保留，仅用于兼容）")
    ap.add_argument("--strict-skips", action="store_true", help="把 SKIP 也算失败")
    ap.add_argument("--fail-fast", action="store_true", help="首个 FAIL 就停止")
    ap.add_argument("--tail", type=int, default=30, help="失败时打印日志尾部行数")
    args = ap.parse_args(argv)

    suites = SUITES
    if args.fast:
        qemu_names = {"verify_qemu_boot", "verify_gui_qemu", "verify_font"}
        suites = [s for s in suites if s["name"] not in qemu_names]
    if args.filter:
        suites = [s for s in suites if args.filter in s["name"]]
    if not suites:
        print("没有匹配的套件（--filter/--fast 过滤后为空）")
        return 2

    if args.list:
        print(f"{'套件':<26}{'超时':>7}  脚本 / 说明")
        for s in suites:
            rel = pathlib.Path(s["script"]).relative_to(HERE.parent)
            print(f"{s['name']:<26}{s['timeout']:>6}s  {rel}")
            print(f"{'':<26}         {s['note']}")
        return 0

    print(f"Python: {PY}")
    print(f"工作目录: {HERE}")
    print(f"套件数: {len(suites)}\n")
    start_snap = snapshot_dict()
    print_snapshot(start_snap)

    results = []
    t0 = time.time()
    for k, suite in enumerate(suites, 1):
        print(f"[{k}/{len(suites)}] {suite['name']} …", end="", flush=True)
        r = run_suite(suite, LOG_DIR, show_tail=args.tail)
        results.append(r)
        extra = f" ({r['reason']})" if r.get("reason") else ""
        print(f" {r['status']}  {r['seconds']:.1f}s{extra}")
        if args.fail_fast and r["status"] in ("FAIL", "TIMEOUT"):
            print("--fail-fast：停止")
            break
    elapsed = time.time() - t0

    # 运行期间工作区是否被并发 agent 改过（解释临时 FAIL 的关键信息）
    end_snap = snapshot_dict()
    changed = [name for name in start_snap if start_snap[name] != end_snap[name]]
    if changed:
        print("\n[注意] 本次运行期间下列文件被修改过（并发 agent），"
              "相关套件的 FAIL 可能只是暂时状态：")
        for name in changed:
            a, b = start_snap[name], end_snap[name]
            print(f"  {name:<20} {a['sha256']}…({a['size']}B) → "
                  f"{b['sha256']}…({b['size']}B)")

    if args.json:
        out = pathlib.Path(args.json)
        out.write_text(json.dumps(
            {"python": PY,
             "snapshot_start": start_snap,
             "snapshot_end": end_snap,
             "changed_during_run": changed,
             "elapsed_s": round(elapsed, 2),
             "results": [{k: v for k, v in r.items() if k != "tail"}
                         for r in results]},
            ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nJSON 结果: {out}")

    rc = print_summary(results, elapsed)
    if changed and any(r["status"] in ("FAIL", "TIMEOUT") for r in results):
        print("[提示] 上述 FAIL 可能由本次运行期间的文件改动引起"
              "（见上方被修改文件列表），并发工作收敛后请重跑 verify_all。")
    if args.strict_skips and any(r["status"] == "SKIP" for r in results):
        print("--strict-skips：存在 SKIP → FAIL")
        return 1
    return rc


if __name__ == "__main__":
    sys.exit(main())
