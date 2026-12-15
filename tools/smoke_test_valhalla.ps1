#Requires -Version 7.0
<#
.SYNOPSIS
  Phase 0 smoke check for the valhalla_gb add-on from the asset builder PC.

.DESCRIPTION
  Sends the sample Scottish /trace_attributes request, validates the decoded
  Polyline6 geometry, road names and speed limits, measures warm latency and
  optionally reports container memory through docker stats.

  Modes:
    * -Container NAME  uses `docker exec NAME curl ...`, so the add-on does not
      need a published port and the request body is streamed over stdin
    * -Url URL         calls the service with HttpClient (e.g. a PC test
      container started with -p 8002:8002)

  Docker is located through tools/DockerHost.ps1: on a PC whose only docker
  CLI lives inside WSL2 (the asset builder), -Container still works and every
  command runs with `wsl.exe -d <distro> -e docker ...`.  -DockerMode and
  -WslDistro override the auto-detection.

  Exit codes: 0 pass, 1 invalid response/status, 2 budget exceeded with
  -Strict, 3 usage/connectivity error.

.EXAMPLE
  pwsh -File tools/smoke_test_valhalla.ps1 -Container addon_local_valhalla_gb

.EXAMPLE
  pwsh -File tools/smoke_test_valhalla.ps1 -Url http://127.0.0.1:8002 -Strict

.EXAMPLE
  pwsh -File tools/smoke_test_valhalla.ps1 -Container whereabouts-valhalla-gb-test
#>
[CmdletBinding()]
param(
    [string]$Url = 'http://127.0.0.1:8002',
    [string]$Container = '',
    [string]$Request = '',
    [int]$Samples = 15,
    [int]$MaxMs = 150,
    [int]$MemoryLimitMb = 1200,
    [int]$Warmup = 3,
    [int]$TimeoutSec = 10,
    [ValidateSet('auto', 'windows', 'wsl')]
    [string]$DockerMode = 'auto',
    [string]$WslDistro = '',
    [switch]$Strict
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

. (Join-Path $PSScriptRoot 'DockerHost.ps1')

function Write-Step([string]$Message) { Write-Host "-- $Message" }
function Fail([string]$Message, [int]$Code = 1) {
    Write-Host "FAIL: $Message" -ForegroundColor Red
    exit $Code
}

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
if (-not $Request) { $Request = Join-Path $here 'smoke/trace_attributes_request.json' }
$validator = Join-Path $here 'validate_trace_response.py'
if (-not (Test-Path -LiteralPath $Request)) { Fail "request file not found: $Request" 3 }
$requestBytes = [System.IO.File]::ReadAllBytes($Request)
$requestText = [System.IO.File]::ReadAllText($Request)

$useDocker = [bool]$Container
$dockerHost = $null
if ($useDocker) {
    $dockerHost = Get-WhereaboutsDockerHost -Mode $DockerMode -Distro $WslDistro
    if (-not $dockerHost) { Fail 'docker is not usable; drop -Container and use -Url against a published port' 3 }
    $running = Invoke-WhereaboutsDocker $dockerHost 'ps' '--format' '{{.Names}}' --filter "name=^/$Container$" -AllowFailure -Quiet
    if ($running.ExitCode -ne 0 -or -not ($running.Output | Where-Object { $_ -eq $Container })) {
        Fail "container '$Container' is not running" 3
    }
}

$http = $null
if (-not $useDocker) {
    $http = [System.Net.Http.HttpClient]::new()
    $http.Timeout = [TimeSpan]::FromSeconds($TimeoutSec)
}

function Invoke-Service {
    param([string]$Path, [byte[]]$Body)
    if ($useDocker) {
        # $args is an automatic variable; use a normal name.
        $cmdArgs = @('exec', '-i', $Container, 'curl', '-sS', '--max-time', "$TimeoutSec")
        if ($Body) {
            $cmdArgs += @('-X', 'POST', '-H', 'Content-Type: application/json', '--data-binary', '@-')
        }
        $cmdArgs += "$Url$Path"
        # The request body goes over stdin, so the container needs no copy of
        # the fixture and no published port.  WSL mode still passes argv
        # exactly (wsl.exe -e), so 'Content-Type: application/json' is one arg.
        if ($Body) {
            $result = Invoke-WhereaboutsDocker $dockerHost @cmdArgs -StdinText $requestText -AllowFailure -Quiet
        } else {
            $result = Invoke-WhereaboutsDocker $dockerHost @cmdArgs -AllowFailure -Quiet
        }
        if ($result.ExitCode -ne 0) { return $null }
        return ($result.Output -join "`n")
    }
    try {
        if ($Body) {
            $content = [System.Net.Http.ByteArrayContent]::new($Body)
            $content.Headers.ContentType = [System.Net.Http.Headers.MediaTypeHeaderValue]::new('application/json')
            $response = $http.PostAsync("$Url$Path", $content).GetAwaiter().GetResult()
        } else {
            $response = $http.GetAsync("$Url$Path").GetAwaiter().GetResult()
        }
        if (-not $response.IsSuccessStatusCode) { return $null }
        return $response.Content.ReadAsStringAsync().GetAwaiter().GetResult()
    } catch {
        return $null
    }
}

function Invoke-TimedPost {
    $watch = [System.Diagnostics.Stopwatch]::StartNew()
    $body = Invoke-Service -Path '/trace_attributes' -Body $requestBytes
    $watch.Stop()
    if ($null -eq $body) { return $null }
    return $watch.Elapsed.TotalMilliseconds
}

function Get-VerboseStatus {
    # Valhalla 3.9.x reports has_tiles only for a verbose status, and the
    # verbose flag must be a POST body: GET /status?verbose=true ignores it.
    $body = '{"verbose":true}'
    if ($useDocker) {
        $cmdArgs = @('exec', '-i', $Container, 'curl', '-sS', '--max-time', "$TimeoutSec",
            '-X', 'POST', '-H', 'Content-Type: application/json', '--data-binary', '@-', "$Url/status")
        $result = Invoke-WhereaboutsDocker $dockerHost @cmdArgs -StdinText $body -AllowFailure -Quiet
        if ($result.ExitCode -ne 0) { return $null }
        return ($result.Output -join "`n")
    }
    try {
        $content = [System.Net.Http.StringContent]::new($body, [System.Text.Encoding]::UTF8, 'application/json')
        $response = $http.PostAsync("$Url/status", $content).GetAwaiter().GetResult()
        if (-not $response.IsSuccessStatusCode) { return $null }
        return $response.Content.ReadAsStringAsync().GetAwaiter().GetResult()
    } catch {
        return $null
    }
}

Write-Host '== Whereabouts phase 0 smoke check =='
if ($useDocker) {
    Write-Host "service : $Url (via docker exec $Container)"
} else {
    Write-Host "service : $Url"
}
Write-Host "request : $Request ($($requestBytes.Length) bytes)"
Write-Host ''

Write-Step 'status endpoint'
$statusRaw = Invoke-Service -Path '/status'
if (-not $statusRaw) { Fail 'GET /status failed; is the add-on running?' 3 }
try {
    $status = $statusRaw | ConvertFrom-Json
} catch {
    Fail "/status did not return JSON: $statusRaw"
}
$verboseRaw = Get-VerboseStatus
if (-not $verboseRaw) { Fail 'POST /status {"verbose":true} failed; is the add-on running?' 3 }
try {
    $verbose = $verboseRaw | ConvertFrom-Json
} catch {
    Fail "verbose /status did not return JSON: $verboseRaw"
}
$version = if ($verbose.version) { $verbose.version } else { $status.version }
Write-Host ("version: {0}" -f $version)
Write-Host ("available_actions: {0}" -f ($verbose.available_actions -join ', '))
$hasTiles = if ($verbose.PSObject.Properties.Name -contains 'has_tiles') { $verbose.has_tiles } else { 'n/a' }
Write-Host ("has_tiles: {0}  tileset_last_modified: {1}" -f $hasTiles, $verbose.tileset_last_modified)
foreach ($action in @('trace_attributes', 'status')) {
    if ($verbose.available_actions -notcontains $action) { Fail "/status does not list the $action action" }
}
if (-not ($verbose.PSObject.Properties.Name -contains 'has_tiles')) {
    # Older builds omit it; the trace_attributes check below proves the tiles.
    Write-Host 'note: verbose /status has no has_tiles field; relying on the trace check'
} elseif (-not $verbose.has_tiles) {
    Fail '/status reports has_tiles=false; the tile extract did not load'
}

Write-Host ''
Write-Step "warm-up ($Warmup requests)"
for ($i = 0; $i -lt $Warmup; $i++) {
    if ($null -eq (Invoke-TimedPost)) { Fail 'POST /trace_attributes failed' 3 }
}

Write-Host ''
Write-Step 'validating response'
$responseRaw = Invoke-Service -Path '/trace_attributes' -Body $requestBytes
if (-not $responseRaw) { Fail 'POST /trace_attributes returned no body' 1 }
$tmpResponse = Join-Path ([System.IO.Path]::GetTempPath()) "whereabouts-trace-$([guid]::NewGuid().ToString('N')).json"
try {
    [System.IO.File]::WriteAllText($tmpResponse, $responseRaw, [System.Text.UTF8Encoding]::new($false))
    if (Get-Command python -ErrorAction SilentlyContinue) {
        & python -I $validator $tmpResponse
        if ($LASTEXITCODE -ne 0) { Fail 'response validation failed' 1 }
    } else {
        Write-Warning 'python not found; doing minimal property checks'
        $parsed = $responseRaw | ConvertFrom-Json
        if (-not $parsed.shape) { Fail 'response has no shape' }
        if (-not $parsed.edges) { Fail 'response has no edges' }
        if (-not $parsed.matched_points) { Fail 'response has no matched_points' }
        if (-not ($parsed.edges | Where-Object { $_.names -contains 'A96' })) { Fail 'edges do not include A96 near Elgin' }
        Write-Host ("edges: {0}, matched_points: {1}, confidence: {2}" -f $parsed.edges.Count, $parsed.matched_points.Count, $parsed.confidence_score)
    }
} finally {
    Remove-Item -LiteralPath $tmpResponse -Force -ErrorAction SilentlyContinue
}

Write-Host ''
Write-Step "latency ($Samples samples, warm cache)"
$times = [System.Collections.Generic.List[double]]::new()
for ($i = 0; $i -lt $Samples; $i++) {
    $ms = Invoke-TimedPost
    if ($null -eq $ms) { Fail "request $($i + 1) failed" 3 }
    $times.Add($ms)
}
$sorted = @($times | Sort-Object)
if ($sorted.Count % 2 -eq 1) {
    $median = $sorted[[int][math]::Floor($sorted.Count / 2)]
} else {
    $half = [int]($sorted.Count / 2)
    $median = ($sorted[$half - 1] + $sorted[$half]) / 2
}
$p95Index = [math]::Min($sorted.Count - 1, [int][math]::Round(0.95 * ($sorted.Count - 1)))
Write-Host ("min={0:F1} ms  median={1:F1} ms  p95={2:F1} ms  max={3:F1} ms" -f $sorted[0], $median, $sorted[$p95Index], $sorted[-1])
$latencyOk = $median -le $MaxMs
$p95Text = if ($sorted[$p95Index] -le $MaxMs) { 'OK' } else { 'OVER' }
Write-Host ("budget={0} ms  median={1}  p95={2}" -f $MaxMs, $(if ($latencyOk) { 'OK' } else { 'OVER' }), $p95Text)

Write-Host ''
Write-Step 'memory'
$memoryOk = $true
if ($useDocker) {
    $statsResult = Invoke-WhereaboutsDocker $dockerHost 'stats' '--no-stream' '--format' '{{.MemUsage}}' $Container -AllowFailure -Quiet
    $stats = ($statsResult.Output -join '').Trim()
    if ($statsResult.ExitCode -eq 0 -and $stats) {
        $used = ($stats -split '/')[0].Trim()
        Write-Host "docker stats ${Container}: $stats"
        $value = [double]($used -replace '[^0-9\.].*$', '')
        $rssMb = switch -Regex ($used) {
            'GiB$|GB$' { [int]($value * 1024) }
            'MiB$|MB$' { [int]$value }
            'KiB$|kB$' { [int]($value / 1024) }
            default { $null }
        }
        if ($null -eq $rssMb) {
            Write-Warning "could not parse memory usage '$used'"
        } elseif ($rssMb -ge $MemoryLimitMb) {
            Write-Warning "RSS ${rssMb} MB is at or above the ${MemoryLimitMb} MB phase 0 budget"
            $memoryOk = $false
        } else {
            Write-Host "RSS ${rssMb} MB is within the ${MemoryLimitMb} MB budget"
        }
    } else {
        Write-Warning 'could not read docker stats'
    }
} else {
    Write-Host '(container memory check needs -Container; run docker stats on HAOS)'
}

if ($useDocker) { $http = $null }
else { $http.Dispose() }

Write-Host ''
if ($latencyOk -and $memoryOk) {
    Write-Host 'RESULT: pass'
    exit 0
}
if ($Strict) { Fail 'latency or memory budget exceeded (-Strict)' 2 }
Write-Host 'RESULT: pass with warnings (budget exceeded; not a failure without -Strict)'
Write-Host 'Note: 150 ms and 1.2 GB are HAOS-host targets; Docker Desktop timings are not comparable.'
exit 0
