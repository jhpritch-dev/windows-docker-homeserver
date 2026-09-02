<#
.SYNOPSIS
  Build a hand-built image so it carries a TRUSTWORTHY org.opencontainers.image.revision label.

.DESCRIPTION
  The canary invariant `image_source_in_git` fails any of our images whose revision label is
  empty, "unknown", or ends in "-dirty". The point is not the label -- it is that the label
  must not be able to lie. So this script refuses to stamp a clean commit onto a build whose
  context has uncommitted changes; in that case it stamps "<sha>-dirty", which the guard then
  rejects on purpose.

  The dirty check is scoped to the CONTEXT directory, not the whole repo. F:\DockerDesktop
  carries a long tail of unrelated local files (compose backups, .env.* copies), and gating on
  the whole tree would mean no image could ever be built with provenance.

.EXAMPLE
  .\build-provenance.ps1 -Context bifrost-execsvc -Tag bifrost-aio-sandbox:v6
#>
[CmdletBinding()]
param(
  [Parameter(Mandatory)][string]$Context,
  [Parameter(Mandatory)][string]$Tag,
  [switch]$AllowDirty
)
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $MyInvocation.MyCommand.Path
Push-Location $repo
try {
  if (-not (Test-Path (Join-Path $Context 'Dockerfile'))) { throw "no Dockerfile in context '$Context'" }

  $sha = (git rev-parse --short HEAD).Trim()
  if (-not $sha) { throw "not a git repo, or HEAD unreadable -- refusing to stamp a revision" }

  $dirty = @(git status --porcelain -- $Context) | Where-Object { $_ -match '\S' }
  if ($dirty.Count -gt 0) {
    Write-Warning "context '$Context' has $($dirty.Count) uncommitted change(s):"
    $dirty | ForEach-Object { Write-Warning "    $_" }
    if (-not $AllowDirty) {
      throw "refusing to stamp $sha onto a dirty context. Commit it, or pass -AllowDirty to stamp '$sha-dirty' (which the canary guard will correctly reject)."
    }
    $sha = "$sha-dirty"
  }

  Write-Host "building $Tag from $Context @ $sha" -ForegroundColor Cyan
  docker build --build-arg BIFROST_COMMIT=$sha -t $Tag $Context
  if ($LASTEXITCODE -ne 0) { throw "docker build failed ($LASTEXITCODE)" }

  $stamped = (docker inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' $Tag).Trim()
  if ($stamped -ne $sha) { throw "label verification FAILED: expected '$sha', image carries '$stamped'" }
  Write-Host "OK  $Tag  revision=$stamped" -ForegroundColor Green
}
finally { Pop-Location }
