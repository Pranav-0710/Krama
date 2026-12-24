# krama (command-line tutor)

Ask Krama a Python or FastAPI question in your terminal. On a computer with 16 GB of memory it runs [Qwen2.5-Coder-7B](https://huggingface.co/Qwen/Qwen2.5-Coder-7B-Instruct-GGUF); on smaller ones, the [Krama 1.5B](https://huggingface.co/CoBeDigger/krama-coder-1.5b) model.
Before it shows you code, it runs that code on your computer. If the code crashes, Krama gets the error and tries to fix it, up to two more times.

It works offline. Your questions and code never leave your computer.

## Install

1. Install [uv](https://docs.astral.sh/uv/), a small program that installs Python tools. In PowerShell on Windows:

   ```powershell
   powershell -ExecutionPolicy Bypass -c "irm https://astral.sh/uv/install.ps1 | iex"
   ```

   Then close PowerShell and open it again. (On macOS or Linux: `curl -LsSf https://astral.sh/uv/install.sh | sh`.)

2. Install the `krama` command. You do not need Git, and uv brings its own Python:

   ```powershell
   uv tool install "krama-cli @ https://github.com/Pranav-0710/Krama/archive/refs/heads/main.zip#subdirectory=cli"
   ```

   If you have a copy of this repository, `uv tool install ./cli` in its main folder does the same.

3. Set up the built-in engine. This downloads llama.cpp's ready-made engine for your computer (13-25 MB) and a model, once, and checks both against fixed fingerprints. No Ollama and no compiler are needed:

   ```sh
   krama setup
   ```

   The model depends on your computer's memory:
   - 16 GB or more (krama counts 14 GB and up, since a 16 GB computer reports a little less): Qwen2.5-Coder-7B, 4.7 GB. It solved 39 of krama's 40 agent test projects, more than any Krama model.
   - Less: the Krama 1.5B model, 986 MB.

   `krama setup --size 1.5b` or `--size 7b` chooses one yourself. Already have the model file? `krama setup --model-file path/to/the-model.gguf` uses it instead of downloading it again (either model).

   Prefer Ollama? Skip `krama setup` and run `ollama pull hf.co/CoBeDigger/krama-coder-1.5b` instead. krama uses the built-in engine when it is set up, and Ollama otherwise (`--backend local` or `--backend ollama` chooses one).

Files go in `%LOCALAPPDATA%\krama` on Windows, `~/Library/Application Support/krama` on macOS and `~/.local/share/krama` on Linux.

## Use

```sh
krama "write a function that returns the largest number in a list"
```

Run `krama` on its own to keep asking questions; type `exit` to stop.

### Fix a project's failing tests

In your project's folder:

```sh
krama fix
```

Krama runs your tests, looks for the line that breaks them, shows you each change and asks `Make this change? [y/N]`. Nothing is changed unless you answer `y`, and the old files are kept in `.krama/backups/`. This needs your own Python with pytest (`python -m pip install pytest`). It works best with the 7B model, and it still misses bugs and makes mistakes, so read each change.

### The self-check

The self-check has two parts:

1. **Does it run?** krama runs the code. If it crashes, Krama gets the error and tries again (up to two more times).
2. **Does it do what you asked?** Krama writes 3 to 5 small tests from your question, seeing only the names of its functions and endpoints, not their code. krama runs each test on a fresh copy of the code and shows them under the answer:

   ```
   [self-check: the code ran without errors, and 1 of 3 of Krama's own tests failed ...]
     ok   assert to_snake_case('abc') == 'abc'
     FAIL assert to_snake_case('HelloWorld') == 'hello_world'   (got 'helloworld')
   ```

   If tests clearly fail (two or more, or a crash), Krama is asked to fix the code. A fix is only kept if it still runs and passes more of the same tests. One failed test on its own is only a warning, because a small model's test can be wrong too.

Treat a failed test as "look here", not as proof, and a passed test as a start, not proof. `--no-tests` skips part 2 (faster).

The last line can also say `self-check FAILED` (the code still crashes after three tries; the error is shown) or `self-check skipped` with the reason (for example FastAPI is not installed, or the code deletes files).

Options: `--no-check` shows the answer without running it, `--yes` runs the self-check without asking, `--backend ollama` picks the engine (Ollama is the only one so far), `--model NAME` uses another model, and `--python PATH` picks the Python that runs the check (by default, the `python` on your PATH, so the libraries in your project are found).

## Safety

The self-check runs model-written code on your computer, so it is careful in layers:

1. **It asks you first.** Answer `y` (yes), `n` (no) or `a` (always; saved in `%LOCALAPPDATA%\krama\settings.json` on Windows, `~/.config/krama/settings.json` elsewhere). `--yes` allows it for one run. With no terminal to ask in, it does not run the code.
2. **It looks before running.** Code that deletes or writes files, starts programs, uses the network, or tries tricks to get around this look is not run.
3. **It runs the code in a limited process:** a new empty folder, none of your secret settings (environment variables such as tokens), 10 seconds and 512 MB at most. On Windows the code also cannot start other programs, and it is killed together with anything it started.
4. **It only suggests installing well-known libraries.** If the code imports a module that is not on its list, krama treats the name as a possible mistake. It does not tell you to install it, because a made-up name could match a fake package.

This is a guard, not a full sandbox: the code could still read your files or reach the network in ways step 2 does not spot. Read code before you run it yourself. The Windows limits are tested; the macOS and Linux limits are written but not yet tested on those systems.
