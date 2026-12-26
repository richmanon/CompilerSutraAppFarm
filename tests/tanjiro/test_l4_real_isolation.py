import pathlib
import shutil
import sys

sys_path = str(pathlib.Path(__file__).resolve().parents[2])
sys.path.insert(0, sys_path)
REPO_ROOT = pathlib.Path(sys_path)
from csfarm.resolve import FarmSession


def test_run_isolation(tmp_path):
    cfg = tmp_path / "farm.yaml"
    shutil.copy(REPO_ROOT / "configs" / "default.yaml", cfg)
    text = cfg.read_text().replace(
        "results_root: results", f"results_root: {tmp_path / 'results'}"
    ).replace("work_root: work", f"work_root: {tmp_path / 'work'}")
    cfg.write_text(text)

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
