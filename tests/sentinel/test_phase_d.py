import pathlib
import sys

import pytest

sys_path = str(pathlib.Path(__file__).resolve().parents[2])
sys.path.insert(0, sys_path)
from sentinel.assertions import assert_exit
from sentinel.executor import execute
from sentinel.planner import Plan


def test_cli_list():
    import sys as _sys
    plan = Plan("cli-list", "cli", [_sys.executable, "-m", "csfarm.cli", "list"], 0)
    res = execute(plan)
    assert assert_exit(res, 0)
    assert "App registry" in res["stdout"]


def test_cli_toolchains():
    import sys as _sys
    plan = Plan("cli-toolchains", "cli", [_sys.executable, "-m", "csfarm.cli", "toolchains"], 0)
    res = execute(plan)
    assert assert_exit(res, 0)


def test_invalid_command():
    import sys as _sys
    plan = Plan("cli-invalid", "cli", [_sys.executable, "-m", "csfarm.cli", "nope"], 1)
    res = execute(plan)
    assert res["exit_code"] != 0


def test_appfarm_plan():
    import sys as _sys
    plan = Plan(
        "appfarm-plan",
        "appfarm",
        [_sys.executable, "-m", "csfarm.cli", "plan", "database/sqlite@3.53", "--flags", "baseline"],
        0,
    )
    res = execute(plan)
    assert assert_exit(res, 0)
    assert "result_dir" in res["stdout"]
    assert "resolve_flags" in res["stdout"]


@pytest.mark.integration
def test_appfarm_run():
    import sys as _sys
    plan = Plan(
        "appfarm-run",
        "appfarm",
        [_sys.executable, "-m", "csfarm.cli", "run", "database/sqlite@3.53", "--flags", "baseline", "--skip-test", "--skip-perf"],
        0,
        timeout=180,
    )
    res = execute(plan)
    assert assert_exit(res, 0)
    assert "result_dir" in res["stdout"]
    assert "fetch" in res["stdout"]
    assert "build" in res["stdout"]
