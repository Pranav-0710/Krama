"""What a new computer does to krama: a fake Python, no pytest, no Python at all, many cores."""
import os
import sys

import pytest

from krama_cli import agent, main
from krama_cli.check import clean_env, find_python


def fake_python(folder):
    """Like the `python` of a new Windows computer: it only prints where to get Python."""
    folder.mkdir()
    if sys.platform == "win32":
        (folder / "python.bat").write_text("@echo Python was not found\n@exit /b 9009\n")
    else:
        (folder / "python").write_text("#!/bin/sh\necho Python was not found\nexit 1\n")
        (folder / "python").chmod(0o755)
    return str(folder)


def test_a_python_that_does_not_run_is_passed_over(tmp_path, monkeypatch):
    fake = fake_python(tmp_path / "fake")
    monkeypatch.setenv("PATH", fake)
    assert find_python() is None
    real = os.path.dirname(sys.executable)
    monkeypatch.setenv("PATH", os.pathsep.join([fake, "", real]))
    assert os.path.dirname(find_python()) == real


def test_krama_fix_without_python_says_what_to_install(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PATH", fake_python(tmp_path / "fake"))
    with pytest.raises(SystemExit) as stop:
        main.fix_command([])
    assert stop.value.code == 1 and "python.org" in capsys.readouterr().err


def test_without_pytest_the_model_is_not_asked(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "run_contained", lambda *a, **k: (1, "python: No module named pytest"))
    (tmp_path / "test_a.py").write_text("def test_a():\n    assert False\n")
    result = agent.run_agent("fix it", tmp_path, None, sys.executable, lambda path, diff: True, say=lambda text: None)
    assert result.status == "stopped" and "pip install pytest" in result.summary and not result.edits


def test_maths_libraries_get_one_core():
    assert clean_env()["OPENBLAS_NUM_THREADS"] == "1"
