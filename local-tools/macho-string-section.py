#!/usr/bin/env python3
"""Say in which segment and section of a Mach-O file each occurrence of a string lies.

    macho-string-section.py MACHO STRING [STRING ...]

MACHO is a 64-bit little-endian Mach-O file or a kernel collection (MH_FILESET), whose entries are named. One line per
occurrence: `STRING: ENTRY:SEGMENT,SECTION at OFFSET`, or `STRING: not found`. A kernel log line reaches the unified log only
when its format lies in __TEXT of the image that logs it (XNU libkern/os/log.c resolve_dso), which is what this is for.
Exits 1 when a string is not found or lies outside every section.
"""
import struct
import sys

LC_SEGMENT_64, LC_FILESET_ENTRY, MH_MAGIC_64 = 0x19, 0x80000035, 0xfeedfacf


def commands(data, base):
    """(command, offset, size) of each load command of the Mach-O header at base."""
    magic, _, _, _, count, _, _, _ = struct.unpack_from('<8I', data, base)
    if magic != MH_MAGIC_64:
        sys.exit(f'no 64-bit little-endian Mach-O header at offset {base}')
    offset = base + 32
    for _ in range(count):
        command, size = struct.unpack_from('<2I', data, offset)
        yield command, offset, size
        offset += size


def sections(data, base, entry):
    """(start, end, 'entry:segment,section') for each section of the Mach-O header at base that has file content."""
    for command, offset, _ in commands(data, base):
        if command != LC_SEGMENT_64:
            continue
        count = struct.unpack_from('<I', data, offset + 64)[0]
        for i in range(count):
            at = offset + 72 + 80 * i
            name = data[at:at + 16].rstrip(b'\0').decode()
            segment = data[at + 16:at + 32].rstrip(b'\0').decode()
            size, start = struct.unpack_from('<QI', data, at + 40)
            if start and size:
                yield start, start + size, f'{entry}:{segment},{name}'


def main():
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    data = open(sys.argv[1], 'rb').read()
    ranges = []
    entries = [(offset, size) for command, offset, size in commands(data, 0) if command == LC_FILESET_ENTRY]
    for offset, size in entries:
        _, fileoff, name_at = struct.unpack_from('<QQI', data, offset + 8)
        name = data[offset + name_at:offset + size].split(b'\0')[0].decode()
        ranges += sections(data, fileoff, name)
    if not entries:
        ranges += sections(data, 0, '-')
    missing = False
    for text in sys.argv[2:]:
        needle, at, found = text.encode(), -1, False
        while (at := data.find(needle, at + 1)) >= 0:
            found = True
            where = [label for start, end, label in ranges if start <= at < end]
            missing |= not where
            print(f'{text}: {where[0] if where else "outside every section"} at {at:#x}')
        if not found:
            missing = True
            print(f'{text}: not found')
    sys.exit(1 if missing else 0)


if __name__ == '__main__':
    main()
