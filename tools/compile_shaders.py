"""Compile the Vulkan colorizer's shaders (native/vulkan_colorizer/shaders/*.comp) to .spv on a Mac.

    python tools/compile_shaders.py            write the .spv files, which the Windows build uses as they are
    python tools/compile_shaders.py --check    only tell whether they still match their .comp files

Needs nothing but PyQt6 (whose Qt has a shader compiler inside) and clang. On Windows with the Vulkan SDK use
tools/compile_shaders.ps1; both give the same instructions.
"""
import importlib.util
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHADERS = ROOT / 'native' / 'vulkan_colorizer' / 'shaders'


def compiler(folder):
    """Build the little program that calls Qt's compiler."""
    libraries = Path(importlib.util.find_spec('PyQt6').origin).parent / 'Qt6' / 'lib'
    program = Path(folder) / 'qt_shader_compiler'
    subprocess.run(['clang++', '-std=c++17', '-O1', '-Wall', str(ROOT / 'tools' / 'qt_shader_compiler.cpp'),
                    *(str(libraries / f'{name}.framework' / 'Versions' / 'A' / name) for name in ('QtShaderTools', 'QtGui', 'QtCore')),
                    f'-Wl,-rpath,{libraries}', '-o', str(program)], check=True)
    return program


def instructions(path):
    """The instructions of a SPIR-V file, without the notes (OpSourceExtension) that only glslc adds."""
    words = struct.unpack(f'<{path.stat().st_size // 4}I', path.read_bytes())
    found, at = [], 5
    while at < len(words):
        length, code = words[at] >> 16, words[at] & 0xffff
        if code != 4:
            found.append((code, words[at + 1:at + length]))
        at += length
    return found


def main():
    stale = []
    with tempfile.TemporaryDirectory() as folder:
        program = compiler(folder)
        for source in sorted(SHADERS.glob('*.comp')):
            fresh, kept = Path(folder) / f'{source.stem}.spv', source.with_suffix('.spv')
            subprocess.run([str(program), str(source), str(fresh)], check=True)
            if kept.is_file() and instructions(kept) == instructions(fresh):
                print(f'{kept.name}: up to date')
            elif '--check' in sys.argv[1:]:
                stale.append(kept.name)
                print(f'{kept.name}: does not match {source.name}')
            else:
                kept.write_bytes(fresh.read_bytes())
                print(f'{kept.name}: written')
    return 1 if stale else 0


if __name__ == '__main__':
    sys.exit(main())
