<#
.SYNOPSIS
  One-step developer setup: checks prerequisites, installs dependencies, fetches the sample files and runs the tests.
.PARAMETER Register
  Also add the server to the user-level MCP config of GitHub Copilot CLI (~/.copilot/mcp-config.json).
.PARAMETER SkipTests
  Do not run the test suite at the end.
#>
param(
    [switch]$Register,
    [switch]$SkipTests
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$samplesRepo = 'https://github.com/bhtdy/altium-monkey-fast'
$samplesRoot = Join-Path (Split-Path -Parent $repo) 'altium-monkey-fast'
$samples = if ($env:ALTIUM_SAMPLES) { $env:ALTIUM_SAMPLES } else { Join-Path $samplesRoot 'examples\assets' }

function Step($text) { Write-Host "==> $text" -ForegroundColor Cyan }
function Fail($text) { Write-Host "ERROR: $text" -ForegroundColor Red; exit 1 }
function Has($name) { [bool](Get-Command $name -ErrorAction SilentlyContinue) }

Step 'Checking prerequisites'
if (-not (Has git)) { Fail 'git is not on PATH. Install it from https://git-scm.com/download/win and re-run.' }
if (-not (Has uv)) {
    if (-not (Has winget)) { Fail 'uv is not installed. See https://docs.astral.sh/uv/getting-started/installation/' }
    Step 'Installing uv with winget'
    winget install --id astral-sh.uv -e --accept-source-agreements --accept-package-agreements
    $env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' + [Environment]::GetEnvironmentVariable('Path', 'User')
    if (-not (Has uv)) { Fail 'uv was installed but is not on PATH yet. Open a new terminal and re-run.' }
}
if (-not (Has svn)) { Write-Host 'note: svn is not on PATH; Subversion working copies will not work (Git is unaffected).' -ForegroundColor Yellow }

Step 'Checking access to the git dependencies'
foreach ($url in 'https://github.com/bhtdy/altium-visual-diff', $samplesRepo) {
    git ls-remote --exit-code $url HEAD *> $null
    if ($LASTEXITCODE -ne 0) { Fail "Cannot reach $url. Check your network, or run 'gh auth login' if the repository is private." }
}

Step 'Installing dependencies (uv sync)'
Push-Location $repo
try {
    uv sync --extra dev
    if ($LASTEXITCODE -ne 0) { Fail 'uv sync failed.' }

    if (-not (Test-Path (Join-Path $samples 'projects\bunny_brain'))) {
        if ($env:ALTIUM_SAMPLES) { Fail "ALTIUM_SAMPLES is set to '$samples' but it has no projects\bunny_brain." }
        Step "Fetching sample files into $samplesRoot"
        if (-not (Test-Path $samplesRoot)) {
            git clone --depth 1 --filter=blob:none --sparse $samplesRepo $samplesRoot
            if ($LASTEXITCODE -ne 0) { Fail 'Cloning the sample repository failed.' }
        }
        git -C $samplesRoot sparse-checkout set examples/assets
        if ($LASTEXITCODE -ne 0) { Fail 'Fetching the sample files failed.' }
    }

    if ($Register) {
        Step 'Registering the server in ~/.copilot/mcp-config.json'
        $path = Join-Path $HOME '.copilot\mcp-config.json'
        $config = if (Test-Path $path) { Get-Content $path -Raw | ConvertFrom-Json } else { [pscustomobject]@{} }
        if (-not $config.PSObject.Properties['mcpServers']) { $config | Add-Member mcpServers ([pscustomobject]@{}) }
        $entry = [pscustomobject]@{ command = 'uv'; args = @('run', '--directory', $repo, 'altium-mcp') }
        $config.mcpServers | Add-Member -Force -NotePropertyName altium -NotePropertyValue $entry
        New-Item -ItemType Directory -Force (Split-Path $path) | Out-Null
        $config | ConvertTo-Json -Depth 10 | Set-Content $path -Encoding UTF8
    }

    if (-not $SkipTests) {
        Step 'Running tests'
        uv run pytest -q -rs
        if ($LASTEXITCODE -ne 0) { Fail 'Tests failed.' }
    }
}
finally { Pop-Location }

Write-Host "`nDone. In VS Code, open this folder; .vscode/mcp.json registers the server. Use 'uv run altium-mcp' to start it by hand." -ForegroundColor Green
