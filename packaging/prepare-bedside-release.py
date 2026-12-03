"""Package only the built app and public instructions; record immutable provenance."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import zipfile

root = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser()
parser.add_argument('--target', choices=('Windows11-x64', 'macOS-AppleSilicon'), required=True)
parser.add_argument('--input', type=Path, required=True)
parser.add_argument('--output', type=Path, required=True)
args = parser.parse_args()
version = re.search(r"__version__\s*=\s*'([^']+)'", (root / 'bedside_monitor/__init__.py').read_text(encoding='utf-8')).group(1)
commit = os.environ.get('GITHUB_SHA') or subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=root, text=True).strip()
assert re.fullmatch(r'[0-9a-f]{40}', commit)
if os.environ.get('GITHUB_REF', '').startswith('refs/tags/'):
    assert re.fullmatch(r'bedside-v' + re.escape(version) + r'(?:-trial\.[1-9][0-9]*)?', os.environ['GITHUB_REF_NAME'])
args.output.mkdir(parents=True, exist_ok=True)
archive = args.output / f'BedsideMonitor-{args.target}-v{version}.zip'
with tempfile.TemporaryDirectory(prefix='bedside-release-') as folder:
    package = Path(folder) / 'BedsideMonitor'
    package.mkdir()
    if args.target == 'Windows11-x64':
        app = args.input / 'BedsideMonitor.exe'
        subprocess.run([sys.executable, str(root / 'packaging/verify-windows-exe.py'), str(app)], check=True)
        (package / app.name).write_bytes(app.read_bytes())
        binary = package / app.name
    else:
        app = args.input / 'Bedside Monitor.app'
        subprocess.run(['codesign', '--verify', '--deep', '--strict', str(app)], check=True)
        subprocess.run(['ditto', str(app), str(package / app.name)], check=True)
        binary = package / app.name / 'Contents/MacOS/BedsideMonitor'
    (package / '使用说明.txt').write_bytes((root / 'packaging/bedside-release-notes.txt').read_bytes())
    (package / 'BUILD.txt').write_text(f'Product: BedsideMonitor\nVersion: {version}\nChannel: controlled trial\nCommit: {commit}\nTarget: {args.target}\nPhysical-device acceptance: pending\n', encoding='utf-8')
    binary_hash = hashlib.sha256(binary.read_bytes()).hexdigest()
    (package / 'SHA256SUMS.txt').write_text(f'{binary_hash}  {binary.relative_to(package).as_posix()}\n', encoding='utf-8')
    if args.target == 'Windows11-x64':
        with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as zipped:
            for path in sorted(package.iterdir()):
                zipped.write(path, path.name)
    else:
        subprocess.run(['ditto', '-c', '-k', '--sequesterRsrc', str(package), str(archive.resolve())], check=True)
manifest = dict(product='BedsideMonitor', version=version, commit=commit, target=args.target,
                file=archive.name, sha256=hashlib.sha256(archive.read_bytes()).hexdigest())
(args.output / (archive.stem + '.json')).write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
print(json.dumps(manifest))
