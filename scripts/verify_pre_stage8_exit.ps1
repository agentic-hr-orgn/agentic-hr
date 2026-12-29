# Pre-Stage-8 Exit Verification Runner (PowerShell wrapper)
# Executes Criteria 1-5 and 7-10 sequentially and writes docs/stage-0-to-7-exit-report.md.
$ErrorActionPreference = 'Stop'
$repoRoot = Split-Path -Parent $PSScriptRoot
Push-Location $repoRoot
try {
    uv run --package agentic-hr-api python scripts/verify_pre_stage8_exit.py @args
    $code = $LASTEXITCODE
} finally {
    Pop-Location
}
exit $code
