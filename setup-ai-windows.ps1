$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
foreach ($tool in @('git', 'cmake', 'ffmpeg')) {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
        throw "$tool not found. Install Git, CMake, and FFmpeg; reopen PowerShell and retry. See README.md."
    }
}
if (-not (Get-Command python -ErrorAction SilentlyContinue)) { throw 'Python not found. Install Python and reopen PowerShell.' }
function Invoke-Checked {
    param([string]$Program, [string[]]$Arguments)
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Program failed with exit code $LASTEXITCODE" }
}
$dataDir = if ($env:RASPI_DATA) { [IO.Path]::GetFullPath($env:RASPI_DATA) } else { Join-Path $PSScriptRoot 'lectures' }
$modelsDir = Join-Path $dataDir 'models'
New-Item -ItemType Directory -Force -Path (Join-Path $PSScriptRoot 'tools'), $modelsDir | Out-Null
Invoke-Checked 'python' @('-m', 'pip', 'install', '--target', (Join-Path $PSScriptRoot '.deps'), 'opencv-python-headless')
foreach ($entry in @(
    @{ Name='whisper.cpp'; Url='https://github.com/ggml-org/whisper.cpp.git'; Target='whisper-cli' },
    @{ Name='llama.cpp'; Url='https://github.com/ggml-org/llama.cpp.git'; Target='llama-server' }
)) {
    $src = Join-Path (Join-Path $PSScriptRoot 'tools') $entry.Name
    if (-not (Test-Path -LiteralPath $src)) { Invoke-Checked 'git' @('clone', $entry.Url, $src) }
    $build = Join-Path $src 'build'
    Invoke-Checked 'cmake' @('-S', $src, '-B', $build, '-DCMAKE_BUILD_TYPE=Release')
    Invoke-Checked 'cmake' @('--build', $build, '--config', 'Release', '--parallel', '2', '--target', $entry.Target)
}
$model = Join-Path $modelsDir 'ggml-base.bin'
$expected = '60ed5bc3dd14eea856493d334349b405782ddcaf0028d4b5df4088345fba2efe'
if (Test-Path -LiteralPath $model) {
    if ((Get-FileHash -LiteralPath $model -Algorithm SHA256).Hash.ToLowerInvariant() -ne $expected) { throw "Existing Whisper model failed verification: $model" }
} else {
    $part = "$model.download"
    Invoke-WebRequest -Uri 'https://huggingface.co/ggerganov/whisper.cpp/resolve/5359861c739e955e79d9a303bcbc70fb988958b1/ggml-base.bin' -OutFile $part
    if ((Get-FileHash -LiteralPath $part -Algorithm SHA256).Hash.ToLowerInvariant() -ne $expected) { throw "Whisper model failed verification: $part" }
    Move-Item -LiteralPath $part -Destination $model
}
Write-Host 'Ready. Run: python lecture.py --video-only'
