"""Qt 6.8 runtime remains supported without the later QtAudio alias."""
import subprocess
import sys
import unittest
from pathlib import Path


class QtAudioCompatibility(unittest.TestCase):
    def test_audio_import_does_not_require_qtaudio_alias(self):
        code = '''
import builtins
import PySide6.QtMultimedia as m
original = builtins.__import__
def legacy(name, globals=None, locals=None, fromlist=(), level=0):
    if name == 'PySide6.QtMultimedia' and 'QtAudio' in fromlist:
        raise ImportError('QtAudio was not introduced in Qt 6.8')
    return original(name, globals, locals, fromlist, level)
builtins.__import__ = legacy
import bedside_monitor.audio as a
assert a.QtAudio is m.QAudio
assert a.QtAudio.Error.NoError.value == 0
'''
        result = subprocess.run([sys.executable, '-c', code],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
