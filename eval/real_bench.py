"""krama fix on real projects: published Python packages with one small bug added.

The agent benchmark's projects are about 12 lines each. These are 1,000 to 1,800
lines, so they show what happens at real size. The packages are not in this
repository: unpack each PyPI source file into FOLDER/<name>/ first.

    uv run --no-project --with pytest ... --with-editable ./cli eval/real_bench.py FOLDER --check [NAME ...]
    uv run --no-project --with pytest ... --with-editable ./cli eval/real_bench.py FOLDER LABEL MODEL [NAME ...]

    ... FOLDER --make-bugs                      picks two new bugs per project by chance (real_bugs.json)
    ... FOLDER LABEL MODEL --new-bugs [NAME ...]    the fair test: krama was not tuned on these

    ... FOLDER --make-long-bugs                 the same with bugs of several lines (real_bugs_long.json)
    ... FOLDER --check --long-bugs [NAME ...]
    ... FOLDER LABEL MODEL --long-bugs [NAME ...]
    --long-bugs-2 (and --make-long-bugs-2) in place of --long-bugs: 12 other bugs of the same
    kinds (real_bugs_long2.json). krama was improved with the first 12, so these are the fair ones.

    ... FOLDER --make-api-bugs                  12 bugs in two FastAPI projects (real_bugs_api.json): in each two
    ... FOLDER --check --api-bugs                   of one line, two of two mistakes and two of lost lines
    ... FOLDER LABEL MODEL --api-bugs           These projects come from GitHub: PyPI's files have no tests.

--check proves each project passes as published and fails with its bug.
Results: eval/results/real-<LABEL>.json, with every message krama and the model sent.
"""

import ast
import difflib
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
LONG_BUGS = Path(__file__).parent / "real_bugs_long.json"     # made by --make-long-bugs
LONG_BUGS_2 = Path(__file__).parent / "real_bugs_long2.json"  # made by --make-long-bugs-2
API_BUGS = Path(__file__).parent / "real_bugs_api.json"       # made by --make-api-bugs
CHOICES = {"--new-bugs": BUGS, "--long-bugs": LONG_BUGS, "--long-bugs-2": LONG_BUGS_2, "--api-bugs": API_BUGS}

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

# Real FastAPI projects. They have no bug of their own here, only made-up ones.
# fastapi-users 15.0.5 was tried too: its tests take 61 seconds on a laptop, and krama stops them at 60.
API_PROJECTS = {
    "fastapi-sso": ("0.23.0", [], "fastapi_sso/__init__.py", None, None),
    "fastapi-login": ("1.10.3", [], "fastapi_login/__init__.py", None, None),
}
EVERY_PROJECT = {**PROJECTS, **API_PROJECTS}


def prepare(source, name, target, buggy=True, bug=None):
    """A copy of the project in `target`, with its bug, or the made-up `bug`. Returns {test path: text}."""
    _, left_out, path, right, wrong = EVERY_PROJECT[name]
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
        config.write_text(re.sub(r"(?ms)^addopts\s*=\s*(\[.*?^\]|[^\n]*)\n", "", config.read_text(encoding="utf-8")), encoding="utf-8")
    text = (target / path).read_text(encoding="utf-8")
    assert right is None or text.count(right) == 1, f"{name}: the bug's place was found {text.count(right)} times"
    if bug:
        good = (target / bug["path"]).read_text(encoding="utf-8")
        (target / bug["path"]).write_bytes(with_changes(good, bug.get("changes", [bug])).encode("utf-8"))
    elif buggy and right:
        (target / path).write_text(text.replace(right, wrong), encoding="utf-8")
    return {p: p.read_bytes() for p in target.rglob("*.py") if is_test_file(p.relative_to(target))}


def with_changes(text, changes):
    """`text` with each {"start", "end", "new"} made (places count bytes)."""
    raw = text.encode("utf-8")
    for change in sorted(changes, key=lambda change: -change["start"]):       # the last first: places stay right
        raw = raw[:change["start"]] + change["new"].encode() + raw[change["end"]:]
    return raw.decode("utf-8")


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
        package = Path(EVERY_PROJECT[name][2]).parent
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


def functions(text):
    return [node for node in ast.walk(ast.parse(text)) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]


def two_mistakes(text):
    """[[change, change]]: two of the possible_bugs, on different lines of one function."""
    raw, places = text.encode("utf-8"), {}
    for start, end, new in possible_bugs(text):
        line = raw[:start].count(b"\n") + 1
        around = [f for f in functions(text) if f.lineno <= line <= f.end_lineno]
        inner = max(around, key=lambda f: f.lineno)
        places.setdefault((inner.lineno, inner.end_lineno), []).append((line, {"start": start, "end": end, "new": new}))
    return [[one, two] for found in places.values() for at, (line, one) in enumerate(found)
            for other, two in found[at + 1:] if other != line]


def lost_lines(text):
    """[[change]]: 2 to 4 neighbouring lines of a function that are gone. They are whole
    statements: one `if` or `for` with its lines, or a few simple statements in a row."""
    lines = text.encode("utf-8").splitlines(True)
    found = set()
    for function in functions(text):
        for block in ast.walk(function):
            for name in ("body", "orelse", "finalbody"):
                body = getattr(block, name, None)
                if not isinstance(body, list):
                    continue
                for first in range(len(body)):
                    for last in range(first, len(body)):
                        group = body[first:last + 1]
                        start, end = group[0].lineno, group[-1].end_lineno
                        if not 2 <= end - start + 1 <= 4 or len(group) == len(body):
                            continue                                # an empty block is not Python
                        if any(isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant) for s in group):
                            continue                                # a docstring
                        if len(group) > 1 and any(hasattr(s, "body") for s in group):
                            continue
                        if any(isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) for s in group):
                            continue
                        found.add((sum(map(len, lines[:start - 1])), sum(map(len, lines[:end]))))
    return [[{"start": start, "end": end, "new": ""}] for start, end in sorted(found)]


def make_long_bugs(source, name, seed=2027, used=()):
    """One bug of each kind, picked by chance like in make_bugs, away from the bugs in `used`.
    Both mistakes of a pair matter: the tests also fail when only one of them is there."""
    chance, kept = random.Random(f"{seed}-{name}"), []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        project = Path(folder) / name
        prepare(source, name, project, buggy=False)
        package = project / Path(EVERY_PROJECT[name][2]).parent
        texts = {file.relative_to(project).as_posix(): file.read_text(encoding="utf-8")
                 for file in sorted(package.rglob("*.py"))}

        def noticed(path, changes):
            tests = run_project_tests(project, sys.executable, {path: with_changes(texts[path], changes)})
            return tests.failures and tests.passes

        for kind, places_in in (("two mistakes", two_mistakes), ("lost lines", lost_lines)):
            places = [(path, changes) for path, text in texts.items() for changes in places_in(text)]
            chance.shuffle(places)
            for path, changes in places:
                if any(path == bug["path"] and abs(changes[0]["start"] - bug["changes"][0]["start"]) <= 500
                       for bug in [*used, *kept]):
                    continue
                try:
                    ast.parse(with_changes(texts[path], changes))
                except SyntaxError:
                    continue
                if noticed(path, changes) and (len(changes) == 1 or all(noticed(path, [one]) for one in changes)):
                    kept.append({"kind": kind, "path": path, "changes": changes})
                    break
    return kept


def make_api_bugs(source, name):
    """Two bugs of each kind: one line, two mistakes and lost lines."""
    short = [{"kind": "one line", "path": bug["path"], "changes": [{key: bug[key] for key in ("start", "end", "new")}]}
             for bug in make_bugs(source, name, 2, 2029)]
    kept = short + make_long_bugs(source, name, 2029, short)
    return kept + make_long_bugs(source, name, 2030, kept)


def check_made(source, name, bugs):
    """Does each made-up bug make some tests fail, and does the published code pass? Shows no code."""
    for bug in bugs:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            good, bad = Path(folder) / "good", Path(folder) / "bad"
            prepare(source, name, good, buggy=False)
            prepare(source, name, bad, bug=bug)
            before, after = run_project_tests(good, sys.executable), run_project_tests(bad, sys.executable)
        fine = before.passed and not after.passed and after.passes
        print(f"{name:15} {bug.get('kind', ''):12} {'ok' if fine else 'PROBLEM'} | {before.output.splitlines()[-1]}"
              f" -> {after.output.splitlines()[-1]}", flush=True)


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

    def fill(self, before, after, many=False):
        # An older krama (CODE in kaggle/bench.py) has no `many`.
        reply = self.backend.fill(before, after, many) if many else self.backend.fill(before, after)
        self.calls.append({"before": before, "after": after, "reply": reply})
        return reply


def differences(published, project):
    """What still differs from the published code at the end. Nothing: the fix is surely right.
    Something, while the tests pass: a person must judge it."""
    found = []
    for file in sorted(project.rglob("*.py")):
        path = file.relative_to(project)
        if path.parts[0] == ".krama":
            continue                                # krama's own backup copies
        now = file.read_text(encoding="utf-8").splitlines()
        before = (published / path).read_text(encoding="utf-8").splitlines() if (published / path).exists() else []
        found += difflib.unified_diff(before, now, f"published/{path.as_posix()}", f"krama/{path.as_posix()}", lineterm="", n=1)
    return "\n".join(found)


def main():
    source, rest = sys.argv[1], sys.argv[2:]
    chosen = next((CHOICES[word] for word in rest if word in CHOICES), None)
    if "--check" in rest and chosen in (LONG_BUGS, LONG_BUGS_2, API_BUGS):
        made = json.loads(chosen.read_text(encoding="utf-8"))
        names = [word for word in rest if not word.startswith("--")] or list(made)
        with ThreadPoolExecutor(3) as pool:
            list(pool.map(lambda name: check_made(source, name, made[name]), names))
        return
    if rest[0] == "--check":
        check(source, rest[1:] or PROJECTS)
        return
    if rest[0] == "--make-api-bugs":
        with ThreadPoolExecutor(3) as pool:
            made = dict(zip(API_PROJECTS, pool.map(lambda name: make_api_bugs(source, name), API_PROJECTS)))
        API_BUGS.write_text(json.dumps(made, indent=1), encoding="utf-8")
        print({name: len(bugs) for name, bugs in made.items()})
        return
    if rest[0] == "--make-long-bugs-2":
        used = json.loads(LONG_BUGS.read_text(encoding="utf-8"))
        with ThreadPoolExecutor(3) as pool:
            made = dict(zip(PROJECTS, pool.map(lambda name: make_long_bugs(source, name, 2028, used[name]), PROJECTS)))
        LONG_BUGS_2.write_text(json.dumps(made, indent=1), encoding="utf-8")
        print({name: len(bugs) for name, bugs in made.items()})
        return
    if rest[0] in ("--make-bugs", "--make-long-bugs"):
        make, target = (make_bugs, BUGS) if rest[0] == "--make-bugs" else (make_long_bugs, LONG_BUGS)
        with ThreadPoolExecutor(3) as pool:
            made = dict(zip(PROJECTS, pool.map(lambda name: make(source, name), PROJECTS)))
        target.write_text(json.dumps(made, indent=1), encoding="utf-8")
        print({name: len(bugs) for name, bugs in made.items()})
        return
    from krama_cli.backends import make_backend
    rest = [word for word in rest if word not in CHOICES]
    made = json.loads(chosen.read_text(encoding="utf-8")) if chosen else {}
    label, model, names = rest[0], rest[1], rest[2:] or list(made or PROJECTS)
    jobs = [(name, bug) for name in names for bug in (made[name] if chosen else [None])]
    backend = make_backend("local", model, context=8192)
    records = []
    for name, bug in jobs:
        recorder = Recorder(backend)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            project = Path(folder) / name
            tests = prepare(source, name, project, bug=bug)
            prepare(source, name, Path(folder) / "published", buggy=False)
            started, problem, doubts = time.monotonic(), "", []
            try:
                result = run_agent("Make the failing tests pass.", project, recorder, sys.executable,
                                   approve=lambda path, diff: True, say=lambda text: None, max_steps=15)
                status, steps, edits, log = result.status, result.steps, result.edits, result.log
                doubts = getattr(result, "doubts", [])      # an older krama has none
            except Exception as error:                  # a crash is a result too
                status, steps, edits, log = "crashed", len(recorder.calls), [], []
                problem = f"{type(error).__name__}: {error}"[:400]
            seconds = round(time.monotonic() - started)
            for path, text in tests.items():             # put the original tests back
                path.write_bytes(text)
            good, now = (run_project_tests(folder_, sys.executable) for folder_ in (Path(folder) / "published", project))
            solved = now.passed and now.passes >= good.passes      # tests that only skip now do not count
            left = differences(Path(folder) / "published", project)
        records.append({"id": name, "bug": bug, "solved": solved, "agent_status": status, "steps": steps, "edits": edits,
                        "seconds": seconds, "log": log, "problem": problem, "left": left, "doubts": doubts, "calls": recorder.calls})
        kind = (bug or {}).get("kind", "")
        same = " (same as published)" if solved and not left else ""
        print(f"{name:15} {kind:12} {'SOLVED' if solved else 'no    '}{same} agent:{status:8} steps {steps:2} edits {len(edits)} "
              f"{seconds}s {f'hints {len(doubts)} ' if doubts else ''}{problem}", flush=True)
        (Path(__file__).parent / "results" / f"real-{label}.json").write_text(json.dumps(records, indent=1), encoding="utf-8")
    backend.close()
    print(f"{label}: solved {sum(r['solved'] for r in records)}/{len(records)}")


if __name__ == "__main__":
    main()
