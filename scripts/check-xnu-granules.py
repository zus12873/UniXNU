#!/usr/bin/env python3
"""Compile XNU granule constants (4K BCM2837, 16K BCM2837, VMAPPLE); this is not a kernel build."""
import argparse
import json
from pathlib import Path
import shutil
import struct
import subprocess

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--xnu-source', type=Path, help='XNU source tree (default: .cache/xnu-work if present else refer/xnu)')
parser.add_argument('--output', type=Path, default=Path('build/xnu-granules'), help='Output directory for scratch objects')
parser.add_argument('--require-16k', action='store_true', help='Require patched BCM2837 XNU_NATIVE_16K=1 verification')
args = parser.parse_args()

source = args.xnu_source or (Path('.cache/xnu-work') if Path('.cache/xnu-work/osfmk').is_dir() else Path('refer/xnu'))
output = args.output
output.mkdir(parents=True, exist_ok=True)
compiler = shutil.which('clang')
objcopy = shutil.which('llvm-objcopy') or '/opt/homebrew/opt/llvm/bin/llvm-objcopy'
if not Path(objcopy).is_file():
    raise SystemExit('llvm-objcopy not found')

bcm_header = source / 'pexpert/pexpert/arm64/BCM2837.h'
has_native_16k = bcm_header.is_file() and 'XNU_NATIVE_16K' in bcm_header.read_text()
if args.require_16k and not has_native_16k:
    raise SystemExit(f'{bcm_header} lacks XNU_NATIVE_16K support')

# (name, board_config, extra_flags, shift, tg0, tg1, expected_t0sz, expected_t1sz)
profiles = [
    ('BCM2837', 'BCM2837', ['-DXNU_NATIVE_16K=0'], 12, 0, 2, 26, 26),
    ('VMAPPLE', 'VMAPPLE', [], 14, 2, 1, None, None),
]
if has_native_16k:
    profiles.insert(1, ('BCM2837-16K', 'BCM2837', ['-DXNU_NATIVE_16K=1', '-D__arm64e__=1'], 14, 2, 1, 17, 25))

results = {}
for name, board, extra_flags, shift, tg0, tg1, t0sz, t1sz in profiles:
    checks = [
        '#include <pexpert/arm64/board_config.h>',
        '#include <arm64/proc_reg.h>',
        f'.if ARM_PGSHIFT != {shift}\n.error "page shift"\n.endif',
        f'.if ((TCR_EL1_BOOT >> 14) & 3) != {tg0}\n.error "TG0"\n.endif',
        f'.if ((TCR_EL1_BOOT >> 30) & 3) != {tg1}\n.error "TG1"\n.endif',
    ]
    if t0sz is not None:
        checks.append(f'.if (TCR_EL1_BOOT & 0x3f) != {t0sz}\n.error "T0SZ"\n.endif')
    if t1sz is not None:
        checks.append(f'.if ((TCR_EL1_BOOT >> 16) & 0x3f) != {t1sz}\n.error "T1SZ"\n.endif')
    if name == 'BCM2837-16K':
        checks.append('.if T0SZ_BOOT != 17\n.error "T0SZ_BOOT"\n.endif')
        checks.append('.if T1SZ_BOOT != 25\n.error "T1SZ_BOOT"\n.endif')
        checks.append('#ifdef T0SZ_USER\n.if T0SZ_USER != 17\n.error "T0SZ_USER"\n.endif\n#endif')
    checks.append('.data\n.quad TCR_EL1_BOOT\n.quad ARM_PGBYTES\n')
    path = output / f'{name}.S'
    path.write_text('\n'.join(checks))
    command = [compiler, '--target=aarch64-none-elf', '-D__arm64__=1', '-DKERNEL=1', '-DKERNEL_PRIVATE=1', '-DXNU_KERNEL_PRIVATE=1',
               '-DASSEMBLER', '-D__ASSEMBLER__', f'-DARM64_BOARD_CONFIG_{board}', *extra_flags, '-ffreestanding',
               '-Werror', '-c', '-I', str(source / 'osfmk'),
               '-I', str(source / 'pexpert'), '-I', str(source / 'EXTERNAL_HEADERS'),
               str(path), '-o', str(output / f'{name}.o')]
    subprocess.run(command, check=True)
    binary = output / f'{name}.bin'
    subprocess.run([objcopy, '--dump-section', f'.data={binary}',
                    str(output / f'{name}.o')], check=True)
    tcr, page = struct.unpack('<QQ', binary.read_bytes())
    actual_t0sz, actual_t1sz = tcr & 0x3f, (tcr >> 16) & 0x3f
    results[name] = {'boot_tcr': tcr, 'page_bytes': page, 'tg0': tg0, 'tg1': tg1,
                     't0sz': actual_t0sz, 't1sz': actual_t1sz}
    print(f'{name}: page size {page}, TCR {tcr:#x}, TG0={tg0}, TG1={tg1}, T0SZ={actual_t0sz}, T1SZ={actual_t1sz}')
(output / 'constants.json').write_text(json.dumps(results, indent=2) + '\n')
