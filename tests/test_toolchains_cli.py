import subprocess
import sys

from csfarm.runner_meta import detect_compiler_family, resolve_executable


def test_toolchains_cli():
    r = subprocess.run([sys.executable, "-m", "csfarm.cli", "toolchains"], capture_output=True, text=True)
    assert r.returncode == 0
    assert "Toolchain registry" in r.stdout
    assert "clang" in r.stdout
    assert "gcc" in r.stdout
    assert "LLVM Clang" in r.stdout
    assert "GNU GCC" in r.stdout


def test_detect_compiler_family():
    assert detect_compiler_family("clang") in {"LLVM Clang", "Apple Clang"}
    assert detect_compiler_family("gcc") == "GNU GCC"


def test_resolve_executable():
    assert resolve_executable("clang") in {"clang", "clang.exe"}
    assert resolve_executable("/usr/bin/gcc") == "/usr/bin/gcc"
