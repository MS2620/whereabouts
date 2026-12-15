#Requires -Version 7.0
<#
.SYNOPSIS
  End-to-end test of the valhalla_gb add-on image on the asset builder PC.

.DESCRIPTION
  Builds the image in addons/valhalla_gb, builds a real (but tiny) Valhalla
  extract from a synthetic 19-node A96 PBF, starts the add-on exactly as HAOS
  would (read-only /share, no published ports) and then checks:

    * image build succeeds and the base image layout is intact
    * run.sh generates and validates /data/valhalla.json
    * a missing tiles_tar and a truncated tar are rejected with a clear error
    * /share is genuinely read-only from inside the container and the add-on
      never tries to write to it
    * /status reports the tiles as loaded (verbose POST)
    * the stock tools/smoke/trace_attributes_request.json matches the A96
      fixture and validates with tools/validate_trace_response.py
    * docker stats RSS stays under the phase 0 budget
    * the container keeps running after the requests (no crash/exit)

  Nothing here talks to Home Assistant, publishes a host port or downloads
  OSM data.  The image is built locally; containers use unique names and are
  removed afterwards.

  Requires Python 3 on the Windows PATH (or -Python), because
  make_test_extract.py and validate_trace_response.py are Python.  Docker may
  live in WSL2; tools/DockerHost.ps1 resolves it automatically.

.PARAMETER WorkDir
  Scratch directory for the PBF, tiles and test share.  Default:
  %TEMP%\whereabouts-valhalla-e2e.  Deleted afterwards unless -KeepWorkDir.

.PARAMETER Image
  Local image tag to build/use (default whereabouts-valhalla-gb:test).

.PARAMETER Python
  Python interpreter to run the helper scripts (default: python).

.EXAMPLE
  pwsh -File tools/test_container.ps1

.EXAMPLE
  pwsh -File tools/test_container.ps1 -WorkDir D:\tmp\rt-e2e -KeepWorkDir

.INPUTS
  None.

.OUTPUTS
  Pass/fail lines and a final summary.  Exit 0 on success, 1 on a failed check,
  3 when Docker/Python is unavailable.
#>
[CmdletBinding()]
param(
    [string]$WorkDir = '',
    [string]$Image = 'whereabouts-valhalla-gb:test',
    [string]$BaseImage = 'ghcr.io/valhalla/valhalla-scripted:3.9.3',
    [string]$Python = 'python',
    [int]$Samples = 5,
    [int]$MaxMs = 150,
    [int]$MemoryLimitMb = 1200,
    [ValidateSet('auto', 'windows', 'wsl')]
    [string]$DockerMode = 'auto',
    [string]$WslDistro = '',
    [switch]$KeepWorkDir,
    [switch]$SkipImageBuild
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

. (Join-Path $PSScriptRoot 'DockerHost.ps1')

$Failures = [System.Collections.Generic.List[string]]::new()

function Write-Step([string]$Message) { Write-Host "==> $Message" -ForegroundColor Cyan }
function Write-Note([string]$Message) { Write-Host "    $Message" }
function Write-Pass([string]$Message) { Write-Host "  ok    $Message" -ForegroundColor Green }
function Write-Fail([string]$Message) {
    $Failures.Add($Message)
    Write-Host "  FAIL  $Message" -ForegroundColor Red
}
function Test-Check([bool]$Condition, [string]$Message) {
    if ($Condition) { Write-Pass $Message } else { Write-Fail $Message }
    return $Condition
}
function Stop-WithUsage([string]$Message) {
    Write-Host "ERROR: $Message" -ForegroundColor Red
    exit 3
}

$repo = Split-Path -Parent $PSScriptRoot
$addon = Join-Path $repo 'addons/valhalla_gb'
$requestFile = Join-Path $PSScriptRoot 'smoke/trace_attributes_request.json'
$validator = Join-Path $PSScriptRoot 'validate_trace_response.py'
$generator = Join-Path $PSScriptRoot 'smoke/make_test_extract.py'

foreach ($path in @($addon, $requestFile, $validator, $generator)) {
    if (-not (Test-Path -LiteralPath $path)) { Stop-WithUsage "required path missing: $path" }
}

$pythonExe = Get-Command $Python -CommandType Application -ErrorAction SilentlyContinue |
    Select-Object -First 1
if (-not $pythonExe) { Stop-WithUsage "python not found ('$Python'); install Python 3 or pass -Python C:\Python3\python.exe" }
$Python = $pythonExe.Source

if (-not $WorkDir) { $WorkDir = Join-Path ([System.IO.Path]::GetTempPath()) 'whereabouts-valhalla-e2e' }
$WorkDir = [System.IO.Path]::GetFullPath($WorkDir)
$shareDir = Join-Path $WorkDir 'share'
$shareValhalla = Join-Path $shareDir 'valhalla'
$buildDir = Join-Path $WorkDir 'extract'
$dataDir = Join-Path $WorkDir 'data'

$dockerHost = Get-WhereaboutsDockerHost -Mode $DockerMode -Distro $WslDistro
if (-not $dockerHost) { Stop-WithUsage 'Docker is not usable on this PC.' }

$plannedContainers = @()
function Remove-TestContainers {
    foreach ($name in $plannedContainers) {
        Invoke-WhereaboutsDocker $dockerHost 'rm' '-f' $name -AllowFailure -Quiet | Out-Null
    }
}
try {
    # ---- 0. environment ----------------------------------------------------
    Write-Step 'Environment'
    Write-Note "docker : $($dockerHost.ServerVersion) via $($dockerHost.Description)"
    Write-Note "python : $Python"
    Write-Note "work   : $WorkDir"
    $projectDir = ConvertTo-WhereaboutsWslPath -DockerHost $dockerHost -Path $repo
    $shareMount = ConvertTo-WhereaboutsWslPath -DockerHost $dockerHost -Path $shareDir
    Write-Note "share  : $shareMount (mounted read-only)"

    if (Test-Path -LiteralPath $WorkDir) { Remove-Item -LiteralPath $WorkDir -Recurse -Force }
    foreach ($dir in @($shareValhalla, $buildDir, $dataDir)) {
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
    }

    # ---- 1. image ----------------------------------------------------------
    Write-Step 'Image build'
    if ($SkipImageBuild) {
        $exists = Invoke-WhereaboutsDocker $dockerHost 'image' 'inspect' $Image -AllowFailure -Quiet
        if ($exists.ExitCode -ne 0) { Stop-WithUsage "-SkipImageBuild was given but $Image does not exist" }
        Write-Note "reusing $Image"
    } else {
        $buildContext = ConvertTo-WhereaboutsWslPath -DockerHost $dockerHost -Path $addon
        $result = Invoke-WhereaboutsDocker $dockerHost 'build' '-t' $Image $buildContext -AllowFailure
        foreach ($line in @($result.Output | Select-Object -Last 12)) { Write-Note $line }
        if (-not (Test-Check ($result.ExitCode -eq 0) "docker build -t $Image")) {
            Write-Host "`n$($Failures.Count) check(s) failed" -ForegroundColor Red
            exit 1
        }
    }
    $inspect = Invoke-WhereaboutsDocker $dockerHost 'image' 'inspect' $Image '--format' '{{json .Config.Entrypoint}} {{.Config.WorkingDir}}' -AllowFailure
    $entry = ($inspect.Output -join ' ').Trim()
    Test-Check ($entry -match 'run\.sh') "entrypoint is the add-on run.sh ($entry)" | Out-Null
    $baseCheck = Invoke-WhereaboutsDocker $dockerHost 'image' 'inspect' $Image '--format' '{{json .Config.Healthcheck}}' -AllowFailure
    Test-Check ((($baseCheck.Output -join '') -match '/status')) 'image HEALTHCHECK probes /status' | Out-Null

    # ---- 2. synthetic extract ---------------------------------------------
    Write-Step 'Synthetic extract (19-node A96 near Elgin)'
    $pbf = Join-Path $buildDir 'elgin-a96.osm.pbf'
    & $Python -I $generator $pbf --geojson (Join-Path $buildDir 'elgin-a96.geojson') | Out-Null
    if (-not (Test-Check ($LASTEXITCODE -eq 0 -and (Test-Path -LiteralPath $pbf)) 'make_test_extract.py wrote the PBF')) {
        Write-Host "`n$($Failures.Count) check(s) failed" -ForegroundColor Red
        exit 1
    }
    $buildMount = ConvertTo-WhereaboutsWslPath -DockerHost $dockerHost -Path $buildDir
    $build = Invoke-WhereaboutsDocker $dockerHost 'run' '--rm' `
        '-v' "${buildMount}:/custom_files" `
        '-e' 'use_tiles_ignore_pbf=False' `
        '-e' 'build_tar=True' '-e' 'serve_tiles=False' `
        '-e' 'build_elevation=False' '-e' 'build_admins=False' '-e' 'build_time_zones=False' `
        '-e' 'use_default_speeds_config=False' `
        $BaseImage -AllowFailure
    $logTail = @($build.Output | Select-Object -Last 5)
    foreach ($line in $logTail) { Write-Note $line }
    $tarSource = Join-Path $buildDir 'valhalla_tiles.tar'
    if (-not (Test-Check ($build.ExitCode -eq 0 -and (Test-Path -LiteralPath $tarSource)) 'valhalla_build_tiles produced valhalla_tiles.tar')) {
        Write-Host "`n$($Failures.Count) check(s) failed" -ForegroundColor Red
        exit 1
    }
    $first = [System.Text.Encoding]::ASCII.GetString(
        [System.IO.File]::ReadAllBytes($tarSource)[0..9])
    Test-Check ($first -eq 'index.bin') "tar's first entry is index.bin ('$first')" | Out-Null

    # run.sh refuses extracts below 1 MiB (a real GB extract is 5-7 GiB).  A
    # tar is a sequence of 512-byte blocks terminated by zero blocks, so
    # extending the synthetic tar with zeros keeps it a valid archive while
    # satisfying the size guard.
    $tarSize = (Get-Item -LiteralPath $tarSource).Length
    $padded = Join-Path $shareValhalla 'valhalla_tiles.tar'
    Copy-Item -LiteralPath $tarSource -Destination $padded -Force
    if ($tarSize -lt 1MB) {
        $stream = [System.IO.File]::Open($padded, 'Append', 'Write')
        try { $stream.SetLength(1MB + 4096) } finally { $stream.Dispose() }
        Write-Note ("padded {0:N0} byte synthetic tar to 1 MiB+ for the size guard" -f $tarSize)
    }
    $paddedSize = (Get-Item -LiteralPath $padded).Length
    Test-Check ($paddedSize -ge 1MB) ("extract is {0:N0} bytes (>= 1 MiB guard)" -f $paddedSize) | Out-Null

    # ---- 3. negative checks (fail fast, clear errors) ----------------------
    Write-Step 'Startup guards'
    $noTarName = New-WhereaboutsContainerName 'rt-valhalla-notar'
    $plannedContainers += $noTarName
    $emptyShare = Join-Path $WorkDir 'empty-share'
    New-Item -ItemType Directory -Path $emptyShare -Force | Out-Null
    $emptyMount = ConvertTo-WhereaboutsWslPath -DockerHost $dockerHost -Path $emptyShare
    $missing = Invoke-WhereaboutsDocker $dockerHost 'run' '--rm' '--name' $noTarName `
        '-v' "${emptyMount}:/share:ro" $Image -AllowFailure
    $missingText = ($missing.Output -join "`n")
    Test-Check ($missing.ExitCode -ne 0) 'a missing tiles_tar makes the container exit non-zero' | Out-Null
    Test-Check ($missingText -match 'tiles_tar not found') 'the error names the missing tiles_tar' | Out-Null

    if ($paddedSize -ge 1MB) {
        $truncatedShare = Join-Path $WorkDir 'truncated-share'
        New-Item -ItemType Directory -Path (Join-Path $truncatedShare 'valhalla') -Force | Out-Null
        $truncated = Join-Path $truncatedShare 'valhalla/valhalla_tiles.tar'
        $bytes = [System.IO.File]::ReadAllBytes($padded)
        $size = 4096
        [System.IO.File]::WriteAllBytes($truncated, $bytes[0..($size - 1)])
        $truncMount = ConvertTo-WhereaboutsWslPath -DockerHost $dockerHost -Path $truncatedShare
        $truncName = New-WhereaboutsContainerName 'rt-valhalla-trunc'
        $plannedContainers += $truncName
        $short = Invoke-WhereaboutsDocker $dockerHost 'run' '--rm' '--name' $truncName `
            '-v' "${truncMount}:/share:ro" $Image -AllowFailure
        $shortText = ($short.Output -join "`n")
        Test-Check ($short.ExitCode -ne 0) 'a 4 KiB tiles_tar makes the container exit non-zero' | Out-Null
        Test-Check ($shortText -match 'truncated or wrong file') 'the error calls the tar truncated or wrong' | Out-Null
    }

    # HAOS passes the add-on options as /data/options.json.  Malformed or
    # out-of-range options must stop the container, not start it with the wrong
    # tile path or cache budget.
    $badOptions = @{
        'unparseable options.json' = '{not json'
        'server_threads out of range' = '{"tiles_tar":"/share/valhalla/valhalla_tiles.tar","server_threads":9,"max_cache_size_mb":512}'
        'relative tiles_tar' = '{"tiles_tar":"relative/tiles.tar","server_threads":2,"max_cache_size_mb":512}'
    }
    $expectedErrors = @{
        'unparseable options.json' = 'cannot parse'
        'server_threads out of range' = 'server_threads must be between 1 and 4'
        'relative tiles_tar' = 'must be an absolute container path'
    }
    foreach ($label in $badOptions.Keys) {
        $dataDirName = Join-Path $WorkDir ("options-" + ($label -replace '[^a-z0-9]+', '-'))
        New-Item -ItemType Directory -Path $dataDirName -Force | Out-Null
        [System.IO.File]::WriteAllText((Join-Path $dataDirName 'options.json'), $badOptions[$label])
        $dataMount = ConvertTo-WhereaboutsWslPath -DockerHost $dockerHost -Path $dataDirName
        $optName = New-WhereaboutsContainerName 'rt-valhalla-opt'
        $plannedContainers += $optName
        $opt = Invoke-WhereaboutsDocker $dockerHost 'run' '--rm' '--name' $optName `
            '-v' "${shareMount}:/share:ro" '-v' "${dataMount}:/data" '-e' 'DATA_DIR=/data' $Image -AllowFailure
        $optText = ($opt.Output -join "`n")
        Test-Check ($opt.ExitCode -ne 0) "$label stops the container" | Out-Null
        Test-Check ($optText -match [regex]::Escape($expectedErrors[$label])) `
            "$label reports '$($expectedErrors[$label])'" | Out-Null
    }

    # ---- 4. start as HAOS would -------------------------------------------
    Write-Step 'Start the add-on (read-only /share, no published ports)'
    $name = New-WhereaboutsContainerName 'rt-valhalla-e2e'
    $plannedContainers += $name
    $dataDirContainer = '/data'
    # --read-only + tmpfs /data mirrors the Supervisor's read-only root
    # filesystem; /share is bind-mounted read-only, as config.yaml declares.
    $run = Invoke-WhereaboutsDocker $dockerHost 'run' '-d' '--name' $name `
        '-v' "${shareMount}:/share:ro" `
        '--read-only' '--tmpfs' $dataDirContainer '-e' "DATA_DIR=$dataDirContainer" `
        '--tmpfs' '/tmp' $Image -AllowFailure
    if (-not (Test-Check ($run.ExitCode -eq 0) "container $name started")) {
        Write-Host (($run.Output -join "`n")) -ForegroundColor Red
        Write-Host "`n$($Failures.Count) check(s) failed" -ForegroundColor Red
        exit 1
    }
    $containerId = ($run.Output | Where-Object { $_ -match '^[0-9a-f]{12,}$' } | Select-Object -First 1)

    $deadline = (Get-Date).AddSeconds(60)
    $state = ''
    while ((Get-Date) -lt $deadline) {
        $stateResult = Invoke-WhereaboutsDocker $dockerHost 'inspect' $name '--format' '{{.State.Status}} {{.State.ExitCode}}' -AllowFailure -Quiet
        $state = ($stateResult.Output -join ' ').Trim()
        $health = (Invoke-WhereaboutsDocker $dockerHost 'inspect' $name '--format' '{{if .State.Health}}{{.State.Health.Status}}{{end}}' -AllowFailure -Quiet).Output -join ''
        if ($state -like 'exited*' -or $health.Trim() -eq 'healthy') { break }
        Start-Sleep -Seconds 2
    }
    Write-Note "state: $state"
    $logs = Invoke-WhereaboutsDocker $dockerHost 'logs' $name -AllowFailure -Quiet
    $logText = $logs.Output -join "`n"
    foreach ($line in @($logs.Output | Select-Object -Last 12)) { Write-Note $line }
    Test-Check ($state -like 'running*') 'container is still running after startup' | Out-Null
    Test-Check ($logText -match 'runtime config validated') 'run.sh validated the generated valhalla.json' | Out-Null
    Test-Check ($logText -match 'tiles_tar mount is read-only') 'run.sh detected the read-only /share mount' | Out-Null
    Test-Check ($logText -match 'no tile building is performed') 'run.sh states it does not build tiles' | Out-Null

    # ---- 5. read-only /share and no writes --------------------------------
    Write-Step 'Read-only /share'
    $probe = Invoke-WhereaboutsDocker $dockerHost 'exec' $name 'sh' '-c' `
        'touch /share/valhalla/.__write_probe 2>/dev/null; echo rc=$?' -AllowFailure -Quiet
    Test-Check (((($probe.Output -join ' ') -match 'rc=[1-9]'))) '/share rejects writes from inside the container' | Out-Null
    Test-Check (-not (Test-Path -LiteralPath (Join-Path $shareValhalla '.__write_probe'))) 'no write probe file appeared on the host share' | Out-Null
    $before = @(Get-ChildItem -LiteralPath $shareDir -Recurse -Force | ForEach-Object {
            $length = if ($_.PSIsContainer) { -1 } else { $_.Length }
            "$($_.FullName)|$($_.LastWriteTimeUtc.Ticks)|$length"
        })

    # ---- 6. status + trace_attributes --------------------------------------
    Write-Step 'Status and map matching (curl inside the container)'
    $status = Invoke-WhereaboutsDocker $dockerHost 'exec' $name 'curl' '-sS' '--max-time' '10' `
        '-X' 'POST' '-H' 'Content-Type: application/json' '--data-binary' '{"verbose":true}' `
        'http://127.0.0.1:8002/status' -AllowFailure -Quiet
    $statusText = ($status.Output -join "`n")
    if (Test-Check ($status.ExitCode -eq 0 -and $statusText.Trim()) 'POST verbose /status answered') {
        $statusJson = $null
        try { $statusJson = $statusText | ConvertFrom-Json } catch { }
        if (Test-Check ($null -ne $statusJson) 'status is JSON') {
            Test-Check ($statusJson.PSObject.Properties.Name -contains 'has_tiles') 'status reports has_tiles' | Out-Null
            Test-Check ([bool]$statusJson.has_tiles) 'status reports has_tiles=true' | Out-Null
            Test-Check ($statusJson.available_actions -contains 'trace_attributes') 'status lists trace_attributes' | Out-Null
            Test-Check ($statusJson.available_actions -contains 'status') 'status lists status' | Out-Null
        }
    }

    $requestBytes = [System.IO.File]::ReadAllBytes($requestFile)
    $requestText = [System.Text.Encoding]::UTF8.GetString($requestBytes)
    $trace = Invoke-WhereaboutsDocker $dockerHost 'exec' '-i' $name 'curl' '-sS' '--max-time' '10' `
        '-X' 'POST' '-H' 'Content-Type: application/json' '--data-binary' '@-' `
        'http://127.0.0.1:8002/trace_attributes' -StdinText $requestText -AllowFailure -Quiet
    $traceText = ($trace.Output -join "`n")
    if (Test-Check ($trace.ExitCode -eq 0 -and $traceText.Trim()) 'POST /trace_attributes answered') {
        $tmpResponse = Join-Path ([System.IO.Path]::GetTempPath()) "whereabouts-e2e-$([guid]::NewGuid().ToString('N')).json"
        try {
            [System.IO.File]::WriteAllText($tmpResponse, $traceText, [System.Text.UTF8Encoding]::new($false))
            & $Python -I $validator $tmpResponse
            Test-Check ($LASTEXITCODE -eq 0) 'validate_trace_response.py accepted the response' | Out-Null
        } finally {
            Remove-Item -LiteralPath $tmpResponse -Force -ErrorAction SilentlyContinue
        }
    }

    # ---- 7. latency and memory --------------------------------------------
    Write-Step "Warm latency ($Samples samples) and memory"
    for ($i = 0; $i -lt 2; $i++) {
        Invoke-WhereaboutsDocker $dockerHost 'exec' '-i' $name 'curl' '-sS' '--max-time' '10' `
            '-X' 'POST' '-H' 'Content-Type: application/json' '--data-binary' '@-' `
            'http://127.0.0.1:8002/trace_attributes' -StdinText $requestText -AllowFailure -Quiet | Out-Null
    }
    $times = @()
    for ($i = 0; $i -lt $Samples; $i++) {
        $watch = [System.Diagnostics.Stopwatch]::StartNew()
        $run = Invoke-WhereaboutsDocker $dockerHost 'exec' '-i' $name 'curl' '-sS' '--max-time' '10' `
            '-X' 'POST' '-H' 'Content-Type: application/json' '--data-binary' '@-' `
            '-o' '/dev/null' '-w' '%{time_total}' `
            'http://127.0.0.1:8002/trace_attributes' -StdinText $requestText -AllowFailure -Quiet
        $watch.Stop()
        $seconds = 0.0
        if ([double]::TryParse((($run.Output -join '') -replace "`0", '').Trim(), [ref]$seconds)) {
            $times += $seconds * 1000.0
        }
    }
    if ($times.Count -ge 1) {
        $sorted = @($times | Sort-Object)
        $median = $sorted[[int][math]::Floor($sorted.Count / 2)]
        Write-Note ("min={0:F1} ms  median={1:F1} ms  max={2:F1} ms" -f $sorted[0], $median, $sorted[-1])
        if ($median -gt $MaxMs) {
            # Docker Desktop on a desktop CPU is not the HAOS target, so this
            # is a note rather than a failure (same policy as the smoke test).
            Write-Note "median is above the ${MaxMs} ms HAOS target; not a failure on desktop Docker"
        }
    } else {
        Write-Note 'no usable latency samples (curl timing parse failed); skipping'
    }

    $stats = Invoke-WhereaboutsDocker $dockerHost 'stats' '--no-stream' '--format' '{{.MemUsage}}' $name -AllowFailure -Quiet
    $usage = ($stats.Output -join '').Trim()
    Write-Note "docker stats: $usage"
    if ($usage -match '^([0-9.]+)\s*(KiB|MiB|GiB|kB|MB|GB)\s*/') {
        $value = [double]$Matches[1]
        $rssMb = switch ($Matches[2]) {
            'GiB' { $value * 1024 } 'GB' { $value * 1024 }
            'MiB' { $value } 'MB' { $value }
            default { $value / 1024 }
        }
        Test-Check ($rssMb -lt $MemoryLimitMb) ("RSS {0:F0} MB is below the {1} MB budget" -f $rssMb, $MemoryLimitMb) | Out-Null
    } else {
        Write-Note 'could not parse docker stats; skipping the RSS check'
    }

    # ---- 8. still healthy, share untouched --------------------------------
    Write-Step 'Stability'
    $finalState = (Invoke-WhereaboutsDocker $dockerHost 'inspect' $name '--format' '{{.State.Status}} {{.State.ExitCode}}' -AllowFailure -Quiet).Output -join ' '
    Test-Check ($finalState.Trim() -like 'running*') "container still running after the requests ($($finalState.Trim()))" | Out-Null
    $health = ((Invoke-WhereaboutsDocker $dockerHost 'inspect' $name '--format' '{{if .State.Health}}{{.State.Health.Status}}{{end}}' -AllowFailure -Quiet).Output -join '').Trim()
    Test-Check ($health -eq 'healthy') "docker health is '$health'" | Out-Null
    $after = @(Get-ChildItem -LiteralPath $shareDir -Recurse -Force | ForEach-Object {
            $length = if ($_.PSIsContainer) { -1 } else { $_.Length }
            "$($_.FullName)|$($_.LastWriteTimeUtc.Ticks)|$length"
        })
    Test-Check ((($before -join "`n") -eq ($after -join "`n"))) 'nothing under the share directory changed' | Out-Null
}
finally {
    Write-Step 'Cleanup'
    Remove-TestContainers
    if (-not $KeepWorkDir -and (Test-Path -LiteralPath $WorkDir)) {
        try { Remove-Item -LiteralPath $WorkDir -Recurse -Force }
        catch { Write-Note "could not remove ${WorkDir}: $($_.Exception.Message)" }
    } elseif ($KeepWorkDir) {
        Write-Note "kept $WorkDir (-KeepWorkDir)"
    }
    Write-Note 'test containers removed'
    Write-Note "image $Image kept (docker image rm $Image to remove it)"
}

Write-Host ''
if ($Failures.Count) {
    Write-Host "$($Failures.Count) check(s) failed:" -ForegroundColor Red
    foreach ($failure in $Failures) { Write-Host "  - $failure" -ForegroundColor Red }
    exit 1
}
Write-Host 'RESULT: pass' -ForegroundColor Green
exit 0
