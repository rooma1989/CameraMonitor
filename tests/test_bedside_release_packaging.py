"""Release metadata must be readable even with Windows' legacy locale."""
import hashlib
import json
import os
from pathlib import Path
import runpy
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile


class TrialPackagingTests(unittest.TestCase):
    def test_windows_legacy_locale_can_package_utf8_version_and_instructions(self):
        root = Path(__file__).resolve().parents[1]
        script = root / 'packaging/prepare-bedside-release.py'
        real_read = Path.read_text

        def legacy_read(path, *args, **kwargs):
            if not args and 'encoding' not in kwargs:
                kwargs['encoding'] = 'cp1252'
            return real_read(path, *args, **kwargs)

        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            binary = bytearray(128)
            binary[:2] = b'MZ'
            struct.pack_into('<I', binary, 0x3c, 64)
            binary[64:68] = b'PE\0\0'
            struct.pack_into('<H', binary, 68, 0x8664)
            (folder / 'BedsideMonitor.exe').write_bytes(binary)
            output = folder / 'out'
            argv = [str(script), '--target', 'Windows11-x64', '--input', str(folder), '--output', str(output)]
            with patch.object(sys, 'argv', argv), patch.object(Path, 'read_text', legacy_read), \
                    patch.dict(os.environ, {'GITHUB_SHA': '1' * 40, 'GITHUB_REF': '', 'GITHUB_REF_NAME': ''}):
                runpy.run_path(str(script), run_name='__main__')
            manifest = json.loads(next(output.glob('*.json')).read_text(encoding='utf-8'))
            archive = output / manifest['file']
            self.assertEqual('1' * 40, manifest['commit'])
            self.assertEqual(hashlib.sha256(archive.read_bytes()).hexdigest(), manifest['sha256'])
            with zipfile.ZipFile(archive) as zipped:
                self.assertEqual({'BedsideMonitor.exe', '使用说明.txt', 'BUILD.txt', 'SHA256SUMS.txt'}, set(zipped.namelist()))
                self.assertIn('受控试用版', zipped.read('使用说明.txt').decode('utf-8'))
                self.assertEqual(binary, zipped.read('BedsideMonitor.exe'))
