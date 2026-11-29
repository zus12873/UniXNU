#!/usr/bin/env python3
"""Route the indirect branches of the linked Rust code of an arm64e image through the stripping trampolines.

  rust-pac-rewrite.py IMAGE MAP ARCHIVE_NAME

rustc's arm64e code calls function pointers with a plain blr/br, which faults on the signed pointers the rest of an arm64e process hands
out (drivers/AdrenoMetal/bridge/RustPacBoundary.c). Every blr Xn and inter-procedural tail-call br Xn inside a function the link map
attributes to an object of ARCHIVE_NAME becomes bl / b to nmb_pac_call_xN (mov x16, xN; xpaci x16; br x16), in place, before the image is
signed. Intra-function jump-table br Xn (whose target is computed via 64-bit ADD register in the same basic block and may keep live SSA
values in x16) and blr/br x30 are left alone and counted."""
import re
import struct
import sys
from pathlib import Path


def is_branch_or_call(word: int) -> bool:
    """Return True if `word` is an A64 branch, call, return, exception, or BTI landing pad."""
    return (
        (word & 0x7C000000) == 0x14000000  # B, BL
        or (word & 0xFF000010) == 0x54000000  # B.cond, BC.cond
        or (word & 0x7E000000) in (0x34000000, 0x36000000)  # CBZ/CBNZ, TBZ/TBNZ
        or (word & 0xFE000000) == 0xD6000000  # BR, BLR, RET, ERET, DRPS, PAC branches
        or (word & 0xFF000000) == 0xD4000000  # SVC, HVC, SMC, BRK, HLT
        or (word & 0xFFFFFF9F) == 0xD503241F  # BTI landing pad
    )


def is_jump_table_add(word: int, reg: int) -> bool:
    """Return True if `word` is a 64-bit ADD (shifted/extended register) computing jump target `Xreg`."""
    if (word & 31) != reg:
        return False
    rn = (word >> 5) & 31
    rm = (word >> 16) & 31
    if rn == 31 or rm == 31:
        return False
    # 64-bit ADD (shifted register): sf=1, op=0, S=0, 01011, shift!=0b11, 0
    if (word & 0xFF200000) == 0x8B000000 and ((word >> 22) & 3) != 3:
        return True
    # 64-bit ADD (extended register): sf=1, op=0, S=0, 01011001, imm3<=4
    if (word & 0xFFE00000) == 0x8B200000 and ((word >> 10) & 7) <= 4:
        return True
    return False


def writes_gpr(word: int, reg: int) -> bool:
    """Return True if A64 instruction `word` writes general-purpose register `Xreg`/`Wreg` (0..30)."""
    if reg >= 31:
        return False
    if (word & 0xFFF00000) == 0xD5300000:  # MRS Xt, <sysreg>
        return (word & 31) == reg
    if (word & 0x1C000000) == 0x10000000:  # Data Processing -- Immediate
        return (word & 31) == reg
    if (word & 0x0E000000) == 0x0A000000:  # Data Processing -- Register
        if (word & 0x7FE00000) in (0x3A000000, 0x7A400000):  # RMIF/SETF*, CCMP/CCMN
            return False
        return (word & 31) == reg
    if (word & 0x0A000000) == 0x08000000:  # Loads and Stores
        is_simd = (word >> 26) & 1
        if ((word >> 24) & 0x3F) == 0x08:  # Exclusive / ordered / CAS
            if ((word >> 22) & 1) == 1:
                if (word & 31) == reg:
                    return True
                if ((word >> 21) & 1) == 1 and ((word >> 10) & 31) == reg:
                    return True
            elif ((word >> 16) & 31) == reg:
                return True
            return False
        if ((word >> 27) & 7) == 5:  # Load/store register pair
            if ((word >> 23) & 3) in (1, 3) and ((word >> 5) & 31) == reg:
                return True
            if ((word >> 22) & 1) == 1 and not is_simd:
                return (word & 31) == reg or ((word >> 10) & 31) == reg
            return False
        if ((word >> 27) & 7) == 3:  # Load register (literal)
            if not is_simd and (word & 0xFF000000) != 0xD8000000:
                return (word & 31) == reg
            return False
        if ((word >> 27) & 7) == 7:  # Load/store register (imm / unscaled / reg / atomic / pac)
            if ((word >> 24) & 3) == 0:
                if ((word >> 21) & 1) == 0 and ((word >> 10) & 3) in (1, 3) and ((word >> 5) & 31) == reg:
                    return True
                if (word & 0xFF200C00) == 0xF8200C00 and ((word >> 5) & 31) == reg:
                    return True
                if not is_simd and ((word >> 21) & 1) == 1 and (word & 0x00000C00) == 0:
                    return (word & 31) == reg
            if not is_simd:
                if (word & 0xFF800000) == 0xF9800000 or (word & 0xFFE00C00) in (0xF8800000, 0xF8A00800):
                    return False  # PRFM
                if (word & 0xFF200400) == 0xF8200400:
                    return (word & 31) == reg
                if ((word >> 22) & 3) != 0:
                    return (word & 31) == reg
        return False
    if (word & 0x0E000000) == 0x0E000000:  # FP/SIMD -> GPR moves/conversions
        if (word & 0xFFE0BC00) in (0x0E003C00, 0x4E003C00, 0x0E002C00, 0x4E002C00):
            return (word & 31) == reg
        if (word & 0x5F20FC00) == 0x1E200000 and ((word >> 19) & 3) == 0 and ((word >> 16) & 7) in (0, 1, 4, 5):
            return (word & 31) == reg
    return False


def is_jump_table_br(data: bytes | bytearray, sym_start_off: int, br_off: int, reg: int) -> bool:
    """Return True if `br Xreg` at `br_off` is an intra-function jump-table dispatch."""
    for off in range(br_off - 4, sym_start_off - 4, -4):
        word = struct.unpack_from('<I', data, off)[0]
        if is_branch_or_call(word):
            return False
        if is_jump_table_add(word, reg):
            return True
        if writes_gpr(word, reg):
            return False
    return False


def rewrite_image(data: bytearray, link_map: str, archive: str) -> tuple[dict[str, int], int]:
    files, text, symbols, part = set(), None, [], None
    for line in link_map.splitlines():
        if line.startswith('# Object files:'): part = 'files'; continue
        if line.startswith('# Sections:'): part = 'sections'; continue
        if line.startswith('# Symbols:'): part = 'symbols'; continue
        if line.startswith('# Dead Stripped'): part = None; continue
        if line.startswith('#') or not line.strip(): continue
        if part == 'files':
            m = re.match(r'\[\s*(\d+)\]\s+(.*)$', line)
            if m and archive in m.group(2): files.add(int(m.group(1)))
        elif part == 'sections':
            f = line.split()
            if len(f) >= 4 and f[2] == '__TEXT' and f[3] == '__text': text = (int(f[0], 16), int(f[1], 16))
        elif part == 'symbols':
            m = re.match(r'(0x[0-9A-Fa-f]+)\s+(0x[0-9A-Fa-f]+)\s+\[\s*(\d+)\]\s+(.*)$', line)
            if m: symbols.append((int(m.group(1), 16), int(m.group(2), 16), int(m.group(3)), m.group(4)))
    if not files or not text:
        sys.exit('the map names no object of %s or no __TEXT,__text' % archive)
    tramp = {}
    for address, size, index, name in symbols:
        m = re.fullmatch(r'_nmb_pac_call_x(\d+)', name)
        if m: tramp[int(m.group(1))] = address
    if sorted(tramp) != list(range(30)):
        sys.exit('trampolines missing: %s' % sorted(set(range(30)) - set(tramp)))

    # __TEXT segment: virtual address to file offset.
    ncmds = struct.unpack_from('<I', data, 16)[0]
    at, segment = 32, None
    for _ in range(ncmds):
        cmd, size = struct.unpack_from('<II', data, at)
        if cmd == 0x19 and data[at + 8:at + 24].rstrip(b'\0') == b'__TEXT':
            vmaddr, vmsize, fileoff = struct.unpack_from('<QQQ', data, at + 24)
            segment = (vmaddr, vmsize, fileoff)
        at += size
    if segment is None:
        sys.exit('missing __TEXT segment')
    vmaddr, vmsize, fileoff = segment
    lo, hi = text[0], text[0] + text[1]
    counts = {'blr': 0, 'br': 0, 'jt': 0, 'x30': 0}
    for address, size, index, name in symbols:
        if index not in files or not lo <= address < hi:
            continue
        sym_start_off = address - vmaddr + fileoff
        for pc in range(address, min(address + size, hi), 4):
            off = pc - vmaddr + fileoff
            word = struct.unpack_from('<I', data, off)[0]
            kind = {0xD63F0000: 'blr', 0xD61F0000: 'br'}.get(word & 0xFFFFFC1F)
            if not kind:
                continue
            reg = (word >> 5) & 31
            if reg == 30:
                counts['x30'] += 1
                continue
            if kind == 'br' and is_jump_table_br(data, sym_start_off, off, reg):
                counts['jt'] += 1
                continue
            delta = (tramp[reg] - pc) >> 2
            if not -(1 << 25) <= delta < (1 << 25):
                sys.exit('trampoline out of branch range at %#x' % pc)
            struct.pack_into('<I', data, off, (0x94000000 if kind == 'blr' else 0x14000000) | (delta & 0x3FFFFFF))
            counts[kind] += 1
    return counts, len(files)


def main():
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    image, link_map, archive = Path(sys.argv[1]), Path(sys.argv[2]).read_text(errors='replace'), sys.argv[3]
    data = bytearray(image.read_bytes())
    counts, object_count = rewrite_image(data, link_map, archive)
    image.write_bytes(data)
    print('PASS: Rust indirect branches routed through the PAC trampolines: %d blr, %d br, %d jt, %d x30 left (%d objects)'
          % (counts['blr'], counts['br'], counts['jt'], counts['x30'], object_count))


if __name__ == '__main__':
    main()
