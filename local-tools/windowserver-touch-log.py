#!/usr/bin/env python3
"""The touch locations WindowServer hit-tested, from the EventLogBinary lines of a unified log capture.

    log show --style compact --info --debug --predicate 'process == "WindowServer"' --start ... > ws.txt     (on the tablet)
    windowserver-touch-log.py ws.txt [FROM TO]                                                                (here)

WindowServer writes its event log as "evB '<hex>'" lines: chunks of "bv41" <u32 size> <u32 packed> <LZ4 block>, or "bv4-" <u32 size>
<bytes> when stored, up to "bv4$". A hit-tested touch is the record 12 30 <u16 tick, 1/24 ms> 0d <u32 context> <u32 window>
<u16 x> <u16 y>, in desktop points. It logs one or two locations per frame, not every contact, so this shows where touches land and
when they start and stop, not how many fingers are down. FROM and TO are times as the log prints them (HH:MM:SS, prefix compare).

The touch driver's own counters are in the board log, which is readable only after the next boot; this reads the running system.
"""
import re
import struct
import sys

LINE = re.compile(r"\S+ (\S+) .*EventLogBinary\] evB '([0-9A-Fa-f ]+)'")
RECORD = re.compile(rb'\x12\x30(..)\x0d(....)(....)(..)(..)', re.S)
DESKTOP = (1600, 1100)   # nothing on this panel's 1524x1016 desktop is beyond these


def lz4_block(data, size):
    """One raw LZ4 block, decoded to `size` bytes."""
    out, at = bytearray(), 0
    while at < len(data):
        token = data[at]
        at += 1
        literals = token >> 4
        if literals == 15:
            while True:
                literals += data[at]
                at += 1
                if data[at - 1] != 255:
                    break
        out += data[at:at + literals]
        at += literals
        if at >= len(data):
            break
        offset = data[at] | data[at + 1] << 8
        at += 2
        length = token & 15
        if length == 15:
            while True:
                length += data[at]
                at += 1
                if data[at - 1] != 255:
                    break
        start = len(out) - offset
        for k in range(length + 4):   # byte by byte: a match may run into the bytes it writes
            out.append(out[start + k])
    return bytes(out[:size])


def blocks(lines):
    """(time, decoded bytes) for each EventLogBinary line."""
    for line in lines:
        found = LINE.match(line)
        if not found:
            continue
        raw, out, at = bytes.fromhex(found[2].replace(' ', '')), b'', 0
        while at + 8 <= len(raw):
            if raw[at:at + 4] == b'bv41':
                size, packed = struct.unpack_from('<II', raw, at + 4)
                out += lz4_block(raw[at + 12:at + 12 + packed], size)
                at += 12 + packed
            elif raw[at:at + 4] == b'bv4-':
                size, = struct.unpack_from('<I', raw, at + 4)
                out += raw[at + 8:at + 8 + size]
                at += 8 + size
            else:
                break
        yield found[1], out


def frames(lines):
    """(time, {tick: [(x, y, window), ...]}) for each line, the locations of a tick in the order logged."""
    for when, data in blocks(lines):
        ticks = {}
        for found in RECORD.finditer(data):
            tick, = struct.unpack('<H', found[1])
            window, = struct.unpack('<I', found[3])
            x, = struct.unpack('<H', found[4])
            y, = struct.unpack('<H', found[5])
            if x <= DESKTOP[0] and y <= DESKTOP[1]:
                ticks.setdefault(tick, []).append((x, y, window))
        yield when, ticks


def changes(lines, start='', stop='~'):
    """One text line whenever the set of locations differs from the one before, within [start, stop]."""
    last = None
    for when, ticks in frames(lines):
        if not start <= when <= stop:
            continue
        for tick in sorted(ticks):
            points = sorted(ticks[tick])
            key = tuple((x, y) for x, y, _ in points)
            if key != last:
                yield f'{when} t+{tick / 24:7.1f}ms {len(points)} ' + ' '.join(f'({x},{y})w{window}' for x, y, window in points)
                last = key


if __name__ == '__main__':
    if len(sys.argv) not in (2, 4):
        raise SystemExit(__doc__)
    with open(sys.argv[1], errors='replace') as capture:
        for text in changes(capture, *sys.argv[2:4]):
            print(text)
