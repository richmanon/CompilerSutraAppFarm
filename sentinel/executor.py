import subprocess
import time


def execute(plan, timeout=30):
    effective_timeout = plan.timeout if plan.timeout is not None else timeout
    start = time.time()
    try:
        p = subprocess.run(plan.command, capture_output=True, text=True, timeout=effective_timeout)
        exit_code = p.returncode
        state = "COMPLETED" if exit_code == plan.expected_exit else "FAILED"
    except subprocess.TimeoutExpired:
        p = None
        exit_code = None
        state = "FAILED"
    except FileNotFoundError:
        p = None
        exit_code = None
        state = "BLOCKED"
    end = time.time()
    return {
        "test_id": plan.test_id,
        "exit_code": exit_code,
        "stdout": "" if p is None else p.stdout,
        "stderr": "" if p is None else p.stderr,
        "duration": round(end - start, 3),
        "state": state,
    }
