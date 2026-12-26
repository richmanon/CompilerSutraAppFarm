import subprocess
import sys

from csfarm.runner_meta import detect_compiler_family, resolve_executable


def _flatten(text):
    return " ".join(text.split())


def test_toolchains_cli():
    r = subprocess.run([sys.executable, "-m", "csfarm.cli", "toolchains"], capture_output=True, text=True)
    assert r.returncode == 0
    out = _flatten(r.stdout)
    assert "Toolchain registry" in out
    assert "clang" in out
    assert "gcc" in out
    assert "LLVM Clang" in out
    assert "GNU GCC" in out


def test_detect_compiler_family():
    assert detect_compiler_family("clang") in {"LLVM Clang", "Apple Clang"}
    assert detect_compiler_family("gcc") == "GNU GCC"


def test_resolve_executable():
    assert resolve_executable("clang") == "/usr/bin/clang"
    assert resolve_executable("/usr/bin/gcc") == "/usr/bin/gcc"
