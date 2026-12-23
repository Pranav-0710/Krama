"""Tests for the guided agent (agent.py), with a scripted fake model.
Needs pytest in the Python that runs them (it runs the projects' tests too)."""

import json
import sys

import pytest

from krama_cli.agent import TestRun, hides_tests, is_better, is_worse, list_files, run_agent
from krama_cli.locate import watch
from krama_cli.repair import (added_lines, changed_function, choices, corrected, fill_gap, places_between, questions,
                              with_values)

PYTHON = sys.executable
BUGGY = {"calc.py": "def add(a, b):\n    return a - b\n",
         "test_calc.py": "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n"}


class ScriptedModel:
    """Gives the actions it was handed, in order, then finishes."""

    def __init__(self, *actions):
        self.actions = [a if isinstance(a, str) else json.dumps(a) for a in actions]
        self.seen = []

    def chat(self, messages, schema=None):
        self.seen.append(messages[-1]["content"])
        if self.actions:
            return self.actions.pop(0)
        return json.dumps({"thought": "done", "tool": "finish", "summary": "no more actions"})

    def fill(self, before, after, many=False):
        return None


class GapModel(ScriptedModel):
    """Fills the gap at a line that starts with `start` with `line`, and any other gap with nonsense."""

    def __init__(self, lines, *actions, added=None):
        super().__init__(*actions)
        self.lines, self.gaps = lines, []
        self.added, self.between = added or {}, []     # the same for a gap after such a line

    def fill(self, before, after, many=False):
        if many:
            self.between.append((before, after))
            return self.added.get(before.split("\n")[-2] if "\n" in before else "", "")
        self.gaps.append((before, after))
        return self.lines.get(before.split("\n")[-2] if "\n" in before else "", "nonsense (")


@pytest.fixture
def project(tmp_path):
    for path, text in BUGGY.items():
        (tmp_path / path).write_text(text, encoding="utf-8")
    return tmp_path


def fix_action(path="calc.py", old="return a - b", new="return a + b"):
    return {"thought": "fix", "tool": "replace_in_file", "path": path, "old": old, "new": new}


def yes(path, diff):
    return True


def test_a_good_fix_solves_it_and_keeps_a_backup(project):
    model = ScriptedModel({"thought": "look", "tool": "read_file", "path": "calc.py"}, fix_action())
    result = run_agent("fix it", project, model, PYTHON, yes, say=lambda text: None)
    assert result.status == "solved"
    assert (project / "calc.py").read_text() == "def add(a, b):\n    return a + b\n"
    backups = list((project / ".krama" / "backups").rglob("calc.py"))
    assert backups and backups[0].read_text() == BUGGY["calc.py"]
    assert "   2 |     return a - b" in model.seen[1]          # the file was shown with line numbers


def test_no_means_no(project):
    asked = []
    result = run_agent("fix it", project, ScriptedModel(fix_action()), PYTHON,
                       lambda path, diff: asked.append(diff) or False, say=lambda text: None)
    assert asked and "-    return a - b" in asked[0] and "+    return a + b" in asked[0]
    assert (project / "calc.py").read_text() == BUGGY["calc.py"]
    assert result.status != "solved" and result.edits == []


def test_test_files_cannot_be_changed(project):
    model = ScriptedModel(fix_action("test_calc.py", "== 5", "== -1"))
    run_agent("fix it", project, model, PYTHON, yes, say=lambda text: None)
    assert (project / "test_calc.py").read_text() == BUGGY["test_calc.py"]
    assert "Test files cannot be changed" in model.seen[1]


def test_files_outside_the_project_are_refused(project, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside") / "secret.py"
    outside.write_text("SECRET = 1\n")
    model = ScriptedModel({"thought": "peek", "tool": "read_file", "path": str(outside)},
                          {"thought": "peek", "tool": "read_file", "path": "../" + outside.parent.name + "/secret.py"},
                          {"thought": "make", "tool": "create_file", "path": "../evil.py", "new": "x = 1\n"})
    run_agent("fix it", project, model, PYTHON, yes, say=lambda text: None)
    assert all("SECRET" not in seen for seen in model.seen)
    assert not (project.parent / "evil.py").exists()


def test_wrong_old_text_is_explained(project):
    model = ScriptedModel(fix_action(old="return a * b"))
    run_agent("fix it", project, model, PYTHON, yes, say=lambda text: None)
    assert "is not in calc.py" in model.seen[1]


def test_a_skipped_line_is_pointed_out():
    from krama_cli.agent import why_not_found
    text = "from fastapi import FastAPI\n\napp = FastAPI()\n\n\n@app.get('/items')\ndef list_items():\n    return ITEMS\n"
    # What the 7B really sent: the decorator and the return, without the def between them.
    hint = why_not_found(text, "@app.get('/items')\n    return ITEMS")
    assert "not one after the other" in hint
    assert "Lines 6 to 8 are exactly:\n@app.get('/items')\ndef list_items():\n    return ITEMS\n" in hint


def test_a_changed_line_is_named():
    from krama_cli.agent import why_not_found
    hint = why_not_found("def add(a, b):\n    return a - b\n", "def add(a, b):\n    return a * b")
    assert "return a * b" in hint and "def add" not in hint


def test_right_lines_with_wrong_indentation_still_apply(tmp_path):
    from krama_cli.agent import tolerant_replace
    text = "@app.get('/helo')\ndef hello():\n    return {'message': 'hello'}\n"
    # What a 7B model really sent: 4 extra spaces on every line after the first.
    old = "@app.get('/helo')\n    def hello():\n        return {'message': 'hello'}"
    new = "@app.get('/hello')\n    def hello():\n        return {'message': 'hello'}"
    assert tolerant_replace(text, old, new) == "@app.get('/hello')\ndef hello():\n    return {'message': 'hello'}\n"


def test_tolerant_replace_keeps_the_relative_indentation_of_new_lines():
    from krama_cli.agent import tolerant_replace
    text = "class A:\n    def go(self, n):\n        self.n -= n\n        return self.n\n"
    old = "def go(self, n):\n    self.n -= n"                       # copied with 4 spaces too few
    new = "def go(self, n):\n    if n > self.n:\n        raise ValueError\n    self.n -= n"
    assert tolerant_replace(text, old, new) == (
        "class A:\n    def go(self, n):\n        if n > self.n:\n            raise ValueError\n"
        "        self.n -= n\n        return self.n\n")


def test_tolerant_replace_refuses_when_unsure():
    from krama_cli.agent import tolerant_replace
    text = "x = 1\nx = 1\n"
    assert tolerant_replace(text, "  x = 1", "x = 2") is None          # two places match
    assert tolerant_replace(text, "y = 1", "y = 2") is None            # no place matches


def test_the_same_failed_change_is_not_retried(project):
    wrong = fix_action(old="return a * b")
    model = ScriptedModel(wrong, wrong)
    run_agent("fix it", project, model, PYTHON, yes, say=lambda text: None)
    assert "already tried exactly this" in model.seen[2]


def test_a_fix_undo_fix_loop_is_refused(project):
    wrong = fix_action(old="return a - b", new="return a * b")
    undo = fix_action(old="return a * b", new="return a - b")
    model = ScriptedModel(wrong, undo, wrong)
    run_agent("fix it", project, model, PYTHON, yes, say=lambda text: None)
    assert "exactly the same as after an earlier change" in model.seen[3]
    assert (project / "calc.py").read_text() == "def add(a, b):\n    return a - b\n"   # not changed again


def test_one_undo_back_to_the_start_is_allowed(project):
    wrong = fix_action(old="return a - b", new="return a * b")
    undo = fix_action(old="return a * b", new="return a - b")
    model = ScriptedModel(wrong, undo, fix_action())
    result = run_agent("fix it", project, model, PYTHON, yes, say=lambda text: None)
    assert result.status == "solved" and len(result.edits) == 3


def test_new_lines_get_the_indentation_old_left_out(tmp_path):
    (tmp_path / "stats.py").write_text("def average(values):\n    return sum(values) / len(values)\n")
    (tmp_path / "test_stats.py").write_text("from stats import average\n\ndef test_empty():\n    assert average([]) == 0\n")
    # What the 7B really sent: `old` without its 4 leading spaces, `new` indented from column 0.
    model = ScriptedModel(fix_action("stats.py", "return sum(values) / len(values)",
                                     "if len(values) == 0:\n    return 0\nelse:\n    return sum(values) / len(values)"))
    result = run_agent("fix it", tmp_path, model, PYTHON, yes, say=lambda text: None)
    assert (tmp_path / "stats.py").read_text() == ("def average(values):\n    if len(values) == 0:\n        return 0\n"
                                                   "    else:\n        return sum(values) / len(values)\n")
    assert result.status == "solved"


def test_a_part_of_a_line_is_still_replaced_exactly(project):
    model = ScriptedModel(fix_action(old="a - b", new="a + b"))
    assert run_agent("fix it", project, model, PYTHON, yes, say=lambda text: None).status == "solved"


def test_library_warnings_are_not_shown(tmp_path):
    from krama_cli.agent import run_project_tests
    (tmp_path / "noisy.py").write_text("import warnings\nwarnings.warn('use httpx2 instead', DeprecationWarning)\n")
    (tmp_path / "test_noisy.py").write_text("import noisy\n\ndef test_x():\n    assert 1 == 2\n")
    output = run_project_tests(tmp_path, PYTHON).output
    assert "assert 1 == 2" in output and "httpx2" not in output


def test_the_failed_version_note_quotes_the_error():
    from krama_cli.agent import error_lines
    output = ("E     File \"app.py\", line 13\nE   SyntaxError: invalid syntax\n--- Captured stderr ---\n"
              "some warning\nmore\n=== short test summary info ===\nERROR test_app.py\n1 error in 2.05s")
    assert error_lines(output) == "E     File \"app.py\", line 13\nE   SyntaxError: invalid syntax"
    assert error_lines("a\nb") == "a\nb"


def test_python_import_steps_are_hidden():
    from krama_cli.agent import hide_library_frames
    lines = ["<frozen importlib._bootstrap>:1387: in _gcd_import", "    ???", "test_app.py:2: in <module>",
             "    from app import app", "E   SyntaxError: invalid syntax"]
    assert hide_library_frames(lines) == ["(1 steps outside the project hidden)", "test_app.py:2: in <module>",
                                          "    from app import app", "E   SyntaxError: invalid syntax"]


def test_a_prompt_too_long_for_the_engine_drops_old_steps(project):
    from krama_cli.backends import PromptTooLong

    class SmallEngine(ScriptedModel):
        """Like llama-server with a small context: more than 6 messages do not fit."""
        def chat(self, messages, schema=None):
            if len(messages) > 6:
                raise PromptTooLong("request exceeds the available context size")
            return super().chat(messages, schema)

    read = {"thought": "look", "tool": "read_file", "path": "test_calc.py"}
    model = SmallEngine(read, {"thought": "look", "tool": "read_file", "path": "calc.py"}, read, fix_action())
    result = run_agent("fix it", project, model, PYTHON, yes, say=lambda text: None)
    assert result.status == "solved"            # steps 3 and 4 still ran, with the oldest step left out


def test_rerunning_unchanged_tests_is_refused(project):
    model = ScriptedModel({"thought": "check", "tool": "run_tests"})
    run_agent("fix it", project, model, PYTHON, yes, say=lambda text: None)
    assert "Nothing has changed since the tests last ran" in model.seen[1]


def test_three_wasted_steps_in_a_row_get_a_plain_push(project):
    rerun = {"thought": "check", "tool": "run_tests"}
    model = ScriptedModel(rerun, rerun, rerun)
    run_agent("fix it", project, model, PYTHON, yes, say=lambda text: None)
    assert "in a row that did nothing" not in model.seen[2]
    assert "3 steps in a row that did nothing" in model.seen[3]


def test_empty_old_adds_new_code_at_the_end(tmp_path):
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (tmp_path / "test_calc.py").write_text("from calc import multiply\n\ndef test_m():\n    assert multiply(2, 3) == 6\n")
    # What the 7B really sent to add a function: an empty `old`.
    model = ScriptedModel(fix_action(old="", new="def multiply(a, b):\n    return a * b"))
    result = run_agent("add multiply", tmp_path, model, PYTHON, yes, say=lambda text: None)
    assert result.status == "solved"
    assert (tmp_path / "calc.py").read_text() == "def add(a, b):\n    return a + b\n\n\ndef multiply(a, b):\n    return a * b\n"


def test_empty_old_in_an_empty_file_gives_just_the_new_code(tmp_path):
    (tmp_path / "calc.py").write_text("")
    (tmp_path / "test_calc.py").write_text("from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    model = ScriptedModel(fix_action(old="", new="def add(a, b):\n    return a + b"))
    assert run_agent("write add", tmp_path, model, PYTHON, yes, say=lambda text: None).status == "solved"
    assert (tmp_path / "calc.py").read_text() == "def add(a, b):\n    return a + b\n"


def test_library_steps_are_hidden_from_test_output():
    from krama_cli.agent import hide_library_frames
    lines = ["test_app.py:9: in test_get",
             "    r = client.get('/items/1')",
             r"..\uv\Lib\site-packages\starlette\routing.py:289: in handle",
             "    await self.app(scope, receive, send)",
             "           ^^^^^^^^^^^^^^^^^^^^^^",
             r"C:\Python312\Lib\contextlib.py:618: in close",
             "    self.__exit__(None, None, None)",
             "/usr/lib/python3/site-packages/fastapi/routing.py:175: in app",
             "    await wrap(app)",
             "app.py:12: in get_item",
             "    return ITEMS[item_id]",
             "E   KeyError: 1"]
    assert hide_library_frames(lines) == ["test_app.py:9: in test_get", "    r = client.get('/items/1')",
                                          "(3 steps outside the project hidden)",
                                          "app.py:12: in get_item", "    return ITEMS[item_id]", "E   KeyError: 1"]


def test_reading_an_unchanged_file_again_is_refused(project):
    read = {"thought": "look", "tool": "read_file", "path": "calc.py"}
    model = ScriptedModel(read, read)
    run_agent("fix it", project, model, PYTHON, yes, say=lambda text: None)
    assert "return a - b" in model.seen[1]
    assert "has not changed" in model.seen[2] and "return a - b" not in model.seen[2]


def test_an_unreadable_reply_is_survived(project):
    model = ScriptedModel("this is not json", fix_action())
    result = run_agent("fix it", project, model, PYTHON, yes, say=lambda text: None)
    assert result.status == "solved"
    assert "unreadable reply" in result.log[0]


def test_finishing_while_tests_fail_is_giving_up(project):
    result = run_agent("fix it", project, ScriptedModel(), PYTHON, yes, say=lambda text: None)
    assert result.status == "gave up"


def test_the_step_limit_stops_it(project):
    model = ScriptedModel(*[{"thought": "again", "tool": "run_tests"}] * 5)
    result = run_agent("fix it", project, model, PYTHON, yes, say=lambda text: None, max_steps=3)
    assert result.status == "stopped" and result.steps == 3


def test_the_file_list_skips_krama_and_cache_folders(project):
    (project / ".krama").mkdir()
    (project / ".krama" / "x.py").write_text("")
    (project / "__pycache__").mkdir()
    (project / "__pycache__" / "y.py").write_text("")
    assert list_files(project) == ["calc.py", "test_calc.py"]


def test_fastapi_projects_get_the_status_code_reminder(tmp_path):
    from krama_cli.agent import FASTAPI_NOTE, start_message

    class Tests:
        output = "1 failed"
    (tmp_path / "app.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")
    assert FASTAPI_NOTE in start_message("Fix it", tmp_path, Tests())


def test_other_projects_do_not_get_the_fastapi_reminder(project):
    from krama_cli.agent import FASTAPI_NOTE, start_message

    class Tests:
        output = "1 failed"
    (project / "test_api.py").write_text("from fastapi.testclient import TestClient\n", encoding="utf-8")
    (project / "notes.py").write_text("# we might use fastapi later\n", encoding="utf-8")
    assert FASTAPI_NOTE not in start_message("Fix it", project, Tests())


def test_code_in_a_src_folder_is_found(tmp_path):
    from krama_cli.agent import run_project_tests
    (tmp_path / "src" / "shapes").mkdir(parents=True)
    (tmp_path / "src" / "shapes" / "__init__.py").write_text("def area(w, h):\n    return w * h\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_shapes.py").write_text(
        "from shapes import area\n\ndef test_area():\n    assert area(2, 3) == 6\n", encoding="utf-8")
    result = run_project_tests(tmp_path, PYTHON)
    assert result.passed, result.output


def test_code_in_a_src_folder_is_found(tmp_path):
    from krama_cli.agent import run_project_tests
    write(tmp_path, {"src/shapes/__init__.py": "def area(w, h):\n    return w * h\n",
                     "tests/test_shapes.py": "from shapes import area\n\ndef test_area():\n    assert area(2, 3) == 6\n"})
    result = run_project_tests(tmp_path, PYTHON)
    assert result.passed, result.output


def test_the_projects_own_steps_show_when_a_test_changes_folder(tmp_path):
    from krama_cli.agent import run_project_tests
    write(tmp_path, {"calc.py": "def half(n):\n    raise ValueError('no')\n",
                     "test_calc.py": "from calc import half\n\ndef test_half(tmp_path, monkeypatch):\n"
                                     "    monkeypatch.chdir(tmp_path)\n    assert half(4) == 2\n"})
    output = run_project_tests(tmp_path, PYTHON).output
    assert "calc.py:2: in half" in output and "hidden" not in output


def test_a_change_that_changes_nothing_is_refused(project):
    model = ScriptedModel(fix_action(new="return a - b"))
    result = run_agent("fix it", project, model, PYTHON, yes, say=lambda text: None)
    assert result.edits == [] and "nothing would change" in model.seen[1]


# ---- large projects

def write(folder, files):
    for path, text in files.items():
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / path).write_text(text, encoding="utf-8")


@pytest.fixture
def large(tmp_path):
    filler = "".join(f"def other_{n}(x):\n    return x + {n}\n\n\n" for n in range(90))
    write(tmp_path, {
        "shop.py": filler + "def total(prices):\n    return sum(prices) - 1\n\n\ndef count(prices):\n    return len(prices)\n",
        "test_shop.py": "from shop import count, other_3, total\n\ndef test_total():\n    assert total([1, 2]) == 3\n\n"
                        "def test_count():\n    assert count([1, 2]) == 2\n\ndef test_other():\n    assert other_3(1) == 4\n"})
    return tmp_path


def test_a_large_project_shows_the_code_that_probably_holds_the_bug(large):
    model = ScriptedModel(fix_action("shop.py", "return sum(prices) - 1", "return sum(prices)"))
    result = run_agent("fix it", large, model, PYTHON, yes, say=lambda text: None, repair=False)
    assert result.status == "solved"
    assert "total in shop.py:" in model.seen[0] and "361 | def total(prices):" in model.seen[0]
    assert "assert total([1, 2]) == 3" in model.seen[0] and "count in shop.py" not in model.seen[0]


def test_a_large_project_can_be_searched_and_read_from_any_line(large):
    model = ScriptedModel({"thought": "", "tool": "find", "old": "sum(prices)"},
                          {"thought": "", "tool": "read_file", "path": "shop.py"},
                          {"thought": "", "tool": "read_file", "path": "shop.py", "line": 361})
    run_agent("fix it", large, model, PYTHON, yes, say=lambda text: None, repair=False)
    assert "shop.py:362: return sum(prices) - 1" in model.seen[1]
    assert "line 1: other_0" in model.seen[2]
    assert " 362 |     return sum(prices) - 1" in model.seen[3] and "other_0" not in model.seen[3]


def test_in_a_large_project_a_change_that_breaks_more_is_undone(large):
    before = (large / "shop.py").read_text(encoding="utf-8")
    model = ScriptedModel(fix_action("shop.py", "return len(prices)", "return 0"))
    result = run_agent("fix it", large, model, PYTHON, yes, say=lambda text: None, repair=False)
    assert "made it worse: 2 tests failed and 1 passed, before it 1 failed and 2 passed" in model.seen[1]
    assert (large / "shop.py").read_text(encoding="utf-8") == before and result.edits == []


def test_a_small_project_keeps_its_short_prompt(project):
    model = ScriptedModel()
    run_agent("fix it", project, model, PYTHON, yes, say=lambda text: None)
    assert "probably" not in model.seen[0]


# ---- repair.py: one suspect at a time

def fixes(*found):
    return {"thought": "", "fixes": [{"line": line, "old": old, "new": new} for line, old, new in found]}


def text_of(large):
    return (large / "shop.py").read_text(encoding="utf-8")


def test_repair_asks_about_the_suspect_and_makes_only_the_fix_that_works(large):
    shown = []
    model = ScriptedModel(fixes((362, "return sum(prices) - 1", "return 0"),
                                (362, "return sum(prices) - 1", "return sum(prices)")))
    result = run_agent("fix it", large, model, PYTHON, lambda path, diff: shown.append(diff) or True,
                       say=lambda text: None)
    assert result.status == "solved" and result.steps == 1 and result.edits == ["shop.py"]
    assert "def total(prices):\n    return sum(prices)\n" in text_of(large)
    assert len(shown) == 1 and "return 0" not in shown[0]               # the wrong one was never shown or made
    assert "> 362 |     return sum(prices) - 1   # <- prices = [1, 2], returns 2" in model.seen[0] and "assert total([1, 2]) == 3" in model.seen[0]


def test_repair_says_what_was_tried_when_it_asks_again(large):
    model = ScriptedModel(fixes((362, "return sum(prices) - 1", "return 0")),
                          fixes((362, "sum(prices) - 1", "sum(prices)")))
    result = run_agent("fix it", large, model, PYTHON, yes, say=lambda text: None)
    assert result.status == "solved" and "did not work" not in model.seen[0]
    assert "did not work" in model.seen[1] and "return 0" in model.seen[1]


def test_repair_needs_a_yes(large):
    before = text_of(large)
    model = ScriptedModel(fixes((362, "return sum(prices) - 1", "return sum(prices)")))
    result = run_agent("fix it", large, model, PYTHON, lambda path, diff: False, say=lambda text: None)
    assert result.status != "solved" and text_of(large) == before and result.edits == []


def test_repair_finds_two_bugs_one_after_the_other(large):
    (large / "shop.py").write_text(text_of(large).replace("return len(prices)", "return len(prices) + 1"), encoding="utf-8")
    both = fixes((362, "return sum(prices) - 1", "return sum(prices)"), (366, "return len(prices) + 1", "return len(prices)"))
    result = run_agent("fix it", large, ScriptedModel(both, both, both, both), PYTHON, yes, say=lambda text: None)
    assert result.status == "solved" and result.edits == ["shop.py", "shop.py"]


def test_repair_leaves_the_files_alone_when_nothing_works(large):
    before = text_of(large)
    model = ScriptedModel("not json", fixes((1, "not in the file", "x")), fixes((362, "return sum(prices) - 1", "return (")))
    result = run_agent("fix it", large, model, PYTHON, yes, say=lambda text: None)
    assert result.status == "gave up" and text_of(large) == before


def test_repair_fills_gaps_before_it_asks(large):
    model = GapModel({"def total(prices):": "return sum(prices)  # add them up"})
    shown = []
    result = run_agent("fix it", large, model, PYTHON, lambda path, diff: shown.append(diff) or True,
                       say=lambda text: None)
    assert result.status == "solved" and result.steps == 1 and model.seen == [] and len(shown) == 1
    assert "def total(prices):\n    return sum(prices)\n" in text_of(large)       # without the remark
    assert not any("sum(prices) - 1" in before + after for before, after in model.gaps[1:]
                   if before.endswith("def total(prices):\n    "))                 # the model never sees the hidden line


def lose_lines(large):
    """`total` loses the two lines that add up the prices."""
    whole = "def total(prices):\n    result = 0\n    for price in prices:\n        result += price\n    return result\n"
    lost = whole.replace("    for price in prices:\n        result += price\n", "")
    text = text_of(large).replace("def total(prices):\n    return sum(prices) - 1\n", lost)
    assert lost in text
    (large / "shop.py").write_text(text, encoding="utf-8")
    return whole


def test_repair_adds_lines_that_are_missing(large):
    whole, shown = lose_lines(large), []
    model = GapModel({}, added={"    result = 0": "for price in prices:\n        result += price\n    return result\n"})
    result = run_agent("fix it", large, model, PYTHON, lambda path, diff: shown.append(diff) or True,
                       say=lambda text: None)
    assert result.status == "solved" and result.edits == ["shop.py"] and len(shown) == 1
    assert whole in text_of(large)              # and the `return` the model wrote again is not there twice
    assert model.seen and result.log[-1].startswith("   all pass: after line 362, added: 'for price")
    assert "add lines" in result.log[-2] or "add lines" in result.log[-3]      # only when all else had failed


def test_adding_lines_starts_from_the_files_as_they_were(large):
    """The search before it made a change that helps one test but is wrong."""
    whole = lose_lines(large)
    (large / "test_none.py").write_text("from shop import total\n\ndef test_one():\n    assert total([9]) == 9\n", encoding="utf-8")
    model = GapModel({"    result = 0": "return 3"},
                     added={"    result = 0": "for price in prices:\n        result += price"})
    result = run_agent("fix it", large, model, PYTHON, yes, say=lambda text: None)
    assert result.status == "solved" and result.edits == ["shop.py"]
    assert whole in text_of(large) and "return 3" not in text_of(large)
    assert any("return 3" in line and " fail: " in line for line in result.log)     # it was there for a while


def test_adding_lines_needs_a_yes_and_else_keeps_what_there_was(large):
    lose_lines(large)
    (large / "test_none.py").write_text("from shop import total\n\ndef test_one():\n    assert total([9]) == 9\n", encoding="utf-8")
    model = GapModel({"    result = 0": "return 3"},
                     added={"    result = 0": "for price in prices:\n        result += price"})
    result = run_agent("fix it", large, model, PYTHON, lambda path, diff: "for price" not in diff, say=lambda text: None)
    assert result.status != "solved" and result.edits == ["shop.py"]
    assert "    result = 0\n    return 3\n" in text_of(large)


def test_lines_are_added_in_two_places(large):
    lost = ("def total(prices, tax=0):\n    result = 0\n    if tax:\n        result = 0\n        return result\n    return result\n")
    text = text_of(large).replace("def total(prices):\n    return sum(prices) - 1\n", lost)
    (large / "shop.py").write_text(text, encoding="utf-8")
    (large / "test_tax.py").write_text("from shop import total\n\ndef test_tax():\n    assert total([1, 2], tax=1) == 4\n",
                                       encoding="utf-8")
    model = GapModel({}, added={"        result = 0": "result += sum(prices) + tax"})
    model.added["    result = 0"] = "result += sum(prices)"
    result = run_agent("fix it", large, model, PYTHON, yes, say=lambda text: None)
    assert result.status == "solved" and "result = 0\n        result += sum(prices) + tax\n" in text_of(large)


def test_adding_goes_first_when_a_name_was_never_set(large):
    text = text_of(large).replace("    return sum(prices) - 1", "    return result")
    (large / "shop.py").write_text(text, encoding="utf-8")
    model = GapModel({}, added={"def total(prices):": "result = sum(prices)"})
    result = run_agent("fix it", large, model, PYTHON, yes, say=lambda text: None)
    assert result.status == "solved" and result.steps == 0 and len(model.gaps) == 1        # the one that asks if it can
    assert "def total(prices):\n    result = sum(prices)\n    return result\n" in text_of(large)


def test_places_for_missing_lines_are_next_to_code_that_ran():
    text = ("def f(x):\n    'about f'\n    if x > 3:\n        y = 1\n        return y\n    elif x:\n        y = g(\n            x)\n"
            "    else: y = 0\n    return y\n")
    ran = {1: [], 3: [], 6: [], 7: [], 10: []}
    assert places_between(text, 1, 10, ran) == [(2, "    "), (6, "        "), (8, "        "), (9, "    ")]
    assert (3, "        ") in places_between(text, 1, 10, None) and (5, "        ") not in places_between(text, 1, 10, None)
    assert places_between(text, 7, 8, ran) == [(8, "        ")]


def test_added_lines_must_be_python_and_change_something():
    text = "def f(x):\n    y = x\n    return y\n"
    add = lambda new: added_lines(type("Model", (), {"fill": lambda self, *gap, many: new})(), text, 1, 3, 2, "    ")
    assert add("") == add("return y") == add("# a remark") == add("if (") == []
    assert add("y += 1\n    y *= 2\n    return y") == [
        ("def f(x):\n    y = x\n    y += 1\n    y *= 2\n    return y\n", "y += 1\ny *= 2"),
        ("def f(x):\n    y = x\n    y += 1\n    return y\n", "y += 1")]
    assert add("y += 1\n    y = (")[0][1] == "y += 1"            # the end was cut off


def test_the_function_with_the_first_fix_is_looked_at_first(large):
    assert changed_function("def a():\n    return 1\n\ndef b():\n    return 1\n",
                            "def a():\n    return 1\n\ndef b():\n    return 2\n") == "b"
    # Two mistakes in `area`; `near` is as suspect, and comes first in the file.
    text = text_of(large) + ("\n\ndef near(a):\n    return a\n\n\ndef area(a, b, half):\n    if half:\n        return a * b / 3\n"
                             "    return near(a) + b\n")
    (large / "shop.py").write_text(text.replace("sum(prices) - 1", "sum(prices)"), encoding="utf-8")
    (large / "test_area.py").write_text("from shop import area\n\ndef test_area():\n    assert area(3, 4, False) == 12\n\n"
                                        "def test_half():\n    assert area(3, 4, True) == 6\n", encoding="utf-8")
    model = GapModel({"        return a * b / 2": "return near(a) * b", "    if half:": "return a * b / 2"})
    result = run_agent("fix it", large, model, PYTHON, yes, say=lambda text: None)
    assert result.status == "solved" and result.edits == ["shop.py", "shop.py"]
    steps = [line for line in result.log if line[0].isdigit()]
    assert steps[-1].split(": ", 2)[2].startswith("area")
    assert len(set(model.gaps)) == len(model.gaps)                # no gap was asked about twice


@pytest.mark.parametrize("size", ["small", "large"])
def test_tests_that_stop_running_are_not_a_pass(size, project, large):
    folder = large if size == "large" else project
    for path in ("calc.py", "test_calc.py") if size == "large" else ("shop.py", "test_shop.py"):
        (folder / path).unlink()                # both fixtures share one folder: keep one project
    code, name = ("shop.py", "total") if size == "large" else ("calc.py", "add")
    test = folder / f"test_{code}"
    test.write_text(f"import {code[:-3]}, pytest\n\nif not hasattr({code[:-3]}, '{name}'):\n"
                    f"    pytest.skip('nothing to test', allow_module_level=True)\n\n" + test.read_text(encoding="utf-8"),
                    encoding="utf-8")
    before = (folder / code).read_text(encoding="utf-8")
    model = ScriptedModel(fix_action(code, f"def {name}(", "def other("))
    result = run_agent("fix it", folder, model, PYTHON, yes, say=lambda text: None, repair=False)
    assert result.status != "solved" and (folder / code).read_text(encoding="utf-8") == before
    assert any("no longer run" in seen for seen in model.seen)


def test_skipped_tests_that_were_hidden_by_an_error_are_fine():
    start = TestRun(False, "", 1, 0, 0)                          # one file could not be loaded
    assert not hides_tests(TestRun(True, "", 0, 5, 3), start)
    start = TestRun(False, "", 2, 874, 2)
    assert hides_tests(TestRun(True, "", 0, 732, 146), start) and hides_tests(TestRun(True, "", 0, 874, 4), start)
    assert not hides_tests(TestRun(True, "", 0, 876, 2), start)


def test_repair_asks_when_no_filled_gap_works(large):
    model = GapModel({"def total(prices):": "return 0"}, fixes((362, "return sum(prices) - 1", "return sum(prices)")))
    result = run_agent("fix it", large, model, PYTHON, yes, say=lambda text: None)
    assert result.status == "solved" and result.steps > 1 and len(model.seen) == 1
    assert "did not work" not in model.seen[0]


def test_a_question_without_lines_that_ran_is_not_asked():
    from krama_cli.repair import Question, ask_for_fixes
    clues = type("Clues", (), {"values": {"a.py": {9: []}}, "source": "", "output": ""})()
    model = ScriptedModel()
    assert ask_for_fixes(model, "fix", clues, "x = 1\n", Question("a.py", [(1, 1, "a")])) == [] and model.seen == []


def test_a_large_project_has_a_time_limit(large, monkeypatch):
    from krama_cli import agent
    monkeypatch.setattr(agent, "LARGE_TIME_LIMIT", -1)
    monkeypatch.setattr(agent, "ADD_TIME_LIMIT", -1)
    before, model = text_of(large), GapModel({"def total(prices):": "return sum(prices)"})
    result = run_agent("fix it", large, model, PYTHON, yes, say=lambda text: None)
    assert result.status == "stopped" and "minutes" in result.summary and result.steps == 0
    assert model.seen == [] and text_of(large) == before


def test_a_filled_gap_that_changes_nothing_or_is_not_python_is_skipped():
    text = "def f(x):\n    if x > 3:\n        return 'a # b'\n    return x\n"
    fill = lambda new: fill_gap(type("Model", (), {"fill": lambda self, before, after: new})(), text, 1, 4, 3)
    assert fill('return "a # b"  # the same') is None and fill("return (") is None and fill("") is None
    assert fill("return 'c  # d'  # new")[1] in ("return 'c  # d'  # new", "return 'c  # d'")
    assert fill("return 1  # one") == (text.replace("'a # b'", "1"), "return 1")


def test_a_fix_goes_to_the_place_nearest_to_its_line():
    text = "def a():\n    x = 1\n    y = 2\n    x = 1\n\ndef b():\n    x = 1\n"
    fix = {"line": 4, "old": "x = 1", "new": "x = 3\nz = 4"}
    assert corrected(text, [(1, 4, "a")], fix) == text.replace("y = 2\n    x = 1", "y = 2\n    x = 3\n    z = 4")
    assert corrected(text, [(1, 4, "a")], {"line": 7, "old": "def b():", "new": "def c():"}) is None


def test_long_functions_are_asked_about_in_parts_and_short_ones_together():
    found = questions([(1, "a.py", (1, 250, "long")), (0.9, "b.py", (1, 5, "one")), (0.8, "b.py", (7, 9, "two")),
                       (0.7, "b.py", (2, 4, "one.inner"))])
    assert [(q.path, [part[:2] for part in q.parts]) for q in found] == [
        ("a.py", [(1, 100)]), ("a.py", [(101, 200)]), ("a.py", [(201, 250)]), ("b.py", [(1, 5), (7, 9)])]


# ---- giving up

def test_changes_that_did_not_help_are_put_back(project):
    model = ScriptedModel(fix_action(new="return a * b"),
                          {"thought": "", "tool": "create_file", "path": "extra.py", "new": "x = 1\n"})
    result = run_agent("fix it", project, model, PYTHON, yes, say=lambda text: None)
    assert result.status == "gave up" and "put back" in result.summary and result.edits == []
    assert (project / "calc.py").read_text() == BUGGY["calc.py"] and not (project / "extra.py").exists()
    kept = [path.read_text() for path in (project / ".krama" / "backups").rglob("calc.py")]
    assert any("a * b" in text for text in kept)


def test_changes_that_helped_some_tests_are_kept(project):
    (project / "test_more.py").write_text("def test_never():\n    assert False\n", encoding="utf-8")
    result = run_agent("fix it", project, ScriptedModel(fix_action()), PYTHON, yes, say=lambda text: None)
    assert result.status == "gave up" and result.edits == ["calc.py"]
    assert "a + b" in (project / "calc.py").read_text()


def test_a_file_that_cannot_be_loaded_counts_as_worse():
    before, broken = TestRun(False, "", 6, 90), TestRun(False, "", 1, 0)
    assert is_worse(broken, before) and is_better(before, broken)


@pytest.mark.parametrize("ending", [b"\n", b"\r\n"])
def test_a_change_keeps_the_files_line_endings(project, ending):
    (project / "calc.py").write_bytes(BUGGY["calc.py"].encode().replace(b"\n", ending))
    run_agent("fix it", project, ScriptedModel(fix_action()), PYTHON, yes, say=lambda text: None)
    assert (project / "calc.py").read_bytes() == b"def add(a, b):\n    return a + b\n".replace(b"\n", ending)


def test_repair_offers_only_lines_the_failing_test_ran():
    text = ("def f(x):\n    # a note\n    if (x >\n            3):\n        return 1\n    try:\n        y = g(x)\n"
            "    except ValueError:\n        y = 0\n    return y\n")
    ran = {1: [], 3: ["x = 1"], 6: [], 7: [], 10: ["y = 2"]}
    assert choices(text, [(1, 10, "f")], ran) == [1, 3, 4, 6, 7, 10]
    assert choices(text, [(1, 10, "f")], None) == [1, 3, 4, 5, 6, 7, 8, 9, 10]
    assert with_values(text, 10, 10, ran) == ">  10 |     return y   # <- y = 2"


def test_watching_a_test_notes_plain_values_and_what_self_holds(tmp_path):
    write(tmp_path, {"box.py": "class Box:\n    def __init__(self, size):\n        self.size = size\n\n"
                               "    def grow(self, times):\n        total = self.size\n        for n in range(times):\n"
                               "            total += n\n        return total\n",
                     "test_box.py": "from box import Box\n\ndef test_grow():\n    assert Box(2).grow(3) == 6\n"})
    values, output = watch(tmp_path, PYTHON, "test_box.py::test_grow")
    assert values["box.py"][6] == ["self.size = 2, total = 2"]
    assert values["box.py"][8] == ["n = 0, total = 2", "n = 1, total = 3", "n = 2, total = 5"]
    assert values["box.py"][9] == ["total = 5, returns 5"] and "assert 5 == 6" in output
