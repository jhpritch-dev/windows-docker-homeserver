# status.ps1
# Shows the status and resource usage of all containers in the stack.

Write-Host "=== Container Status ===" -ForegroundColor Cyan
Write-Host ""
docker compose ps --format "table {{.Name}}\t{{.Status}}\t{{.Ports}}"

Write-Host ""
Write-Host "=== Resource Usage ===" -ForegroundColor Cyan
Write-Host ""
docker stats --no-stream --format "table {{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.MemPerc}}"

Write-Host ""
Write-Host "=== Disk Usage ===" -ForegroundColor Cyan
Write-Host ""
docker system df
