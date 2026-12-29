import os
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
from tanjiro.runner import run_cli


def test_invalid_executable():
    r = run_cli(["/definitely/missing"])
    assert r["exit_code"] is None or r["exit_code"] != 0
    assert r["status"] in ("failed","timeout")

def test_nonzero_exit():
    r = run_cli([sys.executable, "-c", "import sys; sys.exit(3)"])
    assert r["exit_code"] == 3
    assert r["status"] == "failed"

def test_timeout():
    r = run_cli([sys.executable, "-c", "import time; time.sleep(10)"], timeout=1)
    assert r["status"] == "timeout"

def test_timeout_captures_partial_stdout():
    """Timeout result must preserve partial stdout printed before the timeout."""
    r = run_cli([sys.executable, "-u", "-c", "print('partial stdout', flush=True); import time; time.sleep(10)"], timeout=1)
    assert r["status"] == "timeout"
    assert "partial stdout" in r["stdout"]

def test_timeout_captures_partial_stderr():
    """Timeout result must preserve partial stderr printed before the timeout."""
    r = run_cli([sys.executable, "-u", "-c", "import sys; print('partial stderr', file=sys.stderr, flush=True); import time; time.sleep(10)"], timeout=1)
    assert r["status"] == "timeout"
    assert "partial stderr" in r["stderr"]

def test_timeout_exit_code_is_none():
    """Timeout result must keep exit_code None (preserves main's classification)."""
    r = run_cli([sys.executable, "-c", "import time; time.sleep(10)"], timeout=1)
    assert r["status"] == "timeout"
    assert r["exit_code"] is None

def test_missing_output():
    r = run_cli([sys.executable, "-c", "print('nope')"])
    assert "expected" not in r["stdout"]

def test_invalid_cwd():
    r = run_cli([sys.executable, "-c", "print('ok')"], cwd="/definitely/missing/cwd")
    assert r["status"] == "failed"
    assert r["exit_code"] is None

def test_timeout_kills_child_process(tmp_path):
    """When a command spawns a child that sleeps, the child is killed on timeout."""
    child_script = tmp_path / "sleep_child.py"
    child_script.write_text("import time; time.sleep(60)\n")
    marker = tmp_path / "child_pid.txt"
    parent_code = (
        f"import subprocess, time, sys\n"
        f"child = subprocess.Popen([sys.executable, {str(child_script)!r}])\n"
        f"open({str(marker)!r}, 'w').write(str(child.pid))\n"
        f"time.sleep(60)\n"
    )
    r = run_cli([sys.executable, "-c", parent_code], timeout=1)
    assert r["status"] == "timeout"
    time.sleep(0.5)
    assert marker.exists(), "child PID marker was never written"
    child_pid = int(marker.read_text().strip())
    try:
        os.kill(child_pid, 0)
        raise AssertionError(f"child process {child_pid} survived timeout")
    except ProcessLookupError:
        pass  # Good — child was killed

def test_timeout_kills_grandchild_process(tmp_path):
    """When a command spawns a child that spawns a grandchild, all are killed on timeout."""
    gc_script = tmp_path / "sleep_gc.py"
    gc_script.write_text("import time; time.sleep(60)\n")
    child_script = tmp_path / "spawn_gc.py"
    marker = tmp_path / "grandchild_pid.txt"
    child_script.write_text(
        f"import subprocess, time, sys\n"
        f"gc = subprocess.Popen([sys.executable, {str(gc_script)!r}])\n"
        f"open({str(marker)!r}, 'w').write(str(gc.pid))\n"
        f"time.sleep(60)\n"
    )
    r = run_cli([sys.executable, str(child_script)], timeout=1)
    assert r["status"] == "timeout"
    time.sleep(0.5)
    assert marker.exists(), "grandchild PID marker was never written"
    gc_pid = int(marker.read_text().strip())
    try:
        os.kill(gc_pid, 0)
        raise AssertionError(f"grandchild process {gc_pid} survived timeout")
    except ProcessLookupError:
        pass  # Good — grandchild was killed


def test_env_inherited_by_default():
    """Default env=None inherits the parent environment (e.g. PATH)."""
    r = run_cli([sys.executable, "-c", "import os; print(os.environ.get('PATH', ''))"])
    assert r["status"] == "ok"
    assert r["stdout"].strip() != ""


def test_env_overlay_adds_variable():
    """env overlay adds a new variable visible to the child process."""
    r = run_cli(
        [sys.executable, "-c", "import os; print(os.environ.get('TANJIRO_TEST_VAR', 'MISSING'))"],
        env={"TANJIRO_TEST_VAR": "hello"},
    )
    assert r["status"] == "ok"
    assert r["stdout"].strip() == "hello"


def test_env_overlay_overrides_parent():
    """env overlay overrides matching parent environment variables."""
    r = run_cli(
        [sys.executable, "-c", "import os; print(os.environ.get('PATH', ''))"],
        env={"PATH": "/custom/override/path"},
    )
    assert r["status"] == "ok"
    assert r["stdout"].strip() == "/custom/override/path"


def test_env_none_preserves_inheritance():
    """env=None explicitly preserves parent environment inheritance."""
    r = run_cli(
        [sys.executable, "-c", "import os; print(os.environ.get('PATH', ''))"],
        env=None,
    )
    assert r["status"] == "ok"
    assert r["stdout"].strip() != ""


def test_env_does_not_leak_parent_variables():
    """Isolated env does not leak unrelated parent environment values."""
    os.environ["TANJIRO_PARENT_ONLY"] = "secret_value"
    try:
        r = run_cli(
            [sys.executable, "-c", "import os; print(os.environ.get('TANJIRO_PARENT_ONLY', 'MISSING'))"],
            env={"OTHER_VAR": "val"},
        )
        assert r["status"] == "ok"
        assert r["stdout"].strip() == "MISSING"
    finally:
        del os.environ["TANJIRO_PARENT_ONLY"]
