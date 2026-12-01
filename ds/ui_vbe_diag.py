"""dsos-os/ds/ui_vbe_diag.py — VBE 真机诊断版 v2（三张照片定位黑屏原因）

背景：VBE 高分辨率版在 QEMU 全过、真机黑屏；mode 13h 版真机可用。为了拿到真机数据，
本脚本生成**诊断版 stage2**：MBR 完全复用真机可用的 bootchain_big3.bin（一个字节不改），
stage2 只做 VBE 查询/打印/停机（不设模式、不进保护模式、不跳内核）。

三张照片（由按键推进）：
  照片 1（开机后不按键，文本 80x25）：
      4F00 返回值 / VbeVersion / TotalMem / VideoModePtr(seg:off)
      CPUID：1G 大页支持(1G=) / PSE / PAE / cpu1 原始值
      所有"图形+线性帧缓冲"模式清单：模式号/分辨率/bpp/attr/PhysBasePtr/pitch
      按优先级 1024x768x32 > 800x600x32 > 640x480x32 选中的模式（SEL 行）
  任意键 → 照片 2（文本 80x25，多分辨率实测，一张照片看哪档可用）：
      依次对 1024 / 800 / 640 三档真调 int 10h 4F02（set=4F02返回值）
      → 4F03 查实际 CurMode → 恢复文本模式后统一打印：
        "TRY n mode=0x.... set=0x.... cur=0x....  OK/FAIL"
        "  WxH bpp=32 fb=0x........ p=...."
  按 G → 照片 3（VGA mode 13h，8x8 字模 2 倍放大 = 16x16 大字）：
      用大字重画关键结论（1G/PSE/PAE、VBE 版本、SEL、三档 set 结果），手机极易拍清；
      按任意键回文本模式，按 R 重启。
  任何阶段按 R = int 19h 重启，不用拔电。

产物：
  ds/stage2_vbe_diag.bin      诊断版 stage2（4096 B 槽位）
  ds/bootchain_vbe_diag.bin   诊断版引导链（MBR 同 bootchain_big3.bin）
  ds/dsos-vbe-diag.img        （--image 时）可直接刷的诊断镜像

用法：
  python ui_vbe_diag.py                            # 生成 stage2/bootchain
  python ui_vbe_diag.py --qemu                     # 生成并在 QEMU 里跑一遍抓 3 张图
  python ui_vbe_diag.py --image dsos-ds.img --qemu # 生成可刷镜像并在 QEMU 验证
自检：ui_diag_emu.py（文本阶段）+ ui_diag_big_check.py（mode 13h 大字阶段，渲染 PNG）。
只打印 ASCII。
"""
import argparse
import hashlib
import pathlib
import struct
import sys

HERE = pathlib.Path(__file__).resolve().parent
TEMPLATE = HERE / "bootchain_big3.bin"      # 真机可用引导链（MBR + 冻结 stage2）
OUT_STAGE2 = HERE / "stage2_vbe_diag.bin"
OUT_BOOTCHAIN = HERE / "bootchain_vbe_diag.bin"
OUT_IMAGE = HERE / "dsos-vbe-diag.img"

S2_BASE = 0x8000
OFF_TRAMP = 0x200
OFF_CODE = 0x220
OFF_STR = 0xC00
KERNEL_OFF = 4608
IMG_SIZE = 11534336


class Asm16:
    def __init__(self, base):
        self.base = base
        self.b = bytearray()
        self.labels = {}
        self.fix = []          # (pos, label, kind) kind: 'b' rel8, 'w' rel16, 'a' abs16

    def e(self, *bs):
        for x in bs:
            self.b += x

    def label(self, name):
        self.labels[name] = self.base + len(self.b)

    def j(self, op, label):
        pos = len(self.b)
        self.e(op, b"\x00")
        self.fix.append((pos + len(op), label, "b"))

    def jn(self, op, label):
        """near 条件跳转：单字节 jcc(0x70..0x7F) → 0F 8x + rel16。"""
        code = op[0] + 0x10
        pos = len(self.b)
        self.e(b"\x0f" + bytes([code]), b"\x00\x00")
        self.fix.append((pos + 2, label, "w"))

    def jmp(self, label):
        pos = len(self.b)
        self.e(b"\xe9", b"\x00\x00")
        self.fix.append((pos + 1, label, "w"))

    def call(self, label):
        pos = len(self.b)
        self.e(b"\xe8", b"\x00\x00")
        self.fix.append((pos + 1, label, "w"))

    def mov_si_abs(self, label):
        pos = len(self.b)
        self.e(b"\xbe", b"\x00\x00")
        self.fix.append((pos + 1, label, "a"))

    def loop_rel8(self, label):
        pos = len(self.b)
        self.e(b"\xe2", b"\x00")
        self.fix.append((pos + 1, label, "b"))

    def finish(self):
        for at, label, kind in self.fix:
            target = self.labels[label]
            if kind == "b":
                here = self.base + at + 1
                disp = target - here
                if not -128 <= disp <= 127:
                    raise AssertionError(f"rel8 越界: {label} disp={disp}")
                self.b[at] = disp & 0xFF
            elif kind == "w":
                here = self.base + at + 2
                disp = target - here
                if not -32768 <= disp <= 32767:
                    raise AssertionError(f"rel16 越界: {label} disp={disp}")
                self.b[at:at + 2] = struct.pack("<h", disp)
            else:
                self.b[at:at + 2] = struct.pack("<H", target & 0xFFFF)
        return bytes(self.b)


def build_diag_code():
    """生成诊断代码（从物理地址 0x8000+OFF_CODE 开始执行，DS=0）。"""
    a = Asm16(S2_BASE + OFF_CODE)

    # ---------------- 指令发射小工具 ----------------
    def E(*ops):
        a.e(*[bytes([o]) for o in ops])

    def M_AX(v):           a.e(b"\xb8" + struct.pack("<H", v & 0xFFFF))
    def M_BX(v):           a.e(b"\xbb" + struct.pack("<H", v & 0xFFFF))
    def M_DI(v):           a.e(b"\xbf" + struct.pack("<H", v & 0xFFFF))
    def M_AL(v):           a.e(b"\xb0" + bytes([v & 0xFF]))
    def M_AH(v):           a.e(b"\xb4" + bytes([v & 0xFF]))
    def M_AL_MEM(addr):    a.e(b"\xa0" + struct.pack("<H", addr))
    def M_BH(v):           a.e(b"\xb7" + bytes([v & 0xFF]))
    def M_CX(v):           a.e(b"\xb9" + struct.pack("<H", v & 0xFFFF))
    def M_DX(v):           a.e(b"\xba" + struct.pack("<H", v & 0xFFFF))
    def M_SI(v):           a.e(b"\xbe" + struct.pack("<H", v & 0xFFFF))
    def M_DI_MEM(addr):    a.e(b"\x8b\x3e" + struct.pack("<H", addr))
    def M_AX_MEM(addr):    a.e(b"\xa1" + struct.pack("<H", addr))
    def M_MEM_AX(addr):    a.e(b"\xa3" + struct.pack("<H", addr))
    def M_MEM_BX(addr):    a.e(b"\x89\x1e" + struct.pack("<H", addr))
    def M_CX_MEM(addr):    a.e(b"\x8b\x0e" + struct.pack("<H", addr))
    def M_BX_MEM(addr):    a.e(b"\x8b\x1e" + struct.pack("<H", addr))
    def M_MEM_CX(addr):    a.e(b"\x89\x0e" + struct.pack("<H", addr))
    def M_SI_MEM(addr):    a.e(b"\x8b\x36" + struct.pack("<H", addr))
    def M_MEM16(addr, v):  a.e(b"\xc7\x06" + struct.pack("<H", addr) + struct.pack("<H", v & 0xFFFF))
    def M_DMEM32(addr, v): a.e(b"\x66\xc7\x06" + struct.pack("<H", addr) + struct.pack("<I", v & 0xFFFFFFFF))
    def M_EAX(v):          a.e(b"\x66\xb8" + struct.pack("<I", v & 0xFFFFFFFF))
    def M_EAX_MEM(addr):   a.e(b"\x66\xa1" + struct.pack("<H", addr))
    def M_MEM_EAX(addr):   a.e(b"\x66\xa3" + struct.pack("<H", addr))
    def M_MEM_EDX(addr):   a.e(b"\x66\x89\x16" + struct.pack("<H", addr))
    def M_SP(v):           a.e(b"\xbc" + struct.pack("<H", v))
    def M_AX_CX():         a.e(b"\x89\xc8")
    def M_BX_CX():         a.e(b"\x89\xcb")
    def CMP_AX(v):         a.e(b"\x3d" + struct.pack("<H", v & 0xFFFF))
    def CMP_AL(v):         a.e(b"\x3c" + bytes([v & 0xFF]))
    def CMP_CX_FF():       a.e(b"\x83\xf9\xff")
    def CMP_BMEM8(addr, v): a.e(b"\x80\x3e" + struct.pack("<H", addr) + bytes([v & 0xFF]))
    def AND_AX(v):         a.e(b"\x25" + struct.pack("<H", v & 0xFFFF))
    def OR_BX(v):          a.e(b"\x81\xcb" + struct.pack("<H", v & 0xFFFF))
    def TEST_AX_AX():      a.e(b"\x85\xc0")
    def TEST_CX_CX():      a.e(b"\x85\xc9")
    def TEST_AL_AL():      a.e(b"\x84\xc0")
    def XOR_AX_AX():       a.e(b"\x31\xc0")
    def XOR_DX_DX():       a.e(b"\x31\xd2")
    def XOR_AH_AH():       a.e(b"\x30\xe4")
    def MOV_ES_AX():       a.e(b"\x8e\xc0")
    def MOV_DS_AX():       a.e(b"\x8e\xd8")
    def MOV_SS_AX():       a.e(b"\x8e\xd0")
    def MOV_AH_AL():       a.e(b"\x88\xc4")
    def MOV_AL_AH():       a.e(b"\x88\xe0")
    def MOV_AL_DL():       a.e(b"\x88\xd0")
    def SHR_AL(v):         a.e(b"\xc0\xe8" + bytes([v]))
    def AND_AL(v):         a.e(b"\x24" + bytes([v]))
    def ADD_AL(v):         a.e(b"\x04" + bytes([v]))
    def ADD_SI(v):         a.e(b"\x83\xc6" + bytes([v]))
    def INC_MEM16(addr):   a.e(b"\xff\x06" + struct.pack("<H", addr))
    def LODSB():           a.e(b"\xac")
    def INT10():           a.e(b"\xcd\x10")
    def INT16():           a.e(b"\xcd\x16")
    def INT19():           a.e(b"\xcd\x19")
    def DIV_BX():          a.e(b"\xf7\xf3")
    def CPUID():           a.e(b"\x0f\xa2")
    def SHR_EAX(v):        a.e(b"\x66\xc1\xe8" + bytes([v]))
    def AND_EAX(v):        a.e(b"\x66\x25" + struct.pack("<I", v & 0xFFFFFFFF))
    def RET():             a.e(b"\xc3")
    def HLT():             a.e(b"\xf4")
    def MOV_AX_SI():       a.e(b"\x8b\x04")
    def MOV_AX_SI2():      a.e(b"\x8b\x44\x02")
    def MOV_CX_ES_SI():    a.e(b"\x26\x8b\x0c")
    def POP(*ops):         E(*ops)

    def SET_DS0():
        """BIOS int10/int16 可能改 DS，之后恢复 DS=0（保留 AX/BX 结果）。"""
        E(0x50)                                  # push ax
        XOR_AX_AX(); MOV_DS_AX()
        E(0x58)                                  # pop ax

    def BIOS10():
        INT10(); SET_DS0()

    def BIOS16():
        INT16(); SET_DS0()

    def NL():
        M_AL(13); a.call("print_char")
        M_AL(10); a.call("print_char")

    def STR(label):
        a.mov_si_abs(label); a.call("print_str")

    # ---------------- 主流程 ----------------
    a.label("diag")
    M_AX(0x0003); BIOS10()                        # 文本模式 3（清屏）
    STR("s_hdr"); NL()
    STR("s_cur"); M_AH(0x0F); BIOS10(); a.call("print_hex8"); NL()

    # ---- 4F00 ----
    M_DMEM32(0x6000, 0x32454256)                 # 'VBE2'
    M_AX(0x4F00); M_DI(0x6000); BIOS10()
    M_MEM_AX(0x6310)                             # 保存返回值
    STR("s_4f00"); M_AX_MEM(0x6310); a.call("print_hex16")
    M_AX_MEM(0x6310); CMP_AX(0x004F); a.jn(b"\x75", "no_vbe")
    NL()
    STR("s_ver"); M_AX_MEM(0x6004); a.call("print_hex16"); NL()
    STR("s_mem"); M_AX_MEM(0x6012); a.call("print_dec"); NL()
    STR("s_mptr")
    M_AX_MEM(0x6010); a.call("print_hex16")
    M_AL(58); a.call("print_char")
    M_AX_MEM(0x600E); a.call("print_hex16"); NL()

    a.call("cpu_report")

    # ---- 遍历模式列表（ES:SI，DS=0）----
    M_MEM16(0x6320, 0)                           # 模式总数
    M_MEM16(0x6322, 0)                           # 图形+LFB 数
    M_MEM16(0x6324, 0)                           # 已打印候选数
    M_MEM16(0x6330, 0)                           # 1024x768x32
    M_MEM16(0x6332, 0)                           # 800x600x32
    M_MEM16(0x6334, 0)                           # 640x480x32
    M_MEM16(0x6340, 0)                           # 选中
    M_AX_MEM(0x6010); MOV_ES_AX()
    M_SI_MEM(0x600E)
    a.label("scan_loop")
    MOV_CX_ES_SI()
    CMP_CX_FF(); a.jn(b"\x74", "scan_done")
    ADD_SI(2)
    INC_MEM16(0x6320)
    E(0x06, 0x56, 0x51)                          # push es/si/cx
    XOR_AX_AX(); MOV_ES_AX()
    M_AX(0x4F01); M_DI(0x6200); BIOS10()
    POP(0x59, 0x5E, 0x07)                        # pop cx/si/es
    CMP_AX(0x004F); a.jn(b"\x75", "scan_loop")
    M_AX_MEM(0x6200); AND_AX(0x0091); CMP_AX(0x0091); a.jn(b"\x75", "scan_loop")
    INC_MEM16(0x6322)
    CMP_BMEM8(0x6219, 32); a.jn(b"\x75", "maybe_print")
    M_AX_MEM(0x6212); CMP_AX(1024); a.jn(b"\x75", "chk800")
    M_AX_MEM(0x6214); CMP_AX(768); a.jn(b"\x75", "chk800")
    M_MEM_CX(0x6330); a.jmp("maybe_print")
    a.label("chk800")
    M_AX_MEM(0x6212); CMP_AX(800); a.jn(b"\x75", "chk640")
    M_AX_MEM(0x6214); CMP_AX(600); a.jn(b"\x75", "chk640")
    M_MEM_CX(0x6332); a.jmp("maybe_print")
    a.label("chk640")
    M_AX_MEM(0x6212); CMP_AX(640); a.jn(b"\x75", "maybe_print")
    M_AX_MEM(0x6214); CMP_AX(480); a.jn(b"\x75", "maybe_print")
    M_MEM_CX(0x6334)
    a.label("maybe_print")
    M_AX_MEM(0x6324); CMP_AX(10); a.jn(b"\x73", "skip_print")
    INC_MEM16(0x6324)
    E(0x56)                                      # push si（模式列表指针要保留）
    a.call("print_mode_line")
    E(0x5E)                                      # pop si
    NL()
    a.label("skip_print")
    a.jmp("scan_loop")
    a.label("scan_done")
    XOR_AX_AX(); MOV_ES_AX()
    NL()
    STR("s_modes"); M_AX_MEM(0x6320); a.call("print_dec")
    STR("s_gfx"); M_AX_MEM(0x6322); a.call("print_dec"); NL()

    # ---- 选择模式 ----
    M_AX_MEM(0x6330); TEST_AX_AX(); a.jn(b"\x75", "sel_got")
    M_AX_MEM(0x6332); TEST_AX_AX(); a.jn(b"\x75", "sel_got")
    M_AX_MEM(0x6334); TEST_AX_AX(); a.jn(b"\x75", "sel_got")
    a.jmp("no_mode")
    a.label("sel_got")
    M_MEM_AX(0x6340)
    STR("s_sel"); M_AX_MEM(0x6340); a.call("print_hex16")
    M_AL(32); a.call("print_char")
    M_CX_MEM(0x6340)
    M_AX(0x4F01); M_DI(0x6200); BIOS10()
    a.call("print_mode_line"); NL()
    a.jmp("setup_done")
    a.label("no_mode")
    STR("s_nomode"); NL()
    a.label("setup_done")
    STR("s_photo"); NL()
    STR("s_key"); NL()

    # ---- 等按键 → 多分辨率依次尝试（1024 → 800 → 640）----
    # 注意：每次 4F02 后要恢复文本模式（会清屏），所以先全部试完、把结果存结构数组，
    #       最后统一打印，避免前面的结果被后面的清屏冲掉。
    # 结构：0x6360 + i*20 = mode(u16) set(u16) cur(u16) w(u16) h(u16) bpp(u16) pitch(u16) fb(u32)
    XOR_AH_AH(); BIOS16()
    M_MEM16(0x6350, 0)                            # 尝试序号 i
    M_SI(0x6330)                                  # 1024/800/640 三个候选槽
    a.label("try_loop")
    a.e(b"\x8b\x0c")                             # mov cx,[si]
    M_MEM_CX(0x6352)
    # di = i*20，先清零 20 字节结构
    M_AX_MEM(0x6350); M_BX(20); a.e(b"\x0f\xaf\xc3"); a.e(b"\x89\xc7")   # ax=i*20; di=ax
    a.e(b"\x31\xc0")                             # xor ax,ax
    a.e(b"\x89\x85" + struct.pack("<H", 0x6360 + 0))    # mode=0
    a.e(b"\x89\x85" + struct.pack("<H", 0x6360 + 2))    # set=0
    a.e(b"\x89\x85" + struct.pack("<H", 0x6360 + 4))    # cur=0
    a.e(b"\x89\x85" + struct.pack("<H", 0x6360 + 6))    # w=0
    a.e(b"\x89\x85" + struct.pack("<H", 0x6360 + 8))    # h=0
    a.e(b"\x89\x85" + struct.pack("<H", 0x6360 + 10))   # bpp=0
    a.e(b"\x89\x85" + struct.pack("<H", 0x6360 + 12))   # pitch=0
    a.e(b"\x89\x85" + struct.pack("<H", 0x6360 + 14))   # fb low=0
    a.e(b"\x89\x85" + struct.pack("<H", 0x6360 + 16))   # fb high=0
    M_CX_MEM(0x6352); a.e(b"\x89\x8d" + struct.pack("<H", 0x6360 + 0))   # 存 mode
    M_CX_MEM(0x6352); TEST_CX_CX(); a.jn(b"\x74", "try_next")           # 该档不存在
    M_BX_CX(); OR_BX(0x4000)
    M_AX(0x4F02); BIOS10()
    M_MEM_AX(0x6354)
    M_AX(0x4F03); BIOS10()                        # BX=当前模式（可能带 0x4000 线性位）
    a.e(b"\x81\xe3\xff\x3f")                     # and bx,0x3FFF
    M_MEM_BX(0x6356)
    M_AX(0x0003); BIOS10()                        # 恢复文本模式（会清屏，没关系，最后统一打印）
    XOR_AX_AX(); MOV_ES_AX()                      # 4F01 前 ES=0
    M_CX_MEM(0x6352); M_AX(0x4F01); M_DI(0x6200); BIOS10()
    # 重新算 di = i*20，把模式信息写进结构
    M_AX_MEM(0x6350); M_BX(20); a.e(b"\x0f\xaf\xc3"); a.e(b"\x89\xc7")
    M_AX_MEM(0x6354); a.e(b"\x89\x85" + struct.pack("<H", 0x6360 + 2))    # 4F02 返回
    M_BX_MEM(0x6356); a.e(b"\x89\x9d" + struct.pack("<H", 0x6360 + 4))    # CurMode
    M_AX_MEM(0x6212); a.e(b"\x89\x85" + struct.pack("<H", 0x6360 + 6))    # w
    M_AX_MEM(0x6214); a.e(b"\x89\x85" + struct.pack("<H", 0x6360 + 8))    # h
    M_AL_MEM(0x6219); M_AH(0); a.e(b"\x89\x85" + struct.pack("<H", 0x6360 + 10))  # bpp
    M_AX_MEM(0x6210); a.e(b"\x89\x85" + struct.pack("<H", 0x6360 + 12))   # pitch
    a.e(b"\x66\xa1" + struct.pack("<H", 0x6228))                        # mov eax,[0x6228] fb
    a.e(b"\x66\x89\x85" + struct.pack("<H", 0x6360 + 14))                # mov [di+BASE+14],eax
    a.label("try_next")
    M_AX_MEM(0x6350); a.e(b"\x05\x01\x00"); M_MEM_AX(0x6350)           # i++
    ADD_SI(2)
    M_AX_MEM(0x6350); CMP_AX(0x0003); a.jn(b"\x72", "try_loop")

    # ---- 统一打印结果（此时已在文本模式，屏幕是干净的）----
    M_AX(0x0003); BIOS10()                        # 清屏
    STR("s_tryhdr"); NL()
    M_MEM16(0x6350, 0)
    a.label("try_print_loop")
    E(0x56); a.call("print_try_line"); E(0x5E)    # SI 是槽指针，必须保留
    E(0x56); a.call("print_try_info"); E(0x5E)
    NL()
    M_AX_MEM(0x6350); a.e(b"\x05\x01\x00"); M_MEM_AX(0x6350)
    M_AX_MEM(0x6350); CMP_AX(0x0003); a.jn(b"\x72", "try_print_loop")
    NL()
    STR("s_photo2"); NL()
    STR("s_keyg"); NL()

    a.label("wait_reboot")
    STR("s_reboot"); NL()
    a.label("key_loop")
    XOR_AH_AH(); BIOS16()
    CMP_AL(103); a.jn(b"\x74", "big_summary")     # 'g'
    CMP_AL(71); a.jn(b"\x74", "big_summary")      # 'G'
    CMP_AL(114); a.jn(b"\x74", "reboot")          # 'r'
    CMP_AL(82); a.jn(b"\x74", "reboot")           # 'R'
    a.jmp("key_loop")
    a.label("reboot")
    INT19()
    a.jmp("key_loop")

    a.label("no_vbe")
    NL()
    STR("s_novbe"); M_AX_MEM(0x6310); a.call("print_hex16"); NL()
    a.call("cpu_report")
    STR("s_reboot"); NL()
    a.jmp("key_loop")

    # ---------------- 子程序 ----------------
    a.label("print_char")                        # AL=字符；保留全部寄存器（BIOS 可能乱改）
    E(0x50, 0x53, 0x51, 0x52)                    # push ax bx cx dx
    E(0x56, 0x57)                                # push si di
    E(0x1e, 0x06)                                # push ds es
    M_AH(0x0E); M_BX(0x0007); INT10()
    E(0x07, 0x1f)                                # pop es ds
    E(0x5f, 0x5e)                                # pop di si
    E(0x5a, 0x59, 0x5b, 0x58)                    # pop dx cx bx ax
    RET()

    a.label("print_str")                         # SI=\0 字符串；保留 SI
    E(0x56)                                      # push si
    a.label("ps_loop")
    LODSB(); TEST_AL_AL(); a.jn(b"\x74", "ps_done")
    a.call("print_char")
    a.jmp("ps_loop")
    a.label("ps_done")
    POP(0x5E)                                    # pop si
    RET()

    a.label("print_nibble")                      # AL 低 4 位 → ASCII
    AND_AL(0x0F); CMP_AL(10); a.jn(b"\x72", "pn_num")
    ADD_AL(55); a.jmp("pn_out")
    a.label("pn_num")
    ADD_AL(48)
    a.label("pn_out")
    a.call("print_char")
    RET()

    a.label("print_hex8")                        # AL
    MOV_AH_AL()
    SHR_AL(4); a.call("print_nibble")
    MOV_AL_AH(); a.call("print_nibble")
    RET()

    a.label("print_hex16")                       # AX
    E(0x50)                                      # push ax
    MOV_AL_AH(); a.call("print_hex8")
    POP(0x58)                                    # pop ax
    a.call("print_hex8")
    RET()

    a.label("print_hex32_mem")                   # SI=dword 地址
    E(0x56)
    MOV_AX_SI2(); a.call("print_hex16")
    MOV_AX_SI(); a.call("print_hex16")
    POP(0x5E)
    RET()

    a.label("print_dec")                         # AX 十进制
    E(0x53, 0x51, 0x52)                          # push bx cx dx
    M_BX(10)                                     # 除数 10
    a.e(b"\x31\xc9")                             # xor cx,cx（位数计数）
    a.label("pd_loop")
    XOR_DX_DX(); DIV_BX()
    E(0x52)                                      # push dx
    a.e(b"\x41")                                 # inc cx
    TEST_AX_AX(); a.jn(b"\x75", "pd_loop")
    a.label("pd_out")
    POP(0x5A)                                    # pop dx
    MOV_AL_DL(); ADD_AL(48); a.call("print_char")
    a.loop_rel8("pd_out")
    POP(0x5A, 0x59, 0x5B)                        # pop dx cx bx
    RET()

    a.label("print_mode_line")                   # CX=模式号；打印 M=... 一行
    E(0x51)                                      # push cx
    STR("s_M"); M_AX_CX(); a.call("print_hex16")
    M_AL(32); a.call("print_char")
    M_AX_MEM(0x6212); a.call("print_dec")
    M_AL(120); a.call("print_char")
    M_AX_MEM(0x6214); a.call("print_dec")
    STR("s_bpp"); M_AH(0); M_AL_MEM(0x6219); a.call("print_dec")
    STR("s_attr"); M_AX_MEM(0x6200); a.call("print_hex16")
    STR("s_fb")
    a.e(b"\xbe\x28\x62")                         # mov si,0x6228
    a.call("print_hex32_mem")
    STR("s_pitch"); M_AX_MEM(0x6210); a.call("print_dec")
    POP(0x59)                                    # pop cx
    RET()

    a.label("print_try_line")                    # 用 0x6350 序号 + 结构数组打印 TRY 行
    E(0x56)                                      # push si
    M_AX_MEM(0x6350); M_BX(20); a.e(b"\x0f\xaf\xc3"); a.e(b"\x89\xc3")  # bx=i*20
    STR("s_try")
    M_AX_MEM(0x6350); a.e(b"\x05\x01\x00")       # ax=i+1
    a.call("print_dec")
    STR("s_modeeq"); a.e(b"\x8b\x87" + struct.pack("<H", 0x6360 + 0))
    a.call("print_hex16")
    STR("s_seteq"); a.e(b"\x8b\x87" + struct.pack("<H", 0x6360 + 2))
    a.call("print_hex16")
    STR("s_cureq"); a.e(b"\x8b\x87" + struct.pack("<H", 0x6360 + 4))
    a.call("print_hex16")
    a.e(b"\x8b\x87" + struct.pack("<H", 0x6360 + 2))   # 4F02 返回
    CMP_AX(0x004F); a.jn(b"\x75", "pt_fail")
    STR("s_okline"); a.jmp("pt_end")
    a.label("pt_fail")
    STR("s_failmark")
    a.label("pt_end")
    NL()
    POP(0x5E)                                    # pop si
    RET()

    a.label("print_try_info")                    # 打印该档的 w/h/bpp/fb/pitch（或"不在模式表"）
    E(0x56)                                      # push si
    M_AX_MEM(0x6350); M_BX(20); a.e(b"\x0f\xaf\xc3"); a.e(b"\x89\xc3")
    a.e(b"\x8b\x87" + struct.pack("<H", 0x6360 + 0))   # mode
    TEST_AX_AX(); a.jn(b"\x74", "pti_none")
    M_AL(32); a.call("print_char"); M_AL(32); a.call("print_char")
    a.e(b"\x8b\x87" + struct.pack("<H", 0x6360 + 6)); a.call("print_dec")   # w
    M_AL(120); a.call("print_char")                                        # 'x'
    a.e(b"\x8b\x87" + struct.pack("<H", 0x6360 + 8)); a.call("print_dec")   # h
    STR("s_bppeq"); a.e(b"\x8b\x87" + struct.pack("<H", 0x6360 + 10)); a.call("print_dec")
    STR("s_fbeq")
    a.e(b"\x8b\x87" + struct.pack("<H", 0x6360 + 16)); a.call("print_hex16")  # fb 高 16 位
    a.e(b"\x8b\x87" + struct.pack("<H", 0x6360 + 14)); a.call("print_hex16")  # fb 低 16 位
    STR("s_peq"); a.e(b"\x8b\x87" + struct.pack("<H", 0x6360 + 12)); a.call("print_dec")
    a.jmp("pti_end")
    a.label("pti_none")
    STR("s_notinlist")
    a.label("pti_end")
    POP(0x5E)
    RET()

    # ---------------- mode 13h 大字总结（2x 放大 8x8 字模） ----------------
    a.label("big_clear")                         # 清 0xA0000 64000 字节
    M_AX(0xA000); MOV_ES_AX()
    E(0x31, 0xFF)                                # xor di,di
    E(0x31, 0xC0)                                # xor ax,ax
    M_CX(64000)
    E(0xF3, 0xAA)                                # rep stosb
    RET()

    a.label("big_nl")                            # 下一行：row++ col=0
    E(0xFE, 0x06, 0x70, 0x63)                    # inc byte [0x6370]
    E(0xC6, 0x06, 0x71, 0x63, 0x00)              # mov byte [0x6371],0
    RET()

    a.label("big_putc")                          # AL=字符；2x 放大画到显存
    E(0x50, 0x53, 0x51, 0x52, 0x56, 0x57, 0x55)  # push ax bx cx dx si di bp
    E(0x24, 0x7F)                                # and al,0x7F
    E(0x2C, 0x20)                                # sub al,32
    E(0x30, 0xE4)                                # xor ah,ah（必须 16 位算：AL*8 会溢出）
    E(0xC1, 0xE0, 0x03)                          # shl ax,3
    E(0x05, 0x00, 0x90)                          # add ax,0x9000
    E(0x89, 0xC6)                                # mov si,ax
    E(0xA0, 0x70, 0x63)                          # mov al,[0x6370]
    E(0xB4, 0x00)
    E(0xBB, 0x00, 0x14)                          # mov bx,5120 (16 行 × 320)
    E(0x0F, 0xAF, 0xC3)                          # imul ax,bx
    E(0x89, 0xC7)                                # mov di,ax
    E(0xA0, 0x71, 0x63)                          # mov al,[0x6371]
    E(0xB4, 0x00)
    E(0xC1, 0xE0, 0x04)                          # shl ax,4 (col*16)
    E(0x01, 0xC7)                                # add di,ax
    E(0xBD, 0x08, 0x00)                          # mov bp,8（8 行）
    a.label("bp_brow")
    E(0x8A, 0x14)                                # mov dl,[si]
    M_CX(8)
    a.label("bp_bcol")
    E(0xF6, 0xC2, 0x80)                          # test dl,0x80
    a.j(b"\x74", "bp_skip")
    E(0xB0, 0x0F)                                # mov al,15（白）
    E(0x26, 0x88, 0x05)                          # mov es:[di],al
    E(0x26, 0x88, 0x45, 0x01)                    # mov es:[di+1],al
    E(0x26, 0x88, 0x85, 0x40, 0x01)              # mov es:[di+320],al
    E(0x26, 0x88, 0x85, 0x41, 0x01)              # mov es:[di+321],al
    a.label("bp_skip")
    E(0x83, 0xC7, 0x02)                          # add di,2
    E(0xD0, 0xE2)                                # shl dl,1
    E(0x49)                                      # dec cx
    a.j(b"\x75", "bp_bcol")
    E(0x46)                                      # inc si
    E(0x81, 0xC7, 0x70, 0x02)                    # add di,624 (2*320-16)
    E(0x4D)                                      # dec bp
    a.j(b"\x75", "bp_brow")
    E(0xFE, 0x06, 0x71, 0x63)                    # inc byte [0x6371]
    E(0x5D, 0x5F, 0x5E, 0x5A, 0x59, 0x5B, 0x58)  # pop bp di si dx cx bx ax
    RET()

    a.label("big_puts")                          # SI=字符串
    LODSB(); TEST_AL_AL(); a.j(b"\x74", "bps_done")
    a.call("big_putc")
    a.jmp("big_puts")
    a.label("bps_done")
    RET()

    a.label("big_hex16")                         # AX=值，画 4 位十六进制
    E(0x50, 0x53, 0x52)                          # push ax bx dx
    a.e(b"\xa3" + struct.pack("<H", 0x6378))       # mov [0x6378],ax（保存原值）
    M_DX(4)                                      # 4 位
    M_CX(12)                                     # 先移 12 位 = 最高半字节
    a.label("bh_loop")
    a.e(b"\x8b\x06" + struct.pack("<H", 0x6378))   # mov ax,[0x6378]
    E(0xD3, 0xE8)                                # shr ax,cl
    E(0x24, 0x0F)                                # and al,0x0F
    E(0x04, 0x30)                                # add al,48
    E(0x3C, 0x3A)                                # cmp al,58
    a.j(b"\x72", "bh_num")
    E(0x04, 0x07)                                # add al,7（A-F）
    a.label("bh_num")
    a.call("big_putc")
    E(0x83, 0xE9, 0x04)                          # sub cx,4
    E(0x4A)                                      # dec dx
    a.j(b"\x75", "bh_loop")
    E(0x5A, 0x5B, 0x58)                          # pop dx bx ax
    RET()

    a.label("big_line0")                         # 行 0：DsOS VBE DIAG 2
    a.mov_si_abs("s_big0"); a.call("big_puts"); a.call("big_nl")
    RET()

    # ---------------- 大字总结主流程 ----------------
    a.label("big_summary")
    # 1) 取 BIOS 8x8 字模：AX=1130 BH=03 -> ES:BP（char0 起）
    M_AX(0x1130); M_BH(0x03); BIOS10()
    E(0x06, 0x1F)                                # push es; pop ds（ds=字模段）
    E(0x89, 0xEE)                                # mov si,bp
    E(0x81, 0xC6, 0x00, 0x01)                    # add si,256（跳到 char32）
    XOR_AX_AX(); MOV_ES_AX()
    M_DI(0x9000)
    M_CX(760)
    E(0xF3, 0xA4)                                # rep movsb
    XOR_AX_AX(); MOV_DS_AX()                     # ds=0 恢复
    # 2) 进 mode 13h，清屏
    M_AX(0x0013); BIOS10()
    XOR_AX_AX(); MOV_ES_AX()
    a.call("big_clear")
    E(0xC6, 0x06, 0x70, 0x63, 0x00)              # cursor row=0
    E(0xC6, 0x06, 0x71, 0x63, 0x00)              # cursor col=0
    # 3) 画 8 行
    a.call("big_line0")                          # "DsOS VBE DIAG 2"
    a.mov_si_abs("s_1g"); a.call("big_puts")     # "1G="
    M_AL_MEM(0x6318); a.call("big_putc")
    a.mov_si_abs("s_pse"); a.call("big_puts")
    M_AL_MEM(0x6319); a.call("big_putc")
    a.mov_si_abs("s_pae"); a.call("big_puts")
    M_AL_MEM(0x631A); a.call("big_putc")
    a.call("big_nl")
    a.mov_si_abs("s_vbe2"); a.call("big_puts")   # "VBE=0x"
    M_AX_MEM(0x6004); a.call("big_hex16"); a.call("big_nl")
    a.mov_si_abs("s_sel2"); a.call("big_puts")   # "SEL=0x"
    M_AX_MEM(0x6340); a.call("big_hex16"); a.call("big_nl")
    # 三档尝试结果（紧凑格式：TR1 M=0x0118 S=0x004F）
    M_MEM16(0x6350, 0)
    a.label("bs_try_loop")
    M_AX_MEM(0x6350); M_BX(20); a.e(b"\x0f\xaf\xc3"); a.e(b"\x89\xc3")   # bx=i*20
    M_AL(84); a.call("big_putc")                 # 'T'
    M_AL(82); a.call("big_putc")                 # 'R'
    M_AX_MEM(0x6350); E(0x05, 0x01, 0x00); E(0x04, 0x30)   # ASCII 1..3
    a.call("big_putc")
    M_AL(32); a.call("big_putc")
    M_AL(77); a.call("big_putc")                 # 'M'
    M_AL(61); a.call("big_putc")                 # '='
    a.e(b"\x8b\x87" + struct.pack("<H", 0x6360 + 0))   # mode
    a.call("big_hex16")
    M_AL(32); a.call("big_putc")
    M_AL(83); a.call("big_putc")                 # 'S'
    M_AL(61); a.call("big_putc")                 # '='
    M_AL(48); a.call("big_putc")
    M_AL(120); a.call("big_putc")
    a.e(b"\x8b\x87" + struct.pack("<H", 0x6360 + 2))   # 4F02 返回
    a.call("big_hex16")
    a.call("big_nl")
    M_AX_MEM(0x6350); E(0x05, 0x01, 0x00); M_MEM_AX(0x6350)
    M_AX_MEM(0x6350); CMP_AX(0x0003); a.jn(b"\x72", "bs_try_loop")
    a.mov_si_abs("s_photo3"); a.call("big_puts")  # "PHOTO THIS"
    a.call("big_nl")
    a.mov_si_abs("s_bigreboot"); a.call("big_puts")   # "PRESS R REBOOT"
    a.call("big_nl")
    # 4) 等按键 → 回文本模式
    XOR_AH_AH(); BIOS16()
    M_AX(0x0003); BIOS10()
    XOR_AX_AX(); MOV_ES_AX()
    STR("s_gdone"); NL()
    STR("s_reboot"); NL()
    a.jmp("key_loop")

    a.label("cpu_report")
    STR("s_cpu")
    M_EAX(0x80000000); CPUID(); M_MEM_EAX(0x6300)
    M_EAX(0x80000001); CPUID(); M_MEM_EAX(0x6304)
    M_EAX(0x00000001); CPUID(); M_MEM_EDX(0x6308); M_MEM_EAX(0x630C)
    M_EAX_MEM(0x6304); SHR_EAX(26); AND_EAX(1); M_MEM_AX(0x6314)
    M_AX_MEM(0x6314); a.e(b"\x04\x30"); a.e(b"\xa2" + struct.pack("<H", 0x6318))
    STR("s_1g"); M_AX_MEM(0x6314); a.call("print_dec")
    M_EAX_MEM(0x6308); SHR_EAX(3); AND_EAX(1); M_MEM_AX(0x6314)
    M_AX_MEM(0x6314); a.e(b"\x04\x30"); a.e(b"\xa2" + struct.pack("<H", 0x6319))
    STR("s_pse"); M_AX_MEM(0x6314); a.call("print_dec")
    M_EAX_MEM(0x6308); SHR_EAX(6); AND_EAX(1); M_MEM_AX(0x6314)
    M_AX_MEM(0x6314); a.e(b"\x04\x30"); a.e(b"\xa2" + struct.pack("<H", 0x631A))
    STR("s_pae"); M_AX_MEM(0x6314); a.call("print_dec")
    STR("s_cpu1"); a.e(b"\xbe\x0c\x63"); a.call("print_hex32_mem")   # mov si,0x630C
    NL()
    RET()

    return a


def build_stage2():
    tmpl = (TEMPLATE.read_bytes())[512:512 + 4096]
    assert tmpl[0:18] == bytes.fromhex(
        "fa31c08ed88ec08ed0bc007ce4920c02e692"), "模板 stage2 入口字节不符"
    s2 = bytearray(tmpl)

    a = build_diag_code()
    code_len = len(a.b)

    # 字符串表（放在 OFF_STR 起）
    strings = {
        "s_hdr": b"DsOS VBE DIAG v2 (photo this screen)",
        "s_cur": b"cur video mode=0x",
        "s_4f00": b"4F00 AX=0x",
        "s_novbe": b"4F00 FAILED: no VBE! AX=0x",
        "s_ver": b"VbeVersion=0x",
        "s_mem": b"TotalMem(x64K)=",
        "s_mptr": b"ModePtr=",
        "s_cpu": b"CPUID: ",
        "s_1g": b"1G=",
        "s_pse": b" PSE=",
        "s_pae": b" PAE=",
        "s_cpu1": b" cpu1=0x",
        "s_modes": b"modes=",
        "s_gfx": b" lfb_gfx=",
        "s_M": b"M=0x",
        "s_attr": b" a=0x",
        "s_bpp": b" bpp=",
        "s_fb": b" fb=0x",
        "s_pitch": b" p=",
        "s_sel": b"SEL mode=0x",
        "s_nomode": b"NO 32bpp LFB MODE (fallback mode13h)",
        "s_photo": b"PHOTO THIS SCREEN NOW (step 1)",
        "s_key": b"PRESS ANY KEY = TRY 1024/800/640 MODE SET",
        "s_setres": b"4F02 AX=0x",
        "s_curmode": b"CurMode=0x",
        "s_fail": b"MODE SET FAILED",
        "s_reboot": b"PRESS R TO REBOOT (int19h)",
        "s_tryhdr": b"MODE TEST: 1024 -> 800 -> 640 (4F02 set / 4F03 CurMode)",
        "s_try": b"TRY ",
        "s_modeeq": b" mode=0x",
        "s_seteq": b" set=0x",
        "s_cureq": b" cur=0x",
        "s_okline": b"  OK",
        "s_failmark": b"  FAIL",
        "s_photo2": b"PHOTO THIS SCREEN (step 2 results)",
        "s_keyg": b"PRESS G = BIG SUMMARY (mode13h), R = REBOOT",
        "s_bppeq": b" bpp=",
        "s_fbeq": b" fb=0x",
        "s_peq": b" p=",
        "s_notinlist": b"  (not in VBE mode list)",
        "s_big0": b"DsOS VBE DIAG 2",
        "s_vbe2": b"VBE=0x",
        "s_sel2": b"SEL=0x",
        "s_mx": b"=0x",
        "s_sp_s": b" set=",
        "s_photo3": b"PHOTO THIS",
        "s_gdone": b"BIG SUMMARY DONE - PRESS R TO REBOOT",
        "s_bigreboot": b"PRESS R REBOOT",
    }
    off = OFF_STR
    for lbl, raw in strings.items():
        a.labels[lbl] = S2_BASE + off
        s2[off:off + len(raw)] = raw
        off += len(raw)
        s2[off] = 0                                  # 每个字符串单独  结尾
        off += 1
    if off >= 0x1000:
        raise SystemExit(f"FAIL: 字符串超界 {off:#x}")

    code = a.finish()
    if OFF_CODE + len(code) > OFF_STR:
        raise SystemExit(f"FAIL: 诊断代码 {len(code)} B 超过空间 {OFF_STR - OFF_CODE}")
    s2[OFF_CODE:OFF_CODE + len(code)] = code

    # trampoline：入口 0x8000 jmp 0x8200；0x8200 设段/栈/A20 → call 诊断代码 → halt
    tr = bytearray()
    tr += bytes.fromhex("fa")                    # cli
    tr += bytes.fromhex("31c0")                  # xor ax,ax
    tr += bytes.fromhex("8ed8")                  # mov ds,ax
    tr += bytes.fromhex("8ec0")                  # mov es,ax
    tr += bytes.fromhex("8ed0")                  # mov ss,ax
    tr += bytes.fromhex("bc007c")                # mov sp,0x7c00
    tr += bytes.fromhex("fc")                    # cld
    tr += bytes.fromhex("e4920c02e692")          # A20 fast
    tr += bytes.fromhex("fb")                    # sti（int10/int16 用）
    call_pos = len(tr)
    tr += b"\xe8\x00\x00"                        # call diag
    tr += bytes.fromhex("fa") + bytes.fromhex("f4") + bytes.fromhex("ebfd")   # 兜底 halt
    diag_phys = S2_BASE + OFF_CODE
    tr_target = S2_BASE + OFF_TRAMP
    struct.pack_into("<h", tr, call_pos + 1, diag_phys - (tr_target + call_pos + 3))
    if OFF_TRAMP + len(tr) > OFF_CODE:
        raise SystemExit("FAIL: trampoline 超界")
    s2[OFF_TRAMP:OFF_TRAMP + len(tr)] = tr

    rel = (S2_BASE + OFF_TRAMP) - (S2_BASE + 3)
    s2[0:3] = b"\xe9" + struct.pack("<h", rel)
    return bytes(s2)


def build_bootchain():
    boot = bytearray(TEMPLATE.read_bytes())
    boot[512:512 + 4096] = build_stage2()
    return bytes(boot)


def build_image(src_image, out_image):
    boot = build_bootchain()
    img = bytearray(pathlib.Path(src_image).read_bytes())
    img[0:KERNEL_OFF] = boot
    pathlib.Path(out_image).write_bytes(bytes(img))
    return pathlib.Path(out_image)


def qemu_check(image_path, port=4988):
    import socket
    import subprocess
    import time
    qemu = r"C:\Program Files\qemu\qemu-system-x86_64.exe"
    if not pathlib.Path(qemu).exists():
        print("QEMU not found, skip")
        return 0
    lf = open(HERE / "_diag_qemu.log", "wb")
    proc = subprocess.Popen(
        [qemu, "-drive", f"format=raw,file={image_path.name},if=ide", "-m", "256",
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

    def cmd(c, idle=0.6):
        s.sendall((c + "\n").encode())
        time.sleep(0.25)
        return drain(idle)

    try:
        time.sleep(6.0)
        cmd("screendump _diag_1.ppm", 0.9)
        time.sleep(0.5)
        cmd("sendkey ret", 0.4)                  # 任意键 → 多分辨率测试
        time.sleep(2.5)
        cmd("screendump _diag_2.ppm", 0.9)
        time.sleep(0.5)
        cmd("sendkey g", 0.4)                    # 大字总结（mode 13h）
        time.sleep(2.5)
        cmd("screendump _diag_3.ppm", 0.9)
        time.sleep(0.5)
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
    from PIL import Image
    for tag in ("1", "2", "3"):
        p = HERE / f"_diag_{tag}.ppm"
        if p.exists():
            data = p.read_bytes()
            parts = data.split(b"\n", 3)
            w, h = map(int, parts[1].split())
            Image.frombytes("RGB", (w, h), parts[3]).save(HERE / f"_diag_{tag}.png")
            print(f"screendump -> _diag_{tag}.png ({w}x{h})")
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", default="", help="现有镜像（生成 bootchain 替换后的诊断镜像）")
    ap.add_argument("--qemu", action="store_true", help="QEMU 里跑一遍并抓图")
    args = ap.parse_args()

    s2 = build_stage2()
    OUT_STAGE2.write_bytes(s2)
    print(f"[stage2] 诊断版 stage2 {len(s2)} B -> {OUT_STAGE2.name}")
    boot = build_bootchain()
    OUT_BOOTCHAIN.write_bytes(boot)
    tmpl_hash = hashlib.sha256(TEMPLATE.read_bytes()).hexdigest()[:16]
    print(f"[bootchain] {OUT_BOOTCHAIN.name} 4608 B（MBR 完全沿用 {TEMPLATE.name}"
          f" sha256={tmpl_hash}…）")
    if args.image:
        out = build_image(args.image, OUT_IMAGE)
        print(f"[image] {out.name}（引导链=诊断版，内核槽不动）")
        if args.qemu:
            qemu_check(out)
    elif args.qemu:
        img = bytearray(IMG_SIZE)
        img[0:KERNEL_OFF] = boot
        p = HERE / "_diag.img"
        p.write_bytes(bytes(img))
        qemu_check(p)
    return 0


if __name__ == "__main__":
    sys.exit(main())
