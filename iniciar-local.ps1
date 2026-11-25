param([int]$Porta = 5000)
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$config = Join-Path $PSScriptRoot 'dados/postgres-url.txt'
if (!(Test-Path -LiteralPath $config)) {
    throw 'Salve a URL do PostgreSQL local em dados/postgres-url.txt.'
}
$url = (Get-Content -Raw -LiteralPath $config).Trim()
if (([uri]$url).Host -notin @('127.0.0.1', 'localhost', '::1', '[::1]')) {
    throw 'O modo local exige um PostgreSQL na propria maquina.'
}
$env:DATABASE_URL = $url
& ./.venv/Scripts/python.exe -m flask --app app run --host 127.0.0.1 --port $Porta
exit $LASTEXITCODE
