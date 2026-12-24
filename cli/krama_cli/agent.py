"""The guided agent: `krama fix` makes a project's tests pass.

"Guided" means krama, not the model, runs the steps:
    1. krama lists the files and runs the tests, and shows Krama the results.
    2. Each turn, Krama picks ONE small action. Its reply is forced into a
       fixed JSON shape (a schema), so it can always be read:
           read_file        look at a file
           replace_in_file  change one exact piece of text in a file
           create_file      add a new file
           run_tests        run the tests again
           finish           stop and say why
           find             (large projects only) search all files for some text
    3. After every change, krama runs the tests itself. When they all pass,
       the job is done.

In a large project (over 300 lines of code) with failing tests, krama first
works out which functions the bug is probably in (locate.py) and asks for a fix
of one at a time (repair.py). Only if that does not work does Krama pick its own
steps as above. There, read_file can start at any line, and a change that makes
more tests fail is undone.

If krama stops without solving the task and its changes did not help the tests,
it puts your files back as they were.

When the tests pass, krama still looks for signs that the fix is wrong
(doubts.py), because tests only notice what they check.

Safety:
    - Every change is shown to you as a diff and needs your yes (default: no).
    - A copy of each file is saved in .krama/backups/ before it is changed.
    - Test files can never be changed, so "fix the tests" is not possible.
    - Files outside the project folder can never be read or changed.
    - Tests run on a copy of the project, in the same limited process as the
      self-check (no secrets, time and memory limits).
"""

import difflib
import json
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from krama_cli.check import run_contained
from krama_cli.doubts import find_doubts
from krama_cli.locate import functions_in, is_large, suspects

TOOLS = ["read_file", "replace_in_file", "create_file", "run_tests", "finish"]
STEP_SCHEMA = {
    "type": "object",
    "properties": {
        "thought": {"type": "string", "maxLength": 300},
        "tool": {"enum": TOOLS},
        "path": {"type": "string"},
        "old": {"type": "string"},
        "new": {"type": "string"},
        "summary": {"type": "string"},
    },
    "required": ["thought", "tool"],
}

AGENT_SYSTEM = """You are Krama, a careful Python coding assistant working inside a small project.
Each turn, reply with one JSON action:
  {"thought": "...", "tool": "read_file", "path": "file.py"}
  {"thought": "...", "tool": "replace_in_file", "path": "file.py", "old": "exact text now in the file", "new": "text to put there"}
  {"thought": "...", "tool": "create_file", "path": "new.py", "new": "the whole file"}
  {"thought": "...", "tool": "run_tests"}
  {"thought": "...", "tool": "finish", "summary": "what you did, or why you stopped"}
Rules:
- Read a file before changing it. `old` must be copied exactly from the file, and should be short: just the lines that change.
- To add new code at the end of a file, leave `old` empty: `new` is then added after the last line.
- Never change test files (test_*.py); fix the code so the tests pass.
- After each change the tests run by themselves.
- Keep "thought" to one short sentence."""

LARGE_SYSTEM = AGENT_SYSTEM.replace("inside a small project", "inside a project").replace("Rules:\n", """  {"thought": "...", "tool": "find", "old": "text to look for in all files"}
This project is large. For a long file, give read_file a line to start at: {"thought": "...", "tool": "read_file", "path": "file.py", "line": 200}
Rules:
- First work out which line gives the wrong result, then change only that. Most bugs are one small mistake.
""")
LARGE_SCHEMA = {**STEP_SCHEMA, "properties": {**STEP_SCHEMA["properties"], "tool": {"enum": TOOLS + ["find"]},
                                              "line": {"type": "integer"}}}

SKIP = {".git", ".krama", "__pycache__", ".venv", "venv", "node_modules", ".pytest_cache"}
MAX_FILE_LINES = 300
MAX_TEST_LINES = 40
NO_PYTEST = "pytest is not installed."
TEST_TIME_LIMIT = 60
WINDOW_LINES = 120       # read_file with a line shows this many lines
MOST_FOUND = 25          # find shows at most this many lines
RECENT_READ = 4          # a file read this many steps ago is still in the prompt (it keeps the last 12 messages)
WASTED_LIMIT = 3         # refused steps in a row before krama tells the model plainly to change a file
LARGE_TIME_LIMIT = 20 * 60   # seconds for a large project. The slowest fix so far took 6 minutes, and one miss 2 hours
ADD_TIME_LIMIT = 10 * 60     # seconds more, to look for missing lines when nothing else worked


@dataclass
class AgentResult:
    status: str                  # "solved", "stopped" or "gave up"
    summary: str
    steps: int
    edits: list = field(default_factory=list)       # paths changed
    log: list = field(default_factory=list)         # one line per step
    doubts: list = field(default_factory=list)      # why a fix that passes the tests may still be wrong


def is_test_file(path):
    name = Path(path).name
    return name.startswith("test_") or name.endswith("_test.py") or "tests" in Path(path).parts


def list_files(project):
    files = []
    for path in sorted(Path(project).rglob("*")):
        relative = path.relative_to(project)
        if path.is_file() and not (set(relative.parts) & SKIP) and path.suffix in (".py", ".txt", ".md", ".toml", ".cfg", ".ini", ".json"):
            files.append(relative.as_posix())
    return files


def inside(project, path):
    """The full path for `path`, or None if it points outside the project."""
    if not path:
        return None
    project = Path(project).resolve()
    full = (project / path).resolve()
    if not full.is_relative_to(project) or set(full.relative_to(project).parts) & SKIP:
        return None
    return full


@dataclass
class TestRun:
    __test__ = False         # not a test class, whatever pytest makes of the name
    passed: bool
    output: str
    failures: int = 0        # how many tests failed or had errors
    passes: int = 0
    skips: int = 0


def is_worse(tests, before):
    """Fewer passing tests, too: when a file cannot even be loaded, pytest counts just one error."""
    return tests.passes < before.passes or (tests.failures > before.failures and tests.passes == before.passes)


def is_better(tests, before):
    return tests.passed or (not is_worse(tests, before)
                            and (tests.failures < before.failures or tests.passes > before.passes))


def hides_tests(tests, at_start):
    """Nothing failed, but only because a change made tests skip that ran before (a wrong
    path, for example: "skip if this file is missing"). pytest calls that a pass."""
    if tests.failures or not (tests.passed or tests.skips) or not at_start or not at_start.failures:
        return False
    return tests.passes < at_start.passes or (tests.skips > at_start.skips
                                              and tests.passes < at_start.passes + at_start.failures)


def pytest_args(project):
    # Short tracebacks and no warnings: the last MAX_TEST_LINES lines should show
    # the failing test, not library internals. (-W ignore: a library's deprecation
    # warning once made the 7B try to "fix" the test file instead of its own error.)
    args = ["-W", "ignore", "-m", "pytest", "-q", "--no-header", "--tb=short", "-p", "no:cacheprovider", "-p", "no:warnings"]
    # Many projects keep their code in src/, where tests can only import it once it is
    # installed. Pointing pytest at src/ tests this copy, with nothing to install.
    return args + (["-o", "pythonpath=src ."] if (Path(project) / "src").is_dir() else [])


def tidy_output(output, folder):
    """pytest's lines, with the project's own files as plain names and without library steps."""
    # A test that changes the current folder makes pytest print the project's own files as
    # ..\\..\\Temp\\tmpabc\\project\\app.py: cut that back to app.py, or they look like library files.
    own = re.compile(r"(?m)^.*" + re.escape(Path(folder).name) + r"[\\/]project[\\/](?=.*:\d+: in )")
    return hide_library_frames(own.sub("", output).strip().splitlines())


def run_project_tests(project, python, changes=None, only=None):
    """Run pytest on a copy of the project, in the limited process.
    `changes` ({path: new text}) are made in the copy only; `only` is the id of one test to run."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        copy = Path(folder) / "project"
        shutil.copytree(project, copy, ignore=shutil.ignore_patterns(*SKIP))
        for path, text in (changes or {}).items():
            (copy / path).write_text(text, encoding="utf-8")
        try:
            code, output = run_contained(copy, python, args=pytest_args(copy) + ([only] if only else []), timeout=TEST_TIME_LIMIT, all_output=True)
        except subprocess.TimeoutExpired:
            return TestRun(False, f"the tests were still running after {TEST_TIME_LIMIT} seconds")
        except OSError as error:
            return TestRun(False, f"the tests could not run ({error})")
    if "No module named pytest" in output:
        return TestRun(False, f"{NO_PYTEST} Install it with: python -m pip install pytest")
    lines = tidy_output(output, folder)
    counts = re.findall(r"(\d+) (?:failed|errors?)\b", lines[-1]) if lines else []
    passes = re.findall(r"(\d+) passed\b", lines[-1]) if lines else []
    skips = re.findall(r"(\d+) skipped\b", lines[-1]) if lines else []
    if len(lines) > MAX_TEST_LINES and is_large(project):
        lines = first_failures(lines)
    return TestRun(code == 0, "\n".join(lines[-MAX_TEST_LINES:]), sum(map(int, counts)), sum(map(int, passes)),
                   sum(map(int, skips)))


def first_failures(lines):
    """The start of the failures and the final count. With many failures the last lines are
    only a list of names, and what went wrong is lost."""
    start = next((n for n, line in enumerate(lines) if re.match(r"=+ (FAILURES|ERRORS) =+", line)), None)
    if start is None:
        return lines
    return lines[start:start + MAX_TEST_LINES - 2] + ["...", lines[-1]]


OUTSIDE_STEP = re.compile(r"^(\.\.[\\/]|[A-Za-z]:[\\/]|/|<frozen ).*:\d+: in \S")


def error_lines(output, most=6):
    """The lines that say what went wrong (pytest starts them with 'E '), else the last lines."""
    found = [line for line in output.splitlines() if line.startswith("E ")]
    return "\n".join(found[:most] if found else output.splitlines()[-most:])


def hide_library_frames(lines):
    """Drop traceback steps outside the project (Python itself, FastAPI, pytest...):
    they push the lines that matter out of view. With --tb=short a step is a
    'path:line: in name' line and the indented lines under it. Project files
    show as plain names (app.py:12); anything else starts with ..\\, C:\\ or /."""
    kept, hidden, skipping = [], 0, False
    for line in lines:
        if OUTSIDE_STEP.match(line):
            hidden, skipping = hidden + 1, True
            continue
        if skipping and line.startswith(" "):
            continue
        skipping = False
        if hidden:
            kept.append(f"({hidden} steps outside the project hidden)")
            hidden = 0
        kept.append(line)
    return kept


def backup(project, full):
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = Path(project) / ".krama" / "backups" / stamp / full.relative_to(Path(project).resolve())
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(full, target)


def write_text(full, text):
    """Write a file, keeping the line endings it had (Windows would turn every \\n into \\r\\n,
    and git would then show the whole file as changed)."""
    ending = b"\r\n" if full.exists() and b"\r\n" in full.read_bytes() else b"\n"
    full.write_bytes(text.encode("utf-8").replace(b"\n", ending))


def window(text, line):
    """Part of a long file: from `line`, or without one, where its functions are."""
    lines = text.splitlines()
    if not line:
        names = "\n".join(f"  line {first}: {name}" for first, _, name in functions_in(text)[:80])
        return f"This file has {len(lines)} lines. Read part of it with \"line\". Its functions:\n{names}"
    first = max(1, min(line, len(lines) - 10))
    last = min(len(lines), first + WINDOW_LINES - 1)
    shown = "\n".join(f"{number:4} | {lines[number - 1]}" for number in range(first, last + 1))
    return shown + (f"\n... ({len(lines) - last} more lines: use \"line\": {last + 1})" if last < len(lines) else "")


def numbered(text):
    lines = text.splitlines()
    shown = "\n".join(f"{number:4} | {line}" for number, line in enumerate(lines[:MAX_FILE_LINES], 1))
    if len(lines) > MAX_FILE_LINES:
        shown += f"\n... ({len(lines) - MAX_FILE_LINES} more lines not shown)"
    return shown


class Tools:
    """The actions Krama may take. Each returns text that is shown to Krama."""

    def __init__(self, project, python, approve, say):
        self.project, self.python, self.approve, self.say = Path(project), python, approve, say
        self.large = is_large(project)
        self.edits = []
        self.last_tests = None
        self.at_start = None  # the tests before any change
        self.originals = {}  # a changed path -> its bytes at the start (None: krama created it)
        self.failed = {}     # a path -> {a version of the file the tests failed with: how they failed}

    def test_all(self, changes=None, project=None):
        """Run all the tests (of `project`, a copy, if given), with `changes` made on a copy only.
        Tests that no longer run do not count as passing."""
        tests = run_project_tests(project or self.project, self.python, changes)
        if hides_tests(tests, self.at_start):
            now = f"{tests.passes} tests pass and {tests.skips} are skipped"
            tests = TestRun(False, f"{tests.output}\nE   No test fails, but some no longer run: {now}. Before, "
                                   f"{self.at_start.passes} passed, {self.at_start.failures} failed and "
                                   f"{self.at_start.skips} were skipped. That is not a fix: the tests must run and pass.",
                            self.at_start.failures, tests.passes, tests.skips)
        return tests

    def read_file(self, action):
        full = inside(self.project, action.get("path"))
        if full is None or not full.is_file():
            return f"There is no file called {action.get('path')!r}. Files: {', '.join(list_files(self.project))}"
        text = full.read_text(encoding="utf-8", errors="replace")
        if self.large and (action.get("line") or len(text.splitlines()) > MAX_FILE_LINES):
            return f"{action['path']}:\n" + window(text, action.get("line"))
        return f"{action['path']}:\n" + numbered(text)

    def find(self, action):
        wanted = (action.get("old") or "").strip()
        if not wanted:
            return "Put the text to look for in `old`."
        found = []
        for name in list_files(self.project):
            if name.endswith(".py"):
                text = (self.project / name).read_text(encoding="utf-8", errors="replace")
                found += [f"{name}:{number}: {line.strip()[:150]}"
                          for number, line in enumerate(text.splitlines(), 1) if wanted in line]
        if not found:
            return f"{wanted!r} is not in any .py file."
        return "\n".join(found[:MOST_FOUND]) + (f"\n... and {len(found) - MOST_FOUND} more" if len(found) > MOST_FOUND else "")

    def _change(self, path, before, after):
        """Show the diff, ask, back up, write. Returns text for Krama."""
        if after in self.failed.get(path, {}):
            # A fix, its undo, the same fix again...: a loop that only uses up steps.
            return (f"This change would make {path} exactly the same as after an earlier change, "
                    f"and the tests failed then:\n{self.failed[path][after]}\n"
                    f"That version does not work. Read {path} again and look for a different cause.")
        diff = "".join(difflib.unified_diff(before.splitlines(True), after.splitlines(True),
                                            f"a/{path}", f"b/{path}"))
        if not self.approve(path, diff):
            return "The user said no to this change. Try a different change, or finish."
        full = inside(self.project, path)
        if full.exists():
            backup(self.project, full)
        full.parent.mkdir(parents=True, exist_ok=True)
        tests_before, existed = self.last_tests, full.exists()
        self.originals.setdefault(path, full.read_bytes() if existed else None)
        write_text(full, after)
        self.edits.append(path)
        self.last_tests = self.test_all()
        if not self.last_tests.passed:
            self.failed.setdefault(path, {})[after] = error_lines(self.last_tests.output)
        if self.large and existed and tests_before and tests_before.failures and is_worse(self.last_tests, tests_before):
            # In a big project a wrong guess breaks other things, and the model then chases those.
            worse, self.last_tests = self.last_tests, tests_before
            write_text(full, before)
            self.edits.pop()
            self.say(f"  more tests failed ({worse.failures}, before {tests_before.failures}): {path} was put back")
            return (f"This change made it worse: {worse.failures} tests failed and {worse.passes} passed, "
                    f"before it {tests_before.failures} failed and {tests_before.passes} passed. "
                    f"krama put {path} back as it was. The errors were:\n{error_lines(worse.output)}\n"
                    "The bug is somewhere else, or needs a different change.")
        verdict = "All tests pass." if self.last_tests.passed else "Tests still fail:"
        return f"Changed {path}. {verdict}\n{self.last_tests.output}"

    def replace_file(self, path, text):
        """Make a change that krama already tried on a copy."""
        return self._change(path, (self.project / path).read_text(encoding="utf-8", errors="replace"), text)

    def put_back(self):
        """Undo every change. What krama had made is kept in .krama/backups/."""
        for path, content in self.originals.items():
            full = inside(self.project, path)
            if full.exists():
                backup(self.project, full)
            if content is None:
                full.unlink(missing_ok=True)
            else:
                full.write_bytes(content)
        self.edits.clear()

    def changes(self):
        """{path: (the text at the start, the text now)} of the changed files (not of new ones)."""
        return {path: (content.decode("utf-8", errors="replace"),
                       (self.project / path).read_text(encoding="utf-8", errors="replace"))
                for path, content in self.originals.items() if content is not None and (self.project / path).exists()}

    def write_originals(self, folder):
        """Make `folder`, a copy of the project, as the project was before any change."""
        for path, content in self.originals.items():
            if content is None:
                (folder / path).unlink(missing_ok=True)
            else:
                (folder / path).write_bytes(content)

    def use(self, changes, from_start):
        """Make changes {path: new text} that were tried on a copy, in place of all the earlier
        ones if `from_start`. If they do not help more (or the user says no), all stays as it is."""
        files = {path: inside(self.project, path) for path in {**self.originals, **changes}}
        now = {full: full.read_bytes() if full.exists() else None for full in files.values()}
        edits, tests = list(self.edits), self.last_tests
        if from_start and self.edits:
            self.put_back()
            self.last_tests = self.at_start
        for path, text in changes.items():
            self.replace_file(path, text)
        if is_better(self.last_tests, tests):
            return True
        for full, content in now.items():
            if content is None:
                full.unlink(missing_ok=True)
            else:
                full.write_bytes(content)
        self.edits[:], self.last_tests = edits, tests
        return False

    def replace_in_file(self, action):
        path = action.get("path", "")
        full = inside(self.project, path)
        if full is None or not full.is_file():
            return f"There is no file called {path!r}."
        if is_test_file(path):
            return "Test files cannot be changed. Change the code so the tests pass."
        old, new = action.get("old", ""), action.get("new", "")
        text = full.read_text(encoding="utf-8", errors="replace")
        if not old:                                    # empty `old` means: add `new` at the end
            if not new.strip():
                return "Both `old` and `new` are empty, so there is nothing to change."
            if not text.strip():                       # an empty file: the new code is all of it
                return self._change(path, text, new.strip("\n") + "\n")
            gap = "\n" if new.startswith((" ", "\t")) else "\n\n"     # inside a class, or a new top-level block
            return self._change(path, text, text.rstrip("\n") + "\n" + gap + new.strip("\n") + "\n")
        if old == new:
            return ("`old` and `new` are the same, so nothing would change. If that line is right, the bug is in "
                    "another line: look at the conditions and calculations around it.")
        count = text.count(old)
        if count > 1:
            return f"That `old` text appears {count} times in {path}. Include more lines so it appears once."
        if count == 1:
            start = text.index(old)
            before = text[text.rfind("\n", 0, start) + 1:start]
            if before and not before.strip() and "\n" in new:
                # `old` was copied without its line's leading spaces. A plain replace would
                # indent only the first new line, so match whole lines and indent them all.
                changed = tolerant_replace(text, old, new)
                if changed is not None:
                    return self._change(path, text, changed)
            return self._change(path, text, text.replace(old, new, 1))
        changed = tolerant_replace(text, old, new)     # right lines, wrong spaces in front?
        if changed is None:
            return f"That `old` text is not in {path}. " + why_not_found(text, old)
        return self._change(path, text, changed)

    def create_file(self, action):
        path = action.get("path", "")
        full = inside(self.project, path)
        if full is None or not path.endswith(".py"):
            return "New files must be .py files inside the project."
        if full.exists():
            return f"{path} already exists. Use replace_in_file to change it."
        if is_test_file(path):
            return "Test files cannot be created or changed."
        return self._change(path, "", action.get("new", ""))

    def run_tests(self, action):
        self.last_tests = self.test_all()
        return ("All tests pass.\n" if self.last_tests.passed else "Tests fail:\n") + self.last_tests.output


def indent_of(line):
    return len(line) - len(line.lstrip(" "))


def tolerant_replace(text, old, new):
    """Replace `old` with `new` in `text` while ignoring indentation mistakes.

    Small models often copy the right lines with the wrong number of spaces
    in front. This finds the one place where the lines match once leading
    spaces are ignored (blank lines are skipped), and moves the new lines'
    indentation by the same amount the copied lines were off.
    Returns the new text, or None if there is not exactly one such place.
    """
    file_lines = text.split("\n")
    old_lines = [line for line in old.split("\n") if line.strip()]
    if not old_lines:
        return None
    wanted = [line.strip() for line in old_lines]
    filled = [(number, line) for number, line in enumerate(file_lines) if line.strip()]
    matches = [start for start in range(len(filled) - len(wanted) + 1)
               if [line.strip() for _, line in filled[start:start + len(wanted)]] == wanted]
    if len(matches) != 1:
        return None
    window = filled[matches[0]:matches[0] + len(wanted)]
    shifts = [indent_of(file_line) - indent_of(old_line) for (_, file_line), old_line in zip(window, old_lines)]

    # Give each new line the shift of the old line it matches, else of the last one matched.
    fixed, shift, next_old = [], shifts[0], 0
    for line in new.split("\n"):
        for position in range(next_old, len(wanted)):
            if line.strip() and line.strip() == wanted[position]:
                shift, next_old = shifts[position], position + 1
                break
        fixed.append(" " * max(0, indent_of(line) + shift) + line.lstrip(" ") if line.strip() else line)

    first, last = window[0][0], window[-1][0]
    return "\n".join(file_lines[:first] + "\n".join(fixed).split("\n") + file_lines[last + 1:])


def why_not_found(text, old):
    """Say what is wrong with an `old` that is not in the file, so the next try can be right.

    Small models often skip a line in the middle (like the `def` under a
    decorator) or change a line a little. Showing the exact lines helps more
    than "not found".
    """
    file_lines = text.split("\n")
    stripped = [line.strip() for line in file_lines]
    wanted = [line.strip() for line in old.split("\n") if line.strip()]
    missing = [line for line in wanted if line not in stripped]
    if missing:
        shown = "\n".join(f"  {line}" for line in missing[:3])
        return (f"These lines of `old` are not in the file:\n{shown}\n"
                "Read the file again and copy the lines exactly, without the line numbers and the `|`.")
    positions, start = [], 0
    for line in wanted:                       # where each line is, looking forward from the last one
        found = stripped.index(line, start) if line in stripped[start:] else stripped.index(line)
        positions.append(found)
        start = found + 1
    first, last = min(positions), max(positions)
    if last - first + 1 > 30:
        return "Copy the lines exactly as they are in the file, one after the other, without the line numbers."
    block = "\n".join(file_lines[first:last + 1])
    return (f"Every line of `old` is in the file, but not one after the other: lines in between are missing. "
            f"Lines {first + 1} to {last + 1} are exactly:\n{block}\n"
            "Copy every line in between too (`new` must keep them, if they should stay).")


def short(action):
    tool = action.get("tool")
    if tool in ("read_file", "replace_in_file", "create_file"):
        return f"{tool} {action.get('path', '')}"
    return tool or "?"


# Status codes were the 7B's most common FastAPI mistake: it wrote Flask's `return data, 201`,
# which FastAPI sends as a list with status 200. So FastAPI projects get this reminder.
FASTAPI_NOTE = """FastAPI reminder:
- Returning a number (`return 204`) or a pair (`return data, 201`) does not set the status code in FastAPI. Set a route's success code in its decorator: @app.post("/books", status_code=201)
- For an error answer, raise HTTPException(status_code=404, detail="Not found"); import HTTPException from fastapi."""


def uses_fastapi(project):
    for name in list_files(project):
        if name.endswith(".py") and not Path(name).name.startswith("test_"):
            try:
                if re.search(r"^\s*(from|import) fastapi\b", (Path(project) / name).read_text(encoding="utf-8"), re.M):
                    return True
            except (OSError, UnicodeDecodeError):
                pass
    return False


def start_message(task, project, tests, likely=""):
    """The first thing Krama is shown: the task, the files and the test results.
    The training data (data/agent_data.py) builds it here too, so the two match."""
    files = "\n".join(f"- {name}" for name in list_files(project))
    note = f"\n\n{FASTAPI_NOTE}" if uses_fastapi(project) else ""
    likely = f"\n\n{likely}" if likely else ""
    return f"Task: {task}\n\nFiles in the project:\n{files}{note}\n\nTest results now:\n{tests.output}{likely}"


def ask(backend, messages, keep=12, schema=STEP_SCHEMA):
    """The model's next action. It sees the task and the last `keep` messages (a short
    prompt); if they still do not fit in the engine, the oldest steps are left out."""
    from krama_cli.backends import PromptTooLong
    while True:
        try:
            return backend.chat(messages[:2] + (messages[2:][-keep:] if keep else []), schema=schema)
        except PromptTooLong:
            if keep <= 0:
                raise
            keep -= 2            # one step is two messages: the action and its result


def run_agent(task, project, backend, python, approve, say=print, max_steps=15, repair=True):
    """Work on `task` in `project` until the tests pass, Krama stops, or steps run out."""
    tools = Tools(project, python, approve, say)
    result = work_on(task, tools, backend, max_steps, repair)
    if result.status == "solved" and tools.edits:
        result.doubts = find_doubts(tools.changes())
    return result


def work_on(task, tools, backend, max_steps, repair):
    project, python, say = tools.project, tools.python, tools.say
    at_start = tools.last_tests = tools.at_start = run_project_tests(project, python)
    if at_start.output.startswith(NO_PYTEST):
        return AgentResult("stopped", at_start.output, 0)     # without tests, the model would only guess
    log = []
    asked = 0
    deadline = time.monotonic() + LARGE_TIME_LIMIT if tools.large else float("inf")
    if repair and tools.large and at_start.failures:
        from krama_cli.repair import repair as repair_suspects
        asked = repair_suspects(task, tools, backend, log, max_steps, deadline)
        if tools.edits and tools.last_tests.passed:
            return AgentResult("solved", "All tests pass.", asked, tools.edits, log)
    result = choose_steps(task, tools, backend, log, asked + 1, max_steps, deadline)
    if repair and tools.large and at_start.failures and not tools.last_tests.passed:
        # Its own steps and time: when it shared those of the search above, bugs that the
        # search used to fix were missed.
        from krama_cli.repair import add_lines
        result.steps += add_lines(tools, backend, log, result.steps + 1, time.monotonic() + ADD_TIME_LIMIT)
        if tools.last_tests.passed:
            return AgentResult("solved", "All tests pass.", result.steps, tools.edits, log)
    if (result.status != "solved" and tools.edits and at_start.failures
            and not is_better(tools.last_tests, at_start)):
        tools.put_back()
        say("  the changes did not help, so your files were put back as they were")
        result.summary += " The changes did not help, so your files were put back as they were."
    return result


def choose_steps(task, tools, backend, log, first_step, max_steps, deadline=float("inf")):
    """The loop where Krama picks each step itself."""
    project, python, say = tools.project, tools.python, tools.say
    likely = ""
    if tools.large and not tools.last_tests.passed:
        say("  finding where the bug could be...")
        likely = suspects(project, python)
    system, schema = (LARGE_SYSTEM, LARGE_SCHEMA) if tools.large else (AGENT_SYSTEM, STEP_SCHEMA)
    messages = [{"role": "system", "content": system},
                {"role": "user", "content": start_message(task, project, tools.last_tests, likely)}]
    tried = {}            # an action (without its thought) -> what it gave back last time
    read_at = {}          # a path -> the step it was last read at, since the last change
    tests_ran_after = len(tools.edits)   # how many changes there had been when the tests last ran
    wasted = 0            # refused steps in a row

    def key_of(action):
        return json.dumps({k: v for k, v in action.items() if k != "thought"}, sort_keys=True)

    def part_of(action):
        """The file, and in a large project where the reading started."""
        return (action.get("path"), action.get("line") if tools.large else None)

    def is_repeat(action, step):
        """The same failed change again, or a file that is still in the prompt and unchanged."""
        tool = action.get("tool")
        if tool in ("replace_in_file", "create_file"):
            return key_of(action) in tried
        return tool == "read_file" and step - read_at.get(part_of(action), -99) <= RECENT_READ

    for step in range(first_step, max_steps + 1):
        if time.monotonic() > deadline:
            return AgentResult("stopped", f"Stopped after {LARGE_TIME_LIMIT // 60} minutes without finishing.",
                               step - 1, tools.edits, log)
        reply = ask(backend, messages, schema=schema)
        try:
            action = json.loads(reply)
            action["tool"]
        except (ValueError, KeyError, TypeError):
            messages += [{"role": "assistant", "content": reply},
                         {"role": "user", "content": "Reply with one JSON action only."}]
            log.append(f"{step}: unreadable reply")
            continue
        tool = action["tool"]

        say(f"  step {step}: {short(action)}  ({str(action.get('thought', ''))[:80]})")
        log.append(f"{step}: {short(action)}")
        if tool == "finish":
            done = tools.last_tests.passed
            return AgentResult("solved" if done else "gave up", str(action.get("summary", "")), step, tools.edits, log)
        handler = getattr(tools, tool, None) if tool in schema["properties"]["tool"]["enum"] else None
        key = key_of(action)
        refused = True
        if is_repeat(action, step) and tool != "read_file":
            # The same change again would fail the same way: say so instead of looping.
            result = ("You already tried exactly this action, and it did not work:\n"
                      f"{tried[key]}\nDo something different: read the file again, change fewer lines, "
                      "or try another fix.")
        elif is_repeat(action, step):
            # Still in the prompt and unchanged: reading it again only goes round in circles.
            result = (f"You read {action.get('path')} at step {read_at[part_of(action)]} and it has not changed "
                      "since. Do not read it again: change a file, or finish.")
        elif tool == "run_tests" and len(tools.edits) == tests_ran_after:
            # Nothing changed since the tests last ran, so they would fail the same way.
            result = ("Nothing has changed since the tests last ran, so they would fail the same way:\n"
                      f"{tools.last_tests.output}\nChange a file with replace_in_file, or finish.")
        else:
            refused = False
            edits_before = len(tools.edits)
            result = handler(action) if handler else f"Unknown tool {tool!r}."
            if len(tools.edits) > edits_before:
                tried.clear()           # a file changed, so earlier failures may now work
                read_at.clear()
            tried[key] = "\n".join(result.splitlines()[:12])
            if tool == "read_file":
                read_at[part_of(action)] = step
            if tool == "run_tests" or len(tools.edits) > edits_before:     # a change runs the tests too
                tests_ran_after = len(tools.edits)
        wasted = wasted + 1 if refused else 0
        if wasted >= WASTED_LIMIT:
            # The model is ignoring the refusals (a small model can circle for all its steps): say it plainly.
            result += (f"\nThat is {wasted} steps in a row that did nothing. Your next step must change a file "
                       "that is not a test file (replace_in_file), or finish.")
            if tools.large:
                # Seeing its own wrong step again and again keeps the model on it. Start over
                # with the task and only this last step.
                del messages[2:]
                read_at.clear()
                result += " Your last idea was wrong, so look at another function or another line."
                wasted = 0
        messages += [{"role": "assistant", "content": reply}, {"role": "user", "content": result}]
        if tools.edits and tools.last_tests.passed:
            return AgentResult("solved", "All tests pass.", step, tools.edits, log)

    return AgentResult("stopped", f"Stopped after {max_steps} steps.", max_steps, tools.edits, log)
