"""krama: ask the Krama tutor a question; it shows the answer, then checks its own code.

    krama "write a function that reverses a string"     one question
    krama                                                keep asking until you type "exit"

Krama runs on your computer through a backend (today: Ollama). If its code
fails the self-check, the error is sent back to Krama to fix, up to a few times.
"""

import argparse
import functools
import json
import os
import re
import sys
from pathlib import Path

from krama_cli.backends import BACKENDS, KRAMA_MODEL, KRAMA_SYSTEM, BackendError, make_backend
from krama_cli.check import CheckResult, check, defines_something, extract_code, find_python
from krama_cli.selftest import evaluate, is_endpoint_code, self_test

TRIES = 3   # the first answer plus up to two fixes

FIX_REQUEST = (
    "I ran your code and it failed with this error:\n"
    "```\n{error}\n```\n"
    "Please fix the code. Answer again with Plan, Code and Why."
)


def start_conversation(question, system=KRAMA_SYSTEM):
    """`system`: the backend's line (backend.system), which names the model's size."""
    return [{"role": "system", "content": system},
            {"role": "user", "content": question}]


def settings_file():
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "krama" / "settings.json"


def load_settings():
    try:
        return json.loads(settings_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_settings(settings):
    path = settings_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings, indent=2), encoding="utf-8")


def make_approver(yes_flag, say):
    """Return a function that asks the user before Krama's code is run."""
    settings = load_settings()

    def approve():
        if yes_flag or settings.get("run_checks_without_asking"):
            return True
        if not sys.stdin.isatty():
            say("  self-check needs your OK; add --yes to allow it without asking")
            return False
        reply = input("  Krama wrote code. Run it in a limited process on this computer to "
                      "check it? [y]es / [n]o / [a]lways: ").strip().lower()
        if reply in ("a", "always"):
            settings["run_checks_without_asking"] = True
            save_settings(settings)
            say(f"  saved: krama will not ask again (undo by deleting {settings_file()})")
            return True
        return reply in ("y", "yes")
    return approve


TEST_FIX_REQUEST = "{feedback}\nIf your code is wrong, fix it. Answer again with Plan, Code and Why."


MOST_NOTES = 3   # notes under "Why:". The 7B is asked for 2 or 3 and often writes more, which only costs time


def after_the_notes(text):
    """Where an answer goes past its last useful note under "Why:", or None."""
    headings = [found for found in re.finditer(r"^[^\w\n]*Why\b[^\w\n]*\n", text, re.MULTILINE)
                if text[:found.start()].count("```") % 2 == 0]              # not a comment in the code
    if not headings:
        return None
    why = headings[0]
    notes = list(re.finditer(r"^[ \t]*[-*\u2022\d]", text[why.end():], re.MULTILINE))
    return why.end() + notes[MOST_NOTES].start() if len(notes) > MOST_NOTES else None


class LivePrinter:
    """Prints an answer while the model writes it. `text` is what is on the screen so far.

    It returns True, which stops the model, when the answer has enough notes."""

    def __init__(self):
        self.text = ""

    def __call__(self, piece):
        if not self.text:
            piece = piece.lstrip()            # no empty lines above the answer
        before = len(self.text)
        self.text += piece
        end = after_the_notes(self.text)
        if end is not None:
            self.text = self.text[:end]
        print(self.text[before:], end="", flush=True)
        return end is not None

    def end(self):
        if self.text and not self.text.endswith("\n"):
            print(flush=True)


def fix_is_worth_it(code, backend):
    """After failed tests, is a new try likely to be better? It takes the 7B up to a minute.

    On saved wrong answers, the 7B repaired 6 of 7 plain functions and 0 of 7 FastAPI apps.
    The 1.5B turned 1 wrong answer into a right one in 37 tries."""
    return not getattr(backend, "small", False) and not is_endpoint_code(code)


def answer_with_check(question, backend, python, approve, tries=TRIES, say=print, use_tests=True, live=None):
    """Ask, check the code, test it, and ask for fixes.

    Returns (answer, check result, test report or None).

    1. The run check: does the code run? If not, the error goes back to Krama.
    2. Once the code runs, Krama writes a few tests (once per question) and
       krama runs them. If they clearly fail, the failures go back to Krama.
       A fix made because of tests is only kept if it still runs AND passes
       more of the same tests; otherwise the earlier answer is kept, so a
       wrong test cannot make good code worse. Where such fixes do not help
       (see fix_is_worth_it), the user gets the answer and the warning at once.
    `approve()` is asked once, before any code runs, and covers the fixes too.
    `live`, if given, is a LivePrinter: it shows the first answer while it is written.
    Fixes are not shown that way, because krama may turn them down.
    """
    messages = start_conversation(question, getattr(backend, "system", KRAMA_SYSTEM))
    if live is None:
        answer = backend.chat(messages)
    else:
        backend.chat(messages, on_text=live)
        live.end()
        answer = live.text
    code = extract_code(answer)
    if code.strip() and not defines_something(code):
        return answer, CheckResult("skipped", "a short example, so it was not run"), None
    if code.strip() and not approve():
        return answer, CheckResult("skipped", "not run, because it needs your OK (answer y, or add --yes)"), None
    if live is not None and code.strip():
        say("\n  not checked yet: running the code...")
    result = check(code, python)
    report = None

    for attempt in range(2, tries + 1):
        if result.status == "failed":
            say(f"  self-check found an error: {result.message}")
            request = FIX_REQUEST.format(error=result.error.strip())
        elif result.status == "passed" and use_tests:
            if report is None:
                say("  writing and running tests...")
                report = self_test(question, code, backend, python)
            if report.status != "failed" or not fix_is_worth_it(code, backend):
                break
            say(f"  tests: {report.message}")
            request = TEST_FIX_REQUEST.format(feedback=report.feedback)
        else:
            break

        say(f"  asking Krama to fix it (try {attempt} of {tries})...")
        messages += [{"role": "assistant", "content": answer}, {"role": "user", "content": request}]
        new_answer = backend.chat(messages)
        new_code = extract_code(new_answer)
        new_result = check(new_code, python)

        if report is None:                           # a fix for code that did not run
            answer, code, result = new_answer, new_code, new_result
            continue
        new_report = evaluate(new_code, report.source, python) if new_result.status == "passed" else None
        if new_report is None or new_report.passed <= report.passed:
            say("  the fix was not better, so krama kept the earlier answer")
            break
        answer, code, result, report = new_answer, new_code, new_result, new_report

    if use_tests and result.status == "passed" and report is None:
        say("  writing and running tests...")
        report = self_test(question, code, backend, python)
    return answer, result, report


def show(answer, result, report=None, on_screen=""):
    """Print the answer and what the checks found. `on_screen`: the answer the user already
    saw while it was written. It is not printed twice, but a corrected one is."""
    if not on_screen:
        print(answer.strip())
    elif answer.strip() != on_screen.strip():
        print("\n[Krama corrected its code. Use this answer, not the one above.]\n")
        print(answer.strip())
    print()
    if result.status == "passed" and report is not None and report.status != "skipped":
        print(f"[self-check: the code ran without errors, and {report.message}.]")
        for test, status, detail in report.tests:
            mark = "ok  " if status == "ok" else "FAIL"
            print(f"  {mark} {test}" + (f"   ({detail})" if detail and status != "ok" else ""))
        print("[Krama's tests are a start, not proof. Try your own inputs too.]")
    elif result.status == "passed":
        extra = f" ({report.message})" if report is not None else ""
        print(f"[self-check passed: the code ran without errors{extra}. Try it with your own inputs too.]")
    elif result.status == "failed":
        print(f"[self-check FAILED: {result.message}]")
        print("[Krama could not fix this. Read the error before you use this code.]")
    elif result.message.startswith("a short example"):
        print("[example code: not run]")
    elif result.message != "no code to check":
        print(f"[self-check skipped: {result.message}]")


def setup_command(arguments):
    from krama_cli import engine
    parser = argparse.ArgumentParser(prog="krama setup",
                                     description="Download the built-in engine and a model, so krama runs without Ollama.")
    parser.add_argument("--size", default="auto", choices=["auto", *engine.MODELS],
                        help="the model: 7b (Qwen2.5-Coder-7B, 4.7 GB, best results, needs 16 GB of memory), "
                             "1.5b (Krama 1.5B, 1 GB, for smaller computers) or auto = by this computer's memory (default)")
    parser.add_argument("--model-file", help="use a model .gguf file you already have instead of downloading it")
    args = parser.parse_args(arguments)
    print(f"Setting up krama in {engine.krama_home()}")
    try:
        engine.setup(args.model_file, size=args.size, say=functools.partial(print, flush=True))   # no waiting in a log
    except engine.SetupError as error:
        print(f"  {error}", file=sys.stderr)
        sys.exit(1)
    print('Done. Try:  krama "what is a list?"')


def ask_before_edit(path, diff):
    """Show a change and ask; anything but yes means no."""
    print(f"\n  Krama wants to change {path}:")
    for line in diff.splitlines():
        print("    " + line)
    if not sys.stdin.isatty():
        print("  (no terminal to ask in, so the change was not made)")
        return False
    return input("  Make this change? [y/N]: ").strip().lower() in ("y", "yes")


def pass_warning(doubts):
    """What to say after a fix that makes all the tests pass."""
    if not doubts:
        return ("\nThe tests pass, but tests only notice what they check. "
                "Read the change once more before you trust it.")
    return ("\nCAREFUL: the tests pass, but this fix may still be wrong. Look at this first:\n"
            + "\n".join(f"  - {doubt}" for doubt in doubts)
            + "\nIf you did not want that, copy the old file back from .krama/backups/.")


def fix_command(arguments):
    from krama_cli.agent import run_agent
    parser = argparse.ArgumentParser(prog="krama fix",
                                     description="Let Krama work on the project in this folder until its tests pass. "
                                                 "Every change is shown first and needs your yes.")
    parser.add_argument("task", nargs="*", help='what to do (default: "Make the failing tests pass.")')
    parser.add_argument("--backend", default="auto", choices=["auto", *BACKENDS])
    parser.add_argument("--model", default=KRAMA_MODEL)
    parser.add_argument("--python", help="the Python that runs the tests (it needs pytest; default: the one on your PATH)")
    parser.add_argument("--steps", type=int, default=15, help="most actions Krama may take (default 15)")
    args = parser.parse_args(arguments)
    task = " ".join(args.task) or "Make the failing tests pass."
    say = lambda text: print(text, file=sys.stderr, flush=True)  # noqa: E731
    args.python = args.python or find_python()
    if not args.python:
        say("krama found no Python to run your tests with. Install it from https://www.python.org/downloads/ "
            "(tick \"Add python.exe to PATH\"), open a new terminal and run: python -m pip install pytest")
        sys.exit(1)

    backend = None
    try:
        backend = make_backend(args.backend, args.model, context=8192)
        say(f"  working in {Path.cwd()}")
        result = run_agent(task, Path.cwd(), backend, args.python, ask_before_edit, say=say, max_steps=args.steps)
    except KeyboardInterrupt:
        say("\n  stopped.")
        sys.exit(130)
    except BackendError as error:
        say(str(error))
        sys.exit(1)
    finally:
        if backend is not None:
            backend.close()
    print(f"\n[{result.status}] {result.summary}")
    if result.edits:
        print(f"Changed: {', '.join(sorted(set(result.edits)))}. Copies of the old files are in .krama/backups/.")
        if result.status == "solved":
            print(pass_warning(result.doubts))


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if sys.argv[1:2] == ["setup"]:
        setup_command(sys.argv[2:])
        return
    if sys.argv[1:2] == ["fix"]:
        fix_command(sys.argv[2:])
        return

    parser = argparse.ArgumentParser(prog="krama", description="An offline Python and FastAPI tutor that checks its own code.",
                                     epilog="First time? Run `krama setup` to install the built-in engine.")
    parser.add_argument("question", nargs="*", help="your question (leave out to keep asking)")
    parser.add_argument("--backend", default="auto", choices=["auto", *BACKENDS],
                        help="the engine that runs the model: local (built-in, from `krama setup`), "
                             "ollama, or auto = local if set up, else ollama (default)")
    parser.add_argument("--model", default=KRAMA_MODEL, help=f"model name (default: {KRAMA_MODEL})")
    parser.add_argument("--python",
                        help="the Python program that runs the self-check (default: the one on your PATH)")
    parser.add_argument("--no-check", action="store_true", help="show the answer without running its code")
    parser.add_argument("--yes", action="store_true", help="run the self-check without asking first")
    parser.add_argument("--no-tests", action="store_true",
                        help="only check that the code runs; skip Krama's own tests (faster)")
    args = parser.parse_args()

    say = lambda text: print(text, file=sys.stderr, flush=True)  # noqa: E731
    approve = make_approver(args.yes, say)
    args.python = args.python or find_python() or sys.executable     # krama's own Python, if there is no other

    def one(question):
        say("  thinking...")
        # Someone is watching: show the words as they come. Into a file or another program
        # goes only the final answer.
        live = LivePrinter() if sys.stdout.isatty() else None
        if args.no_check:
            messages = start_conversation(question, backend.system)
            if live is None:
                print(backend.chat(messages).strip())
            else:
                backend.chat(messages, on_text=live)
                live.end()
            return
        result = answer_with_check(question, backend, args.python, approve, say=say,
                                   use_tests=not args.no_tests, live=live)
        show(*result, on_screen=live.text if live else "")

    backend = None
    try:
        backend = make_backend(args.backend, args.model)
        if args.question:
            one(" ".join(args.question))
            return
        print('Ask Krama a Python or FastAPI question. Type "exit" to stop.')
        backend.warm_up()                            # the model loads while the user types
        while True:
            try:
                question = input("\nyou> ").strip()
            except EOFError:
                print()
                return
            if question.lower() in ("exit", "quit"):
                return
            if question:
                one(question)
    except KeyboardInterrupt:
        say("\n  stopped.")
        sys.exit(130)
    except BackendError as error:
        say(str(error))
        sys.exit(1)
    finally:
        if backend is not None:
            backend.close()


if __name__ == "__main__":
    main()
