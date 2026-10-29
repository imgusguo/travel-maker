$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$envPath = Join-Path $projectRoot '.env'
if (Test-Path -LiteralPath $envPath) {
    Write-Output '.env already exists; preserved without changes.'
    exit 0
}
function New-LocalSecret {
    return [Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(32)).ToLowerInvariant()
}
$postgresSecret = New-LocalSecret
$redisSecret = New-LocalSecret
$content = Get-Content -LiteralPath (Join-Path $projectRoot '.env.example') -Raw
$content = $content.Replace('POSTGRES_PASSWORD=REPLACE_WITH_GENERATED_VALUE', "POSTGRES_PASSWORD=$postgresSecret")
$content = $content.Replace('REDIS_PASSWORD=REPLACE_WITH_GENERATED_VALUE', "REDIS_PASSWORD=$redisSecret")
$content = $content.Replace('travel_maker:REPLACE_WITH_GENERATED_VALUE@', "travel_maker:$postgresSecret@")
$content = $content.Replace('redis://:REPLACE_WITH_GENERATED_VALUE@', "redis://:$redisSecret@")
[IO.File]::WriteAllText($envPath, $content, [Text.UTF8Encoding]::new($false))
Write-Output 'Created ignored .env with random credentials; no values printed.'
