"""dsos-os/ds/ui_vbe_stage2_v2.py — 修复版 VBE 高分辨率 stage2 + 新引导链（v2）

背景：上一版 VBE stage2（ui_vbe_stage2.py → bootchain_big4.bin）在 QEMU 全过，但真机黑屏。
真机诊断（ui_vbe_diag.py）定位到的可疑点，本版逐个修掉：
  1) **旧代码 int 10h 4F01 前没把 ES 置 0**（QEMU SeaBIOS 模式表段=0 才没暴露；
     真机模式表段通常非 0 → 模式信息写进 ROM、读回全 0 → 选不到模式）
     → 本版每次 4F01 都 push es / xor ax,ax / mov es,ax
  2) **帧缓冲用 1GB 大页（PDPTE.PS=1）**：很多 CPU（QEMU CPUID 1G=0，真机 Westmere 也常为 0）
     不支持 1GB 页 → 一开分页就 #PF/#GP → triple fault → 黑屏
     → 本版改用 **2MB 页**（PSE，x86-64 必备），单独分配一个 PD 页（0x100000）挂到
       PML4→PDPT 对应 1GB 槽；按 fb 实际大小映射 1..8 个 2MB 页；fb < 1GB 直接回退
  3) **设完模式再 4F01 取 fb**：部分 BIOS 设模式后 4F01 行为不可靠
     → 本版在 4F02 之前就把 PhysBasePtr/pitch/w/h/bpp 读出来存好
  4) 分辨率优先级：1024x768x32 > 800x600x32 > 640x480x32 > （失败）回退 mode 13h
     只接受 32bpp 线性帧缓冲（内核绘制路径只有 32bpp/8bpp 两条）；16bpp 不启用，
     宁可回退到**真机已验证可用的 mode 13h**
  5) 任何一步失败（4F00/4F01/4F02/页表可行性）→ 参数块 flag=0，内核自动回退 mode 13h
  6) 保留：2MB..16MB 恒等映射（后台缓冲在 4MiB 堆上）

产物：
  ds/stage2_vbe_v2.bin      修复版 stage2（4096 B 槽位）
  ds/bootchain_vbe_v2.bin   修复版引导链（MBR = 当前真机可用的 bootchain_big3 原样）

内存约定（内核 video_init 读，与 v1 相同）：
  0x5A00 flag=1 / 0x5A04 fb / 0x5A08 w / 0x5A0C h / 0x5A10 pitch / 0x5A14 bpp / 0x5A18 mode

用法：
  python ui_vbe_stage2_v2.py            # 生成 stage2 + bootchain
  python ui_vbe_stage2_v2.py --qemu     # QEMU 里跑一遍（进 GUI、检查分辨率/帧缓冲/像素）
只打印 ASCII。
"""
import argparse
import hashlib
import pathlib
import struct
import subprocess
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
TEMPLATE = HERE / "bootchain_big3.bin"       # 真机可用引导链（MBR 原样沿用）
OUT_STAGE2 = HERE / "stage2_vbe_v2.bin"
OUT_BOOTCHAIN = HERE / "bootchain_vbe_v2.bin"

S2_BASE = 0x8000
OFF_TRAMP = 0x200
OFF_VBE = 0x220
OFF_MAP32 = 0x430        # 必须避开冻结 stage2 的 GDT（0x400..0x42D）
KERNEL_OFF = 4608
IMG_SIZE = 11534336
MAP_PD_PAGE = 0x100000   # 额外 PD 页（PML4→PDPT[fb>>30]），避开内核/堆/日志环

# 参数块
P_FLAG, P_FB, P_W, P_H, P_PITCH, P_BPP, P_MODE = (
    0x5A00, 0x5A04, 0x5A08, 0x5A0C, 0x5A10, 0x5A14, 0x5A18)
VBE_INFO = 0x6000
MODE_INFO = 0x6200
SLOT_1024, SLOT_800, SLOT_640 = 0x6330, 0x6332, 0x6334


class Asm16:
    """16 位实模式汇编发射器（也用于 32 位 map 代码，指令按字节手写）。"""

    def __init__(self, base):
        self.base = base
        self.b = bytearray()
        self.labels = {}
        self.fix = []

    def e(self, *bs):
        for x in bs:
            self.b += x

    def label(self, name):
        self.labels[name] = self.base + len(self.b)

    def j(self, op, label):                  # rel8
        pos = len(self.b)
        self.e(op, b"\x00")
        self.fix.append((pos + len(op), label, "b"))

    def jn(self, op, label):                 # near jcc rel16
        pos = len(self.b)
        self.e(b"\x0f" + bytes([op[0] + 0x10]), b"\x00\x00")
        self.fix.append((pos + 2, label, "w"))

    def jmp(self, label):
        pos = len(self.b)
        self.e(b"\xe9", b"\x00\x00")
        self.fix.append((pos + 1, label, "w"))

    def call(self, label):
        pos = len(self.b)
        self.e(b"\xe8", b"\x00\x00")
        self.fix.append((pos + 1, label, "w"))

    def jmp32(self, label):                  # 32 位模式：E9 + rel32
        pos = len(self.b)
        self.e(b"\xe9", b"\x00\x00\x00\x00")
        self.fix.append((pos + 1, label, "d"))

    def jn32(self, op, label):               # 32 位模式：0F 8x + rel32
        pos = len(self.b)
        self.e(b"\x0f" + bytes([op[0] + 0x10]), b"\x00\x00\x00\x00")
        self.fix.append((pos + 2, label, "d"))

    def finish(self):
        for at, label, kind in self.fix:
            target = self.labels[label]
            if kind == "b":
                here = self.base + at + 1
                disp = target - here
                assert -128 <= disp <= 127, f"rel8 越界 {label} {disp}"
                self.b[at] = disp & 0xFF
            elif kind == "w":
                here = self.base + at + 2
                disp = target - here
                assert -32768 <= disp <= 32767, f"rel16 越界 {label} {disp}"
                self.b[at:at + 2] = struct.pack("<h", disp)
            else:                            # 'd'：rel32
                here = self.base + at + 4
                disp = target - here
                self.b[at:at + 4] = struct.pack("<i", disp)
        return bytes(self.b)


def build_vbe16(prefer640=False):
    """16 位实模式：VBE 探测 + 选 32bpp 最高可用分辨率 + 4F02 设模式 + 写参数块。"""
    a = Asm16(S2_BASE + OFF_VBE)

    def E(*ops):
        a.e(*[bytes([o]) for o in ops])

    def M_AX(v):            a.e(b"\xb8" + struct.pack("<H", v & 0xFFFF))
    def M_BX(v):            a.e(b"\xbb" + struct.pack("<H", v & 0xFFFF))
    def M_CX(v):            a.e(b"\xb9" + struct.pack("<H", v & 0xFFFF))
    def M_DI(v):            a.e(b"\xbf" + struct.pack("<H", v & 0xFFFF))
    def M_AX_MEM(x):        a.e(b"\xa1" + struct.pack("<H", x))
    def M_MEM_AX(x):        a.e(b"\xa3" + struct.pack("<H", x))
    def M_CX_MEM(x):        a.e(b"\x8b\x0e" + struct.pack("<H", x))
    def M_MEM_CX(x):        a.e(b"\x89\x0e" + struct.pack("<H", x))
    def M_SI_MEM(x):        a.e(b"\x8b\x36" + struct.pack("<H", x))
    def M_MEM16(x, v):      a.e(b"\xc7\x06" + struct.pack("<H", x) + struct.pack("<H", v & 0xFFFF))
    def M_DMEM32(x, v):     a.e(b"\x66\xc7\x06" + struct.pack("<H", x) + struct.pack("<I", v & 0xFFFFFFFF))
    def M_EAX(v):           a.e(b"\x66\xb8" + struct.pack("<I", v & 0xFFFFFFFF))
    def M_EAX_MEM(x):       a.e(b"\x66\xa1" + struct.pack("<H", x))
    def M_MEM_EAX(x):       a.e(b"\x66\xa3" + struct.pack("<H", x))
    def XOR_AX_AX():        a.e(b"\x31\xc0")
    def MOV_ES_AX():        a.e(b"\x8e\xc0")
    def MOV_DS_AX():        a.e(b"\x8e\xd8")
    def CMP_AX(v):          a.e(b"\x3d" + struct.pack("<H", v & 0xFFFF))
    def CMP_CX_FF():        a.e(b"\x83\xf9\xff")
    def CMP_BMEM8(x, v):    a.e(b"\x80\x3e" + struct.pack("<H", x) + bytes([v]))
    def AND_AX(v):          a.e(b"\x25" + struct.pack("<H", v & 0xFFFF))
    def TEST_CX_CX():       a.e(b"\x85\xc9")
    def TEST_AX_AX():       a.e(b"\x85\xc0")
    def OR_BX(v):           a.e(b"\x81\xcb" + struct.pack("<H", v & 0xFFFF))
    def ADD_SI(v):          a.e(b"\x83\xc6" + bytes([v]))
    def SHR_EAX(v):         a.e(b"\x66\xc1\xe8" + bytes([v]))
    def MOV_AX_CX():        a.e(b"\x89\xc8")
    def MOV_BX_CX():        a.e(b"\x89\xcb")
    def INT10():            a.e(b"\xcd\x10")
    def RET():              a.e(b"\xc3")

    def SET_DS0():          # push ax / xor ax,ax / mov ds,ax / pop ax
        E(0x50); XOR_AX_AX(); MOV_DS_AX(); E(0x58)

    def BIOS10():           # 包一层：BIOS 可能改 DS → 调用后恢复 DS=0（保留 AX）
        E(0x1e); INT10(); E(0x1f)       # push ds / int 10h / pop ds

    a.label("vbe")
    E(0xfb)                                     # sti
    M_DMEM32(P_FLAG, 0)                         # 默认失败
    M_DMEM32(VBE_INFO, 0x32454256)              # 'VBE2'
    M_AX(0x4F00); M_DI(VBE_INFO); BIOS10()
    SET_DS0()
    CMP_AX(0x004F); a.jn(b"\x75", "fail")
    # 模式表 far 指针
    M_SI_MEM(VBE_INFO + 0x0E)
    M_AX_MEM(VBE_INFO + 0x10); MOV_ES_AX()
    # 清三个候选槽
    M_MEM16(SLOT_1024, 0)
    M_MEM16(SLOT_800, 0)
    M_MEM16(SLOT_640, 0)
    a.label("scan")
    a.e(b"\x26\x8b\x0c")                        # mov cx,es:[si]
    CMP_CX_FF(); a.jn(b"\x74", "scan_done")
    ADD_SI(2)
    E(0x06, 0x56, 0x51)                         # push es / si / cx
    XOR_AX_AX(); MOV_ES_AX()
    M_AX(0x4F01); M_DI(MODE_INFO)
    BIOS10()
    E(0x59, 0x5e, 0x07)                         # pop cx / si / es（栈必须平衡）
    SET_DS0()
    CMP_AX(0x004F); a.jn(b"\x75", "scan")
    M_AX_MEM(MODE_INFO + 0); AND_AX(0x0091); CMP_AX(0x0091); a.jn(b"\x75", "scan")
    CMP_BMEM8(MODE_INFO + 25, 32); a.jn(b"\x75", "scan")
    # 1024x768x32 ?
    M_AX_MEM(MODE_INFO + 18); CMP_AX(1024); a.jn(b"\x75", "chk800")
    M_AX_MEM(MODE_INFO + 20); CMP_AX(768); a.jn(b"\x75", "chk800")
    M_MEM_CX(SLOT_1024); a.jmp("scan")
    a.label("chk800")
    M_AX_MEM(MODE_INFO + 18); CMP_AX(800); a.jn(b"\x75", "chk640")
    M_AX_MEM(MODE_INFO + 20); CMP_AX(600); a.jn(b"\x75", "chk640")
    M_MEM_CX(SLOT_800); a.jmp("scan")
    a.label("chk640")
    M_AX_MEM(MODE_INFO + 18); CMP_AX(640); a.jn(b"\x75", "scan")
    M_AX_MEM(MODE_INFO + 20); CMP_AX(480); a.jn(b"\x75", "scan")
    M_MEM_CX(SLOT_640)
    a.jmp("scan")
    a.label("scan_done")
    XOR_AX_AX(); MOV_ES_AX()
    # 选择：生产链 1024 > 800 > 640；测试链（--prefer640）640 > 800 > 1024
    if prefer640:
        M_CX_MEM(SLOT_640); TEST_CX_CX(); a.jn(b"\x75", "got")
        M_CX_MEM(SLOT_800); TEST_CX_CX(); a.jn(b"\x75", "got")
        M_CX_MEM(SLOT_1024); TEST_CX_CX(); a.jn(b"\x75", "got")
        a.jmp("fail")
    else:
        M_CX_MEM(SLOT_1024); TEST_CX_CX(); a.jn(b"\x75", "got")
        M_CX_MEM(SLOT_800); TEST_CX_CX(); a.jn(b"\x75", "got")
        M_CX_MEM(SLOT_640); TEST_CX_CX(); a.jn(b"\x75", "got")
        a.jmp("fail")
    a.label("got")
    # 取该模式信息（ES=0，模式号在 CX）
    XOR_AX_AX(); MOV_ES_AX()
    M_AX(0x4F01); M_DI(MODE_INFO)
    E(0x51)                                     # push cx
    BIOS10()
    E(0x59)                                     # pop cx
    SET_DS0()
    CMP_AX(0x004F); a.jn(b"\x75", "fail")
    # 帧缓冲必须 >= 1GB（页表只用 2MB 页映射 PDPT[>=1] 槽；低于 1GB 回退 mode13h 更安全）
    M_EAX_MEM(MODE_INFO + 40)
    a.e(b"\x66\x89\xc2")                         # mov edx,eax（32 位：保留 fb）
    SHR_EAX(30)
    TEST_AX_AX(); a.jn(b"\x74", "fail")
    # 写 fb 参数（edx 里是完整 32 位地址）
    a.e(b"\x66\x89\x16" + struct.pack("<H", P_FB))       # mov [0x5a04],edx
    M_AX_MEM(MODE_INFO + 18); M_MEM_AX(P_W)              # w（u16 → 低字，高字由清零保证）
    # w/h 用 dword 存：先清高字
    M_MEM16(P_W + 2, 0)
    M_MEM16(P_H + 2, 0)
    M_AX_MEM(MODE_INFO + 20); M_MEM_AX(P_H)
    M_MEM16(P_PITCH + 2, 0)
    M_AX_MEM(MODE_INFO + 16); M_MEM_AX(P_PITCH)
    M_MEM16(P_BPP + 2, 0)
    M_MEM16(P_BPP, 32)
    M_MEM16(P_MODE + 2, 0)
    MOV_AX_CX(); M_MEM_AX(P_MODE)
    # 设模式：AX=4F02, BX=mode|0x4000
    MOV_BX_CX(); OR_BX(0x4000)
    M_AX(0x4F02); BIOS10(); SET_DS0()
    CMP_AX(0x004F); a.jn(b"\x75", "fail")
    M_DMEM32(P_FLAG, 1)
    E(0xfa)                                     # cli
    RET()
    a.label("fail")
    M_DMEM32(P_FLAG, 0)
    E(0xfa)                                     # cli
    RET()
    return a.finish()


def build_map32():
    """32 位兼容模式（开分页前）：映射 2..16MB RAM + 帧缓冲（2MB 页）。"""
    a = Asm16(S2_BASE + OFF_MAP32)

    def E(*ops):
        a.e(*[bytes([o]) for o in ops])

    a.label("map32")
    # ---- 1) 2MB..16MB 恒等映射（后台缓冲/堆用）：PD[1..7] ----
    a.e(b"\xbf\x01\x00\x00\x00")                 # mov edi,1
    a.e(b"\xba\x83\x00\x20\x00")                 # mov edx,0x200083
    a.label("pdloop")
    a.e(b"\x89\x14\xfd\x00\x30\x00\x00")         # mov [0x3000+edi*8],edx
    a.e(b"\x81\xc2\x00\x00\x20\x00")             # add edx,0x200000
    a.e(b"\x83\xc7\x01")                         # add edi,1
    a.e(b"\x83\xff\x08")                         # cmp edi,8
    a.j(b"\x75", "pdloop")
    # ---- 2) 帧缓冲映射（只在 flag==1 时）----
    a.e(b"\xa1\x00\x5a\x00\x00")                 # mov eax,[0x5a00]
    a.e(b"\x83\xf8\x01")                         # cmp eax,1
    a.jn32(b"\x75", "done")
    a.e(b"\xa1\x04\x5a\x00\x00")                 # mov eax,[0x5a04]  fb
    a.e(b"\x89\xc3")                             # mov ebx,eax
    a.e(b"\xc1\xeb\x1e")                         # shr ebx,30       PDPT 索引（>=1）
    a.e(b"\xc1\xe3\x03")                         # shl ebx,3
    a.e(b"\xc7\x83\x00\x20\x00\x00")             # mov dword [ebx+0x2000], imm32
    a.e(struct.pack("<I", MAP_PD_PAGE | 0x03))
    # 清零额外 PD 页（0x100000，1024 个 dword）
    a.e(b"\xbf" + struct.pack("<I", MAP_PD_PAGE))    # mov edi,0x100000
    a.e(b"\x31\xc0")                             # xor eax,eax
    a.e(b"\xb9\x00\x04\x00\x00")                 # mov ecx,1024
    a.e(b"\xf3\xab")                             # rep stosd
    # 计算 fb 的 2MB 页基址 / PD 内索引
    a.e(b"\xa1\x04\x5a\x00\x00")                 # mov eax,[0x5a04]
    a.e(b"\x89\xc2")                             # mov edx,eax
    a.e(b"\x81\xe2\x00\x00\xe0\xff")             # and edx,0xFFE00000  base2m
    a.e(b"\x89\xc1")                             # mov ecx,eax
    a.e(b"\xc1\xe9\x15")                         # shr ecx,21
    a.e(b"\x81\xe1\xff\x01\x00\x00")             # and ecx,511
    # 需要的页数 = ((offset + pitch*h + 0x1FFFFF) >> 21)，上限 8
    a.e(b"\x8b\x35" + struct.pack("<I", P_PITCH))   # mov esi,[0x5a10]（32 位 disp32）
    a.e(b"\x8b\x1d" + struct.pack("<I", P_H))       # mov ebx,[0x5a0c]
    a.e(b"\x0f\xaf\xf3")                         # imul esi,ebx   pitch*h
    a.e(b"\x89\xc3")                             # mov ebx,eax
    a.e(b"\x81\xe3\xff\xff\x1f\x00")             # and ebx,0x1FFFFF offset
    a.e(b"\x01\xde")                             # add esi,ebx
    a.e(b"\x81\xc6\xff\xff\x1f\x00")             # add esi,0x1FFFFF
    a.e(b"\xc1\xee\x15")                         # shr esi,21
    a.e(b"\x83\xfe\x00")                         # cmp esi,0
    a.jn32(b"\x74", "done")                         # 0 页？不该发生
    a.e(b"\x83\xfe\x08")                         # cmp esi,8
    a.j(b"\x72", "pages_ok")
    a.e(b"\xbe\x08\x00\x00\x00")                 # mov esi,8
    a.label("pages_ok")
    # 映射循环：PD_extra[ecx+i] = (base2m + i*2MB) | 0x9B
    a.e(b"\xbf" + struct.pack("<I", MAP_PD_PAGE))    # mov edi,0x100000
    a.e(b"\x31\xdb")                             # xor ebx,ebx
    a.label("maploop")
    a.e(b"\x39\xf3")                             # cmp ebx,esi
    a.jn32(b"\x73", "done")
    a.e(b"\x89\xd0")                             # mov eax,edx
    a.e(b"\x89\xdd")                             # mov ebp,ebx
    a.e(b"\xc1\xe5\x15")                         # shl ebp,21
    a.e(b"\x01\xe8")                             # add eax,ebp
    a.e(b"\x0d\x9b\x00\x00\x00")                 # or eax,0x9B（P|RW|PWT|PCD|PS）
    a.e(b"\x89\xdd")                             # mov ebp,ebx（i）
    a.e(b"\x01\xcd")                             # add ebp,ecx（PD 索引+i）
    a.e(b"\x89\x04\xef")                         # mov [edi+ebp*8],eax（PD 表项 8 字节）
    a.e(b"\x43")                                 # inc ebx
    a.jmp32("maploop")
    a.label("done")
    a.e(b"\xb8\x00\x10\x00\x00")                 # mov eax,0x1000（供原流程 mov cr3,eax）
    a.e(b"\xc3")                                 # ret
    return a.finish()


def build_stage2(prefer640=False):
    tmpl = (TEMPLATE.read_bytes())[512:512 + 4096]
    assert tmpl[0:18] == bytes.fromhex(
        "fa31c08ed88ec08ed0bc007ce4920c02e692"), "模板 stage2 入口字节不符"
    assert tmpl[0x400:0x42E] != b"\x00" * 46, "模板 GDT 缺失"
    s2 = bytearray(tmpl)

    vbe = build_vbe16(prefer640)
    if OFF_VBE + len(vbe) > 0x400:
        raise SystemExit(f"FAIL: VBE16 {len(vbe)} B 超界（限 {0x400 - OFF_VBE}）")
    s2[OFF_VBE:OFF_VBE + len(vbe)] = vbe

    mp = build_map32()
    if OFF_MAP32 + len(mp) > 0x1000:
        raise SystemExit(f"FAIL: map32 {len(mp)} B 超界")
    s2[OFF_MAP32:OFF_MAP32 + len(mp)] = mp

    # trampoline：0x200 处重放入口前置 + A20 + call vbe → 跳回冻结流程 0x800C
    tr = bytearray()
    tr += bytes.fromhex("fa")                    # cli
    tr += bytes.fromhex("31c0")                  # xor ax,ax
    tr += bytes.fromhex("8ed8")                  # mov ds,ax
    tr += bytes.fromhex("8ec0")                  # mov es,ax
    tr += bytes.fromhex("8ed0")                  # mov ss,ax
    tr += bytes.fromhex("bc007c")                # mov sp,0x7c00
    tr += bytes.fromhex("fc")                    # cld
    tr += bytes.fromhex("e4920c02e692")          # A20 fast
    call_pos = len(tr)
    tr += b"\xe8\x00\x00"
    jmp_pos = len(tr)
    tr += b"\xe9\x00\x00"
    tr_target = S2_BASE + OFF_TRAMP
    struct.pack_into("<h", tr, call_pos + 1,
                     (S2_BASE + OFF_VBE) - (tr_target + call_pos + 3))
    struct.pack_into("<h", tr, jmp_pos + 1,
                     (S2_BASE + 0x0C) - (tr_target + jmp_pos + 3))
    if OFF_TRAMP + len(tr) > OFF_VBE:
        raise SystemExit("FAIL: trampoline 超界")
    s2[OFF_TRAMP:OFF_TRAMP + len(tr)] = tr

    # 入口 jmp 0x8200
    rel = (S2_BASE + OFF_TRAMP) - (S2_BASE + 3)
    s2[0:3] = b"\xe9" + struct.pack("<h", rel)

    # 32 位流程里 mov eax,0x1000 换成 call map32（与原 VBE 版一致）
    assert s2[0x62:0x67] == bytes.fromhex("b800100000"), "PML4 装载点不符"
    s2[0x62:0x67] = b"\xe8" + struct.pack("<i", (S2_BASE + OFF_MAP32) - (S2_BASE + 0x62 + 5))
    return bytes(s2)


def build_bootchain(prefer640=False):
    boot = bytearray(TEMPLATE.read_bytes())
    boot[512:512 + 4096] = build_stage2(prefer640)
    return bytes(boot)


def qemu_check(bootchain_name="bootchain_vbe_v2.bin", port=4994):
    """用产品内核（kernel_nostr.t2.bin，若有）或 mini 编译内核做端到端 QEMU 检查。"""
    import socket
    from PIL import Image
    qemu = r"C:\Program Files\qemu\qemu-system-x86_64.exe"
    if not pathlib.Path(qemu).exists():
        print("QEMU not found, skip")
        return 0
    kern_p = HERE / "kernel_nostr.t2.bin"
    if kern_p.is_file():
        kern = kern_p.read_bytes()
        print(f"kernel: {kern_p.name} {len(kern)} B")
    else:
        sys.path.insert(0, str(HERE.parent / "compiler"))
        from mini import compile_source
        kern = compile_source((HERE / "kernel.ds").read_text(encoding="utf-8"), target="bare")
        print(f"kernel: mini compile {len(kern)} B")
    boot = (HERE / bootchain_name).read_bytes()
    img = bytearray(IMG_SIZE)
    img[0:KERNEL_OFF] = boot
    img[KERNEL_OFF:KERNEL_OFF + len(kern)] = kern
    name = "_vbe_v2.img"
    (HERE / name).write_bytes(bytes(img))

    lf = open(HERE / "_vbe_v2_qemu.log", "wb")
    proc = subprocess.Popen(
        [qemu, "-drive", f"format=raw,file={name},if=ide", "-m", "256",
         "-display", "none", "-no-reboot",
         "-monitor", f"tcp:127.0.0.1:{port},server,nowait"],
        cwd=str(HERE), stdout=lf, stderr=subprocess.STDOUT)
    s = None
    for _ in range(60):
        time.sleep(0.25)
        try:
            s = socket.create_connection(("127.0.0.1", port), timeout=8)
            break
        except OSError:
            continue
    if s is None:
        proc.kill()
        raise SystemExit("cannot connect monitor")
    s.settimeout(0.3)

    def drain(idle=0.5):
        buf, last = b"", time.time()
        while time.time() - last < idle:
            try:
                ch = s.recv(65536)
                if not ch:
                    break
                buf += ch
                last = time.time()
            except socket.timeout:
                break
        return buf

    def cmd(c, idle=0.5):
        s.sendall((c + "\n").encode())
        time.sleep(0.2)
        return drain(idle)

    def save(addr, size, fn):
        p = HERE / fn
        if p.exists():
            p.unlink()
        cmd(f"pmemsave {addr:#x} {size} {fn}", 0.6)
        for _ in range(40):
            if p.exists() and p.stat().st_size == size:
                return p.read_bytes()
            time.sleep(0.05)
        raise RuntimeError("save fail " + fn)

    results = []

    def chk(name, cond, detail=""):
        results.append(bool(cond))
        print(f"[{'PASS' if cond else 'FAIL'}] {name} {detail}")

    try:
        time.sleep(7.0)
        pm = save(P_FLAG, 32, "_vbe_v2_params.bin")
        flag, fb, w, h, pitch, bpp = struct.unpack_from("<6I", pm, 0)
        print(f"params: flag={flag} fb={fb:#x} {w}x{h} pitch={pitch} bpp={bpp}")
        chk("VBE flag=1", flag == 1, f"flag={flag}")
        chk("分辨率 32bpp 且 >=640x480", (w >= 640 and h >= 480 and bpp == 32),
            f"{w}x{h}x{bpp}")
        chk("优先级：1024x768 可用则应选它", (w, h) == (1024, 768), f"{w}x{h}")
        chk("帧缓冲物理地址 >= 1GB", fb >= 0x40000000, f"fb={fb:#x}")
        # 内核自动进 GUI（VBE 路径）：等一会再看 gui_active
        time.sleep(3.0)
        st = save(0x5B00, 0x500, "_vbe_v2_state.bin")
        gui = struct.unpack_from("<i", st, 0x5C20 - 0x5B00)[0]
        chk("内核自动进入 GUI（gui_active=1）", gui == 1, f"gui_active={gui}")
        if w and h:
            lfb = save(fb, pitch * h, "_vbe_v2_lfb.bin")
            px = lambda x, y: (lfb[y * pitch + x * 4 + 2],
                               lfb[y * pitch + x * 4 + 1],
                               lfb[y * pitch + x * 4])
            chk("LFB 尺寸正确", len(lfb) == pitch * h, f"{len(lfb)}")
            chk("桌面蓝底像素", px(w - 20, h - 20) == (0, 0, 170),
                f"{px(w - 20, h - 20)}")
            chk("菜单栏灰底像素", px(w // 2, 10) == (170, 170, 170),
                f"{px(w // 2, 10)}")
            lit = sum(1 for y in range(0, 200, 4) for x in range(0, min(w, 640), 4)
                      if px(x, y) != (0, 0, 0))
            chk("屏幕上已有绘制内容", lit > 100, f"lit={lit}")
            Image.frombytes("RGB", (w, h), bytes(
                v for i in range(0, len(lfb), 4)
                for v in (lfb[i + 2], lfb[i + 1], lfb[i]))).save(HERE / "_vbe_v2_gui.png")
            print(f"shot -> _vbe_v2_gui.png ({w}x{h})")
    finally:
        try:
            s.close()
        except OSError:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        lf.close()
    ok = all(results)
    print("RESULT:", "PASS" if ok else "FAIL", f"({sum(results)}/{len(results)})")
    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--qemu", action="store_true")
    ap.add_argument("--prefer640", action="store_true",
                    help="测试链：640x480x32 优先（给 640 基准坐标的旧验证脚本用）")
    args = ap.parse_args()
    s2 = build_stage2(args.prefer640)
    OUT_STAGE2.write_bytes(s2)
    print(f"[stage2] v2 {len(s2)} B -> {OUT_STAGE2.name}")
    boot = build_bootchain(args.prefer640)
    out_name = OUT_BOOTCHAIN
    if args.prefer640:
        out_name = HERE / "bootchain_vbe_v2_640.bin"
        (HERE / "stage2_vbe_v2_640.bin").write_bytes(s2)
    out_name.write_bytes(boot)
    print(f"[bootchain] {out_name.name} 4608 B（MBR = {TEMPLATE.name} 原样，"
          f"sha256={hashlib.sha256(TEMPLATE.read_bytes()).hexdigest()[:16]}…）")
    if args.qemu:
        return qemu_check()
    return 0


if __name__ == "__main__":
    sys.exit(main())
