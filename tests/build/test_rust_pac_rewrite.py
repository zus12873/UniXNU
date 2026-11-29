"""Tests for scripts/rust-pac-rewrite.py indirect-branch PAC routing vs intra-function jump-table preservation."""
import importlib.util
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'scripts/rust-pac-rewrite.py'

spec = importlib.util.spec_from_file_location('rust_pac_rewrite', SCRIPT)
rpr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rpr)


def enc_blr(rn: int) -> int:
    return 0xD63F0000 | (rn << 5)


def enc_br(rn: int) -> int:
    return 0xD61F0000 | (rn << 5)


def enc_ret() -> int:
    return 0xD65F03C0


def enc_adr(rd: int, imm_bytes: int) -> int:
    immlo = imm_bytes & 3
    immhi = (imm_bytes >> 2) & 0x7FFFF
    return 0x10000000 | (immlo << 29) | (immhi << 5) | rd


def enc_adrp(rd: int, page_delta: int) -> int:
    immlo = page_delta & 3
    immhi = (page_delta >> 2) & 0x7FFFF
    return 0x90000000 | (immlo << 29) | (immhi << 5) | rd


def enc_add_imm64(rd: int, rn: int, imm12: int) -> int:
    return 0x91000000 | ((imm12 & 0xFFF) << 10) | (rn << 5) | rd


def enc_add_shifted64(rd: int, rn: int, rm: int, lsl: int = 2) -> int:
    return 0x8B000000 | (rm << 16) | ((lsl & 0x3F) << 10) | (rn << 5) | rd


def enc_add_extended64(rd: int, rn: int, rm: int, option: int = 0b110, imm3: int = 2) -> int:
    # option 0b110 = SXTW, 0b010 = UXTW, 0b101 = SXTH
    return 0x8B200000 | (rm << 16) | ((option & 7) << 13) | ((imm3 & 7) << 10) | (rn << 5) | rd


def enc_mov64(rd: int, rm: int) -> int:
    # ORR Xd, XZR, Xm
    return 0xAA0003E0 | (rm << 16) | rd


def enc_lsr64(rd: int, rn: int, shift: int) -> int:
    # UBFM Xd, Xn, #shift, #63
    return 0xD340FC00 | ((shift & 0x3F) << 16) | (rn << 5) | rd


def enc_ldrb_reg(rt: int, rn: int, rm: int) -> int:
    return 0x38606800 | (rm << 16) | (rn << 5) | rt


def enc_ldrh_reg_lsl1(rt: int, rn: int, rm: int) -> int:
    return 0x78607800 | (rm << 16) | (rn << 5) | rt


def enc_ldrsw_reg_lsl2(rt: int, rn: int, rm: int) -> int:
    return 0xB8A07800 | (rm << 16) | (rn << 5) | rt


def enc_ldr64_uimm(rt: int, rn: int, byte_off: int) -> int:
    return 0xF9400000 | (((byte_off >> 3) & 0xFFF) << 10) | (rn << 5) | rt


def enc_ldp64_off(rt: int, rt2: int, rn: int, byte_off: int = 0) -> int:
    imm7 = (byte_off >> 3) & 0x7F
    return 0xA9400000 | (imm7 << 15) | (rt2 << 10) | (rn << 5) | rt


def enc_b_cond(cond: int, imm_bytes: int) -> int:
    imm19 = (imm_bytes >> 2) & 0x7FFFF
    return 0x54000000 | (imm19 << 5) | (cond & 0xF)


def enc_ccmp_imm32(rn: int, imm5: int, nzcv: int, cond: int) -> int:
    return 0x7A400800 | ((imm5 & 31) << 16) | ((cond & 0xF) << 12) | (rn << 5) | (nzcv & 0xF)


def build_synthetic_macho_and_map(functions: list[tuple[str, int, list[int]]], vmaddr: int = 0x10000):
    """Build a minimal 64-bit Mach-O with LC_SEGMENT_64(__TEXT), 30 PAC trampolines, and caller functions.

    `functions` is a list of `(symbol_name, obj_index, words)` where `obj_index == 1` is C and `2` is Rust.
    """
    header_and_cmds_size = 32 + 72  # mach_header_64 (32B) + LC_SEGMENT_64 (72B, nsects=0)
    text_fileoff = 0x100
    text_vmaddr = vmaddr + text_fileoff

    words: list[int] = []
    sym_lines: list[str] = []
    tramp_addrs: dict[int, int] = {}

    for reg in range(30):
        pc = text_vmaddr + len(words) * 4
        tramp_addrs[reg] = pc
        # mov x16, xN (or nop for x16); xpaci x16; br x16
        words.extend([0xD503201F, 0xDAC143F0, enc_br(16)])
        sym_lines.append(f'0x{pc:08X}\t0x0000000C\t[  1] _nmb_pac_call_x{reg}')

    fn_meta: dict[str, tuple[int, int]] = {}
    for name, obj_idx, fn_words in functions:
        pc = text_vmaddr + len(words) * 4
        off = text_fileoff + len(words) * 4
        size = len(fn_words) * 4
        fn_meta[name] = (pc, off)
        words.extend(fn_words)
        sym_lines.append(f'0x{pc:08X}\t0x{size:08X}\t[  {obj_idx}] {name}')

    text_size = len(words) * 4
    total_size = text_fileoff + text_size
    image = bytearray(total_size)

    # mach_header_64: MH_MAGIC_64, CPU_TYPE_ARM64, CPU_SUBTYPE_ARM64E, MH_BUNDLE, ncmds=1, sizeofcmds=72, flags=0, reserved=0
    struct.pack_into('<IIIIIIII', image, 0, 0xFEEDFACF, 0x0100000C, 0x80000002, 8, 1, 72, 0, 0)
    # segment_command_64: LC_SEGMENT_64 (0x19), cmdsize=72, segname="__TEXT", vmaddr, vmsize, fileoff=0, filesize, maxprot=5, initprot=5, nsects=0, flags=0
    struct.pack_into(
        '<II16sQQQQIIII',
        image,
        32,
        0x19,
        72,
        b'__TEXT\x00' + b'\x00' * 9,
        vmaddr,
        total_size,
        0,
        total_size,
        5,
        5,
        0,
        0,
    )
    assert header_and_cmds_size <= text_fileoff
    for idx, w in enumerate(words):
        struct.pack_into('<I', image, text_fileoff + idx * 4, w)

    link_map = '\n'.join([
        '# Path: test.bundle',
        '# Arch: arm64e',
        '# Object files:',
        '[  1] /tmp/RustPacBoundary.o',
        '[  2] /tmp/libnative_metal_v2_ffi_pac.a(rust_mod.o)',
        '# Sections:',
        '# Address\tSize\tSegment\tSection',
        f'0x{text_vmaddr:08X}\t0x{text_size:08X}\t__TEXT\t__text',
        '# Symbols:',
        '# Address\tSize\tFile\tName',
        *sym_lines,
        '',
    ])
    return image, link_map, tramp_addrs, fn_meta


def expected_branch(is_blr: bool, pc: int, target: int) -> int:
    delta = (target - pc) >> 2
    return (0x94000000 if is_blr else 0x14000000) | (delta & 0x3FFFFFF)


class RustPacRewriteTests(unittest.TestCase):
    def test_rewrites_blr_and_tail_br_while_preserving_jump_tables_and_x30(self):
        functions = [
            # 1. C object [1]: indirect blr/br must NOT be rewritten
            ('_c_helper_untouched', 1, [
                enc_blr(8),
                enc_br(3),
            ]),
            # 2. Rust indirect call `blr x8`, `blr x30`, `br x30`, and 1-insn tail call `br x0`
            ('_rust_calls_and_x30', 2, [
                enc_blr(8),
                enc_blr(30),
                enc_br(30),
                enc_br(0),
            ]),
            # 3. Rust vtable tail call: ldp x0, x8, [x1]; ldr x3, [x8, #24]; br x3
            ('_rust_vtable_tail_call', 2, [
                enc_ldp64_off(0, 8, 1, 0),
                enc_ldr64_uimm(3, 8, 24),
                enc_br(3),
            ]),
            # 4. Compressed jump table (rn == rd) with live x16 AND intervening mov (freeze_to_batch_opts / addr2line pattern)
            ('_rust_jt_compressed_rn_eq_rd', 2, [
                enc_lsr64(16, 8, 32),               # live SSA value in x16 across jump table!
                enc_adr(9, 20),
                enc_ldrh_reg_lsl1(10, 11, 8),
                enc_add_shifted64(9, 9, 10, lsl=2),
                enc_mov64(20, 21),                  # scheduled instruction between add and br
                enc_br(9),
                enc_ret(),
            ]),
            # 5. Loop-hoisted jump-table base (rn != rd): adr x12 hoisted before b.eq, add x9, x12, x13, lsl #2 in dispatch block
            ('_rust_jt_loop_hoisted_rn_ne_rd', 2, [
                enc_adr(12, 24),
                enc_b_cond(0, 16),                  # b.eq across basic block boundary
                enc_ldrb_reg(13, 11, 10),
                enc_add_shifted64(9, 12, 13, lsl=2),
                enc_ccmp_imm32(10, 0, nzcv=9, cond=1),  # nzcv=9 must NOT be mistaken for writing x9
                enc_br(9),
                enc_ret(),
            ]),
            # 6. ADRP + LDRSW + ADD (shifted) + BR and ADRP + LDRSW + ADD (extended SXTW) + BR
            ('_rust_jt_adrp_ldrsw_shifted_and_extended', 2, [
                enc_adrp(9, 1),
                enc_add_imm64(9, 9, 0x100),
                enc_ldrsw_reg_lsl2(10, 9, 8),
                enc_add_shifted64(9, 9, 10, lsl=2),
                enc_br(9),
                enc_adrp(14, 1),
                enc_add_imm64(14, 14, 0x200),
                enc_ldrh_reg_lsl1(15, 14, 8),
                enc_add_extended64(14, 14, 15, option=0b101, imm3=2),  # sxth #2
                enc_br(14),
            ]),
            # 7. Negative safety guards:
            #    (a) add x3, ... overwritten by ldr x3, [x8, #24] before br x3 -> tail call (MUST rewrite!)
            #    (b) add x4, ... followed by b.ne (new basic block) before br x4 -> tail call (MUST rewrite!)
            #    (c) add x5, sp, w8, uxtw #2 (SP base) before br x5 -> NOT jump table (MUST rewrite!)
            ('_rust_negative_tail_call_guards', 2, [
                enc_add_shifted64(3, 9, 8, lsl=2),
                enc_ldr64_uimm(3, 10, 24),
                enc_br(3),
                enc_add_shifted64(4, 9, 8, lsl=2),
                enc_b_cond(1, 8),
                enc_br(4),
                enc_add_extended64(5, 31, 8, option=0b010, imm3=2),
                enc_br(5),
            ]),
        ]

        image, link_map, tramps, fn_meta = build_synthetic_macho_and_map(functions)
        orig = bytes(image)
        counts, obj_count = rpr.rewrite_image(image, link_map, 'libnative_metal_v2_ffi_pac.a')

        self.assertEqual(obj_count, 1)
        self.assertEqual(counts, {'blr': 1, 'br': 5, 'jt': 4, 'x30': 2})

        def word_at(fn_name: str, insn_idx: int) -> int:
            _, off = fn_meta[fn_name]
            return struct.unpack_from('<I', image, off + insn_idx * 4)[0]

        def pc_at(fn_name: str, insn_idx: int) -> int:
            pc, _ = fn_meta[fn_name]
            return pc + insn_idx * 4

        # 1. C helper untouched
        self.assertEqual(word_at('_c_helper_untouched', 0), enc_blr(8))
        self.assertEqual(word_at('_c_helper_untouched', 1), enc_br(3))

        # 2. blr x8 & br x0 rewritten; blr/br x30 untouched
        self.assertEqual(word_at('_rust_calls_and_x30', 0), expected_branch(True, pc_at('_rust_calls_and_x30', 0), tramps[8]))
        self.assertEqual(word_at('_rust_calls_and_x30', 1), enc_blr(30))
        self.assertEqual(word_at('_rust_calls_and_x30', 2), enc_br(30))
        self.assertEqual(word_at('_rust_calls_and_x30', 3), expected_branch(False, pc_at('_rust_calls_and_x30', 3), tramps[0]))

        # 3. vtable tail call rewritten
        self.assertEqual(word_at('_rust_vtable_tail_call', 2), expected_branch(False, pc_at('_rust_vtable_tail_call', 2), tramps[3]))

        # 4–6. All 4 intra-function jump-table `br` sites preserved verbatim
        self.assertEqual(word_at('_rust_jt_compressed_rn_eq_rd', 5), enc_br(9))
        self.assertEqual(word_at('_rust_jt_loop_hoisted_rn_ne_rd', 5), enc_br(9))
        self.assertEqual(word_at('_rust_jt_adrp_ldrsw_shifted_and_extended', 4), enc_br(9))
        self.assertEqual(word_at('_rust_jt_adrp_ldrsw_shifted_and_extended', 9), enc_br(14))

        # 7. All 3 negative guard cases rewritten to PAC trampolines
        self.assertEqual(word_at('_rust_negative_tail_call_guards', 2), expected_branch(False, pc_at('_rust_negative_tail_call_guards', 2), tramps[3]))
        self.assertEqual(word_at('_rust_negative_tail_call_guards', 5), expected_branch(False, pc_at('_rust_negative_tail_call_guards', 5), tramps[4]))
        self.assertEqual(word_at('_rust_negative_tail_call_guards', 7), expected_branch(False, pc_at('_rust_negative_tail_call_guards', 7), tramps[5]))

        # 8. Verify CLI invocation produces identical bytes and summary output
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            img_path = td_path / 'NativeAdrenoMetal'
            map_path = td_path / 'NativeAdrenoMetal.map'
            img_path.write_bytes(orig)
            map_path.write_text(link_map)
            proc = subprocess.run(
                [sys.executable, str(SCRIPT), str(img_path), str(map_path), 'libnative_metal_v2_ffi_pac.a'],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertIn('1 blr, 5 br, 4 jt, 2 x30 left (1 objects)', proc.stdout)
            self.assertEqual(img_path.read_bytes(), bytes(image))


if __name__ == '__main__':
    unittest.main()
