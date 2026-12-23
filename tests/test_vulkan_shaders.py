"""The Windows build uses the committed .spv files, so they have to follow every change of their .comp sources."""
import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(sys.platform != 'darwin' or not shutil.which('clang++') or not importlib.util.find_spec('PyQt6'),
                    reason="needs a Mac with clang and PyQt6's shader compiler")
def test_compiled_shaders_match_their_sources():
    result = subprocess.run([sys.executable, str(ROOT / 'tools' / 'compile_shaders.py'), '--check'], capture_output=True, text=True)
    assert result.returncode == 0, f'{result.stdout}{result.stderr}\nRun tools/compile_shaders.py'
    assert result.stdout.count('up to date') == 3
