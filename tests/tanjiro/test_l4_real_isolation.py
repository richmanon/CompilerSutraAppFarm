import pathlib
import sys

sys_path = str(pathlib.Path(__file__).resolve().parents[2])
sys.path.insert(0, sys_path)
REPO_ROOT = pathlib.Path(sys_path)
from csfarm.resolve import FarmSession


def test_explicit_dir_isolation(tmp_path):
    """Explicit per-run build_dir/result_dir isolate run artifacts.

    FarmSession.run() honors caller-supplied build_dir and result_dir. Two
    runs with distinct explicit directories cannot see each other's artifacts.
    This is the isolation mechanism available to callers today.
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

    Two default-config runs write to the same results/run/.../host
    directory, so a marker written in run 1 IS visible in run 2. Default
    isolation is a known limitation intentionally left unchanged to avoid
    altering the farm layout.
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
    (pathlib.Path(job1.result_dir) / "default-shared-marker.txt").write_text(
        "run1", encoding="utf-8"
    )
    assert (pathlib.Path(job2.result_dir) / "default-shared-marker.txt").exists()
