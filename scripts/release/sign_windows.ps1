param(
    [Parameter(Mandatory = $true)]
    [string]$Path
)

$ErrorActionPreference = "Stop"
$certificateBase64 = $env:WINDOWS_SIGNING_PFX_BASE64
$certificatePassword = $env:WINDOWS_SIGNING_PFX_PASSWORD
$rootCertificateBase64 = $env:WINDOWS_SIGNING_ROOT_CERT_BASE64
$allowUnsigned = $env:WINDOWS_SIGNING_ALLOW_UNSIGNED -eq "1"

if ([string]::IsNullOrWhiteSpace($certificateBase64)) {
    if ($allowUnsigned) {
        Write-Host "WINDOWS_SIGNING_PFX_BASE64 is not configured; leaving installer unsigned (explicitly allowed)."
        exit 0
    }
    throw ("WINDOWS_SIGNING_PFX_BASE64 is not configured; refusing to publish an unsigned installer. " +
        "Configure the signing certificate in the repository secrets, or set WINDOWS_SIGNING_ALLOW_UNSIGNED=1 " +
        "to publish an unsigned build on purpose.")
}
if ([string]::IsNullOrWhiteSpace($certificatePassword)) {
    throw "WINDOWS_SIGNING_PFX_PASSWORD must be configured when a signing certificate is supplied."
}

$resolvedInstaller = (Resolve-Path -LiteralPath $Path).Path
$pfxPath = Join-Path $env:RUNNER_TEMP "bandscope-signing.pfx"
$rootPath = Join-Path $env:RUNNER_TEMP "bandscope-signing-root.cer"
$rootThumbprint = ""
$timestampUrl = if ([string]::IsNullOrWhiteSpace($env:WINDOWS_TIMESTAMP_URL)) {
    "http://timestamp.digicert.com"
} else {
    $env:WINDOWS_TIMESTAMP_URL
}

try {
    [System.IO.File]::WriteAllBytes(
        $pfxPath,
        [System.Convert]::FromBase64String($certificateBase64)
    )

    $kitsRoot = "${env:ProgramFiles(x86)}\Windows Kits\10\bin"
    $signTool = Get-ChildItem -LiteralPath $kitsRoot -Filter signtool.exe -Recurse -ErrorAction SilentlyContinue |
        Where-Object { $_.FullName -match '\\x64\\signtool\.exe$' } |
        Sort-Object FullName -Descending |
        Select-Object -First 1 -ExpandProperty FullName
    if (-not $signTool) {
        throw "signtool.exe was not found on the GitHub Actions runner."
    }

    if (-not [string]::IsNullOrWhiteSpace($rootCertificateBase64)) {
        # 自签证书链：本机不信任该根时 signtool verify /pa 必然失败，
        # 所以先把根证书装进本机信任库（验证完再移除）。
        [System.IO.File]::WriteAllBytes(
            $rootPath,
            [System.Convert]::FromBase64String($rootCertificateBase64)
        )
        $certificate = New-Object System.Security.Cryptography.X509Certificates.X509Certificate2($rootPath)
        $rootThumbprint = $certificate.Thumbprint
        certutil -f -addstore Root $rootPath | Out-Null
        if ($LASTEXITCODE -ne 0) {
            certutil -user -f -addstore Root $rootPath | Out-Null
            if ($LASTEXITCODE -ne 0) {
                throw "Failed to trust the signing root certificate on this machine."
            }
        }
        Write-Host "Trusted the signing root certificate $rootThumbprint for verification."
    }

    & $signTool sign /fd SHA256 /td SHA256 /tr $timestampUrl /f $pfxPath /p $certificatePassword $resolvedInstaller
    if ($LASTEXITCODE -ne 0) {
        throw "signtool sign failed with exit code $LASTEXITCODE."
    }

    & $signTool verify /pa /v $resolvedInstaller
    if ($LASTEXITCODE -ne 0) {
        throw "signtool verification failed with exit code $LASTEXITCODE."
    }
} finally {
    Remove-Item -LiteralPath $pfxPath -Force -ErrorAction SilentlyContinue
    if ($rootThumbprint) {
        certutil -f -delstore Root $rootThumbprint | Out-Null
        certutil -user -f -delstore Root $rootThumbprint | Out-Null
        Remove-Item -LiteralPath $rootPath -Force -ErrorAction SilentlyContinue
    }
}
