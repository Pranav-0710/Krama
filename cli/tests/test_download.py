"""Tests for downloads that break. A small web server on this computer does the breaking."""

import hashlib
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from krama_cli import engine
from krama_cli.engine import Progress, SetupError, download, duration

DATA = bytes(range(256)) * 40
SHA = hashlib.sha256(DATA).hexdigest()


@pytest.fixture
def shaky(monkeypatch):
    """A server that follows a plan, one entry per connection: a number (send this many
    bytes, then hang up), "all", or an error code. After the plan, the last entry repeats."""
    waited = []
    monkeypatch.setattr(engine.time, "sleep", waited.append)
    servers = []

    def start(*plan, resumes=True):
        asked = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                asked.append(self.headers.get("Range"))
                now = plan[min(len(asked), len(plan)) - 1]
                first = int(asked[-1][6:-1]) if asked[-1] and resumes else 0
                if now != "all" and now >= 400:
                    self.send_error(now)
                    return
                self.send_response(206 if first else 200)
                self.send_header("Content-Length", str(len(DATA) - first))
                self.end_headers()
                self.wfile.write(DATA[first:] if now == "all" else DATA[first:first + now])

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_port}/f", asked, waited

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def get(url, folder, said=None):
    download(url, folder / "f.bin", len(DATA), SHA, say=(said if said is not None else []).append)


def test_a_dropped_download_goes_on_by_itself(tmp_path, shaky):
    url, asked, waited = shaky(300, 200, "all")
    said = []
    get(url, tmp_path, said)
    assert (tmp_path / "f.bin").read_bytes() == DATA
    assert asked == [None, "bytes=300-", "bytes=500-"]
    assert waited == [2, 2]                                # new data came, so the wait starts small again
    assert sum("Trying again" in line for line in said) == 2


def test_it_gives_up_when_nothing_more_arrives_and_keeps_the_file(tmp_path, shaky):
    url, asked, waited = shaky(300, 0)
    with pytest.raises(SetupError, match="goes on where it stopped"):
        get(url, tmp_path)
    assert (tmp_path / "f.bin.part").read_bytes() == DATA[:300]
    assert waited == list(engine.WAITS) and len(asked) == 6
    # The next `krama setup` goes on from there.
    url, asked, _ = shaky("all")
    get(url, tmp_path)
    assert asked == ["bytes=300-"] and (tmp_path / "f.bin").read_bytes() == DATA


def test_a_server_that_cannot_resume_does_not_loop_forever(tmp_path, shaky):
    url, asked, _ = shaky(300, resumes=False)
    with pytest.raises(SetupError, match="stopped at"):
        get(url, tmp_path)
    assert len(asked) == 6


def test_a_busy_server_is_asked_again(tmp_path, shaky):
    url, asked, _ = shaky(503, 429, "all")
    get(url, tmp_path)
    assert len(asked) == 3


def test_a_missing_file_is_reported_at_once(tmp_path, shaky):
    url, asked, waited = shaky(404)
    with pytest.raises(SetupError, match="404"):
        get(url, tmp_path)
    assert len(asked) == 1 and waited == []


def test_no_internet_is_one_clear_message(tmp_path, shaky):
    _, _, waited = shaky("all")
    with pytest.raises(SetupError, match="Check your internet"):
        get("http://127.0.0.1:1/f", tmp_path)
    assert len(waited) == len(engine.WAITS)


def test_a_full_disk_is_not_tried_again(tmp_path, shaky, monkeypatch):
    class Full:
        def __enter__(self):
            return self

        def __exit__(self, *problem):
            return False

        def write(self, block):
            raise OSError(28, "No space left on device")

    url, asked, _ = shaky("all")
    monkeypatch.setattr(engine, "open", lambda *args: Full(), raising=False)
    with pytest.raises(SetupError, match="enough free space"):
        get(url, tmp_path)
    assert len(asked) == 1


def test_progress_says_how_long_is_left(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(engine.time, "monotonic", lambda: clock[0])
    said = []
    progress = Progress("m.gguf", 5_000_000_000, said.append)
    progress.connected(1_000_000_000)                      # 20% was here already; it is not part of the speed
    for seconds, have in ((1, 1.01e9), (100, 1.4e9), (131, 1.41e9), (1090, 4.95e9), (1100, 5e9)):
        clock[0] = 1000.0 + seconds
        progress.update(int(have))
    assert said == ["    m.gguf: 20%", "    m.gguf: 28%, about 15 minutes left",
                    "    m.gguf: 28%, about 19 minutes left",           # 30 seconds without a word
                    "    m.gguf: 99%, less than a minute left", "    m.gguf: 100%"]


def test_duration():
    assert [duration(s) for s in (60, 600, 3600, 5400)] == ["1 minute", "10 minutes", "1 h 0 min", "1 h 30 min"]
