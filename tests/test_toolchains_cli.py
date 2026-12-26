import re
import shutil
import subprocess
import sys

from csfarm.runner_meta import detect_compiler_family, resolve_executable


def _compiler_version(cc: str) -> str | None:
    path = shutil.which(cc)
    if not path:
        return None
    proc = subprocess.run(
        [path, "--version"], capture_output=True, text=True, timeout=10
    )
    return (proc.stdout or proc.stderr or "").strip()


def test_toolchains_cli():
    r = subprocess.run([sys.executable, "-m", "csfarm.cli", "toolchains"], capture_output=True, text=True)
    assert r.returncode == 0
    assert "Toolchain registry" in r.stdout
    out = r.stdout
    assert "clang" in out
    assert "gcc" in out
    # clang/gcc must be real, resolvable compilers, not just table IDs.
    assert shutil.which("clang") is not None
    assert shutil.which("gcc") is not None
    assert resolve_executable("clang") == shutil.which("clang")


def test_toolchain_version():
    for cc in ("clang", "gcc"):
        ver = _compiler_version(cc)
        assert ver, f"{cc} produced no version output"
        assert re.search(r"\d+\.\d", ver), f"{cc} version not parseable: {ver!r}"


def test_detect_compiler_family():
    assert detect_compiler_family("clang") in {"LLVM Clang", "Apple Clang"}
    gcc_path = shutil.which("gcc")
    if gcc_path:
        gcc_fam = detect_compiler_family("gcc")
        assert gcc_fam in {"GNU GCC", "Apple Clang", "LLVM Clang", "AOCC"}


def test_resolve_executable():
    assert resolve_executable("clang") == shutil.which("clang")
    gcc_path = shutil.which("gcc")
    if gcc_path:
        assert resolve_executable("gcc") == gcc_path
    assert resolve_executable("/usr/bin/gcc") == "/usr/bin/gcc"
