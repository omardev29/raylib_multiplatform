# What a CI job asks of the service it runs on, in PowerShell: tools/ci/lib.sh
# for the jobs that run on Windows, with the same words, so that a stage reads
# the same in either shell -- GitHub Actions, GitLab CI, and none, a
# developer's machine, where `rmp ci <job>` runs the same job the same way.
#
# Dot-sourced by every tools/ci/*.ps1 after
#   $ErrorActionPreference = "Stop"
#   $PSNativeCommandUseErrorActionPreference = $false
# A native command's exit status is read by hand, with ci_check: a non-zero
# exit must name what failed, and a compiler's stderr through a pipe must not
# end the job before its log is whole. The job's body runs inside ci_job,
# which says, when it fails, in which stage.
#
#   ci_stage NAME      the log's next part: a group on GitHub, a section on
#                      GitLab, a heading here. A failure names the part it was in.
#   ci_fail MESSAGE    "FAIL: MESSAGE", and the job ends with 1.
#   ci_check WHAT      ci_fail when the last native command did not exit 0.
#   ci_warning T MSG   a warning a person sees on the run's page, not only in a log.
#   ci_summary LINE    a line of the run's summary: GitHub's step summary, and
#                      build/ci/summary.md everywhere.
#   ci_output K V      a value a later step reads: $GITHUB_OUTPUT, and the
#                      dotenv file GitLab reads (build/ci/outputs.env).
#   ci_temp            a folder for what the job makes outside the checkout.

$script:CiDir = if ($env:RMP_CI_DIR) { $env:RMP_CI_DIR } else { "build/ci" }
$script:CiStage = ""
$script:CiSection = ""

function ci_provider {
    if ($env:GITHUB_ACTIONS -eq "true") { return "github" }
    if ($env:GITLAB_CI -eq "true") { return "gitlab" }
    return "local"
}

function ci_stage_end {
    if (-not $script:CiStage) { return }
    switch (ci_provider) {
        "github" { Write-Host "::endgroup::" }
        "gitlab" { Write-Host ("`e[0Ksection_end:{0}:{1}`r`e[0K" -f [DateTimeOffset]::Now.ToUnixTimeSeconds(), $script:CiSection) }
    }
}

function ci_stage([string]$Name) {
    ci_stage_end
    $script:CiStage = $Name
    switch (ci_provider) {
        "github" { Write-Host "::group::$Name" }
        "gitlab" {
            $section = ($Name -replace '[^A-Za-z0-9_]', '_')
            $script:CiSection = $section.Substring(0, [Math]::Min(60, $section.Length))
            Write-Host ("`e[0Ksection_start:{0}:{1}[collapsed=true]`r`e[0K{2}" -f [DateTimeOffset]::Now.ToUnixTimeSeconds(), $script:CiSection, $Name)
        }
        default { Write-Host ""; Write-Host "=== $Name" }
    }
}

function ci_fail([string]$Message) {
    throw [System.Exception]::new("FAIL: $Message")
}

function ci_check([string]$What) {
    if ($LASTEXITCODE -ne 0) { ci_fail "$What exited $LASTEXITCODE" }
}

function ci_summary([string]$Line) {
    New-Item -ItemType Directory -Force -Path $script:CiDir | Out-Null
    Add-Content -Path (Join-Path $script:CiDir "summary.md") -Value $Line -Encoding utf8
    if ((ci_provider) -eq "github" -and $env:GITHUB_STEP_SUMMARY) {
        Add-Content -Path $env:GITHUB_STEP_SUMMARY -Value $Line -Encoding utf8
    }
}

function ci_warning([string]$Title, [string]$Message) {
    if ((ci_provider) -eq "github") { Write-Host "::warning title=${Title}::$Message" }
    else { Write-Host "WARNING: ${Title}: $Message" }
    ci_summary "### $Title"
    ci_summary $Message
}

function ci_output([string]$Key, [string]$Value) {
    New-Item -ItemType Directory -Force -Path $script:CiDir | Out-Null
    Add-Content -Path (Join-Path $script:CiDir "outputs.env") -Value "$Key=$Value" -Encoding utf8
    if ((ci_provider) -eq "github" -and $env:GITHUB_OUTPUT) {
        Add-Content -Path $env:GITHUB_OUTPUT -Value "$Key=$Value" -Encoding utf8
    }
    Write-Host "  $Key=$Value"
}

function ci_temp {
    $root = if ($env:RUNNER_TEMP) { $env:RUNNER_TEMP } else { [System.IO.Path]::GetTempPath() }
    $dir = Join-Path $root "rmp-ci"
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    return $dir
}

# The environment as it is, and put back: what one stage changes -- MSVC's
# variables for the examples' syntax pass, a PATH with the compiler taken out
# for the boot -- no later stage sees.
function ci_with_env([scriptblock]$Body) {
    $saved = @{}
    foreach ($item in Get-ChildItem env:) { $saved[$item.Name] = $item.Value }
    try { & $Body }
    finally {
        foreach ($item in @(Get-ChildItem env:)) {
            if (-not $saved.ContainsKey($item.Name)) { Remove-Item "env:$($item.Name)" }
        }
        foreach ($name in $saved.Keys) { Set-Item "env:$name" -Value $saved[$name] }
    }
}

# The job: its body, then a verdict a person reading a red run lands on --
# said where it happened, inside the stage's part of the log, and again after
# it, outside, with the stage's name.
function ci_job([scriptblock]$Body) {
    try {
        & $Body
        ci_stage_end
        exit 0
    } catch {
        $message = "$($_.Exception.Message)" -replace '^FAIL: ', ''
        Write-Host "FAIL: $message"
        if ($_.InvocationInfo -and -not "$($_.Exception.Message)".StartsWith("FAIL: ")) {
            Write-Host $_.InvocationInfo.PositionMessage
        }
        $where = if ($script:CiStage) { $script:CiStage } else { "the job" }
        ci_stage_end
        Write-Host "FAIL in `"$where`": $message"
        if ((ci_provider) -eq "github") { Write-Host "::error title=${where}::$message" }
        exit 1
    }
}
