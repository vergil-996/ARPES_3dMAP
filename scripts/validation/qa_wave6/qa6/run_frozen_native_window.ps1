param(
    [Parameter(Mandatory=$true)][string]$Exe,
    [Parameter(Mandatory=$true)][string]$OutDir,
    [string]$Label = "frozen",
    [string]$Python = "",
    [double]$Settle = 8.0
)
# Native-window (QT_QPA_PLATFORM=windows) launch acceptance for a frozen exe.
# A helper probe waits for the real top-level window owned by the exact exe,
# records metadata/screenshots, posts WM_CLOSE and waits for exit. The exe is
# launched with Start-Process -PassThru and its .ExitCode is captured after wait.
$ErrorActionPreference = "Continue"
$exePath = (Resolve-Path -LiteralPath $Exe).Path
$scriptDir = $PSScriptRoot
$repoRoot = (Resolve-Path (Join-Path $scriptDir "..\..\..\..")).Path
if ([string]::IsNullOrWhiteSpace($Python)) { $Python = Join-Path $repoRoot ".venv\Scripts\python.exe" }
if (-not (Test-Path -LiteralPath $Python)) { Write-Output ("PYTHON_NOT_FOUND: " + $Python); exit 2 }
$probeScript = Join-Path $scriptDir "native_window_probe.py"
if (-not (Test-Path -LiteralPath $probeScript)) { Write-Output ("PROBE_NOT_FOUND: " + $probeScript); exit 2 }
if (-not (Test-Path -LiteralPath $OutDir)) { New-Item -ItemType Directory -Force -Path $OutDir | Out-Null }
$outRoot = (Resolve-Path -LiteralPath $OutDir).Path
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
if ($Label -match '[\\/:]') { throw "Label must be a name, not a path" }
$runDir = Join-Path $outRoot ("native-" + $Label + "-" + $stamp + "-" + [guid]::NewGuid().ToString("N"))
$data = Join-Path $runDir "data"
$localApp = Join-Path $runDir "localappdata"
$appData = Join-Path $runDir "appdata"
$tempDir = Join-Path $runDir "temp"
foreach ($d in @($runDir, $data, $localApp, $appData, $tempDir)) {
    New-Item -ItemType Directory -Force -Path $d | Out-Null
}
$reportPath = Join-Path $runDir "probe-report.json"
$readyPath = Join-Path $runDir "probe-ready.txt"
$probeOut = Join-Path $runDir "probe-stdout.txt"
$probeErr = Join-Path $runDir "probe-stderr.txt"
$exeOut = Join-Path $runDir "exe-stdout.txt"
$exeErr = Join-Path $runDir "exe-stderr.txt"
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
    $env:QT_QPA_PLATFORM = "windows"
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
    $probeArgs = '"{0}" --exe "{1}" --marker "{2}" --out-dir "{3}" --report "{4}" --ready-file "{5}" --settle {6}' -f $probeScript, $exePath, $data, $runDir, $reportPath, $readyPath, $Settle
    $helper = Start-Process -FilePath $Python -ArgumentList $probeArgs -PassThru -WindowStyle Hidden -RedirectStandardOutput $probeOut -RedirectStandardError $probeErr
    $ready = $false
    $readyDeadline = (Get-Date).AddSeconds(20)
    while ((Get-Date) -lt $readyDeadline) {
        if (Test-Path -LiteralPath $readyPath) { $ready = $true; break }
        $helper.Refresh()
        if ($helper.HasExited) { break }
        Start-Sleep -Milliseconds 200
    }
    if (-not $ready) {
        Write-Output "PROBE_NOT_READY"
        try { if (-not $helper.HasExited) { $helper.Kill() } } catch {}
        exit 3
    }
    $started = Get-Date
    $p = Start-Process -FilePath $exePath -ArgumentList ('--data-root "{0}"' -f $data) -WorkingDirectory $runDir -PassThru -Wait -RedirectStandardOutput $exeOut -RedirectStandardError $exeErr
    $elapsed = [math]::Round(((Get-Date) - $started).TotalSeconds, 2)
    $exitCode = $p.ExitCode
    try { [void]$helper.WaitForExit(15000) } catch {}
    $helper.Refresh()
    if (-not $helper.HasExited) { try { $helper.Kill() } catch {} }
    $report = $null
    if (Test-Path -LiteralPath $reportPath) {
        try { $report = Get-Content -LiteralPath $reportPath -Raw -Encoding UTF8 | ConvertFrom-Json } catch { $report = $null }
    }
    $windowFound = $false
    $titleOk = $false
    $geometryOk = $false
    $closedOk = $false
    $screensOk = $false
    $windowInfo = $null
    $title = ""
    $width = 0
    $height = 0
    if ($report -ne $null) {
        $windowFound = [bool]$report.window_found
        if ($report.window_found -and $report.window -ne $null) {
            $windowInfo = $report.window
            $title = [string]$windowInfo.title
            $width = [int]$windowInfo.width
            $height = [int]$windowInfo.height
            $titleOk = ($title -like "*BandScope*")
            $geometryOk = (($width -ge 500) -and ($height -ge 350))
        }
        if (($report.closed_cleanly -eq $true) -and ($report.killed -ne $true)) { $closedOk = $true }
        $screenPath = $null
        $printPath = $null
        if ($report.screenshots -ne $null) {
            if ($report.screenshots.screen -ne $null) { $screenPath = [string]$report.screenshots.screen.path }
            if ($report.screenshots.printwindow -ne $null) { $printPath = [string]$report.screenshots.printwindow.path }
        }
        $screenOk = ($screenPath -and (Test-Path -LiteralPath $screenPath) -and ((Get-Item -LiteralPath $screenPath).Length -gt 0))
        $printOk = ($printPath -and (Test-Path -LiteralPath $printPath) -and ((Get-Item -LiteralPath $printPath).Length -gt 0))
        $screensOk = [bool]($screenOk -or $printOk)
    }
    $created = @()
    Get-ChildItem -LiteralPath $runDir -Recurse -Force -File | Where-Object { $_.Name -notin @("probe-stdout.txt","probe-stderr.txt","exe-stdout.txt","exe-stderr.txt","probe-report.json","result.json") } | ForEach-Object {
        $created += $_.FullName.Substring($runDir.Length + 1)
    }
    $sentinel = Join-Path $data "kernel\boot_sentinel.json"
    $quarantine = Join-Path $data "kernel\quarantine.json"
    $stateClean = (-not (Test-Path -LiteralPath $sentinel)) -and (-not (Test-Path -LiteralPath $quarantine))
    $passed = $windowFound -and $titleOk -and $geometryOk -and $closedOk -and ($exitCode -eq 0) -and $stateClean
    $probeErrText = ""
    if (Test-Path -LiteralPath $probeErr) { $probeErrText = Get-Content -LiteralPath $probeErr -Encoding UTF8 -Raw }
    $exeErrText = ""
    if (Test-Path -LiteralPath $exeErr) { $exeErrText = Get-Content -LiteralPath $exeErr -Encoding UTF8 -Raw }
    $result = [ordered]@{
        label = $Label
        platform = "windows"
        exe = $exePath
        run_dir = $runDir
        exit_code = $exitCode
        elapsed_seconds = $elapsed
        passed = [bool]$passed
        window_found = $windowFound
        title = $title
        title_ok = $titleOk
        width = $width
        height = $height
        geometry_ok = $geometryOk
        closed_cleanly = $closedOk
        state_clean = $stateClean
        screenshots_present = $screensOk
        probe_report_file = $reportPath
        probe_stderr_file = $probeErr
        probe_stderr_length = $probeErrText.Length
        exe_stderr_file = $exeErr
        exe_stderr_length = $exeErrText.Length
        created_files = $created
        sentinel_exists = (Test-Path -LiteralPath $sentinel)
        quarantine_exists = (Test-Path -LiteralPath $quarantine)
    }
    $json = $result | ConvertTo-Json -Depth 10
    Set-Content -LiteralPath (Join-Path $runDir "result.json") -Value $json -Encoding UTF8
    Write-Output $json
    if ($passed) { $finalExit = 0 } else { $finalExit = 1 }
} catch {
    Write-Output ("NATIVE_SCRIPT_ERROR: " + $_.Exception.Message)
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
