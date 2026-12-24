# Installs krama on Windows, or updates it. In PowerShell or cmd:
#
#   powershell -ExecutionPolicy Bypass -c "irm https://raw.githubusercontent.com/Pranav-0710/Krama/main/install.ps1 | iex"
#
# It installs three things, all in your own user folder (no administrator needed):
#   1. uv, the program that installs Python tools (if you do not have it)
#   2. the krama command
#   3. krama's engine and a model that fits this computer's memory (1 or 4.7 GB)
#
# Settings: $env:KRAMA_SIZE = "1.5b" or "7b" chooses the model yourself.

function Install-Krama {
    $ErrorActionPreference = "Stop"
    $source = "https://github.com/Pranav-0710/Krama/archive/refs/heads/main.zip"
    if ($env:KRAMA_SOURCE) { $source = $env:KRAMA_SOURCE }
    $size = "auto"
    if ($env:KRAMA_SIZE) { $size = $env:KRAMA_SIZE }

    Write-Host "`n[1/3] uv" -ForegroundColor Yellow
    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
        Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression
        $env:PATH = "$HOME\.local\bin;$env:PATH"
    }
    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
        throw "uv did not install. Get it from https://docs.astral.sh/uv/ and run this again."
    }
    uv --version

    Write-Host "`n[2/3] the krama command" -ForegroundColor Yellow
    uv tool install --reinstall "krama-cli @ $source#subdirectory=cli"
    if ($LASTEXITCODE -ne 0) { throw "krama did not install. The lines above say why." }
    uv tool update-shell      # so that new terminals find krama
    $krama = Join-Path (uv tool dir --bin) "krama.exe"

    Write-Host "`n[3/3] the engine and the model (a big download, only once)" -ForegroundColor Yellow
    & $krama setup --size $size
    if ($LASTEXITCODE -ne 0) { throw "krama setup did not finish. Run this again: it goes on where it stopped." }

    Write-Host "`nkrama is ready. Close this window, open a new terminal and type:  krama" -ForegroundColor Green
}

Install-Krama
