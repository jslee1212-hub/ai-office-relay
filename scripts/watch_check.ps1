# watch_check.ps1 - AI 비서실 상시 점검(사무실2·집방). 작업 스케줄러 'ai-watch'가 10분마다 실행.
# AI 를 부르지 않는다. 릴레이 /api/muse-chat/watch/check 를 부르기만 하고(= 살아 있음 신호), 판단·기록은 릴레이가 한다.
# 릴레이에 못 닿으면 실패 시각·횟수만 로컬에 두었다가, 다시 닿을 때 한 번에 알린다(업무 대장 1건).
# 로그에는 시각·결과만(키 값 금지). 바뀐 것이 없으면 로그도 남기지 않는다.
# [로그인 만료 2026-12-15] Claude 명령 로그인 만료일(refreshTokenExpiresAt)만 읽어 함께 보낸다. 토큰은 변수·로그에 남기지 않는다.
#   office(사무실)·living(거실)은 늘 켜 두지 않는 PC 라 릴레이가 '끊김'은 보지 않고 로그인 만료만 본다.
param([Parameter(Mandatory = $true)][ValidateSet('home', 'office2', 'office', 'living')][string]$Name)
$ErrorActionPreference = 'Stop'
$Relay = 'https://ai-office-relay-726w.onrender.com'
$Dir = Join-Path $env:USERPROFILE '.ai-watch'
$KeyFile = Join-Path $Dir 'key'
$FailFile = Join-Path $Dir 'relay-fail.json'
$LogFile = 'C:\claude-work\tools\ai-watch\ai-watch.log'

function Log([string]$msg) {
    if ((Test-Path $LogFile) -and (Get-Item $LogFile).Length -gt 512KB) { Move-Item $LogFile "$LogFile.old" -Force }
    Add-Content -Path $LogFile -Value ("{0} {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $msg) -Encoding UTF8
}

$key = (Get-Content $KeyFile -Raw).Trim()
$fail = $null
if (Test-Path $FailFile) { try { $fail = Get-Content $FailFile -Raw | ConvertFrom-Json } catch { $fail = $null } }
$body = @{}
if ($fail -and $fail.since) { $body.relay_fail_since = [string]$fail.since; $body.relay_fail_count = [int]$fail.count }
$cred = Join-Path $env:USERPROFILE '.claude\.credentials.json'
# [1년 토큰 2026-12-16] claude setup-token 토큰을 사용자 환경변수 CLAUDE_CODE_OAUTH_TOKEN 에 넣은 PC 는 그 토큰이 우선이라,
#   넣을 때 적어 둔 .ai-watch\token-expires(만료 시각 한 줄)를 보낸다. 토큰 값은 읽지 않고 '있는지'만 본다.
$tokExp = Join-Path $Dir 'token-expires'
$hasTok = [bool][Environment]::GetEnvironmentVariable('CLAUDE_CODE_OAUTH_TOKEN', 'User')
if ($hasTok -and (Test-Path $tokExp)) {
    $body.login_expires_at = (Get-Content $tokExp -Raw).Trim()
} elseif (Test-Path $cred) {
    try {
        $m = [regex]::Match([IO.File]::ReadAllText($cred), '"refreshTokenExpiresAt"\s*:\s*(\d{12,14})')
        if ($m.Success) { $body.login_expires_at = [DateTimeOffset]::FromUnixTimeMilliseconds([int64]$m.Groups[1].Value).ToString("yyyy-MM-dd'T'HH:mm:sszzz") }
        $m = $null
    } catch { }
}
$json = $body | ConvertTo-Json -Compress
if (-not $json -or $json -eq '') { $json = '{}' }

try {
    $r = Invoke-RestMethod -Method Post -Uri "$Relay/api/muse-chat/watch/check" -TimeoutSec 90 `
        -Headers @{ 'X-API-Key' = $key } -ContentType 'application/json; charset=utf-8' `
        -Body ([Text.Encoding]::UTF8.GetBytes($json))
    if (Test-Path $FailFile) { Remove-Item $FailFile -Force; Log 'relay back (reported)' }
    $chg = @($r.changes | ForEach-Object { "$($_.target)=$($_.change)" }) -join ','
    if ($chg) { Log "changes $chg" }
    exit 0
} catch {
    $code = $null
    try { $code = [int]$_.Exception.Response.StatusCode } catch { }
    if ($code -in 401, 403, 404, 422) { Log "relay refused $code (key or version)"; exit 1 }  # 장애가 아니라 설정 문제
    if (-not ($fail -and $fail.since)) { $fail = [pscustomobject]@{ since = (Get-Date).ToUniversalTime().ToString('o'); count = 0 } }
    $fail.count = [int]$fail.count + 1
    $fail | ConvertTo-Json -Compress | Set-Content -Path $FailFile -Encoding UTF8
    Log "relay fail $code count=$($fail.count)"
    exit 2
}
