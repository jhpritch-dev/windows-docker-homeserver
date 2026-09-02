"""
pk_kb_bridge.py
================
Polls a PK SMB share for new/modified markdown + document files and uploads
them to bifrost-kb's /upload endpoint for indexing into the bifrost-self
project.

Pattern is intentionally symmetric with paperless-kb-bridge:1.0 (same author,
same image base, same env-var idiom). The differences are:
  - source is a filesystem mount, not an HTTP API
  - target project is bifrost-self, not paperless
  - delete propagation is enabled (PK is canonical; deletions propagate)
  - .md files use server-side section chunking (pipeline.py v1.15+)

State schema:
  { "<rel_path>": {"mtime": float, "kb_name": "<flattened_filename>",
                   "fail_count": int} }

Environment variables (with defaults):
  BIFROST_KB_URL       http://bifrost-kb:8090
  BIFROST_KB_PROJECT   bifrost-self
  PK_ROOT              /data/pk
  POLL_INTERVAL        60                       (seconds)
  SETTLE_SECONDS       5                        (mtime must be stable this long)
  STATE_FILE           /data/state/last_sync.json
  INCLUDE_EXTENSIONS   *.md,*.pdf,*.docx,*.txt  (comma-separated globs)
  SKIP_PATTERNS        *.backup-*,*.tmp,.DS_Store,.git/*
  DELETE_PROPAGATION   yes                      (any of yes/true/1)
  FAILURE_THRESHOLD    5                        (skip file after N upload fails)
"""

import os
import time
import json
import logging
import fnmatch
import signal
import sys
from pathlib import Path

import httpx


# --- Config from environment --------------------------------------------------
PK_ROOT          = Path(os.getenv("PK_ROOT", "/data/pk"))
KB_URL           = os.getenv("BIFROST_KB_URL", "http://bifrost-kb:8090").rstrip("/")
PROJECT          = os.getenv("BIFROST_KB_PROJECT", "bifrost-self")
POLL_INTERVAL    = int(os.getenv("POLL_INTERVAL", "60"))
SETTLE_SECONDS   = int(os.getenv("SETTLE_SECONDS", "5"))
STATE_FILE       = Path(os.getenv("STATE_FILE", "/data/state/last_sync.json"))
INCLUDE_EXT      = [g.strip() for g in os.getenv("INCLUDE_EXTENSIONS", "*.md,*.pdf,*.docx,*.txt").split(",") if g.strip()]
SKIP_PATTERNS    = [p.strip() for p in os.getenv("SKIP_PATTERNS", "*.backup-*,*.tmp,.DS_Store,.git/*").split(",") if p.strip()]
DELETE_PROP      = os.getenv("DELETE_PROPAGATION", "yes").lower() in ("yes", "true", "1")
FAILURE_THRESHOLD = int(os.getenv("FAILURE_THRESHOLD", "5"))


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("pk-kb-bridge")


# --- Shutdown handling --------------------------------------------------------
_shutdown = False

def _handle_signal(signum, _frame):
    global _shutdown
    _shutdown = True
    log.info(f"Received signal {signum}; will exit after current scan")

signal.signal(signal.SIGTERM, _handle_signal)
signal.signal(signal.SIGINT, _handle_signal)


# --- State helpers ------------------------------------------------------------
def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception as e:
            log.error(f"State corrupt ({e}); starting fresh and backing up to {STATE_FILE}.corrupt")
            try:
                STATE_FILE.rename(STATE_FILE.with_suffix(".corrupt"))
            except Exception:
                pass
    return {}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(STATE_FILE)


# --- File filters -------------------------------------------------------------
def included(rel: Path) -> bool:
    """True if the relative path matches an include glob and no skip pattern."""
    name = rel.name
    rel_str = str(rel).replace("\\", "/")
    if not any(fnmatch.fnmatch(name, g) for g in INCLUDE_EXT):
        return False
    for pat in SKIP_PATTERNS:
        if fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(rel_str, pat):
            return False
    return True


def flatten(rel: Path) -> str:
    """dispatch-journal/foo.md -> dispatch-journal__foo.md (collision-resistant)."""
    return "__".join(rel.parts)


def mtime_settled(p: Path) -> bool:
    """Verify mtime is stable over SETTLE_SECONDS (avoid uploading mid-write)."""
    try:
        m1 = p.stat().st_mtime
    except OSError:
        return False
    time.sleep(SETTLE_SECONDS)
    try:
        return p.stat().st_mtime == m1
    except OSError:
        return False


# --- KB I/O -------------------------------------------------------------------
def upload(rel: Path, kb_name: str) -> bool:
    src = PK_ROOT / rel
    try:
        data = src.read_bytes()
    except Exception as e:
        log.warning(f"Read failed {rel}: {e}")
        return False
    try:
        r = httpx.post(
            f"{KB_URL}/upload",
            params={"project": PROJECT},
            files={"file": (kb_name, data, "application/octet-stream")},
            timeout=300,
        )
    except Exception as e:
        log.warning(f"Upload error {rel}: {e}")
        return False
    if r.status_code == 200:
        body = r.json()
        log.info(f"Indexed {kb_name}: chunks={body.get('chunks', '?')}")
        return True
    log.warning(f"Upload failed {kb_name}: {r.status_code} {r.text[:200]}")
    return False


def delete_from_kb(kb_name: str) -> bool:
    try:
        r = httpx.delete(
            f"{KB_URL}/documents/{kb_name}",
            params={"project": PROJECT},
            timeout=60,
        )
    except Exception as e:
        log.warning(f"Delete error {kb_name}: {e}")
        return False
    if r.status_code == 200:
        body = r.json()
        log.info(f"Deleted from KB: {kb_name} (chunks_removed={body.get('chunks_removed','?')})")
        return True
    if r.status_code == 404:
        return True  # already gone -> treat as success
    log.warning(f"Delete failed {kb_name}: {r.status_code} {r.text[:200]}")
    return False


def ensure_project() -> None:
    """Create proj_bifrost-self if it doesn't already exist. Idempotent."""
    try:
        r = httpx.post(
            f"{KB_URL}/projects",
            json={"name": PROJECT},
            timeout=10,
        )
        if r.status_code in (200, 201):
            log.info(f"KB project ensured: {PROJECT}")
        elif r.status_code == 400:
            pass  # already exists
        else:
            log.warning(f"ensure_project unexpected status: {r.status_code}")
    except Exception as e:
        log.warning(f"ensure_project failed: {e}")


# --- Main scan ----------------------------------------------------------------
def scan_once(state: dict) -> dict:
    new_state = dict(state)
    seen_keys: set[str] = set()
    uploaded = skipped = failed = 0

    if not PK_ROOT.exists():
        log.error(f"PK_ROOT not accessible: {PK_ROOT}; skipping scan")
        return new_state

    for f in PK_ROOT.rglob("*"):
        if not f.is_file():
            continue
        try:
            rel = f.relative_to(PK_ROOT)
        except ValueError:
            continue
        if not included(rel):
            continue

        key = str(rel).replace("\\", "/")
        seen_keys.add(key)

        try:
            mtime = f.stat().st_mtime
        except OSError:
            continue

        entry = new_state.get(key, {})
        if entry.get("mtime") == mtime:
            skipped += 1
            continue
        if entry.get("fail_count", 0) >= FAILURE_THRESHOLD:
            skipped += 1
            continue
        if not mtime_settled(f):
            continue  # try again next scan

        kb_name = flatten(rel)
        if upload(rel, kb_name):
            new_state[key] = {"mtime": mtime, "kb_name": kb_name, "fail_count": 0}
            uploaded += 1
        else:
            entry["fail_count"] = entry.get("fail_count", 0) + 1
            entry.setdefault("kb_name", kb_name)
            entry["mtime"] = entry.get("mtime", 0)
            new_state[key] = entry
            failed += 1
            if entry["fail_count"] == FAILURE_THRESHOLD:
                log.error(
                    f"Suppressing {key} after {FAILURE_THRESHOLD} failures; "
                    "manual intervention required (delete state entry to retry)"
                )

    # Delete propagation
    deleted = 0
    if DELETE_PROP:
        for key in list(new_state.keys()):
            if key in seen_keys:
                continue
            kb_name = new_state[key].get("kb_name") or flatten(Path(key))
            if delete_from_kb(kb_name):
                del new_state[key]
                deleted += 1

    log.info(
        f"scan summary: uploaded={uploaded} skipped={skipped} "
        f"failed={failed} deleted={deleted} tracked={len(new_state)}"
    )
    return new_state


def main() -> int:
    log.info(
        f"pk-kb-bridge starting | PK={PK_ROOT} | KB={KB_URL} | "
        f"project={PROJECT} | poll={POLL_INTERVAL}s | settle={SETTLE_SECONDS}s | "
        f"include={INCLUDE_EXT} | skip={SKIP_PATTERNS} | delete_prop={DELETE_PROP} | "
        f"failure_threshold={FAILURE_THRESHOLD}"
    )
    ensure_project()
    state = load_state()
    log.info(f"Loaded state: {len(state)} tracked entries")

    while not _shutdown:
        try:
            new_state = scan_once(state)
            if new_state != state:
                save_state(new_state)
                state = new_state
        except Exception as e:
            log.exception(f"scan error: {e}")
        # Sleep in small slices so SIGTERM is responsive
        for _ in range(POLL_INTERVAL):
            if _shutdown:
                break
            time.sleep(1)

    log.info("Shutdown clean")
    return 0


if __name__ == "__main__":
    sys.exit(main())
