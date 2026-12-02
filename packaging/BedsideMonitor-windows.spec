"""Build on Windows 11 x64 with Python 3.12; separate from CameraMonitor.exe."""
import struct
import sys
import sysconfig
from pathlib import Path
from PyInstaller.utils.hooks import copy_metadata

if sys.platform != 'win32' or struct.calcsize('P') != 8 or sysconfig.get_platform() != 'win-amd64':
    raise SystemExit('Build requires Windows and x64 Python.')
root = Path(SPECPATH).parent
metadata = []
for package in ('keyring', 'jaraco.classes', 'jaraco.context', 'jaraco.functools'):
    metadata += copy_metadata(package)
a = Analysis([str(root / 'packaging' / 'bedside_launcher.py')], pathex=[str(root)],
    binaries=[], datas=metadata + [(str(root / 'camera_monitor' / 'assets' / 'app-icon.png'), 'camera_monitor/assets')],
    hiddenimports=['keyring.backends.Windows', 'win32ctypes.pywin32.win32cred', 'PySide6.QtWebSockets'],
    hookspath=[], hooksconfig={}, runtime_hooks=[], excludes=['tkinter', 'keyring.backends.macOS',
        'PySide6.QtWebEngineCore', 'PySide6.QtWebEngineWidgets', 'PySide6.QtQml', 'PySide6.QtQuick'],
    noarchive=False, optimize=0)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], name='BedsideMonitor', debug=False, strip=False,
    upx=False, console=False, uac_admin=False, icon=str(root / 'camera_monitor' / 'assets' / 'app-icon.ico'))
