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
"""

import ast
import json
import re
import time
from dataclasses import dataclass, field

from krama_cli.locate import find_clues, lines_run, watch

SHORT_ENOUGH = 60        # suspects of one file go in one question while they have at most this many lines
LONGEST_PART = 100       # a longer function is asked about in parts
FIRST_ROUND = 6          # questions about different code
SECOND_ROUND = 3         # questions about the likeliest code again
OUTPUT_LINES = 25        # of how the test fails
MOST_FIXES = 3           # fixes per question
LINES_AROUND = 60        # of a long function, shown on each side of a gap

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

    def meaning(code):
        try:
            return ast.dump(ast.parse(code))
        except (SyntaxError, ValueError):
            return None

    meant = meaning(with_line(new))
    if meant is None or meant == meaning(text):
        return None
    if "#" in new and meaning(with_line(new.split("  #")[0])) == meant:
        new = new.split("  #")[0]                 # leave out a remark the model added
    return with_line(new), new.strip()


def whole_function(ranked, path, part):
    """The first and last line of the function this part of `path` belongs to."""
    return next((first, last) for _, other, (first, last, name) in ranked
                if other == path and name == part[2] and first <= part[0] and part[1] <= last)


def repair(task, tools, backend, log, most_questions, deadline=float("inf")):
    """Look for a fix, and make it if the user says yes. Returns how many questions were asked.
    Stops looking at `deadline` (a time.monotonic() value).
    tools.last_tests says afterwards whether the tests pass."""
    from krama_cli.agent import error_lines, is_better, run_project_tests
    from krama_cli.backends import PromptTooLong
    asked = 0
    refused = set()          # versions of a file the user said no to
    can_fill = backend.fill("def add(a, b):\n    ", "\n") is not None
    filled = {}              # (path, text, line) -> what fill_gap gave
    def is_late():
        return time.monotonic() > deadline

    while asked < most_questions and not tools.last_tests.passed and not is_late():
        tools.say("  finding where the bug could be...")
        clues = find_clues(tools.project, tools.python)
        if not clues.test:
            break
        clues.values, output = watch(tools.project, tools.python, clues.test)
        clues.output = "\n".join(output.splitlines()[-OUTPUT_LINES:])
        ranked = clues.ranked
        if clues.values:
            # Only what this test runs can make it fail.
            ranked = [(score, path, part) for score, path, part in ranked
                      if any(part[0] <= line <= part[1] for line in clues.values.get(path, {}))]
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
            tests = run_project_tests(tools.project, tools.python, change)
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

        for question in todo if can_fill else []:
            if asked == most_questions or is_late():
                break
            asked += 1
            names = ", ".join(name for _, _, name in question.parts)
            tools.say(f"  step {asked}: rewriting {names} in {question.path}, one line at a time")
            log.append(f"{asked}: fill gaps {question.path}: {names}")
            text = (tools.project / question.path).read_text(encoding="utf-8", errors="replace")
            values = clues.values.get(question.path) if clues.values else None
            for part in question.parts:
                for number in choices(text, [part], values):
                    if is_late():
                        break
                    where = (question.path, text, number)
                    if where not in filled:
                        try:
                            filled[where] = fill_gap(backend, text, *whole_function(ranked, question.path, part), number)
                        except PromptTooLong:
                            filled[where] = None
                    if filled[where] is None:
                        continue
                    after, new = filled[where]
                    shown = f"line {number}: {text.splitlines()[number - 1].strip()!r} -> {new!r}"
                    if (question.path, after) not in seen | refused and works(question, after, shown):
                        return asked
            # The questions list only what the model itself chose to change: all these
            # filled gaps would make them long, and slow.
            question.tried.clear()

        for question in todo + todo[:SECOND_ROUND] if best is None else []:
            if asked == most_questions or is_late():
                break
            asked += 1
            names = ", ".join(name for _, _, name in question.parts)
            tools.say(f"  step {asked}: looking at {names} in {question.path}")
            log.append(f"{asked}: repair {question.path}: {names}")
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
        tools.replace_file(*best[1:])
        if not is_better(tools.last_tests, before):
            break
    return asked
