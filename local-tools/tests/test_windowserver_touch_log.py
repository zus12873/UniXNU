"""windowserver-touch-log.py: the touch locations WindowServer hit-tested, from its EventLogBinary lines."""
from pathlib import Path
import importlib.util
import struct
import unittest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('windowserver_touch_log', ROOT / 'windowserver-touch-log.py')
TOOL = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(TOOL)


def record(tick, context, window, x, y):
    return b'\x12\x30' + struct.pack('<H', tick) + b'\x0d' + struct.pack('<IIHH', context, window, x, y)


def line(when, payload):
    return f"2026-11-17 {when} Df WindowServer[177:9a1] [com.apple.SkyLight:EventLogBinary] evB '{payload.hex(' ').upper()}'\n"


class WindowServerTouchLog(unittest.TestCase):
    def test_lz4_block_copies_literals_and_overlapping_matches(self):
        # "abcd", then eight bytes from four back (the copy overlaps what it writes), then the literal "Z".
        self.assertEqual(TOOL.lz4_block(b'\x44abcd\x04\x00\x10Z', 13), b'abcdabcdabcdZ')
        # A literal run of 20: the token's 15 and one more length byte.
        self.assertEqual(TOOL.lz4_block(b'\xf0\x05' + b'q' * 20, 20), b'q' * 20)

    def test_blocks_join_compressed_and_stored_chunks_of_a_line(self):
        stored = b'bv4-' + struct.pack('<I', 3) + b'xyz'
        packed = b'bv41' + struct.pack('<II', 13, 9) + b'\x44abcd\x04\x00\x10Z'
        lines = [line('22:24:55.471', packed + stored + b'bv4$'), 'unrelated line\n']
        self.assertEqual(list(TOOL.blocks(lines)), [('22:24:55.471', b'abcdabcdabcdZxyz')])

    def test_frames_group_the_locations_by_tick_and_skip_what_is_off_the_desktop(self):
        body = (b'\x00' * 9 + record(240, 0x24503, 0x31, 115, 1015) + b'\x07' + record(240, 7, 55, 1200, 520) +
                record(480, 7, 55, 1201, 521) + record(480, 7, 55, 40000, 3))
        lines = [line('22:24:52.200', b'bv4-' + struct.pack('<I', len(body)) + body)]
        self.assertEqual(list(TOOL.frames(lines)),
                         [('22:24:52.200', {240: [(115, 1015, 0x31), (1200, 520, 55)], 480: [(1201, 521, 55)]})])

    def test_changes_print_a_set_of_locations_once_within_the_time_range(self):
        def body(x):
            return b'\x00' * 9 + record(24, 7, 55, x, 500)
        lines = [line(when, b'bv4-' + struct.pack('<I', len(body(x))) + body(x))
                 for when, x in (('22:24:51.000', 10), ('22:24:52.000', 20), ('22:24:53.000', 20), ('22:24:54.000', 30),
                                 ('22:24:56.000', 40))]
        self.assertEqual(list(TOOL.changes(lines, '22:24:52', '22:24:55')),
                         ['22:24:52.000 t+    1.0ms 1 (20,500)w55', '22:24:54.000 t+    1.0ms 1 (30,500)w55'])


if __name__ == '__main__':
    unittest.main()
