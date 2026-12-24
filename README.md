<p align="center">
  <img src="brand/krama-banner.png" alt="Krama: the coding helper that lives on your laptop and checks its own work" width="100%">
</p>

<p align="center">
  <a href="https://github.com/Pranav-0710/Krama/actions/workflows/install-test.yml"><img src="https://github.com/Pranav-0710/Krama/actions/workflows/install-test.yml/badge.svg?branch=main" alt="Install test on clean computers"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache_2.0-F5A800" alt="License: Apache 2.0"></a>
  <img src="https://img.shields.io/badge/status-beta-24122E" alt="Status: beta">
  <a href="https://huggingface.co/CoBeDigger/krama-coder-1.5b"><img src="https://img.shields.io/badge/model-Hugging_Face-24122E" alt="Model on Hugging Face"></a>
</p>

<p align="center">
  <a href="#install">Install</a> ·
  <a href="#use-it">Use it</a> ·
  <a href="#results">Results</a> ·
  <a href="#limits">Limits</a> ·
  <a href="docs/build-log.md">Build log</a>
</p>

# Introducing Krama

Krama is a free coding helper for people learning **Python** and **FastAPI**. It runs on your own laptop, with no account, no API key and no internet once it is installed.

Ask it a question, and it answers with a plan, the code, and why the code works. Point it at a project with a failing test, and it looks for the broken line, shows you the change, and waits for your yes. Either way it **runs the code before it calls it done**.

<p align="center">
  <a href="https://cdn.jsdelivr.net/gh/Pranav-0710/Krama@3418c12/brand/krama-film.mp4"><img src="brand/krama-film-preview.webp" alt="Scenes from the Krama film" width="800"></a>
  <br>
  <a href="https://cdn.jsdelivr.net/gh/Pranav-0710/Krama@3418c12/brand/krama-film.mp4">▶ Watch the film (43 seconds, with sound)</a>
</p>

## Why Krama

- **It checks its own work.** Krama runs the code it wrote and tests it. If the code breaks, it tries again.
- **It asks first.** `krama fix` shows every change and does nothing until you type `y`. Your old files are kept.
- **It teaches.** Answers come as Plan, Code and Why, not just a block to paste.
- **It stays home.** The model runs on your computer. Your questions and code are not sent anywhere.
- **It tells you when to worry.** If a fix passes the tests but looks wrong, Krama can print `CAREFUL` and say why.

## Install

**Windows.** Open PowerShell and paste this line:

```powershell
powershell -ExecutionPolicy Bypass -c "irm https://raw.githubusercontent.com/Pranav-0710/Krama/main/install.ps1 | iex"
```

**macOS or Linux** (newer, less tested):

```sh
curl -LsSf https://raw.githubusercontent.com/Pranav-0710/Krama/main/install.sh | sh
```

Then open a **new** terminal and type `krama`.

You don't need Python, Git or administrator rights. The line installs [uv](https://docs.astral.sh/uv/) if you don't have it, then krama, then the model that fits your computer:

| Your computer's memory | Model | Download, once |
|---|---|---|
| 16 GB or more | Qwen2.5-Coder-7B | 4.7 GB |
| Less than 16 GB | Krama 1.5B | 1 GB |

Run the same line again to update. If your internet drops, the download tries again by itself. If it gives up, run the line again and it goes on where it stopped. Still stuck? [Tell us](https://github.com/Pranav-0710/Krama/issues/new?template=feedback.yml).

<details>
<summary>Choose the model yourself, install by hand, or uninstall</summary>

<br>

**Choose the model.** After installing, `krama setup --size 1.5b` or `krama setup --size 7b` switches.

**Install by hand**, if you already have uv:

```sh
uv tool install "krama-cli @ https://github.com/Pranav-0710/Krama/archive/refs/heads/main.zip#subdirectory=cli"
krama setup
```

**Uninstall.** Run `uv tool uninstall krama-cli`, then delete krama's folder, which holds the models: `%LOCALAPPDATA%\krama` on Windows, `~/Library/Application Support/krama` on macOS, `~/.local/share/krama` on Linux.

More options, and how to use Ollama instead, are in the [krama guide](cli/README.md).

</details>

## Use it

### Ask a question

```sh
krama "write a function that returns the largest number in a list"
```

````text
Plan:
1. Define a function named `find_largest_number`.
2. Use the built-in `max()` function to find the largest number in the list.
3. Return the largest number.

Code:
```python
def find_largest_number(numbers):
    return max(numbers)
```

Why:
- The `max()` function is a built-in Python function that efficiently finds the largest item in an iterable, such as a list.
...

[self-check: the code ran without errors, and 5 of Krama's own tests passed.]
  ok   assert find_largest_number([1, 2, 3]) == 3
  ok   assert find_largest_number([-5, -2, -3, -1]) == -1
  ...
````

Type `krama` on its own to keep asking.

### Fix a failing test

In your project's folder (this needs Python with pytest: `python -m pip install pytest`):

```sh
krama fix
```

```diff
  step 1: read_file shop.py
  step 2: replace_in_file shop.py  (The discount is being added instead of subtracted.)

  Krama wants to change shop.py:
-    return amount * (1 + discount / 100)
+    return amount * (1 - discount / 100)
  Make this change? [y/N]: y

  [solved] All tests pass.
```

Both examples are real answers from the 7B model, shortened.

## How it works

```mermaid
flowchart LR
    A[Your question<br>or failing test] --> B[Model on<br>your laptop]
    B --> C[Run it in a<br>limited process]
    C -->|it breaks| B
    C -->|it works| D[You see the code,<br>the tests and why]
```

For larger projects, `krama fix` does not trust the model to know which line is wrong, because small models are bad at that. It runs your failing test, notes which lines ran, hides one line at a time, and lets the model write that line again. Your tests decide which version stays.

## Results

These bugs were put into real open-source projects by chance, and we did not look at them before the run. A fix counts as **right** only if it also behaves like the project's original code, because tests can miss mistakes.

| Test, with the 7B model | Tests pass | Really right |
|---|---|---|
| One-line bugs in 6 Python projects | 9 of 12 | **8 of 12** |
| Bugs in 2 FastAPI login add-ons | 9 of 12 | **8 of 12** |
| Bugs of several lines in the 6 Python projects | 4 of 12 | **2 of 12** |

The first row ran on an ordinary laptop, without using a graphics card. Its fixes took 19 seconds to 6 minutes. The other two ran on a cloud graphics card, so expect a laptop to be slower and to solve fewer. Twelve bugs is a small test: read these as a first look, not a promise.

On 20 small practice projects kept for judging, `krama fix` solved 18.

Every number, including the ideas that failed, is in the [build log](docs/build-log.md). The tests are in [`eval/`](eval).

## Limits

Krama is a **beta**. Please know this before you rely on it:

- **It makes mistakes.** On larger projects, a few fixes passed every test and were still wrong. The `CAREFUL` warning catches some of these, not all.
- **It knows Python and FastAPI.** It is not a general coding assistant.
- **It takes time.** Krama shows its answer while it writes it, but on a laptop the 7B model with its checks can still need two minutes to finish.
- **Big jobs are out of reach.** Bugs spread over several lines often beat it, and so do projects whose tests take longer than 60 seconds.
- **The safety box is a guard, not a wall.** Krama limits the code it runs and refuses risky code, but read code before you use it. [How it works](cli/README.md#safety).

## The models

| | Krama 1.5B | Qwen2.5-Coder-7B |
|---|---|---|
| Made by | This project, fine-tuned from Qwen2.5-Coder-1.5B-Instruct | The Qwen team, used as it is |
| Best for | Computers with less than 16 GB | Better answers, and `krama fix` |
| Get it | [Hugging Face](https://huggingface.co/CoBeDigger/krama-coder-1.5b) | [Hugging Face](https://huggingface.co/Qwen/Qwen2.5-Coder-7B-Instruct-GGUF) |

We also trained our own 7B. The original did better in our tests, so Krama uses the original.

## Help make it better

Krama gets better when people tell us where it fails. If it gave you a wrong answer, felt slow or would not install, [fill in the short feedback form](https://github.com/Pranav-0710/Krama/issues/new?template=feedback.yml). You need a free GitHub account, and everyone can read what you write, so leave out anything private.

To work on krama itself:

```sh
git clone https://github.com/Pranav-0710/Krama.git
cd Krama
uv run --no-project --with ./cli --with pytest --with fastapi --with httpx python -m pytest -q cli/tests
```

## Thanks

Krama stands on [Qwen2.5-Coder](https://huggingface.co/Qwen) by the Qwen team, [llama.cpp](https://github.com/ggml-org/llama.cpp), and [uv](https://github.com/astral-sh/uv) by Astral.

"Krama" is Sanskrit for order, or sequence: first the plan, then the code, then the why.

## License

[Apache 2.0](LICENSE). Both models are Apache 2.0 too.
