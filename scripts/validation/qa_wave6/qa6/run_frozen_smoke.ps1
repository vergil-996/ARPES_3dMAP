param(
    [Parameter(Mandatory=$true)][string]$Exe,
    [Parameter(Mandatory=$true)][string]$OutDir,
    [string]$Label = "frozen",
    [string]$Platform = "offscreen"
)
# Offline + empty user dir --smoke launch of a frozen BandScope executable.
# Uses Start-Process -Wait -PassThru so GUI-subsystem exit codes are captured.
$ErrorActionPreference = "Continue"
$exePath = (Resolve-Path -LiteralPath $Exe).Path
if (-not (Test-Path -LiteralPath $OutDir)) { New-Item -ItemType Directory -Force -Path $OutDir | Out-Null }
$outRoot = (Resolve-Path -LiteralPath $OutDir).Path
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
if ($Label -match '[\\/:]') { throw "Label must be a name, not a path" }
$runDir = Join-Path $outRoot ("smoke-" + $Label + "-" + $stamp + "-" + [guid]::NewGuid().ToString("N"))
$data = Join-Path $runDir "data"
$localApp = Join-Path $runDir "localappdata"
$appData = Join-Path $runDir "appdata"
$tempDir = Join-Path $runDir "temp"
foreach ($d in @($runDir, $data, $localApp, $appData, $tempDir)) {
    New-Item -ItemType Directory -Force -Path $d | Out-Null
}
$names = @("QT_QPA_PLATFORM","HTTP_PROXY","HTTPS_PROXY","NO_PROXY","LOCALAPPDATA","APPDATA",
           "TEMP","TMP","TMPDIR","PYTHONIOENCODING","PYTHONHOME","PYTHONPATH","MPLCONFIGDIR",
           "CUPY_CACHE_DIR","BANDSCOPE_AGENT_CREDENTIAL_PREFIX")
$saved = @{}
foreach ($n in $names) { $saved[$n] = [Environment]::GetEnvironmentVariable($n, "Process") }
$savedBands = @{}
Get-ChildItem Env: | Where-Object { $_.Name -like "BANDSCOPE_*" } | ForEach-Object {
    $savedBands[$_.Name] = $_.Value
    Remove-Item ("Env:" + $_.Name) -ErrorAction SilentlyContinue
}
$finalExit = 1
try {
    $env:QT_QPA_PLATFORM = $Platform
    $env:HTTP_PROXY = "http://127.0.0.1:9"
    $env:HTTPS_PROXY = "http://127.0.0.1:9"
    $env:NO_PROXY = ""
    $env:LOCALAPPDATA = $localApp
    $env:APPDATA = $appData
    $env:TEMP = $tempDir
    $env:TMP = $tempDir
    $env:TMPDIR = $tempDir
    $env:MPLCONFIGDIR = Join-Path $runDir "mpl"
    $env:CUPY_CACHE_DIR = Join-Path $runDir "cupy"
    $env:BANDSCOPE_AGENT_CREDENTIAL_PREFIX = "BandScopeTests/$([IO.Path]::GetFileName($runDir))/ModelAPI"
    Remove-Item Env:PYTHONPATH,Env:PYTHONHOME -ErrorAction SilentlyContinue
    $env:PYTHONIOENCODING = "utf-8"
    $stdout = Join-Path $runDir "stdout.txt"
    $stderr = Join-Path $runDir "stderr.txt"
    $started = Get-Date
    $p = Start-Process -FilePath $exePath -ArgumentList ('--smoke --data-root "{0}"' -f $data) -WindowStyle Hidden -WorkingDirectory $runDir -PassThru -Wait -RedirectStandardOutput $stdout -RedirectStandardError $stderr
    $elapsed = [math]::Round(((Get-Date) - $started).TotalSeconds, 2)
    $exitCode = $p.ExitCode
    $stdoutText = ""
    $stderrText = ""
    if (Test-Path -LiteralPath $stdout) { $stdoutText = Get-Content -LiteralPath $stdout -Encoding UTF8 -Raw }
    if (Test-Path -LiteralPath $stderr) { $stderrText = Get-Content -LiteralPath $stderr -Encoding UTF8 -Raw }
    $jsonLine = $null
    $payload = $null
    foreach ($line in ($stdoutText -split "\r?\n")) {
        $t = $line.Trim()
        if ($t.StartsWith("{")) { $jsonLine = $t }
    }
    if ($jsonLine) { try { $payload = $jsonLine | ConvertFrom-Json } catch { $payload = $null } }
    $created = @()
    Get-ChildItem -LiteralPath $runDir -Recurse -Force -File | Where-Object { $_.Name -notin @("stdout.txt","stderr.txt","result.json") } | ForEach-Object {
        $created += $_.FullName.Substring($runDir.Length + 1)
    }
    $activated = @()
    if ($payload -and $payload.activated) { $activated = @($payload.activated) }
    $pending = @()
    if ($payload -and $payload.pending_core) { $pending = @($payload.pending_core) }
    $quarantined = @()
    if ($payload -and $payload.quarantined) { $quarantined = @($payload.quarantined) }
    $ok = ($exitCode -eq 0) -and ($payload -ne $null) -and ($payload.ok -eq $true) -and ($payload.healthy -eq $true) -and ($payload.safe_mode -eq $false) -and ($pending.Count -eq 0) -and ($quarantined.Count -eq 0)
    $result = [ordered]@{
        label = $Label
        platform = $Platform
        exe = $exePath
        run_dir = $runDir
        exit_code = $exitCode
        elapsed_seconds = $elapsed
        ok = [bool]$ok
        activated_count = $activated.Count
        activated = $activated
        pending_core = $pending
        quarantined = $quarantined
        payload = $payload
        json_line = $jsonLine
        stderr_file = $stderr
        stderr_length = $stderrText.Length
        stderr_present = ($stderrText.Length -gt 0)
        created_files = $created
        proxies = @{ HTTP_PROXY = $env:HTTP_PROXY; HTTPS_PROXY = $env:HTTPS_PROXY }
    }
    $json = $result | ConvertTo-Json -Depth 8
    Set-Content -LiteralPath (Join-Path $runDir "result.json") -Value $json -Encoding UTF8
    Write-Output $json
    if ($ok) { $finalExit = 0 } else { $finalExit = 1 }
} catch {
    Write-Output ("SMOKE_SCRIPT_ERROR: " + $_.Exception.Message)
    $finalExit = 2
} finally {
    $actualTemp = Get-Item -LiteralPath $tempDir -Force -ErrorAction SilentlyContinue
    if ($actualTemp -and $actualTemp.FullName -eq $tempDir -and $actualTemp.Parent.FullName -eq $runDir -and
        -not $actualTemp.LinkType -and -not (Get-Item -LiteralPath $runDir -Force).LinkType) {
        Remove-Item -LiteralPath $actualTemp.FullName -Force -Recurse
    }
    foreach ($n in $names) {
        if ($null -eq $saved[$n]) { Remove-Item ("Env:" + $n) -ErrorAction SilentlyContinue }
        else { Set-Item ("Env:" + $n) $saved[$n] }
    }
    foreach ($k in $savedBands.Keys) { Set-Item ("Env:" + $k) $savedBands[$k] }
}
exit $finalExit
