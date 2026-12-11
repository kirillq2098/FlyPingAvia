# Run the complete test suite only from the isolated Windows checkout.
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$root = (Get-Item -LiteralPath (Join-Path $PSScriptRoot '..')).FullName
if ((Split-Path -Leaf $root) -ne 'testing') {
    throw 'Unsafe test directory: use the separate testing checkout.'
}
if (Test-Path -LiteralPath (Join-Path $root '.env')) {
    throw 'Unsafe test directory: .env exists.'
}
foreach ($name in @('PYTEST_ADDOPTS', 'PYTEST_PLUGINS', 'PYTEST_DISABLE_PLUGIN_AUTOLOAD')) {
    if (Test-Path -LiteralPath "Env:$name") {
        throw "Unsafe inherited pytest option: $name"
    }
}
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Create the testing virtual environment and install .[dev] first.'
}
Push-Location -LiteralPath $root
try {
    & $python -I -m pytest -o pythonpath=. '--allow-hosts=127.0.0.1,::1' -q --tb=short -r s
    $code = $LASTEXITCODE
} finally {
    Pop-Location
}
exit $code
