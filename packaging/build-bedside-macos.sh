#!/bin/bash
set -euo pipefail
repo_dir="$(cd "$(dirname "$0")/.." && pwd)"
build_root="${BEDSIDE_BUILD_ROOT:-$repo_dir/build/bedside-macos}"
venv_dir="${BEDSIDE_VENV:-$build_root/venv}"
python_bin="${BEDSIDE_PYTHON:-python3}"
"$python_bin" -c 'import platform,sys; assert sys.platform=="darwin" and platform.machine()=="arm64", "Build on an Apple Silicon Mac"'
if [[ ! -x "$venv_dir/bin/python" ]]; then "$python_bin" -m venv "$venv_dir"; fi
"$venv_dir/bin/python" -m pip install -r "$repo_dir/requirements-bedside.txt" -r "$repo_dir/packaging/requirements-build.txt"
"$venv_dir/bin/python" -m PyInstaller --noconfirm --clean --distpath "$build_root/dist" --workpath "$build_root/work" "$repo_dir/packaging/BedsideMonitor.spec"
app_path="$build_root/dist/Bedside Monitor.app"
codesign --verify --deep --strict "$app_path"
lipo "$app_path/Contents/MacOS/BedsideMonitor" -verify_arch arm64
printf 'Built: %s\n' "$app_path"
