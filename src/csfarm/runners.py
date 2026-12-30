# SPDX-License-Identifier: Apache-2.0
"""Execution stages: fetch → build → test → perf (PassManager-style)."""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import time
from pathlib import Path

from csfarm.models import HostPlatform, Recipe
from csfarm.patterns import (
    JobContext,
    Pipeline,
    ResolveFlagsStage,
    Stage,
    StageResult,
    StageStatus,
    build_csperf_argv,
)
from csfarm.tool_path import (
    base_python_bin_dirs,
    extend_path,
    find_tool,
    meson_tool_path,
)


def _run(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: int | None = None,
    log_path: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    import sys
    from pathlib import Path

    _repo_root = Path(__file__).resolve().parents[2]
    if str(_repo_root) not in sys.path:
        sys.path.insert(0, str(_repo_root))
    from tanjiro.runner import run_cli

    res = run_cli(
        cmd,
        cwd=str(cwd),
        timeout=timeout if timeout is not None else 1800,
        max_output=None,
        log_path=log_path,
        env=env,
        isolated=False,
        write_default_log=False,
    )
    if res["status"] == "timeout":
        raise subprocess.TimeoutExpired(
            cmd, timeout, output=res["stdout"], stderr=res["stderr"]
        )
    rc = res["exit_code"]
    if rc is None:
        rc = 127 if res["status"] != "ok" else 0
    if res["status"] != "ok" and rc == 0:
        rc = 1
    return subprocess.CompletedProcess(
        cmd, rc, stdout=res["stdout"], stderr=res["stderr"]
    )


def _expand(cmd: list[str], env: dict[str, str]) -> list[str]:
    out: list[str] = []
    for part in cmd:
        s = part
        for key, val in env.items():
            s = s.replace(f"${{{key}}}", val).replace(f"${key}", val)
        out.append(s)
    return out


def _jobs() -> str:
    return str(max(1, (os.cpu_count() or 2)))


def _prepend_path_var(env: dict[str, str], key: str, value: str) -> None:
    if not value:
        return
    cur = env.get(key, os.environ.get(key, ""))
    parts = [p for p in cur.split(":") if p]
    if value not in parts:
        env[key] = f"{value}:{cur}" if cur else value


def _merge_env_overlay(env: dict[str, str], overlay: dict[str, object]) -> dict[str, str]:
    """Merge a stack prefix overlay dict into env."""
    out = dict(env)
    for key, val in overlay.items():
        k, v = str(key), str(val)
        if k in {
            "PKG_CONFIG_PATH",
            "CMAKE_PREFIX_PATH",
            "CPATH",
            "C_INCLUDE_PATH",
            "CPLUS_INCLUDE_PATH",
            "LIBRARY_PATH",
            "LD_LIBRARY_PATH",
            "PATH",
        }:
            _prepend_path_var(out, k, v)
        elif k in {"CPPFLAGS", "LDFLAGS", "CFLAGS", "CXXFLAGS"}:
            # Append so selected compiler flags stay first / intact.
            prev = out.get(k, "")
            out[k] = f"{prev} {v}".strip() if prev else v
        else:
            out[k] = v
    return out


def _apply_stack_prefix_env(env: dict[str, str], ctx: JobContext) -> dict[str, str]:
    """Merge StackFarm isolated-prefix env (PKG_CONFIG / -L/-I / rpath lookup)."""
    raw = ctx.extras.get("stack_prefix_env")
    if not isinstance(raw, dict):
        return env
    return _merge_env_overlay(env, raw)


def _with_tool_path(env: dict[str, str], *, meson: bool = False) -> dict[str, str]:
    """Prefer local tools/ (nasm, libtirpc) on PATH, plus venv tools for meson builds."""
    out = dict(env)
    try:
        repo_root = Path(__file__).resolve().parents[2]
        repo_tools = repo_root / "tools"
        repo_tools_bin = repo_tools / "bin"
        host_path = os.environ.get("PATH", "")
        path = out.get("PATH", host_path)
        # Toolchain YAML may set PATH to a wrap dir only — keep host PATH so
        # configure/make still see /usr/bin (CC stays an absolute wrapper).
        if host_path:
            path_parts = [p for p in path.split(":") if p]
            for p in host_path.split(":"):
                if p and p not in path_parts:
                    path_parts.append(p)
            path = ":".join(path_parts)
        if meson:
            out["PATH"] = meson_tool_path(path, repo_root)
        else:
            out["PATH"] = extend_path(path, [*base_python_bin_dirs(), str(repo_tools_bin)], [])
        if repo_tools.is_dir():
            pc = str(repo_tools / "lib" / "pkgconfig")
            if (repo_tools / "lib" / "pkgconfig").is_dir():
                out["PKG_CONFIG_PATH"] = f"{pc}:{out.get('PKG_CONFIG_PATH', os.environ.get('PKG_CONFIG_PATH', ''))}"
            out["CMAKE_PREFIX_PATH"] = f"{repo_tools}:{out.get('CMAKE_PREFIX_PATH', os.environ.get('CMAKE_PREFIX_PATH', ''))}"
            out["CPATH"] = f"{repo_tools / 'include'}:{out.get('CPATH', os.environ.get('CPATH', ''))}"
            out["LIBRARY_PATH"] = f"{repo_tools / 'lib'}:{out.get('LIBRARY_PATH', os.environ.get('LIBRARY_PATH', ''))}"
            out["LD_LIBRARY_PATH"] = f"{repo_tools / 'lib'}:{out.get('LD_LIBRARY_PATH', os.environ.get('LD_LIBRARY_PATH', ''))}"
    except Exception:  # noqa: BLE001
        pass
    return out


def _uses_meson(ctx: JobContext) -> bool:
    recipe = ctx.extras.get("recipe")
    return isinstance(recipe, Recipe) and recipe.build.system == "meson"


def _host_platform() -> str:
    return platform.system().lower()


def unsupported_platform(recipe: Recipe, app_id: str) -> str | None:
    """Return a detail when ``recipe.build.platforms`` excludes this host."""
    supported = list(recipe.build.platforms)
    host = _host_platform()
    if not supported or host in supported:
        return None
    return (
        f"{app_id} build unavailable on {host}: supported platforms are "
        f"{', '.join(supported)}"
    )


def _for_host(per_platform: dict[HostPlatform, list[str]]) -> list[str]:
    host = _host_platform()
    return [item for name, items in per_platform.items() if name == host for item in items]


def _platform_args(recipe: Recipe) -> list[str]:
    return _for_host(recipe.build.platform_args)


_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_NINJA_PROGRESS = re.compile(r"^\[\d+/\d+\] ")


def _meson_setup_error(proc: subprocess.CompletedProcess[str]) -> str:
    """Return the meson setup error, without the probe output printed before it."""
    text = _ANSI.sub("", f"{proc.stdout}\n{proc.stderr}")
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if "ERROR:" in line:
            block: list[str] = []
            for part in lines[i:]:
                if part.startswith("A full log can be found"):
                    break
                if part.strip():
                    block.append(part.strip())
            return "\n".join(block)[:500]
    return (proc.stderr.strip() or proc.stdout.strip())[-500:]


def _meson_compile_error(proc: subprocess.CompletedProcess[str]) -> str:
    """Return the first failed ninja command's diagnostics."""
    text = _ANSI.sub("", f"{proc.stdout}\n{proc.stderr}")
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.startswith("FAILED:"):
            body: list[str] = []
            for part in lines[i + 2 :]:  # skip the command line itself
                if _NINJA_PROGRESS.match(part) or part.startswith(("ninja: ", "FAILED:")):
                    break
                if part.strip():
                    body.append(part)
            errors = [p for p in body if "error" in p.lower()]
            return "\n".join([line.strip(), *(errors or body)])[:500]
    return (proc.stderr.strip() or proc.stdout.strip())[-500:]


def _missing_meson_tools(env: dict[str, str]) -> str | None:
    """Return an error detail when meson or ninja cannot be found for a meson build."""
    path = env.get("PATH", os.environ.get("PATH", ""))
    missing: list[str] = []
    if not find_tool("meson", path):
        missing.append("meson")
    ninja = env.get("NINJA") or os.environ.get("NINJA")
    ninja_names = (ninja,) if ninja else ("ninja", "ninja-build", "samu")
    if not any(find_tool(name, path) for name in ninja_names):
        missing.append("ninja")
    if not missing:
        return None
    return (
        f"missing tool: {', '.join(missing)} not on PATH; "
        "install with `python3 -m pip install meson ninja`"
    )


def _build_args(recipe: Recipe, ctx: JobContext) -> list[str]:
    override = ctx.extras.get("build_args_override")
    if isinstance(override, list):
        return [*(str(x) for x in override), *_platform_args(recipe)]
    return [*recipe.build.args, *_platform_args(recipe)]


def _ensure_configure(build_root: Path, env: dict[str, str], log: Path) -> str | None:
    """Create ./configure if missing or stale. Returns error detail or None."""
    configure = build_root / "configure"
    configure_ac = build_root / "configure.ac"
    configure_in = build_root / "configure.in"
    stale = False
    if configure.is_file() and configure_ac.is_file():
        if configure_ac.stat().st_mtime > configure.stat().st_mtime:
            stale = True
        m4_dir = build_root / "m4"
        if m4_dir.is_dir():
            for m4 in m4_dir.glob("*.m4"):
                if m4.stat().st_mtime > configure.stat().st_mtime:
                    stale = True
                    break
    if configure.is_file() and not stale:
        return None

    # GNU packages from git often need a tarball version stamp
    tarball_version = build_root / ".tarball-version"
    if not tarball_version.is_file():
        for _marker in (build_root / "NEWS", build_root / "README"):
            pass
        # best-effort: leave for recipe; stub git-version-gen if missing
    git_version_gen = build_root / "build-aux" / "git-version-gen"
    if not git_version_gen.is_file() and (configure_ac.is_file() or configure_in.is_file()):
        git_version_gen.parent.mkdir(parents=True, exist_ok=True)
        if not tarball_version.is_file():
            tarball_version.write_text("0.0.0\n", encoding="utf-8")
        git_version_gen.write_text(
            "#!/bin/sh\ncat \"${1:-.tarball-version}\" 2>/dev/null || cat .tarball-version\n",
            encoding="utf-8",
        )
        git_version_gen.chmod(0o755)

    if (build_root / "bootstrap").is_file():
        proc = _run(["sh", "./bootstrap"], cwd=build_root, env=env, timeout=900, log_path=log)
        if (build_root / "configure").is_file():
            return None
        if proc.returncode != 0:
            # fall through to autogen/autoreconf
            pass
    if (build_root / "bootstrap.sh").is_file():
        proc = _run(["sh", "./bootstrap.sh"], cwd=build_root, env=env, timeout=900, log_path=log)
        if (build_root / "configure").is_file():
            return None
    if (build_root / "autogen.sh").is_file():
        proc = _run(["sh", "./autogen.sh"], cwd=build_root, env=env, timeout=900, log_path=log)
        if proc.returncode != 0 and not (build_root / "configure").is_file():
            return f"autogen.sh failed: {proc.stderr[-400:]}"
        if (build_root / "configure").is_file():
            return None
    if configure_ac.is_file() or configure_in.is_file():
        for cmd in (
            ["autoreconf", "-fi"],
            ["autoconf"],
        ):
            if not shutil.which(cmd[0]):
                continue
            proc = _run(cmd, cwd=build_root, env=env, timeout=900, log_path=log)
            if (build_root / "configure").is_file():
                return None
            if proc.returncode != 0:
                return f"{' '.join(cmd)} failed: {proc.stderr[-400:]}"
    return "no configure script and could not generate one"


class FetchStage(Stage):
    name = "fetch"

    def run(self, ctx: JobContext) -> StageResult:
        recipe: Recipe = ctx.extras["recipe"]  # type: ignore[assignment]
        unsupported = unsupported_platform(recipe, ctx.app_id)
        if unsupported:
            return StageResult(self.name, StageStatus.FAILED, unsupported)
        source_dir = Path(str(ctx.extras["source_dir"]))
        source_dir.parent.mkdir(parents=True, exist_ok=True)
        url = recipe.source.url
        ref = recipe.source.ref
        log = Path(ctx.result_dir) / "logs" / "fetch.log"
        kind = (recipe.source.kind or "").lower()
        archive_exts = (".tar.gz", ".tgz", ".tar.xz", ".tar.bz2", ".zip")
        is_archive = kind == "archive" or any(url.rstrip("/").endswith(ext) for ext in archive_exts)

        try:
            if kind == "local":
                # url is a path relative to the version directory (recipe.json sibling).
                recipe_dir = Path(str(ctx.extras.get("recipe_dir") or ""))
                if not recipe_dir.is_dir():
                    return StageResult(self.name, StageStatus.FAILED, "local source needs recipe_dir")
                src = (recipe_dir / url).resolve()
                if not src.is_dir():
                    return StageResult(self.name, StageStatus.FAILED, f"local source missing: {src}")
                if source_dir.exists():
                    shutil.rmtree(source_dir)
                shutil.copytree(src, source_dir)
                ctx.work_dir = str(source_dir)
                ctx.extras["src_dir"] = str(source_dir)
                return StageResult(
                    self.name,
                    StageStatus.OK,
                    detail=f"local {src} → {source_dir}",
                    artifacts={"src_dir": str(source_dir)},
                )

            if is_archive:
                from csfarm.run_artifact import sha256_file

                marker = source_dir / ".csfarm_archive_url"
                sha_marker = source_dir / ".csfarm_archive_sha256"
                if source_dir.exists() and marker.is_file() and marker.read_text(encoding="utf-8").strip() == url:
                    if sha_marker.is_file():
                        ctx.extras["source_checksum"] = sha_marker.read_text(encoding="utf-8").strip()
                    ctx.work_dir = str(source_dir)
                    ctx.extras["src_dir"] = str(source_dir)
                    return StageResult(
                        self.name, StageStatus.OK, detail=f"archive cached → {source_dir}", artifacts={"src_dir": str(source_dir)}
                    )
                if source_dir.exists():
                    shutil.rmtree(source_dir)
                from tanjiro.cache import FetchCache

                archive_cache_dir = Path(
                    ctx.extras.get("archive_cache_dir", source_dir.parents[3] / "archive")
                )
                archive_cache = FetchCache(archive_cache_dir)
                try:
                    archive = archive_cache.fetch(url)
                except Exception as exc:
                    return StageResult(self.name, StageStatus.FAILED, f"download failed: {exc}")
                digest = sha256_file(archive)
                extract_dir = source_dir.parent / f"{source_dir.name}.extract"
                if extract_dir.exists():
                    shutil.rmtree(extract_dir)
                extract_dir.mkdir(parents=True, exist_ok=True)
                name = archive.name
                if url.endswith(".zip") or name.endswith(".zip"):
                    proc = _run(
                        ["unzip", "-q", str(archive), "-d", str(extract_dir)],
                        cwd=extract_dir,
                        env={},
                        timeout=600,
                        log_path=log,
                    )
                else:
                    proc = _run(
                        ["tar", "-xf", str(archive), "-C", str(extract_dir)],
                        cwd=extract_dir,
                        env={},
                        timeout=600,
                        log_path=log,
                    )
                if proc.returncode != 0:
                    return StageResult(self.name, StageStatus.FAILED, f"extract failed: {proc.stderr[-400:]}")
                kids = [p for p in extract_dir.iterdir()]
                if len(kids) == 1 and kids[0].is_dir():
                    kids[0].rename(source_dir)
                    shutil.rmtree(extract_dir, ignore_errors=True)
                else:
                    extract_dir.rename(source_dir)
                marker = source_dir / ".csfarm_archive_url"
                marker.write_text(url + "\n", encoding="utf-8")
                sha_marker = source_dir / ".csfarm_archive_sha256"
                sha_marker.write_text(digest + "\n", encoding="utf-8")
                ctx.extras["source_checksum"] = digest
                ctx.work_dir = str(source_dir)
                ctx.extras["src_dir"] = str(source_dir)
                return StageResult(
                    self.name, StageStatus.OK, detail=f"{url} → {source_dir}", artifacts={"src_dir": str(source_dir)}
                )

            if source_dir.exists() and not (source_dir / ".git").is_dir():
                shutil.rmtree(source_dir)

            if (source_dir / ".git").is_dir():
                _run(["git", "remote", "set-url", "origin", url], cwd=source_dir, env={}, timeout=60)
                for fetch_cmd in (
                    ["git", "fetch", "--depth", "1", "origin", "tag", ref],
                    ["git", "fetch", "--depth", "1", "origin", ref],
                    ["git", "fetch", "--tags", "--depth", "1", "origin"],
                ):
                    proc = _run(fetch_cmd, cwd=source_dir, env={}, timeout=900, log_path=log)
                    if proc.returncode == 0:
                        break
                for checkout in (ref, f"tags/{ref}", "FETCH_HEAD"):
                    proc = _run(
                        ["git", "checkout", "-f", checkout],
                        cwd=source_dir,
                        env={},
                        timeout=120,
                        log_path=log,
                    )
                    if proc.returncode == 0:
                        break
                _run(
                    ["git", "submodule", "update", "--init", "--recursive", "--depth", "1"],
                    cwd=source_dir,
                    env={},
                    timeout=1800,
                    log_path=log,
                )
            else:
                if source_dir.exists():
                    shutil.rmtree(source_dir)
                proc = _run(
                    [
                        "git",
                        "clone",
                        "--recurse-submodules",
                        "--depth",
                        "1",
                        "--branch",
                        ref,
                        url,
                        str(source_dir),
                    ],
                    cwd=source_dir.parent,
                    env={},
                    timeout=1800,
                    log_path=log,
                )
                if proc.returncode != 0:
                    if source_dir.exists():
                        shutil.rmtree(source_dir)
                    proc = _run(
                        ["git", "clone", "--recurse-submodules", url, str(source_dir)],
                        cwd=source_dir.parent,
                        env={},
                        timeout=1800,
                        log_path=log,
                    )
                    if proc.returncode == 0:
                        proc = _run(
                            ["git", "checkout", "-f", ref],
                            cwd=source_dir,
                            env={},
                            timeout=120,
                            log_path=log,
                        )
                        _run(
                            ["git", "submodule", "update", "--init", "--recursive"],
                            cwd=source_dir,
                            env={},
                            timeout=1800,
                            log_path=log,
                        )

            if proc.returncode != 0:
                return StageResult(
                    name=self.name,
                    status=StageStatus.FAILED,
                    detail=f"git failed ({proc.returncode}): {proc.stderr[-400:]}",
                )

            ctx.work_dir = str(source_dir)
            ctx.extras["src_dir"] = str(source_dir)
            return StageResult(
                name=self.name,
                status=StageStatus.OK,
                detail=f"{url}@{ref} → {source_dir}",
                artifacts={"src_dir": str(source_dir)},
            )
        except subprocess.TimeoutExpired:
            return StageResult(name=self.name, status=StageStatus.FAILED, detail="fetch timed out")
        except OSError as exc:
            return StageResult(name=self.name, status=StageStatus.FAILED, detail=str(exc))


class BuildStage(Stage):
    name = "build"

    def run(self, ctx: JobContext) -> StageResult:
        recipe: Recipe = ctx.extras["recipe"]  # type: ignore[assignment]
        unsupported = unsupported_platform(recipe, ctx.app_id)
        if unsupported:
            return StageResult(self.name, StageStatus.FAILED, unsupported)
        src = Path(str(ctx.extras["src_dir"]))
        build_root = Path(str(ctx.extras["build_dir"]))
        env = _apply_stack_prefix_env(
            _with_tool_path(dict(ctx.compiler.env_map()), meson=_uses_meson(ctx)), ctx
        )
        build_args = _build_args(recipe, ctx)
        # Help tools find compilers
        env.setdefault("CMAKE_C_COMPILER", env["CC"])
        env.setdefault("CMAKE_CXX_COMPILER", env["CXX"])
        log = Path(ctx.result_dir) / "logs" / "build.log"
        if log.exists():
            log.unlink()

        try:
            if build_root.exists():
                try:
                    shutil.rmtree(build_root)
                except OSError as exc:
                    return StageResult(
                        self.name,
                        StageStatus.FAILED,
                        f"cannot clear build dir {build_root}: {exc} "
                        "(often root/nobody files from Docker — remove work/<toolchain>)",
                    )
            build_root.mkdir(parents=True)
            shutil.copytree(
                src,
                build_root,
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns(".git", ".github"),
                ignore_dangling_symlinks=True,
                symlinks=True,
            )
            ctx.extras["build_src"] = str(build_root)
            # Target/recipe build.env overlays (e.g. CXX=hipcc for HIP cells).
            if recipe.build.env:
                env.update(recipe.build.env)
                if "CC" in recipe.build.env:
                    env["CMAKE_C_COMPILER"] = recipe.build.env["CC"]
                if "CXX" in recipe.build.env:
                    env["CMAKE_CXX_COMPILER"] = recipe.build.env["CXX"]

            # App-specific prep hooks via recipe id in extras
            app_id = ctx.app_id
            system = recipe.build.system

            # busybox: need defconfig first
            if app_id.endswith("/busybox"):
                proc = _run(
                    ["make", "defconfig", f"CC={env['CC']}", f"HOSTCC={env['CC']}"],
                    cwd=build_root,
                    env=env,
                    timeout=300,
                    log_path=log,
                )
                if proc.returncode != 0:
                    return StageResult(self.name, StageStatus.FAILED, f"busybox defconfig: {proc.stderr[-400:]}")

            if system == "configure":
                err = _ensure_configure(build_root, env, log)
                if err:
                    return StageResult(self.name, StageStatus.FAILED, err)
                # Prefer clang/gcc via env; some projects want CC= explicitly in configure
                conf_env = dict(env)
                args = _expand(["./configure", *build_args], conf_env)
                ctx.extras["effective_configure_args"] = args
                proc = _run(args, cwd=build_root, env=conf_env, timeout=900, log_path=log)
                if proc.returncode != 0:
                    return StageResult(self.name, StageStatus.FAILED, f"configure failed: {proc.stderr[-500:]}")
                proc = _run(["make", f"-j{_jobs()}"], cwd=build_root, env=env, timeout=7200, log_path=log)
                if proc.returncode != 0:
                    return StageResult(self.name, StageStatus.FAILED, f"make failed: {proc.stderr[-500:]}")

            elif system == "make":
                args = _expand(
                    [
                        "make",
                        f"-j{_jobs()}",
                        *build_args,
                        f"CC={env['CC']}",
                        f"CXX={env['CXX']}",
                        f"CFLAGS={env['CFLAGS']}",
                        f"CXXFLAGS={env['CXXFLAGS']}",
                    ],
                    env,
                )
                proc = _run(args, cwd=build_root, env=env, timeout=7200, log_path=log)
                if proc.returncode != 0:
                    return StageResult(self.name, StageStatus.FAILED, f"make failed: {proc.stderr[-500:]}")

            elif system == "cmake":
                bdir = build_root / "build"
                cmake_args = [
                    "cmake",
                    "-S",
                    str(build_root),
                    "-B",
                    str(bdir),
                    f"-DCMAKE_C_COMPILER={env['CC']}",
                    f"-DCMAKE_CXX_COMPILER={env['CXX']}",
                    f"-DCMAKE_C_FLAGS={env['CFLAGS']}",
                    f"-DCMAKE_CXX_FLAGS={env['CXXFLAGS']}",
                    "-DCMAKE_BUILD_TYPE=Release",
                    *_expand(build_args, env),
                ]
                prefix = ctx.extras.get("stack_prefix")
                if isinstance(prefix, str) and prefix and not any(
                    str(a).startswith("-DCMAKE_INSTALL_PREFIX=") for a in cmake_args
                ):
                    cmake_args.append(f"-DCMAKE_INSTALL_PREFIX={prefix}")
                proc = _run(cmake_args, cwd=build_root, env=env, timeout=900, log_path=log)
                if proc.returncode != 0:
                    return StageResult(
                        self.name, StageStatus.FAILED, f"cmake configure failed: {proc.stderr[-500:]}"
                    )
                proc = _run(
                    ["cmake", "--build", str(bdir), "-j", _jobs()],
                    cwd=build_root,
                    env=env,
                    timeout=7200,
                    log_path=log,
                )
                if proc.returncode != 0:
                    return StageResult(self.name, StageStatus.FAILED, f"cmake build failed: {proc.stderr[-500:]}")
                # Keep tree root as cwd so recipes can use ./build/...
                ctx.extras["build_src"] = str(build_root)
                env["PATH"] = f"{bdir}:{bdir / 'bin'}:{env.get('PATH', os.environ.get('PATH', ''))}"
                ctx.extras["run_env"] = env

            elif system == "meson":
                missing = _missing_meson_tools(env)
                if missing:
                    return StageResult(self.name, StageStatus.FAILED, missing)
                # Stack overrides may carry configure-style args, so only recipe args apply.
                meson_args = _expand([*recipe.build.args, *_platform_args(recipe)], env)
                proc = _run(
                    ["meson", "setup", "build", "--buildtype=release", *meson_args],
                    cwd=build_root,
                    env=env,
                    timeout=900,
                    log_path=log,
                )
                if proc.returncode != 0:
                    return StageResult(
                        self.name, StageStatus.FAILED, f"meson setup failed: {_meson_setup_error(proc)}"
                    )
                proc = _run(
                    [
                        "meson",
                        "compile",
                        "-C",
                        "build",
                        "-j",
                        _jobs(),
                        *_for_host(recipe.build.platform_targets),
                    ],
                    cwd=build_root,
                    env=env,
                    timeout=7200,
                    log_path=log,
                )
                if proc.returncode != 0:
                    return StageResult(
                        self.name, StageStatus.FAILED, f"meson compile failed: {_meson_compile_error(proc)}"
                    )

            elif system == "custom":
                override_cmds = ctx.extras.get("build_commands_override")
                commands: list[list[str]]
                if isinstance(override_cmds, list) and override_cmds:
                    commands = [[str(x) for x in cmd] for cmd in override_cmds if isinstance(cmd, list)]
                else:
                    commands = list(recipe.build.commands)
                for cmd in commands:
                    args = _expand(cmd, env)
                    proc = _run(args, cwd=build_root, env=env, timeout=7200, log_path=log)
                    if proc.returncode != 0:
                        return StageResult(
                            self.name,
                            StageStatus.FAILED,
                            f"custom build failed ({args[0]}): {proc.stderr[-500:]}",
                        )
            else:
                return StageResult(self.name, StageStatus.FAILED, f"unknown build system: {system}")

            return StageResult(
                name=self.name,
                status=StageStatus.OK,
                detail=f"{system} OK @ {build_root}",
                artifacts={"build_src": str(ctx.extras["build_src"])},
            )
        except subprocess.TimeoutExpired:
            return StageResult(self.name, StageStatus.FAILED, "build timed out")
        except OSError as exc:
            return StageResult(self.name, StageStatus.FAILED, str(exc))


def _nix_store_package(path: str) -> Path | None:
    """Return ``/nix/store/<pkg>`` for a path inside the Nix store."""
    parts = Path(path).parts
    if len(parts) >= 4 and parts[1] == "nix" and parts[2] == "store":
        package = Path("/nix/store") / parts[3]
        if package.exists():
            return package
    return None


def _nix_pcre2_lib_dirs(cc: str) -> list[str]:
    """Return pcre2 lib dirs from the Nix compiler closure.

    Queries ``nix-store -qR`` for the compiler package. Does not walk the
    whole store, and does not mix unrelated pcre2 builds onto the loader path.
    """
    package = _nix_store_package(cc)
    if package is None:
        return []
    nix_store = shutil.which("nix-store")
    if not nix_store:
        return []
    try:
        proc = subprocess.run(
            [nix_store, "-qR", str(package)],
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    found: list[str] = []
    for line in proc.stdout.splitlines():
        lib = Path(line.strip()) / "lib" / "libpcre2-8.so.0"
        if lib.is_file():
            directory = str(lib.parent)
            if directory not in found:
                found.append(directory)
    return found


def _host_system_lib_dirs() -> list[str]:
    """Host multiarch and default lib dirs, used when Nix pcre2 is absent."""
    machine = platform.machine()
    multiarch = f"/lib/{machine}-linux-gnu"
    candidates = [
        "/lib",
        "/usr/lib",
        multiarch,
        f"/usr{multiarch}",
    ]
    return [d for d in candidates if Path(d).is_dir()]


def _run_env(ctx: JobContext) -> dict[str, str]:
    env = _apply_stack_prefix_env(
        _with_tool_path(dict(ctx.compiler.env_map()), meson=_uses_meson(ctx)), ctx
    )
    runtime = ctx.extras.get("stack_prefix_runtime_env")
    if isinstance(runtime, dict):
        env = _merge_env_overlay(env, runtime)
    extra = ctx.extras.get("run_env")
    if isinstance(extra, dict):
        env.update({str(k): str(v) for k, v in extra.items()})
    build_src = Path(str(ctx.extras["build_src"]))
    path_bits = [
        str(build_src),
        str(build_src / "build"),
        str(build_src / "build" / "bin"),
        str(build_src / "src"),
        str(build_src / "apps"),
        env.get("PATH", os.environ.get("PATH", "")),
    ]
    env["PATH"] = ":".join(path_bits)

    # Prepend shared-library directories to LD_LIBRARY_PATH so test binaries
    # can resolve runtime dependencies (e.g. libpcre2-8.so from nix or host).
    # Mirrors how _with_tool_path extends PATH for tools.
    lib_dirs: list[str] = []
    if build_src.is_dir():
        for so in sorted(build_src.rglob("*.so*")):
            d = str(so.parent)
            if d not in lib_dirs:
                lib_dirs.append(d)
    # Nix-linked findutils/tar need the Nix pcre2 lib. Host multiarch dirs
    # mixed onto that loader path can abort the process, so use host dirs
    # only when no Nix pcre2 lib is visible. Issue #29.
    nix_pcre2_dirs = _nix_pcre2_lib_dirs(ctx.compiler.cc)
    runtime_dirs = nix_pcre2_dirs if nix_pcre2_dirs else _host_system_lib_dirs()
    for d in runtime_dirs:
        if d not in lib_dirs:
            lib_dirs.append(d)
    for d in lib_dirs:
        _prepend_path_var(env, "LD_LIBRARY_PATH", d)
    return env


class InstallStage(Stage):
    """Install a built component into StackFarm's isolated prefix (opt-in via extras)."""

    name = "install"

    def run(self, ctx: JobContext) -> StageResult:
        if not ctx.extras.get("stack_install"):
            return StageResult(self.name, StageStatus.SKIPPED, "stack_install not requested")
        prefix_raw = ctx.extras.get("stack_prefix")
        if not isinstance(prefix_raw, str) or not prefix_raw:
            return StageResult(self.name, StageStatus.FAILED, "stack_prefix missing for install")
        prefix = Path(prefix_raw)
        prefix.mkdir(parents=True, exist_ok=True)
        recipe: Recipe = ctx.extras["recipe"]  # type: ignore[assignment]
        build_root = Path(str(ctx.extras.get("build_src") or ctx.extras["build_dir"]))
        env = _apply_stack_prefix_env(
            _with_tool_path(dict(ctx.compiler.env_map()), meson=_uses_meson(ctx)), ctx
        )
        log = Path(ctx.result_dir) / "logs" / "install.log"
        system = recipe.build.system
        try:
            if system == "configure" or system == "make":
                proc = _run(
                    ["make", "install", f"prefix={prefix}"],
                    cwd=build_root,
                    env=env,
                    timeout=1800,
                    log_path=log,
                )
                if proc.returncode != 0:
                    # Some trees use DESTDIR-style; retry with PREFIX=
                    proc = _run(
                        ["make", "install", f"PREFIX={prefix}"],
                        cwd=build_root,
                        env=env,
                        timeout=1800,
                        log_path=log,
                    )
                if proc.returncode != 0:
                    return StageResult(
                        self.name,
                        StageStatus.FAILED,
                        f"make install failed: {proc.stderr[-500:]}",
                    )
            elif system == "cmake":
                bdir = build_root / "build"
                proc = _run(
                    ["cmake", "--install", str(bdir), "--prefix", str(prefix)],
                    cwd=build_root,
                    env=env,
                    timeout=1800,
                    log_path=log,
                )
                if proc.returncode != 0:
                    return StageResult(
                        self.name,
                        StageStatus.FAILED,
                        f"cmake --install failed: {proc.stderr[-500:]}",
                    )
            elif system == "meson":
                proc = _run(
                    ["meson", "install", "-C", "build", "--destdir", str(prefix)],
                    cwd=build_root,
                    env=env,
                    timeout=1800,
                    log_path=log,
                )
                if proc.returncode != 0:
                    return StageResult(
                        self.name,
                        StageStatus.FAILED,
                        f"meson install failed: {proc.stderr[-500:]}",
                    )
            elif system == "custom":
                # OpenSSL and similar: prefer install_sw (libs/headers) then install.
                install_override = ctx.extras.get("stack_install_commands")
                candidates: list[list[str]]
                if isinstance(install_override, list) and install_override:
                    candidates = [[str(x) for x in cmd] for cmd in install_override if isinstance(cmd, list)]
                else:
                    candidates = [
                        ["make", "install_sw"],
                        ["make", "install"],
                    ]
                proc = None
                for cmd in candidates:
                    proc = _run(cmd, cwd=build_root, env=env, timeout=1800, log_path=log)
                    if proc.returncode == 0:
                        break
                if proc is None or proc.returncode != 0:
                    detail = proc.stderr[-500:] if proc else "no install command"
                    return StageResult(
                        self.name,
                        StageStatus.FAILED,
                        f"custom install failed: {detail}",
                    )
            else:
                return StageResult(
                    self.name,
                    StageStatus.FAILED,
                    f"install not supported for build system {system!r}",
                )
            ctx.extras["installed_prefix"] = str(prefix)
            return StageResult(
                self.name,
                StageStatus.OK,
                f"installed → {prefix}",
                artifacts={"prefix": str(prefix)},
            )
        except subprocess.TimeoutExpired:
            return StageResult(self.name, StageStatus.FAILED, "install timed out")
        except OSError as exc:
            return StageResult(self.name, StageStatus.FAILED, str(exc))


def _try_commands(commands: list[list[str]], cwd: Path, env: dict[str, str], timeout: int, log: Path):
    last = None
    for args in commands:
        last = _run(args, cwd=cwd, env=env, timeout=timeout, log_path=log)
        if last.returncode == 0:
            return last, args
    return last, commands[-1] if commands else []


class TestStage(Stage):
    name = "test"

    def run(self, ctx: JobContext) -> StageResult:
        if ctx.extras.get("skip_test"):
            return StageResult(self.name, StageStatus.SKIPPED, "skip_test")
        recipe: Recipe = ctx.extras["recipe"]  # type: ignore[assignment]
        if recipe.test is None or not recipe.test.command:
            return StageResult(self.name, StageStatus.SKIPPED, "no test command")
        build_src = Path(str(ctx.extras["build_src"]))
        env = _run_env(ctx)
        env.update(recipe.test.env)
        timeout = recipe.test.timeout_sec or 1800
        primary = _expand(recipe.test.command, env)
        # Fallbacks: same command under build/ only when that path exists
        candidates = [primary]
        if primary and primary[0].startswith("./") and not primary[0].startswith("./build"):
            for alt in (
                primary[0].replace("./", "./build/", 1),
                f"./build/{primary[0][2:]}",
            ):
                if (build_src / alt[2:]).exists():
                    candidates.append([alt, *primary[1:]])
        log = Path(ctx.result_dir) / "logs" / "test.log"
        if log.exists():
            log.unlink()
        try:
            proc, used = _try_commands(candidates, build_src, env, timeout, log)
            assert proc is not None
            if proc.returncode != 0:
                # soft-pass option for catalog: if binary missing, skip rather than fail whole farm
                if ctx.extras.get("soft_test") and (
                    "No such file" in (proc.stderr + proc.stdout) or proc.returncode == 127
                ):
                    return StageResult(self.name, StageStatus.SKIPPED, f"soft skip: {' '.join(used)}")
                return StageResult(
                    self.name,
                    StageStatus.FAILED,
                    f"test failed: {proc.stderr[-500:] or proc.stdout[-500:]}",
                )
            return StageResult(self.name, StageStatus.OK, detail=" ".join(used))
        except subprocess.TimeoutExpired:
            return StageResult(self.name, StageStatus.FAILED, "test timed out")


class PerfStage(Stage):
    name = "perf"

    def run(self, ctx: JobContext) -> StageResult:
        if ctx.extras.get("skip_perf"):
            return StageResult(self.name, StageStatus.SKIPPED, "skip_perf")
        if not ctx.csperf.enabled:
            return StageResult(self.name, StageStatus.SKIPPED, "csperf disabled")

        build_src = Path(str(ctx.extras["build_src"]))
        out_json = Path(ctx.result_dir) / ctx.csperf.output_name
        workload = list(ctx.csperf.workload)
        if not workload:
            return StageResult(self.name, StageStatus.SKIPPED, "no workload")

        env = _run_env(ctx)
        repeats = max(1, ctx.csperf.repeat_runs)
        warmup = max(0, ctx.csperf.warmup_runs)
        samples: list[float] = []
        log = Path(ctx.result_dir) / "logs" / "perf.log"
        if log.exists():
            log.unlink()

        candidates = [workload]
        if workload and workload[0].startswith("./") and not workload[0].startswith("./build"):
            candidates.append([workload[0].replace("./", "./build/", 1), *workload[1:]])

        try:
            # resolve which workload works
            probe, used = _try_commands(candidates, build_src, env, 120, log)
            if probe is None or probe.returncode != 0:
                if ctx.extras.get("soft_perf"):
                    return StageResult(self.name, StageStatus.SKIPPED, "soft skip perf (binary missing)")
                return StageResult(
                    self.name,
                    StageStatus.FAILED,
                    f"workload missing/failed: {(probe.stderr if probe else '')[-300:]}",
                )
            workload = used

            for _ in range(warmup):
                proc = _run(workload, cwd=build_src, env=env, timeout=600, log_path=log)
                if proc.returncode != 0:
                    return StageResult(
                        self.name,
                        StageStatus.FAILED,
                        f"warmup failed: {proc.stderr[-300:] or proc.stdout[-300:]}",
                    )
            for _ in range(repeats):
                t0 = time.perf_counter()
                proc = _run(workload, cwd=build_src, env=env, timeout=600, log_path=log)
                dt = time.perf_counter() - t0
                if proc.returncode != 0:
                    return StageResult(
                        self.name,
                        StageStatus.FAILED,
                        f"workload failed: {proc.stderr[-300:] or proc.stdout[-300:]}",
                    )
                samples.append(dt)
        except subprocess.TimeoutExpired:
            return StageResult(self.name, StageStatus.FAILED, "perf timed out")

        samples_sorted = sorted(samples)
        mid = samples_sorted[len(samples_sorted) // 2]
        native_path = Path(ctx.result_dir) / "csperf-native.json"
        csperf_bin = shutil.which(ctx.csperf.binary)
        used_csperf = False
        if csperf_bin:
            cmd = build_csperf_argv(ctx.csperf, output=str(native_path))
            native_log = Path(ctx.result_dir) / "logs" / "csperf.log"
            try:
                native = _run(cmd, cwd=build_src, env=env, timeout=600, log_path=native_log)
                used_csperf = native.returncode == 0 and native_path.is_file()
            except (OSError, subprocess.TimeoutExpired):
                used_csperf = False

        payload = {
            "tool": "csperf" if used_csperf else "csfarm",
            "mode": "csperf" if used_csperf else "timed_workload",
            "method": "csperf" if used_csperf else "wall_clock",
            "hardware_counters": bool(used_csperf),
            "backend": ctx.csperf.backend,
            "workload": workload,
            "warmup_runs": warmup,
            "repeat_runs": repeats,
            "samples_sec": samples,
            "median_sec": mid,
            "min_sec": samples_sorted[0],
            "max_sec": samples_sorted[-1],
            "compiler": ctx.compiler.env_map(),
            "app_id": ctx.app_id,
            "version": ctx.version,
            "toolchain_id": ctx.toolchain_id,
            "runner": ctx.extras.get("runner", "host"),
            "isa": ctx.extras.get("isa"),
            "emulated": bool(ctx.extras.get("emulated", False)),
        }
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

        ctx.extras["csperf_command"] = workload
        ctx.extras["perf_json"] = str(out_json)
        detail = f"median={mid:.4f}s n={repeats} method={payload['method']} → {out_json}"
        return StageResult(
            self.name,
            StageStatus.OK,
            detail=detail,
            artifacts={"csperf.json": str(out_json)},
        )


def default_run_pipeline() -> Pipeline:
    return Pipeline(
        [
            ResolveFlagsStage(),
            FetchStage(),
            BuildStage(),
            TestStage(),
            PerfStage(),
        ]
    )


def stack_component_pipeline(*, install: bool) -> Pipeline:
    """StackFarm component pipeline: optional install into isolated prefix; no parallel."""
    stages: list[Stage] = [ResolveFlagsStage(), FetchStage(), BuildStage()]
    if install:
        stages.append(InstallStage())
    stages.extend([TestStage(), PerfStage()])
    return Pipeline(stages)
