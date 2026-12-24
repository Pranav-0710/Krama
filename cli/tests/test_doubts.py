"""Tests for the signs that a passing fix is wrong (doubts.py)."""

import json
import sys

from krama_cli.agent import run_agent
from krama_cli.doubts import MOST_DOUBTS, find_doubts
from krama_cli.main import pass_warning


def doubts(before, after):
    return find_doubts({"app.py": (before, after)})


def test_an_input_that_is_no_longer_used():
    # As in a real fix: it still asks `if tool is not None`, but then uses its own.
    before = "def make(tool=None):\n    if tool is not None:\n        tool = Hammer()\n    return use(tool)\n"
    after = before.replace("use(tool)", "use(Hammer())")
    assert doubts(before, after) == ["app.py: `make` no longer uses the value of `tool`."]


def test_an_answer_that_is_now_always_the_same():
    before = "def is_open(shop):\n    return hasattr(shop, 'door')\n"
    found = doubts(before, "def is_open(shop):\n    return True\n")
    assert "app.py: `is_open` now always returns `True` in a place where it worked out `hasattr(shop, 'door')`." in found


def test_both_sides_of_an_if_are_the_same():
    before = "def f(a):\n    if a > 1:\n        return a + 1\n    return a\n"
    after = "def f(a):\n    if a > 1:\n        b = a\n    else:\n        b = a\n    return b + 0\n"
    assert doubts(before, after) == ["app.py: In `f`, both sides of `if a > 1` do the same thing."]
    assert doubts(after, after.replace("b + 0", "b")) == []             # it was like that before


def test_ordinary_fixes_give_no_doubts():
    assert doubts("def add(a, b):\n    return a - b\n", "def add(a, b):\n    return a + b\n") == []
    assert doubts("def last(x):\n    return x[len(x)]\n", "def last(x):\n    return x[-1]\n") == []
    assert doubts("def f(a):\n    if a is None:\n        a = 1\n    return a\n",
                  "def f(a):\n    if a is None:\n        a = 2\n    return a\n") == []
    assert doubts("def f(a):\n    b = a\n    return b\n", "def f(a):\n    return a\n") == []      # b is gone, not idle


def test_a_function_inside_another_is_told_once():
    before = "def outer():\n    def inner(a):\n        return a.x\n    return inner\n"
    found = doubts(before, before.replace("a.x", "1"))
    assert len(found) == 2 and all("`outer.inner`" in doubt for doubt in found)


def test_broken_or_other_files_and_many_doubts():
    assert doubts("def f(:\n", "def f(a):\n    return 1\n") == []
    assert find_doubts({"notes.md": ("a", "b")}) == []
    names = ", ".join(f"a{n}" for n in range(9))
    assert len(doubts(f"def f({names}):\n    return [{names}]\n", f"def f({names}):\n    return []\n")) == MOST_DOUBTS


class OneFix:
    def __init__(self, new):
        self.new = new

    def chat(self, messages, schema=None):
        return json.dumps({"thought": "fix", "tool": "replace_in_file", "path": "calc.py", "old": "return a - b",
                           "new": self.new})

    def fill(self, before, after, many=False):
        return None


def fix(tmp_path, new):
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (tmp_path / "test_calc.py").write_text("from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
                                           encoding="utf-8")
    return run_agent("fix it", tmp_path, OneFix(new), sys.executable, lambda path, diff: True, say=lambda text: None)


def test_krama_fix_gives_the_doubts_and_the_warning(tmp_path):
    result = fix(tmp_path, "return 5")                       # passes the test, and is wrong
    assert result.status == "solved" and any("always returns `5`" in doubt for doubt in result.doubts)
    text = pass_warning(result.doubts)
    assert "CAREFUL" in text and result.doubts[0] in text


def test_a_good_fix_gets_only_the_reminder(tmp_path):
    result = fix(tmp_path, "return a + b")
    assert result.status == "solved" and result.doubts == []
    assert "CAREFUL" not in pass_warning([]) and "Read the change once more" in pass_warning([])


def test_a_fix_that_did_not_work_gets_no_doubts(tmp_path):
    result = fix(tmp_path, "return 7")
    assert result.status != "solved" and result.doubts == []
