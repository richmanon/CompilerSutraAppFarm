import re
import shutil
import subprocess
import sys

from csfarm.runner_meta import detect_compiler_family, resolve_executable


def _run_toolchains():
    return subprocess.run(
        [sys.executable, "-m", "csfarm.cli", "toolchains"],
        capture_output=True,
        text=True,
    )


def _version_cells(output):
    """Read the Version column of the Rich table, keyed by toolchain ID.

    Rich wraps wide cells across multiple lines, so a row's Version cell is
    collected line-by-line while tracking the current row ID.
    """
    versions = {"clang": [], "gcc": []}
    current = None
    for line in output.splitlines():
        if not line.startswith("│"):
            continue
        cells = [c.strip() for c in line.split("│")]
        if len(cells) < 8:
            continue
        id_cell = cells[1]
        if id_cell:
            current = id_cell
        ver_cell = cells[7]  # Version column
        if current in versions and ver_cell:
            versions[current].append(ver_cell)
    return versions


def test_toolchains_cli():
    r = _run_toolchains()
    assert r.returncode == 0
    assert "Toolchain registry" in r.stdout
    out = r.stdout
    assert "clang" in out
    assert "gcc" in out
    # clang/gcc must be real, resolvable compilers, not just table IDs.
    assert shutil.which("clang") is not None
    assert shutil.which("gcc") is not None
    assert resolve_executable("clang") == shutil.which("clang")


def test_toolchain_version_column():
    r = _run_toolchains()
    assert r.returncode == 0
    versions = _version_cells(r.stdout)
    for toolchain in ("clang", "gcc"):
        joined = " ".join(versions[toolchain])
        assert re.search(r"\d+\.\d+", joined), (
            f"{toolchain} Version column has no parseable version: {versions[toolchain]!r}"
        )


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
