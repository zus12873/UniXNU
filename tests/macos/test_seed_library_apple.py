#!/usr/bin/env python3
"""Keep /Library/Apple of the macOS Data seed a real copy of its template.

PackageKit keeps the install sandboxes of Apple-signed packages in /Library/Apple/System/Library/InstallerSandboxes and
their receipts in /Library/Apple/System/Library/Receipts. A link to the read-only system volume there ends every such
install (Command Line Tools, XProtect) with PKInstallErrorDomain code 100.
"""
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[2] / 'scripts/make-macos-data-seed.py'
sys.path.insert(0, str(SOURCE.parent))
spec = importlib.util.spec_from_file_location('seed_library_apple', SOURCE)
seed = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, {'packed_ramdisk': types.ModuleType('packed_ramdisk')}):
    spec.loader.exec_module(seed)

KEXT_PLIST = 'Library/Apple/System/Library/Extensions/Y.kext/Contents/Info.plist'
FILES = (KEXT_PLIST, 'Library/Documentation/a.txt', 'Library/Preferences/p.plist', 'Applications/x')


class SeedLibraryAppleTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.mount = Path(directory.name)
        for relative in FILES:
            (self.mount / relative).parent.mkdir(parents=True, exist_ok=True)
            (self.mount / relative).write_text(relative)
        seed.link_template_directories(self.mount)
        seed.link_template_files(self.mount)

    def test_library_apple_stays_a_real_copy(self):
        self.assertNotIn('Library/Apple', seed.READONLY)
        self.assertFalse((self.mount / 'Library/Apple').is_symlink())
        path = self.mount / KEXT_PLIST
        # No link anywhere from /Library/Apple down to the file: a signed bundle stays whole.
        chain = [self.mount / Path(*Path(KEXT_PLIST).parts[:depth]) for depth in range(2, len(Path(KEXT_PLIST).parts) + 1)]
        self.assertEqual([p for p in chain if p.is_symlink()], [])
        self.assertEqual(path.read_text(), KEXT_PLIST)

    def test_other_readonly_directories_are_still_one_link(self):
        self.assertTrue((self.mount / 'Library/Documentation').is_symlink())
        self.assertEqual(os.readlink(self.mount / 'Library/Documentation'),
                         '/System/Library/Templates/Data/Library/Documentation')
        # Files outside KEEP still become links to their template copy; files below KEEP stay.
        self.assertEqual(os.readlink(self.mount / 'Applications/x'), '/System/Library/Templates/Data/Applications/x')
        self.assertFalse((self.mount / 'Library/Preferences/p.plist').is_symlink())


if __name__ == '__main__':
    unittest.main()
