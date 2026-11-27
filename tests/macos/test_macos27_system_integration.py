#!/usr/bin/env python3
"""Check macOS 27.3 owner volume-group parity and credential manager profile settings."""
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest

ROOT = Path(__file__).resolve().parents[2]
PROFILE_DIR = ROOT / 'profiles/os/macos-27.3-26C5035r'
sys.path.insert(0, str(ROOT / 'kits/XnuPrelink'))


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
            'native_owner_macos_data_device_internal',
            'native_owner_macos_volume_group',
            '"VolGroupUUID"',
            '"RoleValue"',
            '"VolGroupMntFromName"',
            '"Physical Interconnect Location"',
            '"Virtual Interface"',
            'attachToParent',
            'native_is_owner_data_mount',
            'native_owner_root_space',
            'native_owner_root_vfsattr',
        ):
            self.assertIn(marker, text)

        # Separate APFS containers have independent overlapping inode numbers (both start at ino 2);
        # advertising VFS MNT_EXT_ROOT_DATA_VOL or VOL_CAP_FMT_VOL_GROUPS causes CarbonCore FileIDMap
        # in coreservicesd to merge their inode namespaces and spin on zero entry refs.
        diff_body = text[text.index('diff --git'):]
        for forbidden in (
            'vfs_setmntsystemdata(',
            'VOL_CAP_FMT_VOL_GROUPS',
            'MNT_DONTBROWSE',
        ):
            self.assertNotIn(forbidden, diff_body)

    def test_credential_manager_prelink_and_in_kernel_engine_defaults(self):
        profile = tomllib.loads((PROFILE_DIR / 'profile.toml').read_text())
        roots = profile['kernel']['prelink']['roots']
        self.assertIn('com.apple.driver.AppleCredentialManager', roots)
        self.assertIn('!com.apple.driver.AppleSEPManager', roots)
        defaults_u32 = profile.get('adt', {}).get('defaults', {}).get('u32', {})
        self.assertEqual(defaults_u32.get('insecure_hpr'), 1)

    def test_fairplay_identity_properties_from_the_k114c_device_tree(self):
        sys.path.insert(0, str(ROOT / 'scripts'))
        from unixnu.devicetree import typed_properties

        adt = tomllib.loads((PROFILE_DIR / 'profile.toml').read_text())['adt']
        defaults = dict(typed_properties({k: v for k, v in adt['defaults'].items() if k in ('u32', 'bytes')}))
        product = dict(typed_properties({k: v for k, v in adt['product'].items() if k in ('u32', 'bytes')}))
        self.assertEqual(defaults.get('fp-identity-scrambler-version'), (2).to_bytes(4, 'little'))
        # Not product-id: with it, Photos turns on full HDR and asks CAMetalLayer for an extended-range format it refuses.
        self.assertNotIn('product-id', product)

    def test_device_tree_property_miss_report_patch(self):
        series = [
            line.strip()
            for line in (PROFILE_DIR / 'patches/xnu/series').read_text().splitlines()
            if line.strip() and not line.strip().startswith('#')
        ]
        entry = '../xnu-12377/iokit-dt-property-miss-report.patch'
        self.assertIn(entry, series)
        text = (PROFILE_DIR / 'patches/xnu-12377/iokit-dt-property-miss-report.patch').read_text()
        added = '\n'.join(line[1:] for line in text.splitlines() if line.startswith('+') and not line.startswith('+++'))
        self.assertIn('+++ b/iokit/Kernel/IORegistryEntry.cpp', text)
        # The ring the board's kern.unixnu_dt_miss reads (DtMissExport.h has the same 64-byte layout).
        for marker in ('struct unixnu_dt_miss unixnu_dt_misses[64];', 'uint32_t unixnu_dt_miss_seq;',
                       'static_assert(sizeof(struct unixnu_dt_miss) == 64',
                       'static_assert(offsetof(struct unixnu_dt_miss, key) == 32'):
            self.assertIn(marker, added)
        # Only a miss of the by-name lookup is noted, after the symbol is released, with the caller's stripped address, and
        # then offered to the board; the default answers nothing and is weak, so a board's strong definition replaces it.
        self.assertIn('if (!obj && aKey) {\n'
                      '\t\tconst void * caller = ptrauth_strip(__builtin_return_address(0), ptrauth_key_return_address);\n\n'
                      '\t\tunixnu_note_dt_miss(this, aKey, caller);\n'
                      '\t\tobj = unixnu_dt_property_fallback(this, aKey, caller);\n\t}', added)
        self.assertIn('extern "C" __attribute__((weak)) OSObject *\nunixnu_dt_property_fallback(', added)
        self.assertIn('\treturn NULL;\n}', added)
        # The writer clears seq before the fields and publishes it last.
        clear, fence, publish = (added.index('os_atomic_store(&slot->seq, 0u, relaxed);'),
                                 added.index('os_atomic_thread_fence(release);'),
                                 added.index('os_atomic_store(&slot->seq, seq, release);'))
        self.assertLess(clear, fence)
        self.assertLess(fence, publish)

    def test_fairplay_user_client_call_report_patch(self):
        series = [
            line.strip()
            for line in (PROFILE_DIR / 'patches/xnu/series').read_text().splitlines()
            if line.strip() and not line.strip().startswith('#')
        ]
        entry = '../xnu-12377/iokit-fairplay-uc-call-report.patch'
        self.assertIn(entry, series)
        # After the common IOUserClient.cpp patches it was made against, before the device's.
        self.assertGreater(series.index(entry), series.index('../xnu-12377/iokit-dt-property-miss-report.patch'))
        text = (PROFILE_DIR / 'patches/xnu-12377/iokit-fairplay-uc-call-report.patch').read_text()
        added = '\n'.join(line[1:] for line in text.splitlines() if line.startswith('+') and not line.startswith('+++'))
        self.assertIn('+++ b/iokit/Kernel/IOUserClient.cpp', text)
        # The arrays the board's kern.unixnu_fp_calls reads (FpCallExport.h has the same 40-byte layout).
        for marker in ('struct unixnu_uc_call unixnu_uc_calls[64];', 'uint32_t unixnu_uc_seq;',
                       'uint32_t unixnu_uc_other_selectors;', 'uint32_t unixnu_uc_sel_calls[64];',
                       'uint32_t unixnu_uc_sel_failures[64];', 'int32_t unixnu_uc_sel_last_failure[64];',
                       'static_assert(sizeof(struct unixnu_uc_call) == 40',
                       'static const char prefix[] = "com_apple_driver_FairPlayIOKit";'):
            self.assertIn(marker, added)
        # Noted after the method returned and the IPC lock was left, for every path into callExternalMethod.
        self.assertIn(' \tipcExit(defaultLocking ? (defaultLockingSingleThreadExternalMethod ? kIPCLockWrite : kIPCLockRead) : '
                      'kIPCLockNone);\n+\tunixnu_note_uc_call(this, selector, args, ret);\n \n \treturn ret;', text)
        # IOUserClient.cpp has no <machine/atomic.h>, so the compiler's own atomics (os_atomic_* did not build, cd45).
        self.assertNotIn('os_atomic_', added)
        clear, fence, publish = (added.index('__atomic_store_n(&slot->seq, 0u, __ATOMIC_RELAXED);'),
                                 added.index('__atomic_thread_fence(__ATOMIC_RELEASE);'),
                                 added.index('__atomic_store_n(&slot->seq, seq, __ATOMIC_RELEASE);'))
        self.assertLess(clear, fence)
        self.assertLess(fence, publish)

    def test_apple_key_store_state_catalog_and_submodule_alignment(self):
        catalog = tomllib.loads((ROOT / 'components.toml').read_text())
        by_id = {c['id']: c for c in catalog['component']}
        self.assertIn('AppleKeyStoreState', by_id)
        aks = by_id['AppleKeyStoreState']
        self.assertIn('macos-27.3-26C5035r', aks['os_abi'])
        head = subprocess.check_output(
            ['git', '-C', str(ROOT / aks['path']), 'rev-parse', 'HEAD'],
            text=True,
        ).strip()
        self.assertEqual(aks['revision'], head)

    def test_fairplay_iokit_prelink_and_vmm_present_filter_patch(self):
        profile = tomllib.loads((PROFILE_DIR / 'profile.toml').read_text())
        roots = profile['kernel']['prelink']['roots']
        self.assertIn('com.apple.driver.FairPlayIOKit', roots)

        series_path = PROFILE_DIR / 'patches/xnu/series'
        entries = [
            line.strip()
            for line in series_path.read_text().splitlines()
            if line.strip() and not line.strip().startswith('#')
        ]
        patch_entry = '../xnu-12377/macos-vmm-present-proc-filter.patch'
        self.assertIn(patch_entry, entries)

        patch_path = PROFILE_DIR / 'patches/xnu-12377/macos-vmm-present-proc-filter.patch'
        self.assertTrue(patch_path.is_file(), f'missing patch: {patch_path}')
        text = patch_path.read_text()
        for marker in (
            '--- a/bsd/kern/hvg_sysctl.c',
            '+++ b/bsd/kern/hvg_sysctl.c',
            'native_vmm_hide_hits',
            'native_vmm_present_hidden_in_list(',
            'PE_parse_boot_arg_str("vmm-hide"',
            'proc_best_name(req->p)',
        ):
            self.assertIn(marker, text)
        diff_body = text[text.index('diff --git'):]
        for forbidden in ('p_comm', 'proc_name_address'):
            self.assertNotIn(forbidden, diff_body)

        kc_path = Path('/Volumes/UniXNUBuild/unixnu-out/ipsw/26C5035r/kernelcache.decompressed')
        if kc_path.is_file():
            from kc_image import Image
            cache = Image(kc_path.read_bytes())
            self.assertIn('com.apple.driver.FairPlayIOKit', cache.entries)

    def test_vmm_hide_matcher_host_execution(self):
        patch_path = PROFILE_DIR / 'patches/xnu-12377/macos-vmm-present-proc-filter.patch'
        self.assertTrue(patch_path.is_file(), f'missing patch: {patch_path}')
        added_lines = [
            line[1:]
            for line in patch_path.read_text().splitlines()
            if line.startswith('+') and not line.startswith('+++')
        ]
        added_src = '\n'.join(added_lines)
        start = added_src.index('static bool\nnative_vmm_present_hidden_in_list(')
        end = added_src.index('\n}\n', start) + 3
        fn_src = added_src[start:end]

        c_driver = (
            '#include <assert.h>\n'
            '#include <stdbool.h>\n'
            '#include <stddef.h>\n'
            '#include <stdio.h>\n'
            '#include <string.h>\n\n'
            + fn_src
            + r'''
int main(void) {
  const char *def = "adid,fairplayd,fairplaydeviceidentityd,akd";
  assert(native_vmm_present_hidden_in_list(def, "adid"));
  assert(native_vmm_present_hidden_in_list(def, "fairplayd"));
  assert(native_vmm_present_hidden_in_list(def, "fairplaydeviceidentityd"));
  assert(native_vmm_present_hidden_in_list(def, "akd"));

  const char *ext = "adid,fairplayd,fairplaydeviceidentityd,akd,appstored,storeaccountd,apsd,identityservicesd";
  assert(native_vmm_present_hidden_in_list(ext, "identityservicesd"));
  assert(native_vmm_present_hidden_in_list(ext, "storeaccountd"));

  assert(!native_vmm_present_hidden_in_list(def, "pakd"));
  assert(!native_vmm_present_hidden_in_list(def, "akd2"));
  assert(!native_vmm_present_hidden_in_list(def, "fairplay"));
  assert(!native_vmm_present_hidden_in_list(def, "fairplaydeviceid"));
  assert(!native_vmm_present_hidden_in_list(def, "myadid"));
  assert(!native_vmm_present_hidden_in_list(def, "watchdogd"));
  assert(!native_vmm_present_hidden_in_list(def, "WindowServer"));
  assert(!native_vmm_present_hidden_in_list(def, ""));
  assert(!native_vmm_present_hidden_in_list(def, NULL));

  assert(!native_vmm_present_hidden_in_list("", "adid"));
  assert(!native_vmm_present_hidden_in_list("0", "adid"));
  assert(!native_vmm_present_hidden_in_list("none", "akd"));
  assert(!native_vmm_present_hidden_in_list(NULL, "adid"));

  const char *commas = ",adid,,akd,";
  assert(!native_vmm_present_hidden_in_list(commas, ""));
  assert(native_vmm_present_hidden_in_list(commas, "adid"));
  assert(native_vmm_present_hidden_in_list(commas, "akd"));
  assert(!native_vmm_present_hidden_in_list(commas, ","));

  puts("PASS: vmm-hide matcher");
  return 0;
}
'''
        )
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / 'matcher.c'
            exe = Path(tmp) / 'matcher'
            src.write_text(c_driver)
            build = subprocess.run(
                ['clang', '-std=c11', '-O1', '-g', '-Wall', '-Wextra', '-Werror',
                 '-fsanitize=address,undefined', str(src), '-o', str(exe)],
                capture_output=True, text=True,
            )
            self.assertEqual(build.returncode, 0, f'compile failed:\n{build.stderr}')
            run = subprocess.run([str(exe)], capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, f'run failed:\n{run.stderr}')
            self.assertIn('PASS: vmm-hide matcher', run.stdout)


    def test_darwin26_pipe2_sets_retval_registers_and_compiles(self):
        series_path = PROFILE_DIR / 'patches/xnu/series'
        entries = [
            line.strip()
            for line in series_path.read_text().splitlines()
            if line.strip() and not line.strip().startswith('#')
        ]
        self.assertIn('arch:../../../patches/xnu-12377/darwin26-syscalls.patch', entries)

        patch_path = ROOT / 'patches/xnu-12377/darwin26-syscalls.patch'
        text = patch_path.read_text()
        self.assertIn('pipe2(proc_t p, struct pipe2_args *uap, int32_t *retval)', text)
        self.assertIn('+\tretval[0] = fds[0];\n+\tretval[1] = fds[1];\n+\treturn 0;', text)

        # Extract pipe2() from the patch and verify arm64e __pipe2 register contract on host.
        sys_pipe_section = text.split('diff --git a/bsd/kern/sys_pipe.c b/bsd/kern/sys_pipe.c', 1)[1]
        sys_pipe_section = sys_pipe_section.split('diff --git ', 1)[0]
        added = '\n'.join(
            line[1:]
            for line in sys_pipe_section.splitlines()
            if line.startswith('+') and not line.startswith('+++')
        )
        start = added.index('int\npipe2(proc_t p,')
        end = added.index('\n}\n', start) + 3
        pipe2_src = added[start:end]

        c_driver = (
            '#include <assert.h>\n'
            '#include <errno.h>\n'
            '#include <stdint.h>\n'
            '#include <stdio.h>\n'
            '#include <string.h>\n'
            '#define O_NONBLOCK 0x0004\n'
            '#define O_CLOEXEC  0x01000000\n'
            '#define O_CLOFORK  0x08000000\n'
            'typedef void *proc_t;\n'
            'typedef void *kauth_cred_t;\n'
            'struct pipe2_args { int32_t *fildes; int flags; };\n'
            'static int copyout_err;\n'
            'static int closed_fds[2];\n'
            'static int closed_cnt;\n'
            'static int pipe_common(proc_t p, int flags, int32_t *retval) {\n'
            '  (void)p; (void)flags;\n'
            '  retval[0] = 11; retval[1] = 12;\n'
            '  return 0;\n'
            '}\n'
            'static int copyout(const void *kaddr, int32_t *uaddr, size_t len) {\n'
            '  if (copyout_err) return copyout_err;\n'
            '  memcpy(uaddr, kaddr, len);\n'
            '  return 0;\n'
            '}\n'
            'static kauth_cred_t current_cached_proc_cred(proc_t p) { return p; }\n'
            'static int close_nocancel(proc_t p, kauth_cred_t c, int fd) {\n'
            '  (void)p; (void)c;\n'
            '  if (closed_cnt < 2) closed_fds[closed_cnt++] = fd;\n'
            '  return 0;\n'
            '}\n\n'
            + pipe2_src
            + r'''
int main(void) {
  int32_t user_fds[2] = {-1, -1};
  int32_t retval[2] = {0, 0};
  struct pipe2_args args = { .fildes = user_fds, .flags = O_CLOEXEC | O_NONBLOCK };

  /* Success: both user_fds and retval[0..1] (x0/x1) receive the allocated descriptors. */
  assert(pipe2(NULL, &args, retval) == 0);
  assert(user_fds[0] == 11 && user_fds[1] == 12);
  assert(retval[0] == 11 && retval[1] == 12);

  /* Invalid flags: rejected with EINVAL without touching retval. */
  retval[0] = 77; retval[1] = 88;
  args.flags = 0x40000000;
  assert(pipe2(NULL, &args, retval) == EINVAL);
  assert(retval[0] == 77 && retval[1] == 88);

  /* copyout fault: closes leaked descriptors and leaves retval untouched. */
  copyout_err = EFAULT;
  closed_cnt = 0;
  args.flags = O_CLOEXEC;
  retval[0] = 0; retval[1] = 0;
  assert(pipe2(NULL, &args, retval) == EFAULT);
  assert(closed_cnt == 2 && closed_fds[0] == 11 && closed_fds[1] == 12);
  assert(retval[0] == 0 && retval[1] == 0);

  puts("PASS: pipe2 retval registers");
  return 0;
}
'''
        )
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / 'pipe2_test.c'
            exe = Path(tmp) / 'pipe2_test'
            src.write_text(c_driver)
            build = subprocess.run(
                ['clang', '-std=c11', '-O1', '-g', '-Wall', '-Wextra', '-Werror',
                 '-fsanitize=address,undefined', str(src), '-o', str(exe)],
                capture_output=True, text=True,
            )
            self.assertEqual(build.returncode, 0, f'compile failed:\n{build.stderr}')
            run = subprocess.run([str(exe)], capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, f'run failed:\n{run.stderr}')
            self.assertIn('PASS: pipe2 retval registers', run.stdout)

    def test_apple_topcase_v2_trackpad_personalities_prelinked(self):
        profile = tomllib.loads((PROFILE_DIR / 'profile.toml').read_text())
        roots = profile['kernel']['prelink']['roots']
        self.assertIn('com.apple.driver.AppleTopCaseDriverV2', roots)
        self.assertNotIn('com.apple.driver.AppleActuatorDriver', roots)

        kc_path = Path('/Volumes/UniXNUBuild/unixnu-out/ipsw/26C5035r/kernelcache.decompressed')
        if kc_path.is_file():
            from fileset_emit import dependency_closure, prelink_info, rebase_collection
            from kc_image import Image
            cache = Image(kc_path.read_bytes())
            closure = dependency_closure(cache, roots)
            rebased, _, _ = rebase_collection(cache, cache.base, closure=closure, roots=roots)
            _, meta = prelink_info(rebased)
            entries = {e['CFBundleIdentifier']: e for e in meta['_PrelinkInfoDictionary']}
            self.assertIn('com.apple.driver.AppleTopCaseDriverV2', entries)
            personalities = entries['com.apple.driver.AppleTopCaseDriverV2'].get('IOKitPersonalities', {})
            self.assertIn('Mac MTP MT - Mac17,11', personalities)
            self.assertIn('Mac MTP MT - TopCase - MTP', personalities)
            for name, item in personalities.items():
                target = item.get('CFBundleIdentifierKernel') or item.get('CFBundleIdentifier')
                self.assertNotIn(
                    target,
                    ('com.apple.driver.AppleActuatorDriver', 'com.apple.driver.AppleUSBTopCaseDriver'),
                    f'dangling personality {name} -> {target} was not pruned',
                )


if __name__ == '__main__':
    unittest.main()
