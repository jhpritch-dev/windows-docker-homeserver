"""
paperless_kb_bridge.py
======================
Polls Paperless-ngx API for newly-added documents and uploads them
to bifrost-kb for RAG indexing.

Runs as a sidecar service in Docker Compose alongside paperless-ngx
and bifrost-kb. Both are on the same Docker bridge network.

Environment variables:
  PAPERLESS_URL       -- Paperless base URL (default: http://paperless-ngx:8000)
  PAPERLESS_USER      -- Paperless admin username
  PAPERLESS_PASSWORD  -- Paperless admin password
  BIFROST_KB_URL      -- bifrost-kb base URL (default: http://bifrost-kb:8090)
  BIFROST_KB_PROJECT  -- KB project to index into (default: paperless)
  POLL_INTERVAL       -- Seconds between polls (default: 60)
  STATE_FILE          -- Path to last-sync state file (default: /data/last_sync.txt)
  FORCE_BACKFILL      -- "1" to re-walk every document once on start (default: off)
  MAX_BACKFILL_PAGES  -- Safety bound on backfill pagination (default: 200 = 10k docs)

2026-08-18 -- three defects fixed. All three were found by inspection while verifying the
pipeline; none had bitten yet only because Paperless held zero documents, and all three would
have on the first real load.

  1. NO BACKFILL. load_last_sync() defaulted to "24 hours ago" whenever the state file was
     missing, so documents added while the bridge was down -- and every document predating its
     first run -- were skipped permanently and never revisited. Now the default is EPOCH, i.e.
     an absent watermark means "index everything". This is safe to repeat: bifrost-kb /upload
     is idempotent, measured 2026-08-18 (three identical uploads -> one chunk, not three).

  2. WATERMARK ONLY PERSISTED ON A HIT. save_last_sync() ran only when a document was found,
     so with an empty corpus /data/last_sync.txt was never created at all and the in-memory
     watermark sat frozen at start-time-minus-24h for days. It is now written after every
     successful poll, so a restart resumes instead of re-deriving.

  3. WATERMARK ADVANCED PAST FAILURES. The old loop set `latest` from doc["added"] whether or
     not the upload succeeded, so one failed document was stepped over and never retried --
     a silently incomplete corpus, which is the failure mode hardest to notice. The watermark
     now stops at the first failure and the next poll resumes from there.
"""

import os
import time
import logging
import httpx
from pathlib import Path
from datetime import datetime, timezone

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)
log = logging.getLogger("paperless-kb-bridge")

PAPERLESS_URL      = os.getenv("PAPERLESS_URL",      "http://paperless-ngx:8000")
PAPERLESS_USER     = os.getenv("PAPERLESS_USER",     "")
PAPERLESS_PASSWORD = os.getenv("PAPERLESS_PASSWORD", "")
BIFROST_KB_URL     = os.getenv("BIFROST_KB_URL",     "http://bifrost-kb:8090")
BIFROST_KB_PROJECT = os.getenv("BIFROST_KB_PROJECT", "paperless")
POLL_INTERVAL      = int(os.getenv("POLL_INTERVAL",  "60"))
STATE_FILE         = Path(os.getenv("STATE_FILE",    "/data/last_sync.txt"))
FORCE_BACKFILL     = os.getenv("FORCE_BACKFILL", "").strip() in ("1", "true", "yes")
MAX_BACKFILL_PAGES = int(os.getenv("MAX_BACKFILL_PAGES", "200"))

# An absent watermark means "nothing has ever been indexed", so start from the beginning of
# time rather than from 24 hours ago. See defect 1 in the module docstring.
EPOCH = "1970-01-01T00:00:00+00:00"


def load_last_sync() -> str:
    """Load last sync timestamp (ISO). Absent state file => EPOCH => full backfill."""
    if FORCE_BACKFILL:
        log.info("FORCE_BACKFILL set -- walking every document from the beginning")
        return EPOCH
    if STATE_FILE.exists():
        ts = STATE_FILE.read_text().strip()
        if ts:
            return ts
        log.warning("state file %s is empty -- treating as never-synced", STATE_FILE)
    else:
        log.info("no state file at %s -- first run, backfilling from the beginning", STATE_FILE)
    return EPOCH


def save_last_sync(ts: str):
    """Persist the watermark. Called after EVERY successful poll, not only on a hit."""
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(ts)
    except Exception as e:
        # Worth shouting about: if this keeps failing, every restart re-walks the corpus.
        log.error(f"could not persist watermark to {STATE_FILE}: {e}")


def _fetch_page(url: str, params: dict) -> dict:
    r = httpx.get(url, params=params, auth=(PAPERLESS_USER, PAPERLESS_PASSWORD), timeout=30)
    r.raise_for_status()
    return r.json()


def get_new_documents(since: str, follow_pages: bool = False) -> list[dict]:
    """Documents added strictly after `since`, oldest first.

    follow_pages: during a backfill, walk every page in one pass instead of 50 per poll.
    """
    url = f"{PAPERLESS_URL}/api/documents/"
    params = {
        "ordering": "added",
        "page_size": 50,
        "added__date__gt": since[:10],  # API takes date only: YYYY-MM-DD
    }
    out: list[dict] = []
    try:
        page = _fetch_page(url, params)
        pages = 1
        while True:
            out.extend(page.get("results", []))
            nxt = page.get("next")
            if not (follow_pages and nxt):
                break
            if pages >= MAX_BACKFILL_PAGES:
                # Never truncate silently -- a capped backfill that looks complete is worse
                # than one that stops loudly.
                log.warning(
                    "backfill hit MAX_BACKFILL_PAGES=%d (%d docs). MORE REMAIN and were NOT "
                    "fetched this pass; the watermark will advance and the next poll continues.",
                    MAX_BACKFILL_PAGES, len(out))
                break
            page = httpx.get(nxt, auth=(PAPERLESS_USER, PAPERLESS_PASSWORD), timeout=30).json()
            pages += 1
    except Exception as e:
        log.warning(f"Failed to fetch documents from Paperless: {e}")
        return []

    # The API filter is date-granular; enforce the real timestamp here.
    filtered = [doc for doc in out if doc.get("added", "") > since]
    filtered.sort(key=lambda d: d.get("added", ""))
    return filtered


def download_document_pdf(doc_id: int) -> bytes | None:
    """Download original PDF from Paperless."""
    url = f"{PAPERLESS_URL}/api/documents/{doc_id}/download/"
    try:
        r = httpx.get(
            url,
            auth=(PAPERLESS_USER, PAPERLESS_PASSWORD),
            timeout=60,
            follow_redirects=True,
        )
        r.raise_for_status()
        return r.content
    except Exception as e:
        log.warning(f"Failed to download doc {doc_id}: {e}")
        return None


def upload_to_kb(filename: str, content: bytes) -> bool:
    """Upload document bytes to bifrost-kb /upload endpoint."""
    url = f"{BIFROST_KB_URL}/upload"
    try:
        r = httpx.post(
            url,
            params={"project": BIFROST_KB_PROJECT},
            files={"file": (filename, content, "application/pdf")},
            timeout=300,
        )
        if r.status_code == 200:
            data = r.json()
            log.info(f"Indexed: {filename} - {data.get('chunks', '?')} chunks")
            return True
        else:
            log.warning(f"KB upload failed for {filename}: {r.status_code} {r.text[:200]}")
            return False
    except Exception as e:
        log.warning(f"KB upload error for {filename}: {e}")
        return False


def ensure_kb_project():
    """Create the paperless project in bifrost-kb if it doesn't exist."""
    try:
        r = httpx.post(
            f"{BIFROST_KB_URL}/projects",
            json={"name": BIFROST_KB_PROJECT},
            timeout=10,
        )
        if r.status_code in (200, 201):
            log.info(f"KB project '{BIFROST_KB_PROJECT}' ready")
        elif r.status_code == 400:
            pass  # Already exists
    except Exception as e:
        log.warning(f"Could not create KB project: {e}")


def poll_once(since: str, backfill: bool = False) -> str:
    """Poll for new docs, upload them. Returns the updated watermark.

    The watermark stops at the FIRST failure rather than skipping over it: documents arrive
    oldest-first, so advancing past a failed one would drop it permanently (defect 3).
    """
    docs = get_new_documents(since, follow_pages=backfill)
    if not docs:
        return since

    log.info("Found %d document(s) since %s%s",
             len(docs), since, " [BACKFILL]" if backfill else "")
    watermark = since
    stalled = False
    indexed = failed = 0

    for doc in docs:
        doc_id   = doc["id"]
        title    = doc.get("title", f"doc_{doc_id}")
        added    = doc.get("added", "")
        filename = f"paperless_{doc_id}_{title[:50].replace('/', '_')}.pdf"

        log.info(f"Processing: [{doc_id}] {title}")
        content = download_document_pdf(doc_id)
        ok = bool(content) and upload_to_kb(filename, content)

        if ok:
            indexed += 1
            if not stalled and added > watermark:
                watermark = added
        else:
            failed += 1
            if not stalled:
                stalled = True
                log.warning(
                    "document %s failed; holding the watermark at %s so it is retried "
                    "rather than skipped", doc_id, watermark)

    log.info("poll complete: %d indexed, %d failed, watermark %s",
             indexed, failed, watermark)
    return watermark


def main():
    log.info("=" * 50)
    log.info("Paperless -> bifrost-kb bridge starting")
    log.info(f"  Paperless: {PAPERLESS_URL}")
    log.info(f"  bifrost-kb: {BIFROST_KB_URL}")
    log.info(f"  Project: {BIFROST_KB_PROJECT}")
    log.info(f"  Poll interval: {POLL_INTERVAL}s")
    log.info(f"  State file: {STATE_FILE}")
    log.info("=" * 50)

    if not PAPERLESS_USER or not PAPERLESS_PASSWORD:
        log.error("PAPERLESS_USER and PAPERLESS_PASSWORD must be set")
        raise SystemExit(1)

    log.info("Waiting 30s for services to start...")
    time.sleep(30)

    ensure_kb_project()
    since = load_last_sync()
    backfill_pending = (since == EPOCH)
    log.info(f"Starting sync from: {since}"
             + ("  (BACKFILL PASS)" if backfill_pending else ""))

    while True:
        try:
            new_since = poll_once(since, backfill=backfill_pending)
            backfill_pending = False
            since = new_since
            # Persist every poll, not only on a hit (defect 2). Cheap, and it is what makes
            # a restart resume instead of re-deriving the watermark from the clock.
            save_last_sync(since)
        except Exception as e:
            log.error(f"Poll error: {e}")
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
