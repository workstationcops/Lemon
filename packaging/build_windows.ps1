param(
    [switch]$SkipFrontend,
    [switch]$SkipInstaller
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot

function Assert-LastExitCode {
    param([string]$StepName)
    if ($LASTEXITCODE -ne 0) {
        throw "$StepName failed with exit code $LASTEXITCODE"
    }
}

# Step 1: build the frontend bundle and enforce the < 400 KB initial JS budget.
if (-not $SkipFrontend) {
    Push-Location (Join-Path $RepoRoot "frontend")
    try {
        npm run build
        Assert-LastExitCode "npm run build"
    }
    finally {
        Pop-Location
    }
    uv run python -m checks.check_frontend_build
    Assert-LastExitCode "checks.check_frontend_build"
}

# Step 2: build the Windows desktop app (dist\Lemon\Lemon.exe).
uv run --extra packaging pyinstaller --clean --noconfirm packaging/lemon.spec
Assert-LastExitCode "pyinstaller packaging/lemon.spec"

$ExePath = Join-Path $RepoRoot "dist\Lemon\Lemon.exe"
if (-not (Test-Path $ExePath)) {
    throw "Expected Windows executable not found at $ExePath"
}

# Step 3: post-build smoke tests.
$null = & $ExePath --help
Assert-LastExitCode "Lemon.exe --help"

$null = & $ExePath secrets status
Assert-LastExitCode "Lemon.exe secrets status"

# Step 4: SHA-256 checksum and portable ZIP archive.
$Hash = Get-FileHash -Algorithm SHA256 -Path $ExePath
$HashText = "{0}  Lemon.exe" -f $Hash.Hash
$HashPath = Join-Path $RepoRoot "dist\Lemon\Lemon-SHA256.txt"
$HashText | Set-Content -Path $HashPath -Encoding ASCII

$ZipPath = Join-Path $RepoRoot "dist\Lemon-Windows-x64.zip"
if (Test-Path $ZipPath) {
    Remove-Item -Force $ZipPath
}
Compress-Archive -Path (Join-Path $RepoRoot "dist\Lemon") -DestinationPath $ZipPath
Write-Host "Wrote $HashPath"
Write-Host "Wrote $ZipPath"

# Step 5: optional Inno Setup installer (dist\LemonSetup.exe).
$Iscc = Get-Command iscc.exe -ErrorAction SilentlyContinue
if (-not $SkipInstaller -and $null -ne $Iscc) {
    & $Iscc.FullName (Join-Path $RepoRoot "packaging\lemon_installer.iss")
    Assert-LastExitCode "Inno Setup packaging/lemon_installer.iss"
    Write-Host "Wrote dist\LemonSetup.exe"
}
else {
    Write-Host "Portable build ready: $ZipPath"
    Write-Host "Install Inno Setup to build dist\LemonSetup.exe, then run: iscc packaging\lemon_installer.iss"
}

Write-Host "Lemon Windows build complete."
