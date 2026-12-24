#!/usr/bin/env python3
"""Host tests for macos-owner-volume-group-vfs.patch (Plan B VFS virtual volume group)."""
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
PROFILE_DIR = ROOT / 'profiles/os/macos-27.3-26C5035r'
SERIES = PROFILE_DIR / 'patches/xnu/series'
PATCH = PROFILE_DIR / 'patches/xnu-12377/macos-owner-volume-group-vfs.patch'


def extract_vfs_subr_section() -> str:
    text = PATCH.read_text()
    start = text.index('diff --git a/bsd/vfs/vfs_subr.c b/bsd/vfs/vfs_subr.c')
    next_idx = text.find('diff --git ', start + 1)
    return text[start:next_idx] if next_idx != -1 else text[start:]


def extract_core_c() -> str:
    """Extract the verbatim pure C core from the vfs_subr.c hunk of the patch."""
    section = extract_vfs_subr_section()
    added = '\n'.join(
        line[1:]
        for line in section.splitlines()
        if line.startswith('+') and not line.startswith('+++')
    )
    begin = added.index('/* NATIVE_VG_VFS_CORE_BEGIN */')
    end_marker = '/* NATIVE_VG_VFS_CORE_END */'
    end = added.index(end_marker, begin) + len(end_marker)
    return added[begin:end] + '\n'


def extract_full_vfs_subr_vg() -> str:
    """Extract the complete VFS VG implementation (core + runtime + sysctl) from vfs_subr.c."""
    section = extract_vfs_subr_section()
    added = '\n'.join(
        line[1:]
        for line in section.splitlines()
        if line.startswith('+') and not line.startswith('+++')
    )
    begin = added.index('/* NATIVE_VG_VFS_CORE_BEGIN */')
    end_marker = 'NULL, 0, sysctl_vfs_owner_vg_vfs, "A", "");'
    end = added.index(end_marker, begin) + len(end_marker)
    return added[begin:end] + '\n'


HOST_C_PREFIX = r'''
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define MAXPATHLEN 1024

struct direntry {
	uint64_t d_ino;
	uint64_t d_seekoff;
	uint16_t d_reclen;
	uint16_t d_namlen;
	uint8_t  d_type;
	char     d_name[MAXPATHLEN];
};
'''


HOST_C_TESTS = r'''
static void
test_encode_idempotency_and_ranges(void)
{
	const uint64_t samples[] = {
		0ULL,
		1ULL,
		2ULL,
		3ULL,
		0x10ULL,
		0x17ULL,
		0x26f3ULL,
		0x4838ULL,
		0x02192487ULL,
		0x7FFFFFFFULL,
		0xFFFFFFFFULL,
		0x0FFFFFFF00000000ULL,
		0x0FFFFFFF00000001ULL,
		0x0FFFFFFF00000002ULL,
		0x0FFFFFFF00000017ULL,
		0x0FFFFFFF00000019ULL,
		0x0FFFFFFF000b512cULL,
		0x0FFFFFFFFFFFFFFFULL,
		0x0FFFFFFE00000000ULL,
		0x0FFFFFFE00000002ULL,
		0x0FFFFFFE00000010ULL,
		0x0FFFFFFEFFFFFFFFULL,
		0x0FFFFFFD00000000ULL,
		0x0FFFFFFD00000002ULL,
		0x0FFFFFFD00000010ULL,
		0x0FFFFFFDFFFFFFFFULL,
		0x0FFFFFFC00000005ULL,
		0x123456789ABCDEF0ULL,
		0x8000000000000001ULL,
		UINT64_MAX,
	};
	const enum native_vg_role roles[] = {
		NATIVE_VG_ROLE_NONE,
		NATIVE_VG_ROLE_SYS_TOP,
		NATIVE_VG_ROLE_SYS_BASE,
		NATIVE_VG_ROLE_DATA,
	};

	for (size_t r = 0; r < sizeof(roles) / sizeof(roles[0]); r++) {
		for (size_t i = 0; i < sizeof(samples) / sizeof(samples[0]); i++) {
			bool a1 = false, a2 = false;
			uint64_t e1 = native_vg_encode_ino_pure(roles[r], samples[i], &a1);
			uint64_t e2 = native_vg_encode_ino_pure(roles[r], e1, &a2);
			assert(e1 == e2);
			assert(a1 == a2);
		}
	}

	/* Spot-check exact Apple Silicon + tablet encoding rules. */
	bool anom = true;
	assert(native_vg_encode_ino_pure(NATIVE_VG_ROLE_SYS_TOP, 0ULL, &anom) == 0ULL && !anom);
	assert(native_vg_encode_ino_pure(NATIVE_VG_ROLE_SYS_TOP, 2ULL, &anom) == 2ULL && !anom);
	assert(native_vg_encode_ino_pure(NATIVE_VG_ROLE_SYS_TOP, 0x10ULL, &anom) == 0x0FFFFFFE00000010ULL && !anom);
	assert(native_vg_encode_ino_pure(NATIVE_VG_ROLE_SYS_TOP, 0xFFFFFFFFULL, &anom) == 0x0FFFFFFEFFFFFFFFULL && !anom);
	assert(native_vg_encode_ino_pure(NATIVE_VG_ROLE_SYS_TOP, 0x0FFFFFFF00000019ULL, &anom) == 0x0FFFFFFF00000019ULL && anom);

	assert(native_vg_encode_ino_pure(NATIVE_VG_ROLE_SYS_BASE, 0ULL, &anom) == 0ULL && !anom);
	assert(native_vg_encode_ino_pure(NATIVE_VG_ROLE_SYS_BASE, 2ULL, &anom) == 2ULL && !anom);
	assert(native_vg_encode_ino_pure(NATIVE_VG_ROLE_SYS_BASE, 0x0FFFFFFF00000019ULL, &anom) == 0x0FFFFFFF00000019ULL && !anom);
	assert(native_vg_encode_ino_pure(NATIVE_VG_ROLE_SYS_BASE, 0x0FFFFFFF000b512cULL, &anom) == 0x0FFFFFFF000b512cULL && !anom);
	assert(native_vg_encode_ino_pure(NATIVE_VG_ROLE_SYS_BASE, 0x10ULL, &anom) == 0x0FFFFFFD00000010ULL && !anom);
	assert(native_vg_encode_ino_pure(NATIVE_VG_ROLE_SYS_BASE, 0xFFFFFFFFULL, &anom) == 0x0FFFFFFDFFFFFFFFULL && !anom);
	assert(native_vg_encode_ino_pure(NATIVE_VG_ROLE_SYS_BASE, NATIVE_VG_DATA_ROOT_INO, &anom) == NATIVE_VG_DATA_ROOT_INO && anom);
	assert(native_vg_encode_ino_pure(NATIVE_VG_ROLE_SYS_BASE, 0x0FFFFFFE00000010ULL, &anom) == 0x0FFFFFFE00000010ULL && anom);

	assert(native_vg_encode_ino_pure(NATIVE_VG_ROLE_DATA, 0ULL, &anom) == 0ULL && !anom);
	assert(native_vg_encode_ino_pure(NATIVE_VG_ROLE_DATA, 2ULL, &anom) == NATIVE_VG_DATA_ROOT_INO && !anom);
	assert(native_vg_encode_ino_pure(NATIVE_VG_ROLE_DATA, NATIVE_VG_DATA_ROOT_INO, &anom) == NATIVE_VG_DATA_ROOT_INO && !anom);
	assert(native_vg_encode_ino_pure(NATIVE_VG_ROLE_DATA, 0x26f3ULL, &anom) == 0x26f3ULL && !anom);
	assert(native_vg_encode_ino_pure(NATIVE_VG_ROLE_DATA, 0xFFFFFFFFULL, &anom) == 0xFFFFFFFFULL && !anom);
	assert(native_vg_encode_ino_pure(NATIVE_VG_ROLE_DATA, 0x0FFFFFFF00000017ULL, &anom) == 0x0FFFFFFF00000017ULL && anom);
	assert(native_vg_encode_ino_pure(NATIVE_VG_ROLE_DATA, 0x0FFFFFFE00000010ULL, &anom) == 0x0FFFFFFE00000010ULL && anom);

	/* Positive int64_t sign invariant across all valid encoded IDs. */
	const uint64_t valid_lows[] = { 1ULL, 2ULL, 3ULL, 0x10ULL, 0x26f3ULL, 0x02192487ULL, 0x7FFFFFFFULL, 0xFFFFFFFFULL };
	for (size_t i = 0; i < sizeof(valid_lows) / sizeof(valid_lows[0]); i++) {
		uint64_t v = valid_lows[i];
		uint64_t et = native_vg_encode_ino_pure(NATIVE_VG_ROLE_SYS_TOP, v, &anom);
		assert(!anom && (int64_t)et > 0);
		uint64_t eb = native_vg_encode_ino_pure(NATIVE_VG_ROLE_SYS_BASE, v, &anom);
		assert(!anom && (int64_t)eb > 0);
		uint64_t ed = native_vg_encode_ino_pure(NATIVE_VG_ROLE_DATA, v, &anom);
		assert(!anom && (int64_t)ed > 0);
		if (v != 2ULL) {
			uint64_t en = native_vg_encode_ino_pure(NATIVE_VG_ROLE_SYS_BASE, NATIVE_VG_SYS_BASE_NATIVE | v, &anom);
			assert(!anom && (int64_t)en > 0);
		}
	}
}

static void
test_bijection_disjointness_and_decode_roundtrip(void)
{
	struct item {
		enum native_vg_role src_role;
		uint64_t raw_ino;
		uint64_t encoded;
		bool expect_root;
		enum native_vg_role expect_target;
	};
	const uint64_t low_ids[] = { 1ULL, 3ULL, 0x10ULL, 0x19ULL, 0x26f3ULL, 0x000b512cULL, 0xFFFFFFFFULL };
	struct item items[64];
	size_t n = 0;

	/* Unified "/" root (ino=2) */
	items[n++] = (struct item){ NATIVE_VG_ROLE_SYS_TOP, 2ULL, native_vg_encode_ino_pure(NATIVE_VG_ROLE_SYS_TOP, 2ULL, NULL), true, NATIVE_VG_ROLE_SYS_TOP };
	/* Data root (ino=2 -> 0x0FFFFFFF00000002) */
	items[n++] = (struct item){ NATIVE_VG_ROLE_DATA, 2ULL, native_vg_encode_ino_pure(NATIVE_VG_ROLE_DATA, 2ULL, NULL), true, NATIVE_VG_ROLE_DATA };

	for (size_t i = 0; i < sizeof(low_ids) / sizeof(low_ids[0]); i++) {
		uint64_t v = low_ids[i];
		items[n++] = (struct item){ NATIVE_VG_ROLE_SYS_TOP, v, native_vg_encode_ino_pure(NATIVE_VG_ROLE_SYS_TOP, v, NULL), false, NATIVE_VG_ROLE_SYS_TOP };
		items[n++] = (struct item){ NATIVE_VG_ROLE_SYS_BASE, NATIVE_VG_SYS_BASE_NATIVE | v, native_vg_encode_ino_pure(NATIVE_VG_ROLE_SYS_BASE, NATIVE_VG_SYS_BASE_NATIVE | v, NULL), false, NATIVE_VG_ROLE_SYS_BASE };
		items[n++] = (struct item){ NATIVE_VG_ROLE_SYS_BASE, v, native_vg_encode_ino_pure(NATIVE_VG_ROLE_SYS_BASE, v, NULL), false, NATIVE_VG_ROLE_SYS_BASE };
		items[n++] = (struct item){ NATIVE_VG_ROLE_DATA, v, native_vg_encode_ino_pure(NATIVE_VG_ROLE_DATA, v, NULL), false, NATIVE_VG_ROLE_DATA };
	}

	/* Pairwise disjoint encoded IDs across all mounts and domains. */
	for (size_t i = 0; i < n; i++) {
		for (size_t j = i + 1; j < n; j++) {
			assert(items[i].encoded != items[j].encoded);
		}
	}

	/* Round-trip decode from all 3 lookup roles (realfsid = 0). */
	const enum native_vg_role lookup_roles[] = {
		NATIVE_VG_ROLE_SYS_TOP,
		NATIVE_VG_ROLE_SYS_BASE,
		NATIVE_VG_ROLE_DATA,
	};
	for (size_t l = 0; l < 3; l++) {
		enum native_vg_role lr = lookup_roles[l];
		for (size_t i = 0; i < n; i++) {
			enum native_vg_role target = NATIVE_VG_ROLE_NONE;
			uint64_t raw = 0;
			bool use_root = false;
			int err = native_vg_decode_route(lr, items[i].encoded, 0, &target, &raw, &use_root);
			if (items[i].encoded == NATIVE_VG_DATA_ROOT_INO && lr != NATIVE_VG_ROLE_DATA) {
				assert(err == ENOENT);
			} else {
				assert(err == 0);
				assert(target == items[i].expect_target);
				assert(raw == items[i].raw_ino);
				assert(use_root == items[i].expect_root);
			}
		}
	}

	/* realfsid != 0 (FSOPT_ISREALFSID) on objid=2 keeps lookup_role's own root. */
	for (size_t l = 0; l < 3; l++) {
		enum native_vg_role target = NATIVE_VG_ROLE_NONE;
		uint64_t raw = 0;
		bool use_root = false;
		assert(native_vg_decode_route(lookup_roles[l], 2ULL, 1, &target, &raw, &use_root) == 0);
		assert(target == lookup_roles[l] && raw == 2ULL && use_root == true);
	}

	/* Error cases must return ENOENT cleanly. */
	const uint64_t bad_ids[] = {
		0ULL,
		0x0FFFFFFE00000000ULL,
		0x0FFFFFFE00000002ULL,
		0x0FFFFFFD00000000ULL,
		0x0FFFFFFD00000002ULL,
		0x0FFFFFFF00000000ULL,
		0x0FFFFFFC00000010ULL,
		0x1000000000000001ULL,
		0x8000000000000010ULL,
		UINT64_MAX,
	};
	for (size_t i = 0; i < sizeof(bad_ids) / sizeof(bad_ids[0]); i++) {
		for (size_t l = 0; l < 3; l++) {
			enum native_vg_role target = NATIVE_VG_ROLE_NONE;
			uint64_t raw = 0;
			bool use_root = false;
			assert(native_vg_decode_route(lookup_roles[l], bad_ids[i], 0, &target, &raw, &use_root) == ENOENT);
		}
	}
	enum native_vg_role target = NATIVE_VG_ROLE_NONE;
	uint64_t raw = 0;
	bool use_root = false;
	assert(native_vg_decode_route(NATIVE_VG_ROLE_NONE, 2ULL, 0, &target, &raw, &use_root) == ENOENT);
	assert(native_vg_decode_route(NATIVE_VG_ROLE_DATA, 2ULL, 0, NULL, &raw, &use_root) == ENOENT);
	assert(native_vg_decode_route(NATIVE_VG_ROLE_DATA, 2ULL, 0, &target, NULL, &use_root) == ENOENT);
	assert(native_vg_decode_route(NATIVE_VG_ROLE_DATA, 2ULL, 0, &target, &raw, NULL) == ENOENT);
}

static size_t
append_dirent(uint8_t *buf, size_t off, uint64_t ino, uint64_t seekoff, uint8_t type, const char *name)
{
	size_t hdr = offsetof(struct direntry, d_name);
	size_t nlen = strlen(name);
	size_t rec = (hdr + nlen + 1 + 7) & ~(size_t)7;
	memset(buf + off, 0, rec);
	struct direntry de;
	memset(&de, 0, hdr);
	de.d_ino = ino;
	de.d_seekoff = seekoff;
	de.d_reclen = (uint16_t)rec;
	de.d_namlen = (uint16_t)nlen;
	de.d_type = type;
	memcpy(buf + off, &de, hdr);
	memcpy(buf + off + hdr, name, nlen + 1);
	return off + rec;
}

static void
test_direntry_rewriter(void)
{
	uint8_t buf[1024];
	memset(buf, 0xAA, sizeof(buf));
	size_t off = 0;
	size_t o0 = off; off = append_dirent(buf, off, 2ULL, 0x1111ULL, 4, ".");
	size_t o1 = off; off = append_dirent(buf, off, 2ULL, 0x2222ULL, 4, "..");
	size_t o2 = off; off = append_dirent(buf, off, 0x10ULL, 0x3333ULL, 4, "System");
	size_t o3 = off; off = append_dirent(buf, off, 0ULL, 0x4444ULL, 0, "deleted");
	size_t o4 = off; off = append_dirent(buf, off, 0x20ULL, 0x5555ULL, 4, "Library");
	size_t o5 = off; off = append_dirent(buf, off, 0x0FFFFFFE00000099ULL, 0x6666ULL, 8, "already");
	size_t o6 = off; off = append_dirent(buf, off, 0x1234000000000001ULL, 0x7777ULL, 8, "anom");

	uint64_t rewritten = 99, anom = 99;
	size_t consumed = native_vg_rewrite_direntries64(buf, off, NATIVE_VG_ROLE_SYS_TOP, &rewritten, &anom);
	assert(consumed == off);
	assert(rewritten == 2ULL); /* System and Library */
	assert(anom == 1ULL);      /* anom */

	const struct { size_t pos; uint64_t exp_ino; uint64_t exp_seek; const char *name; } check[] = {
		{ o0, 2ULL, 0x1111ULL, "." },
		{ o1, 2ULL, 0x2222ULL, ".." },
		{ o2, 0x0FFFFFFE00000010ULL, 0x3333ULL, "System" },
		{ o3, 0ULL, 0x4444ULL, "deleted" },
		{ o4, 0x0FFFFFFE00000020ULL, 0x5555ULL, "Library" },
		{ o5, 0x0FFFFFFE00000099ULL, 0x6666ULL, "already" },
		{ o6, 0x1234000000000001ULL, 0x7777ULL, "anom" },
	};
	for (size_t i = 0; i < sizeof(check) / sizeof(check[0]); i++) {
		uint64_t got_ino = 0, got_seek = 0;
		memcpy(&got_ino, buf + check[i].pos + offsetof(struct direntry, d_ino), sizeof(got_ino));
		memcpy(&got_seek, buf + check[i].pos + offsetof(struct direntry, d_seekoff), sizeof(got_seek));
		assert(got_ino == check[i].exp_ino);
		assert(got_seek == check[i].exp_seek);
		assert(strcmp((const char *)(buf + check[i].pos + offsetof(struct direntry, d_name)), check[i].name) == 0);
	}

	/* Idempotency on second pass: zero rewrites. */
	uint64_t rewritten2 = 99, anom2 = 99;
	assert(native_vg_rewrite_direntries64(buf, off, NATIVE_VG_ROLE_SYS_TOP, &rewritten2, &anom2) == off);
	assert(rewritten2 == 0ULL && anom2 == 1ULL);

	/* Malformed buffers: reclen=0 (must terminate!), reclen < min_rec, truncated trailing entry, NULL/0. */
	uint8_t bad[64];
	memset(bad, 0, sizeof(bad));
	assert(native_vg_rewrite_direntries64(bad, sizeof(bad), NATIVE_VG_ROLE_SYS_TOP, &rewritten, &anom) == 0);
	assert(rewritten == 0 && anom == 0);

	uint16_t small_rec = 8;
	memcpy(bad + offsetof(struct direntry, d_reclen), &small_rec, sizeof(small_rec));
	assert(native_vg_rewrite_direntries64(bad, sizeof(bad), NATIVE_VG_ROLE_SYS_TOP, &rewritten, &anom) == 0);

	uint16_t huge_rec = 128;
	memcpy(bad + offsetof(struct direntry, d_reclen), &huge_rec, sizeof(huge_rec));
	assert(native_vg_rewrite_direntries64(bad, sizeof(bad), NATIVE_VG_ROLE_SYS_TOP, &rewritten, &anom) == 0);

	/* Valid record followed by truncated trailing bytes. */
	uint8_t mix[128];
	size_t m = append_dirent(mix, 0, 0x42ULL, 0x9999ULL, 8, "ok");
	memset(mix + m, 0x55, 10);
	assert(native_vg_rewrite_direntries64(mix, m + 10, NATIVE_VG_ROLE_SYS_TOP, &rewritten, &anom) == m);
	assert(rewritten == 1ULL && anom == 0ULL);
	uint64_t got_ino = 0;
	memcpy(&got_ino, mix + offsetof(struct direntry, d_ino), sizeof(got_ino));
	assert(got_ino == 0x0FFFFFFE00000042ULL);

	assert(native_vg_rewrite_direntries64(NULL, 64, NATIVE_VG_ROLE_SYS_TOP, &rewritten, &anom) == 0);
	assert(native_vg_rewrite_direntries64(mix, 0, NATIVE_VG_ROLE_SYS_TOP, &rewritten, &anom) == 0);
	assert(native_vg_rewrite_direntries64(mix, m, NATIVE_VG_ROLE_NONE, &rewritten, &anom) == 0);

	/* sys_base directory enumeration: low-bit inodes must match attribute encoding (0x0FFFFFFD|low),
	 * native 0x0FFFFFFF... inodes stay verbatim, root 2 stays 2, and second pass is idempotent. */
	uint8_t sbuf[1024];
	size_t soff = 0;
	const struct { uint64_t raw; uint64_t exp; const char *name; } sb_cases[] = {
		{ 0ULL,                 0ULL,                 "zero" },
		{ 1ULL,                 0x0FFFFFFD00000001ULL, "low1" },
		{ 2ULL,                 2ULL,                 "." },
		{ 3ULL,                 0x0FFFFFFD00000003ULL, "low3" },
		{ 0x10ULL,              0x0FFFFFFD00000010ULL, "low10" },
		{ 0x7FFFFFFFULL,        0x0FFFFFFD7FFFFFFFULL, "low7f" },
		{ 0xFFFFFFFFULL,        0x0FFFFFFDFFFFFFFFULL, "lowff" },
		{ 0x0FFFFFFF00000019ULL,0x0FFFFFFF00000019ULL, "nat19" },
		{ 0x0FFFFFFFFFFFFFFFULL,0x0FFFFFFFFFFFFFFFULL, "natff" },
		{ 0x0FFFFFFD00000042ULL,0x0FFFFFFD00000042ULL, "idemp" },
		{ 0x0FFFFFFF00000002ULL,0x0FFFFFFF00000002ULL, "anemd" },
	};
	size_t sb_pos[sizeof(sb_cases) / sizeof(sb_cases[0])];
	for (size_t i = 0; i < sizeof(sb_cases) / sizeof(sb_cases[0]); i++) {
		sb_pos[i] = soff;
		soff = append_dirent(sbuf, soff, sb_cases[i].raw, 0xA000ULL + i, 8, sb_cases[i].name);
	}
	uint64_t sb_rw = 99, sb_an = 99;
	assert(native_vg_rewrite_direntries64(sbuf, soff, NATIVE_VG_ROLE_SYS_BASE, &sb_rw, &sb_an) == soff);
	assert(sb_rw == 5ULL); /* low1, low3, low10, low7f, lowff */
	assert(sb_an == 1ULL); /* 0x0FFFFFFF00000002 anomaly */
	for (size_t i = 0; i < sizeof(sb_cases) / sizeof(sb_cases[0]); i++) {
		uint64_t dirent_ino = 0;
		memcpy(&dirent_ino, sbuf + sb_pos[i] + offsetof(struct direntry, d_ino), sizeof(dirent_ino));
		bool a = false;
		uint64_t attr_ino = native_vg_encode_ino_pure(NATIVE_VG_ROLE_SYS_BASE, sb_cases[i].raw, &a);
		assert(dirent_ino == sb_cases[i].exp);
		assert(dirent_ino == attr_ino);
	}
	/* Idempotent on second pass. */
	assert(native_vg_rewrite_direntries64(sbuf, soff, NATIVE_VG_ROLE_SYS_BASE, &sb_rw, &sb_an) == soff);
	assert(sb_rw == 0ULL && sb_an == 1ULL);
}

int
main(void)
{
	test_encode_idempotency_and_ranges();
	test_bijection_disjointness_and_decode_roundtrip();
	test_direntry_rewriter();
	puts("PASS: owner-vg-vfs core C tests");
	return 0;
}
'''



def extract_syscalls_hunk(marker: str) -> str:
    patch_text = PATCH.read_text()
    sys_start = patch_text.index('diff --git a/bsd/vfs/vfs_syscalls.c b/bsd/vfs/vfs_syscalls.c')
    sys_next = patch_text.find('diff --git ', sys_start + 1)
    sys_section = patch_text[sys_start:sys_next] if sys_next != -1 else patch_text[sys_start:]
    for h in sys_section.split('\n@@ ')[1:]:
        if marker in h:
            out = []
            for ln in h.splitlines()[1:]:
                if ln.startswith('+') and not ln.startswith('+++'):
                    out.append(ln[1:])
                elif ln.startswith(' '):
                    if ln[1:].strip() in ('#if CONFIG_TRIGGERS', '#endif /* MAC */'):
                        continue
                    out.append(ln[1:])
            return '\n'.join(out) + '\n'
    raise AssertionError(f'missing hunk for {marker}')


def extract_file_hunk(file_rel: str, marker: str, patch_override: str | None = None) -> str:
    patch_text = patch_override if patch_override is not None else PATCH.read_text()
    hdr = f'diff --git a/{file_rel} b/{file_rel}'
    start = patch_text.index(hdr)
    nxt = patch_text.find('diff --git ', start + 1)
    section = patch_text[start:nxt] if nxt != -1 else patch_text[start:]
    for h in section.split('\n@@ ')[1:]:
        if marker in h:
            out = []
            for ln in h.splitlines()[1:]:
                if ln.startswith('+') and not ln.startswith('+++'):
                    out.append(ln[1:])
                elif ln.startswith(' '):
                    if ln[1:].strip() in ('#if CONFIG_TRIGGERS', '#endif /* MAC */', '#endif /* !XNU_TARGET_OS_OSX */'):
                        continue
                    out.append(ln[1:])
            return '\n'.join(out) + '\n'
    raise AssertionError(f'missing hunk for {file_rel}: {marker}')


def extract_vnode_h_vg_flags() -> tuple[str, dict[str, int]]:
    hunk = extract_file_hunk('bsd/sys/vnode.h', 'VA_NATIVE_VG_RAW')
    lines = []
    vals: dict[str, int] = {}
    for ln in hunk.splitlines():
        m = re.match(r'^#define\s+(VA_NATIVE_VG_\w+)\s+(0x[0-9a-fA-F]+)', ln.strip())
        if m:
            lines.append(ln.strip())
            vals[m.group(1)] = int(m.group(2), 16)
    expected = {'VA_NATIVE_VG_RAW', 'VA_NATIVE_VG_DATA_FSID', 'VA_NATIVE_VG_ENCODED'}
    if set(vals.keys()) != expected:
        raise AssertionError(f'expected {expected} in bsd/sys/vnode.h hunk, got {vals}')
    return '\n'.join(lines), vals


class OwnerVolumeGroupVfsTest(unittest.TestCase):
    def test_patch_series_ordering_and_static_invariants(self):
        self.assertTrue(PATCH.is_file(), f'missing patch: {PATCH}')
        entries = [
            line.strip()
            for line in SERIES.read_text().splitlines()
            if line.strip() and not line.strip().startswith('#')
        ]
        vg_vfs_entry = '../xnu-12377/macos-owner-volume-group-vfs.patch'
        self.assertEqual(entries.count(vg_vfs_entry), 1)
        self.assertGreater(
            entries.index(vg_vfs_entry),
            entries.index('../xnu-12377/macos-owner-volume-group.patch'),
        )
        if '../xnu-12377/macos-materialize-library-apple.patch' in entries:
            self.assertGreater(
                entries.index(vg_vfs_entry),
                entries.index('../xnu-12377/macos-materialize-library-apple.patch'),
            )

        text = PATCH.read_text()
        diff_body = text[text.index('diff --git'):]
        added = '\n'.join(
            line[1:]
            for line in diff_body.splitlines()
            if line.startswith('+') and not line.startswith('+++')
        )

        # All 7 required XNU source files must be patched.
        for file_hdr in (
            '--- a/bsd/kern/kern_exec.c',
            '--- a/bsd/vfs/vfs_subr.c',
            '--- a/bsd/vfs/kpi_vfs.c',
            '--- a/bsd/vfs/vfs_attrlist.c',
            '--- a/bsd/vfs/vfs_syscalls.c',
            '--- a/bsd/vfs/vfs_lookup.c',
            '--- a/bsd/vfs/vfs_vnops.c',
        ):
            self.assertIn(file_hdr, diff_body)

        # Default disabled (owner-vg-vfs=0) and key architectural hooks.
        for marker in (
            'static TUNABLE(uint32_t, native_owner_vg_vfs, "owner-vg-vfs", 0);',
            'static struct native_vg_ctx * _Atomic native_vg_ctx_ptr;',
            'MNT_DONTBROWSE',
            'vfs_setmntsystemdata(data_mount)',
            'VOL_CAP_FMT_VOL_GROUPS',
            'native_vg_on_unmount(mp)',
            'native_vg_on_unmount_begin(mp)',
            'native_vg_on_unmount_abort(mp)',
            'vg_role == 1 || vg_role == 2',
            'native_vg_rewrite_dirent64_buf(vg_kbuf, nread, vg_role);',
            'native_vg_encode_vattr(',
            'native_vg_encode_vattr_snapshot(',
            'kalloc_data_tag(',
            'mount_t pack_mp = is_realdev ?',
            'native_vg_vattr_has_data_fsid(',
            '(needsrealdev != 0 || !native_vg_vattr_has_data_fsid(vp->v_mount, &va))',
            'VATTR_RETURN(vap, va_fsid64, dfsid);',
            'mount_t ext_mp = mp != NULL ? mp : (vp != NULL ? vp->v_mount : current_uthread()->uu_native_union_bulk);',
            'abp->actual.forkattr |= ATTR_CMNEXT_REALDEVID;',
            'abp->actual.forkattr |= ATTR_CMNEXT_REALFSID;',
            'VA_NATIVE_VG_RAW',
            'VA_NATIVE_VG_DATA_FSID',
            'VA_NATIVE_VG_ENCODED',
            'native_vg_encode_ino_for_mount_uncond(',
            'VATTR_IS_SUPPORTED(vap, va_devid)',
            'const bool vg_raw = (vap->va_vaflags & VA_NATIVE_VG_RAW) != 0;',
            'vap->va_vaflags &= ~(VA_NATIVE_VG_RAW | VA_NATIVE_VG_DATA_FSID | VA_NATIVE_VG_ENCODED);',
            'vap->va_vaflags &= ~(VA_NATIVE_VG_ENCODED | VA_NATIVE_VG_DATA_FSID);',
            'native_vg_mounts_same_group(',
            'VATTR_IS_SUPPORTED(&lva, va_fileid)',
            'native_vg_fsgetpath_raw(ctx, link_vp->v_mount, next_linkid',
            'orig_linkid = vg_raw_linkid_valid ? vg_raw_linkid : 0;',
            'native_vg_vnode_from_raw_id(',
            'native_vg_vget(',
            'native_vg_rewrite_dirent64_buf(',
            'mount_list_lock();',
            'mount_iterref(scan, 1)',
            'vfs_busy(target_mp, LK_NOWAIT)',
            'mount_iterdrop(target_mp)',
            'vfs_unbusy(target_mp)',
            '__DATA_CONST,__const',
            'SYSCTL_PROC(_vfs, OID_AUTO, owner_vg_vfs,',
        ):
            self.assertIn(marker, added)

        # Single consolidated sysctl node (never 4 separate SYSCTL_* nodes).
        sysctl_defs = re.findall(r'\bSYSCTL_(?:PROC|INT|UINT|LONG|QUAD|STRING|OID)\s*\(', added)
        self.assertEqual(len(sysctl_defs), 1, f'expected 1 consolidated SYSCTL node, found {sysctl_defs}')

        # Must never cache bare dereferenceable mount_t pointers in ctx or call panic().
        ctx_start = added.index('struct native_vg_ctx {')
        ctx_end = added.index('};', ctx_start) + 2
        ctx_body = added[ctx_start:ctx_end]
        self.assertNotIn('mount_t', ctx_body)
        self.assertNotIn('struct mount', ctx_body)
        self.assertNotIn('panic(', added)
        self.assertNotIn('kalloc_data(', added, 'use kalloc_data_tag() to avoid 32 B __DATA,__data site overhead')
        self.assertNotIn('unmount_callback(', diff_body, 'dounmount() must be the single unmount authority')

        # Verify every unified diff hunk header matches exact old/new line counts and offsets.
        diff_lines = diff_body.splitlines()
        hunk_re = re.compile(r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@')
        idx = 0
        cum_delta = 0
        hunk_count = 0
        while idx < len(diff_lines):
            line = diff_lines[idx]
            if line.startswith('diff --git '):
                cum_delta = 0
                idx += 1
                continue
            m = hunk_re.match(line)
            if m:
                hunk_count += 1
                old_start = int(m.group(1))
                old_exp = int(m.group(2)) if m.group(2) is not None else 1
                new_start = int(m.group(3))
                new_exp = int(m.group(4)) if m.group(4) is not None else 1
                self.assertEqual(
                    new_start, old_start + cum_delta,
                    f'hunk offset mismatch at {line}',
                )
                old_cnt = 0
                new_cnt = 0
                j = idx + 1
                while j < len(diff_lines):
                    hl = diff_lines[j]
                    if hl.startswith('diff --git ') or hl.startswith('@@ '):
                        break
                    if hl.startswith(' '):
                        old_cnt += 1
                        new_cnt += 1
                    elif hl.startswith('-'):
                        old_cnt += 1
                    elif hl.startswith('+'):
                        new_cnt += 1
                    elif hl.startswith('\\'):
                        pass
                    else:
                        break
                    j += 1
                self.assertEqual(old_cnt, old_exp, f'old line count mismatch at {line}')
                self.assertEqual(new_cnt, new_exp, f'new line count mismatch at {line}')
                cum_delta += (new_cnt - old_cnt)
                idx = j
                continue
            idx += 1
        self.assertGreaterEqual(hunk_count, 10)
        self.assertIn('diff --git a/bsd/miscfs/nullfs/null_vnops.c b/bsd/miscfs/nullfs/null_vnops.c', diff_body)
        # Verify VA_NATIVE_VG_* flags extracted from bsd/sys/vnode.h are non-zero, pairwise disjoint, and disjoint from XNU VA_*.
        _, vg_flag_vals = extract_vnode_h_vg_flags()
        # bsd/sys/vnode.h: "The low 16 bits are reserved for the ioflags being passed for
        # truncation operations." + the XNU VA_* control flags in bits 16..24.
        xnu_va_mask = 0x01FF0000 | 0x0000FFFF
        seen_bits = 0
        for name, val in vg_flag_vals.items():
            self.assertNotEqual(val, 0, f'{name} must be non-zero')
            self.assertEqual(val & (val - 1), 0, f'{name} must be a single bit: {hex(val)}')
            self.assertEqual(val & xnu_va_mask, 0, f'{name} overlaps XNU VA_* bits or reserved low 16 bits: {hex(val)}')
            # va_vaflags is a signed int: the flag must be a positive value within INT_MAX.
            self.assertLessEqual(val, 0x7FFFFFFF, f'{name} does not fit in int va_vaflags: {hex(val)}')
            self.assertEqual(val & seen_bits, 0, f'{name} overlaps another VA_NATIVE_VG_* bit: {hex(val)}')
            seen_bits |= val
        # A VG flag moved into the reserved low 16 bits must be rejected by the mask.
        self.assertNotEqual(0x00000001 & xnu_va_mask, 0)

    def test_arm64e_core_segment_budget(self):
        vg_flags_c, _ = extract_vnode_h_vg_flags()
        full_vg = extract_full_vfs_subr_vg()
        hunk_dirent_pre = extract_syscalls_hunk('vg_role == 1 || vg_role == 2')
        hunk_dirent_post = extract_syscalls_hunk('native_vg_rewrite_dirent64_buf(vg_kbuf, nread, vg_role)')

        def compile_arm64e_and_measure(c_src, td, name):
            c_path = Path(td) / f'{name}.c'
            o_path = Path(td) / f'{name}.o'
            c_path.write_text(c_src)
            subprocess.run(
                [
                    'clang',
                    '-arch', 'arm64e',
                    '-std=c11',
                    '-O2',
                    '-Wall', '-Wextra', '-Werror',
                    '-Wshorten-64-to-32',
                    '-Wsign-conversion',
                    '-Wstrict-prototypes',
                    '-Wmissing-prototypes',
                    '-c', str(c_path),
                    '-o', str(o_path),
                ],
                check=True,
            )
            size_out = subprocess.check_output(['size', '-m', str(o_path)], text=True)
            nm_out = subprocess.check_output(['nm', '-gU', str(o_path)], text=True)
            nm_all = subprocess.check_output(['nm', str(o_path)], text=True)
            sections = {}
            for m in re.finditer(r'Section \(([^,]+),\s*([^)]+)\):\s*(\d+)', size_out):
                sections[(m.group(1).strip(), m.group(2).strip())] = int(m.group(3))
            return sections, size_out, nm_out, nm_all

        vg_prefix = r"""
#include <errno.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/queue.h>

#define MAXPATHLEN 1024
#ifndef __unused
#define __unused __attribute__((unused))
#endif
#ifndef __probable
#define __probable(x)   __builtin_expect(!!(x), 1)
#endif
#ifndef __improbable
#define __improbable(x) __builtin_expect(!!(x), 0)
#endif

#define MNTK_UNMOUNT 0x01000000U
#define MNT_LDEAD    0x00000100U
#define MNT_LUNMOUNT 0x00000002U
#define LK_NOWAIT    1
#define Z_WAITOK     0x0000
#define Z_ZERO       0x0004
#define VM_KERN_MEMORY_FILE 20

typedef int64_t ino64_t;
typedef struct { int32_t val[2]; } fsid_t;
typedef struct vnode *vnode_t;
typedef struct mount *mount_t;
struct vfs_context { int dummy; };
typedef struct vfs_context *vfs_context_t;

struct direntry {
	uint64_t d_ino;
	uint64_t d_seekoff;
	uint16_t d_reclen;
	uint16_t d_namlen;
	uint8_t  d_type;
	char     d_name[MAXPATHLEN];
};
struct vfsstatfs { fsid_t f_fsid; };
struct mount {
	TAILQ_ENTRY(mount) mnt_list;
	struct vfsstatfs mnt_vfsstat;
	uint32_t mnt_kern_flag;
	uint32_t mnt_lflag;
};
#define VA_REALFSID             0x00200000
__VG_VNODE_H_FLAGS__
struct vnode_attr {
	uint64_t va_active;
	uint64_t va_supported;
	int      va_vaflags;
	uint64_t va_fileid;
	uint64_t va_linkid;
	uint64_t va_parentid;
	uint32_t va_fsid;
	fsid_t   va_fsid64;
	uint32_t va_devid;
};
#define VNODE_ATTR_va_fileid   (1ULL << 0)
#define VNODE_ATTR_va_linkid   (1ULL << 1)
#define VNODE_ATTR_va_parentid (1ULL << 2)
#define VNODE_ATTR_va_fsid     (1ULL << 3)
#define VNODE_ATTR_va_fsid64   (1ULL << 4)
#define VNODE_ATTR_va_devid    (1ULL << 5)
#define VATTR_IS_ACTIVE(v, a)    (((v)->va_active & VNODE_ATTR_ ## a) != 0)
#define VATTR_IS_SUPPORTED(v, a) (((v)->va_supported & VNODE_ATTR_ ## a) != 0)
#define VATTR_RETURN(v, a, x)    do { (v)->a = (x); (v)->va_supported |= VNODE_ATTR_ ## a; } while (0)

#define os_atomic_load(p, m)        atomic_load_explicit((p), memory_order_acquire)
#define os_atomic_store(p, v, m)    atomic_store_explicit((p), (v), memory_order_release)
#define os_atomic_inc(p, m)         atomic_fetch_add_explicit((p), 1ULL, memory_order_relaxed)
#define os_atomic_add(p, v, m)      atomic_fetch_add_explicit((p), (v), memory_order_relaxed)
#define os_atomic_cmpxchg(p, e, v, m) ({ \
	__typeof__(e) __e = (e); \
	atomic_compare_exchange_strong_explicit((p), &__e, (v), memory_order_acq_rel, memory_order_acquire); \
})

/* Non-const external-linkage tunable in __DATA_CONST,__const so -O2 cannot constant-fold it to 0. */
#define TUNABLE(t, v, k, d) const volatile t v __attribute__((section("__DATA_CONST,__const"))) = (d)
struct sysctl_oid { int dummy; };
struct sysctl_req { int dummy; };
extern int SYSCTL_OUT(struct sysctl_req *req, const void *buf, size_t len);
#define SYSCTL_PROC(p, n, name, k, a1, a2, fn, fmt, desc) \
	int (*const keep_sysctl_##name)(struct sysctl_oid *, void *, int, struct sysctl_req *) \
	    __attribute__((section("__DATA_CONST,__const"))) = (fn)

/* Realistic XNU kalloc_data() trap: non-foldable 32-byte __DATA,__data site if accidentally called. */
extern void *__kalloc_data_ext(size_t sz, int fl, int tag);
extern void *__kalloc_data_ext_site(size_t sz, int fl, void *site);
#define kalloc_data_tag(sz, fl, tag) __kalloc_data_ext((sz), (fl), (tag))
#define kalloc_data(sz, fl) ({ \
	static uint64_t __site[4] __attribute__((used)) = { 1, 2, 3, 4 }; \
	__kalloc_data_ext_site((sz), (fl), &__site[0]); \
})

extern TAILQ_HEAD(, mount) mountlist;
extern void mount_list_lock(void);
extern void mount_list_unlock(void);
extern int mount_iterref(mount_t mp, int locked);
extern void mount_iterdrop(mount_t mp);
extern int vfs_busy(mount_t mp, int flags);
extern void vfs_unbusy(mount_t mp);
extern int VFS_ROOT(mount_t mp, vnode_t *vpp, vfs_context_t ctx);
extern int VFS_VGET(mount_t mp, ino64_t ino, vnode_t *vpp, vfs_context_t ctx);
"""

        dirent_prefix = r"""
#include <errno.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define XNU_TARGET_OS_OSX 1
#define VNODE_READDIR_EXTENDED 0x0001
#define UIO_SYSSPACE 2
#define UIO_READ 0
#define Z_WAITOK 0
#define VM_KERN_MEMORY_FILE 20
#define CAST_USER_ADDR_T(p) ((uintptr_t)(p))

typedef uintptr_t user_addr_t;
typedef size_t user_size_t;
typedef ptrdiff_t user_ssize_t;
typedef struct mount *mount_t;
struct vnode { mount_t v_mount; };
typedef struct vnode *vnode_t;
struct fileglob { int64_t fg_offset; };
struct fileproc { struct fileglob *fp_glob; };
typedef struct uio *uio_t;
struct vfs_context { int dummy; };
typedef struct vfs_context *vfs_context_t;

extern void *__kalloc_data_ext(size_t sz, int fl, int tag);
extern void *__kalloc_data_ext_site(size_t sz, int fl, void *site);
#define kalloc_data_tag(sz, fl, tag) __kalloc_data_ext((sz), (fl), (tag))
#define kalloc_data(sz, fl) ({ \
	static uint64_t __site[4] __attribute__((used)) = { 1, 2, 3, 4 }; \
	__kalloc_data_ext_site((sz), (fl), &__site[0]); \
})
extern void kfree_data(void *p, size_t sz);
extern uio_t uio_createwithbuffer(int n, int64_t off, int sp, int rw, void *buf, size_t bsz);
extern void uio_addiov(uio_t u, user_addr_t base, size_t len);
extern user_ssize_t uio_resid(uio_t u);
extern int64_t uio_offset(uio_t u);
extern int vnode_put(vnode_t vp);
extern int copyout(const void *kaddr, user_addr_t uaddr, size_t len);
extern int vnode_readdir64(vnode_t vp, uio_t auio, int flags, int *eofflag, int *numdirent, vfs_context_t ctx);
extern int VNOP_READDIR(vnode_t vp, uio_t auio, int flags, int *eofflag, int *numdirent, vfs_context_t ctx);

int budget_getdirentries_common(vnode_t vp, struct fileproc *fp, user_addr_t bufp, user_size_t bufsize,
    int spacetype, int flags, int *eofflag);
int budget_getdirentries_common(vnode_t vp, struct fileproc *fp, user_addr_t bufp, user_size_t bufsize,
    int spacetype, int flags, int *eofflag)
{
	int numdirent = 0;
	char uio_buf[64];
	uio_t auio = NULL;
	struct vfs_context context = { 0 };
	int error = 0;
	int64_t loff = 0;
"""

        dirent_body = (
            dirent_prefix
            + hunk_dirent_pre
            + "\t\tfp->fp_glob->fg_offset = uio_offset(auio);\n\t} else {\n"
            + hunk_dirent_post
            + "\t}\nout:\n\treturn error;\n}\n"
        )

        with tempfile.TemporaryDirectory(prefix='vg-vfs-size-') as td:
            # 1. Positive control: vfs_subr.c VG implementation
            vg_prefix = vg_prefix.replace('__VG_VNODE_H_FLAGS__', vg_flags_c)
            sections, size_out, _, nm_all = compile_arm64e_and_measure(vg_prefix + '\n' + full_vg, td, 'vg_full')
            self.assertIn('_native_vg_ctx_ptr', nm_all, f'_native_vg_ctx_ptr was optimized away!\n{nm_all}')
            data_data = sections.get(('__DATA', '__data'), 0)
            data_bytes = sum(v for (seg, _), v in sections.items() if seg == '__DATA')
            self.assertEqual(data_data, 0, f'expected 0 B in __DATA,__data, got {data_data} B:\n{size_out}')
            self.assertEqual(data_bytes, 8, f'expected exact 8 B in __DATA (_native_vg_ctx_ptr), got {data_bytes} B:\n{size_out}')
            self.assertEqual(sections.get(('__TEXT', '__cstring'), 0), 0, f'expected 0 B in __TEXT,__cstring:\n{size_out}')
            self.assertGreater(sections.get(('__DATA_CONST', '__const'), 0), 0)

            # 2. Positive control: getdirentries_common() second allocation site
            d_sections, d_size_out, _, _ = compile_arm64e_and_measure(dirent_body, td, 'vg_dirent')
            d_data_bytes = sum(v for (seg, _), v in d_sections.items() if seg == '__DATA')
            self.assertEqual(d_data_bytes, 0, f'expected 0 B in __DATA for getdirentries_common, got {d_data_bytes} B:\n{d_size_out}')

            # 3. Negative controls: reverting kalloc_data_tag -> kalloc_data MUST breach __DATA,__data budget (>= 32 B)
            neg_vg = re.sub(r'kalloc_data_tag\(([^,]+),\s*([^,]+),\s*VM_KERN_MEMORY_FILE\)', r'kalloc_data(\1, \2)', full_vg)
            self.assertNotEqual(neg_vg, full_vg)
            neg_vg_sec, neg_vg_out, _, _ = compile_arm64e_and_measure(vg_prefix + '\n' + neg_vg, td, 'vg_full_neg')
            self.assertGreaterEqual(
                neg_vg_sec.get(('__DATA', '__data'), 0), 32,
                f'negative control failed: untagged kalloc_data in vfs_subr did not emit >= 32 B __DATA,__data:\n{neg_vg_out}',
            )

            neg_dir = re.sub(r'kalloc_data_tag\(([^,]+),\s*([^,]+),\s*VM_KERN_MEMORY_FILE\)', r'kalloc_data(\1, \2)', dirent_body)
            self.assertNotEqual(neg_dir, dirent_body)
            neg_dir_sec, neg_dir_out, _, _ = compile_arm64e_and_measure(neg_dir, td, 'vg_dirent_neg')
            self.assertGreaterEqual(
                neg_dir_sec.get(('__DATA', '__data'), 0), 32,
                f'negative control failed: untagged kalloc_data in getdirentries_common did not emit >= 32 B __DATA,__data:\n{neg_dir_out}',
            )

    def test_host_c_core_asan_ubsan(self):
        core_src = extract_core_c()
        driver = HOST_C_PREFIX + '\n' + core_src + '\n' + HOST_C_TESTS
        with tempfile.TemporaryDirectory(prefix='vg-vfs-host-') as td:
            c_path = Path(td) / 'vg_vfs_test.c'
            exe_path = Path(td) / 'vg_vfs_test'
            c_path.write_text(driver)
            build = subprocess.run(
                [
                    'clang',
                    '-std=c11',
                    '-O1', '-g',
                    '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=address,undefined',
                    '-fno-omit-frame-pointer',
                    str(c_path),
                    '-o', str(exe_path),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(build.returncode, 0, f'compile failed:\n{build.stderr}')
            run = subprocess.run([str(exe_path)], capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, f'run failed:\n{run.stderr}')
            self.assertIn('PASS: owner-vg-vfs core C tests', run.stdout)

    def test_host_runtime_state_machine_asan_ubsan(self):
        vg_flags_c, _ = extract_vnode_h_vg_flags()
        full_vg = extract_full_vfs_subr_vg()
        harness = r'''
#include <assert.h>
#include <errno.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/queue.h>

#define MAXPATHLEN 1024
#ifndef __unused
#define __unused __attribute__((unused))
#endif
#ifndef __probable
#define __probable(x)   __builtin_expect(!!(x), 1)
#endif
#ifndef __improbable
#define __improbable(x) __builtin_expect(!!(x), 0)
#endif

#define MNTK_UNMOUNT 0x01000000U
#define MNT_LDEAD    0x00000100U
#define MNT_LUNMOUNT 0x00000002U
#define LK_NOWAIT    1
#define Z_WAITOK     0x0000
#define Z_ZERO       0x0004
#define VM_KERN_MEMORY_FILE 20

typedef int64_t ino64_t;
typedef struct { int32_t val[2]; } fsid_t;
typedef struct vnode *vnode_t;
typedef struct mount *mount_t;
struct vfs_context { int dummy; };
typedef struct vfs_context *vfs_context_t;

struct direntry {
	uint64_t d_ino;
	uint64_t d_seekoff;
	uint16_t d_reclen;
	uint16_t d_namlen;
	uint8_t  d_type;
	char     d_name[MAXPATHLEN];
};

struct vfsstatfs { fsid_t f_fsid; };
struct mount {
	TAILQ_ENTRY(mount) mnt_list;
	struct vfsstatfs mnt_vfsstat;
	uint32_t mnt_kern_flag;
	uint32_t mnt_lflag;
	int id;
	int iterref_fail;
	int busy_fail;
};
struct vnode {
	mount_t mp;
	uint64_t ino;
	bool is_root;
};
#define VA_REALFSID             0x00200000
__VG_VNODE_H_FLAGS__
struct vnode_attr {
	uint64_t va_active;
	uint64_t va_supported;
	int      va_vaflags;
	uint64_t va_fileid;
	uint64_t va_linkid;
	uint64_t va_parentid;
	uint32_t va_fsid;
	fsid_t   va_fsid64;
	uint32_t va_devid;
};

#define VNODE_ATTR_va_fileid   (1ULL << 0)
#define VNODE_ATTR_va_linkid   (1ULL << 1)
#define VNODE_ATTR_va_parentid (1ULL << 2)
#define VNODE_ATTR_va_fsid     (1ULL << 3)
#define VNODE_ATTR_va_fsid64   (1ULL << 4)
#define VNODE_ATTR_va_devid    (1ULL << 5)
#define VATTR_IS_ACTIVE(v, a)    (((v)->va_active & VNODE_ATTR_ ## a) != 0)
#define VATTR_IS_SUPPORTED(v, a) (((v)->va_supported & VNODE_ATTR_ ## a) != 0)
#define VATTR_RETURN(v, a, x)    do { (v)->a = (x); (v)->va_supported |= VNODE_ATTR_ ## a; } while (0)

#define os_atomic_load(p, m)        atomic_load_explicit((p), memory_order_acquire)
#define os_atomic_store(p, v, m)    atomic_store_explicit((p), (v), memory_order_release)
#define os_atomic_inc(p, m)         atomic_fetch_add_explicit((p), 1ULL, memory_order_relaxed)
#define os_atomic_add(p, v, m)      atomic_fetch_add_explicit((p), (v), memory_order_relaxed)
#define os_atomic_cmpxchg(p, e, v, m) ({ 	__typeof__(e) __e = (e); 	atomic_compare_exchange_strong_explicit((p), &__e, (v), memory_order_acq_rel, memory_order_acquire); })

#define TUNABLE(t, v, k, d) t v = (d)
struct sysctl_oid { int dummy; };
struct sysctl_req { char out[128]; size_t outlen; };
#define SYSCTL_OUT(req, buf, len) ({ \
	size_t __n = (len) < sizeof((req)->out) ? (len) : sizeof((req)->out); \
	memcpy((req)->out, (buf), __n); \
	(req)->outlen = __n; \
	0; \
})
#define SYSCTL_PROC(p, n, name, k, a1, a2, fn, fmt, desc) \
	static int (*const g_sysctl_handler)(struct sysctl_oid *, void *, int, struct sysctl_req *) = (fn)

static TAILQ_HEAD(, mount) mountlist = TAILQ_HEAD_INITIALIZER(mountlist);
static int g_list_lock = 0;
static int g_iterref_bal = 0;
static int g_busy_bal = 0;
static int g_max_concurrent_busy = 0;
static int g_kalloc_cnt = 0;
static bool g_kalloc_fail = false;
static struct vnode g_res_vp;

static void *kalloc_data_tag(size_t sz, int fl, int tag) {
	(void)fl;
	(void)tag;
	if (g_kalloc_fail) return NULL;
	g_kalloc_cnt++;
	return calloc(1, sz);
}
static void mount_list_lock(void) {
	/* Never hold any mount's mnt_rwlock when acquiring mount_list_lock in native_vg_vget! */
	assert(g_list_lock == 0 && g_busy_bal == 0);
	g_list_lock++;
}
static void mount_list_unlock(void) { assert(g_list_lock == 1); g_list_lock--; }
static int mount_iterref(mount_t mp, int locked) {
	assert(locked == 1 && g_list_lock == 1);
	if (mp->iterref_fail) return EBUSY;
	g_iterref_bal++;
	return 0;
}
static void mount_iterdrop(mount_t mp) { (void)mp; g_iterref_bal--; assert(g_iterref_bal >= 0); }
static int vfs_busy(mount_t mp, int flags) {
	assert(flags == LK_NOWAIT && g_list_lock == 0);
	if (mp->busy_fail) return EBUSY;
	g_busy_bal++;
	if (g_busy_bal > g_max_concurrent_busy) {
		g_max_concurrent_busy = g_busy_bal;
	}
	/* Strictly forbid nested vfs_busy across two mounts (AB-BA mnt_rwlock deadlock guard). */
	assert(g_busy_bal == 1);
	return 0;
}
static void vfs_unbusy(mount_t mp) { (void)mp; g_busy_bal--; assert(g_busy_bal >= 0); }
static int VFS_ROOT(mount_t mp, vnode_t *vpp, vfs_context_t ctx) {
	(void)ctx;
	g_res_vp = (struct vnode){ .mp = mp, .ino = 2, .is_root = true };
	*vpp = &g_res_vp;
	return 0;
}
static int VFS_VGET(mount_t mp, ino64_t ino, vnode_t *vpp, vfs_context_t ctx) {
	(void)ctx;
	g_res_vp = (struct vnode){ .mp = mp, .ino = (uint64_t)ino, .is_root = false };
	*vpp = &g_res_vp;
	return 0;
}
''' + '\n' + full_vg + r'''
static int call_vg_vget(mount_t mp, uint64_t objid, int realfsid, vnode_t *vpp) {
	/* Simulate mount_lookupby_volfsid(..., 1) acquiring caller's vfs_busy(mp). */
	g_busy_bal++;
	if (g_busy_bal > g_max_concurrent_busy) {
		g_max_concurrent_busy = g_busy_bal;
	}
	assert(g_busy_bal == 1);
	int err = native_vg_vget(mp, objid, realfsid, vpp, NULL);
	/* native_vg_vget must consume caller's busy ref on every exit path! */
	assert(g_list_lock == 0 && g_iterref_bal == 0 && g_busy_bal == 0);
	return err;
}

static void read_sysctl(char *dst, size_t n) {
	struct sysctl_req req;
	memset(&req, 0, sizeof(req));
	assert(g_sysctl_handler(NULL, NULL, 0, &req) == 0);
	assert(req.outlen > 0 && req.outlen <= n);
	memcpy(dst, req.out, req.outlen);
}

int main(void) {
	struct mount sys_top  = { .mnt_vfsstat = { .f_fsid = { .val = { 0x01000013, 26 } } }, .id = 1 };
	struct mount sys_base = { .mnt_vfsstat = { .f_fsid = { .val = { 0x01000011, 26 } } }, .id = 2 };
	struct mount data_mp  = { .mnt_vfsstat = { .f_fsid = { .val = { 0x01000012, 26 } } }, .id = 3 };
	struct mount other_mp = { .mnt_vfsstat = { .f_fsid = { .val = { 0x01000099, 26 } } }, .id = 4 };
	TAILQ_INSERT_TAIL(&mountlist, &sys_base, mnt_list);
	TAILQ_INSERT_TAIL(&mountlist, &sys_top, mnt_list);
	TAILQ_INSERT_TAIL(&mountlist, &data_mp, mnt_list);
	TAILQ_INSERT_TAIL(&mountlist, &other_mp, mnt_list);

	char sbuf[128];

	/* 1. Default owner-vg-vfs=0: disabled, zero kalloc, zero interference. */
	assert(!native_vg_vfs_enabled());
	assert(!native_vg_vfs_activate(&sys_top, &sys_base, &data_mp));
	assert(!native_vg_on_unmount_begin(&data_mp));
	native_vg_on_unmount_abort(&data_mp);
	native_vg_on_unmount(&data_mp);
	assert(g_kalloc_cnt == 0);
	assert(native_vg_mount_role(&sys_top) == 0);
	assert(native_vg_mount_role(&data_mp) == 0);
	read_sysctl(sbuf, sizeof(sbuf));
	assert(strcmp(sbuf, "0 vget=0 dirent=0 anom=0") == 0);

	/* 2. OOM on activate stays safely deactivated. */
	native_owner_vg_vfs = 1;
	assert(native_vg_vfs_enabled());
	g_kalloc_fail = true;
	assert(!native_vg_vfs_activate(&sys_top, &sys_base, &data_mp));
	assert(native_vg_mount_role(&data_mp) == 0);
	g_kalloc_fail = false;

	/* 3. Activate 3-mount volume group. */
	assert(native_vg_vfs_activate(&sys_top, &sys_base, &data_mp));
	assert(g_kalloc_cnt == 1);
	assert(native_vg_mount_role(&sys_top) == NATIVE_VG_ROLE_SYS_TOP);
	assert(native_vg_mount_role(&sys_base) == NATIVE_VG_ROLE_SYS_BASE);
	assert(native_vg_mount_role(&data_mp) == NATIVE_VG_ROLE_DATA);
	assert(native_vg_mount_role(&other_mp) == NATIVE_VG_ROLE_NONE);
	assert(native_vg_mount_role(NULL) == NATIVE_VG_ROLE_NONE);

	fsid_t dfsid = {{0}};
	assert(native_vg_get_data_fsid(&dfsid));
	assert(dfsid.val[0] == 0x01000012 && dfsid.val[1] == 26);

	/* 4. vnode_getattr encoding: normal vs VA_REALFSID. */
	struct vnode_attr va = {
		.va_active = VNODE_ATTR_va_fileid | VNODE_ATTR_va_parentid | VNODE_ATTR_va_fsid | VNODE_ATTR_va_fsid64 | VNODE_ATTR_va_devid,
		.va_supported = VNODE_ATTR_va_fileid | VNODE_ATTR_va_parentid | VNODE_ATTR_va_fsid | VNODE_ATTR_va_fsid64 | VNODE_ATTR_va_devid,
		.va_fileid = 0x10ULL,
		.va_parentid = 2ULL,
		.va_fsid = 0x01000013,
		.va_fsid64 = { .val = { 0x01000013, 26 } },
		.va_devid = 0x01000013,
	};
	native_vg_encode_vattr(&sys_top, &va, false);
	assert(va.va_fileid == 0x0FFFFFFE00000010ULL);
	assert(va.va_parentid == 2ULL);
	assert(va.va_fsid == 0x01000012 && va.va_fsid64.val[0] == 0x01000012 && va.va_devid == 0x01000012);

	/* With realfsid=true: IDs still encoded, fsid preserved. */
	va.va_vaflags = 0;
	va.va_fileid = 0x10ULL;
	va.va_fsid = 0x01000013;
	va.va_fsid64.val[0] = 0x01000013;
	va.va_devid = 0x01000013;
	native_vg_encode_vattr(&sys_top, &va, true);
	assert(va.va_fileid == 0x0FFFFFFE00000010ULL);
	assert(va.va_fsid == 0x01000013 && va.va_fsid64.val[0] == 0x01000013 && va.va_devid == 0x01000013);

	/* Non-VG mount completely untouched. */
	struct vnode_attr ova = { .va_active = VNODE_ATTR_va_fileid | VNODE_ATTR_va_fsid,
		.va_supported = VNODE_ATTR_va_fileid | VNODE_ATTR_va_fsid, .va_fileid = 2ULL, .va_fsid = 0x01000099 };
	native_vg_encode_vattr(&other_mp, &ova, false);
	assert(ova.va_fileid == 2ULL && ova.va_fsid == 0x01000099);

	/* 5. Cross-volume native_vg_vget with strict max_concurrent_busy == 1 & lock/ref/busy balance. */
	vnode_t vp = NULL;
	assert(call_vg_vget(&data_mp, 2ULL, 0, &vp) == 0 && vp->mp == &sys_top && vp->is_root);
	assert(call_vg_vget(&data_mp, NATIVE_VG_DATA_ROOT_INO, 0, &vp) == 0 && vp->mp == &data_mp && vp->is_root);
	assert(call_vg_vget(&sys_top, NATIVE_VG_DATA_ROOT_INO, 0, &vp) == ENOENT);
	assert(call_vg_vget(&data_mp, 0x0FFFFFFE00000010ULL, 0, &vp) == 0 && vp->mp == &sys_top && vp->ino == 0x10ULL);
	assert(call_vg_vget(&data_mp, 0x0FFFFFFF00000019ULL, 0, &vp) == 0 && vp->mp == &sys_base && vp->ino == 0x0FFFFFFF00000019ULL);
	assert(call_vg_vget(&sys_top, 0x26f3ULL, 0, &vp) == 0 && vp->mp == &data_mp && vp->ino == 0x26f3ULL);
	assert(call_vg_vget(&data_mp, 2ULL, 1, &vp) == 0 && vp->mp == &data_mp && vp->is_root);
	assert(g_max_concurrent_busy == 1);

	/* Busy / unmounting target mount must fail cleanly with ENOENT and balanced locks/refs. */
	sys_base.busy_fail = 1;
	assert(call_vg_vget(&data_mp, 0x0FFFFFFF00000019ULL, 0, &vp) == ENOENT);
	sys_base.busy_fail = 0;

	data_mp.mnt_kern_flag |= MNTK_UNMOUNT;
	assert(call_vg_vget(&sys_top, 0x26f3ULL, 0, &vp) == ENOENT);
	data_mp.mnt_kern_flag &= ~MNTK_UNMOUNT;

	/* 6. Sysctl output reflects active=1 and exact cross-volume vget / dirent / anom counts. */
	/* Cross-volume calls above: data->sys_top(2), data->sys_top(0x10), data->sys_base(0x19), sys_top->data(0x26f3) = 4 */
	uint8_t dbuf[64];
	memset(dbuf, 0, sizeof(dbuf));
	struct direntry de = { .d_ino = 0x10ULL, .d_seekoff = 1, .d_reclen = 32, .d_namlen = 3, .d_type = 4 };
	memcpy(dbuf, &de, offsetof(struct direntry, d_name));
	memcpy(dbuf + offsetof(struct direntry, d_name), "usr", 4);
	native_vg_rewrite_dirent64_buf(dbuf, 32, NATIVE_VG_ROLE_SYS_TOP);
	(void)native_vg_encode_ino(NATIVE_VG_ROLE_DATA, 0x1234000000000001ULL); /* 1 anomaly */
	read_sysctl(sbuf, sizeof(sbuf));
	assert(strcmp(sbuf, "1 vget=4 dirent=1 anom=1") == 0);

	/* 7. Unmount of non-VG mount keeps VG active; unmount of ANY VG member deactivates immediately! */
	native_vg_on_unmount(&other_mp);
	assert(native_vg_mount_role(&data_mp) == NATIVE_VG_ROLE_DATA);
	native_vg_on_unmount(&data_mp);
	assert(native_vg_mount_role(&sys_top) == 0);
	assert(native_vg_mount_role(&sys_base) == 0);
	assert(native_vg_mount_role(&data_mp) == 0);
	assert(!native_vg_get_data_fsid(&dfsid));
	assert(call_vg_vget(&data_mp, 2ULL, 0, &vp) == ENOENT);
	read_sysctl(sbuf, sizeof(sbuf));
	assert(strcmp(sbuf, "0 vget=4 dirent=1 anom=1") == 0);

	/* Verify unmount of sys_top or sys_base also deactivates (defense against freed mount_t aliasing). */
	assert(native_vg_vfs_activate(&sys_top, &sys_base, &data_mp));
	assert(native_vg_mount_role(&data_mp) == NATIVE_VG_ROLE_DATA);
	native_vg_on_unmount(&sys_top);
	assert(native_vg_mount_role(&data_mp) == 0);

	assert(native_vg_vfs_activate(&sys_top, &sys_base, &data_mp));
	assert(native_vg_mount_role(&data_mp) == NATIVE_VG_ROLE_DATA);
	native_vg_on_unmount(&sys_base);
	assert(native_vg_mount_role(&data_mp) == 0);

	/* 8. Single-layer root (base_mount == NULL) works cleanly with max_concurrent_busy == 1. */
	assert(native_vg_vfs_activate(&sys_top, NULL, &data_mp));
	assert(native_vg_mount_role(&sys_base) == 0);
	assert(call_vg_vget(&data_mp, 0x0FFFFFFF00000019ULL, 0, &vp) == ENOENT);
	assert(g_max_concurrent_busy == 1);

	/* 9. Failed forced unmount (MNT_FORCE) must suspend during VFS_UNMOUNT and restore active on error. */
	assert(native_vg_vfs_activate(&sys_top, &sys_base, &data_mp));
	struct sysctl_req sreq;
	struct mount *vg_members[3] = { &data_mp, &sys_top, &sys_base };
	for (size_t i = 0; i < 3; i++) {
		/* Begin forced unmount: VG temporarily inactive. */
		assert(native_vg_on_unmount_begin(vg_members[i]));
		assert(native_vg_mount_role(&data_mp) == 0);
		assert(native_vg_mount_role(&sys_top) == 0);
		assert(native_vg_mount_role(&sys_base) == 0);
		assert(!native_vg_get_data_fsid(&dfsid));
		assert(call_vg_vget(&data_mp, 0x0FFFFFFE00000010ULL, 0, &vp) == ENOENT);
		memset(&sreq, 0, sizeof(sreq));
		assert(g_sysctl_handler(NULL, NULL, 0, &sreq) == 0);
		assert(sreq.out[0] == '0' && sreq.out[1] == ' ');

		/* Simulated VFS_UNMOUNT failure -> abort restores active == 1. */
		native_vg_on_unmount_abort(vg_members[i]);
		assert(native_vg_mount_role(&data_mp) == NATIVE_VG_ROLE_DATA);
		assert(native_vg_mount_role(&sys_top) == NATIVE_VG_ROLE_SYS_TOP);
		assert(native_vg_mount_role(&sys_base) == NATIVE_VG_ROLE_SYS_BASE);
		assert(native_vg_get_data_fsid(&dfsid) && dfsid.val[0] == 0x01000012);
		assert(call_vg_vget(&data_mp, 0x0FFFFFFE00000010ULL, 0, &vp) == 0 && vp->mp == &sys_top && vp->ino == 0x10ULL);
		memset(&sreq, 0, sizeof(sreq));
		assert(g_sysctl_handler(NULL, NULL, 0, &sreq) == 0);
		assert(sreq.out[0] == '1' && sreq.out[1] == ' ');
	}

	/* Non-VG mount forced unmount does not touch VG active state. */
	assert(!native_vg_on_unmount_begin(&other_mp));
	assert(native_vg_mount_role(&data_mp) == NATIVE_VG_ROLE_DATA);
	native_vg_on_unmount_abort(&other_mp);
	assert(native_vg_mount_role(&data_mp) == NATIVE_VG_ROLE_DATA);

	/* Concurrent forced unmounts: both fail -> active restored only after both abort. */
	assert(native_vg_on_unmount_begin(&data_mp));
	assert(native_vg_on_unmount_begin(&sys_base));
	assert(native_vg_mount_role(&data_mp) == 0);
	native_vg_on_unmount_abort(&data_mp);
	assert(native_vg_mount_role(&data_mp) == 0); /* sys_base still in-flight */
	native_vg_on_unmount_abort(&sys_base);
	assert(native_vg_mount_role(&data_mp) == NATIVE_VG_ROLE_DATA);

	/* Concurrent forced unmounts: one succeeds, one fails -> stays permanently inactive. */
	assert(native_vg_on_unmount_begin(&data_mp));
	assert(native_vg_on_unmount_begin(&sys_base));
	native_vg_on_unmount(&sys_base); /* succeeded */
	native_vg_on_unmount_abort(&data_mp); /* failed, must NOT resurrect */
	assert(native_vg_mount_role(&data_mp) == 0);
	assert(!native_vg_on_unmount_begin(&data_mp)); /* dead VG cannot be suspended */

	/* Successful forced unmount permanently deactivates. */
	assert(native_vg_vfs_activate(&sys_top, &sys_base, &data_mp));
	assert(native_vg_on_unmount_begin(&data_mp));
	native_vg_on_unmount(&data_mp);
	assert(native_vg_mount_role(&data_mp) == 0);
	native_vg_on_unmount_abort(&data_mp); /* stray abort is a no-op */
	assert(native_vg_mount_role(&data_mp) == 0);

	/* 10. sys_base low-bit inode consistency: getdirentries64 (role 2) == stat/getattrlist (vnode_getattr) == vget. */
	assert(native_vg_vfs_activate(&sys_top, &sys_base, &data_mp));
	int sb_role = native_vg_mount_role(&sys_base);
	assert(sb_role == NATIVE_VG_ROLE_SYS_BASE);
	const uint64_t sb_inos[] = {
		1ULL,
		2ULL,
		3ULL,
		0x10ULL,
		0x7FFFFFFFULL,
		0xFFFFFFFFULL,
		0x0FFFFFFF00000019ULL,
		0x0FFFFFFFFFFFFFFFULL,
	};
	uint8_t sb_dbuf[1024];
	size_t doff = 0;
	size_t dpos[sizeof(sb_inos) / sizeof(sb_inos[0])];
	for (size_t i = 0; i < sizeof(sb_inos) / sizeof(sb_inos[0]); i++) {
		dpos[i] = doff;
		struct direntry d;
		memset(&d, 0, sizeof(d));
		d.d_ino = sb_inos[i];
		d.d_seekoff = 0x100ULL + i;
		d.d_namlen = 1;
		d.d_type = 8;
		d.d_name[0] = (char)('a' + i);
		d.d_reclen = (uint16_t)((offsetof(struct direntry, d_name) + 2 + 7) & ~7ULL);
		memcpy(sb_dbuf + doff, &d, d.d_reclen);
		doff += d.d_reclen;
	}
	struct native_vg_ctx *vg_cur = atomic_load_explicit(&native_vg_ctx_ptr, memory_order_acquire);
	uint64_t dirent_before = atomic_load_explicit(&vg_cur->dirent_cnt, memory_order_relaxed);
	native_vg_rewrite_dirent64_buf(sb_dbuf, doff, sb_role);
	uint64_t dirent_after = atomic_load_explicit(&vg_cur->dirent_cnt, memory_order_relaxed);
	assert(dirent_after - dirent_before == 5ULL); /* 1, 3, 0x10, 0x7FFFFFFF, 0xFFFFFFFF */

	for (size_t i = 0; i < sizeof(sb_inos) / sizeof(sb_inos[0]); i++) {
		uint64_t dir_ino = 0;
		memcpy(&dir_ino, sb_dbuf + dpos[i] + offsetof(struct direntry, d_ino), sizeof(dir_ino));

		/* Attribute lookup (stat / getattrlist / getattrlistbulk) both unified and realfsid. */
		struct vnode_attr va_u = {
			.va_active = VNODE_ATTR_va_fileid | VNODE_ATTR_va_linkid | VNODE_ATTR_va_parentid | VNODE_ATTR_va_fsid,
			.va_supported = VNODE_ATTR_va_fileid | VNODE_ATTR_va_linkid | VNODE_ATTR_va_parentid | VNODE_ATTR_va_fsid,
			.va_fileid = sb_inos[i],
			.va_linkid = sb_inos[i],
			.va_parentid = sb_inos[i],
			.va_fsid = 0x01000011,
		};
		native_vg_encode_vattr(&sys_base, &va_u, false);
		assert(dir_ino == va_u.va_fileid);
		assert(dir_ino == va_u.va_linkid);
		assert(dir_ino == va_u.va_parentid);
		assert(va_u.va_fsid == 0x01000012);

		struct vnode_attr va_r = {
			.va_active = VNODE_ATTR_va_fileid | VNODE_ATTR_va_fsid,
			.va_supported = VNODE_ATTR_va_fileid | VNODE_ATTR_va_fsid,
			.va_fileid = sb_inos[i],
			.va_fsid = 0x01000011,
		};
		native_vg_encode_vattr(&sys_base, &va_r, true);
		assert(dir_ino == va_r.va_fileid);
		assert(va_r.va_fsid == 0x01000011);

		/* Cross-volume vget round-trip from data_mp using the enumerated inode. */
		if (sb_inos[i] == 2ULL) {
			assert(call_vg_vget(&data_mp, dir_ino, 0, &vp) == 0 && vp->mp == &sys_top && vp->is_root);
		} else {
			assert(call_vg_vget(&data_mp, dir_ino, 0, &vp) == 0 && vp->mp == &sys_base && vp->ino == sb_inos[i]);
		}
	}

	free(atomic_load_explicit(&native_vg_ctx_ptr, memory_order_relaxed));
	puts("PASS: owner-vg-vfs runtime state machine");
	return 0;
}
'''
        harness = harness.replace('__VG_VNODE_H_FLAGS__', vg_flags_c)
        with tempfile.TemporaryDirectory(prefix='vg-vfs-rt-') as td:
            c_path = Path(td) / 'vg_vfs_rt.c'
            exe_path = Path(td) / 'vg_vfs_rt'
            c_path.write_text(harness)
            build = subprocess.run(
                [
                    'clang',
                    '-std=c11',
                    '-O1', '-g',
                    '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=address,undefined',
                    '-fno-omit-frame-pointer',
                    str(c_path),
                    '-o', str(exe_path),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(build.returncode, 0, f'compile failed:\n{build.stderr}')
            run = subprocess.run([str(exe_path)], capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, f'run failed:\n{run.stderr}')
            self.assertIn('PASS: owner-vg-vfs runtime state machine', run.stdout)


    def test_host_callsite_paths_and_mt_cas_asan_ubsan(self):
        """Extract actual dounmount() and getdirentries_common() hunks from the patch and execute
        them against mocked VFS_UNMOUNT/vflush/copyout/union traversal + real pthread CAS contention."""
        full_vg = extract_full_vfs_subr_vg()
        patch_text = PATCH.read_text()
        sys_start = patch_text.index('diff --git a/bsd/vfs/vfs_syscalls.c b/bsd/vfs/vfs_syscalls.c')
        sys_next = patch_text.find('diff --git ', sys_start + 1)
        sys_section = patch_text[sys_start:sys_next] if sys_next != -1 else patch_text[sys_start:]

        def extract_added_hunk(marker: str) -> str:
            hunks = sys_section.split('\n@@ ')
            for h in hunks[1:]:
                if marker in h:
                    out = []
                    for ln in h.splitlines()[1:]:
                        if ln.startswith('+') and not ln.startswith('+++'):
                            out.append(ln[1:])
                        elif ln.startswith(' '):
                            if ln[1:].strip() in ('#if CONFIG_TRIGGERS', '#endif /* MAC */'):
                                continue
                            out.append(ln[1:])
                    return '\n'.join(out) + '\n'
            raise AssertionError(f'missing hunk for {marker}')

        hunk_dounmount_begin = extract_added_hunk('native_vg_on_unmount_begin')
        hunk_dounmount_body = extract_added_hunk('native_vg_on_unmount_abort')
        hunk_dirent_pre = extract_added_hunk('vg_role == 1 || vg_role == 2')
        hunk_dirent_post = extract_added_hunk('native_vg_rewrite_dirent64_buf(vg_kbuf, nread, vg_role)')
        hunk_vn_stat = extract_file_hunk('bsd/vfs/vfs_vnops.c', 'native_vg_vattr_has_data_fsid')
        hunk_ext_call = extract_file_hunk('bsd/vfs/vfs_attrlist.c', 'mount_t ext_mp =')
        hunk_ext_realdev = extract_file_hunk('bsd/vfs/vfs_attrlist.c', 'VATTR_IS_SUPPORTED(vap, va_devid)')
        hunk_ext_realfsid = extract_file_hunk('bsd/vfs/vfs_attrlist.c', 'ATTR_CMNEXT_REALFSID;')
        hunk_alt_parent = extract_file_hunk('bsd/vfs/vfs_attrlist.c', 'lva.va_fileid')
        hunk_kpi_raw = extract_file_hunk('bsd/vfs/kpi_vfs.c', '!vg_raw')
        hunk_cache_raw = extract_file_hunk('bsd/vfs/vfs_cache.c', 'VA_NATIVE_VG_RAW')
        hunk_subr_raw = extract_file_hunk('bsd/vfs/vfs_subr.c', 'VA_NATIVE_VG_RAW')
        vg_flags_c, _ = extract_vnode_h_vg_flags()
        hunk_kpi_entry = extract_file_hunk('bsd/vfs/kpi_vfs.c', 'const bool vg_raw =')
        hunk_pack_clean = extract_file_hunk('bsd/vfs/vfs_attrlist.c', 'VATTR_CLEAR_SUPPORTED_ALL(vap);')
        hunk_alt_firmlink = extract_file_hunk('bsd/vfs/vfs_attrlist.c', 'native_vg_mounts_same_group')
        hunk_null_raw = extract_file_hunk('bsd/miscfs/nullfs/null_vnops.c', 'VA_NATIVE_VG_RAW')
        hunk_fsevents_firstraw = extract_file_hunk('bsd/vfs/vfs_fsevents.c', 'Fetch the physical file id once')
        hunk_fsevents_encode = extract_file_hunk('bsd/vfs/vfs_fsevents.c', 'vg_raw_linkid = vg_raw_linkid_valid ? (uint64_t)va.va_fileid : 0;')
        hunk_fsevents_orig = extract_file_hunk('bsd/vfs/vfs_fsevents.c', 'orig_linkid = vg_raw_linkid_valid ? vg_raw_linkid : 0;')
        hunk_fsevents_fsg = extract_file_hunk('bsd/vfs/vfs_fsevents.c', 'native_vg_fsgetpath_raw(ctx, link_vp->v_mount, next_linkid')
        hunk_fsevents_cleanup = extract_file_hunk('bsd/vfs/vfs_fsevents.c', 'finish_link_cleanup(vnode_t link_vp')
        hunk_fsevents_nowatch = extract_file_hunk('bsd/vfs/vfs_fsevents.c', 'keep the original return contract')
        hunk_fsevents_enospc = extract_file_hunk('bsd/vfs/vfs_fsevents.c', 'error = ENOSPC;')
        hunk_fsevents_exits = extract_file_hunk('bsd/vfs/vfs_fsevents.c', 'drop_link_bufs:')
        hunk_syscalls_rawpath = extract_file_hunk('bsd/vfs/vfs_syscalls.c', 'native_vg_vnode_from_raw_id(mount_t')

        harness = r"""
#include <assert.h>
#include <errno.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/queue.h>

#define XNU_TARGET_OS_OSX 1
#define MAXPATHLEN 1024
#ifndef __unused
#define __unused __attribute__((unused))
#endif
#ifndef __probable
#define __probable(x)   __builtin_expect(!!(x), 1)
#endif
#ifndef __improbable
#define __improbable(x) __builtin_expect(!!(x), 0)
#endif

#define MNTK_UNMOUNT 0x01000000U
#define MNTK_PATH_FROM_ID 0x00010000
#define MNT_LDEAD    0x00000100U
#define MNT_LUNMOUNT 0x00000002U
#define MNT_LFORCE   0x00000004U
#define MNT_UNION    0x00000020U
#define MNT_FORCE    0x00080000
#define LK_NOWAIT    1
#define Z_WAITOK     0x0000
#define Z_ZERO       0x0004
#define VM_KERN_MEMORY_FILE 20
#define VNODE_READDIR_EXTENDED 0x0001
#define UIO_SYSSPACE 2
#define UIO_USERSPACE64 8
#define UIO_READ 0
#define kIOMountChangeUnmount 0x102

typedef int64_t ino64_t;
typedef struct { int32_t val[2]; } fsid_t;
typedef struct vnode *vnode_t;
typedef struct mount *mount_t;
struct vfs_context { int dummy; };
typedef struct vfs_context *vfs_context_t;
typedef struct uio_sim *uio_t;


struct direntry {
	uint64_t d_ino;
	uint64_t d_seekoff;
	uint16_t d_reclen;
	uint16_t d_namlen;
	uint8_t  d_type;
	char     d_name[MAXPATHLEN];
};
struct vfsstatfs { fsid_t f_fsid; };
struct mount {
	TAILQ_ENTRY(mount) mnt_list;
	struct vfsstatfs mnt_vfsstat;
	uint32_t mnt_flag;
	uint32_t mnt_kern_flag;
	uint32_t mnt_lflag;
	int id;
	mount_t mnt_vnodecovered;
};
struct vnode {
	mount_t v_mount;
	uint64_t ino;
	bool is_root;
	vnode_t union_below;
	const uint8_t *dirent_data;
	size_t dirent_len;
	bool dirent_eof_returned;
};
#define VA_REALFSID             0x00200000
__VG_VNODE_H_FLAGS__
struct vnode_attr {
	uint64_t va_active;
	uint64_t va_supported;
	int      va_vaflags;
	uint64_t va_fileid;
	uint64_t va_linkid;
	uint64_t va_parentid;
	uint32_t va_fsid;
	fsid_t   va_fsid64;
	uint32_t va_devid;
};

#define VNODE_ATTR_va_fileid   (1ULL << 0)
#define VNODE_ATTR_va_linkid   (1ULL << 1)
#define VNODE_ATTR_va_parentid (1ULL << 2)
#define VNODE_ATTR_va_fsid     (1ULL << 3)
#define VNODE_ATTR_va_fsid64   (1ULL << 4)
#define VNODE_ATTR_va_devid    (1ULL << 5)
#define VATTR_IS_ACTIVE(v, a)    (((v)->va_active & VNODE_ATTR_ ## a) != 0)
#define VATTR_IS_SUPPORTED(v, a) (((v)->va_supported & VNODE_ATTR_ ## a) != 0)
#define VATTR_RETURN(v, a, x)    do { (v)->a = (x); (v)->va_supported |= VNODE_ATTR_ ## a; } while (0)

#define os_atomic_load(p, m)        atomic_load_explicit((p), memory_order_acquire)
#define os_atomic_store(p, v, m)    atomic_store_explicit((p), (v), memory_order_release)
#define os_atomic_inc(p, m)         atomic_fetch_add_explicit((p), 1ULL, memory_order_relaxed)
#define os_atomic_add(p, v, m)      atomic_fetch_add_explicit((p), (v), memory_order_relaxed)
#define os_atomic_cmpxchg(p, e, v, m) ({ \
	__typeof__(e) __e = (e); \
	atomic_compare_exchange_strong_explicit((p), &__e, (v), memory_order_acq_rel, memory_order_acquire); \
})

#define TUNABLE(t, v, k, d) t v = (d)
struct sysctl_oid { int dummy; };
struct sysctl_req { char out[128]; size_t outlen; };
#define SYSCTL_OUT(req, buf, len) ({ \
	size_t __n = (len) < sizeof((req)->out) ? (len) : sizeof((req)->out); \
	memcpy((req)->out, (buf), __n); \
	(req)->outlen = __n; \
	0; \
})
#define SYSCTL_PROC(p, n, name, k, a1, a2, fn, fmt, desc) \
	static int (*const g_sysctl_handler)(struct sysctl_oid *, void *, int, struct sysctl_req *) = (fn)

static TAILQ_HEAD(, mount) mountlist = TAILQ_HEAD_INITIALIZER(mountlist);
static int g_kalloc_tag_cnt = 0;
static int g_kfree_cnt = 0;
static int g_vfs_unmount_err = 0;
static int g_vflush_err = 0;
static int g_copyout_err = 0;
static int g_vfs_unmount_active_seen = -1;
static int g_dounmount_entry_ebusy = 0;
static int g_vfs_nummntops = 0;
static struct vnode g_res_vp;

static void *kalloc_data_tag(size_t sz, int fl, int tag) {
	(void)fl;
	assert(tag == VM_KERN_MEMORY_FILE);
	g_kalloc_tag_cnt++;
	return calloc(1, sz);
}
static void kfree_data(void *p, size_t sz) {
	(void)sz;
	g_kfree_cnt++;
	free(p);
}
static void mount_list_lock(void) {}
static void mount_list_unlock(void) {}
static int mount_iterref(mount_t mp, int locked) { (void)mp; (void)locked; return 0; }
static void mount_iterdrop(mount_t mp) { (void)mp; }
static int vfs_busy(mount_t mp, int flags) { (void)mp; (void)flags; return 0; }
static void vfs_unbusy(mount_t mp) { (void)mp; }
static int VFS_ROOT(mount_t mp, vnode_t *vpp, vfs_context_t ctx) {
	(void)ctx;
	g_res_vp = (struct vnode){ .v_mount = mp, .ino = 2, .is_root = true };
	*vpp = &g_res_vp;
	return 0;
}
static int VFS_VGET(mount_t mp, ino64_t ino, vnode_t *vpp, vfs_context_t ctx) {
	(void)ctx;
	g_res_vp = (struct vnode){ .v_mount = mp, .ino = (uint64_t)ino, .is_root = false };
	*vpp = &g_res_vp;
	return 0;
}
""" + '\n' + full_vg + r"""
static void IOBSDMountChange(mount_t mp, int ev) { (void)mp; (void)ev; }
static void mount_iterreset(mount_t mp) { (void)mp; }
static void mount_lock(mount_t mp) { (void)mp; }
static void OSAddAtomic(int delta, int *val) { *val += delta; }
static int VFS_UNMOUNT(mount_t mp, int flags, vfs_context_t ctx) {
	(void)mp; (void)flags; (void)ctx;
	struct sysctl_req req;
	memset(&req, 0, sizeof(req));
	g_sysctl_handler(NULL, NULL, 0, &req);
	g_vfs_unmount_active_seen = (req.out[0] == '1') ? 1 : 0;
	return g_vfs_unmount_err;
}

static int g_vflush_last_flags = -1;
static int vflush(mount_t mp, vnode_t skipvp, int flags) {
	(void)mp; (void)skipvp;
	g_vflush_last_flags = flags;
	return g_vflush_err;
}

/* Real dounmount() control flow using the VERBATIM patched hunks from bsd/vfs/vfs_syscalls.c */
static int sim_dounmount(struct mount *mp, int flags, int withref, vfs_context_t ctx) {
	(void)withref;
	if (g_dounmount_entry_ebusy) {
		return EBUSY;
	}
	int forcedunmount = (flags & MNT_FORCE) ? 1 : 0;
	int error = 0;
	mp->mnt_kern_flag |= MNTK_UNMOUNT;
	mp->mnt_lflag |= MNT_LUNMOUNT;
	if (forcedunmount) {
		mp->mnt_lflag |= MNT_LFORCE;
	}
	{
		{
""" + hunk_dounmount_begin + r"""
	int lflags = forcedunmount ? 0x0002 /* FORCECLOSE */ : 0;
	error = vflush(mp, NULL, 0x0008 /* SKIPSWAP */ | 0x0001 /* SKIPSYSTEM */ | 0x0010 /* SKIPROOT */ | lflags);
	if ((forcedunmount == 0) && error) {
		mount_iterreset(mp);
		mount_lock(mp);
		mp->mnt_kern_flag &= ~MNTK_UNMOUNT;
		mp->mnt_lflag &= ~MNT_LUNMOUNT;
		goto out;
	}
	int vfs_nummntops = 0;
	error = VFS_UNMOUNT(mp, flags, ctx);
	if (error) {
		mount_iterreset(mp);
		mount_lock(mp);
""" + hunk_dounmount_body + r"""
	g_vfs_nummntops += vfs_nummntops;
out:
	return error;
}

/* Real unmount_callback() control flow: NO premature native_vg_on_unmount()! */
static int sim_unmount_callback(mount_t mp) {
	return sim_dounmount(mp, MNT_FORCE, 1, NULL);
}

/* Real getdirentries_common() control flow using the VERBATIM patched hunks from bsd/vfs/vfs_syscalls.c */
struct uio_sim {
	void *buf;
	size_t len;
	user_ssize_t resid;
	int64_t offset;
	int spacetype;
};
struct fileglob_sim { int64_t fg_offset; };
struct fileproc_sim { struct fileglob_sim *fp_glob; };

static uio_t uio_createwithbuffer(int n, int64_t off, int spacetype, int rw, void *buf, size_t bsz) {
	(void)n; (void)rw;
	assert(bsz >= sizeof(struct uio_sim));
	uio_t u = (uio_t)buf;
	memset(u, 0, sizeof(*u));
	u->offset = off;
	u->spacetype = spacetype;
	return u;
}
static void uio_addiov(uio_t u, user_addr_t base, size_t len) {
	u->buf = (void *)base;
	u->len = len;
	u->resid = (user_ssize_t)len;
}
static user_ssize_t uio_resid(uio_t u) { return u->resid; }
static int64_t uio_offset(uio_t u) { return u->offset; }
static int vnode_put(vnode_t vp) { (void)vp; return 0; }
static int copyout(const void *kaddr, user_addr_t uaddr, size_t len) {
	if (g_copyout_err != 0) {
		return g_copyout_err;
	}
	memcpy((void *)uaddr, kaddr, len);
	return 0;
}
static int vnode_readdir64(vnode_t vp, uio_t auio, int flags, int *eofflag, int *numdirent, vfs_context_t ctx) {
	(void)flags; (void)numdirent; (void)ctx;
	if (vp->dirent_len == 0 || vp->dirent_eof_returned) {
		*eofflag = 1;
		return 0;
	}
	assert(vp->dirent_len <= auio->len);
	memcpy(auio->buf, vp->dirent_data, vp->dirent_len);
	auio->resid = (user_ssize_t)(auio->len - vp->dirent_len);
	auio->offset += (int64_t)vp->dirent_len;
	vp->dirent_eof_returned = true;
	*eofflag = 0;
	return 0;
}
static int VNOP_READDIR(vnode_t vp, uio_t auio, int flags, int *eofflag, int *numdirent, vfs_context_t ctx) {
	return vnode_readdir64(vp, auio, flags, eofflag, numdirent, ctx);
}

static int64_t g_last_fg_offset = 0;
static int sim_getdirentries_common(vnode_t vp, user_addr_t bufp, user_size_t bufsize,
    ssize_t *bytesread, int *eofflag, int flags) {
	struct fileglob_sim fg = { .fg_offset = 0x55 };
	struct fileproc_sim fp_s = { .fp_glob = &fg };
	struct fileproc_sim *fp = &fp_s;
	int spacetype = UIO_USERSPACE64;
	char uio_buf[sizeof(struct uio_sim)];
	uio_t auio = NULL;
	struct vfs_context context = { 0 };
	int numdirent = 0;
	int error = 0;
	int64_t loff = 0;
unionread:
""" + hunk_dirent_pre + "\t\tfp->fp_glob->fg_offset = uio_offset(auio);\n\t} else {\n" + hunk_dirent_post + "\t}\n" + r"""
	if ((user_ssize_t)bufsize == uio_resid(auio) &&
	    (vp->v_mount->mnt_flag & MNT_UNION) && vp->union_below != NULL) {
		vp = vp->union_below;
		goto unionread;
	}
	*bytesread = (ssize_t)(bufsize - (size_t)uio_resid(auio));
out:
	g_last_fg_offset = fp->fp_glob->fg_offset;
	return error;
}

static size_t pack_de(uint8_t *buf, size_t off, uint64_t ino, const char *name) {
	struct direntry d;
	memset(&d, 0, sizeof(d));
	size_t nlen = strlen(name);
	d.d_ino = ino;
	d.d_seekoff = off + 1;
	d.d_namlen = (uint16_t)nlen;
	d.d_type = 8;
	memcpy(d.d_name, name, nlen + 1);
	d.d_reclen = (uint16_t)((offsetof(struct direntry, d_name) + nlen + 1 + 7) & ~7ULL);
	memcpy(buf + off, &d, d.d_reclen);
	return off + d.d_reclen;
}

/* Multi-threaded CAS contention + snapshot consistency worker state */
static struct mount *g_mt_data, *g_mt_base;
static _Atomic bool g_mt_stop;
static _Atomic uint64_t g_mt_snap_checks;

static void *mt_unmount_worker(void *arg) {
	mount_t mp = (mount_t)arg;
	for (int i = 0; i < 4000; i++) {
		if (native_vg_on_unmount_begin(mp)) {
			native_vg_on_unmount_abort(mp);
		}
	}
	return NULL;
}

static void *mt_reader_worker(void *arg) {
	(void)arg;
	while (!atomic_load_explicit(&g_mt_stop, memory_order_acquire)) {
		struct vnode_attr va = {
			.va_active = VNODE_ATTR_va_fileid | VNODE_ATTR_va_fsid,
			.va_supported = VNODE_ATTR_va_fileid | VNODE_ATTR_va_fsid,
			.va_fileid = 0x123ULL,
			.va_fsid = 0x01000011U,
		};
		fsid_t out_fsid = {{0}};
		bool applied = native_vg_encode_vattr_snapshot(g_mt_base, &va, false, &out_fsid);
		if (applied) {
			/* Inode and fsid MUST both be encoded -- never mixed! */
			assert(va.va_fileid == 0x0FFFFFFD00000123ULL);
			assert(va.va_fsid == 0x01000012U);
			assert(out_fsid.val[0] == 0x01000012);
		} else {
			/* Inode and fsid MUST both be raw -- never mixed! */
			assert(va.va_fileid == 0x123ULL);
			assert(va.va_fsid == 0x01000011U);
		}
		/* Also check ATTR_CMN_FILEID | ATTR_CMN_FSID (va_fsid64 only, no va_fsid) consistency! */
		struct vnode_attr va64 = {
			.va_active = VNODE_ATTR_va_fileid | VNODE_ATTR_va_fsid64,
			.va_supported = VNODE_ATTR_va_fileid | VNODE_ATTR_va_fsid64,
			.va_fileid = 0x123ULL,
			.va_fsid64 = { .val = { 0x01000011, 26 } },
		};
		fsid_t out64 = {{0}};
		bool applied64 = native_vg_encode_vattr_snapshot(g_mt_base, &va64, false, &out64);
		if (applied64) {
			assert(va64.va_fileid == 0x0FFFFFFD00000123ULL);
			assert(va64.va_fsid64.val[0] == 0x01000012 && va64.va_fsid64.val[1] == 26);
			assert(out64.val[0] == 0x01000012 && out64.val[1] == 26);
		} else {
			assert(va64.va_fileid == 0x123ULL);
			assert(va64.va_fsid64.val[0] == 0x01000011);
		}
		atomic_fetch_add_explicit(&g_mt_snap_checks, 1ULL, memory_order_relaxed);
	}
	return NULL;
}


/* Real call-site wrappers compiled from VERBATIM extracted patch hunks (Findings 1, 2, 3, 5) */
struct stat64_sim { dev_t st_dev; uint64_t st_ino; };
struct stat_sim   { dev_t st_dev; uint64_t st_ino; };
static struct mount *g_union_sys_base = NULL;
static struct mount *g_union_sys_top  = NULL;
static mount_t native_union_identity(mount_t mp) {
	return (mp != NULL && mp == g_union_sys_base) ? g_union_sys_top : mp;
}
struct uthread_sim { mount_t uu_native_union_bulk; };
static struct uthread_sim g_uthread = { .uu_native_union_bulk = NULL };
static struct uthread_sim *current_uthread(void) { return &g_uthread; }
static mount_t native_union_pack_top(mount_t mp, vnode_t vp) {
	mount_t real = mp != NULL ? mp : (vp != NULL ? vp->v_mount : current_uthread()->uu_native_union_bulk);
	mount_t top = real != NULL ? native_union_identity(real) : NULL;
	return top != real ? top : NULL;
}

/* Verbatim bsd/vfs/vfs_vnops.c vn_stat_noauth() VG guard */
static dev_t sim_vn_stat_noauth_guard(vnode_t vp, struct vnode_attr va, int needsrealdev) {
	struct stat64_sim sb64_s = { .st_dev = (dev_t)va.va_fsid, .st_ino = va.va_fileid };
	struct stat_sim sb_s = { .st_dev = (dev_t)va.va_fsid, .st_ino = va.va_fileid };
	struct stat64_sim *sb64 = &sb64_s;
	struct stat_sim *sb = &sb_s;
	int isstat64 = 1;
	{
		(void)sb;
		(void)isstat64;
	}
	/* Trim trailing incomplete if-body from hunk and wrap cleanly */
""" + hunk_vn_stat[hunk_vn_stat.index('#if XNU_TARGET_OS_OSX'):].split('if (isstat64 != 0)')[0] + r"""		if (isstat64 != 0) {
			sb64->st_dev = root_dev;
		} else {
			sb->st_dev = root_dev;
		}
	}
#endif
	return sb64->st_dev;
}

/* Verbatim bsd/vfs/vfs_attrlist.c attr_pack_common_extended() + ext_mp call */
#define ATTR_CMNEXT_REALDEVID 0x00000040U
#define ATTR_CMNEXT_REALFSID  0x00000080U
#define ATTR_CMN_DEVID        0x00000002U
#define ATTR_CMN_FSID         0x00000004U
struct attrlist { uint32_t commonattr; uint32_t forkattr; };
struct _attrlist_buf {
	uint8_t buf[64];
	size_t off;
	struct { uint32_t commonattr; uint32_t forkattr; } actual;
};
#define ATTR_PACK4(ab, v) do { uint32_t _v = (uint32_t)(v); memcpy((ab).buf + (ab).off, &_v, 4); (ab).off += 4; } while (0)
#define ATTR_PACK8(ab, v) do { fsid_t _v = (v); memcpy((ab).buf + (ab).off, &_v, 8); (ab).off += 8; } while (0)

static int attr_pack_common_extended(mount_t mp, vnode_t vp, struct attrlist *alp,
    struct _attrlist_buf *abp, const char *relpathptr, ssize_t relpathlen,
    const char *REALpathptr, ssize_t REALpathlen,
    struct vnode_attr *vap, int return_valid, int pack_invalid)
{
	(void)relpathptr; (void)relpathlen; (void)REALpathptr; (void)REALpathlen;
	const mount_t union_top = native_union_pack_top(mp, vp);
	if (alp->forkattr & ATTR_CMNEXT_REALDEVID) {
		if (union_top) {
			ATTR_PACK4((*abp), union_top->mnt_vfsstat.f_fsid.val[0]);
			abp->actual.forkattr |= ATTR_CMNEXT_REALDEVID;
		} else if (mp) {
			ATTR_PACK4((*abp), mp->mnt_vfsstat.f_fsid.val[0]);
			abp->actual.forkattr |= ATTR_CMNEXT_REALDEVID;
		} else if (vp) {
""" + hunk_ext_realdev + r"""	}
	if (alp->forkattr & ATTR_CMNEXT_REALFSID) {
		if (union_top) {
			ATTR_PACK8((*abp), union_top->mnt_vfsstat.f_fsid);
			abp->actual.forkattr |= ATTR_CMNEXT_REALFSID;
		} else if (mp) {
			ATTR_PACK8((*abp), mp->mnt_vfsstat.f_fsid);
			abp->actual.forkattr |= ATTR_CMNEXT_REALFSID;
		} else if (vp) {
			ATTR_PACK8((*abp), vp->v_mount->mnt_vfsstat.f_fsid);
""" + hunk_ext_realfsid + r"""			ATTR_PACK8((*abp), fsid);
		}
	}
	return 0;
}

static int sim_vfs_attr_pack_ext_call(mount_t mp, vnode_t vp, struct attrlist *alp,
    struct vnode_attr *vap, struct _attrlist_buf *out_ab)
{
	struct _attrlist_buf ab;
	memset(&ab, 0, sizeof(ab));
	int error = 0;
	int use_fork = 1;
	const char *relpathptr = NULL, *REALpathptr = NULL;
	ssize_t relpathlen = 0, REALpathlen = 0;
	int return_valid = 1, pack_invalid = 0;
""" + hunk_ext_call.split('if (error)')[0] + r"""
	*out_ab = ab;
	return error;
}

/* Verbatim bsd/vfs/kpi_vfs.c vnode_getattr() entry (flag clear + strip RAW) & exit (!vg_raw) */
#define VATTR_INIT(v) do { (v)->va_supported = 0; (v)->va_active = 0; (v)->va_vaflags = 0; } while (0)
#define VATTR_STALE_FILEID 0xDEADBEEFULL
#define VATTR_WANTED(v, a) do { (v)->va_active |= VNODE_ATTR_ ## a; } while (0)
#define VATTR_SET_SUPPORTED(v, a) do { (v)->va_supported |= VNODE_ATTR_ ## a; } while (0)
#define VATTR_CLEAR_SUPPORTED_ALL(v) do { (v)->va_supported = 0ULL; } while (0)
#define VNODE_ATTR_ALL (~0ULL)
#define VFMLINKTARGET 0x00000001U
static uint64_t g_sim_fs_fileid = 0;
static uint64_t g_sim_fs_parentid = 0;
static bool g_sim_fs_support_fileid = true;
static int g_vnop_saw_custom_vg_flags = 0;
static int g_getattr_calls = 0;
static int sim_vnode_getattr(vnode_t vp, struct vnode_attr *vap, vfs_context_t ctx) {
	(void)ctx;
	g_getattr_calls++;
	_Static_assert((VA_NATIVE_VG_RAW & VA_NATIVE_VG_DATA_FSID) == 0 &&
	    (VA_NATIVE_VG_RAW & VA_NATIVE_VG_ENCODED) == 0 &&
	    (VA_NATIVE_VG_DATA_FSID & VA_NATIVE_VG_ENCODED) == 0, "VG flags must be disjoint");
""" + hunk_kpi_entry[hunk_kpi_entry.index('#if XNU_TARGET_OS_OSX'):hunk_kpi_entry.index('#endif') + 6] + r"""
	/* Closed-source VNOP_GETATTR must NEVER observe any custom VA_NATIVE_VG_* flag! */
	if ((vap->va_vaflags & (VA_NATIVE_VG_RAW | VA_NATIVE_VG_DATA_FSID | VA_NATIVE_VG_ENCODED)) != 0) {
		g_vnop_saw_custom_vg_flags++;
	}
	if (VATTR_IS_ACTIVE(vap, va_fileid) && g_sim_fs_support_fileid) {
		vap->va_fileid = vp->ino ? vp->ino : g_sim_fs_fileid;
		VATTR_SET_SUPPORTED(vap, va_fileid);
	} else if (VATTR_IS_ACTIVE(vap, va_fileid)) {
		vap->va_fileid = VATTR_STALE_FILEID; /* filesystem did not return va_fileid */
	}
	if (VATTR_IS_ACTIVE(vap, va_parentid)) {
		vap->va_parentid = g_sim_fs_parentid;
		VATTR_SET_SUPPORTED(vap, va_parentid);
	}
	if (VATTR_IS_ACTIVE(vap, va_fsid) && vp->v_mount != NULL) {
		/* Real XNU (macos-droidvm-k27-parity) rewrites va_fsid via native_union_identity before VG! */
		mount_t id_mp = (vap->va_vaflags & VA_REALFSID) ? vp->v_mount : native_union_identity(vp->v_mount);
		vap->va_fsid = (uint32_t)id_mp->mnt_vfsstat.f_fsid.val[0];
		VATTR_SET_SUPPORTED(vap, va_fsid);
	}
	if (VATTR_IS_ACTIVE(vap, va_fsid64) && vp->v_mount != NULL) {
		vap->va_fsid64 = vp->v_mount->mnt_vfsstat.f_fsid;
		VATTR_SET_SUPPORTED(vap, va_fsid64);
	}
	{
		{
			{
""" + hunk_kpi_raw.split('#endif')[0] + r"""
	return 0;
}

/* Verbatim bsd/vfs/vfs_attrlist.c vfs_attr_pack_ext() cleanup */
static void sim_vfs_attr_pack_ext_cleanup(struct vnode_attr *vap, struct attrlist *alp,
    uint64_t orig_active, struct attrlist orig_al)
{
	mount_t mp = NULL;
	uint32_t ouid = 0, ogid = 0; (void)mp; (void)ouid; (void)ogid;
	{
""" + hunk_pack_clean.split('out:')[0].replace('vap->va_uid = ouid;', '').replace('vap->va_gid = ogid;', '') + r"""
}

/* Verbatim bsd/vfs/vfs_attrlist.c vattr_get_alt_data() ordinary parentid fetch (Finding 2 & Finding 5) */
static void sim_vattr_get_alt_data_parent(vnode_t dvp, struct vnode_attr *vap, vfs_context_t ctx) {
	#define vnode_getattr sim_vnode_getattr
""" + hunk_alt_parent + r"""
	#undef vnode_getattr
}

/* Verbatim bsd/vfs/vfs_attrlist.c vattr_get_alt_data() cross-volume firmlink parentid fetch (Finding 2) */
static void sim_vattr_get_alt_data_firmlink(vnode_t vp, vnode_t dvp, struct vnode_attr *vap, vfs_context_t ctx) {
	#define vnode_getattr sim_vnode_getattr
""" + hunk_alt_firmlink.split('vnode_put(dvp)')[0] + r"""
	#undef vnode_getattr
}

/* Verbatim VA_NATIVE_VG_RAW in vfs_cache.c, vfs_subr.c, null_vnops.c, vfs_fsevents.c */
static uint64_t sim_raw_parent_lookup(vnode_t vp, int which_site) {
	struct vnode_attr va;
	if (which_site == 0) {
		int fixhardlink = 0; (void)fixhardlink;
""" + hunk_cache_raw.split('if (fixhardlink)')[0].replace('vnode_drop(vp);', '') + r"""
	} else if (which_site == 1) {
""" + hunk_subr_raw.split('/* Get the vnode')[0].replace('}', '') + r"""
	} else if (which_site == 2) {
		/* bsd/miscfs/nullfs/null_vnops.c null_get_lowerparent() */
""" + hunk_null_raw[hunk_null_raw.index('VATTR_INIT(&va);'):].split('error = vnode_getattr')[0] + r"""
	} else {
		/* bsd/vfs/vfs_fsevents.c hardlink cache reset */
		void *link_name = NULL; (void)link_name;
""" + hunk_fsevents_orig.split('VATTR_WANTED(&va, va_name)')[0].split('if (vp->v_mount->mnt_kern_flag')[1].split('{', 1)[1] + r"""
	}
	assert(sim_vnode_getattr(vp, &va, NULL) == 0);
	assert(VATTR_IS_SUPPORTED(&va, va_parentid));
	return va.va_parentid;
}

/* Verbatim bsd/vfs/vfs_fsevents.c add_fsevent() FSE_ARG_VNODE first getattr (RAW) + raw capture + re-encode */
static uint64_t g_fse_vg_raw_linkid = 0;
static bool g_fse_vg_raw_linkid_valid = false;
static uint32_t g_fse_event_vaflags = 0; /* va.va_vaflags recorded by the first getattr */
static int sim_fsevents_first_getattr(vnode_t vp, struct vnode_attr *vap) {
	int ret = 0;
	#define vnode_getattr sim_vnode_getattr
	#define vfs_context_kernel() NULL
	#define va (*vap)
	#define vg_raw_linkid g_fse_vg_raw_linkid
	#define vg_raw_linkid_valid g_fse_vg_raw_linkid_valid
""" + hunk_fsevents_firstraw[hunk_fsevents_firstraw.index('VATTR_INIT(&va);'):hunk_fsevents_firstraw.index('VATTR_WANTED(&va, va_fsid);')] + r"""
	VATTR_WANTED(vap, va_fsid);
	VATTR_WANTED(vap, va_fileid);
	if ((ret = vnode_getattr(vp, vap, vfs_context_kernel())) != 0) {
		return ret;
	}
""" + hunk_fsevents_encode[hunk_fsevents_encode.index('#if XNU_TARGET_OS_OSX'):hunk_fsevents_encode.index('cur->regular_event.dev')] + r"""
	#undef vnode_getattr
	#undef va
	#undef vg_raw_linkid
	#undef vg_raw_linkid_valid
	g_fse_event_vaflags = vap->va_vaflags;
	#undef vfs_context_kernel
	return 0;
}

static bool g_vg_member_walk = false;
/* Verbatim bsd/vfs/vfs_fsevents.c add_fsevent() sibling hardlink orig_linkid selection */
static uint64_t sim_fsevents_orig_linkid(vnode_t vp, uint64_t event_ino) {
	struct { struct { uint64_t ino; } regular_event; } cur_s = { .regular_event = { .ino = event_ino } };
	__typeof__(&cur_s) cur = &cur_s;
	uint64_t orig_linkid = 0;
	uint64_t vg_raw_linkid = g_fse_vg_raw_linkid;
	bool vg_raw_linkid_valid = g_fse_vg_raw_linkid_valid;
	struct vnode_attr va = { .va_vaflags = g_fse_event_vaflags };
	#define vg_member_walk g_vg_member_walk
""" + hunk_fsevents_orig[hunk_fsevents_orig.index('if (orig_linkid == 0)'):].split('orig_linkcount =')[0] + r"""
	}
	#undef vg_member_walk
	g_fse_event_vaflags = 0; /* consumed by this walk start; later walks re-run the first getattr */
	(void)cur;
	return orig_linkid;
}

/* Verbatim bsd/vfs/vfs_syscalls.c native_vg_vnode_from_raw_id() + native_vg_fsgetpath_raw() lookup */
typedef unsigned long vm_size_t;
typedef char *caddr_t;
static mount_t g_raw_vget_mount = NULL;
static uint64_t g_raw_vget_ino = 0;
static int g_raw_vget_calls = 0;
static mount_t g_raw_vget_log_mount[32];
static uint64_t g_raw_vget_log_ino[32];
static int g_vnode_puts = 0;
static int g_mac_calls = 0;
static int g_mac_err = 0;
static int g_bp_calls = 0;
static int g_bp_last_flags = 0;
static int g_bp_eagain_left = 0;
static int g_busy_calls = 0;
static int g_unbusy_calls = 0;
static mount_t g_enoent_mount = NULL;     /* VFS_VGET on this mount returns ENOENT */
static uint64_t g_enoent_ino = 0;
static void sim_raw_log_reset(void) {
	g_raw_vget_calls = 0; g_raw_vget_mount = NULL; g_raw_vget_ino = 0;
	g_vnode_puts = 0; g_mac_calls = 0; g_bp_calls = 0; g_bp_last_flags = 0;
	g_busy_calls = 0; g_unbusy_calls = 0;
}
static int g_busy_fail = 0;
static int g_root_calls = 0;
/* Mirrors bsd/vfs/vfs_subr.c vfs_busy(): MNT_LDEAD, or MNT_LUNMOUNT with LK_NOWAIT, returns ENOENT. */
static int sim_raw_vfs_busy(mount_t mp, int flags) {
	g_busy_calls++;
	if (g_busy_fail) return EBUSY;
	if (mp->mnt_lflag & MNT_LDEAD) return ENOENT;
	if ((mp->mnt_lflag & MNT_LUNMOUNT) && ((flags & LK_NOWAIT) || (mp->mnt_lflag & MNT_LDEAD))) return ENOENT;
	return 0;
}
static void sim_raw_vfs_unbusy(mount_t mp) { (void)mp; g_unbusy_calls++; }
static void sim_raw_vnode_put(vnode_t vp) { (void)vp; g_vnode_puts++; }
static int sim_raw_VFS_VGET(mount_t mp, ino64_t ino, vnode_t *vpp, vfs_context_t ctx) {
	g_raw_vget_mount = mp;
	g_raw_vget_ino = (uint64_t)ino;
	if (g_raw_vget_calls < 32) {
		g_raw_vget_log_mount[g_raw_vget_calls] = mp;
		g_raw_vget_log_ino[g_raw_vget_calls] = (uint64_t)ino;
	}
	g_raw_vget_calls++;
	if (g_enoent_mount != NULL && mp == g_enoent_mount && (uint64_t)ino == g_enoent_ino) {
		return ENOENT;
	}
	return VFS_VGET(mp, ino, vpp, ctx);
}
static int sim_raw_VFS_ROOT(mount_t mp, vnode_t *vpp, vfs_context_t ctx) {
	g_root_calls++;
	g_raw_vget_mount = mp;
	g_raw_vget_ino = 2;
	if (g_raw_vget_calls < 32) {
		g_raw_vget_log_mount[g_raw_vget_calls] = mp;
		g_raw_vget_log_ino[g_raw_vget_calls] = 2;
	}
	g_raw_vget_calls++;
	return VFS_ROOT(mp, vpp, ctx);
}
static int sim_raw_build_path(vnode_t vp, char *buf, int buflen, int *len, int flags, vfs_context_t ctx) {
	(void)vp; (void)ctx;
	g_bp_calls++;
	g_bp_last_flags = flags;
	if (g_bp_eagain_left > 0) { g_bp_eagain_left--; return EAGAIN; }
	if (buflen > 0) buf[0] = 0;
	*len = 1;
	return 0;
}
static int sim_raw_mac_check(vfs_context_t ctx, vnode_t vp) { (void)ctx; (void)vp; g_mac_calls++; return g_mac_err; }
static int g_suser_ret = 0; /* 0 = root (suser succeeds), EPERM = unprivileged */
static int sim_raw_suser(vfs_context_t ctx) { (void)ctx; return g_suser_ret; }
#define vfs_busy sim_raw_vfs_busy
#define vfs_unbusy sim_raw_vfs_unbusy
#define vnode_put(vp) sim_raw_vnode_put(vp)
#define VFS_VGET sim_raw_VFS_VGET
#define VFS_ROOT sim_raw_VFS_ROOT
#define build_path sim_raw_build_path
#define mac_vnode_check_fsgetpath sim_raw_mac_check
#define vfs_context_suser sim_raw_suser
#define AUDIT_ARG(a, b) ((void)0)
#define kdebug_debugid_enabled(x) 0
#define kdebug_vfs_lookup(...) ((void)0)
#define MAXLONGPATHLEN 8192
#define BUILDPATH_CHECKACCESS 0x2
#define BUILDPATH_CHECK_MOVED 0x4
#define BUILDPATH_NO_FIRMLINK 0x10
#define FSOPT_NOFIRMLINKPATH 0x00000080
#define CONFIG_UNION_MOUNTS 1
#define CONFIG_MACF 1
#define NULLVP NULL
""" + hunk_syscalls_rawpath[hunk_syscalls_rawpath.index('#if XNU_TARGET_OS_OSX'):hunk_syscalls_rawpath.rindex('#endif /* XNU_TARGET_OS_OSX */') + len('#endif /* XNU_TARGET_OS_OSX */')] + r"""
#undef VFS_VGET
#undef VFS_ROOT
#undef vfs_busy
#undef vfs_unbusy
#undef vnode_put

/* Original fsgetpath_internal() path (mount_lookupby_volfsid semantics) for non-VG mounts */
static int g_fsgetpath_internal_calls = 0;
static int32_t g_fsg_last_fsid0 = 0;
static uint64_t g_fsg_last_objid = 0;
static int g_fsg_last_opts = 0;
static int g_fsg_last_buflen = 0;
static mount_t g_fsg_result_mount = NULL;
static mount_t sim_mount_by_fsid0(int32_t fsid0) {
	mount_t mp;
	TAILQ_FOREACH(mp, &mountlist, mnt_list) {
		if (mp->mnt_vfsstat.f_fsid.val[0] == fsid0) return mp;
	}
	return NULL;
}
/* Emulates fsgetpath_internal() -> vnode_getfromid(): VGET on the fsid mount, with the
 * original MNT_UNION fallback to the covered mount on ENOENT. */
static int sim_fsgetpath_internal(vfs_context_t ctx, int32_t fsid0, uint64_t objid, int buflen, char *buf, int opts, int *outlen) {
	(void)ctx; (void)buf;
	g_fsgetpath_internal_calls++;
	g_fsg_last_fsid0 = fsid0;
	g_fsg_last_objid = objid;
	g_fsg_last_opts = opts;
	g_fsg_last_buflen = buflen;
	if (outlen) *outlen = 1;
	mount_t mp = sim_mount_by_fsid0(fsid0);
	g_fsg_result_mount = mp;
	if (mp != NULL && g_enoent_mount == mp && objid == g_enoent_ino) {
		if ((mp->mnt_flag & MNT_UNION) && mp->mnt_vnodecovered != NULL) {
			g_fsg_result_mount = mp->mnt_vnodecovered; /* unrelated same-numbered file below */
			return 0;
		}
		return ENOENT;
	}
	return 0;
}

/* Verbatim bsd/vfs/vfs_fsevents.c sibling lookup step; next_linkid passed BY POINTER so cursor writes are visible */
static uint64_t g_fse_lookup_ino_seen = 0;
static mount_t g_fse_lookup_mount_seen = NULL;
static int sim_fsevents_fsg_step(vnode_t link_vp, uint64_t *next_linkid_p) {
	uint64_t next_linkid = *next_linkid_p;
	vfs_context_t ctx = NULL;
	char path_override[16];
	int path_override_len = 16;
	int iret = 0;
	int orig_linkcount = 1; (void)orig_linkcount;
	bool vg_member_walk = g_vg_member_walk;
	sim_raw_log_reset();
	g_fsgetpath_internal_calls = 0;
	#define fsgetpath_internal sim_fsgetpath_internal
""" + hunk_fsevents_fsg[hunk_fsevents_fsg.index('#if XNU_TARGET_OS_OSX'):].split('orig_linkcount--')[0] + r"""
	}
	#undef fsgetpath_internal
	*next_linkid_p = next_linkid;
	g_fse_lookup_ino_seen = g_raw_vget_ino;
	g_fse_lookup_mount_seen = g_raw_vget_mount;
	return iret;
}

/* Start an independent sibling walk: fresh first getattr (raw id + event encoding) then orig_linkid selection. */
static uint64_t sim_fsevents_begin_walk(vnode_t vp, struct vnode_attr *vap) {
	VATTR_INIT(vap);
	assert(sim_fsevents_first_getattr(vp, vap) == 0);
	return sim_fsevents_orig_linkid(vp, vap->va_fileid);
}

/* Two consecutive sibling iterations: records every APFSIOC_NEXT_LINK cursor input and lookup input. */
static void sim_fsevents_two_rounds(vnode_t link_vp, uint64_t orig_linkid, uint64_t ioctl_in[2], uint64_t lookup_in[2]) {
	static const uint64_t apfs_next[2] = { 0x11ULL, 0x12ULL };
	uint64_t next_linkid = 0;
	if (next_linkid == 0) {
		next_linkid = orig_linkid;
	}
	for (int round = 0; round < 2; round++) {
		ioctl_in[round] = next_linkid;           /* VNOP_IOCTL(APFSIOC_NEXT_LINK, &next_linkid) input */
		next_linkid = apfs_next[round];          /* APFS returns the next raw sibling id */
		assert(sim_fsevents_fsg_step(link_vp, &next_linkid) == 0);
		lookup_in[round] = g_fse_lookup_ino_seen;
	}
}

int main(void) {
	struct mount sys_top  = { .mnt_vfsstat = { .f_fsid = { .val = { 0x01000010, 26 } } }, .mnt_flag = MNT_UNION, .id = 1 };
	struct mount sys_base = { .mnt_vfsstat = { .f_fsid = { .val = { 0x01000011, 26 } } }, .id = 2 };
	struct mount data_mp  = { .mnt_vfsstat = { .f_fsid = { .val = { 0x01000012, 26 } } }, .id = 3 };
	TAILQ_INSERT_TAIL(&mountlist, &sys_top, mnt_list);
	TAILQ_INSERT_TAIL(&mountlist, &sys_base, mnt_list);
	TAILQ_INSERT_TAIL(&mountlist, &data_mp, mnt_list);
	sys_top.mnt_kern_flag |= MNTK_PATH_FROM_ID;
	sys_base.mnt_kern_flag |= MNTK_PATH_FROM_ID;
	data_mp.mnt_kern_flag |= MNTK_PATH_FROM_ID;

	native_owner_vg_vfs = 1;
	assert(native_vg_vfs_activate(&sys_top, &sys_base, &data_mp));

	/* A. Real dounmount() MNT_FORCE failure with goto out: must suspend during VFS_UNMOUNT and restore after! */
	g_vfs_unmount_err = EBUSY;
	g_vfs_unmount_active_seen = -1;
	assert(sim_dounmount(&data_mp, MNT_FORCE, 1, NULL) == EBUSY);
	assert(g_vfs_unmount_active_seen == 0);
	assert(native_vg_mount_role(&data_mp) == NATIVE_VG_ROLE_DATA);
	assert(native_vg_mount_role(&sys_base) == NATIVE_VG_ROLE_SYS_BASE);
	assert((data_mp.mnt_lflag & (MNT_LUNMOUNT | MNT_LFORCE)) == 0);

	/* B. unmount_callback() failure at entry (EBUSY) and in VFS_UNMOUNT: must NOT prematurely zero active! */
	g_dounmount_entry_ebusy = 1;
	assert(sim_unmount_callback(&sys_base) == EBUSY);
	assert(native_vg_mount_role(&sys_base) == NATIVE_VG_ROLE_SYS_BASE);
	g_dounmount_entry_ebusy = 0;

	g_vfs_unmount_err = EBUSY;
	assert(sim_unmount_callback(&sys_base) == EBUSY);
	assert(native_vg_mount_role(&sys_base) == NATIVE_VG_ROLE_SYS_BASE);

	/* Retry succeeds -> permanently deactivated. */
	g_vfs_unmount_err = 0;
	assert(sim_unmount_callback(&sys_base) == 0);
	assert(native_vg_mount_role(&sys_base) == 0);
	assert(native_vg_mount_role(&data_mp) == 0);

	/* C. Real getdirentries_common() call-site: direct sys_base + union sys_top -> sys_base traversal! */
	assert(native_vg_vfs_activate(&sys_top, &sys_base, &data_mp));
	uint8_t raw_sb[512];
	size_t off = 0;
	size_t p0 = off; off = pack_de(raw_sb, off, 2ULL, ".");
	size_t p1 = off; off = pack_de(raw_sb, off, 1ULL, "low1");
	size_t p2 = off; off = pack_de(raw_sb, off, 0x10ULL, "low10");
	size_t p3 = off; off = pack_de(raw_sb, off, 0xFFFFFFFFULL, "lowff");
	size_t p4 = off; off = pack_de(raw_sb, off, 0x0FFFFFFF00000019ULL, "nat19");

	struct vnode sb_dir = { .v_mount = &sys_base, .dirent_data = raw_sb, .dirent_len = off };
	uint8_t uout[512];
	ssize_t nbytes = 0;
	int eof = 0;
	assert(sim_getdirentries_common(&sb_dir, CAST_USER_ADDR_T(uout), sizeof(uout), &nbytes, &eof, VNODE_READDIR_EXTENDED) == 0);
	assert((size_t)nbytes == off);
	const struct { size_t pos; uint64_t exp; } exp_sb[] = {
		{ p0, 2ULL },
		{ p1, 0x0FFFFFFD00000001ULL },
		{ p2, 0x0FFFFFFD00000010ULL },
		{ p3, 0x0FFFFFFDFFFFFFFFULL },
		{ p4, 0x0FFFFFFF00000019ULL },
	};
	for (size_t i = 0; i < 5; i++) {
		uint64_t got = 0;
		memcpy(&got, uout + exp_sb[i].pos + offsetof(struct direntry, d_ino), sizeof(got));
		assert(got == exp_sb[i].exp);
	}

	/* Union traversal: upper sys_top returns EOF (0 bytes) -> goto unionread on lower sys_base! */
	sb_dir.dirent_eof_returned = false;
	struct vnode top_dir = { .v_mount = &sys_top, .union_below = &sb_dir, .dirent_data = NULL, .dirent_len = 0 };
	memset(uout, 0, sizeof(uout));
	nbytes = 0;
	assert(sim_getdirentries_common(&top_dir, CAST_USER_ADDR_T(uout), sizeof(uout), &nbytes, &eof, VNODE_READDIR_EXTENDED) == 0);
	assert((size_t)nbytes == off);
	for (size_t i = 0; i < 5; i++) {
		uint64_t got = 0;
		memcpy(&got, uout + exp_sb[i].pos + offsetof(struct direntry, d_ino), sizeof(got));
		assert(got == exp_sb[i].exp);
	}

	/* data_mp must NOT allocate a bounce buffer */
	int kalloc_before = g_kalloc_tag_cnt;
	struct vnode data_dir = { .v_mount = &data_mp, .dirent_data = raw_sb, .dirent_len = off };
	assert(sim_getdirentries_common(&data_dir, CAST_USER_ADDR_T(uout), sizeof(uout), &nbytes, &eof, VNODE_READDIR_EXTENDED) == 0);
	assert(g_kalloc_tag_cnt == kalloc_before);

	/* D. Snapshot consistency across Case D (vnode_getattr active -> unmount suspends -> pack_internal) */
	struct vnode_attr va_d = {
		.va_active = VNODE_ATTR_va_fileid | VNODE_ATTR_va_fsid,
		.va_supported = VNODE_ATTR_va_fileid | VNODE_ATTR_va_fsid,
		.va_fileid = 0x42ULL,
		.va_fsid = 0x01000011U,
	};
	native_vg_encode_vattr(&sys_base, &va_d, false);
	assert(va_d.va_fileid == 0x0FFFFFFD00000042ULL && va_d.va_fsid == 0x01000012U);
	assert(native_vg_on_unmount_begin(&data_mp));
	fsid_t snap_fsid = {{0}};
	assert(native_vg_encode_vattr_snapshot(&sys_base, &va_d, false, &snap_fsid));
	assert(snap_fsid.val[0] == 0x01000012);
	native_vg_on_unmount_abort(&data_mp);

	/* E. Real multi-threaded CAS contention + concurrent snapshot readers */
	g_mt_data = &data_mp;
	g_mt_base = &sys_base;
	atomic_store(&g_mt_stop, false);
	atomic_store(&g_mt_snap_checks, 0ULL);
	pthread_t w1, w2, w3, r1;
	assert(pthread_create(&r1, NULL, mt_reader_worker, NULL) == 0);
	assert(pthread_create(&w1, NULL, mt_unmount_worker, &data_mp) == 0);
	assert(pthread_create(&w2, NULL, mt_unmount_worker, &sys_base) == 0);
	assert(pthread_create(&w3, NULL, mt_unmount_worker, &sys_top) == 0);
	assert(pthread_join(w1, NULL) == 0);
	assert(pthread_join(w2, NULL) == 0);
	assert(pthread_join(w3, NULL) == 0);
	/* Startup barrier: the reader must complete at least one iteration before it may be stopped. */
	while (atomic_load_explicit(&g_mt_snap_checks, memory_order_relaxed) == 0ULL) {
	}
	atomic_store_explicit(&g_mt_stop, true, memory_order_release);
	assert(pthread_join(r1, NULL) == 0);
	assert(native_vg_mount_role(&data_mp) == NATIVE_VG_ROLE_DATA);
	assert(native_vg_mount_role(&sys_base) == NATIVE_VG_ROLE_SYS_BASE);
	assert(atomic_load(&g_mt_snap_checks) > 0ULL);

	/* F1 (REAL HUNK). vn_stat_noauth() tear prevention across active 1 -> 2 */
	g_union_sys_base = &sys_base;
	g_union_sys_top  = &sys_top;
	{
		struct vnode sb_vp = { .v_mount = &sys_base, .ino = 0x77ULL };
		struct vnode_attr va_s;
		VATTR_INIT(&va_s);
		VATTR_WANTED(&va_s, va_fileid);
		VATTR_WANTED(&va_s, va_fsid);
		assert(sim_vnode_getattr(&sb_vp, &va_s, NULL) == 0);
		assert(va_s.va_fileid == 0x0FFFFFFD00000077ULL && va_s.va_fsid == 0x01000012U);
		assert((va_s.va_vaflags & (VA_NATIVE_VG_ENCODED | VA_NATIVE_VG_DATA_FSID)) ==
		    (VA_NATIVE_VG_ENCODED | VA_NATIVE_VG_DATA_FSID));

		/* Concurrent forced unmount suspends VG BEFORE vn_stat_noauth union check! */
		assert(native_vg_on_unmount_begin(&data_mp));
		assert(sim_vn_stat_noauth_guard(&sb_vp, va_s, 0) == 0x01000012); /* NO tear to sys_top! */

		/* While suspended, fresh vnode_getattr produces raw ino + sys_base fsid -> union rewrites st_dev to sys_top */
		struct vnode_attr va_s2;
		VATTR_INIT(&va_s2);
		VATTR_WANTED(&va_s2, va_fileid);
		VATTR_WANTED(&va_s2, va_fsid);
		assert(sim_vnode_getattr(&sb_vp, &va_s2, NULL) == 0);
		assert(va_s2.va_fileid == 0x77ULL && va_s2.va_fsid == 0x01000010U);
		assert(sim_vn_stat_noauth_guard(&sb_vp, va_s2, 0) == 0x01000010);
		native_vg_on_unmount_abort(&data_mp);

		/* needsrealdev != 0 always gets sys_top even when VG is active */
		struct vnode_attr va_s3;
		VATTR_INIT(&va_s3);
		va_s3.va_vaflags = VA_REALFSID;
		VATTR_WANTED(&va_s3, va_fileid);
		VATTR_WANTED(&va_s3, va_fsid);
		assert(sim_vnode_getattr(&sb_vp, &va_s3, NULL) == 0);
		assert(sim_vn_stat_noauth_guard(&sb_vp, va_s3, 1) == 0x01000010);
	}

	/* Finding 1 (REAL HUNKS). build_path_with_parent / vnode_getparent_byid / vfs_fsevents raw parentid -> VFS_VGET */
	{
		struct vnode sb_vp = { .v_mount = &sys_base, .ino = 0x55ULL };
		struct vnode st_vp = { .v_mount = &sys_top,  .ino = 0x66ULL };
		struct vnode dt_vp = { .v_mount = &data_mp,  .ino = 0x77ULL };
		/* sys_base low parent inode (0x10) must NOT be encoded to 0x0FFFFFFD00000010 for VFS_VGET */
		g_sim_fs_parentid = 0x10ULL;
		for (int site = 0; site < 4; site++) {
			assert(sim_raw_parent_lookup(&sb_vp, site) == 0x10ULL);
			assert(sim_raw_parent_lookup(&st_vp, site) == 0x10ULL);
		}
		/* Data root directory (ino 2) */
		g_sim_fs_parentid = 2ULL;
		for (int site = 0; site < 4; site++) {
			assert(sim_raw_parent_lookup(&dt_vp, site) == 2ULL);
		}
		/* Contrast: normal user vnode_getattr WITHOUT VA_NATIVE_VG_RAW STILL encodes va_parentid */
		g_sim_fs_parentid = 0x10ULL;
		struct vnode_attr va_user;
		VATTR_INIT(&va_user);
		VATTR_WANTED(&va_user, va_parentid);
		assert(sim_vnode_getattr(&sb_vp, &va_user, NULL) == 0);
		assert(va_user.va_parentid == 0x0FFFFFFD00000010ULL);
	}

	/* Finding 2 (REAL HUNK). getattrlist(FILEID | PARENTID | FSID) with vattr_get_alt_data across forced suspend */
	{
		struct vnode sb_vp  = { .v_mount = &sys_base, .ino = 0x88ULL };
		struct vnode sb_dvp = { .v_mount = &sys_base, .ino = 0x10ULL };
		struct vnode_attr va_p;
		VATTR_INIT(&va_p);
		VATTR_WANTED(&va_p, va_fileid);
		VATTR_WANTED(&va_p, va_fsid64);
		/* 1. Initial vnode_getattr while active=1 (FS didn't return va_parentid) */
		assert(sim_vnode_getattr(&sb_vp, &va_p, NULL) == 0);
		assert(va_p.va_fileid == 0x0FFFFFFD00000088ULL);
		assert(va_p.va_fsid64.val[0] == 0x01000012);
		/* 2. Concurrent forced unmount suspends VG (active=2) BEFORE vattr_get_alt_data()! */
		assert(native_vg_on_unmount_begin(&data_mp));
		/* 3. Snapshot recovery STILL returns Data FSID */
		fsid_t snap_p = {{0}};
		assert(native_vg_encode_vattr_snapshot(&sys_base, &va_p, false, &snap_p));
		assert(snap_p.val[0] == 0x01000012);
		/* 4. vattr_get_alt_data() fetches raw dvp fileid and encodes using vap's VG decision -> encoded parentid! */
		sim_vattr_get_alt_data_parent(&sb_dvp, &va_p, NULL);
		assert(VATTR_IS_SUPPORTED(&va_p, va_parentid));
		assert(va_p.va_parentid == 0x0FFFFFFD00000010ULL);
		native_vg_on_unmount_abort(&data_mp);
	}

	/* F2 + Finding 4. Explicit per-request flags eliminate conflicting-field / address-reuse / non-member false positives */
	{
		/* Case F2a: ATTR_CMN_FILEID | ATTR_CMN_FSID (va_fsid64 only, no va_fsid) */
		struct vnode_attr va_f2a = {
			.va_active = VNODE_ATTR_va_fileid | VNODE_ATTR_va_fsid64,
			.va_supported = VNODE_ATTR_va_fileid | VNODE_ATTR_va_fsid64,
			.va_fileid = 0x88ULL,
			.va_fsid64 = { .val = { 0x01000011, 26 } },
		};
		native_vg_encode_vattr(&sys_base, &va_f2a, false);
		assert(va_f2a.va_fileid == 0x0FFFFFFD00000088ULL);
		assert(va_f2a.va_fsid64.val[0] == 0x01000012 && va_f2a.va_fsid64.val[1] == 26);

		/* Case F2b: filesystem did NOT support va_fsid64 (only active) -> VATTR_RETURN marks supported */
		struct vnode_attr va_f2b = {
			.va_active = VNODE_ATTR_va_fileid | VNODE_ATTR_va_fsid64,
			.va_supported = VNODE_ATTR_va_fileid,
			.va_fileid = 0x89ULL,
		};
		native_vg_encode_vattr(&sys_base, &va_f2b, false);
		assert(va_f2b.va_fileid == 0x0FFFFFFD00000089ULL);
		assert(VATTR_IS_SUPPORTED(&va_f2b, va_fsid64));
		assert(va_f2b.va_fsid64.val[0] == 0x01000012 && va_f2b.va_fsid64.val[1] == 26);

		assert(native_vg_on_unmount_begin(&data_mp));
		fsid_t sf2a = {{0}}, sf2b = {{0}};
		assert(native_vg_encode_vattr_snapshot(&sys_base, &va_f2a, false, &sf2a));
		assert(sf2a.val[0] == 0x01000012 && sf2a.val[1] == 26);
		assert(native_vg_encode_vattr_snapshot(&sys_base, &va_f2b, false, &sf2b));
		assert(sf2b.val[0] == 0x01000012 && sf2b.val[1] == 26);

		/* Finding 4 negative control 1: conflicting fields (va_fsid == Data, va_fsid64 != Data) WITHOUT VA_NATIVE_VG_DATA_FSID */
		struct vnode_attr va_conflict = {
			.va_active = VNODE_ATTR_va_fileid | VNODE_ATTR_va_fsid | VNODE_ATTR_va_fsid64,
			.va_supported = VNODE_ATTR_va_fileid | VNODE_ATTR_va_fsid | VNODE_ATTR_va_fsid64,
			.va_vaflags = 0,
			.va_fileid = 0x99ULL,
			.va_fsid = 0x01000012U,
			.va_fsid64 = { .val = { 0x01000011, 26 } },
		};
		fsid_t s_conf = {{0}};
		assert(!native_vg_encode_vattr_snapshot(&sys_base, &va_conflict, false, &s_conf));
		assert(!native_vg_vattr_has_data_fsid(&sys_base, &va_conflict));

		/* Finding 4 negative control 2: non-member mount with same FSID as Data */
		struct mount foreign_mp = { .mnt_vfsstat = { .f_fsid = { .val = { 0x01000012, 26 } } }, .id = 77 };
		struct vnode_attr va_foreign = {
			.va_active = VNODE_ATTR_va_fileid | VNODE_ATTR_va_fsid,
			.va_supported = VNODE_ATTR_va_fileid | VNODE_ATTR_va_fsid,
			.va_vaflags = VA_NATIVE_VG_ENCODED | VA_NATIVE_VG_DATA_FSID,
			.va_fileid = 0x99ULL,
			.va_fsid = 0x01000012U,
		};
		assert(!native_vg_encode_vattr_snapshot(&foreign_mp, &va_foreign, false, &s_conf));
		assert(!native_vg_vattr_has_data_fsid(&foreign_mp, &va_foreign));
		native_vg_on_unmount_abort(&data_mp);
	}

	/* F3 + Finding 5 (REAL HUNKS). Vnode-less bulk ATTR_CMNEXT_REALDEVID / ATTR_CMNEXT_REALFSID & va_devid fallback */
	{
		struct attrlist al = { .commonattr = 0, .forkattr = ATTR_CMNEXT_REALDEVID | ATTR_CMNEXT_REALFSID };
		struct mount *bulk_cases[3] = { &sys_top, &sys_base, &data_mp };
		int32_t exp_dev[3] = { 0x01000010, 0x01000010, 0x01000012 };
		for (int c = 0; c < 3; c++) {
			mount_t bulk_mp = bulk_cases[c];
			g_uthread.uu_native_union_bulk = bulk_mp;
			struct vnode_attr va_b = {
				.va_active = VNODE_ATTR_va_fileid | VNODE_ATTR_va_fsid | VNODE_ATTR_va_fsid64,
				.va_supported = VNODE_ATTR_va_fileid | VNODE_ATTR_va_fsid | VNODE_ATTR_va_fsid64,
				.va_fileid = 0x99ULL,
				.va_fsid = (uint32_t)bulk_mp->mnt_vfsstat.f_fsid.val[0],
				.va_fsid64 = bulk_mp->mnt_vfsstat.f_fsid,
			};
			fsid_t df = {{0}};
			assert(native_vg_encode_vattr_snapshot(bulk_mp, &va_b, false, &df));
			assert(va_b.va_fsid == 0x01000012U); /* va_fsid is now Data even for sys_top! */

			struct _attrlist_buf ab;
			assert(sim_vfs_attr_pack_ext_call(NULL, NULL, &al, &va_b, &ab) == 0);
			uint32_t packed_dev = 0;
			fsid_t packed_fsid = {{0}};
			memcpy(&packed_dev, ab.buf, 4);
			memcpy(&packed_fsid, ab.buf + 4, 8);
			assert((int32_t)packed_dev == exp_dev[c]);
			assert(packed_fsid.val[0] == exp_dev[c]);
			assert(ab.actual.forkattr == (ATTR_CMNEXT_REALDEVID | ATTR_CMNEXT_REALFSID)); /* 0xC0! */
		}

		/* Finding 5: mount-less fallback (mp == NULL, vp == NULL, uu_native_union_bulk == NULL) with ONLY va_devid + va_fsid64 */
		g_uthread.uu_native_union_bulk = NULL;
		struct vnode_attr va_devonly = {
			.va_active = VNODE_ATTR_va_devid | VNODE_ATTR_va_fsid64,
			.va_supported = VNODE_ATTR_va_devid | VNODE_ATTR_va_fsid64,
			.va_devid = 0x01000055U,
			.va_fsid64 = { .val = { 0x01000055, 26 } },
		};
		struct _attrlist_buf ab_dev;
		assert(sim_vfs_attr_pack_ext_call(NULL, NULL, &al, &va_devonly, &ab_dev) == 0);
		uint32_t p_dev = 0;
		fsid_t p_fsid = {{0}};
		memcpy(&p_dev, ab_dev.buf, 4);
		memcpy(&p_fsid, ab_dev.buf + 4, 8);
		assert(p_dev == 0x01000055U);
		assert(p_fsid.val[0] == 0x01000055);
		assert(ab_dev.actual.forkattr == (ATTR_CMNEXT_REALDEVID | ATTR_CMNEXT_REALFSID)); /* 0xC0, not 0x80! */
	}

	/* Round-4 Finding 1 (REAL HUNKS). Reused vnode_attr across bulk entries and consecutive vnode_getattr calls */
	{
		/* 1a. Two consecutive bulk entries reusing the SAME struct vnode_attr (active=1) */
		struct attrlist bulk_al = { .commonattr = ATTR_CMN_DEVID | ATTR_CMN_FSID, .forkattr = 0 };
		struct attrlist orig_al = bulk_al;
		uint64_t orig_active = VNODE_ATTR_va_fileid | VNODE_ATTR_va_fsid | VNODE_ATTR_va_fsid64;
		struct vnode_attr reuse_va;
		VATTR_INIT(&reuse_va);
		reuse_va.va_active = orig_active;
		reuse_va.va_supported = orig_active;
		reuse_va.va_fileid = 0x11ULL;
		reuse_va.va_fsid = 0x01000011U;
		reuse_va.va_fsid64 = sys_base.mnt_vfsstat.f_fsid;
		fsid_t df1 = {{0}};
		assert(native_vg_encode_vattr_snapshot(&sys_base, &reuse_va, false, &df1));
		assert(reuse_va.va_fileid == 0x0FFFFFFD00000011ULL && df1.val[0] == 0x01000012);
		assert((reuse_va.va_vaflags & VA_NATIVE_VG_ENCODED) != 0);
		/* Run verbatim vfs_attr_pack_ext() cleanup! */
		sim_vfs_attr_pack_ext_cleanup(&reuse_va, &bulk_al, orig_active, orig_al);
		assert((reuse_va.va_vaflags & (VA_NATIVE_VG_ENCODED | VA_NATIVE_VG_DATA_FSID)) == 0);
		/* Entry #2 reuses reuse_va WITHOUT VATTR_INIT */
		reuse_va.va_supported = orig_active;
		reuse_va.va_fileid = 0x22ULL;
		reuse_va.va_fsid = 0x01000011U;
		reuse_va.va_fsid64 = sys_base.mnt_vfsstat.f_fsid;
		fsid_t df2 = {{0}};
		assert(native_vg_encode_vattr_snapshot(&sys_base, &reuse_va, false, &df2));
		assert(reuse_va.va_fileid == 0x0FFFFFFD00000022ULL && df2.val[0] == 0x01000012);
		sim_vfs_attr_pack_ext_cleanup(&reuse_va, &bulk_al, orig_active, orig_al);

		/* Entry #3 while suspended must NOT inherit entry #2's Data FSID! */
		assert(native_vg_on_unmount_begin(&data_mp));
		reuse_va.va_supported = orig_active;
		reuse_va.va_fileid = 0x23ULL;
		reuse_va.va_fsid = 0x01000011U;
		reuse_va.va_fsid64 = sys_base.mnt_vfsstat.f_fsid;
		fsid_t df3 = {{0}};
		assert(!native_vg_encode_vattr_snapshot(&sys_base, &reuse_va, false, &df3));
		assert(reuse_va.va_fileid == 0x23ULL);
		native_vg_on_unmount_abort(&data_mp);

		/* 1b. Two consecutive vnode_getattr() calls reusing the SAME struct vnode_attr */
		struct vnode sb_vp1 = { .v_mount = &sys_base, .ino = 0x33ULL };
		struct vnode sb_vp2 = { .v_mount = &sys_base, .ino = 0x44ULL };
		struct vnode_attr vg_reuse;
		VATTR_INIT(&vg_reuse);
		VATTR_WANTED(&vg_reuse, va_fileid);
		VATTR_WANTED(&vg_reuse, va_fsid);
		assert(sim_vnode_getattr(&sb_vp1, &vg_reuse, NULL) == 0);
		assert(vg_reuse.va_fileid == 0x0FFFFFFD00000033ULL);
		/* Call #2 without VATTR_INIT: must clear stale VG flags and encode 0x44! */
		assert(sim_vnode_getattr(&sb_vp2, &vg_reuse, NULL) == 0);
		assert(vg_reuse.va_fileid == 0x0FFFFFFD00000044ULL);
		/* Also verify VNOP_GETATTR NEVER saw any custom VA_NATIVE_VG_* flags! */
		assert(g_vnop_saw_custom_vg_flags == 0);
	}

	/* Round-4 Finding 2 (REAL HUNK). Cross-volume firmlink parentid override in vattr_get_alt_data() */
	{
		struct vnode data_target = { .v_mount = &data_mp, .ino = 0x500ULL };
		struct vnode top_src     = { .v_mount = &sys_top,  .ino = 0x200ULL };
		struct vnode base_src    = { .v_mount = &sys_base, .ino = 0x201ULL };
		g_sim_fs_parentid = 0x10ULL; /* System firmlink source's parent inode */

		/* 2a. sys_top source -> data target (missing parentid) */
		struct vnode_attr va_fm1;
		VATTR_INIT(&va_fm1);
		VATTR_WANTED(&va_fm1, va_fileid);
		VATTR_WANTED(&va_fm1, va_fsid);
		assert(sim_vnode_getattr(&data_target, &va_fm1, NULL) == 0);
		sim_vattr_get_alt_data_firmlink(&data_target, &top_src, &va_fm1, NULL);
		assert(VATTR_IS_SUPPORTED(&va_fm1, va_parentid));
		assert(va_fm1.va_parentid == 0x0FFFFFFE00000010ULL);

		/* 2b. sys_base source -> data target (missing parentid) */
		struct vnode_attr va_fm2;
		VATTR_INIT(&va_fm2);
		VATTR_WANTED(&va_fm2, va_fileid);
		VATTR_WANTED(&va_fm2, va_fsid);
		assert(sim_vnode_getattr(&data_target, &va_fm2, NULL) == 0);
		sim_vattr_get_alt_data_firmlink(&data_target, &base_src, &va_fm2, NULL);
		assert(VATTR_IS_SUPPORTED(&va_fm2, va_parentid));
		assert(va_fm2.va_parentid == 0x0FFFFFFD00000010ULL);

		/* 2c. sys_top source -> data target that ALREADY had Data physical parentid=2 -> MUST override to 0x0FFFFFFE00000010! */
		struct vnode_attr va_fm3;
		VATTR_INIT(&va_fm3);
		VATTR_WANTED(&va_fm3, va_fileid);
		VATTR_WANTED(&va_fm3, va_fsid);
		VATTR_WANTED(&va_fm3, va_parentid);
		g_sim_fs_parentid = 2ULL;
		assert(sim_vnode_getattr(&data_target, &va_fm3, NULL) == 0);
		assert(va_fm3.va_parentid == NATIVE_VG_DATA_ROOT_INO);
		g_sim_fs_parentid = 0x10ULL;
		/* Even across concurrent forced suspend! */
		assert(native_vg_on_unmount_begin(&data_mp));
		sim_vattr_get_alt_data_firmlink(&data_target, &top_src, &va_fm3, NULL);
		assert(va_fm3.va_parentid == 0x0FFFFFFE00000010ULL);
		native_vg_on_unmount_abort(&data_mp);

		/* 2d. Non-VG query preserves original FSID match check */
		struct vnode_attr va_fm_novg;
		VATTR_INIT(&va_fm_novg);
		va_fm_novg.va_parentid = 99ULL;
		sim_vattr_get_alt_data_firmlink(&data_target, &top_src, &va_fm_novg, NULL);
		assert(!VATTR_IS_SUPPORTED(&va_fm_novg, va_parentid));
	}

	/* Earlier simulated unmounts leave MNTK_UNMOUNT / MNT_LUNMOUNT / MNT_LFORCE set; re-establish live mounts. */
	sys_top.mnt_kern_flag &= ~MNTK_UNMOUNT;
	sys_base.mnt_kern_flag &= ~MNTK_UNMOUNT;
	data_mp.mnt_kern_flag &= ~MNTK_UNMOUNT;
	sys_top.mnt_lflag &= ~(MNT_LUNMOUNT | MNT_LFORCE | MNT_LDEAD);
	sys_base.mnt_lflag &= ~(MNT_LUNMOUNT | MNT_LFORCE | MNT_LDEAD);
	data_mp.mnt_lflag &= ~(MNT_LUNMOUNT | MNT_LFORCE | MNT_LDEAD);

	/* FSEvents sibling hardlinks (REAL HUNKS): raw orig_linkid from the single first getattr,
	 * raw cursor across rounds, physical-mount lookup independent of live VG state. */
	{
		struct vnode hl_vp = { .v_mount = &sys_base, .ino = 0x10ULL };
		struct vnode_attr va_hl;
		uint64_t ioctl_in[2] = {0}, lookup_in[2] = {0};

		/* Exactly ONE vnode_getattr per FSE_ARG_VNODE (no extra RAW query). */
		g_getattr_calls = 0;
		VATTR_INIT(&va_hl);
		assert(sim_fsevents_first_getattr(&hl_vp, &va_hl) == 0);
		assert(g_getattr_calls == 1);
		assert(va_hl.va_fileid == 0x0FFFFFFD00000010ULL); /* user-visible event ino stays VG-encoded */
		assert(va_hl.va_fsid == (uint32_t)data_mp.mnt_vfsstat.f_fsid.val[0]); /* unified dev */
		assert(g_fse_vg_raw_linkid == 0x10ULL && g_fse_vg_raw_linkid_valid);
		uint64_t orig_lid = sim_fsevents_orig_linkid(&hl_vp, va_hl.va_fileid);
		assert(orig_lid == 0x10ULL);

		/* Round 1/2: ioctl cursor stays raw 0x10 -> 0x11; lookup receives raw ids on sys_base. */
		sim_fsevents_two_rounds(&hl_vp, orig_lid, ioctl_in, lookup_in);
		assert(ioctl_in[0] == 0x10ULL);
		assert(ioctl_in[1] == 0x11ULL);
		assert(lookup_in[0] == 0x11ULL);
		assert(lookup_in[1] == 0x12ULL);
		assert(g_fse_lookup_mount_seen == &sys_base);

		/* Filesystem did not return va_fileid: sibling iteration skipped (orig_linkid == 0), never encoded ino. */
		g_sim_fs_support_fileid = false;
		VATTR_INIT(&va_hl);
		assert(sim_fsevents_first_getattr(&hl_vp, &va_hl) == 0);
		assert(!g_fse_vg_raw_linkid_valid);
		assert(sim_fsevents_orig_linkid(&hl_vp, 0x0FFFFFFD00000010ULL) == 0ULL);
		g_sim_fs_support_fileid = true;
		/* Next independent walk re-runs the first getattr so orig_linkid is valid again. */
		{
			uint64_t fresh = sim_fsevents_begin_walk(&hl_vp, &va_hl);
			assert(fresh == 0x10ULL && g_fse_vg_raw_linkid_valid);
		}

		/* Round-5 Important 2: forced-unmount suspend -> abort restore between cursor and lookup. */
		assert(native_vg_on_unmount_begin(&data_mp));
		assert(native_vg_mount_role(&sys_base) == 0);
		uint64_t next_lid = 0x11ULL;
		native_vg_on_unmount_abort(&data_mp); /* abort restores active before the lookup */
		assert(native_vg_mount_role(&sys_base) == NATIVE_VG_ROLE_SYS_BASE);
		assert(sim_fsevents_fsg_step(&hl_vp, &next_lid) == 0);
		assert(g_fse_lookup_mount_seen == &sys_base && g_fse_lookup_ino_seen == 0x11ULL);
		assert(next_lid == 0x11ULL);

		/* Reverse direction: active at ioctl, suspended before lookup -> still physical sys_base raw 0x11. */
		next_lid = 0x11ULL;
		assert(native_vg_on_unmount_begin(&data_mp));
		assert(sim_fsevents_fsg_step(&hl_vp, &next_lid) == 0);
		assert(g_fse_lookup_mount_seen == &sys_base && g_fse_lookup_ino_seen == 0x11ULL);
		native_vg_on_unmount_abort(&data_mp);
		assert(native_vg_mount_role(&sys_base) == NATIVE_VG_ROLE_SYS_BASE);

		/* sys_top sibling: lookup stays on sys_top with the raw id. */
		struct vnode top_hl = { .v_mount = &sys_top, .ino = 0x21ULL };
		next_lid = 0x22ULL;
		{
			struct vnode_attr va_top;
			assert(sim_fsevents_begin_walk(&top_hl, &va_top) == 0x21ULL); /* walk start records vg_member_walk */
		}
		assert(sim_fsevents_fsg_step(&top_hl, &next_lid) == 0);
		assert(g_fse_lookup_mount_seen == &sys_top && g_fse_lookup_ino_seen == 0x22ULL);
	}

	/* Round-5 Important 1: VG inactive -> no extra getattr, raw ids everywhere, event unchanged. */
	{
		struct vnode hl_vp = { .v_mount = &sys_base, .ino = 0x10ULL };
		struct vnode_attr va_hl;
		assert(native_vg_on_unmount_begin(&data_mp));
		assert(native_vg_mount_role(&sys_base) == 0);
		g_getattr_calls = 0;
		VATTR_INIT(&va_hl);
		assert(sim_fsevents_first_getattr(&hl_vp, &va_hl) == 0);
		assert(g_getattr_calls == 1);
		assert(va_hl.va_fileid == 0x10ULL);
		/* Compare against a plain (pre-FSEvents-change) vnode_getattr() on the same vnode. */
		struct vnode_attr va_plain;
		VATTR_INIT(&va_plain);
		VATTR_WANTED(&va_plain, va_fsid);
		VATTR_WANTED(&va_plain, va_fileid);
		assert(sim_vnode_getattr(&hl_vp, &va_plain, NULL) == 0);
		assert(va_hl.va_fsid == va_plain.va_fsid && va_hl.va_fileid == va_plain.va_fileid);
		assert(sim_fsevents_orig_linkid(&hl_vp, va_hl.va_fileid) == 0x10ULL);
		uint64_t next_lid = 0x11ULL;
		assert(sim_fsevents_fsg_step(&hl_vp, &next_lid) == 0);
		assert(g_fse_lookup_mount_seen == &sys_base && g_fse_lookup_ino_seen == 0x11ULL);
		native_vg_on_unmount_abort(&data_mp);
		assert(native_vg_mount_role(&sys_base) == NATIVE_VG_ROLE_SYS_BASE);
	}


	/* Round-6: physical raw lookup stays on the given mount (no MNT_UNION fallback), keeps MACF,
	 * vnode_put, build_path flags, retry budget and mount eligibility checks. */
	{
		char pb[16];
		int plen = 0;
		sys_top.mnt_vnodecovered = &sys_base;
		sys_top.mnt_kern_flag |= MNTK_PATH_FROM_ID;
		sys_base.mnt_kern_flag |= MNTK_PATH_FROM_ID;
		data_mp.mnt_kern_flag |= MNTK_PATH_FROM_ID;

		/* sys_top sibling missing, sys_base has same-numbered unrelated file -> ENOENT, exactly one VGET on sys_top */
		g_enoent_mount = &sys_top; g_enoent_ino = 0x11ULL;
		sim_raw_log_reset();
		assert(native_vg_fsgetpath_raw(NULL, &sys_top, 0x11ULL, MAXPATHLEN, pb, FSOPT_NOFIRMLINKPATH, &plen) == ENOENT);
		assert(g_raw_vget_calls == 1);
		assert(g_raw_vget_log_mount[0] == &sys_top && g_raw_vget_log_ino[0] == 0x11ULL);
		assert(g_bp_calls == 0);
		struct vnode top_hl2 = { .v_mount = &sys_top, .ino = 0x10ULL };
		uint64_t lid = 0x11ULL;
		sim_fsevents_orig_linkid(&top_hl2, 0x10ULL);
		assert(g_vg_member_walk);
		assert(sim_fsevents_fsg_step(&top_hl2, &lid) == ENOENT);
		assert(g_raw_vget_calls == 1 && g_raw_vget_log_mount[0] == &sys_top);
		g_enoent_mount = NULL; g_enoent_ino = 0;

		/* Normal lookup: MACF checked once, vnode put once, busy/unbusy balanced, flags 0x14 */
		sim_raw_log_reset();
		assert(native_vg_fsgetpath_raw(NULL, &sys_base, 0x11ULL, MAXPATHLEN, pb, FSOPT_NOFIRMLINKPATH, &plen) == 0);
		assert(g_mac_calls == 1 && g_vnode_puts == 1 && g_bp_calls == 1);
		assert(g_busy_calls == 1 && g_unbusy_calls == 1);
		assert(g_bp_last_flags == (BUILDPATH_CHECK_MOVED | BUILDPATH_NO_FIRMLINK)); /* privileged (suser) ctx -> 0x14 */

		/* MACF denial: EPERM, no build_path, vnode still put */
		g_mac_err = EPERM;
		sim_raw_log_reset();
		assert(native_vg_fsgetpath_raw(NULL, &sys_base, 0x11ULL, MAXPATHLEN, pb, FSOPT_NOFIRMLINKPATH, &plen) == EPERM);
		assert(g_mac_calls == 1 && g_bp_calls == 0 && g_vnode_puts == 1);
		g_mac_err = 0;

		/* EAGAIN once then success: 2 lookups */
		g_bp_eagain_left = 1;
		sim_raw_log_reset();
		assert(native_vg_fsgetpath_raw(NULL, &sys_base, 0x11ULL, MAXPATHLEN, pb, FSOPT_NOFIRMLINKPATH, &plen) == 0);
		assert(g_bp_calls == 2 && g_vnode_puts == 2);

		/* Persistent EAGAIN: retry budget 16 -> ENOENT */
		g_bp_eagain_left = 100;
		sim_raw_log_reset();
		assert(native_vg_fsgetpath_raw(NULL, &sys_base, 0x11ULL, MAXPATHLEN, pb, FSOPT_NOFIRMLINKPATH, &plen) == ENOENT);
		assert(g_bp_calls == 16 && g_vnode_puts == 16);
		g_bp_eagain_left = 0;

		/* Eligibility: no MNTK_PATH_FROM_ID or unmounting -> ENOENT without VGET */
		sys_base.mnt_kern_flag &= ~MNTK_PATH_FROM_ID;
		sim_raw_log_reset();
		assert(native_vg_fsgetpath_raw(NULL, &sys_base, 0x11ULL, MAXPATHLEN, pb, FSOPT_NOFIRMLINKPATH, &plen) == ENOENT);
		assert(g_raw_vget_calls == 0);
		sys_base.mnt_kern_flag |= MNTK_PATH_FROM_ID | MNTK_UNMOUNT;
		assert(native_vg_fsgetpath_raw(NULL, &sys_base, 0x11ULL, MAXPATHLEN, pb, FSOPT_NOFIRMLINKPATH, &plen) == ENOENT);
		assert(g_raw_vget_calls == 0);
		sys_base.mnt_kern_flag &= ~MNTK_UNMOUNT;

		/* Physical id 2 always uses VFS_ROOT on the same mount, active or suspended */
		sim_raw_log_reset();
		assert(native_vg_fsgetpath_raw(NULL, &sys_base, 2ULL, MAXPATHLEN, pb, FSOPT_NOFIRMLINKPATH, &plen) == 0);
		assert(g_raw_vget_calls == 1 && g_raw_vget_log_mount[0] == &sys_base);
		assert(native_vg_on_unmount_begin(&data_mp));
		sim_raw_log_reset();
		assert(native_vg_fsgetpath_raw(NULL, &sys_base, 2ULL, MAXPATHLEN, pb, FSOPT_NOFIRMLINKPATH, &plen) == 0);
		assert(g_raw_vget_calls == 1 && g_raw_vget_log_mount[0] == &sys_base);
		/* Suspended member still uses the physical raw helper */
		assert(native_vg_mount_is_vg_member(&sys_base));
		lid = 0x11ULL;
		struct vnode sb_hl2 = { .v_mount = &sys_base, .ino = 0x10ULL };
		sim_fsevents_orig_linkid(&sb_hl2, 0x10ULL);
		assert(g_vg_member_walk); /* suspended member is still a member */
		assert(sim_fsevents_fsg_step(&sb_hl2, &lid) == 0);
		assert(g_fsgetpath_internal_calls == 0 && g_raw_vget_calls == 1 && g_fse_lookup_mount_seen == &sys_base);
		native_vg_on_unmount_abort(&data_mp);

		/* Non-member mount uses the original fsgetpath_internal() path */
		struct mount other = { .mnt_vfsstat = { .f_fsid = { .val = { 0x01000077, 26 } } }, .id = 77,
			.mnt_kern_flag = MNTK_PATH_FROM_ID };
		struct vnode other_hl = { .v_mount = &other, .ino = 0x10ULL };
		assert(!native_vg_mount_is_vg_member(&other));
		lid = 0x11ULL;
		struct vnode_attr va_other;
		sim_fsevents_begin_walk(&other_hl, &va_other);
		assert(!g_vg_member_walk);
		assert(sim_fsevents_fsg_step(&other_hl, &lid) == 0);
		assert(g_fsgetpath_internal_calls == 1 && g_raw_vget_calls == 0);

		/* Unsupported va_fileid: stale contents are not read; event inode becomes defined 0 */
		struct vnode hl_vp3 = { .v_mount = &sys_base, .ino = 0x10ULL };
		struct vnode_attr va_unsup;
		g_sim_fs_support_fileid = false;
		memset(&va_unsup, 0xAB, sizeof(va_unsup));
		VATTR_INIT(&va_unsup);
		va_unsup.va_fileid = VATTR_STALE_FILEID;
		assert(sim_fsevents_first_getattr(&hl_vp3, &va_unsup) == 0);
		assert(!g_fse_vg_raw_linkid_valid && g_fse_vg_raw_linkid == 0);
		assert(va_unsup.va_fileid == 0);
		g_sim_fs_support_fileid = true;
	}

	/* Round-4 Finding 5 (REAL HUNK). vattr_get_alt_data checks VATTR_IS_SUPPORTED(&lva, va_fileid), NOT vap! */
	{
		struct vnode sb_dvp = { .v_mount = &sys_base, .ino = 0x10ULL };
		/* 5a. Child vap does NOT support va_fileid, parent dvp DOES -> succeeds! */
		struct vnode_attr va_only_par;
		VATTR_INIT(&va_only_par);
		va_only_par.va_vaflags = VA_NATIVE_VG_ENCODED;
		g_sim_fs_support_fileid = true;
		sim_vattr_get_alt_data_parent(&sb_dvp, &va_only_par, NULL);
		assert(VATTR_IS_SUPPORTED(&va_only_par, va_parentid));
		assert(va_only_par.va_parentid == 0x0FFFFFFD00000010ULL);

		/* 5b. Child vap DOES support va_fileid, parent dvp does NOT -> must NOT fabricate parentid=0! */
		struct vnode_attr va_no_par_sup;
		VATTR_INIT(&va_no_par_sup);
		va_no_par_sup.va_vaflags = VA_NATIVE_VG_ENCODED;
		VATTR_SET_SUPPORTED(&va_no_par_sup, va_fileid);
		g_sim_fs_support_fileid = false;
		sim_vattr_get_alt_data_parent(&sb_dvp, &va_no_par_sup, NULL);
		assert(!VATTR_IS_SUPPORTED(&va_no_par_sup, va_parentid));
		g_sim_fs_support_fileid = true;
	}

	/* F5 + Finding 6. Additional control-flow & error-injection cases */
	{
		/* Non-member mount: on_unmount_begin returns false */
		struct mount unrelated = { .mnt_vfsstat = { .f_fsid = { .val = { 0x01000099, 26 } } }, .id = 99 };
		assert(!native_vg_on_unmount_begin(&unrelated));

		/* Two concurrent forced unmounts: 1 -> 2 -> 4 -> 2 -> 1 */
		assert(native_vg_on_unmount_begin(&data_mp));
		assert(native_vg_on_unmount_begin(&sys_base));
		assert(native_vg_mount_role(&data_mp) == 0);
		native_vg_on_unmount_abort(&data_mp);
		assert(native_vg_mount_role(&data_mp) == 0);
		native_vg_on_unmount_abort(&sys_base);
		assert(native_vg_mount_role(&data_mp) == NATIVE_VG_ROLE_DATA);

		/* Non-forced unmount with vflush() == EBUSY -> VG remains active */
		g_vflush_err = EBUSY;
		g_vfs_unmount_err = 0;
		g_vflush_last_flags = -1;
		assert(sim_dounmount(&data_mp, 0, 1, NULL) == EBUSY);
		assert(g_vflush_last_flags == (0x0008 | 0x0001 | 0x0010)); /* SKIPSWAP|SKIPSYSTEM|SKIPROOT */
		assert(native_vg_mount_role(&data_mp) == NATIVE_VG_ROLE_DATA);

		/* Forced unmount with vflush() == EBUSY MUST still execute VFS_UNMOUNT; if VFS_UNMOUNT fails -> restores active! */
		g_vflush_err = EBUSY;
		g_vfs_unmount_err = EBUSY;
		g_vfs_unmount_active_seen = -1;
		g_vflush_last_flags = -1;
		assert(sim_dounmount(&data_mp, MNT_FORCE, 1, NULL) == EBUSY);
		assert(g_vflush_last_flags == (0x0008 | 0x0001 | 0x0010 | 0x0002)); /* + FORCECLOSE = 0x1B */
		assert(g_vfs_unmount_active_seen == 0);
		assert(native_vg_mount_role(&data_mp) == NATIVE_VG_ROLE_DATA);
		g_vflush_err = 0;
		g_vfs_unmount_err = 0;

		/* copyout() failure in getdirentries_common restores fg_offset = loff (0x55) */
		sb_dir.dirent_eof_returned = false;
		g_copyout_err = EFAULT;
		assert(sim_getdirentries_common(&sb_dir, CAST_USER_ADDR_T(uout), sizeof(uout), &nbytes, &eof, VNODE_READDIR_EXTENDED) == EFAULT);
		assert(g_last_fg_offset == 0x55);
		g_copyout_err = 0;

		/* Non-forced unmount succeeding -> permanently disabled, subsequent begin returns false,
		 * and address reuse with a fresh vnode_attr (no VA_NATIVE_VG_DATA_FSID) does NOT false-trigger (Finding 4)! */
		assert(sim_dounmount(&data_mp, 0, 1, NULL) == 0);
		assert(native_vg_mount_role(&data_mp) == 0);
		assert(!native_vg_on_unmount_begin(&sys_base));
		struct vnode_attr va_reuse = {
			.va_active = VNODE_ATTR_va_fileid | VNODE_ATTR_va_fsid,
			.va_supported = VNODE_ATTR_va_fileid | VNODE_ATTR_va_fsid,
			.va_vaflags = 0,
			.va_fileid = 0x42ULL,
			.va_fsid = 0x01000012U,
		};
		fsid_t s_reuse = {{0}};
		assert(!native_vg_encode_vattr_snapshot(&sys_base, &va_reuse, false, &s_reuse));
		assert(!native_vg_vattr_has_data_fsid(&sys_base, &va_reuse));
	}

	/* Round-6: permanently deactivated VG (active == 0) -> original fsgetpath_internal() path */
	{
		native_vg_on_unmount(&data_mp);
		assert(!native_vg_mount_is_vg_member(&sys_base));
		struct vnode sb_hl3 = { .v_mount = &sys_base, .ino = 0x10ULL };
		uint64_t lid = 0x11ULL;
		struct vnode_attr va_sb3;
		sim_fsevents_begin_walk(&sb_hl3, &va_sb3); /* new walk after permanent deactivation */
		assert(!g_vg_member_walk);
		assert(sim_fsevents_fsg_step(&sb_hl3, &lid) == 0);
		assert(g_fsgetpath_internal_calls == 1 && g_raw_vget_calls == 0);
	}

	/* Round-7 important: walk decision captured once; Data permanently unmounted mid-walk must not
	 * switch a sys_top sibling walk to fsgetpath_internal() + MNT_UNION. */
	{
		char pb[16];
		int plen = 0;
		assert(native_vg_vfs_activate(&sys_top, &sys_base, &data_mp));
		assert(native_vg_mount_is_vg_member(&sys_top));
		sys_top.mnt_vnodecovered = &sys_base;
		struct vnode top_hl7 = { .v_mount = &sys_top, .ino = 0x21ULL };
		g_fse_vg_raw_linkid = 0x21ULL; g_fse_vg_raw_linkid_valid = true;
		uint64_t orig7 = sim_fsevents_orig_linkid(&top_hl7, 0x21ULL);
		assert(orig7 == 0x21ULL);
		assert(g_vg_member_walk);
		/* First sibling resolves through the raw helper on sys_top. */
		uint64_t lid = 0x23ULL;
		assert(sim_fsevents_fsg_step(&top_hl7, &lid) == 0);
		assert(g_fsgetpath_internal_calls == 0 && g_raw_vget_calls == 1 && g_fse_lookup_mount_seen == &sys_top);

		/* Data is permanently unmounted between APFSIOC_NEXT_LINK and the next sibling lookup.
		 * orig_linkid stays non-zero across restart, so the saved decision is reused. */
		native_vg_on_unmount(&data_mp);
		assert(!native_vg_mount_is_vg_member(&sys_top));
		assert(g_vg_member_walk);
		g_enoent_mount = &sys_top; g_enoent_ino = 0x11ULL; /* sys_base has an unrelated ino 0x11 */
		lid = 0x11ULL;
		assert(sim_fsevents_fsg_step(&top_hl7, &lid) == ENOENT);
		assert(g_fsgetpath_internal_calls == 0);
		assert(g_raw_vget_calls == 1 && g_raw_vget_log_mount[0] == &sys_top && g_raw_vget_log_ino[0] == 0x11ULL);
		/* Control: the original path WOULD have succeeded on sys_base through the union fallback. */
		assert(sim_fsgetpath_internal(NULL, sys_top.mnt_vfsstat.f_fsid.val[0], 0x11ULL, MAXPATHLEN, pb, FSOPT_NOFIRMLINKPATH, &plen) == 0);
		assert(g_fsg_result_mount == &sys_base);
		g_enoent_mount = NULL; g_enoent_ino = 0;

		/* A NEW walk started after the permanent deactivation uses the original path. */
		struct vnode_attr va_top7b;
		sim_fsevents_begin_walk(&top_hl7, &va_top7b);
		assert(!g_vg_member_walk);
		lid = 0x23ULL;
		assert(sim_fsevents_fsg_step(&top_hl7, &lid) == 0);
		assert(g_fsgetpath_internal_calls == 1 && g_raw_vget_calls == 0);

		assert(native_vg_vfs_activate(&sys_top, &sys_base, &data_mp));
		assert(native_vg_mount_is_vg_member(&sys_top));
	}

	/* Round-8 important: Data permanently unmounted AFTER the first getattr encoded the event but
	 * BEFORE orig_linkid == 0 decides vg_member_walk. The encoded event must keep VG raw semantics. */
	{
		char pb[16];
		int plen = 0;
		assert(native_vg_vfs_activate(&sys_top, &sys_base, &data_mp));
		sys_top.mnt_vnodecovered = &sys_base;
		struct vnode top_hl8 = { .v_mount = &sys_top, .ino = 0x21ULL };
		struct vnode_attr va8;
		VATTR_INIT(&va8);
		assert(sim_fsevents_first_getattr(&top_hl8, &va8) == 0);
		assert((va8.va_vaflags & VA_NATIVE_VG_ENCODED) != 0);
		assert(va8.va_fileid == 0x0FFFFFFE00000021ULL);
		assert(g_fse_vg_raw_linkid == 0x21ULL && g_fse_vg_raw_linkid_valid);

		/* Permanent Data unmount in the window between encoding and the member-walk decision. */
		native_vg_on_unmount(&data_mp);
		assert(!native_vg_mount_is_vg_member(&sys_top));
		uint64_t orig8 = sim_fsevents_orig_linkid(&top_hl8, va8.va_fileid);
		assert(orig8 == 0x21ULL);
		assert(g_vg_member_walk); /* kept because the event itself was VG-encoded */

		g_enoent_mount = &sys_top; g_enoent_ino = 0x11ULL; /* sys_base has an unrelated ino 0x11 */
		uint64_t lid = 0x11ULL;
		assert(sim_fsevents_fsg_step(&top_hl8, &lid) == ENOENT);
		assert(g_fsgetpath_internal_calls == 0);
		assert(g_raw_vget_calls == 1 && g_raw_vget_log_mount[0] == &sys_top && g_raw_vget_log_ino[0] == 0x11ULL);
		assert(sim_fsgetpath_internal(NULL, sys_top.mnt_vfsstat.f_fsid.val[0], 0x11ULL, MAXPATHLEN, pb, FSOPT_NOFIRMLINKPATH, &plen) == 0);
		assert(g_fsg_result_mount == &sys_base); /* the misreport the fix prevents */
		g_enoent_mount = NULL; g_enoent_ino = 0;

		/* Same window on sys_base: encoded event keeps raw lookup on sys_base. */
		assert(native_vg_vfs_activate(&sys_top, &sys_base, &data_mp));
		struct vnode sb_hl8 = { .v_mount = &sys_base, .ino = 0x10ULL };
		VATTR_INIT(&va8);
		assert(sim_fsevents_first_getattr(&sb_hl8, &va8) == 0);
		assert((va8.va_vaflags & VA_NATIVE_VG_ENCODED) != 0);
		native_vg_on_unmount(&data_mp);
		assert(sim_fsevents_orig_linkid(&sb_hl8, va8.va_fileid) == 0x10ULL);
		assert(g_vg_member_walk);
		lid = 0x11ULL;
		assert(sim_fsevents_fsg_step(&sb_hl8, &lid) == 0);
		assert(g_fsgetpath_internal_calls == 0 && g_fse_lookup_mount_seen == &sys_base);

		/* A walk whose event was NOT encoded and whose VG is inactive stays on the original path. */
		struct vnode_attr va8b;
		sim_fsevents_begin_walk(&top_hl8, &va8b);
		assert((va8b.va_vaflags & VA_NATIVE_VG_ENCODED) == 0);
		assert(!g_vg_member_walk);

		assert(native_vg_vfs_activate(&sys_top, &sys_base, &data_mp));
	}

	/* Round-7 minor: privileged/unprivileged build_path flags, busy failure, ROOT vs VGET,
	 * ordinary lookup arguments, refcount balance, stale LUNMOUNT/LFORCE flags. */
	{
		char pb[16];
		int plen = 0;

		/* Privileged caller (suser succeeds): 0x14 */
		g_suser_ret = 0;
		sim_raw_log_reset();
		assert(native_vg_fsgetpath_raw(NULL, &sys_base, 0x11ULL, MAXPATHLEN, pb, FSOPT_NOFIRMLINKPATH, &plen) == 0);
		assert(g_bp_last_flags == (BUILDPATH_CHECK_MOVED | BUILDPATH_NO_FIRMLINK));
		assert(g_bp_last_flags == 0x14);
		/* Unprivileged caller (suser fails with EPERM): CHECKACCESS added -> 0x16 */
		g_suser_ret = EPERM;
		sim_raw_log_reset();
		assert(native_vg_fsgetpath_raw(NULL, &sys_base, 0x11ULL, MAXPATHLEN, pb, FSOPT_NOFIRMLINKPATH, &plen) == 0);
		assert(g_bp_last_flags == (BUILDPATH_CHECKACCESS | BUILDPATH_CHECK_MOVED | BUILDPATH_NO_FIRMLINK));
		assert(g_bp_last_flags == 0x16);
		g_suser_ret = 0;

		/* vfs_busy() failure -> ENOENT (same as mount_lookupby_volfsid), no lookup, no unbusy, no put */
		g_busy_fail = 1;
		sim_raw_log_reset(); g_root_calls = 0;
		assert(native_vg_fsgetpath_raw(NULL, &sys_base, 0x11ULL, MAXPATHLEN, pb, FSOPT_NOFIRMLINKPATH, &plen) == ENOENT);
		assert(g_busy_calls == 1 && g_unbusy_calls == 0 && g_raw_vget_calls == 0 && g_root_calls == 0);
		assert(g_vnode_puts == 0 && g_bp_calls == 0);
		g_busy_fail = 0;

		/* ROOT vs VGET: physical id 2 -> VFS_ROOT only; other ids -> VFS_VGET only */
		sim_raw_log_reset(); g_root_calls = 0;
		assert(native_vg_fsgetpath_raw(NULL, &sys_base, 2ULL, MAXPATHLEN, pb, FSOPT_NOFIRMLINKPATH, &plen) == 0);
		assert(g_root_calls == 1 && g_raw_vget_calls == 1);
		sim_raw_log_reset(); g_root_calls = 0;
		assert(native_vg_fsgetpath_raw(NULL, &sys_base, 0x11ULL, MAXPATHLEN, pb, FSOPT_NOFIRMLINKPATH, &plen) == 0);
		assert(g_root_calls == 0 && g_raw_vget_calls == 1);
		sim_raw_log_reset(); g_root_calls = 0;
		assert(native_vg_fsgetpath_raw(NULL, &sys_top, 2ULL, MAXPATHLEN, pb, FSOPT_NOFIRMLINKPATH, &plen) == 0);
		assert(g_root_calls == 1 && g_raw_vget_log_mount[0] == &sys_top);

		/* Ordinary lookup arguments: non-member walk passes the mount fsid, the raw sibling id,
		 * MAXPATHLEN and FSOPT_NOFIRMLINKPATH to fsgetpath_internal(). */
		struct mount other7 = { .mnt_vfsstat = { .f_fsid = { .val = { 0x01000078, 26 } } }, .id = 78,
			.mnt_kern_flag = MNTK_PATH_FROM_ID };
		TAILQ_INSERT_TAIL(&mountlist, &other7, mnt_list);
		struct vnode other_hl7 = { .v_mount = &other7, .ino = 0x10ULL };
		struct vnode_attr va_other7;
		sim_fsevents_begin_walk(&other_hl7, &va_other7);
		assert(!g_vg_member_walk);
		uint64_t lid = 0x12ULL;
		assert(sim_fsevents_fsg_step(&other_hl7, &lid) == 0);
		assert(g_fsgetpath_internal_calls == 1);
		assert(g_fsg_last_fsid0 == 0x01000078 && g_fsg_last_objid == 0x12ULL);
		assert(g_fsg_last_opts == FSOPT_NOFIRMLINKPATH && g_fsg_last_buflen == MAXPATHLEN);
		assert(g_fsg_result_mount == &other7);
		TAILQ_REMOVE(&mountlist, &other7, mnt_list);

		/* Refcount balance on the union ENOENT path: no vnode obtained, busy/unbusy once */
		g_enoent_mount = &sys_top; g_enoent_ino = 0x11ULL;
		sim_raw_log_reset();
		assert(native_vg_fsgetpath_raw(NULL, &sys_top, 0x11ULL, MAXPATHLEN, pb, FSOPT_NOFIRMLINKPATH, &plen) == ENOENT);
		assert(g_raw_vget_calls == 1 && g_vnode_puts == 0 && g_bp_calls == 0 && g_mac_calls == 0);
		assert(g_busy_calls == 1 && g_unbusy_calls == 1);
		g_enoent_mount = NULL; g_enoent_ino = 0;
		/* Successful lookup: exactly one put */
		sim_raw_log_reset();
		assert(native_vg_fsgetpath_raw(NULL, &sys_top, 0x12ULL, MAXPATHLEN, pb, FSOPT_NOFIRMLINKPATH, &plen) == 0);
		assert(g_vnode_puts == 1 && g_busy_calls == 1 && g_unbusy_calls == 1);

		/* Round-8: mounts were re-established above, so no stale unmount flags remain. */
		assert((sys_base.mnt_lflag & (MNT_LUNMOUNT | MNT_LFORCE | MNT_LDEAD)) == 0);
		assert((sys_top.mnt_lflag & (MNT_LUNMOUNT | MNT_LFORCE | MNT_LDEAD)) == 0);
		/* Unmounting mount: vfs_busy(LK_NOWAIT) -> ENOENT, no VGET, no unbusy, no put */
		sys_base.mnt_lflag |= MNT_LUNMOUNT | MNT_LFORCE;
		sim_raw_log_reset();
		assert(native_vg_fsgetpath_raw(NULL, &sys_base, 0x11ULL, MAXPATHLEN, pb, FSOPT_NOFIRMLINKPATH, &plen) == ENOENT);
		assert(g_busy_calls == 1 && g_raw_vget_calls == 0 && g_unbusy_calls == 0 && g_vnode_puts == 0);
		sys_base.mnt_lflag &= ~MNT_LFORCE;
		sim_raw_log_reset();
		assert(native_vg_fsgetpath_raw(NULL, &sys_base, 0x11ULL, MAXPATHLEN, pb, FSOPT_NOFIRMLINKPATH, &plen) == ENOENT);
		assert(g_raw_vget_calls == 0 && g_unbusy_calls == 0);
		sys_base.mnt_lflag &= ~MNT_LUNMOUNT;
		/* Dead mount */
		sys_base.mnt_lflag |= MNT_LDEAD;
		sim_raw_log_reset();
		assert(native_vg_fsgetpath_raw(NULL, &sys_base, 0x11ULL, MAXPATHLEN, pb, FSOPT_NOFIRMLINKPATH, &plen) == ENOENT);
		assert(g_raw_vget_calls == 0 && g_unbusy_calls == 0);
		sys_base.mnt_lflag &= ~MNT_LDEAD;
		sim_raw_log_reset();
		assert(native_vg_fsgetpath_raw(NULL, &sys_base, 0x11ULL, MAXPATHLEN, pb, FSOPT_NOFIRMLINKPATH, &plen) == 0);
		assert(g_raw_vget_calls == 1 && g_unbusy_calls == 1);
	}

	/* Round-7 minor: APFS original-hardlink cache restore + buffer release on the normal exit and
	 * on restart early exits (drop_link_bufs: bad type, no watchers, ENOSPC); no-watchers returns 0. */
	{
		struct sim_addfse_state st;
		/* Normal exit after sibling resolution: cache restored, both buffers released, event ref released */
		sim_addfse_init(&st, &sys_base);
		assert(sim_addfse_normal_exit(&st) == 0);
		assert(g_cache_reset_calls == 1 && g_cache_reset_mount == &sys_base && g_cache_reset_parent == 0x7ULL);
		assert(g_cache_lookup_calls == 1);
		assert(g_name_frees == 1 && g_path_releases == 1 && g_event_ref_releases == 1);
		assert(st.link_name == NULL && st.path_override == NULL);

		/* Restart, then no watchers: returns 0, cache restored, buffers freed, no second ref release */
		sim_addfse_init(&st, &sys_base);
		st.watchers = 0;
		assert(sim_addfse_restart_entry(&st) == 0);
		assert(g_cache_reset_calls == 1 && g_name_frees == 1 && g_path_releases == 1);
		assert(g_event_ref_releases == 0);
		assert(st.link_name == NULL && st.path_override == NULL);

		/* Restart, then bogus type: EINVAL preserved, cleanup performed */
		sim_addfse_init(&st, &sys_base);
		st.type = -1;
		assert(sim_addfse_restart_entry(&st) == EINVAL);
		assert(g_cache_reset_calls == 1 && g_name_frees == 1 && g_path_releases == 1);

		/* Restart, then ENOSPC allocating the event path buffer */
		sim_addfse_init(&st, &sys_base);
		st.enospc = true;
		assert(sim_addfse_restart_entry(&st) == ENOSPC);
		assert(g_cache_reset_calls == 1 && g_name_frees == 1 && g_path_releases == 1);
		assert(g_event_ref_releases == 0); /* no new event was allocated */

		/* Prior failed sibling iteration left ENOENT; no watchers must still return 0 */
		sim_addfse_init(&st, &sys_base);
		st.error = ENOENT;
		st.watchers = 0;
		assert(sim_addfse_restart_entry(&st) == 0);

		/* Failed cache-restore VGET still frees both buffers */
		sim_addfse_init(&st, &sys_base);
		g_cache_vget_fail = 1;
		assert(sim_addfse_normal_exit(&st) == 0);
		assert(g_cache_reset_calls == 1 && g_cache_lookup_calls == 0 && g_name_frees == 1 && g_path_releases == 1);
		g_cache_vget_fail = 0;

		/* No sibling resolution (do_cache_reset false): buffers freed, no cache lookup */
		sim_addfse_init(&st, &sys_base);
		st.do_cache_reset = false;
		assert(sim_addfse_normal_exit(&st) == 0);
		assert(g_cache_reset_calls == 0 && g_name_frees == 1 && g_path_releases == 1);
	}

	/* Round-7 minor: never-enabled VG (owner-vg-vfs=0) -> walks are never member walks */
	{
		native_owner_vg_vfs = 0;
		/* Never enabled: no VG context was ever published. */
		struct native_vg_ctx *saved_vg = atomic_load_explicit(&native_vg_ctx_ptr, memory_order_acquire);
		atomic_store_explicit(&native_vg_ctx_ptr, NULL, memory_order_release);
		assert(!native_vg_mount_is_vg_member(&sys_base));
		assert(!native_vg_mount_is_vg_member(&sys_top));
		struct vnode sb_off = { .v_mount = &sys_base, .ino = 0x10ULL };
		struct vnode_attr va_off;
		sim_fsevents_begin_walk(&sb_off, &va_off);
		assert(!g_vg_member_walk);
		uint64_t lid = 0x11ULL;
		assert(sim_fsevents_fsg_step(&sb_off, &lid) == 0);
		assert(g_fsgetpath_internal_calls == 1 && g_raw_vget_calls == 0);
		atomic_store_explicit(&native_vg_ctx_ptr, saved_vg, memory_order_release);
		native_owner_vg_vfs = 1;
	}


	free(atomic_load_explicit(&native_vg_ctx_ptr, memory_order_relaxed));
	puts("PASS: owner-vg-vfs call-site & MT CAS tests");
	return 0;
}
"""
        harness = harness.replace('__VG_VNODE_H_FLAGS__', vg_flags_c)
        _r7_helpers = (
r"""
/* Verbatim bsd/vfs/vfs_fsevents.c finish_link_cleanup() */
static int g_cache_reset_calls = 0, g_cache_lookup_calls = 0, g_name_frees = 0, g_path_releases = 0;
static int g_event_ref_releases = 0, g_cache_vget_fail = 0;
static mount_t g_cache_reset_mount = NULL;
static uint64_t g_cache_reset_parent = 0;
static int sim_cl_VFS_VGET(mount_t mp, ino64_t ino, vnode_t *vpp, vfs_context_t ctx) {
	(void)ctx;
	g_cache_reset_calls++;
	g_cache_reset_mount = mp;
	g_cache_reset_parent = (uint64_t)ino;
	if (g_cache_vget_fail) return ENOENT;
	*vpp = (vnode_t)mp;
	return 0;
}
static int sim_cl_lookupat(const char *name, int flags, vnode_t *vpp, vfs_context_t ctx, vnode_t dvp) {
	(void)name; (void)flags; (void)ctx; (void)dvp;
	g_cache_lookup_calls++;
	*vpp = (vnode_t)dvp;
	return 0;
}
static void sim_cl_vnode_put(vnode_t vp) { (void)vp; }
static void sim_cl_zfree(int zone, void *p) { (void)zone; assert(p != NULL); g_name_frees++; }
static void sim_cl_release_pathbuff(char *p) { assert(p != NULL); g_path_releases++; }
#define VFS_VGET sim_cl_VFS_VGET
#define vnode_lookupat sim_cl_lookupat
#define vnode_put(vp) sim_cl_vnode_put(vp)
#define zfree(z, p) sim_cl_zfree(z, p)
#define release_pathbuff(p) sim_cl_release_pathbuff(p)
#define ZV_NAMEI 0
#define vfs_context_kernel() ((vfs_context_t)NULL)
""" + hunk_fsevents_cleanup[hunk_fsevents_cleanup.index('static void'):hunk_fsevents_cleanup.index('int\nadd_fsevent')] + r"""
#undef VFS_VGET
#undef vnode_lookupat
#undef vnode_put
#undef zfree
#undef release_pathbuff
#undef vfs_context_kernel

struct sim_addfse_state {
	int type;
	int watchers;
	int error;
	bool enospc;
	vnode_t link_vp;
	char *link_name;
	char *path_override;
	bool do_cache_reset;
	uint64_t link_parentid;
};
static char sim_name_buf[8], sim_path_buf[8];
static void sim_addfse_init(struct sim_addfse_state *st, mount_t mp) {
	static struct vnode lv;
	lv.v_mount = mp;
	*st = (struct sim_addfse_state){ .type = 1, .watchers = 1, .error = 0, .enospc = false,
		.link_vp = &lv, .link_name = sim_name_buf, .path_override = sim_path_buf,
		.do_cache_reset = true, .link_parentid = 0x7ULL };
	g_cache_reset_calls = 0; g_cache_lookup_calls = 0; g_name_frees = 0; g_path_releases = 0;
	g_event_ref_releases = 0; g_cache_reset_mount = NULL; g_cache_reset_parent = 0;
}
static void sim_release_event_ref(void *kfse) { (void)kfse; g_event_ref_releases++; }
#define release_event_ref(k) sim_release_event_ref(k)
#define FSE_MAX_EVENTS 64
static int g_sim_watchers[FSE_MAX_EVENTS];
#define fs_event_type_watchers g_sim_watchers

/*
 * Drives the real add_fsevent() exits. The tail (normal exit + drop_link_bufs) and the
 * restart entry checks are VERBATIM hunks from the patch, so a missing cleanup call or an
 * extra/missing release_event_ref() in production changes the observed counts.
 */
static int sim_addfse_exits(struct sim_addfse_state *st, int mode) {
	int error = st->error;
	int type = st->type;
	vnode_t link_vp = st->link_vp;
	char *link_name = st->link_name;
	char *path_override = st->path_override;
	bool do_cache_reset = st->do_cache_reset;
	uint64_t link_parentid = st->link_parentid;
	vfs_context_t ctx = NULL;
	void *kfse = st;
	if (mode != 0) {
		/* restart: entry of add_fsevent() (event ref already released before restart) */
""" + hunk_fsevents_nowatch[:hunk_fsevents_nowatch.index("\tnow = mach_absolute_time();")].replace("va_end(ap);", "/* va_end(ap) */") + r"""
		if (mode == 3) {
			/* event allocation failure path */
""" + "\t\t\t" + hunk_fsevents_enospc[hunk_fsevents_enospc.index("\t\terror = ENOSPC;"):hunk_fsevents_enospc.index("\t\tgoto drop_link_bufs;") + len("\t\tgoto drop_link_bufs;")] + r"""
		}
		goto normal_exit; /* processing completed: leave through the normal exit */
	}
normal_exit:
	;
""" + hunk_fsevents_exits[hunk_fsevents_exits.index("\tfinish_link_cleanup(link_vp, ctx"):hunk_fsevents_exits.rindex("}")].replace("return error;", "goto sim_addfse_exits_done;") + r"""sim_addfse_exits_done:
	st->link_name = link_name;
	st->path_override = path_override;
	return error;
}

static int sim_addfse_normal_exit(struct sim_addfse_state *st) { return sim_addfse_exits(st, 0); }
static int sim_addfse_restart_entry(struct sim_addfse_state *st) {
	if (st->type < 0) return sim_addfse_exits(st, 1);
	if (st->watchers == 0) { memset(g_sim_watchers, 0, sizeof(g_sim_watchers)); return sim_addfse_exits(st, 1); }
	for (int i = 0; i < FSE_MAX_EVENTS; i++) g_sim_watchers[i] = 1;
	if (st->enospc) return sim_addfse_exits(st, 3);
	return sim_addfse_exits(st, 2);
}

int main(void) {
	struct mount sys_top  = { .mnt_vfsstat = { .f_fsid = { .val = { 0x01000010, 26 } } }, .mnt_flag = MNT_UNION, .id = 1 };"""
        )
        harness = harness.replace('int main(void) {\n\tstruct mount sys_top  = { .mnt_vfsstat = { .f_fsid = { .val = { 0x01000010, 26 } } }, .mnt_flag = MNT_UNION, .id = 1 };', _r7_helpers, 1)
        with tempfile.TemporaryDirectory(prefix='vg-vfs-cs-') as td:
            c_path = Path(td) / 'vg_vfs_cs.c'
            exe_path = Path(td) / 'vg_vfs_cs'
            c_path.write_text(harness)
            build = subprocess.run(
                [
                    'clang',
                    '-std=c11',
                    '-O1', '-g',
                    '-pthread',
                    '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=address,undefined',
                    '-fno-omit-frame-pointer',
                    str(c_path),
                    '-o', str(exe_path),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(build.returncode, 0, f'compile failed:\n{build.stderr}')
            run = subprocess.run([str(exe_path)], capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, f'run failed:\n{run.stderr}')
            self.assertIn('PASS: owner-vg-vfs call-site & MT CAS tests', run.stdout)

            # Finding 3 mutation resistance: weakening real F1 or F3 hunks MUST fail the compiled test!
            mut_f1 = harness.replace(
                '!native_vg_vattr_has_data_fsid(vp->v_mount, &va)',
                'native_vg_mount_role(vp->v_mount) == 0',
                1,
            )
            self.assertNotEqual(mut_f1, harness)
            mut_f1_c = Path(td) / 'mut_f1.c'
            mut_f1_exe = Path(td) / 'mut_f1'
            mut_f1_c.write_text(mut_f1)
            subprocess.run(['clang', '-std=c11', '-O1', '-pthread', str(mut_f1_c), '-o', str(mut_f1_exe)], check=True)
            r_m1 = subprocess.run([str(mut_f1_exe)], capture_output=True, text=True)
            self.assertNotEqual(r_m1.returncode, 0, 'mutation F1 (reverting vn_stat_noauth guard) was NOT caught!')

            mut_f3 = harness.replace(
                'error = attr_pack_common_extended(ext_mp, vp, alp, &ab, relpathptr, relpathlen,',
                'error = attr_pack_common_extended(mp, vp, alp, &ab, relpathptr, relpathlen,',
                1,
            )
            self.assertNotEqual(mut_f3, harness)
            mut_f3_c = Path(td) / 'mut_f3.c'
            mut_f3_exe = Path(td) / 'mut_f3'
            mut_f3_c.write_text(mut_f3)
            subprocess.run(['clang', '-std=c11', '-O1', '-pthread', str(mut_f3_c), '-o', str(mut_f3_exe)], check=True)
            r_m3 = subprocess.run([str(mut_f3_exe)], capture_output=True, text=True)
            self.assertNotEqual(r_m3.returncode, 0, 'mutation F3 (dropping ext_mp) was NOT caught!')

            mut_fm = harness.replace(
                'vap->va_parentid = native_vg_encode_ino_for_mount_uncond(dvp->v_mount, lva.va_parentid);',
                'vap->va_parentid = native_vg_encode_ino_for_mount_uncond(dvp->v_mount, 0);',
                1,
            )
            self.assertNotEqual(mut_fm, harness)
            mut_fm_c = Path(td) / 'mut_fm.c'
            mut_fm_exe = Path(td) / 'mut_fm'
            mut_fm_c.write_text(mut_fm)
            subprocess.run(['clang', '-std=c11', '-O1', '-pthread', str(mut_fm_c), '-o', str(mut_fm_exe)], check=True)
            r_mfm = subprocess.run([str(mut_fm_exe)], capture_output=True, text=True)
            self.assertNotEqual(r_mfm.returncode, 0, 'mutation firmlink (zeroing parentid input) was NOT caught!')

            mut_bc = harness.replace(
                'vap->va_vaflags &= ~(VA_NATIVE_VG_ENCODED | VA_NATIVE_VG_DATA_FSID);',
                '/* mutated: leaked VG flags across bulk records */',
                1,
            )
            self.assertNotEqual(mut_bc, harness)
            mut_bc_c = Path(td) / 'mut_bc.c'
            mut_bc_exe = Path(td) / 'mut_bc'
            mut_bc_c.write_text(mut_bc)
            subprocess.run(['clang', '-std=c11', '-O1', '-pthread', str(mut_bc_c), '-o', str(mut_bc_exe)], check=True)
            r_mbc = subprocess.run([str(mut_bc_exe)], capture_output=True, text=True)
            self.assertNotEqual(r_mbc.returncode, 0, 'mutation bulk cleanup (leaking VG flags) was NOT caught!')

            def run_mutation(name: str, old: str, new: str) -> None:
                mut = harness.replace(old, new, 1)
                self.assertNotEqual(mut, harness, f'mutation {name} did not change harness')
                mut_c = Path(td) / f'{name}.c'
                mut_exe = Path(td) / name
                mut_c.write_text(mut)
                subprocess.run(['clang', '-std=c11', '-O1', '-pthread', str(mut_c), '-o', str(mut_exe)], check=True)
                r_m = subprocess.run([str(mut_exe)], capture_output=True, text=True)
                self.assertNotEqual(r_m.returncode, 0, f'mutation {name} was NOT caught!')

            # Round-5 minor 3: overwriting next_linkid with an encoded value must be caught via the pointer cursor.
            run_mutation('mut_cursor',
                         'iret = native_vg_fsgetpath_raw(ctx, link_vp->v_mount, next_linkid, MAXPATHLEN,',
                         'next_linkid = native_vg_encode_ino(2, next_linkid); iret = native_vg_fsgetpath_raw(ctx, link_vp->v_mount, next_linkid, MAXPATHLEN,')
            # Round-5 important 1: falling back to the (possibly encoded) event ino must be caught.
            run_mutation('mut_fallback', 'orig_linkid = vg_raw_linkid_valid ? vg_raw_linkid : 0;',
                         'orig_linkid = vg_raw_linkid_valid ? vg_raw_linkid : cur->regular_event.ino;')
            # Round-5 important 1: an extra vnode_getattr must be caught by the getattr call counter.
            run_mutation('mut_extra_getattr', 'vg_raw_linkid = vg_raw_linkid_valid ? (uint64_t)va.va_fileid : 0;',
                         'vg_raw_linkid = vg_raw_linkid_valid ? (uint64_t)va.va_fileid : 0; (void)sim_vnode_getattr(vp, vap, NULL);')
            # Round-6 minor 4: reading va_fileid without checking support leaves stale contents in the event.
            run_mutation('mut_stale_fileid', 'if (!vg_raw_linkid_valid) {', 'if (0) {')
            # Round-6 important: reintroducing the MNT_UNION fallback must be caught.
            run_mutation('mut_union', 'vfs_unbusy(mp);\n\n\t/*\n\t * No MNT_UNION fallback',
                         'if (error == ENOENT && (mp->mnt_flag & MNT_UNION) && mp->mnt_vnodecovered != NULL) { vfs_unbusy(mp); mp = mp->mnt_vnodecovered; error = VFS_VGET(mp, (ino64_t)raw_objid, &vp, ctx); }\n\tvfs_unbusy(mp);\n\n\t/*\n\t * No MNT_UNION fallback')
            # Round-6 minor 6: dropping MACF / vnode_put / NO_FIRMLINK / retries must be caught.
            run_mutation('mut_macf', 'error = mac_vnode_check_fsgetpath(ctx, vp);', 'error = 0;')
            run_mutation('mut_put', 'vnode_put(vp);\n\n\tif (error) {\n\t\tif (error == EAGAIN) {', '/* no put */\n\n\tif (error) {\n\t\tif (error == EAGAIN) {')
            run_mutation('mut_nofirm', 'bpflags |= BUILDPATH_NO_FIRMLINK;', ';')
            run_mutation('mut_retry', 'unsigned int retries = 0x10;', 'unsigned int retries = 0x1;')
            # Round-6 minor 2: routing non-members through the raw helper must be caught.
            run_mutation('mut_member', 'if (vg_member_walk) {', 'if (1) {')
            # Round-7 important: re-evaluating membership at lookup time (instead of the saved walk
            # decision) must be caught by the Data-unmount-mid-walk test.
            run_mutation('mut_reeval_member', 'bool vg_member_walk = g_vg_member_walk;',
                         'bool vg_member_walk = native_vg_mount_is_vg_member(link_vp->v_mount);')
            # Round-7 important: never recording the decision must be caught.
            run_mutation('mut_no_capture', 'vg_member_walk = ((va.va_vaflags & VA_NATIVE_VG_ENCODED) != 0) ||\n\t\t\t\t\t\t    native_vg_mount_is_vg_member(vp->v_mount);', 'vg_member_walk = false;')
            # Round-8 important: ignoring the event's VG encoding (live membership only) must be caught.
            run_mutation('mut_ignore_encoded', '((va.va_vaflags & VA_NATIVE_VG_ENCODED) != 0) ||\n', 'false ||\n')
            # Round-7 minor: unprivileged callers must get BUILDPATH_CHECKACCESS (0x16).
            run_mutation('mut_checkaccess', 'bpflags = vfs_context_suser(ctx) ? BUILDPATH_CHECKACCESS : 0;', 'bpflags = 0;')
            # Round-7 minor: dropping the APFS cache restore from cleanup must be caught.
            # Round-8 minor: caller-side mutations of the verbatim normal exit / drop_link_bufs tail.
            _dl = 'drop_link_bufs:\n'
            _i = harness.index(_dl)
            _tail_cleanup = 'finish_link_cleanup(link_vp, ctx, &link_name, &path_override,'
            _j = harness.index(_tail_cleanup, _i)
            _k = harness.index(';', _j) + 1
            mut = harness[:_j] + '/* mutated: early exit skips cleanup */' + harness[_k:]
            for _name, _mut in (
                ('mut_drop_no_cleanup', mut),
                ('mut_drop_extra_release', harness[:_i + len(_dl)] + '\trelease_event_ref(kfse);\n' + harness[_i + len(_dl):]),
                ('mut_normal_no_release', harness.replace('\trelease_event_ref(kfse);\n\n\tgoto sim_addfse_exits_done;', '\tgoto sim_addfse_exits_done;', 1)),
            ):
                self.assertNotEqual(_mut, harness, f'mutation {_name} did not change harness')
                _c = Path(td) / f'{_name}.c'
                _e = Path(td) / _name
                _c.write_text(_mut)
                subprocess.run(['clang', '-std=c11', '-O1', '-pthread', str(_c), '-o', str(_e)], check=True)
                _r = subprocess.run([str(_e)], capture_output=True, text=True)
                self.assertNotEqual(_r.returncode, 0, f'mutation {_name} was NOT caught!')
            run_mutation('mut_cache_reset', 'if (do_cache_reset) {\n\t\t\tvnode_t dvp = NULLVP;', 'if (0) {\n\t\t\tvnode_t dvp = NULLVP;')

            # Round-5 important 2: routing the raw id by live VG state (suspended -> Data) must be caught.
            run_mutation('mut_route', 'native_vg_fsgetpath_raw(ctx, link_vp->v_mount, next_linkid, MAXPATHLEN,',
                         'native_vg_fsgetpath_raw(ctx, link_vp->v_mount, native_vg_mount_role(link_vp->v_mount) != 0 ? native_vg_encode_ino(native_vg_mount_role(link_vp->v_mount), next_linkid) : next_linkid, MAXPATHLEN,')

if __name__ == '__main__':
    unittest.main()
