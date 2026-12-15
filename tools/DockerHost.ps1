#Requires -Version 7.0
<#
.SYNOPSIS
  Shared Docker-on-this-PC helpers for the Whereabouts phase 0 tools.

.DESCRIPTION
  The asset builder PC in this repository runs Docker inside WSL2 (Ubuntu) and
  has no docker.exe on the Windows PATH.  Dot-source this file to get a small
  abstraction that works with either setup:

    . (Join-Path $PSScriptRoot 'DockerHost.ps1')

    $host = Get-WhereaboutsDockerHost          # auto-detect, or pass -Mode
    Invoke-WhereaboutsDocker $host 'ps' '--format' '{{.Names}}'
    ConvertTo-WhereaboutsWslPath $host 'C:\valhalla-gb-build'

  Two modes exist:

  * 'windows' - a native docker CLI (Docker Desktop putting docker.exe on PATH,
    or a DOCKER_HOST endpoint reachable from Windows).  Commands run directly.
  * 'wsl'     - the docker CLI lives inside a WSL2 distribution.  Every command
    is executed with `wsl.exe -d <distro> -e docker ...`.  Host paths are first
    translated to /mnt/... with `wslpath`, which is what `docker run -v` needs.

  Why `-e` and not `--`: `wsl.exe -- <argv>` re-splits its arguments, so a
  bind mount such as "C:\Program Files\x:/data" or a JSON body with spaces is
  mangled with "invalid volume specification" / lost quoting.  `wsl.exe -e`
  preserves argv exactly and does not unescape backslashes.

  Nothing here starts, stops or configures Docker or WSL; detection only reads
  state.  WSL_UTF8=1 is set so wsl.exe returns UTF-8 instead of UTF-16LE.
#>

Set-StrictMode -Version Latest

$script:WhereaboutsDockerModes = @('auto', 'windows', 'wsl')

function Write-WhereaboutsNote {
    param([Parameter(Mandatory)][string]$Message)
    Write-Host "    $Message"
}

function Test-WhereaboutsNativeDocker {
    <#
      True when a Windows docker CLI is present.  A stale CLI with a dead
      engine is still reported as present; the caller checks `docker version`
      to prove the engine works (see Get-WhereaboutsDockerHost).
    #>
    $command = Get-Command docker -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    return [bool]$command
}

function Get-WhereaboutsWslDistros {
    <#
      Names of installed WSL distributions.  Returns an empty list on hosts
      without WSL instead of throwing.
    #>
    $previous = $env:WSL_UTF8
    $env:WSL_UTF8 = '1'
    try {
        $raw = & wsl.exe -l -q 2>$null
        if ($LASTEXITCODE -ne 0 -or -not $raw) { return @() }
        return @(
            $raw |
            ForEach-Object { ($_ -replace "`0", '').Trim() } |
            Where-Object { $_ -and $_ -notmatch '^Microsoft Store' }
        )
    } catch {
        return @()
    } finally {
        if ($null -eq $previous) { Remove-Item Env:WSL_UTF8 -ErrorAction SilentlyContinue }
        else { $env:WSL_UTF8 = $previous }
    }
}

function Select-WhereaboutsWslDistro {
    <#
      Picks the WSL distribution that has a working docker CLI.  Prefers a
      distribution whose docker answers `version`, then one whose docker
      exists at all.  Returns $null when none qualifies.
    #>
    param(
        [string[]]$Preferred = @(),
        [string[]]$Candidates = @()
    )
    $distros = @($Candidates)
    if ($distros.Count -eq 0) { $distros = @(Get-WhereaboutsWslDistros) }
    $ordered = @()
    foreach ($name in $Preferred) {
        if ($name -and ($distros -contains $name)) { $ordered += $name }
    }
    # `wsl.exe -l -q` lists the default distribution first; try it first.
    $default = if ($distros.Count -gt 0) { $distros[0] } else { $null }
    foreach ($name in @($default) + $distros) {
        if ($name -and ($ordered -notcontains $name)) { $ordered += $name }
    }
    foreach ($name in $ordered) {
        $version = Get-WhereaboutsWslDockerVersion -Distro $name
        if ($version) { return $name }
    }
    return $null
}

function Get-WhereaboutsWslDockerVersion {
    param([Parameter(Mandatory)][string]$Distro)
    try {
        $server = & wsl.exe -d $Distro -e docker version --format '{{.Server.Version}}' 2>$null
        if ($LASTEXITCODE -eq 0 -and $server) {
            return (($server | Select-Object -First 1) -replace "`0", '').Trim()
        }
    } catch { }
    return $null
}

function Get-WhereaboutsDockerHost {
    <#
      Resolves how to talk to Docker from this PC.

      -Mode auto     : native docker if the engine answers, else the first WSL
                       distribution whose docker engine answers.
      -Mode windows  : native docker only (fails if the engine is unreachable).
      -Mode wsl      : WSL only; -Distro overrides the chosen distribution.

      Returns a hashtable with Mode ('windows' or 'wsl'), Distro, ServerVersion
      and Description.  On failure it writes an actionable message and returns
      $null (callers exit 1) rather than throwing, so usage output stays clean.
    #>
    param(
        [ValidateSet('auto', 'windows', 'wsl')]
        [string]$Mode = 'auto',
        [string]$Distro = '',
        [string[]]$WslCandidates = @()
    )

    if ($Mode -in @('auto', 'windows') -and (Test-WhereaboutsNativeDocker)) {
        $server = $null
        try { $server = (& docker version --format '{{.Server.Version}}' 2>$null) -join '' } catch { }
        if ($server -and $LASTEXITCODE -eq 0) {
            return @{
                Mode          = 'windows'
                Distro        = ''
                ServerVersion = $server.Trim()
                Description   = 'native docker CLI on the Windows PATH'
            }
        }
        if ($Mode -eq 'windows') {
            Write-Host 'ERROR: a docker CLI is on the Windows PATH but its engine does not answer.' -ForegroundColor Red
            Write-Host '       Start Docker Desktop, or let the script auto-detect the WSL docker CLI.' -ForegroundColor Red
            return $null
        }
        Write-WhereaboutsNote 'Native docker CLI found but its engine does not answer; trying WSL.'
    } elseif ($Mode -eq 'windows') {
        Write-Host 'ERROR: no docker CLI on the Windows PATH. This PC runs Docker through WSL; drop -DockerMode windows.' -ForegroundColor Red
        return $null
    }

    $chosen = $Distro
    if ($chosen) {
        $version = Get-WhereaboutsWslDockerVersion -Distro $chosen
        if (-not $version) {
            Write-Host "ERROR: docker is not usable inside WSL distribution '$chosen'." -ForegroundColor Red
            Write-Host "       Check with: wsl.exe -d $chosen -e docker version" -ForegroundColor Red
            return $null
        }
    } else {
        $chosen = Select-WhereaboutsWslDistro -Preferred @($WslCandidates)
        if (-not $chosen) {
            Write-Host 'ERROR: could not find a working Docker engine.' -ForegroundColor Red
            Write-Host '       Looked for docker.exe on the Windows PATH and for the docker CLI inside WSL.' -ForegroundColor Red
            Write-Host '       Start Docker Desktop (WSL2 backend), or pass -DockerMode windows / -WslDistro NAME.' -ForegroundColor Red
            return $null
        }
        $version = Get-WhereaboutsWslDockerVersion -Distro $chosen
    }

    return @{
        Mode          = 'wsl'
        Distro        = $chosen
        ServerVersion = $version
        Description   = "docker inside WSL distribution '$chosen'"
    }
}

function Invoke-WhereaboutsDocker {
    <#
      Runs a docker command for the resolved host and returns its stdout lines.

      Arguments are passed verbatim: no string is re-quoted, so file paths with
      spaces and --format templates survive.  Use -AllowFailure to get the exit
      code of the docker process as ExitCode instead of throwing, e.g. to test
      whether a container exists without treating a non-zero exit as fatal.

      -StdinText sends text to the command's stdin (e.g. a request body for
      `docker exec -i NAME curl ... --data-binary @-`).  -Quiet swallows the
      per-command error banner; the caller inspects ExitCode.

      Name 'Invoke-WhereaboutsDocker' avoids the automatic $Host variable.
    #>
    [CmdletBinding(PositionalBinding = $false)]
    param(
        [Parameter(Mandatory, Position = 0)][hashtable]$DockerHost,
        [Parameter(Mandatory = $true, ValueFromRemainingArguments = $true)][string[]]$DockerArgs,
        [string]$StdinText = '',
        [switch]$Quiet,
        [switch]$AllowFailure
    )
    $previous = $env:WSL_UTF8
    $env:WSL_UTF8 = '1'
    try {
        # Do not wrap these calls in a scriptblock: piping text into a
        # scriptblock does not reach the native process's stdin, so the
        # container would receive an empty body.
        if ($DockerHost.Mode -eq 'wsl') {
            if ($PSBoundParameters.ContainsKey('StdinText')) {
                $output = $StdinText | & wsl.exe -d $DockerHost.Distro -e docker @DockerArgs 2>&1
            } else {
                $output = & wsl.exe -d $DockerHost.Distro -e docker @DockerArgs 2>&1
            }
        } else {
            if ($PSBoundParameters.ContainsKey('StdinText')) {
                $output = $StdinText | & docker @DockerArgs 2>&1
            } else {
                $output = & docker @DockerArgs 2>&1
            }
        }
        $code = $LASTEXITCODE
    } finally {
        if ($null -eq $previous) { Remove-Item Env:WSL_UTF8 -ErrorAction SilentlyContinue }
        else { $env:WSL_UTF8 = $previous }
    }
    $lines = @($output | ForEach-Object { [string]$_ })
    if ($code -ne 0 -and -not $AllowFailure) {
        $text = ($lines -join "`n").Trim()
        Write-Host "ERROR: docker $($DockerArgs -join ' ') failed with exit code $code" -ForegroundColor Red
        if ($text) { Write-Host $text -ForegroundColor Red }
        throw "docker command failed (exit $code)"
    }
    return [pscustomobject]@{ Output = $lines; ExitCode = $code }
}

function ConvertTo-WhereaboutsWslPath {
    <#
      Translates a Windows path to the /mnt/<drive>/... form that a Linux
      Docker daemon accepts for bind mounts.

      Forward slashes are used before calling wslpath: wsl.exe (and Docker
      Desktop's command-line parsing) unescape backslashes on the way in, so
      "C:\valhalla-gb-build" arrives as "C:valhalla-gb-build" and wslpath
      fails.  Works in either Docker mode (native Docker Desktop on Windows
      also accepts /mnt/c paths, and it is what the WSL daemon needs).
    #>
    param(
        [Parameter(Mandatory)][hashtable]$DockerHost,
        [Parameter(Mandatory)][string]$Path
    )
    $resolved = $Path
    try {
        if (Test-Path -LiteralPath $Path) { $resolved = (Resolve-Path -LiteralPath $Path).Path }
    } catch { }
    $forward = $resolved -replace '\\', '/'
    if ($forward -match '^[A-Za-z]:/') {
        # Only a WSL daemon needs /mnt/... paths, and only WSL has wslpath.
        # In native (Docker Desktop for Windows) mode the daemon wants the
        # Windows path back, so do not translate there.
        if ($DockerHost.Mode -ne 'wsl') {
            if ($forward -match '^([A-Za-z]):/(.*)$') {
                return "$($Matches[1]):/$($Matches[2])"
            }
            return $forward
        }
        $previous = $env:WSL_UTF8
        $env:WSL_UTF8 = '1'
        try {
            $converted = & wsl.exe -d $DockerHost.Distro -e wslpath -a -u $forward 2>$null
            if ($LASTEXITCODE -eq 0 -and $converted) {
                return ((($converted | Select-Object -First 1) -replace "`0", '').Trim())
            }
        } catch { } finally {
            if ($null -eq $previous) { Remove-Item Env:WSL_UTF8 -ErrorAction SilentlyContinue }
            else { $env:WSL_UTF8 = $previous }
        }
        # wslpath failed even though the mode is wsl: fall back to the
        # standard mount layout so the caller gets a usable message later.
        if ($forward -match '^([A-Za-z]):/(.*)$') {
            return "/mnt/$($Matches[1].ToLowerInvariant())/$($Matches[2])"
        }
    }
    return $forward
}

function Get-WhereaboutsWslMemoryGb {
    <#
      Total memory visible to the WSL2 VM in GB, or $null.  This is the budget
      a Valhalla build actually gets; it can differ from .wslconfig on machines
      where WSL auto-configures memory.
    #>
    param([Parameter(Mandatory)][hashtable]$DockerHost)
    if ($DockerHost.Mode -ne 'wsl') { return $null }
    try {
        $kb = & wsl.exe -d $DockerHost.Distro -e sh -c 'awk ''/MemTotal/{print $2}'' /proc/meminfo' 2>$null
        if ($LASTEXITCODE -eq 0 -and $kb) {
            $value = [int](($kb | Select-Object -First 1) -replace "`0", '').Trim()
            return [math]::Round($value / 1048576, 1)
        }
    } catch { }
    return $null
}

function New-WhereaboutsContainerName {
    <#
      A short, unique container name so parallel or leftover test containers
      never collide with the add-on itself.
    #>
    param(
        [Parameter(Mandatory)][string]$Prefix,
        [string]$Suffix = ''
    )
    $stamp = (Get-Date).ToUniversalTime().ToString('yyyyMMddHHmmss')
    $random = -join ((48..57) + (97..102) | Get-Random -Count 4 | ForEach-Object { [char]$_ })
    if ($Suffix) { return "$Prefix-$stamp-$random-$Suffix" }
    return "$Prefix-$stamp-$random"
}
