# start_site_tunnel.ps1 - SSH tunnel for site_tgach (8088 -> 127.0.0.1:8000)
$ErrorActionPreference = "Continue"

$sshHost = "root@138.124.116.76"
$logPath = "C:\dev\dvachbot\logs\site_tunnel.log"
$sshArgs = @(
    "-N",
    "-4",
    "-i", "C:\Tools\site_tunnel_key",
    "-o", "BatchMode=yes",
    "-o", "ServerAliveInterval=10",
    "-o", "ServerAliveCountMax=3",
    "-o", "ExitOnForwardFailure=yes",
    "-o", "StrictHostKeyChecking=no",
    "-o", "UserKnownHostsFile=C:\Tools\site_known_hosts",
    "-o", "TCPKeepAlive=yes",
    "-o", "ConnectTimeout=10",
    "-R", "127.0.0.1:8088:127.0.0.1:8000",
    $sshHost
)

$retryDelay = 2
$maxDelay = 20

while ($true) {
    $startTime = [DateTime]::UtcNow
    $startBanner = "--- [$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] START SSH TUNNEL (8088 -> 127.0.0.1:8000) ---"
    Write-Host $startBanner -ForegroundColor Green
    $startBanner | Out-File -FilePath $logPath -Append -Encoding utf8
    & ssh.exe $sshArgs 2>&1 | ForEach-Object {
        "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] $_"
    } | Out-File -FilePath $logPath -Append -Encoding utf8
    $exitCode = $LASTEXITCODE
    $duration = ([DateTime]::UtcNow - $startTime).TotalSeconds
    $exitBanner = "--- [$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] TUNNEL EXITED (code: $exitCode, uptime: $([int]$duration)s) ---"
    Write-Host $exitBanner -ForegroundColor Yellow
    $exitBanner | Out-File -FilePath $logPath -Append -Encoding utf8
    if ($duration -gt 60) { $retryDelay = 2 } else { $retryDelay = [Math]::Min($retryDelay * 2, $maxDelay) }
    Start-Sleep -Seconds $retryDelay
}