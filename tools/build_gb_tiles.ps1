#Requires -Version 7.0
<#
.SYNOPSIS
  Builds valhalla_tiles.tar for Great Britain on the asset builder PC.

.DESCRIPTION
  Phase 0 of the Whereabouts plan: parse Geofabrik's great-britain-latest.osm.pbf
  (~2.2 GB) once on a desktop PC (16 GB+ RAM) with Docker Desktop, produce
  ~5-7 GB valhalla_tiles.tar, and never build tiles on the 8 GB HAOS host.

  The script downloads the PBF with its Geofabrik MD5, runs the pinned
  ghcr.io/valhalla/valhalla-scripted image against that local PBF, then verifies
  the produced archive (index.bin first entry, plausible size, SHA-256).

.PARAMETER WorkDir
  Directory where the PBF, tiles and valhalla.json live. Mounted as
  /custom_files in the build container.

.PARAMETER PbfPath
  Reuse an already downloaded PBF instead of downloading one.

.PARAMETER Force
  Rebuild even if valhalla_tiles.tar already exists (force_rebuild=True).

.PARAMETER SkipPbf
  Run Docker against whatever PBF is already in the work dir; implies no
  download and no checksum check.

.PARAMETER KeepPbf
  Keep the downloaded PBF after a successful build (deleted by default to save
  ~2.2 GB).

.PARAMETER ServerThreads
  Bound the build concurrency (passed as server_threads, which the entrypoint
  uses for mjolnir.concurrency). 0 (default) keeps the image default of all
  CPUs. Set a lower value on a memory-constrained WSL2 VM to keep peak RAM
  below the VM limit and avoid an OOM kill.

.PARAMETER DockerMode
  auto (default), windows or wsl.  This PC runs Docker only inside WSL2, so
  auto is normally right: it uses docker.exe when it answers and otherwise the
  docker CLI inside WSL.  windows forces the Windows CLI, wsl forces WSL.

.PARAMETER WslDistro
  WSL distribution to use for docker and path translation (default: the first
  distribution whose docker engine answers, usually the WSL default distro).

.EXAMPLE
  pwsh -File tools/build_gb_tiles.ps1 -WorkDir C:\valhalla-gb-build

.EXAMPLE
  pwsh -File tools/build_gb_tiles.ps1 -WorkDir D:\valhalla-gb-build -WslDistro Ubuntu
#>
[CmdletBinding()]
param(
    [string]$WorkDir = 'C:\valhalla-gb-build',
    [string]$PbfPath = '',
    [string]$Image = 'ghcr.io/valhalla/valhalla-scripted:3.9.3',
    [string]$PbfUrl = 'https://download.geofabrik.de/europe/great-britain-latest.osm.pbf',
    [int]$MinFreeGb = 40,
    [int]$ServerThreads = 0,
    [ValidateSet('auto', 'windows', 'wsl')]
    [string]$DockerMode = 'auto',
    [string]$WslDistro = '',
    [switch]$Force,
    [switch]$SkipPbf,
    [switch]$KeepPbf,
    [switch]$SkipChecksum
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

. (Join-Path $PSScriptRoot 'DockerHost.ps1')

$PbfName  = 'great-britain-latest.osm.pbf'
$TarName  = 'valhalla_tiles.tar'
$MinTarBytes = 1GB
$MaxTarBytes = 12GB

function Write-Step([string]$Message) { Write-Host "==> $Message" -ForegroundColor Cyan }
function Write-Note([string]$Message) { Write-Host "    $Message" }
function Write-Warn([string]$Message) { Write-Warning $Message }
function Fail([string]$Message) {
    Write-Host "ERROR: $Message" -ForegroundColor Red
    exit 1
}

function Test-Docker {
    # Returns the docker host descriptor used for every later command.  On this
    # PC Docker only exists inside WSL, so "docker not on PATH" is not an
    # error: Get-WhereaboutsDockerHost falls back to `wsl.exe -e docker`.
    $hostInfo = Get-WhereaboutsDockerHost -Mode $DockerMode -Distro $WslDistro
    if (-not $hostInfo) {
        Fail 'No working Docker engine found. Start Docker Desktop (WSL2 backend) or the WSL distribution that runs dockerd; do not build tiles on Home Assistant OS.'
    }
    Write-Note "Docker engine $($hostInfo.ServerVersion) via $($hostInfo.Description)"
    return $hostInfo
}

function Test-FreeDisk([string]$Path) {
    $root = [System.IO.Path]::GetPathRoot((Resolve-Path -LiteralPath $Path).Path)
    if (-not $root) { return }
    $driveName = $root.TrimEnd('\').TrimEnd(':')
    $drive = Get-PSDrive -Name $driveName -ErrorAction SilentlyContinue
    if (-not $drive) { return }
    $freeGb = [math]::Round($drive.Free / 1GB, 1)
    Write-Note "Free disk on ${driveName}: $freeGb GB"
    if ($freeGb -lt $MinFreeGb) {
        Write-Warn "Only $freeGb GB free on ${driveName}:. A GB build needs roughly ${MinFreeGb} GB (PBF + build dir + 5-7 GB tar)."
    }
}

function Test-WslMemory([hashtable]$DockerHost) {
    # .wslconfig is the configured limit; the memory visible inside the
    # running distro is what the build actually gets.  Report both when they
    # disagree (WSL auto-memory, a different distro, or a stale config).
    $configuredGb = $null
    $wslConfig = Join-Path $env:USERPROFILE '.wslconfig'
    if (Test-Path -LiteralPath $wslConfig) {
        $text = Get-Content -LiteralPath $wslConfig -Raw
        $match = [regex]::Match($text, '(?im)^\s*memory\s*=\s*(\d+)\s*GB\s*$')
        if ($match.Success) {
            $configuredGb = [int]$match.Groups[1].Value
            Write-Note "WSL2 memory limit from .wslconfig: ${configuredGb} GB"
        } else {
            Write-Warn "No 'memory=' line in $wslConfig. Set memory=12GB (16 GB PC) or more, then 'wsl --shutdown'."
        }
    } else {
        Write-Warn "No $wslConfig found. Docker Desktop then gives WSL2 about half of system RAM; a GB build peaks at 10-16 GB. Copy tools/wslconfig.sample, set memory=12GB, run 'wsl --shutdown' and restart Docker Desktop."
    }

    $visibleGb = $null
    if ($DockerHost.Mode -eq 'wsl') {
        $visibleGb = Get-WhereaboutsWslMemoryGb -DockerHost $DockerHost
        if ($null -ne $visibleGb) {
            Write-Note "Memory visible inside WSL '$($DockerHost.Distro)': $visibleGb GB"
        }
    } elseif ($DockerHost.Mode -eq 'windows') {
        # Native docker.exe may still run against a WSL2 engine; the Windows
        # machine's physical RAM is the only number available here.
        $totalGb = [math]::Round((Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory / 1GB, 1)
        Write-Note "Physical RAM on this PC: $totalGb GB (native docker CLI)"
        $visibleGb = $totalGb
    }

    $effectiveGb = $visibleGb
    if ($null -eq $effectiveGb -and $null -ne $configuredGb) { $effectiveGb = $configuredGb }
    if ($null -eq $effectiveGb) { return }
    if ($effectiveGb -lt 10) {
        Write-Warn "The build would get about $effectiveGb GB; a Great Britain parse peaks at 10-16 GB. Raise memory in %USERPROFILE%\.wslconfig to 12GB (or more), run 'wsl --shutdown', restart Docker Desktop and retry; otherwise expect an OOM kill (exit code 137)."
    }
    if ($null -ne $visibleGb -and $null -ne $configuredGb -and
        $visibleGb -ne $configuredGb -and $visibleGb -lt $configuredGb) {
        Write-Warn "WSL reports $visibleGb GB although .wslconfig asks for ${configuredGb} GB; the running distro (or a different one) may need 'wsl --shutdown' to pick the change up."
    }
}

function Get-PbfFile {
    $target = Join-Path $WorkDir $PbfName
    if ($SkipPbf) {
        if (-not (Test-Path -LiteralPath $target)) {
            Fail "-SkipPbf was given but $target does not exist."
        }
        Write-Step "Using existing PBF (checksum skipped): $target"
        return $target
    }
    if ($PbfPath) {
        if (-not (Test-Path -LiteralPath $PbfPath)) { Fail "PBF not found: $PbfPath" }
        $resolved = (Resolve-Path -LiteralPath $PbfPath).Path
        if (-not $SkipChecksum -and -not (Test-PbfChecksum -File $resolved)) {
            Fail 'Supplied PBF does not match the Geofabrik MD5. Pass -SkipChecksum only for a file you verified yourself.'
        }
        if ((Split-Path -Parent $resolved) -ne $WorkDir) {
            # The container sees only $WorkDir under /custom_files.
            Write-Step "Copying supplied PBF into the work dir: $target"
            Write-Note 'About 2.2 GB; this keeps the container mount to one directory.'
            Copy-Item -LiteralPath $resolved -Destination $target -Force
            $resolved = $target
        }
        return $resolved
    }
    if ((Test-Path -LiteralPath $target) -and -not $Force) {
        if ($SkipChecksum) {
            Write-Step "Using existing PBF (checksum skipped): $target"
            return $target
        }
        Write-Step "Existing PBF found, verifying checksum: $target"
        if (Test-PbfChecksum -File $target) { return $target }
        Write-Warn 'Existing PBF failed verification; downloading a fresh copy.'
    }
    Write-Step "Downloading $PbfUrl"
    Write-Note '~2.2 GB; this can take a while. Press Ctrl+C to abort safely; a partial download is removed on retry.'
    $partial = "$target.part"
    & curl.exe --fail --location --retry 3 --retry-delay 5 --output $partial $PbfUrl
    if ($LASTEXITCODE -ne 0) {
        Remove-Item -LiteralPath $partial -Force -ErrorAction SilentlyContinue
        Fail 'PBF download failed. Check network access to download.geofabrik.de and retry.'
    }
    Move-Item -LiteralPath $partial -Destination $target -Force
    if (-not $SkipChecksum) {
        if (-not (Test-PbfChecksum -File $target)) {
            Fail 'Downloaded PBF does not match the Geofabrik MD5. Delete it and retry; do not build from an unverified PBF.'
        }
    }
    return $target
}

function Test-PbfChecksum([string]$File) {
    $md5Url = $PbfUrl + '.md5'
    try {
        $response = Invoke-WebRequest -Uri $md5Url -TimeoutSec 60
        # PowerShell 7 returns text/plain bodies as byte[]; decode explicitly.
        $raw = if ($response.Content -is [byte[]]) {
            [System.Text.Encoding]::UTF8.GetString($response.Content)
        } else {
            [string]$response.Content
        }
        $expectedLine = $raw.Trim()
    } catch {
        Write-Warn "Could not fetch $md5Url ($($_.Exception.Message))."
        return $false
    }
    $expected = ($expectedLine -split '\s+')[0].ToLowerInvariant()
    if ($expected -notmatch '^[0-9a-f]{32}$') {
        Write-Warn "Unexpected .md5 content: $expectedLine"
        return $false
    }
    Write-Note "Computing MD5 of $(Split-Path -Leaf $File) (takes about a minute)..."
    $actual = (Get-FileHash -LiteralPath $File -Algorithm MD5).Hash.ToLowerInvariant()
    if ($actual -ne $expected) {
        Write-Warn "MD5 mismatch: expected $expected, got $actual"
        return $false
    }
    Write-Note 'PBF MD5 matches Geofabrik.'
    return $true
}

function Invoke-Build {
    param([string]$PbfFile, [hashtable]$DockerHost)
    # A previous interrupted run can leave a container holding the name.
    Invoke-WhereaboutsDocker $DockerHost 'rm' '-f' 'whereabouts-gb-build' -AllowFailure -Quiet | Out-Null
    $tarPath = Join-Path $WorkDir $TarName
    if ((Test-Path -LiteralPath $tarPath) -and -not $Force) {
        Write-Step "$tarPath already exists; nothing to do (-Force rebuilds)."
        return $tarPath
    }
    Write-Step "Building tiles with $Image (10-25 minutes on a desktop CPU)"
    Write-Note 'Removing stale tiles/ from a previous run so the container performs a clean build.'
    $stale = @(
        (Join-Path $WorkDir 'valhalla_tiles'),
        (Join-Path $WorkDir 'valhalla.json'),
        (Join-Path $WorkDir 'admins.sqlite'),
        (Join-Path $WorkDir 'timezones.sqlite')
    )
    if ($Force) {
        # The upstream entrypoint only tars when the tar does not exist yet;
        # leaving the old one in place would silently keep stale tiles.
        $stale += $tarPath
    }
    foreach ($item in $stale) {
        if (Test-Path -LiteralPath $item) { Remove-Item -LiteralPath $item -Recurse -Force }
    }
    # The bind mount must be the path the Linux daemon sees.  In WSL mode that
    # is /mnt/<drive>/...; passing the Windows C:\ path makes dockerd reject
    # the volume with "invalid volume specification".
    $mountSource = ConvertTo-WhereaboutsWslPath -DockerHost $DockerHost -Path $WorkDir
    Write-Note "Container mount: $mountSource -> /custom_files"
    $dockerArgs = @(
        'run', '--rm',
        '--name', 'whereabouts-gb-build',
        '-v', "${mountSource}:/custom_files"
    )
    if ($ServerThreads -gt 0) {
        $dockerArgs += @('-e', "server_threads=$ServerThreads")
        Write-Note "Build concurrency bounded to $ServerThreads threads (server_threads)."
    }
    $dockerArgs += @(
        '-e', 'use_tiles_ignore_pbf=False',
        '-e', 'build_tar=True',
        '-e', 'serve_tiles=False',
        '-e', 'build_elevation=False',
        '-e', 'build_admins=True',
        '-e', 'build_time_zones=True',
        '-e', 'use_default_speeds_config=True',
        '-e', 'update_existing_config=True',
        '-e', 'tile_urls=',
        '-e', "force_rebuild=$($Force.ToString().ToLowerInvariant())",
        $Image
    )
    # Stream the build log straight to the console: a 10-25 minute build must
    # not look hung, and its output is the only diagnostic if it is OOM-killed.
    $result = Invoke-WhereaboutsDocker $DockerHost @dockerArgs -AllowFailure
    foreach ($line in $result.Output) { Write-Host $line }
    $code = $result.ExitCode
    if ($code -eq 137) {
        Fail 'The build container was killed (exit 137), almost certainly the WSL2 OOM killer. Raise memory in %USERPROFILE%\.wslconfig to 12GB, run "wsl --shutdown", restart Docker Desktop and retry with -Force.'
    }
    if ($code -ne 0) {
        $tail = @($result.Output | Select-Object -Last 15) -join "`n"
        Fail "Docker build failed with exit code ${code}. Last output:`n$tail"
    }
    if (-not (Test-Path -LiteralPath $tarPath)) {
        Fail "Build finished but $tarPath is missing. Check that build_tar=True reached the container and inspect $WorkDir."
    }
    return $tarPath
}

function Assert-Tar([string]$TarPath) {
    $size = (Get-Item -LiteralPath $TarPath).Length
    Write-Step "Verifying $TarPath"
    Write-Note ("Size: {0:N0} bytes ({1:N2} GiB)" -f $size, ($size / 1GB))
    if ($size -lt $MinTarBytes) { Fail "valhalla_tiles.tar is only $size bytes; the build did not complete." }
    if ($size -gt $MaxTarBytes) { Write-Warn "valhalla_tiles.tar is larger than the expected 5-7 GiB; did you build more than Great Britain?" }
    $stream = [System.IO.File]::OpenRead($TarPath)
    try {
        $buffer = New-Object byte[] 100
        $read = $stream.Read($buffer, 0, $buffer.Length)
        $first = [System.Text.Encoding]::ASCII.GetString($buffer, 0, $read).Trim([char]0)
    } finally {
        $stream.Dispose()
    }
    if ($first -ne 'index.bin') {
        Write-Warn "The first tar entry is '$first' instead of 'index.bin'. Valhalla can fall back to scanning tile names, but startup will be slower; re-run the build if this is unexpected."
    } else {
        Write-Note 'Tile index (index.bin) is present as the first entry.'
    }
    Write-Step 'Computing SHA-256 (5-7 GB, about a minute)'
    $hash = (Get-FileHash -LiteralPath $TarPath -Algorithm SHA256).Hash.ToLowerInvariant()
    $shaFile = "$TarPath.sha256"
    "$hash  $TarName" | Set-Content -LiteralPath $shaFile -Encoding ascii -NoNewline
    Add-Content -LiteralPath $shaFile -Value "`n" -NoNewline
    Write-Note "SHA-256: $hash"
    Write-Note "Checksum file: $shaFile (pwsh: Get-FileHash; HAOS: sha256sum -c)"
}

# ---- main -------------------------------------------------------------------
Write-Step 'Whereabouts phase 0: Great Britain Valhalla tile build'
if (-not (Test-Path -LiteralPath $WorkDir)) {
    New-Item -ItemType Directory -Path $WorkDir -Force | Out-Null
}
$WorkDir = (Resolve-Path -LiteralPath $WorkDir).Path
$dockerHost = Test-Docker
Test-FreeDisk -Path $WorkDir
Test-WslMemory -DockerHost $dockerHost

$pbf = Get-PbfFile
$tar = Invoke-Build -PbfFile $pbf -DockerHost $dockerHost
Assert-Tar -TarPath $tar

if (-not $KeepPbf -and -not $PbfPath -and -not $SkipPbf) {
    $pbfTarget = Join-Path $WorkDir $PbfName
    if (Test-Path -LiteralPath $pbfTarget) {
        Remove-Item -LiteralPath $pbfTarget -Force
        Write-Note 'Removed the downloaded PBF (-KeepPbf keeps it).'
    }
}

Write-Host ''
Write-Step 'Done'
Write-Note "Copy to Home Assistant: /share/valhalla/$TarName (Samba share or SSH add-on)."
Write-Note "Copy $tar.sha256 as well and verify it after the copy: a truncated Samba copy is the usual cause of 'Tile extract contained no usable tiles'."
Write-Note 'Then start the valhalla_gb add-on and run tools/smoke_test_valhalla.sh on HAOS.'
