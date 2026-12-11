#!/usr/bin/env pwsh
# The future on Windows (Omar, 2026-12-08): the newest Windows runner,
# natively -- no WSL -- with every compiler [dev] compiler offers there and
# every [windows] backend: Visual Studio's cl and clang-cl, LLVM's newest
# clang (Chocolatey's), and MSYS2's newest UCRT64 gcc. The release is cl, as
# the windows-x64 job ships it. The canary's `future-windows` jobs;
# tools/ci/future.sh is the rest of the future.
#
#   rmp ci future_windows COMPILER   msvc, clang-cl, clang or mingw
#
# TOML is the configuration of rmp.toml to build, as `section.key=value`
# words (.github/scripts/future_config.py sets them and reads them back).
# It downloads what it tests at job time, as the rest of the future does.

param(
    [string]$Compiler = "",
    [Parameter(ValueFromRemainingArguments = $true)][string[]]$Rest
)

$ErrorActionPreference = "Stop"
$PSNativeCommandUseErrorActionPreference = $false
Set-Location (Resolve-Path (Join-Path $PSScriptRoot "../.."))
. (Join-Path $PSScriptRoot "lib.ps1")

if ($Compiler -notin @("msvc", "clang-cl", "clang", "mingw")) {
    Write-Host "usage: rmp ci future_windows msvc | clang-cl | clang | mingw"
    exit 2
}

# Visual Studio's environment, as vcvarsall.bat leaves it, for the stages
# that build with it. MSYS2's gcc builds without it.
function visual_studio_env {
    $vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
    $vcvars = & $vswhere -latest -products * -find "VC\Auxiliary\Build\vcvarsall.bat" | Select-Object -First 1
    if (-not $vcvars) { ci_fail "vcvarsall.bat not found" }
    & cmd /c "`"$vcvars`" x64 >nul && set" | ForEach-Object {
        if ($_ -match '^([^=]+)=(.*)$') { Set-Item -Path "env:$($matches[1])" -Value $matches[2] }
    }
    ci_check "vcvarsall.bat x64"
}

ci_job {
    ci_stage "The newest CMake, Ninja and LLVM"
    & python -m pip install --quiet --disable-pip-version-check --upgrade cmake ninja
    ci_check "pip install cmake ninja"
    $scripts = (& python -c "import sysconfig; print(sysconfig.get_path('scripts'))").Trim()
    $env:PATH = "$scripts;$env:PATH"
    & choco upgrade llvm -y --no-progress
    ci_check "choco upgrade llvm"
    $vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
    Write-Host "Visual Studio: $(& $vswhere -latest -products * -property catalog_productDisplayVersion)"

    if ($Compiler -eq "mingw") {
        ci_stage "MSYS2's newest UCRT64 gcc"
        # Twice: the first update can replace pacman itself and stop there.
        & C:\msys64\usr\bin\bash.exe -lc "pacman -Syuu --noconfirm"
        ci_check "pacman -Syuu"
        & C:\msys64\usr\bin\bash.exe -lc "pacman -Syuu --noconfirm && pacman -S --noconfirm --needed mingw-w64-ucrt-x86_64-gcc"
        ci_check "pacman -S mingw-w64-ucrt-x86_64-gcc"
        & C:\msys64\ucrt64\bin\gcc.exe --version
        ci_check "gcc --version"
    }

    ci_stage "The configuration"
    $keys = @("$env:TOML" -split ' ' | Where-Object { $_ })
    if ($keys.Count -eq 0) { ci_fail "TOML is empty: the job names the configuration it builds" }
    & python .github/scripts/future_config.py @keys
    ci_check "future_config.py"

    ci_stage "The tools, every deprecation an error"
    & python -W error::DeprecationWarning tools/configure.py
    ci_check "configure.py"
    & python -W error::DeprecationWarning tools/rmp.py help | Out-Null
    ci_check "rmp.py help"

    ci_stage "Debug, with [dev] compiler"
    ci_with_env {
        if ($Compiler -eq "mingw") { $env:PATH = "C:\msys64\ucrt64\bin;$env:PATH" } else { visual_studio_env }
        & python tools/rmp.py build
        ci_check "rmp build"
    }

    ci_stage "Release, with cl"
    ci_with_env {
        visual_studio_env
        $env:CC = "cl"; $env:CXX = "cl"
        & python tools/rmp.py build release
        ci_check "rmp build release"
    }

    ci_stage "A game made by rmp new, built"
    ci_with_env {
        visual_studio_env
        $game = Join-Path (ci_temp) "future_game"
        Remove-Item $game -Recurse -Force -ErrorAction SilentlyContinue
        # rmp.ps1 is a script, not a native command: its status is read by hand.
        & ./rmp.ps1 new $game
        ci_check "rmp new"
        Push-Location $game
        try {
            & ./rmp.ps1 build
            ci_check "the game's rmp build"
        } finally {
            Pop-Location
        }
    }
}
