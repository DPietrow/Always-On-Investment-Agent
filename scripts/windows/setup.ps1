#Requires -Version 5.1
<#
.SYNOPSIS
    Idempotent setup for the Always-On Investment Agent (BUILD_PLAN P0.10).
.DESCRIPTION
    Checks prerequisites, installs the Python environment and git hooks, then runs
    `agent setup`: data folder tree, config.yaml (from the example if missing), databases
    `agent` and `agent_test` with migrations, job-role passwords in Credential Manager and
    the Ollama embedding model. Safe to run any number of times; a second run changes nothing.
    Needs the owner's PostgreSQL admin password stored first:
        uv run agent secrets set pg-owner
#>
[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'

$repoRoot = Resolve-Path (Join-Path $PSScriptRoot '..\..')
Set-Location $repoRoot

# Pick up tools installed since this shell started (winget updates PATH for new shells only).
$env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' +
            [Environment]::GetEnvironmentVariable('Path', 'User')

$missing = @()
foreach ($tool in 'git', 'uv', 'ollama', 'gitleaks') {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) { $missing += $tool }
}
if ($missing.Count -gt 0) {
    Write-Error ("Missing prerequisites: {0}. Install with winget (Git.Git, astral-sh.uv, " +
                 "Ollama.Ollama, Gitleaks.Gitleaks) and rerun." -f ($missing -join ', '))
    exit 1
}

uv sync --locked --quiet
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

uv run --quiet pre-commit install | Out-Null
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

uv run --quiet agent setup
exit $LASTEXITCODE
