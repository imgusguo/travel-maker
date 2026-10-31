$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$envPath = Join-Path $projectRoot '.env'
function New-LocalSecret {
    return [Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(32)).ToLowerInvariant()
}
if (Test-Path -LiteralPath $envPath) {
    $existing = [IO.File]::ReadAllText($envPath)
    if ($existing -notmatch '(?m)^CURSOR_SIGNING_KEY=') {
        $addition = "CURSOR_SIGNING_KEY=$(New-LocalSecret)"
        $separator = if ($existing.EndsWith("`n")) { '' } else { "`r`n" }
        [IO.File]::WriteAllText($envPath, $existing + $separator + $addition + "`r`n", [Text.UTF8Encoding]::new($false))
        Write-Output 'Preserved existing configuration; appended ignored random cursor signing key; no value printed.'
    } else {
        Write-Output '.env already exists; preserved without changes.'
    }
    exit 0
}
$postgresSecret = New-LocalSecret
$redisSecret = New-LocalSecret
$content = Get-Content -LiteralPath (Join-Path $projectRoot '.env.example') -Raw
$content = $content.Replace('POSTGRES_PASSWORD=REPLACE_WITH_GENERATED_VALUE', "POSTGRES_PASSWORD=$postgresSecret")
$content = $content.Replace('REDIS_PASSWORD=REPLACE_WITH_GENERATED_VALUE', "REDIS_PASSWORD=$redisSecret")
$content = $content.Replace('travel_maker:REPLACE_WITH_GENERATED_VALUE@', "travel_maker:$postgresSecret@")
$content = $content.Replace('redis://:REPLACE_WITH_GENERATED_VALUE@', "redis://:$redisSecret@")
$content = $content.Replace('CURSOR_SIGNING_KEY=REPLACE_WITH_GENERATED_CURSOR_KEY', "CURSOR_SIGNING_KEY=$(New-LocalSecret)")
[IO.File]::WriteAllText($envPath, $content, [Text.UTF8Encoding]::new($false))
Write-Output 'Created ignored .env with random credentials; no values printed.'
