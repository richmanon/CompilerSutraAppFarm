import http.server
import pathlib
import sys
import threading

sys_path = str(pathlib.Path(__file__).resolve().parents[2])
sys.path.insert(0, sys_path)
from tanjiro.cache import FetchCache


def test_cache_real_http_download_and_reuse(tmp_path):
    data = b"real download payload"
    src_dir = tmp_path / "serve"
    src_dir.mkdir()
    (src_dir / "file.bin").write_bytes(data)

    from functools import partial

    handler = partial(http.server.SimpleHTTPRequestHandler, directory=str(src_dir))
    httpd = http.server.HTTPServer(("127.0.0.1", 0), handler)
    port = httpd.server_port
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{port}/file.bin"
        cache = FetchCache(tmp_path / "cache")
        p1 = cache.fetch(url)
        assert p1.read_bytes() == data
        p2 = cache.fetch(url)
        assert p1 == p2
        # Tamper and verify re-download restores the payload.
        p2.write_bytes(b"tampered")
        p3 = cache.fetch(url)
        assert p3.read_bytes() == data
    finally:
        httpd.shutdown()
        httpd.server_close()
