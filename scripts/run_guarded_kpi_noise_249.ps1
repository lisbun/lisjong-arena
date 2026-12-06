# #615: run analyze_kpi_noise_249.py once under a light external guard.
#
# - verifies the SHA-256 of the exact script bytes that will be executed
# - kills the process when the wall time exceeds -WallLimitSeconds or its peak working set
#   exceeds -MemoryLimitBytes (the script itself only caps the input size)
# - writes a run log (new file only) with exit code, wall time, peak working set and hashes
# A non-zero exit, a kill, or a missing run log means the output must NOT be adopted.
param(
    [Parameter(Mandatory)][string]$Script,
    [Parameter(Mandatory)][string]$ExpectedScriptSha256,
    [Parameter(Mandatory)][string]$InputPath,
    [Parameter(Mandatory)][string]$ExpectedInputSha256,
    [Parameter(Mandatory)][int]$FirstSeed,
    [Parameter(Mandatory)][int]$Seeds,
    [Parameter(Mandatory)][string]$OutputPath,
    [Parameter(Mandatory)][string]$LogPath,
    [double]$WallLimitSeconds = 3600,
    [long]$MemoryLimitBytes = 4GB
)
$ErrorActionPreference = 'Stop'
if (Test-Path -LiteralPath $LogPath) { throw "log already exists: $LogPath" }
if (Test-Path -LiteralPath $OutputPath) { throw "output already exists: $OutputPath" }
$scriptSha = (Get-FileHash -LiteralPath $Script -Algorithm SHA256).Hash.ToLower()
if ($scriptSha -ne $ExpectedScriptSha256.ToLower()) { throw "script SHA-256 mismatch: $scriptSha" }
$python = (Get-Command python).Source
$arguments = @(
    '-I', $Script,
    '--input', $InputPath, '--expected-sha256', $ExpectedInputSha256,
    '--expected-script-sha256', $ExpectedScriptSha256,
    '--first-seed', $FirstSeed, '--seeds', $Seeds, '--output', $OutputPath
)
$started = [DateTime]::UtcNow
$watch = [Diagnostics.Stopwatch]::StartNew()
$process = Start-Process -FilePath $python -ArgumentList $arguments -PassThru -NoNewWindow
$peak = 0L
$killed = $null
while (-not $process.HasExited) {
    try {
        $process.Refresh()
        $peak = [Math]::Max($peak, $process.PeakWorkingSet64)
    } catch { }
    if ($watch.Elapsed.TotalSeconds -gt $WallLimitSeconds) { $killed = 'wall time limit'; }
    elseif ($peak -gt $MemoryLimitBytes) { $killed = 'memory limit' }
    if ($killed) { $process.Kill($true); break }
    Start-Sleep -Milliseconds 200
}
$process.WaitForExit()
$exitCode = $process.ExitCode
$watch.Stop()
$outputSha = $null
if ((Test-Path -LiteralPath $OutputPath) -and $exitCode -eq 0 -and -not $killed) {
    $outputSha = (Get-FileHash -LiteralPath $OutputPath -Algorithm SHA256).Hash.ToLower()
}
$adopt = ($exitCode -eq 0) -and (-not $killed) -and ($null -ne $outputSha)
$log = [ordered]@{
    started_utc = $started.ToString('o')
    wall_seconds = $watch.Elapsed.TotalSeconds
    exit_code = $exitCode
    killed_by_guard = $killed
    peak_working_set_bytes = $peak
    wall_limit_seconds = $WallLimitSeconds
    memory_limit_bytes = $MemoryLimitBytes
    script_sha256 = $scriptSha
    input_expected_sha256 = $ExpectedInputSha256.ToLower()
    output_path = $OutputPath
    output_sha256 = $outputSha
    adopt_output = $adopt
    python = (& $python --version)
}
$bytes = [Text.UTF8Encoding]::new($false).GetBytes(($log | ConvertTo-Json) + "`n")
$stream = [IO.File]::Open($LogPath, [IO.FileMode]::CreateNew)
try { $stream.Write($bytes, 0, $bytes.Length) } finally { $stream.Dispose() }
Write-Output ($log | ConvertTo-Json)
if (-not $adopt) { exit 2 }
