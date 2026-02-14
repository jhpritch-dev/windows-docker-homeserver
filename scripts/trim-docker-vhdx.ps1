# trim-docker-vhdx.ps1
# Compacts the Docker Desktop WSL VHDX to reclaim unused disk space
# Run as Administrator

$vhdxPath = "F:\DockerDesktop\disk\docker_data.vhdx"

if (!(Test-Path $vhdxPath)) {
    Write-Host "VHDX not found at $vhdxPath" -ForegroundColor Red
    exit 1
}

$sizeBefore = [math]::Round((Get-Item $vhdxPath).Length / 1GB, 2)
Write-Host "Current VHDX size: ${sizeBefore} GB" -ForegroundColor Yellow

# Stop Docker and WSL
Write-Host "Stopping Docker Desktop..." -ForegroundColor Cyan
Stop-Process -Name "Docker Desktop" -Force -ErrorAction SilentlyContinue
Start-Sleep -Seconds 5
Write-Host "Shutting down WSL..." -ForegroundColor Cyan
wsl --shutdown
Start-Sleep -Seconds 5

# Compact the VHDX
Write-Host "Compacting VHDX (this may take a few minutes)..." -ForegroundColor Cyan
@"
select vdisk file="$vhdxPath"
attach vdisk readonly
compact vdisk
detach vdisk
exit
"@ | diskpart

$sizeAfter = [math]::Round((Get-Item $vhdxPath).Length / 1GB, 2)
$saved = [math]::Round($sizeBefore - $sizeAfter, 2)

Write-Host "`nDone!" -ForegroundColor Green
Write-Host "Before: ${sizeBefore} GB" -ForegroundColor Yellow
Write-Host "After:  ${sizeAfter} GB" -ForegroundColor Yellow
Write-Host "Saved:  ${saved} GB" -ForegroundColor Green

Write-Host "`nRestart Docker Desktop when ready." -ForegroundColor Cyan
