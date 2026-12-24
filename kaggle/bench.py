"""Run the real-project test (eval/real_bench.py) on Kaggle's free GPUs instead of a laptop.

In a NEW private notebook with Accelerator = GPU T4 x2 and Internet = On, run ONE cell:
    !git clone -q -b phase-2-requests-and-teacher https://github.com/Pranav-0710/Krama.git /tmp/krama
    LABEL = "cloud-long-v1"; BUGS = "--long-bugs"
    exec(open("/tmp/krama/kaggle/bench.py").read())
Use Save Version > Save & Run All: Kaggle then runs it alone, and your computer can be off.
BUGS is "--long-bugs", "--long-bugs-2" (12 others), "--new-bugs" or "" (the first six bugs),
or "--api-bugs" (12 bugs in two FastAPI projects).
CODE = "a03b16d" (a commit) runs krama as it was then, on the same bugs: what did a change bring?
CODE = "" is krama as it is now. For several runs in one notebook, repeat the last two lines.

Nothing comes from your computer: the code comes from GitHub, the engine from llama.cpp's
releases, the model from Hugging Face and the projects from PyPI or GitHub. Every download is
checked against a fingerprint. Each GPU gets its own engine and half of the projects.

Do not compare these scores directly with a laptop's: krama has the same 20 minutes for a
bug, but a GPU tries more fixes in that time. Use this to compare ideas with each other,
and the laptop for the score a user would get.
"""

import json
import os
import shutil
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path

LABEL = globals().get("LABEL", "cloud-long-v1")
BUGS = globals().get("BUGS", "--long-bugs")
CODE = globals().get("CODE", "")

REPO = Path("/tmp/krama")
WORK = Path("/kaggle/working")
ENGINE = Path("/tmp/engine")
PROJECTS = Path("/tmp/projects")
sys.path.insert(0, str(REPO / "cli"))
from krama_cli.engine import LLAMA_URL, MODELS, download      # noqa: E402  (needs the line above)

# The same llama.cpp version as `krama setup`, built for NVIDIA GPUs, and the CUDA files it needs.
GPU_ENGINE = [("llama-b12359-bin-ubuntu-cuda-12.8-x64.tar.gz", 199223370,
               "50c937bec5bbd9f74c99138034f7403283ee21f1943f2429d7b1e4c079eafc11"),
              ("cudart-llama-b12359-bin-ubuntu-cuda-12.8-x64.tar.gz", 594371571,
               "75a12d227f44a391608992329241765343bd143ee9445b90dc62e154ee726e5d")]

# name in real_bench.py: (version, sha256 of the source file on PyPI)
SOURCES = {
    "python-slugify": ("9.2.1", "6fc4952279d6f757f4d1a3f4818a2a712d17aeaa38e5123a44bda56df81fe37c"),
    "itsdangerous": ("2.2.0", "e0050c0b7da1eea53ffaf149c0cfbb5c6e2e2b69c4bef22c81fa6eb73e5f6173"),
    "python-dotenv": ("1.2.4", "f0d53e69935a851c0dcc78f3ab7aaccd8cabef0b92382b576b824212902873c0"),
    "humanize": ("4.17.0", "1d6a36c453dbfbb3f0b34601d2e0b4ce5d48d780305cd45714843f0068fde6ac"),
    "cachetools": ("8.0.5", "cc2dbc2ee6c37e275b479eb2d3600582ac084a2018c19d2365be32f039264300"),
    "parse": ("1.22.4", "706d458feed5a81b02768d3156e8070baf6cee7d150a3a3c0cd43101a875c3b5"),
}
PACKAGES = ["pytest", "freezegun==1.5.5", "python-dateutil==4.0.0", "tzdata==2026.6",
            "text-unidecode==1.3", "click==8.5.1"]

# The FastAPI projects, from GitHub: (its place there, tag, size, sha256). Their PyPI files have no tests.
API_SOURCES = {
    "fastapi-sso": ("tomasvotava/fastapi-sso", "0.23.0", 155687,
                    "3ea160f7121b27dce86860833db06eef5834d69e3e5f391e25c4b0ec636c7e07"),
    "fastapi-login": ("MushroomMaula/fastapi_login", "v1.10.3", 83616,
                      "1673151ccba0afdf06fb665316da0d43b2105e9a6995b4ed3b7917b8c8a671f7"),
}
API_PACKAGES = ["pytest==9.2.0", "pytest-asyncio==1.5.0", "pytest-lazy-fixtures==1.4.1",
                "fastapi==0.168.4", "starlette==1.11.2", "pydantic==2.14.4", "httpx==0.29.0",
                "python-multipart==0.0.37", "email-validator==2.4.0",
                "oauthlib==4.0.1", "passlib==1.9.6", "bcrypt==5.1.0",
                "pyjwt[crypto]==2.15.1", "cryptography==51.0.1"]
API = BUGS == "--api-bugs"


def get_engine():
    for name, size, sha256 in GPU_ENGINE:
        download(LLAMA_URL.format(name=name), Path("/tmp/downloads") / name, size, sha256)
        with tarfile.open(f"/tmp/downloads/{name}") as archive:
            archive.extractall(ENGINE, filter="data")
    server = next(ENGINE.rglob("llama-server"))
    for library in ENGINE.rglob("*.so*"):              # the CUDA files belong next to the program
        if library.parent != server.parent and not (server.parent / library.name).exists():
            shutil.copy2(library, server.parent)
    return server


def get_model():
    name, size, sha256, url = MODELS["7b"]
    if not (Path("/tmp/models") / name).exists():      # an earlier run in this notebook has checked it
        download(url, Path("/tmp/models") / name, size, sha256)
    return Path("/tmp/models") / name


def get_projects():
    if API:
        for name, (place, tag, size, sha256) in API_SOURCES.items():
            file = Path("/tmp/downloads") / f"{name}-{tag}.tar.gz"
            download(f"https://github.com/{place}/archive/refs/tags/{tag}.tar.gz", file, size, sha256)
            with tarfile.open(file) as archive:
                archive.extractall(PROJECTS / name, filter="data")
        return
    for name, (version, sha256) in SOURCES.items():
        with urllib.request.urlopen(f"https://pypi.org/pypi/{name}/{version}/json", timeout=60) as reply:
            files = json.load(reply)["urls"]
        file = next(f for f in files if f["packagetype"] == "sdist")
        download(file["url"], Path("/tmp/downloads") / file["filename"], file["size"], sha256)
        with tarfile.open(f"/tmp/downloads/{file['filename']}") as archive:
            archive.extractall(PROJECTS / name, filter="data")


def get_krama():
    """The folder with the krama to test: this one, or an older one unpacked next to it."""
    if not CODE:
        return REPO / "cli"
    old = Path(f"/tmp/krama-{CODE}")
    old.mkdir(exist_ok=True)
    subprocess.run(f"git archive {CODE} cli | tar -x -C {old}", shell=True, cwd=REPO, check=True)
    return old / "cli"


def settings(gpu, server, model, krama):
    """The environment of one half: its own GPU, and its own krama folder (engine log, record)."""
    home = Path(f"/tmp/home{gpu}")
    (home / "krama").mkdir(parents=True, exist_ok=True)
    (home / "krama" / "installed.json").write_text(json.dumps({"server": str(server), "model": str(model)}))
    return {**os.environ, "CUDA_VISIBLE_DEVICES": str(gpu), "XDG_DATA_HOME": str(home), "PYTHONUNBUFFERED": "1",
            "PYTHONPATH": str(krama),
            "LD_LIBRARY_PATH": f"{server.parent}:{os.environ.get('LD_LIBRARY_PATH', '')}"}


def bench(*words):
    return [sys.executable, "eval/real_bench.py", str(PROJECTS), *words]


def main():
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", *(API_PACKAGES if API else PACKAGES)], check=True)
    get_projects()
    # First: do the projects behave here as on the laptop? Without that, a score means nothing.
    checked = subprocess.run(bench("--check", *([BUGS] if API or BUGS.startswith("--long-bugs") else [])), cwd=REPO, text=True,
                             env={**os.environ, "PYTHONPATH": str(REPO / "cli")}, stdout=subprocess.PIPE, check=True).stdout
    print(checked, flush=True)
    if "PROBLEM" in checked:
        raise SystemExit("A project does not behave as it should here, so nothing was run.")

    server, model, krama = get_engine(), get_model(), get_krama()
    print(f"krama: {CODE or 'as it is now'} ({krama})", flush=True)
    gpus = subprocess.run(["nvidia-smi", "-L"], capture_output=True, text=True).stdout.strip().splitlines()
    if not gpus:
        raise SystemExit("No GPU: choose Accelerator = GPU T4 x2.")
    print("\n".join(gpus), flush=True)
    names = list(API_SOURCES if API else SOURCES)
    halves = [names[gpu::len(gpus)] for gpu in range(len(gpus))]
    running = [subprocess.Popen(bench(f"{LABEL}-gpu{gpu}", str(model), *([BUGS] if BUGS else []), *half),
                                cwd=REPO, env=settings(gpu, server, model, krama))
               for gpu, half in enumerate(halves)]
    codes = [process.wait() for process in running]

    records = []
    for gpu in range(len(gpus)):
        part = REPO / "eval" / "results" / f"real-{LABEL}-gpu{gpu}.json"
        if part.exists():
            records += json.loads(part.read_text(encoding="utf-8"))
        log = Path(f"/tmp/home{gpu}/krama/logs/llama-server.log")
        if log.exists():
            on_gpu = [line for line in log.read_text(errors="replace").splitlines() if "offload" in line]
            print(f"engine {gpu}:", on_gpu[-1] if on_gpu else "nothing in its log about the GPU")
    records.sort(key=lambda record: names.index(record["id"]))
    (WORK / f"real-{LABEL}.json").write_text(json.dumps(records, indent=1), encoding="utf-8")
    print(f"\n{LABEL}: solved {sum(r['solved'] for r in records)}/{len(records)}, exit codes {codes}")
    for record in records:
        same = "same as published" if record["solved"] and not record["left"] else ""
        print(f"{record['id']:15} {(record['bug'] or {}).get('kind', ''):12} "
              f"{'SOLVED' if record['solved'] else 'no'} {record['seconds']}s {same} {record['problem']}")


main()
