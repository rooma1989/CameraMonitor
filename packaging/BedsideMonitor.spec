"""macOS arm64 build, with its own bundle identity and safety-store namespace."""
from pathlib import Path
import re
from PyInstaller.utils.hooks import copy_metadata

root = Path(SPECPATH).parent
version = re.search(r"__version__\s*=\s*'([^']+)'", (root / 'bedside_monitor' / '__init__.py').read_text()).group(1)
metadata = []
for package in ('keyring', 'jaraco.classes', 'jaraco.context', 'jaraco.functools'):
    metadata += copy_metadata(package)
a = Analysis([str(root / 'packaging' / 'bedside_launcher.py')], pathex=[str(root)],
    binaries=[], datas=metadata + [(str(root / 'camera_monitor' / 'assets' / 'app-icon.png'), 'camera_monitor/assets')],
    hiddenimports=['keyring.backends.macOS', 'PySide6.QtWebSockets'], hookspath=[], hooksconfig={}, runtime_hooks=[],
    excludes=['tkinter', 'keyring.backends.Windows', 'PySide6.QtWebEngineCore', 'PySide6.QtWebEngineWidgets',
              'PySide6.QtQml', 'PySide6.QtQuick'], noarchive=False, optimize=0)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name='BedsideMonitor', console=False,
    debug=False, strip=False, upx=False, target_arch='arm64', codesign_identity=None, entitlements_file=None)
collect = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name='BedsideMonitor')
bundle = BUNDLE(collect, name='Bedside Monitor.app', bundle_identifier='com.bedsidemonitor.desktop',
    icon=str(root / 'camera_monitor' / 'assets' / 'app-icon.icns'), version=version, info_plist={
        'CFBundleDisplayName': '床位监护', 'CFBundleShortVersionString': version,
        'LSMinimumSystemVersion': '14.0', 'NSHighResolutionCapable': True,
        'NSLocalNetworkUsageDescription': '连接本机构床旁屏，在局域网中显示已认领床位的实时画面。',
        'LSApplicationCategoryType': 'public.app-category.medical'})
