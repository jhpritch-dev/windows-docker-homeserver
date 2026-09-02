# paperless-kb-bridge

Sidecar that polls Paperless-ngx for newly-added documents and uploads them to `bifrost-kb`
for RAG indexing. This is the ingestion path for household / personal / non-work documents.

    paperless-ngx  ->  paperless-kb-bridge  ->  bifrost-kb (:8090)  ->  proj_paperless

It is NOT the same path as `kb_runner.py`'s `--tier household`, which is a separate CLI ingester
whose configured root has not existed since 2026-08-14. Personal documents flow through the HTTP
service here.

## Why this directory exists

The `paperless-kb-bridge:1.0` image had **no build context anywhere on disk**. It was
unreproducible: the only copy of its source was the layer inside the image. This Dockerfile was
reconstructed on 2026-08-18 from `docker image history paperless-kb-bridge:1.0`, which showed
exactly `WORKDIR /app`, `pip install httpx`, `COPY paperless_kb_bridge.py .`, and the CMD.

The context lives beside `docker-compose.yml` on purpose -- the compose file is what pins the
image tag, and separating the two is how 1.0's source went missing in the first place.

## Build and deploy

    cd F:\DockerDesktop\paperless-kb-bridge
    docker build -t paperless-kb-bridge:1.1 .

    cd F:\DockerDesktop
    # bump `image:` in docker-compose.yml, then:
    docker compose up -d --no-deps paperless-kb-bridge

Compose pins `image:` only, with no `build:` stanza, so a rebuild is deliberate rather than a
side effect of `up`. Adding `build: ./paperless-kb-bridge` would make it automatic; that is a
reasonable change but it has not been made.

## Configuration

Set in `docker-compose.yml`; secrets come from `.env` via `${...}` references (`.env` is
gitignored and untracked -- keep it that way).

| var | meaning |
|---|---|
| `PAPERLESS_URL` / `PAPERLESS_USER` / `PAPERLESS_PASSWORD` | Paperless API + basic auth |
| `BIFROST_KB_URL` | bifrost-kb base URL |
| `BIFROST_KB_PROJECT` | KB project to index into (default `paperless`) |
| `POLL_INTERVAL` | seconds between polls (default 60) |
| `STATE_FILE` | watermark path (default `/data/last_sync.txt`, bind-mounted to `L:/docker/paperless-kb-bridge`) |
| `FORCE_BACKFILL` | `1` to re-walk every document once on start |
| `MAX_BACKFILL_PAGES` | safety bound on backfill pagination (default 200 = 10k docs) |

## Version history

### 1.1 -- 2026-08-18

Three defects fixed. None had bitten yet ONLY because Paperless held zero documents; all three
would have on the first real load.

1. **No backfill.** `load_last_sync()` defaulted to "24 hours ago" when the state file was
   missing, so documents added while the bridge was down -- and every document predating its
   first run -- were skipped permanently. An absent watermark now means EPOCH: index everything.
   Safe to repeat because `bifrost-kb /upload` was **measured** idempotent on 2026-08-18
   (three identical uploads produced one chunk, not three).
2. **Watermark only persisted on a hit.** `save_last_sync()` ran only when a document was found,
   so with an empty corpus the state file was never created and the in-memory watermark sat
   frozen at start-time-minus-24h for days. It is now written after every successful poll.
3. **Watermark advanced past failures.** The loop set `latest` from `doc["added"]` whether or not
   the upload succeeded, so one failed document was stepped over and never retried -- a silently
   incomplete corpus. The watermark now holds at the first failure and the next poll resumes
   there.

Also added paginated backfill so a first run completes in one pass rather than 50 documents per
minute, bounded by `MAX_BACKFILL_PAGES` and **logging loudly if it truncates** -- a capped
backfill that looks complete is worse than one that stops noisily.

**Verified on deploy:** the log reported `first run, backfilling from the beginning`, the query
watermark moved from a frozen `2026-08-13` to `added__date__gt=1970-01-01`, and
`last_sync.txt` was created after a poll that found ZERO documents -- the exact case where the
old code wrote nothing.

**NOT yet verified:** the backfill's actual document-walking and the failure-hold cannot be
exercised while Paperless holds 0 documents. Watch the first real load rather than assuming.

### 1.0

Original. Source existed only inside the image.
