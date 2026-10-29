param(
    [string[]]$BaseUrls = @('http://localhost:8000', 'http://localhost:5173'),
    [switch]$FaultInjection,
    [string]$EvidencePath = '.local/runtime-verification.json'
)
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$observations = [Collections.Generic.List[object]]::new()
$result = 'FAIL'

function Assert-Health([string]$Phase, [string]$BaseUrl, [string[]]$Unavailable) {
    foreach ($endpoint in @('live', 'ready')) {
        $timer = [Diagnostics.Stopwatch]::StartNew()
        $response = Invoke-WebRequest "$BaseUrl/api/health/$endpoint" -SkipHttpErrorCheck -TimeoutSec 10
        $timer.Stop()
        $body = $response.Content | ConvertFrom-Json
        $expectedCode = if ($endpoint -eq 'ready' -and $Unavailable.Count -gt 0) { 503 } else { 200 }
        if ($response.StatusCode -ne $expectedCode) { throw "$Phase $BaseUrl $endpoint expected $expectedCode, received $($response.StatusCode)" }
        if ($endpoint -eq 'live' -and $body.status -ne 'alive') { throw 'Invalid liveness response' }
        if ($endpoint -eq 'ready') {
            if ($expectedCode -eq 200) {
                if ($body.status -ne 'ready' -or $body.dependencies.postgresql -ne 'ok' -or $body.dependencies.redis -ne 'ok') { throw 'Invalid readiness response' }
            } else {
                if ($body.error.code -ne 'DEPENDENCY_UNAVAILABLE') { throw 'Missing dependency error' }
                foreach ($name in @('postgresql', 'redis')) {
                    $expected = if ($Unavailable -contains $name) { 'unavailable' } else { 'ok' }
                    $actual = @($body.error.details | Where-Object path -eq $name)
                    if ($actual.Count -ne 1 -or $actual[0].reason -ne $expected) { throw "Incorrect dependency state: $name" }
                }
            }
        }
        $observations.Add([pscustomobject]@{ phase=$Phase; url="$BaseUrl/api/health/$endpoint"; status=$response.StatusCode; elapsed_ms=$timer.ElapsedMilliseconds; body=$body })
    }
}

function Invoke-Compose([string[]]$Arguments) {
    & docker compose --project-directory $projectRoot -f (Join-Path $projectRoot 'compose.yaml') -p travel-maker @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Project Compose failed (exit $LASTEXITCODE)" }
}

try {
    foreach ($url in $BaseUrls) { Assert-Health 'healthy' $url @() }
    if ($FaultInjection) {
        try {
            Invoke-Compose @('stop', 'redis')
            foreach ($url in $BaseUrls) { Assert-Health 'redis-stopped' $url @('redis') }
        } finally { Invoke-Compose @('up', '-d', '--wait', 'redis') }
        foreach ($url in $BaseUrls) { Assert-Health 'redis-recovered' $url @() }
        try {
            Invoke-Compose @('stop', 'postgres')
            foreach ($url in $BaseUrls) { Assert-Health 'postgres-stopped' $url @('postgresql') }
            Invoke-Compose @('stop', 'redis')
            foreach ($url in $BaseUrls) { Assert-Health 'both-stopped' $url @('postgresql', 'redis') }
        } finally { Invoke-Compose @('up', '-d', '--wait', 'postgres', 'redis') }
        foreach ($url in $BaseUrls) { Assert-Health 'recovered' $url @() }
    }
    $result = 'PASS'
} finally {
    $destination = if ([IO.Path]::IsPathRooted($EvidencePath)) { $EvidencePath } else { Join-Path $projectRoot $EvidencePath }
    New-Item -ItemType Directory -Path (Split-Path -Parent $destination) -Force | Out-Null
    [pscustomobject]@{ result=$result; date=(Get-Date -Format 'yyyy-MM-ddTHH:mm:ssK'); fault_injection=[bool]$FaultInjection; observations=$observations } |
        ConvertTo-Json -Depth 12 | Set-Content -LiteralPath $destination -Encoding utf8
}
Write-Output "Runtime verification: $result; $($observations.Count) HTTP observations; evidence: $EvidencePath"
