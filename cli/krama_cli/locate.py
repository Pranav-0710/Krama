"""Find where a bug probably is, for projects too big to read file by file.

The tests run once more with a small pytest plugin that notes which of the
project's functions each test runs. A function that the failing tests run and
the passing tests mostly do not is a likely suspect ("spectrum-based fault
localization"; the score is the Ochiai formula). A function where the error was
raised counts as more suspect too. No model is needed for any of this.

Then the simplest failing test runs alone, noting which lines it runs and the
values on them: the mistake that makes it fail must be on one of those lines.
"""

import ast
import json
import math
import shutil
import subprocess
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from krama_cli.check import run_contained

LARGE_PROJECT = 300      # lines of code (tests not counted): from here on, a project is "large"
CODE_LINES = 150         # at most this many lines of suspect code are shown
MOST_SHOWN = 4           # ... from at most this many functions
MOST_NAMED = 8           # further suspects, by name only
TEST_LINES = 40          # lines of the failing test shown
TIME_LIMIT = 120         # noting the calls makes the tests slower

PLUGIN_NAME = "krama_trace_plugin"
PLUGIN = '''
import json, os, sys, threading
import pytest

ROOT = os.path.dirname(os.path.abspath(__file__))
seen, runs, failed, raised, places = {}, {}, set(), {}, {}

def inside(path):
    path = os.path.abspath(str(path))
    if path.startswith(ROOT + os.sep) and path != os.path.abspath(__file__):
        return os.path.relpath(path, ROOT).replace(os.sep, "/")

def note_call(frame, event, arg):
    if event == "call":
        seen[id(frame.f_code)] = frame.f_code

@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item, nextitem):
    seen.clear()
    threading.setprofile(note_call)
    sys.setprofile(note_call)
    yield
    sys.setprofile(None)
    threading.setprofile(None)
    calls = {(inside(code.co_filename), code.co_firstlineno) for code in list(seen.values())}
    runs[item.nodeid] = sorted(call for call in calls if call[0])
    code = getattr(getattr(item, "function", None), "__code__", None)
    if code and inside(code.co_filename):
        places[item.nodeid] = [inside(code.co_filename), code.co_firstlineno]

def pytest_runtest_logreport(report):
    if report.failed:
        failed.add(report.nodeid)

def pytest_exception_interact(node, call, report):
    steps = [(inside(step.path), step.lineno + 1) for step in call.excinfo.traceback]
    raised[node.nodeid] = [step for step in steps if step[0]]

def pytest_sessionfinish(session):
    with open(os.path.join(ROOT, "krama_trace.json"), "w", encoding="utf-8") as file:
        json.dump({"runs": runs, "failed": sorted(failed), "raised": raised, "places": places}, file)
'''

WATCH_NAME = "krama_watch_plugin"
WATCH = '''
import ast, json, os, re, sys
import pytest

ROOT = os.path.dirname(os.path.abspath(__file__))
MOST_VALUES = 3
files, notes = {}, {}

def lines_of(path):
    """[(text, names the line sets)] of one of the project's files, or None for other files."""
    if path not in files:
        full, files[path] = os.path.abspath(path), None
        if full.startswith(ROOT + os.sep) and full != os.path.abspath(__file__) and full.endswith(".py"):
            with open(full, encoding="utf-8", errors="replace") as file:
                text = file.read()
            sets = {}
            for node in ast.walk(ast.parse(text)):
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                    sets.setdefault(node.lineno, set()).add(node.id)
            lines = [(line, sets.get(number, set())) for number, line in enumerate(text.splitlines(), 1)]
            files[path] = (os.path.relpath(full, ROOT).replace(os.sep, "/"), lines)
    return files[path]

def plain(value, depth=0):
    """Only plain values: printing other objects could run the project's code."""
    if value is None or type(value) in (bool, int, float, str, bytes):
        return True
    if type(value) in (list, tuple, set) and depth < 2 and len(value) < 9:
        return all(plain(part, depth + 1) for part in value)
    if type(value) is dict and depth < 2 and len(value) < 9:
        return all(plain(key, 2) and plain(part, depth + 1) for key, part in value.items())
    return False

def words(name, value):
    if not plain(value):
        return None
    text = repr(value)
    return f"{name} = {text if len(text) <= 50 else text[:47] + '...'}"

def look(frame, names):
    found = [words(name, frame.f_locals[name]) for name in names if name in frame.f_locals]
    return [text for text in found if text]

def note(path, line, texts):
    kept = notes.setdefault(path, {}).setdefault(line, [])
    text = ", ".join(texts)
    if text and text not in kept and len(kept) < MOST_VALUES:
        kept.append(text)

def follow(frame, event, arg):
    if event != "call":
        return
    file = lines_of(frame.f_code.co_filename)
    if file is None:
        return
    path, lines = file
    note(path, frame.f_code.co_firstlineno, [])
    last = [None, []]                  # the line running now, and the values it used

    def finish(extra=()):
        if last[0]:
            note(path, last[0], last[1] + look(frame, sorted(lines[last[0] - 1][1])) + list(extra))

    def step(frame, event, arg):
        if event == "line":
            finish()
            line = frame.f_lineno
            text, sets = lines[line - 1] if line <= len(lines) else ("", set())
            used = [name for name in dict.fromkeys(re.findall(r"(?<![.\\w])[A-Za-z_]\\w*", text)) if name not in sets]
            values = look(frame, used)
            own = getattr(frame.f_locals.get("self"), "__dict__", {})
            for name in dict.fromkeys(re.findall(r"\\bself\\.(\\w+)\\b(?!\\()", text)):
                if name in own and words("self." + name, own[name]):
                    values.append(words("self." + name, own[name]))
            last[:] = [line, values]
        elif event == "return":
            result = words("returns", arg) if arg is not None else None
            finish([result.replace(" = ", " ", 1)] if result else [])
            last[0] = None
        return step
    return step

@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item, nextitem):
    sys.settrace(follow)
    yield
    sys.settrace(None)

def pytest_sessionfinish(session):
    with open(os.path.join(ROOT, "krama_watch.json"), "w", encoding="utf-8") as file:
        json.dump(notes, file)
'''


@dataclass
class Clues:
    """What the tests say about a bug."""
    test: str = ""                                  # the id of the simplest failing test
    source: str = ""                                # its code
    output: str = ""                                # how it fails, run alone
    ranked: list = field(default_factory=list)      # see rank()
    values: dict = field(default_factory=dict)      # path -> {line it ran: [values there]}


def is_large(project):
    from krama_cli.agent import is_test_file, list_files
    total = 0
    for name in list_files(project):
        if name.endswith(".py") and not is_test_file(name):
            total += len((Path(project) / name).read_text(encoding="utf-8", errors="replace").splitlines())
            if total > LARGE_PROJECT:
                return True
    return False


def functions_in(text):
    """[(first line, last line, name)] of every function; the first line includes decorators."""
    found = []

    def look(node, prefix):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = f"{prefix}{child.name}"
                if not isinstance(child, ast.ClassDef):
                    first = min([child.lineno] + [d.lineno for d in child.decorator_list])
                    found.append((first, child.end_lineno, name))
                look(child, name + ".")
            else:
                look(child, prefix)

    try:
        look(ast.parse(text), "")
    except SyntaxError:
        return []
    return found


def function_at(functions, line):
    """The innermost function holding this line, or None."""
    holding = [f for f in functions if f[0] <= line <= f[1]]
    return max(holding, key=lambda f: (f[0], -f[1])) if holding else None


def run_plugin(project, python, name, code, result, only=()):
    """Run the tests with a plugin of krama's. (what the plugin wrote, pytest's output), or (None, "")."""
    from krama_cli.agent import SKIP, pytest_args, tidy_output
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        copy = Path(folder) / "project"
        shutil.copytree(project, copy, ignore=shutil.ignore_patterns(*SKIP))
        (copy / f"{name}.py").write_text(code, encoding="utf-8")
        try:
            _, output = run_contained(copy, python, args=[*pytest_args(copy), "-p", name, *only],
                                      timeout=TIME_LIMIT, all_output=True)
            found = json.loads((copy / result).read_text(encoding="utf-8"))
            return found, "\n".join(tidy_output(output, folder))
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None, ""


def trace(project, python):
    """Run the tests noting which functions each one runs. None if that did not work."""
    return run_plugin(project, python, PLUGIN_NAME, PLUGIN, "krama_trace.json")[0]


def watch(project, python, test):
    """Run one test alone, noting its lines and their values: ({path: {line: [values]}}, how it failed)."""
    found, output = run_plugin(project, python, WATCH_NAME, WATCH, "krama_watch.json", [test])
    return {path: {int(line): values for line, values in lines.items()} for path, lines in (found or {}).items()}, output


def lines_run(text, ran):
    """The line numbers of every statement that has a line in `ran` (for an `if` or `def`: its first part only)."""
    found = set()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, (ast.stmt, ast.ExceptHandler)):
            body = getattr(node, "body", None)
            last = max(node.lineno, body[0].lineno - 1) if isinstance(body, list) and body else node.end_lineno
            decorators = [d.lineno for d in getattr(node, "decorator_list", [])]
            if any(line in ran for line in range(min([node.lineno, *decorators]), last + 1)):
                found.update(range(node.lineno, last + 1))
    return found


def rank(project, data):
    """[(score, path, (first, last, name))], the most suspect function first."""
    from krama_cli.agent import is_test_file
    functions = {}

    def lookup(path, line):
        if is_test_file(path) or Path(path).name == "conftest.py":
            return None
        if path not in functions:
            file = Path(project) / path
            functions[path] = functions_in(file.read_text(encoding="utf-8", errors="replace")) if file.is_file() else []
        found = function_at(functions[path], line)
        return (path, found) if found else None

    failed = set(data["failed"])
    if not failed:
        return []
    in_failing, in_passing, raised_in = Counter(), Counter(), Counter()
    for test, calls in data["runs"].items():
        for place in {lookup(path, line) for path, line in calls} - {None}:
            (in_failing if test in failed else in_passing)[place] += 1
    for steps in data["raised"].values():
        places = [place for place in (lookup(path, line) for path, line in steps) if place]
        if places:
            raised_in[places[-1]] += 1          # the last step in the project is where it was raised
    scored = []
    for place, count in in_failing.items():
        if place[1][2].endswith("__repr__"):
            continue                            # pytest itself calls these, to print a failure
        score = count / math.sqrt(len(failed) * (count + in_passing[place])) + raised_in[place] / len(failed)
        scored.append((score, *place))
    return sorted(scored, key=lambda s: (-s[0], s[1], s[2]))


def numbered_lines(project, path, first, last):
    lines = (Path(project) / path).read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(f"{number:4} | {lines[number - 1]}" for number in range(first, min(last, len(lines)) + 1))


def show(project, path, first, last, most):
    end = min(last, first + most - 1)
    text = numbered_lines(project, path, first, end)
    return text + (f"\n... (goes on to line {last}: read_file with \"line\": {end + 1})" if end < last else "")


def find_clues(project, python):
    """Everything the tests say about the bug. Empty clues if nothing could be found."""
    data = trace(project, python)
    if not data or not data["failed"]:
        return Clues()
    # The simplest failing test: the one that runs the fewest of the project's functions.
    test = min(data["failed"], key=lambda name: (len(data["runs"].get(name) or [0] * 999), name))
    clues = Clues(test, ranked=rank(project, data))
    if test in data["places"]:
        path, line = data["places"][test]
        text = (Path(project) / path).read_text(encoding="utf-8", errors="replace")
        found = function_at(functions_in(text), line)
        if found:
            clues.source = f"A failing test, in {path}:\n" + show(project, path, found[0], found[1], TEST_LINES)
    return clues


def suspects(project, python):
    """Text for the model: a failing test, and the code most likely to hold the bug. "" if unknown."""
    clues = find_clues(project, python)
    failing_test, ranked = clues.source, clues.ranked
    room, shown, parts = CODE_LINES, [], []
    for _, path, (first, last, name) in ranked:
        if len(shown) == MOST_SHOWN or room < 10:
            break
        if any(path == p and f <= first and last <= l for p, f, l in shown):
            continue                            # already seen, inside a bigger function
        parts.append(f"{name} in {path}:\n" + show(project, path, first, last, room))
        room -= min(room, last - first + 1)
        shown.append((path, first, last))
    if shown:
        parts.insert(0, "The failing tests run these functions, and most passing tests do not. "
                        "The bug is probably in one of them (the most likely first):")
    more = [f"{name} ({path} line {first})" for _, path, (first, last, name) in ranked
            if (path, first, last) not in shown][:MOST_NAMED]
    if more:
        parts.append("The failing tests also run: " + ", ".join(more))
    return "\n\n".join(([failing_test] if failing_test else []) + parts)
