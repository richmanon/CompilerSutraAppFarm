import contextlib
import os
import signal
import subprocess
import tempfile
import time
import uuid
from pathlib import Path


def _decode(value):
    """Normalize bytes/None to str."""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _truncate(text, max_output):
    """Return (truncated_text, was_truncated)."""
    if max_output is None:
        return text, False
    limit = int(max_output)
    if limit < 0:
        limit = 0
    if len(text) <= limit:
        return text, False
    if limit == 0:
        return "", True
    return text[:limit] + "\n... [truncated]", True


def _process_table():
    try:
        proc = subprocess.run(
            ["ps", "-eo", "pid=,ppid="],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    table = {}
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        table.setdefault(ppid, []).append(pid)
    return table


def _descendants(root_pid):
    table = _process_table()
    result = set()
    stack = [root_pid]
    while stack:
        pid = stack.pop()
        for child in table.get(pid, []):
            if child not in result:
                result.add(child)
                stack.append(child)
    return result


def _signal_tree(proc, pids, sig):
    for pid in pids:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, sig)
    if proc.poll() is None:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, sig)


def _merge_output(primary, fallback):
    if not fallback:
        return primary
    if not primary:
        return fallback
    if primary == fallback:
        return primary
    if primary.startswith(fallback) or fallback.startswith(primary):
        return primary if len(primary) >= len(fallback) else fallback
    return primary if len(primary) >= len(fallback) else fallback


def _terminate_and_collect(proc, fallback_stdout="", fallback_stderr="", grace=0.5):
    """Terminate the process tree and return all output collected so far."""
    root = proc.pid
    try:
        pids = _descendants(root) | {root}
    except Exception:
        pids = {root}
    _signal_tree(proc, pids, signal.SIGTERM)

    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            break
        time.sleep(0.02)

    try:
        pids = _descendants(root) | {root}
    except Exception:
        pids = {root}
    _signal_tree(proc, pids, signal.SIGKILL)

    try:
        out, err = proc.communicate(timeout=0.5)
        primary_stdout, primary_stderr = _decode(out), _decode(err)
    except subprocess.TimeoutExpired as exc:
        primary_stdout = _decode(exc.stdout)
        primary_stderr = _decode(exc.stderr)
        try:
            pids = _descendants(root) | {root}
        except Exception:
            pids = {root}
        _signal_tree(proc, pids, signal.SIGKILL)
        try:
            out, err = proc.communicate(timeout=0.5)
            primary_stdout, primary_stderr = _decode(out), _decode(err)
        except Exception:
            pass
    except Exception:
        primary_stdout, primary_stderr = "", ""
    finally:
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()

    return (
        _merge_output(primary_stdout, fallback_stdout),
        _merge_output(primary_stderr, fallback_stderr),
    )


def _default_log_path():
    log_dir = Path(tempfile.gettempdir()) / "tanjiro-logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir / f"run-{time.time_ns()}-{os.getpid()}-{uuid.uuid4().hex[:8]}.log"


def _write_log(log_path, args, cwd, status, exit_code, duration, raw_stdout, raw_stderr,
               stdout_truncated, stderr_truncated, error_msg=""):
    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(
            f"$ {' '.join(args)}\n"
            f"cwd={cwd}\n"
            f"status={status}\n"
            f"exit={exit_code}\n"
            f"duration={round(duration, 3)}s\n"
            f"truncated_stdout={stdout_truncated}\n"
            f"truncated_stderr={stderr_truncated}\n"
        )
        if error_msg:
            fh.write(f"error={error_msg}\n")
        fh.write("\n--- stdout ---\n")
        fh.write(raw_stdout)
        if not raw_stdout.endswith("\n"):
            fh.write("\n")
        fh.write("--- stderr ---\n")
        fh.write(raw_stderr)
        if not raw_stderr.endswith("\n"):
            fh.write("\n")
        fh.write("\n")


def run_cli(args, cwd=None, timeout=30, *, max_output=10000, log_path=None,
            env=None, isolated=False, write_default_log=True):
    """Run a command and capture its result.

    Args:
        args: Command and arguments as a list of strings.
        cwd: Working directory for the command. Defaults to None (inherit caller's cwd).
        timeout: Maximum seconds to wait before terminating. Defaults to 30.
        max_output: Bound in-memory stdout/stderr per stream (chars). Defaults
            to 10000. Values less than 1 cap the returned stream at zero
            characters instead of disabling the limit. Complete output is
            written to the log in full.
        log_path: If set, append complete stdout/stderr to this persistent log.
            If None, a full log is still written under the system temporary
            directory unless ``write_default_log`` is False.
        env: Optional environment. If None (default), the child inherits
            os.environ. If a dict and isolated=False (default), env is overlaid
            on top of os.environ: keys in env override matching parent keys,
            while unrelated parent variables remain present (explicit overlay).
            If a dict and isolated=True, env replaces os.environ entirely: the
            child receives exactly the provided mapping and no unrelated parent
            environment values leak through (true isolation). If isolated=True
            and env is None, the child receives an empty environment.
        isolated: When True and env is a mapping, the child environment is
            exactly env with no inheritance from os.environ. Defaults to False,
            in which case env overlays the parent environment.
        write_default_log: When False and log_path is None, skip the default
            persistent log. Internal callers use this to avoid duplicate logs.
    """
    start = time.time()
    proc = None
    raw_stdout = ""
    raw_stderr = ""
    status = "failed"
    error_msg = ""
    result = {}
    log_error = None

    resolved_log_path = None
    try:
        if log_path is not None:
            resolved_log_path = Path(log_path)
        elif write_default_log:
            resolved_log_path = _default_log_path()
    except OSError as exc:
        log_error = str(exc)

    try:
        if env is None:
            resolved_env = {} if isolated else None
        elif isolated:
            resolved_env = dict(env)
        else:
            resolved_env = {**os.environ, **env}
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
            raw_stdout, raw_stderr = proc.communicate(timeout=timeout)
            status = "ok" if proc.returncode == 0 else "failed"
        except subprocess.TimeoutExpired as exc:
            raw_stdout = _decode(exc.stdout)
            raw_stderr = _decode(exc.stderr)
            raw_stdout, raw_stderr = _terminate_and_collect(
                proc, raw_stdout, raw_stderr
            )
            status = "timeout"
        except BaseException:
            if proc is not None:
                raw_stdout, raw_stderr = _terminate_and_collect(
                    proc, raw_stdout, raw_stderr
                )
            status = "interrupted"
            raise
        except Exception:
            if proc is not None:
                _terminate_and_collect(proc)
            status = "failed"
    except (FileNotFoundError, OSError, ValueError) as exc:
        proc = None
        status = "failed"
        error_msg = str(exc)

    finally:
        duration = time.time() - start
        if proc is None and error_msg:
            raw_stderr = error_msg
        stdout, stdout_truncated = _truncate(raw_stdout, max_output)
        stderr, stderr_truncated = _truncate(raw_stderr, max_output)
        exit_code = None if proc is None or status in ("timeout", "interrupted") else proc.returncode
        result = {
            "args": args,
            "exit_code": exit_code,
            "stdout": stdout,
            "stderr": stderr,
            "duration_sec": round(duration, 3),
            "status": status,
            "stdout_truncated": stdout_truncated,
            "stderr_truncated": stderr_truncated,
            "truncated": stdout_truncated or stderr_truncated,
            "log_path": str(resolved_log_path) if resolved_log_path is not None else None,
        }
        if log_error is not None:
            result["log_error"] = log_error
        if resolved_log_path is not None:
            try:
                _write_log(
                    resolved_log_path,
                    args,
                    cwd,
                    status,
                    exit_code,
                    duration,
                    raw_stdout,
                    raw_stderr,
                    stdout_truncated,
                    stderr_truncated,
                    error_msg,
                )
            except OSError as exc:
                result["log_error"] = str(exc)

    return result