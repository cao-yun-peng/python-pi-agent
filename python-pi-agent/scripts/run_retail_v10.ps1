[CmdletBinding()]
param(
    [Parameter(Mandatory, Position=0)]
    [ValidateSet('regression','holdout')][string]$Group,
    [switch]$Live,
    [switch]$Resume
)
$ErrorActionPreference = 'Stop'
$oldPath = $env:PYTHONPATH
$oldUtf8 = $env:PYTHONUTF8
Push-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)
try {
    $env:PYTHONPATH = 'src;evaluation/domains'
    $env:PYTHONUTF8 = '1'
    $params = @($Group.ToLowerInvariant())
    if ($Live) { $params += '--live' }
    if ($Resume) { $params += '--resume' }
    & ..\.venv\Scripts\python.exe -B -m tau2_retail.v10_probe @params
    if ($LASTEXITCODE -ne 0) { throw "Retail V10 $Group failed" }
} finally {
    Pop-Location
    $env:PYTHONPATH = $oldPath
    $env:PYTHONUTF8 = $oldUtf8
}
