# #615: run analyze_kpi_noise_249.py once under a light external guard.
#
# This is an observation-based STOP, not a hard cap:
# - requires -Python to be a base CPython (a venv launcher would hide the real child process)
# - verifies the SHA-256 of the exact script bytes that will be executed
# - polls the child (200 ms); kills it when the wall time or the peak working set is over the limit
# - after the child exits it re-checks the wall time and reads the final peak working set from the
#   process handle it still holds (GetProcessMemoryInfo); if that cannot be read, the run is not adopted
# - any monitoring error, kill failure, limit excess, non-zero exit or missing output hash means
#   adopt_output=false and exit code 2; the output must then NOT be used
# - the run log is created new-only; a run log that is missing or not adopt_output=true means not adopted
param(
    [Parameter(Mandatory)][string]$Python,  # a real CPython (not a venv launcher, which hides the child)
    [Parameter(Mandatory)][string]$Script,
    [Parameter(Mandatory)][string]$ExpectedScriptSha256,
    [Parameter(Mandatory)][string]$InputPath,
    [Parameter(Mandatory)][string]$ExpectedInputSha256,
    [Parameter(Mandatory)][int]$FirstSeed,
    [Parameter(Mandatory)][int]$Seeds,
    [Parameter(Mandatory)][string]$OutputPath,
    [Parameter(Mandatory)][string]$LogPath,
    [double]$WallLimitSeconds = 3600,
    [long]$MemoryLimitBytes = 4GB,
    [double]$ExitWaitSeconds = 10,  # bounded wait for the child to exit after a kill
    [switch]$TestFailPeakQuery,  # test only: make the peak query fail
    [switch]$TestSkipKill  # test only: make every Kill fail (the child keeps running)
)
$ErrorActionPreference = 'Stop'
if (Test-Path -LiteralPath $LogPath) { throw "log already exists: $LogPath" }
if (Test-Path -LiteralPath $OutputPath) { throw "output already exists: $OutputPath" }
$scriptSha = (Get-FileHash -LiteralPath $Script -Algorithm SHA256).Hash.ToLower()
if ($scriptSha -ne $ExpectedScriptSha256.ToLower()) { throw "script SHA-256 mismatch: $scriptSha" }

Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class PeakMemory {
    [StructLayout(LayoutKind.Sequential)]
    public struct COUNTERS {
        public uint cb; public uint PageFaultCount;
        public UIntPtr PeakWorkingSetSize; public UIntPtr WorkingSetSize;
        public UIntPtr QuotaPeakPagedPoolUsage; public UIntPtr QuotaPagedPoolUsage;
        public UIntPtr QuotaPeakNonPagedPoolUsage; public UIntPtr QuotaNonPagedPoolUsage;
        public UIntPtr PagefileUsage; public UIntPtr PeakPagefileUsage;
    }
    [DllImport("psapi.dll", SetLastError = true)]
    static extern bool GetProcessMemoryInfo(IntPtr process, out COUNTERS counters, uint size);
    public static long Peak(IntPtr handle) {
        COUNTERS c;
        if (!GetProcessMemoryInfo(handle, out c, (uint)Marshal.SizeOf(typeof(COUNTERS))))
            throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
        return (long)c.PeakWorkingSetSize.ToUInt64();
    }
}
'@

function Quote([string]$value) { '"' + $value.Replace('"', '\"') + '"' }
$python = (Resolve-Path -LiteralPath $Python).Path
$probe = (& $python -I -c 'import sys; print(sys.prefix == sys.base_prefix)')
if ($probe -ne 'True') { throw "-Python must be a base CPython install, not a venv launcher: $python" }
$arguments = @(
    '-I', (Quote $Script),
    '--input', (Quote $InputPath), '--expected-sha256', $ExpectedInputSha256,
    '--expected-script-sha256', $ExpectedScriptSha256,
    '--first-seed', $FirstSeed, '--seeds', $Seeds, '--output', (Quote $OutputPath)
) -join ' '

$started = [DateTime]::UtcNow
$watch = [Diagnostics.Stopwatch]::StartNew()
$problems = [Collections.Generic.List[string]]::new()
$peak = $null
$exitCode = $null
$process = $null
try {
    $process = Start-Process -FilePath $python -ArgumentList $arguments -PassThru -NoNewWindow
    $handle = $process.Handle   # keep the handle so the final peak stays readable after exit
    $polled = 0L
    while (-not $process.HasExited) {
        try {
            if ($TestFailPeakQuery) { throw 'simulated peak query failure' }
            $polled = [Math]::Max($polled, [PeakMemory]::Peak($handle))
        } catch {
            $problems.Add("monitoring failed: $($_.Exception.Message)")
            break
        }
        if ($watch.Elapsed.TotalSeconds -gt $WallLimitSeconds) { $problems.Add('wall time limit'); break }
        if ($polled -gt $MemoryLimitBytes) { $problems.Add('memory limit'); break }
        Start-Sleep -Milliseconds 200
    }
    if ($problems.Count -gt 0 -and -not $process.HasExited) {
        try {
            if ($TestSkipKill) { throw 'simulated kill failure' }
            $process.Kill($true)
        } catch { $problems.Add("kill failed: $($_.Exception.Message)") }
    }
    # bounded wait: never wait forever for a child that will not stop
    if ($process.WaitForExit([int]($ExitWaitSeconds * 1000))) {
        $exitCode = $process.ExitCode
    } else {
        $problems.Add("child pid $($process.Id) did not exit within $ExitWaitSeconds s; check for a leftover process manually")
    }
    $watch.Stop()
    if ($watch.Elapsed.TotalSeconds -gt $WallLimitSeconds -and $problems -notcontains 'wall time limit') {
        $problems.Add('wall time limit (found after exit)')
    }
    try {
        if ($TestFailPeakQuery) { throw 'simulated peak query failure' }
        $peak = [PeakMemory]::Peak($handle)
        if ($peak -gt $MemoryLimitBytes) { $problems.Add('memory limit (final peak)') }
    } catch {
        $problems.Add("final peak unavailable: $($_.Exception.Message)")
    }
} catch {
    $problems.Add("guard error: $($_.Exception.Message)")
} finally {
    if ($process -and -not $process.HasExited) {
        try {
            if (-not $TestSkipKill) { $process.Kill($true) }
            if (-not $process.WaitForExit([int]($ExitWaitSeconds * 1000))) {
                $problems.Add("child pid $($process.Id) still running after final kill; check manually")
            }
        } catch { $problems.Add("child pid $($process.Id) still running: $($_.Exception.Message)") }
    }
    $watch.Stop()
}
if ($null -eq $exitCode -and $process -and $process.HasExited) { $exitCode = $process.ExitCode }
if ($exitCode -ne 0) { $problems.Add("exit code $exitCode") }

$outputSha = $null
if ((Test-Path -LiteralPath $OutputPath) -and $problems.Count -eq 0) {
    try { $outputSha = (Get-FileHash -LiteralPath $OutputPath -Algorithm SHA256).Hash.ToLower() }
    catch { $problems.Add("output hash failed: $($_.Exception.Message)") }
}
if ($problems.Count -eq 0 -and $null -eq $outputSha) { $problems.Add('output missing') }
$adopt = ($problems.Count -eq 0)
$log = [ordered]@{
    started_utc = $started.ToString('o')
    wall_seconds = $watch.Elapsed.TotalSeconds
    exit_code = $exitCode
    problems = @($problems)
    peak_working_set_bytes = $peak
    peak_source = 'GetProcessMemoryInfo on the retained process handle, read after exit'
    wall_limit_seconds = $WallLimitSeconds
    memory_limit_bytes = $MemoryLimitBytes
    script_sha256 = $scriptSha
    input_expected_sha256 = $ExpectedInputSha256.ToLower()
    output_path = $OutputPath
    output_sha256 = $outputSha
    adopt_output = $adopt
    python = (& $python --version)
}
$json = $log | ConvertTo-Json
try {
    $bytes = [Text.UTF8Encoding]::new($false).GetBytes($json + "`n")
    $stream = [IO.File]::Open($LogPath, [IO.FileMode]::CreateNew)
    try { $stream.Write($bytes, 0, $bytes.Length); $stream.Flush($true) } finally { $stream.Dispose() }
} catch {
    Write-Output $json
    Write-Error "run log could not be written; do not adopt the output: $($_.Exception.Message)"
    exit 2
}
Write-Output $json
if (-not $adopt) { exit 2 }
