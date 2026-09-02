<#
.SYNOPSIS
  Cut bifrost-kb / bifrost-execsvc over to their provenance-labelled images, with verification.

.DESCRIPTION
  Both images were rebuilt 2026-09-02 from committed build contexts (this repo @ 75290b3) and
  their /app contents were verified byte-identical to what was already running -- the ONLY
  intended change is that the image now carries org.opencontainers.image.revision, which is
  what the canary invariant image_source_in_git checks.

  bifrost-execsvc's run configuration previously existed NOWHERE except the Docker daemon: it
  is not in docker-compose.yml and there was no run script. It is reproduced verbatim below
  from `docker inspect` of the v5 container -- including the static IP, which matters because
  bifrost-sandbox is an internal network and 172.31.240.240:8000 is how the k3d node reaches
  the sandbox. Losing that address silently breaks the router's execution path.

  bifrost-kb is declared in docker-compose.yml but the LIVE container was hand-run (it carries
  no com.docker.compose.* labels), which is why `docker compose up -d` hits a name conflict
  instead of recreating it. Renaming the old container lets compose adopt the service properly,
  which also fixes the standing drift where compose said 1.18 while 1.19 was running.
  Verified before writing this: compose and the live container agree on all 14 env vars.

  The previous container is RENAMED, never removed, so rollback is a rename away.

.EXAMPLE
  .\cutover-provenance.ps1 -Service execsvc
  .\cutover-provenance.ps1 -Service kb
#>
[CmdletBinding()]
param([Parameter(Mandatory)][ValidateSet('kb','execsvc','both')][string]$Service)
$ErrorActionPreference = 'Stop'

function Probe-Sandbox {
  docker run --rm --network bifrost-sandbox python:3.11.15-slim python -c @"
import urllib.request
try:
    r = urllib.request.urlopen('http://172.31.240.240:8000/healthz', timeout=8)
    print('  sandbox HTTP', r.status, r.read().decode()[:80])
except Exception as e:
    print('  sandbox UNREACHABLE:', type(e).__name__, e)
"@
}

function Cutover-Execsvc {
  Write-Host "`n=== bifrost-execsvc : v5 -> v6 ===" -ForegroundColor Cyan
  Write-Host "before:"; Probe-Sandbox
  $curTag = (docker inspect bifrost-execsvc --format '{{.Config.Image}}').Trim() -replace '.*:', ''
  $rollback = "bifrost-execsvc-$curTag-rollback"
  if (docker ps -a --format '{{.Names}}' | Where-Object { $_ -eq $rollback }) {
    $rollback = "$rollback-$((docker inspect bifrost-execsvc --format '{{.Id}}').Substring(0,6))"
  }
  docker stop bifrost-execsvc | Out-Null
  docker rename bifrost-execsvc $rollback
  Write-Host "  old container ($curTag) kept as $rollback (stopped)"
  docker run -d `
    --name bifrost-execsvc `
    --restart unless-stopped `
    --network bifrost-sandbox --ip 172.31.240.240 `
    --user 1000:1000 `
    --memory 512m --cpus 0.5 `
    --read-only `
    --cap-drop ALL `
    --security-opt no-new-privileges `
    --tmpfs /tmp:size=64m `
    --tmpfs /var/tmp:size=16m `
    bifrost-aio-sandbox:v6 | Out-Null
  Start-Sleep -Seconds 6
  Write-Host "after:"; Probe-Sandbox
  docker ps --filter name=bifrost-execsvc --format "  {{.Names}}  {{.Image}}  {{.Status}}"
}

function Cutover-Kb {
  # Read the CURRENT tag before anything moves, so the banner reports reality rather than
  # a hardcoded pair. The old banner said "1.19 -> 1.20" on every run, including the run
  # that actually went 1.21 -> 1.22.
  $curTagPreview = (docker inspect bifrost-kb --format '{{.Config.Image}}').Trim()
  $target = (Select-String -Path "$PSScriptRoot\docker-compose.yml" -Pattern 'image: (bifrost/knowledge-base:\S+)').Matches[0].Groups[1].Value
  Write-Host "`n=== bifrost-kb : $curTagPreview -> $target ===" -ForegroundColor Cyan
  $before = (Invoke-WebRequest -UseBasicParsing -TimeoutSec 10 http://192.168.2.4:8091/projects).Content
  Write-Host "  before: $($before.Length) bytes of /projects"
  # Rollback name is DERIVED from the tag being replaced, not hardcoded: the first cutover
  # created bifrost-kb-119-rollback, so a second one collided on the name and would have
  # failed mid-cutover with the service already stopped.
  $curTag = (docker inspect bifrost-kb --format '{{.Config.Image}}').Trim() -replace '.*:', ''
  $rollback = "bifrost-kb-$($curTag -replace '\.', '')-rollback"
  if (docker ps -a --format '{{.Names}}' | Where-Object { $_ -eq $rollback }) {
    $rollback = "$rollback-$((docker inspect bifrost-kb --format '{{.Id}}').Substring(0,6))"
  }
  docker stop bifrost-kb | Out-Null
  docker rename bifrost-kb $rollback
  Write-Host "  old container ($curTag) kept as $rollback (stopped)"
  # $PSScriptRoot, NOT $MyInvocation.MyCommand.Path: inside a function the latter describes
  # the FUNCTION and its .Path is null, so Split-Path threw -- after the container had
  # already been stopped and renamed. The service was left down mid-cutover. $PSScriptRoot
  # is the script's directory in every scope.
  Push-Location $PSScriptRoot
  try { docker compose up -d bifrost-kb } finally { Pop-Location }
  Write-Host "  waiting for the reranker model to load..."
  for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Seconds 5
    try {
      $after = (Invoke-WebRequest -UseBasicParsing -TimeoutSec 8 http://192.168.2.4:8091/projects).Content
      Write-Host "  after : $($after.Length) bytes of /projects"
      if ($after -eq $before) { Write-Host "  /projects IDENTICAL to pre-cutover" -ForegroundColor Green }
      else { Write-Warning "  /projects CHANGED -- compare before trusting the cutover" }
      break
    } catch { }
  }
  docker ps --filter name=bifrost-kb --format "  {{.Names}}  {{.Image}}  {{.Status}}"
}

if ($Service -in 'execsvc','both') { Cutover-Execsvc }
if ($Service -in 'kb','both')      { Cutover-Kb }

Write-Host "`n=== revision labels now live ===" -ForegroundColor Cyan
docker ps --format "{{.Names}}`t{{.Image}}" | ForEach-Object {
  $n, $i = $_ -split "`t"
  if ($i -match 'bifrost|kb-bridge|sandbox') {
    $rev = docker inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' $i 2>$null
    "  {0,-24} {1,-32} revision={2}" -f $n, $i, $(if ($rev) { $rev } else { '<none>' })
  }
}
Write-Host "`nIf all four read a revision, tell Claude and it will clear the last two ledger entries."
