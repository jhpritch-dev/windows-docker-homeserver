# backup-immich-db.ps1
# Backs up the Immich PostgreSQL database to a timestamped SQL file.
# Run before upgrades or on a schedule via Task Scheduler.
#
# Usage:
#   .\scripts\backup-immich-db.ps1                     # Backs up to F:\Backups\immich\
#   .\scripts\backup-immich-db.ps1 -Destination D:\    # Custom destination

param(
    [string]$Destination = "F:\Backups\immich"
)

$timestamp = Get-Date -Format "yyyy-MM-dd_HHmmss"
$filename = "immich_db_${timestamp}.sql"

# Create destination if needed
if (!(Test-Path $Destination)) {
    New-Item -ItemType Directory -Force -Path $Destination | Out-Null
}

$filepath = Join-Path $Destination $filename

Write-Host "Backing up Immich database..." -ForegroundColor Cyan
Write-Host "Destination: $filepath" -ForegroundColor DarkGray

# Check if container is running
$running = docker ps --filter "name=immich-postgres" --format "{{.Names}}" 2>$null
if (!$running) {
    Write-Host "ERROR: immich-postgres container is not running." -ForegroundColor Red
    exit 1
}

# Run pg_dump
docker exec immich-postgres pg_dump -U immich immich > $filepath 2>$null

if ($LASTEXITCODE -eq 0 -and (Test-Path $filepath)) {
    $size = [math]::Round((Get-Item $filepath).Length / 1MB, 1)
    Write-Host "Backup complete: $filename ($size MB)" -ForegroundColor Green

    # Clean up backups older than 30 days
    $cutoff = (Get-Date).AddDays(-30)
    $old = Get-ChildItem $Destination -Filter "immich_db_*.sql" |
           Where-Object { $_.LastWriteTime -lt $cutoff }
    if ($old) {
        $old | Remove-Item -Force
        Write-Host "Cleaned up $($old.Count) backup(s) older than 30 days." -ForegroundColor DarkGray
    }
} else {
    Write-Host "ERROR: Backup failed." -ForegroundColor Red
    if (Test-Path $filepath) { Remove-Item $filepath -Force }
    exit 1
}
