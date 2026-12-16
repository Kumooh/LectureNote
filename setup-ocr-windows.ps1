$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$directory = Join-Path $PSScriptRoot 'tools\ocr-data'
New-Item -ItemType Directory -Force -Path $directory | Out-Null
$files = @{
    'kor' = '6b85e11d9bbf07863b97b3523b1b112844c43e713df8b66418a081fd1060b3b2'
    'eng' = '7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2'
}
foreach ($language in @('kor','eng')) {
    $target = Join-Path $directory "$language.traineddata"
    if (Test-Path -LiteralPath $target) {
        if ((Get-FileHash -LiteralPath $target -Algorithm SHA256).Hash.ToLowerInvariant() -ne $files[$language]) {
            throw "Existing language file has a different checksum; preserved: $target"
        }
        continue
    }
    $temporary = "$target.part"
    try {
        Invoke-WebRequest -Uri "https://github.com/tesseract-ocr/tessdata_fast/raw/main/$language.traineddata" -OutFile $temporary
        if ((Get-FileHash -LiteralPath $temporary -Algorithm SHA256).Hash.ToLowerInvariant() -ne $files[$language]) {
            throw "Language file failed checksum: $language"
        }
        Move-Item -LiteralPath $temporary -Destination $target
    } finally {
        if (Test-Path -LiteralPath $temporary) { Remove-Item -LiteralPath $temporary }
    }
}
Write-Host 'OCR language data ready. Install Tesseract OCR separately if it is not already installed.'
