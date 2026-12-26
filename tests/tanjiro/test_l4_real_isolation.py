import pathlib
import sys

sys_path = str(pathlib.Path(__file__).resolve().parents[2])
sys.path.insert(0, sys_path)
REPO_ROOT = pathlib.Path(sys_path)
from csfarm.resolve import FarmSession


def test_run_isolation(tmp_path):
    """Two runs with explicit distinct dirs cannot see each other's artifacts.

    Default FarmSession.run() (no explicit build_dir/result_dir) shares
    results/run/... and work/... across calls; isolation is opt-in via
    caller-supplied paths. This test proves the isolation mechanism works
    when the caller provides distinct per-run directories.
    """
    cfg = REPO_ROOT / "configs" / "default.yaml"
    session = FarmSession(REPO_ROOT, cfg)

    run1_dir = tmp_path / "run1"
    run2_dir = tmp_path / "run2"

    job1 = session.run(
        "database/sqlite@3.53",
        preset_name="baseline",
        build_dir=run1_dir / "build",
        result_dir=run1_dir / "result",
        skip_test=True,
        skip_perf=True,
    )
    assert job1.ok
    assert job1.status == "ok"
    assert (run1_dir / "result" / "run.json").exists()
    (run1_dir / "result" / "run1-marker.txt").write_text("run1", encoding="utf-8")

    job2 = session.run(
        "database/sqlite@3.53",
        preset_name="baseline",
        build_dir=run2_dir / "build",
        result_dir=run2_dir / "result",
        skip_test=True,
        skip_perf=True,
    )
    assert job2.ok
    assert job2.status == "ok"
    assert (run2_dir / "result" / "run.json").exists()

    assert str(run1_dir) != str(run2_dir)
    assert not (run2_dir / "result" / "run1-marker.txt").exists()


def test_default_run_shares_result_dir():
    """Default run() without explicit paths reuses the same result_dir.

    This documents current behavior: two default-config runs write to the
    same results/run/.../host directory. Default isolation is a known
    limitation tracked separately; it is intentionally NOT changed here
    to avoid altering the farm layout.
    """
    cfg = REPO_ROOT / "configs" / "default.yaml"
    session = FarmSession(REPO_ROOT, cfg)

    job1 = session.run(
        "database/sqlite@3.53",
        preset_name="baseline",
        skip_test=True,
        skip_perf=True,
    )
    assert job1.ok

    job2 = session.run(
        "database/sqlite@3.53",
        preset_name="baseline",
        skip_test=True,
        skip_perf=True,
    )
    assert job2.ok

    assert job1.result_dir == job2.result_dir
