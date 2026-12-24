"""Before the exam: turn the trained Krama into one small 4-bit file for the krama tool.

Kaggle: in a NEW notebook with Accelerator = None (a CPU session: no GPU hours used, and
30 GB of memory, which the 7B merge needs) and Internet = On, add two inputs: the private
krama-train dataset (for this file) and the output of the notebook that trained Krama.
Then run ONE cell:
    import glob; exec(open(glob.glob("/kaggle/input/**/to_gguf.py", recursive=True)[0]).read())
Run it with Save Version > Save & Run All, then download the .gguf from the Output panel.

Colab (1.5B only: the free CPU session has 12 GB of memory, too little to merge the 7B):
put this file in My Drive/krama-train. In a CPU runtime, run:
    from google.colab import drive; drive.mount("/content/drive")
    exec(open("/content/drive/MyDrive/krama-train/to_gguf.py").read())
The GGUF file lands in My Drive/krama-work; download it from Drive.

Why 4-bit Q4_K_M: the base models in the tests were the default Q4_K_M files.
Krama must be shrunk the same way, or the comparison is unfair.

How: llama.cpp is the open-source project that created the GGUF file format
(Ollama and the krama tool run on it). Its converter turns the trained model into one
GGUF file, then its quantize tool shrinks that file to Q4_K_M.

The 7B was trained in 4 bits, so only its small LoRA add-on was saved. Here the add-on
is first merged into the full 16-bit 7B (about 15 GB), on the CPU.
"""

import glob
import os
import shutil
import subprocess
import sys
from pathlib import Path

SIZE = "7B"            # "1.5B" or "7B": must match the training script
ROUND = 5              # must match the training script: 2 = train.py, 3 to 5 = train_agent.py
BIG = SIZE == "7B"
BASE = f"Qwen/Qwen2.5-Coder-{SIZE}-Instruct"
if BIG:
    SUFFIX = f"-7b-r{ROUND}"
else:
    SUFFIX = "" if ROUND == 1 else f"-r{ROUND}"
NAME = f"krama-coder-{SIZE.lower()}-r{ROUND}" if BIG else f"krama-coder-1.5b{SUFFIX}"
# Colab has a /kaggle/input folder too, and Kaggle's image sets COLAB_RELEASE_TAG,
# so neither tells them apart. Kaggle alone sets KAGGLE_KERNEL_RUN_TYPE.
ON_KAGGLE = "KAGGLE_KERNEL_RUN_TYPE" in os.environ
WORK = Path("/kaggle/working") if ON_KAGGLE else Path("/content/drive/MyDrive/krama-work")
TOOLS = Path("/tmp/llama.cpp")              # not in the work folder, so it is not saved
MERGED = Path(f"/tmp/{NAME}")               # the 7B after merging, about 15 GB, not saved
FULL_FILE = Path(f"/tmp/{NAME}-f16.gguf")   # full size: about 3 GB (1.5B) or 15 GB (7B)
OUT_FILE = WORK / f"{NAME}-q4_k_m.gguf"


def run(command):
    print(f"$ {command}", flush=True)
    subprocess.run(command, shell=True, check=True)


def find_folder(name):
    """The trained folder: in the work folder, or (Kaggle) in an added notebook output."""
    for place in (WORK, Path("/kaggle/input")):
        found = glob.glob(f"{place}/**/{name}/config.json", recursive=True) or \
                glob.glob(f"{place}/**/{name}/adapter_config.json", recursive=True)
        if found:
            return Path(found[0]).parent
    raise SystemExit(f"{name} not found. Add the output of the notebook that trained Krama as an input.")


def merge(lora_dir):
    """Full 16-bit 7B + the trained add-on -> one ordinary model folder."""
    run(f"{sys.executable} -m pip install -q -U peft")
    # Kaggle ships an old torchao that the newest peft refuses to work with (see train.py).
    run(f"{sys.executable} -m pip uninstall -q -y torchao")
    import torch
    from peft import PeftModel
    from transformers import AutoModelForCausalLM, AutoTokenizer
    print(f"merging {lora_dir.name} into {BASE} (downloads about 15 GB, then about 10 minutes)", flush=True)
    model = AutoModelForCausalLM.from_pretrained(BASE, dtype=torch.float16, device_map={"": "cpu"},
                                                 low_cpu_mem_usage=True)
    model = PeftModel.from_pretrained(model, str(lora_dir)).merge_and_unload()
    model.save_pretrained(str(MERGED), safe_serialization=True)
    AutoTokenizer.from_pretrained(str(lora_dir)).save_pretrained(str(MERGED))   # Krama's chat template
    del model
    # The downloaded base is no longer needed; free its disk space for the next files.
    shutil.rmtree(Path.home() / ".cache" / "huggingface" / "hub", ignore_errors=True)
    return MERGED


def main():
    model_dir = merge(find_folder(f"krama-lora{SUFFIX}")) if BIG else find_folder(NAME)

    # 1. Get llama.cpp and the small Python library its converter needs.
    if not TOOLS.exists():
        run(f"git clone --depth 1 https://github.com/ggml-org/llama.cpp {TOOLS}")
    run(f"{sys.executable} -m pip install -q {TOOLS}/gguf-py")

    # 2. Trained model folder -> one full-size GGUF file.
    run(f"{sys.executable} {TOOLS}/convert_hf_to_gguf.py {model_dir} --outtype f16 --outfile {FULL_FILE}")
    if BIG:
        shutil.rmtree(MERGED, ignore_errors=True)   # disk space again

    # 3. Build the quantize tool (a few minutes), then shrink to 4-bit Q4_K_M.
    run(f"cmake -S {TOOLS} -B {TOOLS}/build -DLLAMA_CURL=OFF -DGGML_NATIVE=OFF")
    run(f"cmake --build {TOOLS}/build --target llama-quantize -j 4")
    WORK.mkdir(parents=True, exist_ok=True)
    run(f"{TOOLS}/build/bin/llama-quantize {FULL_FILE} {OUT_FILE} Q4_K_M")
    FULL_FILE.unlink(missing_ok=True)

    size_mb = OUT_FILE.stat().st_size / 1_000_000
    print(f"saved {OUT_FILE} ({size_mb:.0f} MB). Download it from the Output panel (Kaggle) or Drive (Colab).")


if __name__ == "__main__":
    main()
