"""krama fix on real projects: published Python packages with one small bug added.

The agent benchmark's projects are about 12 lines each. These are 1,000 to 1,800
lines, so they show what happens at real size. The packages are not in this
repository: unpack each PyPI source file into FOLDER/<name>/ first.

    uv run --no-project --with pytest ... --with-editable ./cli eval/real_bench.py FOLDER --check [NAME ...]
    uv run --no-project --with pytest ... --with-editable ./cli eval/real_bench.py FOLDER LABEL MODEL [NAME ...]

    ... FOLDER --make-bugs                      picks two new bugs per project by chance (real_bugs.json)
    ... FOLDER LABEL MODEL --new-bugs [NAME ...]    the fair test: krama was not tuned on these

--check proves each project passes as published and fails with its bug.
Results: eval/results/real-<LABEL>.json, with every message krama and the model sent.
"""

import ast
import json
import random
import re
import shutil
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from krama_cli.agent import is_test_file, run_agent, run_project_tests

BUGS = Path(__file__).parent / "real_bugs.json"       # made by --make-bugs

# name: (version, test files left out, file, right code, buggy code).
# Tests are left out when they start other programs (krama's limited process does
# not allow that) or need a tool that is not installed.
PROJECTS = {
    "python-slugify": ("9.2.1", ["tests/test_release.py"], "slugify/slugify.py",
                       "            if next_length <= max_length:\n", "            if next_length < max_length:\n"),
    "itsdangerous": ("2.2.0", [], "src/itsdangerous/timed.py",
                     "            if age > max_age:\n", "            if age < max_age:\n"),
    "python-dotenv": ("1.2.4", ["tests/test_cli.py", "tests/test_zip_imports.py", "tests/test_ipython.py"],
                      "src/dotenv/main.py",
                      "    if raise_error_if_not_found:\n", "    if not raise_error_if_not_found:\n"),
    "humanize": ("4.17.0", ["tests/test_benchmarks.py"], "src/humanize/number.py",
                 "digits = int(max(0, precision - exponent % 3 - 1))\n    # Absorb",
                 "digits = int(max(0, precision - exponent % 3))\n    # Absorb"),
    "cachetools": ("8.0.5", [], "src/cachetools/__init__.py",
                   "        cache_setitem(self, key, value)\n        order = self.__order\n        if key in order:\n",
                   "        cache_setitem(self, key, value)\n        order = self.__order\n        if key not in order:\n"),
    "parse": ("1.22.4", [], "parse/__init__.py",
              "spans.update((i, m.span(n + 1)) for", "spans.update((i, m.span(n)) for"),
}


def prepare(source, name, target, buggy=True, bug=None):
    """A copy of the project in `target`, with its bug, or the made-up `bug`. Returns {test path: text}."""
    _, left_out, path, right, wrong = PROJECTS[name]
    top = next(p for p in (Path(source) / name).iterdir() if p.is_dir())
    shutil.copytree(top, target, ignore=shutil.ignore_patterns("__pycache__", "docs", "doc", "*.egg-info", ".github"))
    for test in left_out:
        (target / test).unlink()
    if name == "python-dotenv":                 # one more test that starts another program
        test = target / "tests/test_main.py"
        test.write_text(test.read_text(encoding="utf-8").replace("def test_load_dotenv_in_current_dir", "def left_out"),
                        encoding="utf-8")
    config = target / "pyproject.toml"          # some ask for coverage tools that are not installed
    if config.exists():
        config.write_text(re.sub(r"(?m)^addopts\s*=.*\n", "", config.read_text(encoding="utf-8")), encoding="utf-8")
    text = (target / path).read_text(encoding="utf-8")
    assert text.count(right) == 1, f"{name}: the bug's place was found {text.count(right)} times"
    if bug:
        raw = (target / bug["path"]).read_text(encoding="utf-8").encode("utf-8")
        (target / bug["path"]).write_bytes(raw[:bug["start"]] + bug["new"].encode() + raw[bug["end"]:])
    elif buggy:
        (target / path).write_text(text.replace(right, wrong), encoding="utf-8")
    return {p: p.read_bytes() for p in target.rglob("*.py") if is_test_file(p.relative_to(target))}


SWAPS = {ast.Lt: "<=", ast.LtE: "<", ast.Gt: ">=", ast.GtE: ">", ast.Eq: "!=", ast.NotEq: "==", ast.Is: "is not",
         ast.IsNot: "is", ast.In: "not in", ast.NotIn: "in", ast.Add: "-", ast.Sub: "+", ast.Mult: "+", ast.Mod: "//",
         ast.FloorDiv: "/", ast.And: "or", ast.Or: "and"}


def possible_bugs(text):
    """[(start, end, new text)] of every small mistake that could be put in this code: a swapped
    comparison, sum or and/or, a whole number that is one too high, a flipped True/False, a lost `not`."""
    starts = [0]
    for line in text.encode("utf-8").splitlines(True):
        starts.append(starts[-1] + len(line))

    def span(node):
        return starts[node.lineno - 1] + node.col_offset, starts[node.end_lineno - 1] + node.end_col_offset

    raw, found = text.encode("utf-8"), []

    def between(left, right, new):
        first, last = span(left)[1], span(right)[0]
        gap = raw[first:last]
        if re.fullmatch(rb" [^\s()#]+( [a-z]+)? ", gap):       # only the operator is in between
            found.append((first, last, f" {new} "))

    for function in ast.walk(ast.parse(text)):
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in (n for statement in function.body for n in ast.walk(statement)):
            if isinstance(node, ast.Compare) and len(node.ops) == 1 and type(node.ops[0]) in SWAPS:
                between(node.left, node.comparators[0], SWAPS[type(node.ops[0])])
            elif isinstance(node, ast.BinOp) and type(node.op) in SWAPS:
                between(node.left, node.right, SWAPS[type(node.op)])
            elif isinstance(node, ast.BoolOp):
                between(node.values[0], node.values[1], SWAPS[type(node.op)])
            elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
                found.append((span(node)[0], span(node.operand)[0], ""))
            elif isinstance(node, ast.Constant) and type(node.value) is bool:
                found.append((*span(node), str(not node.value)))
            elif isinstance(node, ast.Constant) and type(node.value) is int:
                found.append((*span(node), str(node.value + 1)))
    return sorted(set(found))


def make_bugs(source, name, many=2, seed=2026):
    """`many` bugs for a fair test: picked by chance, kept when the project's own tests notice them.
    Nobody looks at them before the run, and krama must not be tuned on them."""
    chance, kept = random.Random(f"{seed}-{name}"), []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        project = Path(folder) / name
        prepare(source, name, project, buggy=False)
        clean = run_project_tests(project, sys.executable)
        assert clean.passed, name
        package = Path(PROJECTS[name][2]).parent
        places = [(file.relative_to(project).as_posix(), bug) for file in sorted((project / package).rglob("*.py"))
                  for bug in possible_bugs(file.read_text(encoding="utf-8"))]
        chance.shuffle(places)
        for path, (start, end, new) in places:
            raw = (project / path).read_text(encoding="utf-8").encode("utf-8")
            changed = (raw[:start] + new.encode() + raw[end:]).decode("utf-8")
            tests = run_project_tests(project, sys.executable, {path: changed})
            if tests.failures and tests.passes and all(path != bug["path"] or abs(start - bug["start"]) > 500 for bug in kept):
                kept.append({"path": path, "start": start, "end": end, "new": new})
                if len(kept) == many:
                    break
    return kept


def check(source, names):
    for name in names:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            good, bad = Path(folder) / "good", Path(folder) / "bad"
            prepare(source, name, good, buggy=False)
            prepare(source, name, bad)
            before, after = run_project_tests(good, sys.executable), run_project_tests(bad, sys.executable)
            _, _, path, right, _ = PROJECTS[name]
            text = (good / path).read_text(encoding="utf-8")
            line = text[:text.index(right)].count("\n") + 1
        print(f"{name:15} {'ok' if before.passed and not after.passed else 'PROBLEM'} | bug at line {line} of "
              f"{len(text.splitlines())} | {before.output.splitlines()[-1]} -> {after.output.splitlines()[-1]}")


class Recorder:
    """Passes messages to the engine and keeps a copy, to study the misses."""

    def __init__(self, backend):
        self.backend, self.calls = backend, []

    def chat(self, messages, schema=None):
        reply = self.backend.chat(messages, schema)
        self.calls.append({"messages": messages, "reply": reply})
        return reply

    def fill(self, before, after):
        reply = self.backend.fill(before, after)
        self.calls.append({"before": before, "after": after, "reply": reply})
        return reply


def main():
    source, rest = sys.argv[1], sys.argv[2:]
    if rest[0] == "--check":
        check(source, rest[1:] or PROJECTS)
        return
    if rest[0] == "--make-bugs":
        with ThreadPoolExecutor(3) as pool:
            made = dict(zip(PROJECTS, pool.map(lambda name: make_bugs(source, name), PROJECTS)))
        BUGS.write_text(json.dumps(made, indent=1), encoding="utf-8")
        print({name: len(bugs) for name, bugs in made.items()})
        return
    from krama_cli.backends import make_backend
    new_bugs = "--new-bugs" in rest
    rest = [word for word in rest if word != "--new-bugs"]
    label, model, names = rest[0], rest[1], rest[2:] or list(PROJECTS)
    made = json.loads(BUGS.read_text(encoding="utf-8")) if new_bugs else {}
    jobs = [(name, bug) for name in names for bug in (made[name] if new_bugs else [None])]
    backend = make_backend("local", model, context=8192)
    records = []
    for name, bug in jobs:
        recorder = Recorder(backend)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            project = Path(folder) / name
            tests = prepare(source, name, project, bug=bug)
            started, problem = time.monotonic(), ""
            try:
                result = run_agent("Make the failing tests pass.", project, recorder, sys.executable,
                                   approve=lambda path, diff: True, say=lambda text: None, max_steps=15)
                status, steps, edits, log = result.status, result.steps, result.edits, result.log
            except Exception as error:                  # a crash is a result too
                status, steps, edits, log = "crashed", len(recorder.calls), [], []
                problem = f"{type(error).__name__}: {error}"[:400]
            seconds = round(time.monotonic() - started)
            for path, text in tests.items():             # put the original tests back
                path.write_bytes(text)
            solved = run_project_tests(project, sys.executable).passed
        records.append({"id": name, "bug": bug, "solved": solved, "agent_status": status, "steps": steps, "edits": edits,
                        "seconds": seconds, "log": log, "problem": problem, "calls": recorder.calls})
        print(f"{name:15} {'SOLVED' if solved else 'no    '} agent:{status:8} steps {steps:2} edits {len(edits)} "
              f"{seconds}s {problem}", flush=True)
        (Path(__file__).parent / "results" / f"real-{label}.json").write_text(json.dumps(records, indent=1), encoding="utf-8")
    backend.close()
    print(f"{label}: solved {sum(r['solved'] for r in records)}/{len(records)}")


if __name__ == "__main__":
    main()
