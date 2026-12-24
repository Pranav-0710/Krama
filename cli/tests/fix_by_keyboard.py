"""Run `krama fix` in a real terminal window and answer its question, as a person would.

    python fix_by_keyboard.py [more options for krama fix]

It makes a small project with one wrong sign, starts `krama fix` there, types "y" at
"Make this change?", and checks that the file is right afterwards. Windows only (needs
pywinpty). The fresh-computer test in .github/workflows/install-test.yml uses it.
"""
import re
import sys
import tempfile
import threading
from pathlib import Path

from winpty import PtyProcess

TIME_LIMIT = 25 * 60
SHOP = '''def total(prices, discount=0):
    """Add up the prices and take off a discount in percent."""
    amount = sum(prices)
    return amount * (1 + discount / 100)
'''
TESTS = '''from shop import total


def test_no_discount():
    assert total([10, 20]) == 30


def test_discount():
    assert total([100], discount=10) == 90
'''


def main():
    project = Path(tempfile.mkdtemp(prefix="shop-"))
    (project / "shop.py").write_text(SHOP, encoding="utf-8")
    (project / "test_shop.py").write_text(TESTS, encoding="utf-8")

    terminal = PtyProcess.spawn(["krama", "fix", *sys.argv[1:]], cwd=str(project), dimensions=(50, 200))
    clock = threading.Timer(TIME_LIMIT, lambda: terminal.terminate(force=True))
    clock.daemon = True
    clock.start()
    seen, answered = "", 0
    while True:
        try:
            piece = terminal.read(4096)
        except EOFError:
            break
        sys.stdout.write(piece)
        sys.stdout.flush()
        seen += piece
        if seen.count("[y/N]") > answered:
            answered += 1
            terminal.write("y\r\n")
    clock.cancel()

    fixed = {}
    exec((project / "shop.py").read_text(encoding="utf-8"), fixed)
    problems = []
    if not answered:
        problems.append("krama never asked before changing the file")
    if "[solved]" not in re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", seen):
        problems.append("krama did not say [solved]")
    if [fixed["total"]([100], 10), fixed["total"]([10, 20]), fixed["total"]([50, 50], 25)] != [90, 30, 75]:
        problems.append("shop.py is still wrong")
    if (project / "test_shop.py").read_text(encoding="utf-8") != TESTS:
        problems.append("krama changed the tests")
    print("\n" + ("\n".join("PROBLEM: " + p for p in problems) or "OK: krama asked, and the bug is fixed."))
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()
