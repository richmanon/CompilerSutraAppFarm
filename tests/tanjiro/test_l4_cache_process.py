import pathlib
import sys

sys_path = str(pathlib.Path(__file__).resolve().parents[2])
sys.path.insert(0, sys_path)
from tanjiro.cache import FetchCache


def _worker(cache_root, src_path, url, result_queue):
    from pathlib import Path

    cache = FetchCache(Path(cache_root))
    p = cache.fetch(url)
    result_queue.put((p.read_bytes(), str(p)))


def test_cache_concurrent_fetch_multiple_processes(tmp_path):
    import multiprocessing

    src = tmp_path / "source.txt"
    src.write_bytes(b"process concurrent data")
    url = src.as_uri()
    cache_root = tmp_path / "cache"
    q = multiprocessing.Queue()
    procs = []
    for _ in range(4):
        p = multiprocessing.Process(target=_worker, args=(str(cache_root), str(src), url, q))
        procs.append(p)
        p.start()
    for p in procs:
        p.join(timeout=30)
    results = [q.get(timeout=5) for _ in procs]
    assert all(r[0] == b"process concurrent data" for r in results)
    assert len({r[1] for r in results}) == 1
