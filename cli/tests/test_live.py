"""Tests for showing the answer while the model writes it. No real model is needed."""

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from krama_cli import main
from krama_cli.backends import BackendError, LlamaServerBackend, OllamaBackend

GOOD = "Plan:\n1. Add.\n\nCode:\n```python\ndef add(a, b):\n    return a + b\n```\n\nWhy:\n- Short."
BROKEN = "Code:\n```python\ndef add(a, b):\n    return a + b\n\nprint(undefined_name)\n```"


def sse(*items):
    """The lines llama-server sends."""
    return b"".join(b"data: " + (i if isinstance(i, bytes) else json.dumps(i).encode()) + b"\n\n" for i in items)


def word(text):
    return {"choices": [{"delta": {"content": text}}]}


@pytest.fixture
def serve():
    """Start a small web server that answers with `raw`, and remembers what it was sent."""
    servers = []

    def start(raw, code=200):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                seen.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(code)
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server.server_port, seen

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


class Running:
    def poll(self):
        return None


def engine(port):
    backend = LlamaServerBackend(files=("server", "krama.gguf"))
    backend.process, backend.port = Running(), port
    backend.close = lambda: None
    return backend


def test_the_engine_hands_over_each_piece(serve):
    first = {"choices": [{"delta": {"role": "assistant", "content": None}}]}
    counts = {"choices": [], "usage": {"total_tokens": 3}}
    port, seen = serve(b": still here\n\n" + sse(first, word("Hé"), word("llo"), counts, b"[DONE]"))
    pieces = []
    assert engine(port).chat([], on_text=pieces.append) == "Héllo"
    assert pieces == ["Hé", "llo"]
    assert seen[0]["stream"] is True


def test_without_on_text_nothing_changes(serve):
    port, seen = serve(json.dumps({"choices": [{"message": {"content": "hello"}}]}).encode())
    assert engine(port).chat([]) == "hello"
    assert seen[0]["stream"] is False


@pytest.mark.parametrize("raw, code, words", [
    (sse(word("Hel")), 200, "stopped before the answer was finished"),
    (sse(word("Hel"), {"error": {"message": "out of memory"}}), 200, "out of memory"),
    (b'error: {"message": "out of memory"}\n\n', 200, "out of memory"),
    (sse(b"not json"), 200, "could not read"),
    (b"out of memory", 500, "out of memory"),
])
def test_a_broken_engine_reply_is_one_clear_message(serve, raw, code, words):
    port, _ = serve(raw, code)
    with pytest.raises(BackendError, match=words):
        engine(port).chat([], on_text=lambda text: None)


def test_ollama_hands_over_each_piece(serve):
    lines = [{"message": {"content": "Hel"}, "done": False}, {"message": {"content": "lo"}, "done": False},
             {"message": {"content": ""}, "done": True}]
    port, seen = serve(b"".join(json.dumps(line).encode() + b"\n" for line in lines))
    pieces = []
    assert OllamaBackend(host=f"127.0.0.1:{port}").chat([], on_text=pieces.append) == "Hello"
    assert pieces == ["Hel", "lo"] and seen[0]["stream"] is True


def test_ollama_stopping_halfway_is_one_clear_message(serve):
    port, _ = serve(b'{"message": {"content": "Hel"}, "done": false}\n')
    with pytest.raises(BackendError, match="stopped before"):
        OllamaBackend(host=f"127.0.0.1:{port}").chat([], on_text=lambda text: None)


class Writer:
    """Writes its replies a few letters at a time, if asked to."""
    system = "s"

    def __init__(self, *replies):
        self.replies = list(replies)
        self.streamed = []

    def chat(self, messages, schema=None, on_text=None):
        reply = self.replies.pop(0)
        self.streamed.append(on_text is not None)
        if on_text:
            for start in range(0, len(reply), 4):
                on_text(reply[start:start + 4])
        return reply

    def close(self):
        pass


def ask(monkeypatch, capsys, backend, *options, terminal=True):
    monkeypatch.setattr(main, "make_backend", lambda *args: backend)
    monkeypatch.setattr(sys, "argv", ["krama", "--python", sys.executable, "--yes", *options, "add two numbers"])
    monkeypatch.setattr(sys.stdout, "reconfigure", lambda **options: None, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: terminal, raising=False)
    main.main()
    return capsys.readouterr()


def test_a_good_answer_is_printed_once(monkeypatch, capsys):
    backend = Writer("\n\n" + GOOD)
    out, err = ask(monkeypatch, capsys, backend, "--no-tests")
    assert out.startswith("Plan:") and out.count("def add") == 1
    assert "self-check passed" in out and "corrected" not in out
    assert "not checked yet" in err
    assert backend.streamed == [True]


def test_a_corrected_answer_is_printed_with_a_clear_warning(monkeypatch, capsys):
    backend = Writer(BROKEN, GOOD)
    out, _ = ask(monkeypatch, capsys, backend, "--no-tests")
    before, after = out.split("[Krama corrected its code. Use this answer, not the one above.]")
    assert "undefined_name" in before and "undefined_name" not in after
    assert GOOD in after and "self-check passed" in after
    assert backend.streamed == [True, False]          # a fix is only shown once krama accepts it


def test_a_file_or_another_program_gets_only_the_final_answer(monkeypatch, capsys):
    backend = Writer(BROKEN, GOOD)
    out, _ = ask(monkeypatch, capsys, backend, "--no-tests", terminal=False)
    assert out.startswith(GOOD) and "undefined_name" not in out and "corrected" not in out
    assert backend.streamed == [False, False]


@pytest.mark.parametrize("terminal", [True, False])
def test_no_check_prints_the_answer_once(monkeypatch, capsys, terminal):
    out, err = ask(monkeypatch, capsys, Writer(GOOD), "--no-check", terminal=terminal)
    assert out == GOOD + "\n" and "not checked" not in err


def test_an_answer_without_code_is_not_called_unchecked(monkeypatch, capsys):
    out, err = ask(monkeypatch, capsys, Writer("A list holds items in order."))
    assert out.strip() == "A list holds items in order." and "not checked" not in err
