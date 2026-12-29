import contextlib
import os
import signal
import subprocess
import time


def _decode(value):
    """Normalize bytes/None from TimeoutExpired to str."""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def run_cli(args, cwd=None, timeout=30, *, env=None):
    """Run a command and capture its result.

    Args:
        args: Command and arguments as a list of strings.
        cwd: Working directory for the command. Defaults to None (inherit caller's cwd).
        timeout: Maximum seconds to wait before terminating. Defaults to 30.
        env: Optional environment overlay. If None (default), the child inherits
            os.environ. If a dict, it overlays on top of os.environ: keys in env
            override matching keys from os.environ. Unrelated parent environment
            values are still present unless explicitly removed from env.
    """
    start = time.time()
    proc = None
    stdout = ""
    stderr = ""
    status = "failed"
    try:
        resolved_env = None if env is None else {**os.environ, **env}
        proc = subprocess.Popen(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=cwd,
            env=resolved_env,
            start_new_session=True,
        )
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
            status = "ok" if proc.returncode == 0 else "failed"
        except subprocess.TimeoutExpired as exc:
            # Capture partial output accumulated before timeout.
            # TimeoutExpired.stdout/stderr are always bytes (even with
            # text=True), so normalize to str.
            stdout = _decode(exc.stdout)
            stderr = _decode(exc.stderr)
            # Graceful termination: SIGTERM to the whole process group.
            with contextlib.suppress(ProcessLookupError, OSError):
                os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                # Force termination: SIGKILL to the process group.
                with contextlib.suppress(ProcessLookupError, OSError):
                    os.killpg(proc.pid, signal.SIGKILL)
                with contextlib.suppress(Exception):
                    proc.communicate()
            status = "timeout"
        except Exception:
            # Unexpected error — kill the tree and reap.
            with contextlib.suppress(ProcessLookupError, OSError):
                os.killpg(proc.pid, signal.SIGKILL)
            with contextlib.suppress(Exception):
                proc.communicate()
            status = "failed"
    except (FileNotFoundError, OSError, ValueError):
        # Missing executable or invalid working directory.
        proc = None
        status = "failed"
    duration = time.time() - start
    return {
        "args": args,
        "exit_code": None if proc is None or status == "timeout" else proc.returncode,
        "stdout": "" if proc is None else stdout,
        "stderr": "" if proc is None else stderr,
        "duration_sec": round(duration, 3),
        "status": status,
    }

