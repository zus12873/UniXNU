"""GPU backend selection (native NativeMetal default on macOS 27 vs m2v fallback) and Shader Cache install cleanup."""
import argparse
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
from unixnu import cli, runtime
from unixnu.config import parse_config
from unixnu.util import Error

ROOT = Path(__file__).resolve().parents[2]
IDENTITY = '2A5E9027-D9E1-40F9-983C-41BD3F1994F5'


def write_seed(path: Path):
    block = bytearray(4096)
    block[32:36] = b'APSB'
    block[240:256] = uuid.UUID(IDENTITY).bytes
    path.write_bytes(
        struct.pack('<8sIIQQ', b'DBRDISK1', 1, 4096, 4096, 1)
        + struct.pack('<QQ', 0, 4096)
        + block
    )


class GpuBackendSelectionTests(unittest.TestCase):
    def test_precedence_cli_over_env_over_board_over_default(self):
        macos_spec = {'target': 'macos27'}
        ios_spec = {'target': 'ios27'}

        # Target defaults: native on macos27, m2v on ios*
        self.assertEqual(runtime.resolve_gpu_backend(argparse.Namespace(gpu_backend=None), macos_spec, {}), 'native')
        self.assertEqual(runtime.resolve_gpu_backend(argparse.Namespace(gpu_backend=None), ios_spec, {}), 'm2v')

        # board.toml overrides macos27 default
        board_m2v = {'target': 'macos27', 'gpu_backend': 'm2v'}
        self.assertEqual(runtime.resolve_gpu_backend(argparse.Namespace(gpu_backend=None), board_m2v, {}), 'm2v')

        # UNIXNU_GPU_BACKEND overrides board.toml
        board_native = {'target': 'macos27', 'gpu_backend': 'native'}
        self.assertEqual(
            runtime.resolve_gpu_backend(argparse.Namespace(gpu_backend=None), board_native, {'UNIXNU_GPU_BACKEND': 'm2v'}),
            'm2v',
        )
        self.assertEqual(
            runtime.resolve_gpu_backend(argparse.Namespace(gpu_backend=None), board_m2v, {'UNIXNU_GPU_BACKEND': 'native'}),
            'native',
        )

        # --gpu-backend CLI flag overrides UNIXNU_GPU_BACKEND and board.toml
        parsed = cli.parser().parse_args(['build', 'payload', '--gpu-backend', 'm2v'])
        self.assertEqual(parsed.gpu_backend, 'm2v')
        self.assertEqual(
            runtime.resolve_gpu_backend(parsed, board_native, {'UNIXNU_GPU_BACKEND': 'native'}),
            'm2v',
        )

        # Reject invalid backend and native on non-macos27
        with self.assertRaisesRegex(Error, 'gpu_backend must be native or m2v'):
            runtime.resolve_gpu_backend(argparse.Namespace(gpu_backend=None), macos_spec, {'UNIXNU_GPU_BACKEND': 'bogus'})
        with self.assertRaisesRegex(Error, 'requires target macos27'):
            runtime.resolve_gpu_backend(argparse.Namespace(gpu_backend='native'), ios_spec, {})

    def _run_prepare_for_backend(self, gpu_backend=None, env_override=None, board_backend=None):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            (out / 'runtime').mkdir()
            (out / 'logs').mkdir()
            seed_path = out / 'runtime/data.dbr'
            write_seed(seed_path)
            cfg = out / '.config'
            cfg.write_text(f'CONFIG_XNU_OWNER_DATA_MOUNT=y\nCONFIG_XNU_OWNER_DATA_VOLUME_UUID="{IDENTITY}"\n')
            spec = {
                'tool': 'scripts/build-boot-runtime.py',
                'target': 'macos27',
                'build': '26C5035r',
                'gpu_addon': True,
                'trust_components': ['StaticTrustCache'],
            }
            if board_backend is not None:
                spec['gpu_backend'] = board_backend
            ctx = argparse.Namespace(
                board={
                    'payload': {'runtime': spec},
                    'userdata': {
                        'windows': [
                            {'name': 'OS', 'component': 'OS'},
                            {'name': 'SystemOS', 'component': 'Cryptex1,SystemOS'},
                            {'name': 'App', 'component': 'Cryptex1,AppOS'},
                        ]
                    },
                },
                tree=ROOT,
                device=out,
                work=out,
                logs=out / 'logs',
                config_path=cfg,
                need_config=lambda: parse_config(cfg.read_text()),
                args=argparse.Namespace(
                    data_ramdisk=str(seed_path),
                    owner_trust_cache=None,
                    trust_cache=None,
                    gpu_addon=None,
                    gpu_backend=gpu_backend,
                    init_data=False,
                ),
            )
            captured = {}
            disk_calls = []

            def fake_disk_image(component):
                disk_calls.append(component)
                return Path(f'/{component}.dmg')

            def fake_run(command, **kwargs):
                req_file = Path(command[-1])
                req = json.loads(req_file.read_text())
                captured.update(req)
                addon_out = Path(req['output']) / 'gpuaddon.bin'
                trust_out = Path(req['output']) / 'owner-trust.bundle'
                addon_out.write_bytes(b'NGPUADD2')
                trust_out.write_bytes(b'trust')
                (Path(req['output']) / 'generated.json').write_text(json.dumps({
                    'data_ramdisk': req['data_ramdisk'],
                    'gpu_addon': str(addon_out),
                    'trust_cache': str(trust_out),
                }))

            env = dict(os.environ)
            env.pop('UNIXNU_GPU_BACKEND', None)
            if env_override is not None:
                env['UNIXNU_GPU_BACKEND'] = env_override
            with patch.dict(os.environ, env, clear=True), \
                 patch.object(runtime, 'Ipsw') as mock_ipsw, \
                 patch.object(runtime, 'run', side_effect=fake_run):
                mock_ipsw.return_value.disk_image.side_effect = fake_disk_image
                mock_ipsw.return_value.extract.side_effect = lambda name: Path(f'/{name}.im4p')
                runtime.prepare(ctx, kernel_build=True)
            return captured, disk_calls

    def test_macos27_native_default_skips_prime_images(self):
        captured, disk_calls = self._run_prepare_for_backend()
        self.assertEqual(captured['gpu_backend'], 'native')
        self.assertNotIn('prime_images', captured)
        self.assertEqual(disk_calls, ['OS'])

    def test_macos27_m2v_fallback_populates_prime_images(self):
        captured, disk_calls = self._run_prepare_for_backend(env_override='m2v', board_backend='native')
        self.assertEqual(captured['gpu_backend'], 'm2v')
        self.assertEqual([item['name'] for item in captured['prime_images']], ['OS', 'SystemOS', 'App'])
        self.assertEqual(disk_calls, ['OS', 'OS', 'Cryptex1,SystemOS', 'Cryptex1,AppOS'])

    def test_shader_cache_install_command_cleans_symlink_and_exits_zero_when_absent(self):
        text = (ROOT / 'scripts/build-boot-runtime.py').read_text()
        match = re.search(r"command = \(\"source='/Library/GPUBundles/Shader Cache\.app'; \"\s*(.+?)\)\n\s*\(jobs / 'org\.unixnu\.shader-cache\.install\.plist'\)", text, re.S)
        self.assertIsNotNone(match)
        script_body = eval('("source=\'/Library/GPUBundles/Shader Cache.app\'; " ' + match.group(1) + ')')
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / 'GPUBundles/Shader Cache.app'
            dst = root / 'Applications/Shader Cache.app'
            (root / 'Applications').mkdir(parents=True)
            dst.symlink_to('/Library/GPUBundles/Shader Cache.app')
            rewritten = (script_body
                         .replace('/Library/GPUBundles/Shader Cache.app', str(src))
                         .replace('/Applications/Shader Cache.app', str(dst))
                         .replace('/bin/mkdir -p /Applications', f'/bin/mkdir -p "{root / "Applications"}"'))
            res = subprocess.run(['/bin/sh', '-c', rewritten], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertFalse(dst.is_symlink())
            self.assertFalse(dst.exists())


if __name__ == '__main__':
    unittest.main()
