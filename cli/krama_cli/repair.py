"""Fix a bug in a large project one suspect at a time.

Left to choose its own steps in a big project, a small model reads the same
file again and again. So here krama chooses the steps:
    1. locate.py ranks the functions the bug is probably in.
    2. krama runs the simplest failing test alone and notes the lines it runs and
       the values on them. The mistake is on one of those lines.
    3. krama hides one of those lines at a time and lets the model fill the gap, as if
       it wrote the code itself. A small model is much better at this than at saying
       which line is wrong: the tests decide that.
       If no filled gap works, krama shows the model the test and one suspect with
       those values (short functions of the same file go together), and asks for up to
       three small fixes. The model can only choose lines that ran.
    4. krama tries each fix on a copy of the project and runs the tests there.
       Your files are not touched by a fix that does not work.
    5. A fix that makes all the tests pass is shown to you, and needs your yes.
If no suspect gives a fix, the likeliest ones are asked about once more, with
the list of what did not work.

A line can also be missing. add_lines() looks for that when everything else has failed: it
opens a gap between two lines, and lets the model add up to four.
"""

import ast
import json
import re
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from krama_cli.locate import find_clues, function_at, functions_in, lines_run, watch

SHORT_ENOUGH = 60        # suspects of one file go in one question while they have at most this many lines
LONGEST_PART = 100       # a longer function is asked about in parts
FIRST_ROUND = 6          # questions about different code
SECOND_ROUND = 3         # questions about the likeliest code again
OUTPUT_LINES = 25        # of how the test fails
MOST_FIXES = 3           # fixes per question
LINES_AROUND = 60        # of a long function, shown on each side of a gap
MOST_ADDED = 4           # lines in one gap between two lines
ADD_STEPS = 8            # suspects that lines are added to, at most
ADD_ROUND = 3            # ... of them before a half fix is built on

SYSTEM = """You are Krama, a careful Python programmer. A project has a bug: a test fails. You see the test, how it fails, and some of the code it runs.
Lines marked > ran in this test. After `# <-` are the values on that line while it ran (`;` separates different times).
Follow the values and find the line where they go wrong. Then give up to 3 different fixes, the most likely first. Reply with JSON:
{"thought": "which value is wrong, and which line makes it wrong", "fixes": [{"line": 12, "old": "the line now", "new": "the corrected line"}]}
Rules:
- The bug is usually one small mistake: a wrong comparison, a wrong name or number, a missing `not`, a missing step.
- `new` takes the place of the line `old`, so it must be different. It may be a few lines. Leave out the `# <-` values.
- Correct the mistake itself. Do not write code only for the values in the test.
- If all this code is right, give an empty list of fixes: the bug is then in other code."""


def schema(lines):
    """The shape of the answer. The engine then cannot give an `old` that is not one of `lines`."""
    return {"type": "object", "required": ["thought", "fixes"], "properties": {
        "thought": {"type": "string", "maxLength": 500},
        "fixes": {"type": "array", "maxItems": MOST_FIXES, "items": {
            "type": "object", "required": ["line", "old", "new"], "properties": {
                "line": {"type": "integer"}, "old": {"enum": lines}, "new": {"type": "string", "maxLength": 1500}}}}}}


@dataclass
class Question:
    """Some code of one file: [(first line, last line, function name)]."""
    path: str
    parts: list
    tried: list = field(default_factory=list)       # what did not work, in words


def questions(ranked):
    """The suspects, likeliest first, put together into questions."""
    left = []
    for _, path, (first, last, name) in ranked:
        for start in range(first, last + 1, LONGEST_PART):
            left.append((path, (start, min(last, start + LONGEST_PART - 1), name)))
    found, used = [], []

    def seen(path, part):
        return any(path == p and first <= part[0] and part[1] <= last for p, (first, last, _) in used)

    for number, (path, part) in enumerate(left):
        if seen(path, part):
            continue
        question, size = Question(path, [part]), part[1] - part[0] + 1
        used.append((path, part))
        for other, more in left[number + 1:]:
            length = more[1] - more[0] + 1
            if other == path and size + length <= SHORT_ENOUGH and not seen(path, more):
                question.parts.append(more)
                used.append((path, more))
                size += length
        found.append(question)
    return found


def corrected(text, parts, fix):
    """`text` with this fix made inside `parts`, or None if `old` is not there.
    When `old` is there more than once, the one nearest to `line` is meant."""
    from krama_cli.agent import tolerant_replace
    old, new = str(fix.get("old", "")), str(fix.get("new", ""))
    wanted = [line.strip() for line in old.splitlines() if line.strip()]
    if not wanted or old.strip() == new.strip():
        return None
    lines = text.split("\n")
    whole, inside_a_line = [], []
    for first, last, _ in parts:
        numbers = [n for n in range(first - 1, min(last, len(lines))) if lines[n].strip()]
        for at in range(len(numbers) - len(wanted) + 1):
            block = numbers[at:at + len(wanted)]
            if [lines[n].strip() for n in block] == wanted:
                whole.append((block[0], block[-1]))
        if len(wanted) == 1:
            inside_a_line += [n for n in numbers if wanted[0] in lines[n]]
    line = fix.get("line")
    line = line - 1 if isinstance(line, int) else 0
    if whole:
        start, end = min(whole, key=lambda place: abs(place[0] - line))
        if not new.strip():
            changed = []                                  # an empty `new`: the lines go away
        else:
            block = tolerant_replace("\n".join(lines[start:end + 1]), old.strip("\n"), new.strip("\n"))
            if block is None:
                return None
            changed = block.split("\n")
        lines[start:end + 1] = changed
    elif inside_a_line and "\n" not in new.strip():
        at = min(inside_a_line, key=lambda n: abs(n - line))
        lines[at] = lines[at].replace(wanted[0], new.strip(), 1)
    else:
        return None
    return "\n".join(lines)


def choices(text, parts, values):
    """The numbers of the lines a fix may change: code in `parts` that the failing test ran.
    `values` is {line: its values}, or None when that is not known: then any line of code."""
    lines = text.splitlines()
    ran = lines_run(text, set(values)) if values else set(range(1, len(lines) + 1))
    return [n for first, last, _ in parts for n in range(first, min(last, len(lines)) + 1)
            if n in ran and re.search(r"\w", lines[n - 1]) and not lines[n - 1].lstrip().startswith("#")]


def with_values(text, first, last, values):
    """The code with line numbers, a > at each line that ran, and the values there."""
    lines, shown = text.splitlines(), []
    for number in range(first, min(last, len(lines)) + 1):
        found = "; ".join((values or {}).get(number, []))
        shown.append(f"{'>' if number in (values or {}) else ' '}{number:4} | {lines[number - 1]}"
                     + (f"   # <- {found}" if found else ""))
    return "\n".join(shown)


def ask_for_fixes(backend, task, clues, text, question):
    # The code comes last: the engine can then reuse its work on the part before it.
    values = clues.values.get(question.path) if clues.values else None
    code = "\n\n".join(f"{name}:\n{with_values(text, first, last, values)}"
                       for first, last, name in sorted(question.parts))
    prompt = f"Task: {task}\n\n{clues.source}\n\nHow it fails:\n{clues.output}\n\nCode in {question.path}:\n\n{code}"
    if question.tried:
        prompt += ("\n\nThese fixes were tried and did not work, so the mistake is another one:\n"
                   + "\n".join(question.tried))
    lines = text.splitlines()
    allowed = list(dict.fromkeys(lines[n - 1].strip() for n in choices(text, question.parts, values)))
    if not allowed:
        return []                    # nothing here ran in the test, so nothing here can be the cause
    reply = backend.chat([{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
                         schema=schema(allowed))
    try:
        fixes = [fix for fix in json.loads(reply)["fixes"] if isinstance(fix, dict)][:MOST_FIXES]
    except (ValueError, KeyError, TypeError):
        return []
    for fix in fixes:
        fix["new"] = re.sub(r"\s*# <- .*", "", str(fix.get("new", "")))
    return fixes


def fill_gap(backend, text, first, last, number):
    """`text` with line `number` written anew by the model, which sees the rest of the
    function (lines `first` to `last`) but not that line. Returns (the new text, the new line),
    or None if the code stays the same or is no longer Python."""
    lines = text.split("\n")
    now = lines[number - 1]
    indent = now[:len(now) - len(now.lstrip())]
    before = lines[max(first, number - LINES_AROUND) - 1:number - 1] + [indent]
    after = lines[number:min(last, number + LINES_AROUND)]
    new = backend.fill("\n".join(before), "\n" + "\n".join(after) + "\n")
    if not new or not new.strip():
        return None

    def with_line(line):
        return "\n".join(lines[:number - 1] + [indent + line.strip()] + lines[number:])

    meant = meaning(with_line(new))
    if meant is None or meant == meaning(text):
        return None
    if "#" in new and meaning(with_line(new.split("  #")[0])) == meant:
        new = new.split("  #")[0]                 # leave out a remark the model added
    return with_line(new), new.strip()


def meaning(code):
    """The code without its layout and remarks, to see if two versions are the same. None: not Python."""
    try:
        return ast.dump(ast.parse(code))
    except (SyntaxError, ValueError):
        return None


def places_between(text, first, last, values):
    """[(line number, indent)]: where a line could be missing in lines `first` to `last`. The new
    code goes after that line. Only next to statements that ran: `values` is as in choices()."""
    lines = text.splitlines()
    ran = lines_run(text, set(values)) if values else set(range(1, len(lines) + 1))
    found = set()
    for node in ast.walk(ast.parse(text)):
        for name in ("body", "orelse", "finalbody"):
            block = getattr(node, name, None)
            if not isinstance(block, list) or not block or isinstance(node, (ast.Module, ast.ClassDef)):
                continue
            start = min([block[0].lineno] + [d.lineno for d in getattr(block[0], "decorator_list", [])])
            head = lines[start - 1][:block[0].col_offset]
            if head.strip() or lines[start - 1].lstrip().startswith("elif"):
                continue                                    # `if x: return` on one line; an `elif` is no block
            for number, statement in enumerate(block):
                if statement.lineno not in ran:
                    continue
                docstring = isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant)
                if number or not docstring:
                    found.add((block[number - 1].end_lineno if number else start - 1, head))
                if not isinstance(statement, (ast.Return, ast.Raise, ast.Continue, ast.Break)):
                    found.add((statement.end_lineno, head))
    return sorted((at, indent) for at, indent in found if first <= at <= last)


def added_lines(backend, text, first, last, at, indent):
    """[(the new text, the added code)]: what the model would write after line `at`. The longest
    piece that is Python comes first, then its shortest start."""
    lines = text.split("\n")
    before = lines[max(first, at + 1 - LINES_AROUND) - 1:at] + [indent]
    after = lines[at:min(last, at + LINES_AROUND)]
    new = backend.fill("\n".join(before), "\n" + "\n".join(after) + "\n", many=True)
    if not new or not new.strip():
        return []
    new = [line for line in (indent + new.lstrip(" ")).split("\n") if line.strip()][:MOST_ADDED]
    following = [line.strip() for line in lines[at:] if line.strip()][:len(new)]
    while following and new and [line.strip() for line in new[-len(following):]] != following:
        following.pop()                                     # the model went on with the code that is there already
    if following:
        new = new[:-len(following)]
    was, found = meaning(text), []
    for size in range(len(new), 0, -1):
        changed = "\n".join(lines[:at] + new[:size] + lines[at:])
        if meaning(changed) not in (None, was):
            found.append((changed, "\n".join(line[len(indent):] for line in new[:size])))
    return found[:1] + found[1:][-1:]


def changed_function(before, after):
    """The name of the function where `after` first differs from `before`, or None."""
    old, new = before.splitlines(), after.splitlines()
    line = next((n for n, (a, b) in enumerate(zip(old, new), 1) if a != b), min(len(old), len(new)) + 1)
    found = function_at(functions_in(after), min(line, len(new)))
    return found and found[2]


class Remembering:
    """A backend that is not asked the same gap twice: after a first fix, most of the code is the same."""

    def __init__(self, backend):
        self.backend, self.replies = backend, {}

    def fill(self, before, after, many=False):
        key = (before, after, many)
        if key not in self.replies:
            self.replies[key] = self.backend.fill(before, after, many)
        return self.replies[key]


def whole_function(ranked, path, part):
    """The first and last line of the function this part of `path` belongs to."""
    return next((first, last) for _, other, (first, last, name) in ranked
                if other == path and name == part[2] and first <= part[0] and part[1] <= last)


def suspects_of(project, python):
    """(clues, the suspects the simplest failing test runs), or (clues, []) without a failing test."""
    clues = find_clues(project, python)
    if not clues.test:
        return clues, []
    clues.values, output = watch(project, python, clues.test)
    clues.output = "\n".join(output.splitlines()[-OUTPUT_LINES:])
    ranked = clues.ranked
    if clues.values:
        # Only what this test runs can make it fail.
        ranked = [(score, path, part) for score, path, part in ranked
                  if any(part[0] <= line <= part[1] for line in clues.values.get(path, {}))]
    return clues, ranked


def can_fill_gaps(backend):
    return backend.fill("def add(a, b):\n    ", "\n") is not None


def never_set(clues):
    """Does the test fail because a name was never set? Then a line is probably missing."""
    return bool(re.search(r"^E\s+(NameError|UnboundLocalError)\b", clues.output, re.M))


def add_lines(tools, backend, log, first_step, deadline):
    """Look for missing lines, after repair() and the model's own steps found nothing. Returns
    how many steps it took. It works on a copy: first of the files as they were at the start
    (what was changed since can be wrong), then of the files as they are now. Changes of the
    earlier steps are only replaced by something better."""
    if not can_fill_gaps(backend):
        return 0
    gaps, asked = Remembering(backend), 0
    best = None                             # (tests, from the start?, {path: new text})
    refused = []                            # what the user said no to
    for from_start in (True, False) if tools.edits else (True,):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            copy = Path(folder) / "project"
            shutil.copytree(tools.project, copy, ignore=shutil.ignore_patterns(".krama", ".git", "__pycache__"))
            if from_start:
                tools.write_originals(copy)
            tests, changed = tools.at_start if from_start else tools.last_tests, {}
            while asked < ADD_STEPS and time.monotonic() < deadline:
                clues, ranked = suspects_of(copy, tools.python)
                better = None
                for question in questions(ranked)[:ADD_ROUND]:
                    if asked == ADD_STEPS or time.monotonic() > deadline:
                        break
                    names = ", ".join(name for _, _, name in question.parts)
                    tools.say(f"  step {first_step + asked}: adding lines to {names} in {question.path}")
                    log.append(f"{first_step + asked}: add lines {question.path}: {names}")
                    asked += 1
                    for after, shown, result in added_versions(tools, gaps, copy, clues, ranked, question, log, deadline):
                        found = {**changed, question.path: after}
                        if result.passed:
                            if found not in refused and tools.use(found, from_start):
                                return asked
                            refused.append(found)
                        elif is_step_forward(result, better[0] if better else tests):
                            better = (result, question.path, after)
                if better is None:
                    break
                # Not all the tests pass, but more than before: more lines may be missing.
                tests, changed = better[0], {**changed, better[1]: better[2]}
                (copy / better[1]).write_text(better[2], encoding="utf-8")
                if is_step_forward(tests, best[0] if best else tools.last_tests):
                    best = (tests, from_start, changed)
    if best:
        tools.use(best[2], best[1])
    return asked


def is_step_forward(tests, before):
    from krama_cli.agent import is_better
    return is_better(tests, before)


def added_versions(tools, gaps, project, clues, ranked, question, log, deadline):
    """(new text, what changed, the tests) for every added piece that the failing test passes with."""
    from krama_cli.agent import run_project_tests
    from krama_cli.backends import PromptTooLong
    text = (project / question.path).read_text(encoding="utf-8", errors="replace")
    values = clues.values.get(question.path) if clues.values else None
    seen = set()
    for part in question.parts:
        for at, indent in places_between(text, part[0], part[1], values):
            if time.monotonic() > deadline:
                return
            try:
                found = added_lines(gaps, text, *whole_function(ranked, question.path, part), at, indent)
            except PromptTooLong:
                continue
            for after, new in found:
                if after in seen:
                    continue
                seen.add(after)
                shown, change = f"after line {at}, added: {new!r}", {question.path: after}
                if not run_project_tests(project, tools.python, change, only=clues.test).passed:
                    log.append(f"   the test still fails: {shown}")
                    continue
                tests = tools.test_all(change, project)
                log.append(f"   {'all pass' if tests.passed else f'{tests.failures} fail'}: {shown}")
                yield after, shown, tests


def add_where_a_name_is_missing(tools, backend, clues, ranked, log, deadline):
    """A name that was never set nearly always means a lost line: try that before anything else,
    in the likeliest code only. True if it fixed everything."""
    gaps, todo = Remembering(backend), questions(ranked)[:1]
    for question in todo:
        tools.say(f"  a name is never set: adding lines to {question.path}")
        log.append(f"0: add lines {question.path}: a name is never set")
        for after, shown, tests in added_versions(tools, gaps, tools.project, clues, ranked, question, log, deadline):
            if tests.passed and tools.use({question.path: after}, False):
                return True
    return False


def repair(task, tools, backend, log, most_questions, deadline=float("inf")):
    """Look for a fix, and make it if the user says yes. Returns how many questions were asked.
    Stops looking at `deadline` (a time.monotonic() value).
    tools.last_tests says afterwards whether the tests pass."""
    from krama_cli.agent import error_lines, is_better, run_project_tests
    from krama_cli.backends import PromptTooLong
    asked = 0
    refused = set()          # versions of a file the user said no to
    can_fill = can_fill_gaps(backend)
    gaps = Remembering(backend)
    mended = []              # (path, function name) of the fixes that helped, the last one first

    def is_late():
        return time.monotonic() > deadline

    while asked < most_questions and not tools.last_tests.passed and not is_late():
        tools.say("  finding where the bug could be...")
        clues, ranked = suspects_of(tools.project, tools.python)
        if not clues.test:
            break
        if can_fill and not mended and never_set(clues) and add_where_a_name_is_missing(
                tools, backend, clues, ranked, log, deadline):
            return asked
        # After a fix that helped some tests, the next mistake is often close to it.
        ranked.sort(key=lambda suspect: (suspect[1], suspect[2][2]) not in mended)
        todo = questions(ranked)[:FIRST_ROUND]
        before, best = tools.last_tests, None
        seen = set()         # versions tested already

        def works(question, after, shown):
            """Try this version of the file. True if all the tests pass and the user said yes."""
            nonlocal best
            seen.add((question.path, after))
            change = {question.path: after}
            tests = run_project_tests(tools.project, tools.python, change, only=clues.test)
            if not tests.passed:                   # quicker than all the tests
                log.append(f"   the test still fails: {shown}")
                question.tried.append(f"- {shown}: {error_lines(tests.output, 2)[:300]}")
                return False
            tests = tools.test_all(change)
            log.append(f"   {'all pass' if tests.passed else f'{tests.failures} fail'}: {shown}")
            if tests.passed:
                tools.replace_file(question.path, after)
                if tools.last_tests.passed:
                    return True
                refused.add((question.path, after))
                question.tried.append(f"- {shown}: the user said no to it")
                return False
            question.tried.append(f"- {shown}: {error_lines(tests.output, 2)[:300]}")
            if is_better(tests, best[0] if best else before):
                best = (tests, question.path, after)
            return False

        def rewritten(question, text, values):
            """(new text, what changed) for each line of the question's code, written anew."""
            for part in question.parts:
                for number in choices(text, [part], values):
                    try:
                        found = fill_gap(gaps, text, *whole_function(ranked, question.path, part), number)
                    except PromptTooLong:
                        continue
                    if found:
                        yield found[0], f"line {number}: {text.splitlines()[number - 1].strip()!r} -> {found[1]!r}"

        def try_gaps(question):
            """True if a line written anew works and the user said yes."""
            text = (tools.project / question.path).read_text(encoding="utf-8", errors="replace")
            for after, shown in rewritten(question, text, clues.values.get(question.path) if clues.values else None):
                if (question.path, after) not in seen | refused and works(question, after, shown):
                    return True
                if is_late():
                    break
            # The questions list only what the model itself chose to change: all these
            # filled gaps would make them long, and slow.
            question.tried.clear()
            return False

        def start_step(question, doing, short):
            nonlocal asked
            asked += 1
            names = ", ".join(name for _, _, name in question.parts)
            tools.say(f"  step {asked}: {doing} {names} in {question.path}")
            log.append(f"{asked}: {short} {question.path}: {names}")

        for question in todo if can_fill else []:
            if asked == most_questions or is_late():
                break
            start_step(question, "rewriting, one line at a time:", "fill gaps")
            if try_gaps(question):
                return asked

        for question in todo + todo[:SECOND_ROUND] if best is None else []:
            if asked == most_questions or is_late():
                break
            start_step(question, "looking at", "repair")
            text = (tools.project / question.path).read_text(encoding="utf-8", errors="replace")
            try:
                fixes = ask_for_fixes(backend, task, clues, text, question)
            except PromptTooLong:
                log.append("   the code is too long for the engine")
                continue
            for fix in fixes:
                shown = f"line {fix.get('line')}: {fix.get('old')!r} -> {fix.get('new')!r}"
                after = corrected(text, question.parts, fix)
                if after is None:
                    log.append(f"   not usable: {shown}")
                    if str(fix.get("old", "")).strip() == fix["new"].strip():
                        question.tried.append(f"- {shown}: this changes nothing")
                    continue
                if (question.path, after) in seen | refused:
                    continue
                try:
                    ast.parse(after)
                except (SyntaxError, ValueError) as error:
                    seen.add((question.path, after))
                    log.append(f"   not valid Python: {shown}")
                    question.tried.append(f"- {shown}: not valid Python ({error})")
                    continue
                if works(question, after, shown):
                    return asked
        if best is None:
            break
        # No fix makes everything pass, but one helps: there may be a second bug.
        text = (tools.project / best[1]).read_text(encoding="utf-8", errors="replace")
        mended.insert(0, (best[1], changed_function(text, best[2])))
        tools.replace_file(*best[1:])
        if not is_better(tools.last_tests, before):
            break
    return asked
