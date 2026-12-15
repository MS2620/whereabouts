#Requires -Version 7.0
<#
.SYNOPSIS
  Extracts gb.pmtiles from the Protomaps daily planet build for Whereabouts.

.DESCRIPTION
  Phase 0 of the Whereabouts plan: use the go-pmtiles CLI to carve Great Britain
  (bbox -8.7,49.8,2.1,60.9) out of the newest Protomaps daily build. The output
  (~1.8-2.5 GB) is a static file for the Phase 1+ whereabouts UI; the valhalla_gb
  add-on does not read it.

  The CLI release is pinned and SHA-256 verified. Downloads happen in a new,
  empty directory under the user temp folder and are never executed from the
  work dir.

.PARAMETER OutDir
  Where gb.pmtiles is written.

.PARAMETER Date
  Protomaps build date as YYYYMMDD. Default: newest of today and the previous
  7 days that responds to a HEAD request.

.PARAMETER Minzoom
  Optional minimum zoom cap (0 = archive minimum).

.PARAMETER Maxzoom
  Optional maximum zoom cap (0 = archive maximum). Useful with -DryRun to
  estimate the transfer size before committing to the full extraction.

.PARAMETER PmtilesVersion
  go-pmtiles release to use (default 1.31.2, the version validated with this
  script).

.PARAMETER ExpectedSha256
  SHA-256 of the Windows x86_64 zip. Defaults to the hash of 1.31.2.

.EXAMPLE
  pwsh -File tools/extract_gb_pmtiles.ps1 -OutDir C:\valhalla-gb-build

.EXAMPLE
  pwsh -File tools/extract_gb_pmtiles.ps1 -OutDir C:\valhalla-gb-build -DryRun
#>
[CmdletBinding()]
param(
    [string]$OutDir = 'C:\valhalla-gb-build',
    [string]$Date = '',
    [string]$PmtilesVersion = '1.31.2',
    [string]$ExpectedSha256 = 'a658baa4d7e55020aef6ca17bd9ff9faa1582671266b36f58c52db0ac8e785a1',
    [string]$Bbox = '-8.7,49.8,2.1,60.9',
    [int]$Minzoom = 0,
    [int]$Maxzoom = 0,
    [int]$DownloadThreads = 4,
    [int]$MinFreeGb = 8,
    [switch]$DryRun,
    [switch]$Force
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$OutputName = 'gb.pmtiles'

function Write-Step([string]$Message) { Write-Host "==> $Message" -ForegroundColor Cyan }
function Write-Note([string]$Message) { Write-Host "    $Message" }
function Write-Warn([string]$Message) { Write-Warning $Message }
function Fail([string]$Message) { Write-Host "ERROR: $Message" -ForegroundColor Red; exit 1 }

function Assert-FreeDisk([string]$Path) {
    $root = [System.IO.Path]::GetPathRoot((Resolve-Path -LiteralPath $Path).Path)
    if (-not $root) { return }
    $driveName = $root.TrimEnd('\').TrimEnd(':')
    $drive = Get-PSDrive -Name $driveName -ErrorAction SilentlyContinue
    if (-not $drive) { return }
    $freeGb = [math]::Round($drive.Free / 1GB, 1)
    Write-Note "Free disk on ${driveName}: $freeGb GB"
    if ($freeGb -lt $MinFreeGb) {
        Write-Warn "Only $freeGb GB free; gb.pmtiles is 1.8-2.5 GB and extraction needs headroom."
    }
}

function Resolve-BuildDate {
    if ($Date) {
        if ($Date -notmatch '^\d{8}$') { Fail "-Date must be YYYYMMDD (got: $Date)" }
        return $Date
    }
    for ($offset = 0; $offset -le 7; $offset++) {
        $candidate = (Get-Date).AddDays(-$offset).ToString('yyyyMMdd')
        $url = "https://build.protomaps.com/$candidate.pmtiles"
        try {
            $response = Invoke-WebRequest -Uri $url -Method Head -UseBasicParsing -TimeoutSec 30
            if ($response.StatusCode -eq 200) { return $candidate }
        } catch {
            Write-Note "No build for $candidate yet; trying the day before."
        }
    }
    Fail 'Could not find a Protomaps daily build in the last 8 days. Pass -Date YYYYMMDD explicitly (see https://maps.protomaps.com/builds/).'
}

function Get-PmtilesCli {
    $toolRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("whereabouts-pmtiles-" + [guid]::NewGuid().ToString('N').Substring(0, 8))
    New-Item -ItemType Directory -Path $toolRoot -Force | Out-Null
    $zipName = "go-pmtiles_${PmtilesVersion}_Windows_x86_64.zip"
    $url = "https://github.com/protomaps/go-pmtiles/releases/download/v$PmtilesVersion/$zipName"
    $zipPath = Join-Path $toolRoot $zipName
    Write-Step "Downloading $zipName (~17 MB)"
    & curl.exe --fail --location --retry 3 --output $zipPath $url
    if ($LASTEXITCODE -ne 0) { Fail "Could not download $url" }
    $actual = (Get-FileHash -LiteralPath $zipPath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actual -ne $ExpectedSha256.ToLowerInvariant()) {
        Fail "SHA-256 mismatch for $zipName.`n  expected: $ExpectedSha256`n  actual:   $actual`nIf intentionally bumping -PmtilesVersion, pass the reviewed -ExpectedSha256."
    }
    Write-Note 'CLI archive SHA-256 verified.'
    Expand-Archive -LiteralPath $zipPath -DestinationPath $toolRoot -Force
    $exe = Get-ChildItem -LiteralPath $toolRoot -Filter 'pmtiles.exe' -Recurse | Select-Object -First 1
    if (-not $exe) { Fail "pmtiles.exe not found inside $zipName" }
    return @{ Exe = $exe.FullName; Root = $toolRoot }
}

function Assert-PmtilesHeader([string]$Exe, [string]$File) {
    $json = & $Exe show $File --header-json 2>&1
    if ($LASTEXITCODE -ne 0) { Fail "pmtiles show failed: $json" }
    $header = $json | ConvertFrom-Json
    Write-Note ("bounds: {0}" -f ($header.bounds -join ', '))
    Write-Note ("zoom: {0}-{1}, tile type: {2}, tile compression: {3}" -f $header.minzoom, $header.maxzoom, $header.tile_type, $header.tile_compression)
    $b = @($header.bounds)
    $limits = @(-8.7, 49.8, 2.1, 60.9)
    $tolerance = 0.75
    if ($b.Count -ne 4) { Fail 'Unexpected pmtiles header bounds.' }
    if ($b[0] -lt ($limits[0] - $tolerance) -or $b[1] -lt ($limits[1] - $tolerance) -or
        $b[2] -gt ($limits[2] + $tolerance) -or $b[3] -gt ($limits[3] + $tolerance)) {
        Fail "Archive bounds ($($b -join ', ')) look wider than Great Britain; check the --bbox value."
    }
    if ([int]$header.maxzoom -lt 14) {
        Write-Warn "Max zoom is $($header.maxzoom); the Whereabouts UI expects street-level detail (>= 14)."
    }
}

# ---- main -------------------------------------------------------------------
if (-not (Test-Path -LiteralPath $OutDir)) { New-Item -ItemType Directory -Path $OutDir -Force | Out-Null }
$OutDir = (Resolve-Path -LiteralPath $OutDir).Path
$outFile = Join-Path $OutDir $OutputName

Write-Step 'Whereabouts phase 0: Great Britain PMTiles extraction'
Assert-FreeDisk -Path $OutDir

if ((Test-Path -LiteralPath $outFile) -and -not $Force) {
    Fail "$outFile already exists. Pass -Force to replace it."
}
if ($DryRun -and (Test-Path -LiteralPath $outFile)) {
    Fail "-DryRun would not write anything, but $outFile exists; remove it or drop -DryRun."
}

$buildDate = Resolve-BuildDate
$sourceUrl = "https://build.protomaps.com/$buildDate.pmtiles"
Write-Step "Protomaps build: $buildDate"
Write-Note $sourceUrl

$cli = Get-PmtilesCli
Write-Note "pmtiles CLI: $($cli.Exe)"

# The CLI's kong parser reads a --flag followed by a separate token starting
# with "-" as another flag, so --bbox MUST be passed as --bbox=value (the same
# form the plan's README example uses).
$cliArgs = @('extract', $sourceUrl, $outFile, "--bbox=$Bbox", "--download-threads=$DownloadThreads")
if ($Minzoom -gt 0) { $cliArgs += "--minzoom=$Minzoom" }
if ($Maxzoom -gt 0) { $cliArgs += "--maxzoom=$Maxzoom" }
if ($DryRun) { $cliArgs += '--dry-run' }
Write-Step ("pmtiles {0}" -f ($cliArgs -join ' '))
& $cli.Exe @cliArgs
$code = $LASTEXITCODE
if ($code -ne 0) { Fail "pmtiles extract failed with exit code $code. Re-run with -DryRun to inspect the planned transfer." }

if ($DryRun) {
    Write-Step 'Dry run complete; no file written.'
    Write-Note "Next: re-run without -DryRun to write $outFile."
    exit 0
}

Assert-PmtilesHeader -Exe $cli.Exe -File $outFile
& $cli.Exe verify $outFile
if ($LASTEXITCODE -ne 0) { Fail "pmtiles verify failed for $outFile" }
$size = (Get-Item -LiteralPath $outFile).Length
Write-Note ("gb.pmtiles: {0:N2} GB" -f ($size / 1GB))
if ($size -lt 1GB -or $size -gt 4GB) {
    Write-Warn 'Expected roughly 1.8-2.5 GB; inspect the archive before copying it to HAOS.'
}
$hash = (Get-FileHash -LiteralPath $outFile -Algorithm SHA256).Hash.ToLowerInvariant()
Write-Note "SHA-256: $hash"
# Write the checksum in the same shape sha256sum expects on the HAOS side:
# "<hash>  <name>" plus a single LF. -Encoding ascii alone would use CRLF on
# Windows and make `sha256sum -c` fail with a stray '\r' in the file name.
$shaFile = "$outFile.sha256"
[System.IO.File]::WriteAllText($shaFile, "$hash  $OutputName`n", [System.Text.UTF8Encoding]::new($false))
Write-Note "Checksum file: $shaFile"

Write-Host ''
Write-Step 'Done'
Write-Note 'Copy to Home Assistant: /share/whereabouts/gb.pmtiles'
Write-Note 'Verify the copy with the printed SHA-256 before Phase 2 work starts.'
Write-Note "Temporary CLI directory (safe to delete): $($cli.Root)"
