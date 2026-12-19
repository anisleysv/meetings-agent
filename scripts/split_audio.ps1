<#
.SYNOPSIS
Splits the three audio tracks of an OBS .mkv recording into .m4a files (stream copy).

.DESCRIPTION
Expected OBS layout: 0:a:0 = mix, 0:a:1 = remote participants, 0:a:2 = local user.
Writes <base>_0a0.m4a, <base>_0a1.m4a and <base>_0a2.m4a next to the .mkv.
Works on Windows PowerShell 5.1 and PowerShell 7.

.PARAMETER MkvPath
Recording to split.

.PARAMETER InstallFfmpeg
Install FFmpeg with winget if ffmpeg or ffprobe is missing.

.PARAMETER UpdateProfile
Add (or refresh) a Split-MeetingAudio function in $PROFILE. Optional; nothing depends on it.

.PARAMETER Force
Overwrite existing .m4a outputs.

.EXAMPLE
.\scripts\split_audio.ps1 -MkvPath "<recordings>\2026-01-15 10-00-00.mkv"
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$MkvPath,
    [switch]$InstallFfmpeg,
    [switch]$UpdateProfile,
    [switch]$Force
)

$ErrorActionPreference = 'Stop'
$WingetCommand = 'winget install Gyan.FFmpeg'

function Test-FfmpegTools {
    [bool](Get-Command ffmpeg -ErrorAction SilentlyContinue) -and
    [bool](Get-Command ffprobe -ErrorAction SilentlyContinue)
}

function Update-SessionPath {
    # winget edits the registry PATH; the running process keeps its old copy.
    # Append the registry entries so that session-only entries (venv, etc.) survive.
    $machine = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    $user = [Environment]::GetEnvironmentVariable('Path', 'User')
    $entries = @($env:Path, $machine, $user) -join ';' -split ';' | Where-Object { $_ }
    $env:Path = ($entries | Select-Object -Unique) -join ';'
}

function Update-MeetingsProfile {
    $begin = '# >>> meetings-agent >>>'
    $end = '# <<< meetings-agent <<<'
    $scriptPath = $PSCommandPath.Replace("'", "''")
    $block = @(
        $begin
        "function Split-MeetingAudio { & '$scriptPath' @args }"
        $end
    ) -join "`r`n"

    $current = ''
    if (Test-Path -LiteralPath $PROFILE) {
        $current = [string](Get-Content -LiteralPath $PROFILE -Raw)
    }
    $pattern = '(?s)' + [regex]::Escape($begin) + '.*?' + [regex]::Escape($end)
    if ($current -match $pattern) {
        # '$' is special in a regex replacement string.
        $updated = [regex]::Replace($current, $pattern, $block.Replace('$', '$$'))
    }
    elseif ($current.Trim()) {
        $updated = $current.TrimEnd() + "`r`n`r`n" + $block + "`r`n"
    }
    else {
        $updated = $block + "`r`n"
    }

    if ($updated -ceq $current) {
        Write-Host "Profile already up to date: $PROFILE"
        return
    }

    $directory = [IO.Path]::GetDirectoryName($PROFILE)
    if (-not (Test-Path -LiteralPath $directory)) {
        New-Item -ItemType Directory -Path $directory -Force | Out-Null
    }
    # UTF-8 with BOM so Windows PowerShell 5.1 reads non-ASCII paths correctly.
    [IO.File]::WriteAllText($PROFILE, $updated, (New-Object Text.UTF8Encoding($true)))
    Write-Host "Profile updated: $PROFILE"
    try {
        . $PROFILE
        Write-Host "Profile reloaded in script scope. Run '. `$PROFILE' (or open a new terminal) to use Split-MeetingAudio."
    }
    catch {
        Write-Warning "Could not reload the profile (check the execution policy): $($_.Exception.Message)"
    }
}

function Get-AudioStreams([string]$Path) {
    [Console]::OutputEncoding = [Text.Encoding]::UTF8
    $json = & ffprobe -v error -select_streams a -show_entries 'stream=index,codec_name,start_time:stream_tags=title' -of json $Path
    if ($LASTEXITCODE -ne 0) {
        throw "ffprobe failed (exit $LASTEXITCODE) on: $Path"
    }
    @((($json -join "`n") | ConvertFrom-Json).streams)
}

# --- Main ---------------------------------------------------------------

if (-not (Test-Path -LiteralPath $MkvPath -PathType Leaf)) {
    throw "File not found: $MkvPath"
}
$mkv = (Resolve-Path -LiteralPath $MkvPath).ProviderPath
if ([IO.Path]::GetExtension($mkv) -ne '.mkv') {
    throw "Expected a .mkv file, got: $mkv"
}

if (-not (Test-FfmpegTools)) {
    Update-SessionPath
}
if (-not (Test-FfmpegTools)) {
    if (-not $InstallFfmpeg) {
        throw "ffmpeg/ffprobe not found. Run: $WingetCommand  (or re-run this script with -InstallFfmpeg)"
    }
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        throw 'winget not found. Install "App Installer" from the Microsoft Store, or install FFmpeg manually and add it to PATH.'
    }
    & winget install Gyan.FFmpeg
    $wingetExit = $LASTEXITCODE
    Update-SessionPath
    if (-not (Test-FfmpegTools)) {
        throw "ffmpeg/ffprobe still not on PATH (winget exit $wingetExit). Check the winget output, then open a new terminal."
    }
}

if ($UpdateProfile) {
    Update-MeetingsProfile
}

$streams = Get-AudioStreams $mkv
if ($streams.Count -lt 3) {
    throw "Found $($streams.Count) audio stream(s), need at least 3 (0:a:0, 0:a:1, 0:a:2). In OBS enable tracks 1-3 under Settings > Output > Recording and assign sources in Advanced Audio Properties."
}

Write-Host 'Audio stream mapping (verify it matches your OBS setup):'
$labels = 'mix', 'remote', 'me'
$starts = @()
for ($i = 0; $i -lt 3; $i++) {
    $stream = $streams[$i]
    if ($stream.codec_name -ne 'aac') {
        throw "0:a:$i uses codec '$($stream.codec_name)'. Stream copy to .m4a requires AAC; change the OBS audio encoder."
    }
    $title = ''
    if ($stream.tags -and $stream.tags.title) { $title = $stream.tags.title }
    Write-Host ("  0:a:{0} -> {1,-6} start={2} title='{3}'" -f $i, $labels[$i], $stream.start_time, $title)
    $value = 0.0
    $invariant = [Globalization.CultureInfo]::InvariantCulture
    if ([double]::TryParse([string]$stream.start_time, [Globalization.NumberStyles]::Float, $invariant, [ref]$value)) {
        $starts += $value
    }
    else {
        $starts += $null
    }
}
if ($null -ne $starts[1] -and $null -ne $starts[2] -and [Math]::Abs($starts[1] - $starts[2]) -gt 0.05) {
    Write-Warning ("Source tracks start at different times (remote={0}, me={1}). If the merge looks shifted, use --offset-remote / --offset-self." -f $starts[1], $starts[2])
}

$directory = [IO.Path]::GetDirectoryName($mkv)
$base = [IO.Path]::GetFileNameWithoutExtension($mkv)
$outputs = 0..2 | ForEach-Object { Join-Path $directory "${base}_0a$_.m4a" }

# Check every target before writing any, to avoid a half-updated set.
$existing = @($outputs | Where-Object { Test-Path -LiteralPath $_ })
if ($existing.Count -gt 0 -and -not $Force) {
    throw "Output already exists (use -Force to overwrite): $($existing -join ', ')"
}

for ($i = 0; $i -lt 3; $i++) {
    # Write to a temporary name so an interrupted run leaves no truncated output behind.
    $partial = Join-Path $directory "${base}_0a$i.partial.m4a"
    & ffmpeg -hide_banner -loglevel error -nostdin -y -i $mkv -map "0:a:$i" -vn -c:a copy $partial
    if ($LASTEXITCODE -ne 0) {
        if (Test-Path -LiteralPath $partial) { Remove-Item -LiteralPath $partial -Force }
        throw "ffmpeg failed (exit $LASTEXITCODE) on stream 0:a:$i"
    }
    Move-Item -LiteralPath $partial -Destination $outputs[$i] -Force
    Write-Host "Wrote $($outputs[$i])"
}
