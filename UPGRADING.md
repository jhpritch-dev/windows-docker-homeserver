# Upgrading Guide

## Routine Updates (Patch Releases)

For minor/patch updates (e.g., v2.5.0 → v2.5.6):

```powershell
# Back up database first
.\scripts\backup-immich-db.ps1

# Pull new images and restart
docker compose pull
docker compose down
docker compose up -d

# Verify
docker compose ps
docker logs immich-server --tail 20
```

## Immich Major Version Upgrades

Major Immich upgrades (e.g., v2.4 → v2.5) can involve database migrations and breaking changes. Follow this checklist:

### Pre-Upgrade Checklist

1. **Read the release notes** at https://github.com/immich-app/immich/releases
2. **Check for breaking changes** at https://github.com/immich-app/immich/discussions?discussions_q=label%3Achangelog%3Abreaking-change
3. **Back up the database:**
   ```powershell
   .\scripts\backup-immich-db.ps1
   ```
4. **Note your current version:**
   ```powershell
   docker logs immich-server --tail 5 | Select-String "Immich"
   ```

### Upgrade Procedure

1. Update the image tags in `docker-compose.yml`
2. Check if the official `docker-compose.yml` has changed (especially the Postgres image):
   https://github.com/immich-app/immich/blob/main/docker/docker-compose.yml
3. Pull and restart:
   ```powershell
   docker compose pull
   docker compose down
   docker compose up -d
   docker logs immich-server -f
   ```

### Post-Upgrade Verification

- Check the web UI loads at http://localhost:2284
- Verify the version in **Administration → Server Info**
- Confirm photos are accessible and thumbnails load
- Check that machine learning is connected:
  ```powershell
  docker logs immich-server --tail 30 | Select-String "MachineLearning"
  ```

### Rollback

If something goes wrong:

```powershell
# Stop everything
docker compose down

# Revert image tags in docker-compose.yml to the previous version

# Restore the database (if migrations ran)
Get-Content F:\Backups\immich\immich_db_TIMESTAMP.sql | docker exec -i immich-postgres psql -U immich immich

# Start with old version
docker compose up -d
```

## Known Windows/Docker Issues

### Redis Job Queue Conflicts

After major Immich upgrades, stale Redis data can cause startup failures. Fix:

```powershell
docker exec immich-redis redis-cli FLUSHALL
docker compose restart immich-server
```

### VectorChord / pgvecto.rs Migration

If upgrading from the old `tensorchord/pgvecto-rs` Postgres image to `ghcr.io/immich-app/postgres`, the new image handles VectorChord preloading automatically. Remove any custom `command:` blocks from the postgres service — the health check and shared_preload_libraries are built into the image.

The first startup after switching may take several minutes as VectorChord reindexes your library. Watch for:

```
Reindexing clip_index
Reindexing face_index
```

This is normal. Don't interrupt it.

### `.immich` Directory Marker

Immich v2.5+ requires a `.immich` file in the upload directory root. If the server fails to start with directory-related errors, create it manually:

```powershell
# Inside WSL or via Docker
docker exec immich-server touch /usr/src/app/upload/.immich
```

### VHDX Growth

After pulling many images or rebuilding containers, the Docker Desktop VHDX grows but doesn't auto-shrink. Run the trim script periodically:

```powershell
# Clean up Docker first
docker system prune -a
docker image prune -a

# Then compact (run as Administrator — stops Docker temporarily)
.\scripts\trim-docker-vhdx.ps1
```

## PostgreSQL Backup & Restore

### Manual Backup

```powershell
docker exec immich-postgres pg_dump -U immich immich > backup.sql
```

### Restore from Backup

```powershell
# Stop the server (keep postgres running)
docker compose stop immich-server immich-machine-learning

# Drop and recreate the database
docker exec immich-postgres psql -U immich -c "DROP DATABASE immich;"
docker exec immich-postgres psql -U immich -c "CREATE DATABASE immich;"

# Restore
Get-Content backup.sql | docker exec -i immich-postgres psql -U immich immich

# Restart everything
docker compose up -d
```
