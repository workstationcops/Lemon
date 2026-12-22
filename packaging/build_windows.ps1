<#
Builds Lemon for Windows: dist\Lemon\ (Lemon.exe and lemon-cli.exe), a portable ZIP
and, when Inno Setup 6 is installed, dist\LemonSetup.exe.

Signing (optional). Set ONE of these before running:
  $env:LEMON_SIGN_CERT_THUMBPRINT = "<thumbprint of a certificate in your Windows store>"
  $env:LEMON_SIGN_PFX_PATH        = "C:\path\to\certificate.pfx"
  $env:LEMON_SIGN_PFX_PASSWORD    = "<password of that file>"
Optional: $env:LEMON_SIGN_TIMESTAMP_URL (default http://timestamp.digicert.com).
Without a certificate the build still works and says NOT SIGNED at the end.
#>
param(
    [switch]$SkipFrontend,
    [switch]$SkipInstaller,
    [switch]$SkipSmokeTest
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

function Find-Tool {
    param([string]$Name, [string[]]$Patterns)
    $Command = Get-Command $Name -ErrorAction SilentlyContinue
    if ($null -ne $Command) {
        return $Command.Source
    }
    foreach ($Pattern in $Patterns) {
        $Found = Get-ChildItem -Path $Pattern -ErrorAction SilentlyContinue |
            Sort-Object FullName -Descending |
            Select-Object -First 1
        if ($null -ne $Found) {
            return $Found.FullName
        }
    }
    return $null
}

$SignThumbprint = $env:LEMON_SIGN_CERT_THUMBPRINT
$SignPfxPath = $env:LEMON_SIGN_PFX_PATH
$SignRequested = [bool]$SignThumbprint -or [bool]$SignPfxPath
$SignTool = $null
if ($SignRequested) {
    $SignTool = Find-Tool "signtool.exe" @("${env:ProgramFiles(x86)}\Windows Kits\10\bin\*\x64\signtool.exe")
    if ($null -eq $SignTool) {
        throw "A signing certificate is configured but signtool.exe was not found. Install the Windows SDK."
    }
    if (-not $SignThumbprint -and -not (Test-Path $SignPfxPath)) {
        throw "LEMON_SIGN_PFX_PATH does not point to a file."
    }
}

# Signs one file with SHA-256 and an RFC 3161 timestamp, then checks the signature.
# The password is only ever passed to signtool; it is never printed.
function Invoke-Sign {
    param([string]$Path)
    if (-not $SignRequested) {
        return
    }
    $TimestampUrl = $env:LEMON_SIGN_TIMESTAMP_URL
    if (-not $TimestampUrl) {
        $TimestampUrl = "http://timestamp.digicert.com"
    }
    $SignArgs = @("sign", "/fd", "SHA256", "/tr", $TimestampUrl, "/td", "SHA256")
    if ($SignThumbprint) {
        $SignArgs += @("/sha1", ($SignThumbprint -replace "\s", ""))
    }
    else {
        $SignArgs += @("/f", $SignPfxPath)
        if ($env:LEMON_SIGN_PFX_PASSWORD) {
            $SignArgs += @("/p", $env:LEMON_SIGN_PFX_PASSWORD)
        }
    }
    & $SignTool @SignArgs $Path
    Assert-LastExitCode "Signing $Path"
    & $SignTool verify /pa /q $Path
    Assert-LastExitCode "Checking the signature of $Path"
}

# The one version number (src\version.py), handed to the installer.
$Version = (uv run python -c "from src.version import __version__; print(__version__)")
Assert-LastExitCode "Reading the version"
$Version = "$Version".Trim()
Write-Host "Building Lemon $Version"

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

# Step 2: build the Windows app (dist\Lemon\Lemon.exe and lemon-cli.exe).
uv run --extra packaging pyinstaller --clean --noconfirm packaging/lemon.spec
Assert-LastExitCode "pyinstaller packaging/lemon.spec"

$AppDir = Join-Path $RepoRoot "dist\Lemon"
$ExePath = Join-Path $AppDir "Lemon.exe"
$CliPath = Join-Path $AppDir "lemon-cli.exe"
foreach ($Program in @($ExePath, $CliPath)) {
    if (-not (Test-Path $Program)) {
        throw "Expected Windows program not found at $Program"
    }
}

# Step 3: sign before anything is hashed or packed.
Invoke-Sign $ExePath
Invoke-Sign $CliPath

# Step 4: start the packed app for real, use it, stop it.
if (-not $SkipSmokeTest) {
    uv run python packaging/smoke_test.py $AppDir
    Assert-LastExitCode "packaging/smoke_test.py"
}

# Step 5: SHA-256 checksums and portable ZIP archive.
$HashText = foreach ($Program in @($ExePath, $CliPath)) {
    "{0}  {1}" -f (Get-FileHash -Algorithm SHA256 -Path $Program).Hash, (Split-Path -Leaf $Program)
}
$HashPath = Join-Path $AppDir "Lemon-SHA256.txt"
$HashText | Set-Content -Path $HashPath -Encoding ASCII

$ZipPath = Join-Path $RepoRoot "dist\Lemon-Windows-x64.zip"
if (Test-Path $ZipPath) {
    Remove-Item -Force $ZipPath
}
Compress-Archive -Path $AppDir -DestinationPath $ZipPath
Write-Host "Wrote $HashPath"
Write-Host "Wrote $ZipPath"

# Step 6: installer (dist\LemonSetup.exe) when Inno Setup 6 (iscc) is available.
$Iscc = Find-Tool "iscc.exe" @(
    "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
    "${env:ProgramFiles}\Inno Setup 6\ISCC.exe",
    "${env:LOCALAPPDATA}\Programs\Inno Setup 6\ISCC.exe"
)
if (-not $SkipInstaller -and $null -ne $Iscc) {
    & $Iscc "/DMyAppVersion=$Version" (Join-Path $RepoRoot "packaging\lemon_installer.iss")
    Assert-LastExitCode "Inno Setup packaging/lemon_installer.iss"
    $SetupPath = Join-Path $RepoRoot "dist\LemonSetup.exe"
    Invoke-Sign $SetupPath
    Write-Host "Wrote $SetupPath"
}
else {
    Write-Host "Portable build ready: $ZipPath"
    Write-Host "Install Inno Setup 6 to also build dist\LemonSetup.exe, then run this script again."
}

if ($SignRequested) {
    Write-Host "Signed and verified."
}
else {
    Write-Warning "NOT SIGNED: Windows will warn everyone who downloads this build."
    Write-Warning "See the signing notes at the top of packaging\build_windows.ps1 and in README.md."
}
Write-Host "Lemon Windows build complete."
