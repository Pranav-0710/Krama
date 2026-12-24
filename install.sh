#!/bin/sh
# Installs krama on macOS or Linux, or updates it:
#
#   curl -LsSf https://raw.githubusercontent.com/Pranav-0710/Krama/main/install.sh | sh
#
# It installs uv (if you do not have it), the krama command, and krama's engine with a
# model that fits this computer's memory (1 or 4.7 GB). All of it goes in your home folder.
#
# Settings: KRAMA_SIZE=1.5b or KRAMA_SIZE=7b chooses the model yourself.

set -eu

install_krama() {
    source="${KRAMA_SOURCE:-https://github.com/Pranav-0710/Krama/archive/refs/heads/main.zip}"

    printf '\n[1/3] uv\n'
    if ! command -v uv >/dev/null 2>&1; then
        curl -LsSf https://astral.sh/uv/install.sh | sh
        PATH="$HOME/.local/bin:$PATH"
        export PATH
    fi
    uv --version

    printf '\n[2/3] the krama command\n'
    uv tool install --reinstall "krama-cli @ $source#subdirectory=cli"
    uv tool update-shell || true      # so that new terminals find krama

    printf '\n[3/3] the engine and the model (a big download, only once)\n'
    "$(uv tool dir --bin)/krama" setup --size "${KRAMA_SIZE:-auto}"

    printf '\nkrama is ready. Open a new terminal and type:  krama\n'
}

install_krama
