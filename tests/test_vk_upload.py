"""Загрузка файла в VK: то же тело, что у requests(files=…), но без чтения файла в память."""

import http.server
import threading
import tracemalloc

import pytest
import requests

import scheduler
import vk


@pytest.fixture
def server():
    got = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            left, body = int(self.headers["Content-Length"]), b""
            while left:
                chunk = self.rfile.read(min(left, 1 << 20))
                left -= len(chunk)
                body = body + chunk if len(body) < 1 << 20 else body
            got.append((dict(self.headers), body))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/", got
    srv.shutdown()


@pytest.mark.parametrize("name", ["v.mp4", "ролик «1».mp4", 'a"b.mp4'])
@pytest.mark.parametrize("size", [0, 10, 200_000])
def test_body_is_the_same_as_requests_builds(server, tmp_path, name, size):
    url, got = server
    path = tmp_path / "f.bin"
    path.write_bytes(bytes(range(256)) * (size // 256) + b"x" * (size % 256))
    with open(path, "rb") as f:
        form = vk.FileForm("video_file", f, name, boundary="BB")
        requests.post(url, data=form, headers={"Content-Type": form.content_type}, timeout=10)
    with open(path, "rb") as f:
        usual = requests.Request("POST", url, files={"video_file": (name, f)}).prepare()
    boundary = usual.headers["Content-Type"].split("boundary=")[1].encode()
    headers, body = got[0]
    assert body == usual.body.replace(boundary, b"BB")
    assert headers["Content-Length"] == str(len(body)) and "Transfer-Encoding" not in headers


def test_big_file_is_not_read_into_memory(server, tmp_path):
    url, _ = server
    path = tmp_path / "big.mp4"
    with open(path, "wb") as f:
        f.truncate(60 * 1024 * 1024)
    with open(path, "rb") as f:
        form = vk.FileForm("video_file", f, "big.mp4")
        tracemalloc.start()
        try:
            requests.post(url, data=form, headers={"Content-Type": form.content_type}, timeout=60)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
    assert peak < 15 * 1024 * 1024


def test_upload_to_vk_streams_file(monkeypatch, tmp_path):
    path = tmp_path / "v.mp4"
    path.write_bytes(b"video")
    sent = []

    class Resp:
        text = "ok"

        def raise_for_status(self):
            pass

        def json(self):
            return {"response": {"video_id": 1, "owner_id": -5, "upload_url": "http://upload", "post_id": 1}}

    def post(url, data=None, **kw):
        sent.append((url, b"".join(data) if isinstance(data, vk.FileForm) else data, kw))
        return Resp()
    monkeypatch.setattr(vk.requests, "post", post)
    vk.upload_to_vk("t", 5, str(path), "n", "d")
    url, body, kw = sent[1]
    assert url == "http://upload" and b"video" in body and b'filename="v.mp4"' in body
    assert kw["headers"]["Content-Type"].startswith("multipart/form-data; boundary=")


def test_release_memory_is_safe_everywhere(monkeypatch):
    scheduler._release_memory()
    monkeypatch.setattr(scheduler, "_libc", None)
    scheduler._release_memory()
