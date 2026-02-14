# setup.ps1
# Creates required directories and validates environment before first run.
# Run from the repo root directory.

Write-Host "=== Windows Docker Home Server - Setup ===" -ForegroundColor Cyan
Write-Host ""

# Check for .env file
if (!(Test-Path ".env")) {
    if (Test-Path ".env.example") {
        Write-Host "No .env file found. Creating from .env.example..." -ForegroundColor Yellow
        Copy-Item .env.example .env
        Write-Host "IMPORTANT: Edit .env and set your passwords before starting!" -ForegroundColor Red
        Write-Host ""
    } else {
        Write-Host "ERROR: No .env or .env.example found. Are you in the repo root?" -ForegroundColor Red
        exit 1
    }
}

# Check for placeholder passwords
$envContent = Get-Content .env -Raw
if ($envContent -match "CHANGE_ME") {
    Write-Host "WARNING: Your .env file still contains default passwords (CHANGE_ME)." -ForegroundColor Red
    Write-Host "Edit .env and set real passwords before running 'docker compose up'." -ForegroundColor Red
    Write-Host ""
}

# Check Docker Desktop
$docker = Get-Process "Docker Desktop" -ErrorAction SilentlyContinue
if (!$docker) {
    Write-Host "WARNING: Docker Desktop doesn't appear to be running." -ForegroundColor Yellow
    Write-Host ""
}

# Load .env to read paths
$envVars = @{}
Get-Content .env | ForEach-Object {
    if ($_ -match '^\s*([^#][^=]+)=(.*)$') {
        $envVars[$matches[1].Trim()] = $matches[2].Trim()
    }
}

# Create SSD directories (L: drive)
$ssdDirs = @(
    "L:/docker/immich/pgdata",
    "L:/docker/immich/model-cache",
    "L:/docker/jellyfin/config",
    "L:/docker/duplicati/config",
    "L:/docker/owncloud/data",
    "L:/docker/musicassistant/config"
)

# Create cache directories (K: drive)
$cacheDirs = @(
    "K:/docker/jellyfin/cache"
)

# Home Assistant config
$haPaths = @()
if ($envVars["HOMEASSISTANT_CONFIG_PATH"]) {
    $haPaths += $envVars["HOMEASSISTANT_CONFIG_PATH"]
}

$allDirs = $ssdDirs + $cacheDirs + $haPaths

Write-Host "Creating directories..." -ForegroundColor Cyan
foreach ($dir in $allDirs) {
    if (!(Test-Path $dir)) {
        try {
            New-Item -ItemType Directory -Force -Path $dir | Out-Null
            Write-Host "  Created: $dir" -ForegroundColor Green
        } catch {
            Write-Host "  FAILED:  $dir - $($_.Exception.Message)" -ForegroundColor Red
        }
    } else {
        Write-Host "  Exists:  $dir" -ForegroundColor DarkGray
    }
}

# Validate media paths exist
Write-Host ""
Write-Host "Checking media paths..." -ForegroundColor Cyan
$mediaPaths = @("PHOTOS_PATH", "DOCUMENTS_PATH", "MUSIC_PATH")
foreach ($key in $mediaPaths) {
    $path = $envVars[$key]
    if ($path) {
        if (Test-Path $path) {
            Write-Host "  OK:      $key = $path" -ForegroundColor Green
        } else {
            Write-Host "  MISSING: $key = $path" -ForegroundColor Yellow
        }
    }
}

# Validate compose file
Write-Host ""
Write-Host "Validating docker-compose.yml..." -ForegroundColor Cyan
$composeCheck = docker compose config --quiet 2>&1
if ($LASTEXITCODE -eq 0) {
    Write-Host "  Compose file is valid." -ForegroundColor Green
} else {
    Write-Host "  Compose file has errors:" -ForegroundColor Red
    Write-Host "  $composeCheck" -ForegroundColor Red
}

Write-Host ""
Write-Host "=== Setup Complete ===" -ForegroundColor Cyan
Write-Host ""
Write-Host "Next steps:" -ForegroundColor White
Write-Host "  1. Edit .env and set all passwords" -ForegroundColor White
Write-Host "  2. docker compose pull" -ForegroundColor White
Write-Host "  3. docker compose up -d" -ForegroundColor White
Write-Host "  4. docker compose ps" -ForegroundColor White
Write-Host ""
