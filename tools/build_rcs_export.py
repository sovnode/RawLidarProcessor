"""Build rcs_export, the headless Ray2RCS engine that writes .rcs, .e57 and the other formats.

    python tools/build_rcs_export.py

Needs the .NET SDK 10 or newer (macOS: brew install dotnet; Windows: winget install Microsoft.DotNet.SDK.10).
Fetches Ray2RCS at a pinned commit into build/deps-src and publishes a self-contained
single-file program to build/native/rcs_export (Windows: bin/rcs_export.exe); no .NET runtime is needed to run it.
On Windows it is written straight into bin/, the folder the app runs its tools from: Defender's rule against new
unsigned programs also stops a fresh exe elsewhere from being read, so it could not be copied there afterwards.
"""
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RAY2RCS_URL = 'https://github.com/sovnode/Ray2RCS'
RAY2RCS_COMMIT = 'a4e9d76898af304c75c6c7f7157cc64c24064395'  # v1.2.1 and the new floor levelling


def main():
    dotnet = shutil.which('dotnet')
    if not dotnet:
        sys.exit('The .NET SDK is not installed (macOS: brew install dotnet; Windows: winget install Microsoft.DotNet.SDK.10)')
    source = ROOT / 'build' / 'deps-src' / 'Ray2RCS'
    if not (source / '.git').is_dir():
        source.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(['git', 'clone', '--quiet', RAY2RCS_URL, str(source)], check=True)
    head = subprocess.run(['git', '-C', str(source), 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
    if head != RAY2RCS_COMMIT:
        subprocess.run(['git', '-C', str(source), 'fetch', '--quiet', 'origin'], check=True)
        subprocess.run(['git', '-C', str(source), 'checkout', '--quiet', RAY2RCS_COMMIT], check=True)
    arch = 'arm64' if platform.machine().lower() in ('arm64', 'aarch64') else 'x64'
    system = {'Darwin': 'osx', 'Windows': 'win'}.get(platform.system(), 'linux')
    staging = ROOT / 'bin' if system == 'win' else ROOT / 'build' / 'rcs_export_publish'
    env = dict(os.environ, DOTNET_CLI_TELEMETRY_OPTOUT='1', DOTNET_NOLOGO='1')
    subprocess.run([dotnet, 'publish', str(ROOT / 'native' / 'rcs_export' / 'RcsExport.csproj'), '-c', 'Release',
                    '-r', f'{system}-{arch}', '--self-contained', 'true', '-p:PublishSingleFile=true',
                    f'-p:Ray2RcsSrc={source / "app"}', '-o', str(staging), '--nologo', '-v', 'quiet'],
                   check=True, env=env)
    name = 'rcs_export' + ('.exe' if system == 'win' else '')
    target = staging / name
    if system != 'win':
        target = ROOT / 'build' / 'native' / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(staging / name, target)
    try:
        version = subprocess.run([str(target), '--version'], capture_output=True, text=True).stdout.strip()
    except OSError as exc:
        # Windows: Defender ASR ("block executables unless prevalence/age/trusted list") refuses to start a
        # freshly built unsigned exe outside an excluded folder. The build itself succeeded.
        version = f'rcs_export (built; could not run it here: {exc})'
    print(version, '->', target)


if __name__ == '__main__':
    main()
