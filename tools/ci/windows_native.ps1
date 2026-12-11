#!/usr/bin/env pwsh
# The Windows targets, built on Windows: what GitHub's Windows jobs run, and
# what anybody runs the same way on a Windows machine with Visual Studio.
#
#   rmp ci windows_native x64     build windows-x64's release with the
#                                 compiler CMake finds, check what it is and
#                                 what it imports, start it on Mesa's software
#                                 OpenGL from another folder, and pack the
#                                 archive it ships (windows-x64-build.zip),
#                                 held to its size budget and to rmp.toml.
#                                 MESA_VERSION and MESA_SHA256 name the Mesa,
#                                 and unset, the pins of FROZEN_VERSIONS.md.
#   rmp ci windows_native clang   Visual Studio's clang for MSVC's ABI: the
#                                 debug build with [dev] compiler = "clang",
#                                 and a release it reads back (the framework's)
#   rmp ci windows_native rmp     the launchers: rmp.ps1 and rmp.cmd, a game
#                                 made here, and install.ps1 under iex
#   rmp ci windows_native arm64   windows-arm64, cross-compiled with MSVC and
#                                 checked statically: an ARM64 PE cannot run
#                                 on the x64 host
#
# windows-x64 built from Linux with MinGW-w64 is tools/ci/windows.sh's.
#
# The x64 job renders for real. Hosted Windows runners have no GPU, so GLFW
# could not create a GL context and the render loop faulted immediately after
# boot; the old test tolerated that crash, which meant every render regression
# passed CI in silence. Mesa's software rasteriser is staged next to the
# executable so the SHIPPED binary gets a genuine WGL context on REAL Windows
# -- no emulation and no translation layer in the way -- and taken away again
# before anything is packed.

param(
    [string]$Job = "",
    [Parameter(ValueFromRemainingArguments = $true)][string[]]$Rest
)

$ErrorActionPreference = "Stop"
$PSNativeCommandUseErrorActionPreference = $false
Set-Location (Resolve-Path (Join-Path $PSScriptRoot "../.."))
. (Join-Path $PSScriptRoot "lib.ps1")

function usage {
    Write-Host "usage: rmp ci windows_native x64 | clang | rmp | arm64"
    exit 2
}

function project_name {
    $name = (& python tools/configure.py --print-name)
    ci_check "python tools/configure.py --print-name"
    return "$name".Trim()
}

# A pin of thirdparty/FROZEN_VERSIONS.md, by its name.
function pin([string]$Name) {
    $found = Select-String -Path thirdparty/FROZEN_VERSIONS.md -Pattern "^$([regex]::Escape($Name)) +(\S+)"
    if (-not $found) { ci_fail "thirdparty/FROZEN_VERSIONS.md pins no $Name" }
    return $found.Matches[0].Groups[1].Value
}

function is_framework {
    return ("$(& python tools/rmp.py --mode)".Trim() -eq "framework")
}

# The icon. Windows keeps it INSIDE the .exe: tools/configure.py makes an .ico
# out of [icon] source and the resource compiler embeds it -- with Pillow, and
# without Pillow it skips that in silence, because an icon must never fail a
# developer's build. The image carries Pillow and this runner is not the
# image, so it is installed here, at the version and with the hashes
# FROZEN_VERSIONS.md pins (pip refuses any other wheel), and configure.py runs
# with it before CMake does. CMake's own run of it may find a Python without
# Pillow; that one leaves the .ico alone. On a developer's machine this
# installs that Pillow into the python on PATH.
function pillow_and_icon {
    ci_stage "Pillow (pinned), and the icon it makes"
    $frozen = "thirdparty/FROZEN_VERSIONS.md"
    $ver = (Select-String -Path $frozen -Pattern '^pillow +(\S+)').Matches[0].Groups[1].Value
    $hashes = @(Select-String -Path $frozen -Pattern '^pillow_sha256_\S+ +([0-9a-f]{64})' |
                ForEach-Object { $_.Matches[0].Groups[1].Value })
    if (-not $ver -or $hashes.Count -eq 0) { ci_fail "no pillow pin in $frozen" }
    $req = Join-Path (ci_temp) "pillow-requirements.txt"
    Set-Content -Path $req -Value ("pillow==$ver " + (($hashes | ForEach-Object { "--hash=sha256:$_" }) -join " "))
    & python -m pip install --disable-pip-version-check --no-deps --only-binary=:all: --require-hashes -r $req
    ci_check "pip install pillow"
    & python tools/configure.py
    ci_check "python tools/configure.py"
    $src = (& python tools/configure.py --print-config | ConvertFrom-Json).config.icon.source
    if ((Test-Path $src) -and -not (Test-Path cmake/generated/app_icon.rc)) {
        ci_fail "[icon] source $src exists and configure.py made no app_icon.rc"
    }
    Write-Host "icon: $src -> $(@(Get-ChildItem cmake/generated/app_icon.*).Name -join ', ')"
}

# The log is read for a dependency's warning that got through
# (tools/build_noise.py): vendored code builds with /w and -w, and its
# link-time warnings are kept out of the log at the link.
function configure_and_build {
    ci_stage "Configure"
    & cmake --preset release
    ci_check "cmake --preset release"

    # The compiler that builds the shipped .exe is whichever one CMake finds
    # first on the runner's PATH -- today the runner's MinGW GCC, which moves
    # with the runner image and is pinned by nobody. Read back from the cache,
    # because that is what the build used.
    ci_stage "Record the compiler"
    $cxx = (Select-String -Path build/release/CMakeCache.txt -Pattern '^CMAKE_CXX_COMPILER:[A-Z]+=(.+)$').Matches[0].Groups[1].Value
    Write-Host "compiler: $cxx"
    & $cxx --version | Select-Object -First 1

    ci_stage "Build"
    & cmake --build --preset release 2>&1 | Tee-Object -FilePath build-release.log
    ci_check "cmake --build --preset release"
    & python tools/build_noise.py check build-release.log
    ci_check "tools/build_noise.py check"
}

# MSVC's environment, from vcvarsall.bat for ARCH, into this process.
function import_vcvars([string]$Arch) {
    $vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
    $vcvars = & $vswhere -latest -products * -find "VC\Auxiliary\Build\vcvarsall.bat" | Select-Object -First 1
    if (-not $vcvars) { ci_fail "vcvarsall.bat not found" }
    & cmd /c "`"$vcvars`" $Arch >nul && set" | ForEach-Object {
        if ($_ -match '^([^=]+)=(.*)$') { Set-Item -Path "env:$($matches[1])" -Value $matches[2] }
    }
}

# The examples job builds every example with the image's clang. This one
# covers the compiler most likely to disagree, and it exists for one claim in
# particular: that a user can drop to Clay's own macros from their game code.
# Those macros are designated initialisers inside a for-loop block, which is
# the shape MSVC has historically been fussiest about, so the claim gets
# checked here instead of assumed. /Zs is syntax-only: no objects, no linking,
# seconds. MSVC's environment is this stage's alone (ci_with_env).
function examples_compile_with_msvc {
    ci_stage "Examples still compile (MSVC)"
    if (-not (is_framework)) { Write-Host "  skip: a game has no examples/"; return }
    ci_with_env {
        $vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
        # MSVC floats with the runner image too; this is the one stage of this
        # job that uses it, so this is where it is recorded.
        $vs = & $vswhere -latest -products * -property catalog_productDisplayVersion
        $tools = Get-Content "$(& $vswhere -latest -products * -property installationPath)\VC\Auxiliary\Build\Microsoft.VCToolsVersion.default.txt"
        Write-Host "MSVC: Visual Studio $vs, toolset $tools"
        import_vcvars "x64"
        # The same list the `rmp` library carries in CMakeLists.txt, plus the
        # bare thirdparty root that rmp/math.h needs for <raylib-cpp/*.hpp>.
        # tests/configure_test.py checks this list against the others.
        $dirs = @("include", "thirdparty\raylib\src", "thirdparty\rres",
                  "thirdparty\raymob", "thirdparty\clay", "thirdparty\cute_aseprite",
                  "thirdparty\cute_tiled", "thirdparty\cJSON", "thirdparty", "tests")
        # Every example is a directory now, and its own include/ is private
        # to it. Listing all of them is harmless: no two share a header name.
        foreach ($d in Get-ChildItem examples -Recurse -Directory -Filter include) { $dirs += $d.FullName }
        $inc = $dirs | ForEach-Object { "/I"; $_ }
        $files = @(Get-ChildItem examples -Recurse -Filter *.cpp)
        $expected = @(Get-ChildItem examples -Recurse -Filter main.cpp).Count
        # A glob that stops matching looks exactly like a folder where
        # everything passes, so the count is asserted, not assumed.
        if ($files.Count -lt $expected -or $expected -lt 8) {
            ci_fail "found $($files.Count) example sources for $expected examples"
        }
        $failed = 0
        foreach ($f in $files) {
            & cl /nologo /Zs /std:c++20 /EHsc /utf-8 @inc '/DRMP_RESOURCES_PATH="./resources/"' /DRMP_PRODUCTION_BUILD=0 $f.FullName
            if ($LASTEXITCODE -ne 0) { Write-Host "  FAIL  $($f.FullName)"; $failed = 1 }
            else { Write-Host "  ok    $($f.FullName)" }
        }
        if ($failed -ne 0) { ci_fail "an example no longer compiles with MSVC" }
        Write-Host "PASS: $($files.Count) example sources compile with MSVC"
    }
}

# A player's machine has Windows and nothing else. The import table says what
# the .exe will ask the loader for, whatever this runner has installed: the
# MinGW build imported libstdc++-6.dll and libgcc_s_seh-1.dll, and the boot
# passed anyway because MinGW's bin/ was on PATH. Before the boot, so a red
# here is not hidden behind whatever the boot does. With an app_icon.rc, CMake
# compiled it in, so the .exe must carry the icon too.
function check_imports([string]$Exe) {
    ci_stage "Test (static) -- the .exe imports nothing Windows does not ship"
    $check = @("tools/binary_check.py", "windows", $Exe)
    if (Test-Path cmake/generated/app_icon.rc) { $check += "--require-icon" }
    & python @check
    ci_check "tools/binary_check.py windows"
}

function stage_mesa {
    ci_stage "Set up Mesa software OpenGL (pinned)"
    # The workflow hands the pins (the canary hands "latest"); run anywhere
    # else, the job reads them where they live.
    $ver = $env:MESA_VERSION
    $sha = $env:MESA_SHA256
    if (-not $ver) {
        $ver = pin "mesa"
        $sha = pin "mesa_sha256"
    }
    if ($ver -eq "latest") {
        # Canary mode: whatever mesa-dist-win released most recently.
        $ver = (Invoke-RestMethod "https://api.github.com/repos/pal1000/mesa-dist-win/releases/latest").tag_name
        Write-Host "resolved mesa latest -> $ver"
    }
    # Contract line for the canary's triage; the key matches the pin name in
    # FROZEN_VERSIONS.md so the frozen-vs-observed diff lines up.
    Write-Host "CANARY_OBSERVED mesa=$ver"
    Write-Host "runner image: $env:ImageOS $env:ImageVersion"
    $url = "https://github.com/pal1000/mesa-dist-win/releases/download/${ver}/mesa3d-${ver}-release-msvc.7z"
    Invoke-WebRequest -Uri $url -OutFile mesa.7z
    $got = (Get-FileHash mesa.7z -Algorithm SHA256).Hash.ToLower()
    if ($sha) {
        if ($got -ne $sha) { ci_fail "mesa sha256 mismatch`n  got      $got`n  expected $sha" }
    } else {
        # Not an oversight: a floating version cannot have a pinned hash, and
        # failing here would stop the canary before it tested anything.
        ci_warning "mesa" "mesa sha256 not pinned; observed $got"
    }
    & 7z x mesa.7z -omesa -y | Out-Null
    ci_check "7z x mesa.7z"
    # Windows resolves DLLs from the application directory first, so dropping
    # these next to the .exe overrides the system opengl32. They are taken
    # away again before packaging: they must never ship.
    Copy-Item mesa/x64/opengl32.dll,mesa/x64/libgallium_wgl.dll,mesa/x64/dxil.dll build/release/
    Write-Host "Mesa $ver staged next to the executable"
}

# The game must ship against the player's real driver. A stray Mesa
# opengl32.dll in the zip would silently force software rendering on every
# machine that installs it -- a miserable bug to diagnose from a support ticket.
function remove_mesa {
    ci_stage "Remove Mesa from the build directory"
    Remove-Item build/release/opengl32.dll,build/release/libgallium_wgl.dll,build/release/dxil.dll -ErrorAction SilentlyContinue
    Remove-Item mesa.7z -ErrorAction SilentlyContinue
    Remove-Item mesa -Recurse -Force -ErrorAction SilentlyContinue
}

function boot([string]$Name) {
    ci_stage "Test (runtime) -- boot, render frames, verify pixels"
    $exe = (Resolve-Path "build/release/$Name.exe").Path
    $temp = ci_temp
    # The environment this stage changes -- APPDATA, PATH -- is put back after
    # it: the package and the checks after it need the PATH the job began with.
    ci_with_env {
        # The boot saves a file and reads it back (after_ready() in
        # src/rmp/app/app.cpp), into %APPDATA% -- set here to a folder named
        # "Jos\u00e9 M\u00fcller". A profile path like that, read through the
        # narrow API, is not UTF-8, and once made every save throw and the game
        # terminate; the runner's own user is ASCII and hid it. Built from code
        # points so this file stays ASCII.
        $env:APPDATA = Join-Path $temp ("Jos" + [char]0x00E9 + " M" + [char]0x00FC + "ller")
        New-Item -ItemType Directory -Force -Path $env:APPDATA | Out-Null

        # The boot runs with the compiler OFF PATH, as on a player's machine.
        # Windows looks for an imported DLL on PATH, so with MinGW's bin/ there
        # an .exe that needs libstdc++-6.dll starts here and nowhere else. Out
        # goes the directory of the compiler that built it, and every directory
        # holding a MinGW runtime DLL (Git and Strawberry Perl ship some too);
        # the game inherits this PATH.
        $cxx = (Select-String -Path build/release/CMakeCache.txt -Pattern '^CMAKE_CXX_COMPILER:[A-Z]+=(.+)$').Matches[0].Groups[1].Value
        $compilerDir = (Resolve-Path (Split-Path $cxx)).Path.TrimEnd('\')
        $runtime = @("libstdc++-6.dll", "libgcc_s_seh-1.dll", "libwinpthread-1.dll")
        $kept = @(); $dropped = @()
        foreach ($dir in ($env:PATH -split ';')) {
            if (-not $dir) { continue }
            $full = $dir.TrimEnd('\').Replace('/', '\')
            # .NET, not Join-Path/Test-Path: a PATH entry naming a drive this
            # machine lacks would be an error there, and this is a filter.
            $hasRuntime = @($runtime | Where-Object {
                [System.IO.File]::Exists([System.IO.Path]::Combine($dir, $_)) }).Count -gt 0
            if ($hasRuntime -or $full -ieq $compilerDir) { $dropped += $dir } else { $kept += $dir }
        }
        $env:PATH = $kept -join ';'
        Write-Host "off PATH for the boot: $($dropped -join '; ')"

        # Laid out the way the zip ships it -- the pack next to the .exe -- and
        # started from a folder with no resources/ in it, the way a player
        # starts it from Explorer or a shortcut. Started from the repository
        # root, where resources/ happens to be, a release that read
        # "./resources/" from the working directory passed this test and
        # loaded nothing for a player. What the zip ships, by the rule of
        # tools/ship_resources.sh: the pack, or the loose files for a game in
        # plain C.
        New-Item -ItemType Directory -Force -Path build/release/resources | Out-Null
        if (Test-Path src/rmp) { Copy-Item resources/resources.rres build/release/resources/ }
        else { Copy-Item resources/* build/release/resources/ -Recurse -Exclude *.rres }
        $elsewhere = Join-Path $temp "elsewhere"
        New-Item -ItemType Directory -Force -Path $elsewhere | Out-Null
        $out = Join-Path $elsewhere "out.txt"
        $err = Join-Path $elsewhere "err.txt"

        function Invoke-Game([string]$driver) {
            Remove-Item $out,$err -ErrorAction SilentlyContinue
            $env:RAY_TEST_MAX_FRAMES = "30"
            $env:GALLIUM_DRIVER = $driver
            $proc = Start-Process -FilePath $exe -WorkingDirectory $elsewhere `
                                  -RedirectStandardOutput $out `
                                  -RedirectStandardError $err -PassThru
            if (-not $proc.WaitForExit(180000)) {
                $proc.Kill()
                return @{ ok = $false; code = -1; text = "TIMEOUT" }
            }
            $text = ((Get-Content $out -ErrorAction SilentlyContinue) +
                     (Get-Content $err -ErrorAction SilentlyContinue)) -join "`n"
            return @{ ok = ($proc.ExitCode -eq 0); code = $proc.ExitCode; text = $text }
        }

        # Fallback ladder. llvmpipe is the fast, well-supported path; softpipe
        # is the reference rasteriser; d3d12 goes through WARP. If all three
        # fail we genuinely cannot render here and the job says so.
        $result = $null
        $used = ""
        foreach ($drv in @("llvmpipe", "softpipe", "d3d12")) {
            Write-Host "=== attempt: GALLIUM_DRIVER=$drv ==="
            $r = Invoke-Game $drv
            Write-Host $r.text
            if ($r.ok -and $r.text -match "RAY_TEST_RENDER_OK") { $result = $r; $used = $drv; break }
            Write-Host "--- $drv did not produce a rendered frame (exit=$($r.code)) ---"
        }
        if ($null -eq $result) { ci_fail "no Mesa driver produced a rendered frame" }

        $all = $result.text
        if ($all -notmatch "RAY_TEST_BOOT_OK assets_failed=0 ") { ci_fail "boot marker missing, or an asset failed to load (started from another folder: is resources/ read next to the .exe?)" }
        if ($all -notmatch "RAY_TEST_SAVE_OK dir=.*Jos") { ci_fail "the save round trip did not use the non-ASCII APPDATA" }
        if ($all -notmatch "RAY_TEST_RENDER_OK") { ci_fail "render marker missing (blank frame?)" }
        if ($all -notmatch "RAY_TEST_DONE_FRAMES") { ci_fail "frame marker missing" }
        # No mistake of the game's that the framework reported
        # (RMP_REPORT_ONCE), as `rmp test`'s smoke step requires; a game in
        # plain C counts none.
        if ((Test-Path src/rmp) -and ($all -notmatch '(?m)RAY_TEST_REPORTS=0\r?$')) {
            $all -split "`n" | Where-Object { $_ -match 'WARNING|RAY_TEST_REPORTS' } | ForEach-Object { Write-Host $_ }
            ci_fail "the framework reported a mistake in the game (the WARNING lines above), or printed no RAY_TEST_REPORTS line"
        }
        Write-Host "PASS: Windows boot + render verified on GALLIUM_DRIVER=$used"
    }
}

# UPX, if [upx] asked for TARGET. OFF by default, and the .toml says why: an
# unsigned .exe that has been UPX-packed is a shape Windows Defender
# associates with malware. Downloaded at the version and sha256 the pins say.
function upx_if_asked([string]$Target, [string]$Exe) {
    $wanted = (& python tools/configure.py --print-upx)
    ci_check "python tools/configure.py --print-upx"
    if ("$wanted" -notmatch "`"$Target`"") {
        Write-Host "  upx: $Target is not in [upx] enabled -- leaving the binary alone"
        return
    }
    $ver = pin "upx"
    $sha = pin "upx_sha256_win64"
    $url = "https://github.com/upx/upx/releases/download/v$ver/upx-$ver-win64.zip"
    Invoke-WebRequest -Uri $url -OutFile upx.zip
    $got = (Get-FileHash upx.zip -Algorithm SHA256).Hash.ToLower()
    if ($got -ne $sha) { ci_fail "upx checksum mismatch: expected $sha, got $got" }
    Expand-Archive upx.zip -DestinationPath upxdir -Force
    $upx = Get-ChildItem -Recurse upxdir -Filter upx.exe | Select-Object -First 1
    $before = (Get-Item $Exe).Length
    & $upx.FullName --best --lzma -q $Exe
    ci_check "upx --best"
    & $upx.FullName -t $Exe
    ci_check "upx -t"
    $after = (Get-Item $Exe).Length
    Write-Host "  upx: $Target  $before -> $after bytes"
}

# The .exe as linked and the copy that ships -- packed, if [upx] packs it --
# each held to its line in tools/size_budget.txt (past 1.5% a warning, past
# 10% a failure), and what rmp.toml says read back out of both
# (tools/toml_check.py): the backend, the title, the modules left out and UPX.
function size_and_toml([string]$Target, [string]$Name) {
    ci_stage "Within its size budget"
    & python tools/size_check.py $Target "build/release/$Name.exe" "package/$Name.exe"
    ci_check "tools/size_check.py $Target"
    ci_stage "The binary is what rmp.toml says"
    & python tools/toml_check.py $Target "build/release/$Name.exe" "package/$Name.exe"
    ci_check "tools/toml_check.py $Target"
}

function x64 {
    $name = project_name
    pillow_and_icon
    configure_and_build
    examples_compile_with_msvc

    ci_stage "Pack resources (AES rres)"
    & cmake --build --preset release --target pack_resources
    ci_check "cmake --build --target pack_resources"

    ci_stage "Test (static) -- .exe exists and is a PE executable"
    $exe = "build/release/$name.exe"
    if (-not (Test-Path $exe)) { ci_fail "$exe not found" }
    if ((Get-Item $exe).Length -eq 0) { ci_fail "$exe is empty" }
    $head = [System.IO.File]::ReadAllBytes((Resolve-Path $exe).Path)[0..1]
    if (-not ($head[0] -eq 0x4D -and $head[1] -eq 0x5A)) { ci_fail "not a PE (no MZ header)" }
    Write-Host "PASS: static binary checks ($((Get-Item $exe).Length) bytes)"

    check_imports $exe
    try {
        stage_mesa
        boot $name
    } finally {
        remove_mesa
    }

    ci_stage "Package"
    Remove-Item package -Recurse -Force -ErrorAction SilentlyContinue
    Remove-Item windows-x64-build.zip -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Force -Path package/resources | Out-Null
    Copy-Item "build/release/$name.exe" package/
    # tools/ship_resources.sh, in PowerShell: the pack, or for a game in plain
    # C -- whose raw raylib cannot read one -- the loose files and a note
    # saying why.
    if (Test-Path src/rmp) {
        Copy-Item resources/resources.rres package/resources/
    } else {
        Copy-Item resources/* package/resources/ -Recurse -Exclude *.rres
        @(
            "resources.rres is not in this archive, on purpose.",
            "This game is written in plain C, without the framework's src/rmp/, and raw",
            "raylib cannot read the pack: it reads these files, next to the executable.",
            "See the plain C example in the rmp framework."
        ) | Set-Content package/resources/PACK_SKIPPED.txt
    }
    # LICENSES.txt: generated by tools/configure.py from the licence files in
    # thirdparty/. Absent when [deploy] licenses = false.
    if (Test-Path cmake/generated/LICENSES.txt) { Copy-Item cmake/generated/LICENSES.txt package/ }
    upx_if_asked "windows-x64" "package/$name.exe"
    Compress-Archive -Path package/* -DestinationPath windows-x64-build.zip
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zip = [IO.Compression.ZipFile]::OpenRead((Resolve-Path windows-x64-build.zip).Path)
    try { $names = @($zip.Entries.FullName) } finally { $zip.Dispose() }
    if ($names -match 'opengl32\.dll|libgallium_wgl\.dll') { ci_fail "Mesa leaked into the release zip" }
    Write-Host "PASS: package clean ($($names.Count) entries)"

    size_and_toml "windows-x64" $name
}

# Windows' third toolchain: clang and clang++ for MSVC's ABI -- what LLVM's
# installer and Visual Studio's "C++ Clang tools" put on PATH, and what [dev]
# compiler = "clang", the framework's own setting, finds on Windows. CMake sets
# WIN32 for it and neither MSVC nor MINGW, and nothing built with it:
# CMakeLists.txt took it for a GNU toolchain, so a release linked with five
# flags lld-link ignores ("ignoring unknown argument '--gc-sections'"), a
# console behind the game and the VC++ Redistributable to install, and a game
# in C did not link at all. tests/configure_test.py reads the link lines CMake
# writes for this toolchain, on any machine; this job is the build itself,
# with the runner's LLVM, in both configurations -- and the release read back:
# what it imports, and that it opens no console. The framework's only: a
# game's [dev] compiler is its own choice.
function ignored_flags([string[]]$Logs) {
    $ignored = @(Select-String -Path $Logs -Pattern 'unknown argument|LNK4044|unrecognized option')
    if ($ignored.Count -ne 0) {
        $ignored | ForEach-Object { Write-Host $_.Line }
        ci_fail "the linker was handed a flag it does not know"
    }
}

function clang_build {
    $name = project_name
    # Visual Studio's own clang, first on PATH. Its STL names the clang it was
    # made for: the image of 2026-11-16 brought MSVC 14.52, whose yvals_core.h
    # stops at "STL1000: Unexpected compiler version, expected Clang 22 or
    # newer" under the LLVM 20 in C:\Program Files\LLVM. The "C++ Clang tools"
    # component ships the clang that STL is tested with.
    ci_stage "Visual Studio's clang"
    $vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
    $vs = & $vswhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Llvm.Clang -property installationPath
    if (-not $vs) { ci_fail "no Visual Studio here has its C++ Clang tools" }
    $bin = Join-Path $vs "VC\Tools\Llvm\x64\bin"
    if (-not (Test-Path (Join-Path $bin "clang++.exe"))) { ci_fail "no clang++.exe in $bin" }
    Write-Host "the runner's LLVM:"; & clang --version
    Write-Host "Visual Studio's:"; & (Join-Path $bin "clang.exe") --version
    $env:PATH = "$bin;$env:PATH"

    ci_stage "Debug, with [dev] compiler = `"clang`""
    & clang --version
    & cmake --preset debug 2>&1 | Tee-Object -FilePath debug-configure.log
    if ($LASTEXITCODE -ne 0) { ci_fail "the debug preset did not configure with clang" }
    $cxx = (Select-String -Path build/debug/CMakeCache.txt -Pattern '^CMAKE_CXX_COMPILER:[A-Z]+=(.+)$').Matches[0].Groups[1].Value
    Write-Host "compiler: $cxx"
    if ($cxx -notmatch 'clang') { ci_fail "[dev] compiler = clang, and the build uses $cxx" }
    if (-not (Select-String -Path debug-configure.log -SimpleMatch "Clang's GNU driver for MSVC's ABI" -Quiet)) {
        ci_fail "this is not clang for MSVC's ABI, which is what this job is for"
    }
    & cmake --build --preset debug --target $name 2>&1 | Tee-Object -FilePath debug-build.log
    if ($LASTEXITCODE -ne 0) { ci_fail "the debug build with clang" }
    if (-not (Test-Path "build/debug/$name.exe")) { ci_fail "no .exe" }
    ignored_flags @("debug-configure.log", "debug-build.log")
    Write-Host "PASS: debug with clang"

    ci_stage "Release, with clang as the compiler CMake finds"
    ci_with_env {
        $env:CC = "clang"
        $env:CXX = "clang++"
        & cmake --preset release 2>&1 | Tee-Object -FilePath release-configure.log
        if ($LASTEXITCODE -ne 0) { ci_fail "the release preset did not configure with clang" }
    }
    $cxx = (Select-String -Path build/release/CMakeCache.txt -Pattern '^CMAKE_CXX_COMPILER:[A-Z]+=(.+)$').Matches[0].Groups[1].Value
    Write-Host "compiler: $cxx"
    if ($cxx -notmatch 'clang') { ci_fail "CXX=clang++, and the build uses $cxx" }
    & cmake --build --preset release --target $name 2>&1 | Tee-Object -FilePath release-build.log
    if ($LASTEXITCODE -ne 0) { ci_fail "the release build with clang" }
    ignored_flags @("release-configure.log", "release-build.log")
    $exe = "build/release/$name.exe"
    # No DLL but Windows' own: the C runtime is in the .exe.
    & python tools/binary_check.py windows $exe
    ci_check "tools/binary_check.py windows"
    # The subsystem, from the PE optional header: 2 is a window, 3 a console.
    $bytes = [System.IO.File]::ReadAllBytes((Resolve-Path $exe).Path)
    $pe = [System.BitConverter]::ToInt32($bytes, 0x3C)
    $subsystem = [System.BitConverter]::ToUInt16($bytes, $pe + 0x5C)
    if ($subsystem -ne 2) { ci_fail "the release's subsystem is $subsystem, not 2: it opens a console" }
    Write-Host "PASS: release with clang ($((Get-Item $exe).Length) bytes, no console, nothing to install)"
}

# `rmp` from the two Windows shells. The launchers are the part of rmp the
# Linux tests cannot run: rmp.ps1 under PowerShell, rmp.cmd under cmd.exe,
# and Git's bash for the scripts `rmp test` hands on.
function rmp_launchers {
    # One page whichever way help is asked for, the same page from cmd.exe,
    # and a typo is a usage error -- 2 -- from both, not a crash and not 0.
    ci_stage "rmp under PowerShell and cmd"
    $help = (& ./rmp.ps1 help) -join "`n"
    if ($LASTEXITCODE -ne 0) { ci_fail "rmp.ps1 help exited $LASTEXITCODE" }
    if (-not $help.StartsWith("usage: rmp")) { ci_fail "rmp.ps1 help printed: $help" }
    foreach ($flag in "-h", "--help") {
        $other = (& ./rmp.ps1 $flag) -join "`n"
        if ($other -ne $help) { ci_fail "rmp.ps1 $flag is not the page rmp.ps1 help prints" }
    }
    $cmd = (& cmd /c rmp.cmd help) -join "`n"
    if ($cmd -ne $help) { ci_fail "rmp.cmd help is not the page rmp.ps1 help prints" }
    & ./rmp.ps1 no-such-command 2>$null
    if ($LASTEXITCODE -ne 2) { ci_fail "rmp.ps1 no-such-command exited $LASTEXITCODE, not 2" }
    & cmd /c rmp.cmd no-such-command 2>$null
    if ($LASTEXITCODE -ne 2) { ci_fail "rmp.cmd no-such-command exited $LASTEXITCODE, not 2" }
    Write-Host "PASS: rmp.ps1 and rmp.cmd print one help page and refuse a typo with 2"
    if (-not (is_framework)) { return }

    # A game made on Windows. There is no exec bit here, so `rmp new` sets it
    # in the game's index itself; and the checkout has CRLF endings, which the
    # game's `rmp test config` -- versions_check.sh under Git's bash -- has to
    # read like LF.
    ci_stage "rmp new, and the game's rmp test config"
    $game = Join-Path (ci_temp) "win_game"
    Remove-Item $game -Recurse -Force -ErrorAction SilentlyContinue
    & ./rmp.ps1 new $game
    if ($LASTEXITCODE -ne 0) { ci_fail "rmp new exited $LASTEXITCODE" }
    Push-Location $game
    try {
        if ("$(& ./rmp.ps1 --mode)".Trim() -ne "game") { ci_fail "the new game says it is the framework" }
        # Counted, not filtered: an empty answer must not read as "none wrong".
        $index = @(& git ls-files -s rmp raymob/gradlew)
        $exec = @($index | Where-Object { $_ -match '^100755 ' })
        if ($index.Count -ne 2 -or $exec.Count -ne 2) {
            ci_fail "rmp and raymob/gradlew are not both executable in the game's index:`n$($index -join "`n")"
        }
        & ./rmp.ps1 test config
        if ($LASTEXITCODE -ne 0) { ci_fail "the new game's rmp test config exited $LASTEXITCODE" }
    } finally {
        Pop-Location
    }
    Write-Host "PASS: a game made on Windows passes its own rmp test config"

    # The one-liner a Windows user pastes, `irm .../install.ps1 | iex`, run the
    # way iex runs it: inside the session it was typed in, where an `exit`
    # would end that session -- so the marker after it must print. Under
    # Windows PowerShell 5.1 and pwsh, each into a temporary LOCALAPPDATA, from
    # this commit as a fresh one-commit repository (a blobless clone of the
    # shallow checkout itself loops in git's promisor fetch). The User PATH it
    # wrote is read back from the registry, type and all, and a cmd given that
    # PATH finds the shim first. Then the User PATH is put back.
    ci_stage "install.ps1 under iex, then rmp from the User PATH"
    $temp = ci_temp
    $src = Join-Path $temp 'rmp-source'
    $tar = Join-Path $temp 'rmp-source.tar'
    Remove-Item $src -Recurse -Force -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Force $src | Out-Null
    & git archive -o $tar HEAD
    ci_check "git archive"
    # Windows' own bsdtar: a GNU tar reads C: as a host to connect to.
    & "$env:SystemRoot\System32\tar.exe" -xf $tar -C $src
    ci_check "tar"
    & git -C $src init -q -b main
    & git -C $src add -A
    & git -C $src -c user.name=ci -c user.email=ci@localhost commit -q -m source
    ci_check "the source commit"
    ci_with_env {
        $env:RMP_INSTALL_SOURCE = $src
        $script = Join-Path (Get-Location).Path 'tools\install.ps1'
        $key = Get-Item 'HKCU:\Environment'
        $had = $key.GetValueNames() -contains 'Path'
        $before = ''
        $kind = [Microsoft.Win32.RegistryValueKind]::ExpandString
        if ($had) {
            $before = $key.GetValue('Path', '', 'DoNotExpandEnvironmentNames')
            $kind = $key.GetValueKind('Path')
        }
        $stepPath = $env:Path
        foreach ($shell in 'powershell', 'pwsh') {
            $env:LOCALAPPDATA = Join-Path $temp "local-$shell"
            New-Item -ItemType Directory -Force $env:LOCALAPPDATA | Out-Null
            $out = @(& $shell -NoProfile -NonInteractive -Command "Get-Content -Raw '$script' | Invoke-Expression; 'RMP_AFTER_IEX'")
            $out | ForEach-Object { Write-Host $_ }
            if ($out -notcontains 'RMP_AFTER_IEX') { ci_fail "install.ps1 under $shell never came back to the line after it" }
            $shims = Join-Path $env:LOCALAPPDATA 'Programs\rmp'
            $key = Get-Item 'HKCU:\Environment'
            $user = $key.GetValue('Path', '', 'DoNotExpandEnvironmentNames')
            if (($user -split ';') -notcontains $shims) { ci_fail "after ${shell}, the User PATH does not name ${shims}: $user" }
            if ($key.GetValueKind('Path') -ne $kind) { ci_fail "after ${shell}, the User PATH is $($key.GetValueKind('Path')), and it was $kind" }
            $env:Path = $stepPath + ';' + [Environment]::GetEnvironmentVariable('Path', 'User')
            Push-Location $temp
            try {
                $where = @(& cmd /c where rmp)
                $help = (& cmd /c rmp help) -join "`n"
            } finally {
                Pop-Location
                $env:Path = $stepPath
            }
            if ($where[0] -ne (Join-Path $shims 'rmp.cmd')) { ci_fail "cmd finds $($where[0]) first, not the shim in $shims" }
            if (-not $help.StartsWith('usage: rmp')) { ci_fail "rmp help through the shim printed: $help" }
            $writable = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey('Environment', $true)
            if ($had) { $writable.SetValue('Path', $before, $kind) } else { $writable.DeleteValue('Path') }
            $writable.Close()
            Write-Host "PASS: install.ps1 under $shell came back, and cmd finds rmp through the User PATH"
        }
    }
}

# Cross-compiled with MSVC. Static checks only: an ARM64 PE cannot run on the
# x64 host, and there is no ARM64 Windows runner in the free tier.
function arm64 {
    $name = project_name
    # Inline vcvarsall (no third-party action: the common ones still run Node
    # 20), into this process for the rest of the job.
    ci_stage "Set up MSVC arm64 cross environment (vcvarsall)"
    import_vcvars "amd64_arm64"
    pillow_and_icon

    ci_stage "Configure"
    & cmake --preset release
    ci_check "cmake --preset release"
    ci_stage "Build"
    & cmake --build --preset release 2>&1 | Tee-Object -FilePath build-release.log
    ci_check "cmake --build --preset release"
    & python tools/build_noise.py check build-release.log
    ci_check "tools/build_noise.py check"

    ci_stage "Test (static) -- .exe exists, is a PE, targets ARM64"
    $exe = "build/release/$name.exe"
    if (-not (Test-Path $exe)) { ci_fail "$exe not found" }
    if ((Get-Item $exe).Length -eq 0) { ci_fail "$exe is empty" }
    $b = [System.IO.File]::ReadAllBytes((Resolve-Path $exe).Path)
    if (-not ($b[0] -eq 0x4D -and $b[1] -eq 0x5A)) { ci_fail "not a PE (no MZ header)" }
    # PE header: e_lfanew at 0x3C -> machine type at +4 (0xAA64 = ARM64)
    $pe = [BitConverter]::ToInt32($b, 0x3C)
    $machine = [BitConverter]::ToUInt16($b, $pe + 4)
    if ($machine -ne 0xAA64) { ci_fail "machine type 0x$($machine.ToString('X4')) != ARM64 (0xAA64)" }
    Write-Host "PASS: static binary checks (ARM64 PE, $((Get-Item $exe).Length) bytes)"

    # This .exe never runs here, so its import table is the only thing that
    # can say it will start on a player's machine: MSVC with the dynamic CRT
    # imports VCRUNTIME140.dll and MSVCP140.dll, which Windows does not ship.
    check_imports $exe

    # Cross-compiled target: the rres packer is built for ARM64 and cannot run
    # on the x64 host, so ship loose resources (the game falls back to them).
    # The zip says so too -- PACK_SKIPPED.txt. Every other archive carries
    # resources/resources.rres and nothing else, and a difference nobody wrote
    # down is a difference somebody debugs.
    ci_stage "Package"
    Remove-Item package -Recurse -Force -ErrorAction SilentlyContinue
    Remove-Item windows-arm64-build.zip -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Force -Path package | Out-Null
    Copy-Item "build/release/$name.exe" package/
    Copy-Item resources package/ -Recurse
    @(
        "resources.rres was NOT built for this archive.",
        "windows-arm64 is cross-compiled with MSVC, so the rres packer comes out as",
        "an ARM64 binary and cannot run on the x64 host that builds it. The loose",
        "files next to this note are the same assets; the game reads them when",
        "there is no pack. See tools/ci/windows_native.ps1."
    ) | Set-Content package/resources/PACK_SKIPPED.txt
    # LICENSES.txt: generated by tools/configure.py from the licence files in
    # thirdparty/. Absent when [deploy] licenses = false.
    if (Test-Path cmake/generated/LICENSES.txt) { Copy-Item cmake/generated/LICENSES.txt package/ }
    upx_if_asked "windows-arm64" "package/$name.exe"
    Compress-Archive -Path package/* -DestinationPath windows-arm64-build.zip

    size_and_toml "windows-arm64" $name
}

ci_job {
    switch ($Job) {
        "x64" { x64 }
        "clang" { clang_build }
        "rmp" { rmp_launchers }
        "arm64" { arm64 }
        default { usage }
    }
}
