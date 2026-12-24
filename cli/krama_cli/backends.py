"""Backends: the engines that run the Krama model.

Every backend has the same small interface:

    backend.chat(messages, schema=None, on_text=None) -> the model's reply as text

`messages` is a list like [{"role": "user", "content": "..."}].
`schema`, if given, is a JSON schema the reply must follow (used later by the
agent, so its tool calls always have the right shape).
`on_text`, if given, is called with each new piece of the reply while the model writes
it, so the user can start reading. If it returns True, the model stops there. chat()
still returns everything that was written.

There are two backends:
    local    the built-in llama.cpp engine (`krama setup`), no Ollama needed
    ollama   the Ollama app
The rest of krama only ever calls chat(), so adding a backend does not
change anything else.
"""

import atexit
import contextlib
import http.client
import json
import os
import socket
import sys
import threading
import urllib.error
import urllib.request

KRAMA_MODEL = "hf.co/CoBeDigger/krama-coder-1.5b"
TIME_LIMIT = 600   # seconds to wait for one reply (a slow CPU can take a while)

# The instruction Krama was trained with. krama sends it itself, so every
# backend gives the model the same start, not only Ollama's Modelfile.
KRAMA_SYSTEM = ("You are Krama, a Python and FastAPI coding assistant for beginners, "
                "fine-tuned by CoBeDigger from Qwen2.5-Coder-1.5B-Instruct.")


# Qwen's own models (the 7B `krama setup` installs on 16 GB computers) were never trained
# by CoBeDigger, so their line does not say they were. They also never learnt Krama's
# answer format, so it is written out here. Without it they wrote almost 3 times as much
# text, and on a laptop CPU every word costs time.
PLAIN_SYSTEM = (
    "You are Krama, a Python and FastAPI coding assistant for beginners. "
    "For a coding task, answer in three short parts and nothing else: 'Plan:' (a numbered list, "
    "at most 4 short steps), 'Code:' (one python code block, with no example calls), and 'Why:' "
    "(2 or 3 short notes in plain language on why the code is written this way). "
    "For a quick question, give a short direct answer with no plan."
)


def krama_system(model):
    """The instruction for this model: the 7B was trained with its own size in it."""
    name = str(model).replace("\\", "/").rsplit("/", 1)[-1].lower()
    if "qwen" in name and "krama" not in name:
        return PLAIN_SYSTEM
    return KRAMA_SYSTEM.replace("1.5B", "7B") if "7b" in name else KRAMA_SYSTEM


class BackendError(Exception):
    """The engine is missing, not running, or gave a reply we cannot read.

    The message is written for the user and says what to do.
    """


class PromptTooLong(BackendError):
    """The messages do not fit in the engine's context. Send fewer and try again."""


def gap_prompt(before, after):
    """How Qwen2.5-Coder (and so Krama) was taught to fill a gap in code."""
    return f"<|fim_prefix|>{before}<|fim_suffix|>{after}<|fim_middle|>"


def read_pieces(response, piece_of, on_text, engine):
    """Read a reply that arrives line by line. Hands each new piece of text to `on_text`
    and returns the whole reply, or what came until `on_text` returned True.
    `piece_of(line)` gives (text, finished)."""
    pieces = []
    for line in response:
        if not line.strip():
            continue
        try:
            text, finished = piece_of(line)
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as error:
            raise BackendError(f"{engine} sent a reply krama could not read.") from error
        if text:
            pieces.append(text)
            finished = on_text(text) or finished
        if finished:
            return "".join(pieces)
    raise BackendError(f"{engine} stopped before the answer was finished.")


def ollama_piece(line):
    """One line from Ollama: {"message": {"content": "..."}, "done": false}"""
    data = json.loads(line)
    if "error" in data:
        raise BackendError(f"Ollama answered with an error: {data['error']}")
    return data["message"]["content"], data.get("done", False)


def server_piece(line):
    """One line from llama-server: data: {"choices": [{"delta": {"content": "..."}}]}"""
    name, _, value = line.decode("utf-8").partition(":")
    value = value.strip()
    if name == "error":
        raise BackendError(f"The built-in engine answered with an error: {value}")
    if name != "data":
        return "", False                      # an empty comment line that keeps the connection open
    if value == "[DONE]":
        return "", True
    data = json.loads(value)
    if "error" in data:
        raise BackendError(f"The built-in engine answered with an error: {data['error']}")
    choices = data["choices"]                 # the last piece can have none, only counts
    return (choices[0]["delta"].get("content") if choices else ""), False


class Backend:
    name = "backend"

    def chat(self, messages, schema=None, on_text=None):
        raise NotImplementedError

    def fill(self, before, after, many=False):
        """The line the model would write between `before` and `after` (with `many`, a few
        lines), or None if this backend or model cannot fill gaps."""
        return None

    @property
    def system(self):
        """Krama's instruction for the model this backend runs."""
        return krama_system(getattr(self, "model_file", None) or getattr(self, "model", ""))

    @property
    def small(self):
        """Is this the 1.5B? It can write tests, but not repair its code from them: in 37
        tries on HumanEval that turned one wrong answer into a right one."""
        name = str(getattr(self, "model_file", None) or getattr(self, "model", ""))
        return "1.5b" in os.path.basename(name.replace("\\", "/")).lower()

    def warm_up(self):
        """Get ready while the user is still typing. Nothing to do, by default."""

    def close(self):
        """Stop anything the backend started. Nothing, by default."""


class OllamaBackend(Backend):
    name = "ollama"

    def __init__(self, model=KRAMA_MODEL, host=None):
        self.model = model
        host = host or os.environ.get("OLLAMA_HOST", "http://localhost:11434")
        if not host.startswith("http"):
            host = "http://" + host
        self.url = host.rstrip("/") + "/api/chat"

    def chat(self, messages, schema=None, on_text=None):
        body = {
            "model": self.model,
            "messages": messages,
            "stream": on_text is not None,
            # 0 = always pick the most likely next word, so answers stay steady.
            "options": {"temperature": 0},
        }
        if schema is not None:
            body["format"] = schema
        request = urllib.request.Request(self.url, data=json.dumps(body).encode("utf-8"),
                                         headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=TIME_LIMIT) as response:
                if on_text is not None:
                    return read_pieces(response, ollama_piece, on_text, "Ollama")
                raw = response.read()
        except urllib.error.HTTPError as error:
            if error.code == 404:
                raise BackendError(f"The model is not downloaded yet. Run:\n    ollama pull {self.model}") from error
            detail = error.read().decode("utf-8", errors="replace").strip()
            raise BackendError(f"Ollama answered with an error ({error.code}): {detail}") from error
        except (TimeoutError, socket.timeout) as error:
            raise BackendError(f"Ollama did not answer within {TIME_LIMIT} seconds.") from error
        except urllib.error.URLError as error:
            if isinstance(error.reason, (TimeoutError, socket.timeout)):
                raise BackendError(f"Ollama did not answer within {TIME_LIMIT} seconds.") from error
            raise BackendError("Could not reach Ollama. Start the Ollama app, then try again.") from error
        except (OSError, http.client.HTTPException) as error:
            raise BackendError("Lost contact with Ollama before the answer was finished.") from error

        try:
            return json.loads(raw)["message"]["content"]
        except (ValueError, KeyError, TypeError) as error:
            raise BackendError("Ollama sent a reply krama could not read.") from error


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class LlamaServerBackend(Backend):
    """The built-in engine: llama.cpp's llama-server, installed by `krama setup`.

    krama starts it on first use, on this computer only (127.0.0.1), on a free
    port, and stops it when krama exits. No Ollama is needed.
    """

    name = "local"
    START_LIMIT = 120   # seconds to wait for the model to load
    CONTEXT = 4096      # tokens the engine keeps in view, the same as Ollama's default
    MAX_REPLY = 2048    # tokens per reply, so a reply that loops cannot run forever

    def __init__(self, model=KRAMA_MODEL, files=None, context=None):
        from krama_cli import engine
        found = files or engine.installed()
        if not found:
            raise BackendError("The built-in engine is not set up yet. Run:\n    krama setup")
        self.server, self.model_file = found
        if model.endswith(".gguf"):
            self.model_file = model            # a model file the user chose
        if context:
            self.CONTEXT = context             # the agent needs room for files and test output
        self.process = None
        self.job = None
        self.warming = None                    # the thread that starts the engine early
        self.log_path = engine.krama_home() / "logs" / "llama-server.log"

    def start(self):
        import subprocess
        import time
        self.port = free_port()
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        log = open(self.log_path, "wb")
        command = [str(self.server), "-m", str(self.model_file), "--host", "127.0.0.1",
                   "--port", str(self.port), "-c", str(self.CONTEXT), "--no-webui", "--jinja",
                   # llama-server keeps old prompts in memory, up to 8 GB by default. With a 7B
                   # model that filled a 16 GB laptop, so keep at most 1 GB.
                   "--cache-ram", "1024",
                   # By default most of the model sits in memory twice: the file, and a copy
                   # rearranged for this CPU. This keeps only the copy: 2 GB less for the 7B,
                   # and no slower.
                   "--load-mode", "none"]
        flags = 0x08000000 if sys.platform == "win32" else 0   # no extra console window
        self.process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log,
                                        stderr=subprocess.STDOUT, creationflags=flags)
        log.close()
        if sys.platform == "win32":
            from krama_cli import winjob
            self.job = winjob.tie_to_this_process(self.process)
        atexit.register(self.close)

        deadline = time.monotonic() + self.START_LIMIT
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise BackendError(f"The built-in engine stopped while starting.\n{self.log_tail()}")
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=2) as response:
                    if response.status == 200:
                        return
            except (urllib.error.URLError, OSError):
                pass                                  # still loading
            time.sleep(0.25)
        self.close()
        raise BackendError(f"The built-in engine did not get ready within {self.START_LIMIT} seconds.\n{self.log_tail()}")

    def warm_up(self):
        """Load the model (about 12 seconds for the 7B) and let it read krama's instruction
        in the background, while the user types the first question."""
        def work():
            try:
                self.start()
                self.post("/v1/chat/completions", {"messages": [{"role": "system", "content": self.system}],
                                                   "max_tokens": 1, "temperature": 0, "seed": 0})
            except Exception:
                pass                           # the first question tries again and says what is wrong
        self.warming = threading.Thread(target=work, daemon=True)
        self.warming.start()

    def make_ready(self):
        """Wait for a warm-up that is still going on, and start the engine if it is not running."""
        if self.warming is not None:
            self.warming.join()
            self.warming = None
        if self.process is None or self.process.poll() is not None:
            self.start()

    def fill(self, before, after, many=False):
        name = os.path.basename(str(self.model_file)).lower()
        if "qwen" not in name and "krama" not in name:
            return None                                   # other models mark a gap differently
        self.make_ready()
        reply = self.post("/completion", {"prompt": gap_prompt(before, after), "temperature": 0, "seed": 0,
                                          "n_predict": 120 if many else 80,
                                          "stop": ["\n\n"] if many else ["\n"], "cache_prompt": True})
        try:
            return json.loads(reply)["content"]
        except (ValueError, KeyError, TypeError) as error:
            raise BackendError("The built-in engine sent a reply krama could not read.") from error

    def log_tail(self, lines=8):
        try:
            text = self.log_path.read_text(encoding="utf-8", errors="replace").strip().splitlines()
        except OSError:
            return ""
        return "Last lines of " + str(self.log_path) + ":\n" + "\n".join(text[-lines:])

    def chat(self, messages, schema=None, on_text=None):
        self.make_ready()
        body = {"messages": messages, "stream": on_text is not None, "temperature": 0, "seed": 0,
                "max_tokens": self.MAX_REPLY}
        if schema is not None:
            body["response_format"] = {"type": "json_schema",
                                       "json_schema": {"name": "reply", "schema": schema}}
        if on_text is not None:
            with self.reply_to("/v1/chat/completions", body) as response:
                return read_pieces(response, server_piece, on_text, "The built-in engine")
        raw = self.post("/v1/chat/completions", body)
        try:
            return json.loads(raw)["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as error:
            raise BackendError("The built-in engine sent a reply krama could not read.") from error

    def post(self, path, body):
        """Send `body` to the running engine and return its raw answer."""
        with self.reply_to(path, body) as response:
            return response.read()

    @contextlib.contextmanager
    def reply_to(self, path, body):
        """Send `body` to the running engine and hand over its answer, ready to be read."""
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}",
                                         data=json.dumps(body).encode("utf-8"),
                                         headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=TIME_LIMIT) as response:
                yield response
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace").strip()
            if "exceed_context_size" in detail:
                raise PromptTooLong(f"The prompt is too long for the built-in engine: {detail}") from error
            raise BackendError(f"The built-in engine answered with an error ({error.code}): {detail}") from error
        except (TimeoutError, socket.timeout) as error:
            raise BackendError(f"The built-in engine did not answer within {TIME_LIMIT} seconds.") from error
        except (OSError, http.client.HTTPException) as error:      # URLError is an OSError too
            raise BackendError(f"Lost contact with the built-in engine.\n{self.log_tail()}") from error

    def close(self):
        warming, self.warming = self.warming, None
        while warming is not None and warming.is_alive() and warming is not threading.current_thread():
            if self.process is not None and self.process.poll() is None:
                self.process.terminate()       # the user left while the model was still loading
            warming.join(timeout=0.1)
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except Exception:
                self.process.kill()
        if self.job:
            from krama_cli import winjob
            winjob.close(self.job)
            self.job = None


BACKENDS = {"local": LlamaServerBackend, "ollama": OllamaBackend}


def make_backend(name, model=KRAMA_MODEL, context=None):
    """`auto` picks the built-in engine if `krama setup` has run, else Ollama."""
    if name == "auto":
        from krama_cli import engine
        name = "local" if engine.installed() else "ollama"
    if name not in BACKENDS:
        raise BackendError(f"Unknown backend '{name}'. Choose one of: auto, {', '.join(BACKENDS)}")
    if name == "local":
        return LlamaServerBackend(model=model, context=context)
    return BACKENDS[name](model=model)
