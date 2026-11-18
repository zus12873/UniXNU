#!/usr/bin/env python3
"""Check macOS 27.3 owner volume-group parity and credential manager profile settings."""
from pathlib import Path
import tomllib
import unittest

ROOT = Path(__file__).resolve().parents[2]
PROFILE_DIR = ROOT / 'profiles/os/macos-27.3-26C5035r'


class Macos27SystemIntegrationTest(unittest.TestCase):
    def test_owner_volume_group_patch_is_in_series_and_complete(self):
        series_path = PROFILE_DIR / 'patches/xnu/series'
        entries = [
            line.strip()
            for line in series_path.read_text().splitlines()
            if line.strip() and not line.strip().startswith('#')
        ]
        patch_entry = '../xnu-12377/macos-owner-volume-group.patch'
        self.assertIn(patch_entry, entries)
        self.assertGreater(
            entries.index(patch_entry),
            entries.index('../xnu-12377/macos-droidvm-k27-parity.patch'),
        )
        self.assertGreater(
            entries.index(patch_entry),
            entries.index('../xnu-12377/macos-union-shutdown.patch'),
        )

        patch_path = PROFILE_DIR / 'patches/xnu-12377/macos-owner-volume-group.patch'
        self.assertTrue(patch_path.is_file(), f'missing patch: {patch_path}')
        text = patch_path.read_text()

        for marker in (
            '--- a/bsd/kern/kern_exec.c',
            '--- a/iokit/bsddev/IOKitBSDInit.cpp',
            '--- a/bsd/vfs/vfs_subr.c',
            '--- a/bsd/vfs/vfs_syscalls.c',
            '--- a/bsd/vfs/vfs_attrlist.c',
            'MNT_DONTBROWSE',
            'vfs_setmntsystemdata(data_mount)',
            'native_owner_macos_data_device_internal',
            'native_owner_macos_volume_group',
            '"VolGroupUUID"',
            '"RoleValue"',
            '"VolGroupMntFromName"',
            '"Physical Interconnect Location"',
            '"Virtual Interface"',
            'attachToParent',
            'native_owner_root_space',
            'native_owner_root_vfsattr',
            'VOL_CAP_FMT_VOL_GROUPS',
            'MNTK_SYSTEMDATA',
        ):
            self.assertIn(marker, text)

    def test_credential_manager_prelink_and_in_kernel_engine_defaults(self):
        profile = tomllib.loads((PROFILE_DIR / 'profile.toml').read_text())
        roots = profile['kernel']['prelink']['roots']
        self.assertIn('com.apple.driver.AppleCredentialManager', roots)
        self.assertIn('!com.apple.driver.AppleSEPManager', roots)
        defaults_u32 = profile.get('adt', {}).get('defaults', {}).get('u32', {})
        self.assertEqual(defaults_u32.get('insecure_hpr'), 1)


if __name__ == '__main__':
    unittest.main()
