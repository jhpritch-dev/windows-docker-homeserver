"""
BIFROST Knowledge Base — pipeline.py
=====================================
FastAPI service providing document ingestion, RAG retrieval, and project/session
namespace management backed by ChromaDB.

Project namespacing:
  - Persistent projects: collection name = "proj_{name}"
  - Ephemeral sessions: collection name = "sess_{uuid}", auto-expire after SESSION_TTL_HOURS
  - Default project: "proj_default" (always available)

Endpoints:
  GET  /health
  GET  /stats?project=name
  GET  /projects
  POST /projects         {"name": "..."}
  DELETE /projects/{name}
  GET  /sessions
  POST /sessions         {"label": "..."}
  DELETE /sessions/{id}  — manual clear
  POST /upload?project=name  — multipart file upload
  POST /query            {"question": "...", "project": "name", "top_k": 5}
  POST /retrieve         {"question": "...", "project": "name", "top_k": 5}
  DELETE /documents/{filename}?project=name
"""

import os
import io
import hashlib
import uuid
import time
import re
import logging
import asyncio
import threading
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import httpx
import chromadb
from chromadb.config import Settings
from fastapi import FastAPI, UploadFile, File, HTTPException, Query, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from langchain_text_splitters import RecursiveCharacterTextSplitter
from md_table_split import split_markdown  # 2026-11-17: tables are not cut mid-row

# TRACK 8 (2026-09-02): P1/P2 deterministic fact tier, from bifrost-platform@3fef028.
# extract_facts.py is UNCHANGED. fact_store.py is 3fef028 PLUS project scoping: its schema
# had no project column, so an unscoped fact tier sitting above retrieve_context() at
# similarity 1.0 leaked across projects -- observed live, a demo-ogden-city query returning
# P1 facts sourced from EHN-Insurance-Broker-RFP.pdf.
from fact_store import QuadStore
from extract_facts import extract_facts as _extract_facts

# ─── Config ────────────────────────────────────────────────────────────────────
EMBED_API_BASE   = os.getenv("EMBED_API_BASE",   "http://host.docker.internal:11436/v1")
EMBED_MODEL      = os.getenv("EMBED_MODEL",      "nomic-embed-text")
# C2 TWIN-DISARM (2026-06-20): default CHAT to the Router (:8089), NOT direct Ollama (:11434).
# The old :11434 default was only saved by the live container env override (CHAT_API_BASE=
# 192.168.2.4:8089) -- an env-less redeploy would silently misroute chat to direct Ollama.
# Model default also moved to a Router-valid alias so the env-less default is internally coherent.
CHAT_API_BASE    = os.getenv("CHAT_API_BASE",    "http://host.docker.internal:8089/v1")
CHAT_MODEL       = os.getenv("CHAT_MODEL",       "bifrost-t2-gemma4")
KB_CHUNK_SIZE    = int(os.getenv("KB_CHUNK_SIZE",    "1000"))
KB_CHUNK_OVERLAP = int(os.getenv("KB_CHUNK_OVERLAP", "200"))
KB_TOP_K         = int(os.getenv("KB_TOP_K",         "5"))
KB_SETTLE_TIME   = int(os.getenv("KB_SETTLE_TIME",   "5"))
SESSION_TTL_HOURS= float(os.getenv("SESSION_TTL_HOURS", "4"))
CHROMA_PATH      = os.getenv("CHROMA_PATH",      "/data/chroma")
INBOX_PATH       = Path(os.getenv("INBOX_PATH",  "/data/inbox"))
PROCESSED_PATH   = Path(os.getenv("PROCESSED_PATH", "/data/processed"))
REJECTED_PATH    = Path(os.getenv("REJECTED_PATH",  "/data/rejected"))

# TRACK 8 fact tier. Default ON, but every use site is fail-soft: if the store cannot be
# opened, or a query raises, the KB must still serve P3 vector retrieval. A knowledge base
# that refuses to answer because a SIDE tier is unhealthy is worse than one without the tier.
FACT_TIER_ENABLED = os.getenv("FACT_TIER_ENABLED", "true").strip().lower() in ("1", "true", "yes")
FACTS_DB_PATH     = os.getenv("FACTS_DB_PATH", "/data/chroma/facts.db")

# ─── Multi-inbox config ───────────────────────────────────────────────────────
# INBOX_PATHS: comma-separated "path:project" pairs for additional watched inboxes
# e.g. "/data/inbox-cloud-ai:cloud-ai,/data/inbox-rfp:rfp"
# The default INBOX_PATH always maps to "default"
_extra_inboxes_raw = os.getenv("INBOX_PATHS", "")
EXTRA_INBOXES = {}
if _extra_inboxes_raw.strip():
    for entry in _extra_inboxes_raw.split(","):
        entry = entry.strip()
        if ":" in entry:
            path, project = entry.rsplit(":", 1)
            EXTRA_INBOXES[Path(path.strip())] = project.strip()

# Auto-detect mounted inbox directories matching /data/inbox-*
for p in Path("/data").glob("inbox-*"):
    if p.is_dir() and p not in EXTRA_INBOXES:
        project_name = p.name.replace("inbox-", "")
        EXTRA_INBOXES[p] = project_name

# ─── Reranker Config ───────────────────────────────────────────────────────────
RERANKER_ENABLED = os.getenv("RERANKER_ENABLED", "true").lower() == "true"
RERANKER_MODEL   = os.getenv("RERANKER_MODEL", "cross-encoder/ms-marco-MiniLM-L-6-v2")
RERANKER_TOP_K   = int(os.getenv("RERANKER_TOP_K", "5"))
RERANKER_FETCH_K = int(os.getenv("RERANKER_FETCH_K", "50"))

# 1.33 (2026-12-19, STAGE-kb-duplicate-chunks-2026-12-19 option 1; John: "Go with your recs").
# 21.4% of proj_bifrost-self rows repeat another row's TEXT under a different source (one text
# under 471 sources), so top-k slots were spent on copies of one passage. With the flag on,
# retrieve_context() over-fetches KB_DEDUPE_OVERFETCH x fetch_k candidates, keeps the FIRST
# (nearest) row per document-text sha1, caps the survivors at fetch_k (so the reranker does the
# same amount of work as before), and lists the collapsed copies' sources on the kept row as
# `also_in` = {"count": n, "sources": [first KB_DEDUPE_ALSO_IN_MAX paths]}. Read-side only: no
# row is changed or deleted. Default OFF: with the flag off the function is the 1.32 code path.
KB_DEDUPE_TEXT      = os.getenv("KB_DEDUPE_TEXT", "off").strip().lower() in ("1", "on", "true", "yes")
KB_DEDUPE_OVERFETCH = max(1, int(os.getenv("KB_DEDUPE_OVERFETCH", "3")))
KB_DEDUPE_ALSO_IN_MAX = max(0, int(os.getenv("KB_DEDUPE_ALSO_IN_MAX", "3")))

# int8 ONNX reranker, 2026-10-20. DEFAULT IS "torch", so this image behaves exactly like
# 1.24 until RERANKER_BACKEND is set in compose -- the rebuild is a no-op and the switch is
# a config change, reversible without another build. Measured in THIS container, 50 pairs at
# the live 1000-char chunk size: torch 9717.9 ms, int8 5002.0 ms (1.94x), and the consumer's
# top-5 set AND order were identical. onnxruntime is already pinned in requirements.txt.
# sentence-transformers' own backend="onnx" is NOT usable here: it requires optimum, which
# is deliberately not installed, so this path drives onnxruntime directly.
RERANKER_BACKEND   = os.getenv("RERANKER_BACKEND", "torch").strip().lower()
RERANKER_ONNX_PATH = os.getenv("RERANKER_ONNX_PATH", "/app/onnx/model_quint8_avx2.onnx")
# The tokenizer is baked into the image at this path (image 1.26+). The HF cache lives
# in the container's writable layer, NOT on any of the four mounts, so it is destroyed
# by every recreate and re-downloaded on the next cold start -- 945,160 B over the
# network, unauthenticated, plus two probes that MISS. Baking it removes that entirely.
# If the directory is absent the code falls back to resolving the model name over the
# network exactly as before, so this is additive and not a new failure mode.
# One COMPLETE local model directory (image 1.27+): the five tokenizer files AND
# model.safetensors, 91,815,758 B total, all six pinned to revision
# 233902d25c440f23af6f7d6e94d2946bac0bee0a so the tokenizer and the weights cannot
# drift apart. It serves BOTH backends, which is the point: 1.26 baked only the
# tokenizer, so the torch fallback still resolved the model by hub NAME and would
# have failed on an airgapped host -- a fallback that only works when nothing is
# wrong is not a fallback.
RERANKER_LOCAL_PATH = os.getenv("RERANKER_LOCAL_PATH", "/app/reranker")
# Kept as an EXPLICIT override so anything that pinned the 1.26 name keeps working.
# Empty default, so the local dir above is what normally answers.
RERANKER_TOKENIZER_PATH = os.getenv("RERANKER_TOKENIZER_PATH", "").strip()


def _local_model_dir() -> str:
    """The baked model directory, or "" if there is none.

    Checked for a REAL FILE, not just a directory: an empty or half-copied directory
    would otherwise satisfy a bare isdir() and then fail inside from_pretrained with a
    far less obvious error. A presence check that a placeholder satisfies is not a check.
    """
    for cand in (RERANKER_TOKENIZER_PATH, RERANKER_LOCAL_PATH):
        if cand and os.path.isfile(os.path.join(cand, "tokenizer.json")):
            return cand
    return ""


def _cgroup_cpus(fallback: int = 2) -> int:
    """This container's actual CPU budget, not the host's processor count.

    os.cpu_count() reports 8 in here while the cgroup quota is 2.0 CPUs, and
    onnxruntime sizes its intra-op pool from cpu_count by default. Measured on 20 pairs
    at the live chunk size: 2 threads 712.5 ms against 5298.5 ms when oversubscribed --
    a 7.4x self-inflicted penalty, and enough to turn the int8 adoption into a
    REGRESSION. So the thread count is derived from the quota rather than defaulted,
    and it self-corrects if the `cpus` limit in docker-compose.yml is ever raised.
    """
    try:
        quota, period = open("/sys/fs/cgroup/cpu.max").read().split()
        if quota != "max":
            return max(1, int(float(quota) / float(period)))
    except Exception:
        pass
    try:  # cgroup v1
        q = int(open("/sys/fs/cgroup/cpu/cpu.cfs_quota_us").read().strip())
        p = int(open("/sys/fs/cgroup/cpu/cpu.cfs_period_us").read().strip())
        if q > 0 and p > 0:
            return max(1, q // p)
    except Exception:
        pass
    return fallback


# 0 means 'derive it from the cgroup quota', which is the safe default. An explicit
# positive value overrides, for testing a different pool size without a rebuild.
RERANKER_THREADS   = int(os.getenv("RERANKER_THREADS", "0")) or _cgroup_cpus()

# Suppress ChromaDB telemetry capture() signature mismatch (0.5.x bug)
try:
    from chromadb.telemetry.product import ProductTelemetryClient
    ProductTelemetryClient.capture = lambda *args, **kwargs: None
except Exception:
    pass

SUPPORTED_EXTS = {".pdf", ".docx", ".md", ".txt"}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bifrost-kb")

# ─── ChromaDB ──────────────────────────────────────────────────────────────────
chroma = chromadb.PersistentClient(
    path=CHROMA_PATH,
    settings=Settings(anonymized_telemetry=False),
)

# ─── Text splitter ─────────────────────────────────────────────────────────────
splitter = RecursiveCharacterTextSplitter(
    chunk_size=KB_CHUNK_SIZE,
    chunk_overlap=KB_CHUNK_OVERLAP,
    separators=["\n\n", "\n", ". ", " ", ""],
)

# ─── Reranker ──────────────────────────────────────────────────────────────────
_reranker = None

class _OnnxCrossEncoder:
    """onnxruntime int8 reranker behind CrossEncoder's .predict(pairs) contract.

    Deliberately mimics the interface rather than subclassing anything: rerank_chunks()
    and the `reranked` status logic then need no change at all, so the 2026-09-28 fix to
    that control flow is not disturbed by a performance change.
    """

    def __init__(self, path: str, model_name: str, threads: int = 0):
        import onnxruntime as ort
        from transformers import AutoTokenizer
        opts = ort.SessionOptions()
        if threads > 0:
            opts.intra_op_num_threads = threads
            opts.inter_op_num_threads = 1
        self._sess = ort.InferenceSession(path, sess_options=opts,
                                          providers=["CPUExecutionProvider"])
        self._inputs = [i.name for i in self._sess.get_inputs()]
        # local_files_only is set ONLY when the baked directory is really there.
        # Setting it unconditionally would turn a missing directory into a crash
        # instead of the network fetch this replaces.
        _local = _local_model_dir()
        self.tokenizer_local = bool(_local)
        self.tokenizer_src = _local or model_name
        self._tok = AutoTokenizer.from_pretrained(
            self.tokenizer_src, local_files_only=self.tokenizer_local)
        self._max_len = 512

    def predict(self, pairs, batch_size: int = 32):
        import numpy as np
        out = np.empty(len(pairs), dtype="float32")
        for start in range(0, len(pairs), batch_size):
            batch = pairs[start:start + batch_size]
            enc = self._tok([p[0] for p in batch], [p[1] for p in batch],
                            padding=True, truncation=True, max_length=self._max_len,
                            return_tensors="np")
            feed = {n: enc[n].astype("int64") for n in self._inputs}
            logits = self._sess.run(None, feed)[0]
            out[start:start + len(batch)] = logits.reshape(len(batch), -1)[:, 0]
        return out

def get_reranker():
    global _reranker
    if _reranker is None and RERANKER_ENABLED:
        if RERANKER_BACKEND == "onnx":
            # Fail-soft on purpose: a missing or unloadable graph must degrade to torch,
            # not take the KB down. Same principle as the fact tier above.
            try:
                _reranker = _OnnxCrossEncoder(RERANKER_ONNX_PATH, RERANKER_MODEL,
                                              RERANKER_THREADS)
                log.info(f"Reranker loaded (onnx int8): {RERANKER_ONNX_PATH} "
                         f"threads={RERANKER_THREADS}")
                return _reranker
            except Exception as e:
                log.warning(f"ONNX reranker unavailable ({e}); falling back to torch")
        from sentence_transformers import CrossEncoder
        # The fallback must not need the network either. local_files_only is passed
        # ONLY when the baked dir is really present, so a stripped image still
        # degrades to a hub fetch rather than crashing.
        _local = _local_model_dir()
        if _local:
            _reranker = CrossEncoder(_local, local_files_only=True)
            log.info(f"Reranker loaded (torch, baked): {_local}")
        else:
            _reranker = CrossEncoder(RERANKER_MODEL)
            log.info(f"Reranker loaded (torch, from hub): {RERANKER_MODEL}")
    return _reranker


def _log_rerank_depth(chunks: list[dict], ranked, top_k: int, status: str) -> None:
    """Route C (STAGE-rerank-fetchk-unlock-by-promotion-depth-2026-10-20, accepted 2026-11-20):
    log PROMOTION DEPTH -- the embedding positions (1-based) of the rows the cross-encoder put in
    the final top_k -- so RERANKER_FETCH_K can be chosen from measured traffic.

    RANKS, COUNTS AND SCORES ONLY. Never query text, never document text, never an excerpt or a
    hash of either: the KB corpus holds the inhouse repository, which has credentials in its
    history. Non-"applied" calls are logged with null depth so they are excluded, never read as
    depth 0. Instrumentation must never break /retrieve, so every failure here is swallowed.
    """
    try:
        import json as _json
        rec = {"n_candidates": len(chunks), "top_k": top_k, "depth_max": None,
               "depth_each": None, "score_span": None, "status": status}
        if status == "applied" and ranked:
            pos = {id(c): i + 1 for i, c in enumerate(chunks)}
            each = [pos[id(c)] for _, c in ranked[:top_k]]
            sc = [float(s) for s, _ in ranked]
            rec.update(depth_max=max(each), depth_each=each,
                       score_span=round(max(sc) - min(sc), 4))
        log.info("RERANK_DEPTH " + _json.dumps(rec, separators=(",", ":")))
    except Exception:  # noqa: BLE001 -- a measurement must not become an outage
        pass


def rerank_chunks(query: str, chunks: list[dict], top_k: int) -> tuple[list[dict], str]:
    """Rerank chunks using cross-encoder. Returns (chunks, status).

    Y-1 (2026-09-28): this used to return chunks alone, and /retrieve then reported
    `reranked: true` because RERANKER_ENABLED was set -- not because reranking happened. Both
    fallback paths below return EMBEDDING order through a normal return, so a consumer that
    branches on `reranked` (the Igor KB cosine floor does) could be told it was looking at
    rerank scores while looking at embedding cosines. The caller now learns which it got.

    status is one of:
        "applied"     the cross-encoder ran and these rows are in rerank order
        "empty"       nothing to rerank
        "unavailable" no reranker could be loaded -- rows are in EMBEDDING order
        "failed"      the reranker raised -- rows are in EMBEDDING order

    The broad except is kept on purpose. A reranker OOM should degrade to embedding order, not
    500 the endpoint; the defect was never that it caught, it was that it caught SILENTLY.
    """
    if not chunks:
        return [], "empty"
    reranker = get_reranker()
    if not reranker:
        _log_rerank_depth(chunks, None, top_k, "unavailable")
        return chunks[:top_k], "unavailable"
    try:
        pairs = [(query, c["text"]) for c in chunks]
        scores = reranker.predict(pairs)
        ranked = sorted(zip(scores, chunks), key=lambda x: x[0], reverse=True)
        result = [c for _, c in ranked[:top_k]]
        log.info(f"Reranked {len(chunks)} -> {len(result)} chunks")
        _log_rerank_depth(chunks, ranked, top_k, "applied")
        return result, "applied"
    except Exception as e:
        log.warning(f"Reranker failed, using original order: {e}")
        _log_rerank_depth(chunks, None, top_k, "failed")
        return chunks[:top_k], "failed"

# ─── Session registry (in-memory, survives restarts via ChromaDB collection metadata) ──
# Sessions stored as collections with prefix "sess_"
# TTL enforced on startup + periodic cleanup

# ─── FastAPI ───────────────────────────────────────────────────────────────────
app = FastAPI(title="BIFROST Knowledge Base", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)

# ─── Helpers ───────────────────────────────────────────────────────────────────

# TRACK 8: set at startup; stays None if the store cannot be opened.
quad_store = None


def fact_chunks(question: str, limit: int, project: str) -> list[dict]:
    """P1/P2 facts shaped like retrieval chunks so callers can prepend them.

    Deliberately NOT folded into retrieve_context(): that function and rerank_chunks() are the
    proven P3 path and are left alone, so with an empty or disabled fact store the behaviour is
    provably identical to before this change. Facts are PREPENDED by the callers and never fed
    to the reranker -- a deterministic fact has no business being re-scored by a cross-encoder
    trained on passage relevance.
    """
    if not (FACT_TIER_ENABLED and quad_store and limit > 0 and project):
        return []
    try:
        # SCOPED, and it fails closed: facts written before the project column existed carry
        # project='' and match nothing. retrieve_context() below treats project isolation as a
        # hard rule; an unscoped fact tier sitting above it at similarity 1.0 would have
        # quietly reintroduced the cross-project leak that path exists to prevent.
        rows = quad_store.search(question, limit=limit, project=project)
    except Exception as e:  # noqa: BLE001 -- the fact tier must never take the KB down
        log.warning("fact tier search FAILED (%s: %s) -- serving P3 vector results only",
                    type(e).__name__, e)
        return []
    out = []
    for fr in rows:
        tier = "FACT:P1" if fr.get("priority") == 1 else "FACT:P2"
        text = "[%s] %s - %s: %s" % (tier, fr.get("subject"), fr.get("predicate"), fr.get("object"))
        if fr.get("context"):
            text += " (context: %s)" % fr["context"]
        out.append({"text": text, "source": tier, "chunk": 0,
                    "similarity": 1.0, "tier": tier, "fact": fr})
    return out


def apply_top_k(facts: list[dict], chunks: list[dict], top_k: int) -> tuple[list[dict], list[dict]]:
    """Y-3: spend top_k as a budget on the TOTAL, and report (facts, chroma) as actually served.

    Y-3 (2026-09-28): /retrieve and /query both capped the CHROMA rows at top_k and only THEN
    prepended the fact rows, so top_k was a ceiling on one tier and a FLOOR on the sum. Measured
    on the wire: top_k=5 returned 10 rows, top_k=3 returned 6, top_k=1 returned 2 -- an exact 2x,
    because both tiers were limited by the same top_k. Every consumer that sizes a context window
    from top_k was handed double, and /query had no field that revealed it.

    top_k now means AT MOST top_k ROWS IN TOTAL. A caller asking for 5 gets at most 5 rows, never
    10. WHAT A CALLER NOW GETS, precisely:
        len(response["chunks"]) <= top_k
        tiers["facts"] + tiers["chroma"] == len(response["chunks"])
        tiers still reports the SPLIT, so a caller can see how its budget was spent -- it just no
        longer reports a total larger than the one it asked for.

    The fact tier keeps its purpose and its precedence: deterministic P1/P2 facts are still served
    ahead of vector passages and still never go through the cross-encoder.

    The budget is NOT simply spent facts-first-until-full. fact_chunks() is asked for top_k facts
    and bifrost-self holds ~3,800 of them, so the fact tier saturates a small budget nearly always;
    facts-first would turn "5 facts + 5 passages" into "5 facts + ZERO passages" and quietly switch
    the P3 vector tier off at the default top_k. So when BOTH tiers have rows, neither may zero the
    other: facts take at most ceil(top_k/2) -- the larger half on an odd budget, so precedence
    still shows in the split -- and the P3 tail takes the remainder. Whichever tier under-spends
    releases its slack to the other, so a short pool never wastes budget, and when only one tier
    has rows it may use the whole budget. The reservation only ever arbitrates contention.

    Any row dropped to fit the budget is logged, so a truncation is never silent.
    """
    if top_k <= 0:
        return [], []
    # Contention only: with one tier empty the other may spend everything.
    fact_cap = max(1, (top_k + 1) // 2) if (facts and chunks) else top_k
    kept_facts = facts[:fact_cap]
    kept_chunks = chunks[:top_k - len(kept_facts)]
    if len(kept_facts) + len(kept_chunks) < top_k:
        # The P3 tail did not use what the split left it; hand the slack back to the facts.
        kept_facts = facts[:top_k - len(kept_chunks)]
    lost_facts = len(facts) - len(kept_facts)
    lost_chunks = len(chunks) - len(kept_chunks)
    if lost_facts or lost_chunks:
        log.warning(
            "top_k budget %d: serving %d fact + %d chroma = %d rows; dropped %d fact + "
            "%d chroma. Pre-Y-3 this call would have returned %d rows for top_k=%d.",
            top_k, len(kept_facts), len(kept_chunks), len(kept_facts) + len(kept_chunks),
            lost_facts, lost_chunks, len(facts) + len(chunks), top_k,
        )
    return kept_facts, kept_chunks


def collection_name(project: str, is_session: bool = False) -> str:
    prefix = "sess_" if is_session else "proj_"
    # ChromaDB collection names: alphanumeric + underscore + hyphen, 3-63 chars
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in project)
    return f"{prefix}{safe}"[:63]


def get_or_create_collection(name: str) -> chromadb.Collection:
    return chroma.get_or_create_collection(
        name=name,
        metadata={"hnsw:space": "cosine"},
    )


def list_projects() -> list[dict]:
    cols = chroma.list_collections()
    result = []
    for col in cols:
        if col.name.startswith("proj_"):
            name = col.name[5:]
            count = col.count()
            result.append({"name": name, "collection": col.name, "chunks": count, "type": "persistent"})
    return result


def list_sessions() -> list[dict]:
    cols = chroma.list_collections()
    result = []
    now = time.time()
    for col in cols:
        if col.name.startswith("sess_"):
            meta = col.metadata or {}
            created = meta.get("created_at", now)
            expires = created + SESSION_TTL_HOURS * 3600
            label = meta.get("label", col.name[5:])
            result.append({
                "id": col.name[5:],
                "label": label,
                "collection": col.name,
                "chunks": col.count(),
                "created_at": created,
                "expires_at": expires,
                "expires_in_minutes": max(0, int((expires - now) / 60)),
                "type": "session",
            })
    return result


def purge_expired_sessions():
    now = time.time()
    for col in chroma.list_collections():
        if col.name.startswith("sess_"):
            meta = col.metadata or {}
            created = meta.get("created_at", now)
            if now - created > SESSION_TTL_HOURS * 3600:
                log.info(f"Purging expired session: {col.name}")
                chroma.delete_collection(col.name)


async def embed_texts(texts: list[str]) -> list[list[float]]:
    batch_size = 32
    all_embeddings = []
    for i in range(0, len(texts), batch_size):
        batch = texts[i:i + batch_size]
        async with httpx.AsyncClient(timeout=300) as client:
            resp = await client.post(
                f"{EMBED_API_BASE}/embeddings",
                json={"model": EMBED_MODEL, "input": batch},
            )
            resp.raise_for_status()
            data = resp.json()
            all_embeddings.extend([item["embedding"] for item in data["data"]])
    return all_embeddings


def extract_text(filename: str, content: bytes) -> str:
    ext = Path(filename).suffix.lower()
    if ext == ".txt" or ext == ".md":
        return content.decode("utf-8", errors="replace")
    elif ext == ".pdf":
        import pypdf
        reader = pypdf.PdfReader(io.BytesIO(content))
        return "\n\n".join(page.extract_text() or "" for page in reader.pages)
    elif ext == ".docx":
        import docx
        doc = docx.Document(io.BytesIO(content))
        return "\n\n".join(p.text for p in doc.paragraphs if p.text.strip())
    else:
        raise ValueError(f"Unsupported file type: {ext}")


async def ingest_document(
    filename: str,
    content: bytes,
    project: str,
    is_session: bool = False,
) -> dict:
    ext = Path(filename).suffix.lower()
    if ext not in SUPPORTED_EXTS:
        raise ValueError(f"Unsupported file type: {ext}. Supported: {', '.join(SUPPORTED_EXTS)}")

    log.info(f"Ingesting {filename} into project={project}")

    # Extract text
    text = extract_text(filename, content)
    if not text.strip():
        raise ValueError(f"No text extracted from {filename}")

    # Split into chunks. Markdown goes through the table-aware path, which keeps every
    # table row whole and repeats the header row on each piece of a long table; every
    # other format, and any .md with no table, splits exactly as before.
    if ext == ".md":
        chunks = split_markdown(text, splitter.split_text, KB_CHUNK_SIZE)
    else:
        chunks = splitter.split_text(text)
    log.info(f"{filename}: {len(chunks)} chunks")

    # C6 (2026-12-14): re-ingest REPLACES IN PLACE. chroma 0.5.20 never reuses a deleted HNSW
    # slot (mark_deleted, no replace_deleted), so the old delete-then-add left one dead slot per
    # chunk per re-ingest: 31,121 in 48 h (12-12..12-14), 99% from two growing .out.txt logs
    # re-sent every ~5 min. Now: (1) a re-send whose bytes are unchanged is skipped before
    # embedding; (2) a changed file is UPSERTed under the same `filename::i` ids, which updates
    # the existing slots, and only the surplus ids (the file shrank) are deleted.
    # Offline: 31 growing re-ingests 136->166 chunks = 4,585 slots delete+add vs 165 upsert.
    content_sha256 = hashlib.sha256(content).hexdigest()
    ids = [f"{filename}::{i}" for i in range(len(chunks))]

    col_name = collection_name(project, is_session)
    col = get_or_create_collection(col_name)

    try:
        existing = col.get(where={"source": filename}, include=["metadatas"])
    except Exception as e:  # noqa: BLE001
        log.warning("%s: could not read existing chunks (%s: %s); upserting without the "
                    "unchanged check", filename, type(e).__name__, e)
        existing = {"ids": [], "metadatas": []}
    old_ids = list(existing.get("ids") or [])
    old_metas = list(existing.get("metadatas") or [])

    if (old_ids and set(old_ids) == set(ids) and len(old_metas) == len(old_ids)
            and all((m or {}).get("content_sha256") == content_sha256 for m in old_metas)):
        log.info(f"{filename}: unchanged (sha256 {content_sha256[:16]}), {len(ids)} chunks kept; "
                 "skipped embed and write")
        return {"filename": filename, "chunks": len(chunks), "facts": 0,
                "project": project, "unchanged": True}

    # Embed
    embeddings = await embed_texts(chunks)

    now = time.time()
    col.upsert(
        ids=ids,
        embeddings=embeddings,
        documents=chunks,
        metadatas=[{"source": filename, "chunk": i, "ingested_at": now,
                    "content_sha256": content_sha256} for i in range(len(chunks))],
    )
    stale = sorted(set(old_ids) - set(ids))
    if stale:
        col.delete(ids=stale)
    if old_ids:
        log.info(f"Replaced {filename} in place: {len(ids)} chunks upserted, "
                 f"{len(stale)} surplus removed (was {len(old_ids)})")

    # TRACK 8: extract P1/P2 facts. delete_by_source first so a re-index REPLACES rather
    # than duplicates. Fail-soft: a fact-extraction error must not fail the ingest, because
    # the chroma write above has already succeeded and the document IS in the KB.
    #
    # The delete MUST carry `project`. Unscoped (as this shipped in 1.22) a re-index of
    # report.pdf into project A also deleted project B's report.pdf facts -- filenames are
    # not unique across projects, and the chroma side has always been per-collection.
    facts_extracted = 0
    if FACT_TIER_ENABLED and quad_store:
        try:
            quad_store.delete_by_source(filename, project=project)
            facts = _extract_facts(text, filename, project)
            if facts:
                facts_extracted = quad_store.add_batch(facts, source=filename,
                                                      project=project)
            log.info("%s: %d facts extracted (P1/P2)", filename, facts_extracted)
        except Exception as e:  # noqa: BLE001
            log.warning("%s: fact extraction FAILED (%s: %s) -- document is still indexed "
                        "in the vector tier", filename, type(e).__name__, e)

    return {"filename": filename, "chunks": len(chunks), "facts": facts_extracted,
            "project": project}


async def retrieve_context(
    question: str,
    project: str,
    is_session: bool = False,
    top_k: int = KB_TOP_K,
) -> list[dict]:
    col_name = collection_name(project, is_session)
    try:
        col = chroma.get_collection(col_name)
    except Exception:
        # C2 LOUD-SIGNAL (2026-06-20): missing collection -> VISIBLE, never silent, never
        # cross-project (isolation is a hard rule). Surfaces wrong-project misconfig.
        log.warning(
            "retrieve_context: collection NOT FOUND col=%s project=%s -> 0 chunks "
            "(wrong-project misconfig? no cross-project fallback by design)",
            col_name, project,
        )
        return []

    if col.count() == 0:
        # C2 LOUD-SIGNAL: queried an EMPTY collection -> surface likely wrong-project misconfig.
        log.warning(
            "retrieve_context: queried EMPTY collection col=%s project=%s -> 0 chunks "
            "(wrong-project misconfig? no cross-project fallback by design)",
            col_name, project,
        )
        return []

    # Fetch more candidates for reranking when enabled
    fetch_k = RERANKER_FETCH_K if RERANKER_ENABLED else top_k
    n_query = fetch_k * KB_DEDUPE_OVERFETCH if KB_DEDUPE_TEXT else fetch_k
    q_embed = await embed_texts([question])
    results = col.query(
        query_embeddings=q_embed,
        n_results=min(n_query, col.count()),
        include=["documents", "metadatas", "distances"],
    )

    chunks = []
    for doc, meta, dist in zip(
        results["documents"][0],
        results["metadatas"][0],
        results["distances"][0],
    ):
        chunks.append({
            "text": doc,
            "source": meta.get("source", "unknown"),
            "chunk": meta.get("chunk", 0),
            "similarity": round(1 - dist, 3),
        })
    if KB_DEDUPE_TEXT:
        chunks = dedupe_by_text(chunks, fetch_k)
    return chunks


def dedupe_by_text(chunks: list[dict], cap: int) -> list[dict]:
    """1.33: keep the first (nearest) row per document text; attach the rest as `also_in`.

    Input is in distance order, so "first" is the nearest copy. The survivors are capped at
    `cap` (fetch_k). A collapse is logged as counts only -- never text or a hash of it (see
    _log_rerank_depth for why). Must never break /retrieve: on any error the input is
    returned cut to `cap`, i.e. what the flag-off path would have returned had it fetched
    the same rows.
    """
    try:
        kept, by_hash, collapsed = [], {}, 0
        for c in chunks:
            h = hashlib.sha1((c.get("text") or "").encode("utf-8", "surrogatepass")).hexdigest()
            first = by_hash.get(h)
            if first is None:
                by_hash[h] = c
                kept.append(c)
                continue
            collapsed += 1
            also = first.setdefault("also_in", {"count": 0, "sources": []})
            also["count"] += 1
            if len(also["sources"]) < KB_DEDUPE_ALSO_IN_MAX:
                also["sources"].append(c.get("source", "unknown"))
        out = kept[:cap]
        if collapsed:
            log.info("DEDUPE_TEXT fetched=%d distinct=%d collapsed=%d served=%d",
                     len(chunks), len(kept), collapsed, len(out))
        return out
    except Exception as e:  # noqa: BLE001 -- a dedupe must not become an outage
        log.warning("DEDUPE_TEXT failed (%s); serving undeduped rows", type(e).__name__)
        return chunks[:cap]


# ─── Inbox watcher (multi-inbox support) ───────────────────────────────────────
async def _watch_single_inbox(inbox_path: Path, project: str):
    """Watch a single inbox directory and ingest files into the given project."""
    inbox_path.mkdir(parents=True, exist_ok=True)
    PROCESSED_PATH.mkdir(parents=True, exist_ok=True)
    REJECTED_PATH.mkdir(parents=True, exist_ok=True)
    log.info(f"Watching inbox: {inbox_path} -> project={project}")
    while True:
        try:
            for f in inbox_path.iterdir():
                if f.suffix.lower() in SUPPORTED_EXTS:
                    await asyncio.sleep(KB_SETTLE_TIME)
                    # Skip if already processed on a previous run
                    if (PROCESSED_PATH / f.name).exists():
                        log.info(f"Skipping already-processed: {f.name}")
                        try:
                            f.unlink()
                        except Exception:
                            pass
                        continue
                    try:
                        content = f.read_bytes()
                        await ingest_document(f.name, content, project)
                        # copy2_with_fallback: avoids cross-device rename on
                        # Windows Docker Desktop volume mounts (L:\ -> /data)
                        try:
                            (PROCESSED_PATH / f.name).write_bytes(f.read_bytes())
                            f.unlink()
                            log.info(f"Processed: {f.name} -> project={project}")
                        except Exception as move_err:
                            log.warning(f"Ingested {f.name} but move failed: {move_err} -- file left in inbox")
                    except Exception as e:
                        log.error(f"Failed {f.name}: {e}")
                        try:
                            (REJECTED_PATH / f.name).write_bytes(f.read_bytes())
                            f.unlink()
                            (REJECTED_PATH / f"{f.name}.error.txt").write_text(str(e))
                        except Exception as rej_err:
                            log.warning(f"Could not move {f.name} to rejected: {rej_err}")
        except Exception as _watch_err:
            log.error(f"watch_inbox({inbox_path}) error (retrying in 30s): {_watch_err}")
            await asyncio.sleep(30)
            continue
        await asyncio.sleep(10)


async def watch_inbox():
    """Start watchers for all configured inbox directories."""
    # Default inbox
    tasks = [asyncio.create_task(_watch_single_inbox(INBOX_PATH, "default"))]
    # Extra inboxes (from INBOX_PATHS env or auto-detected /data/inbox-* mounts)
    for path, project in EXTRA_INBOXES.items():
        tasks.append(asyncio.create_task(_watch_single_inbox(path, project)))
    if EXTRA_INBOXES:
        log.info(f"Multi-inbox active: {len(EXTRA_INBOXES)} extra inbox(es)")
    await asyncio.gather(*tasks)


@app.on_event("startup")
async def startup():
    # Ensure default project collection exists
    get_or_create_collection("proj_default")
    # Purge expired sessions
    purge_expired_sessions()
    # Start inbox watcher (covers default + extra inboxes)
    asyncio.create_task(watch_inbox())
    # TRACK 8: fact tier. Fail-soft on purpose -- a broken fact store must not stop the KB.
    global quad_store
    if FACT_TIER_ENABLED:
        try:
            quad_store = QuadStore(FACTS_DB_PATH)
            log.info("fact tier ready: %s (%d facts)", FACTS_DB_PATH, quad_store.count())
        except Exception as e:  # noqa: BLE001
            quad_store = None
            log.error("fact tier DISABLED -- could not open %s (%s: %s). P3 vector retrieval "
                      "is unaffected.", FACTS_DB_PATH, type(e).__name__, e)
    else:
        log.info("fact tier disabled by FACT_TIER_ENABLED")
    log.info("BIFROST Knowledge Base ready")


# ─── Routes ────────────────────────────────────────────────────────────────────

@app.get("/health")
async def health():
    cols = chroma.list_collections()
    return {
        "status": "ok",
        "collections": len(cols),
        "embed_model": EMBED_MODEL,
        "chat_model": CHAT_MODEL,
        "fact_tier": "enabled" if (FACT_TIER_ENABLED and quad_store) else "disabled",
        "total_facts": (quad_store.count() if (FACT_TIER_ENABLED and quad_store) else 0),
    }


@app.get("/stats")
async def stats(project: str = "default"):
    cols = chroma.list_collections()
    result = {"projects": list_projects(), "sessions": list_sessions()}
    # Add specific project stats if requested
    col_name = collection_name(project)
    try:
        col = chroma.get_collection(col_name)
        sources = set()
        data = col.get(include=["metadatas"])
        for m in data["metadatas"]:
            if m:
                sources.add(m.get("source", "unknown"))
        result["active_project"] = {
            "name": project,
            "chunks": col.count(),
            "documents": list(sources),
        }
    except Exception:
        result["active_project"] = {"name": project, "chunks": 0, "documents": []}
    return result


class ProjectCreate(BaseModel):
    name: str


@app.get("/projects")
async def get_projects():
    return list_projects()


@app.post("/projects")
async def create_project(body: ProjectCreate):
    col_name = collection_name(body.name)
    col = get_or_create_collection(col_name)
    return {"name": body.name, "collection": col_name, "chunks": col.count()}


@app.delete("/projects/{name}")
async def delete_project(name: str):
    if name == "default":
        raise HTTPException(status_code=400, detail="Cannot delete the default project")
    col_name = collection_name(name)
    try:
        chroma.delete_collection(col_name)
    except Exception:
        raise HTTPException(status_code=404, detail=f"Project not found: {name}")

    # TRACK 8 (2026-09-02): cascade to the fact store. Facts were written on ingest and never
    # deleted on teardown, so deleting a project left its facts behind -- and they would
    # resurface the moment a project of the same name was recreated. Ordered AFTER the chroma
    # delete so a 404 costs nothing; fail-soft so a fact-store error cannot leave the caller
    # believing the project still exists when its vectors are already gone.
    facts_deleted = 0
    if FACT_TIER_ENABLED and quad_store:
        try:
            facts_deleted = quad_store.delete_by_project(name)
        except Exception as e:  # noqa: BLE001
            log.warning("project %s: chroma collection deleted but its facts may remain "
                        "(%s: %s)", name, type(e).__name__, e)
            return {"deleted": name, "facts_deleted": None,
                    "warning": "vectors deleted; fact-store cleanup failed"}
    return {"deleted": name, "facts_deleted": facts_deleted}


class SessionCreate(BaseModel):
    label: Optional[str] = None


@app.get("/sessions")
async def get_sessions():
    purge_expired_sessions()
    return list_sessions()


@app.post("/sessions")
async def create_session(body: SessionCreate):
    sess_id = str(uuid.uuid4())[:8]
    col_name = f"sess_{sess_id}"
    label = body.label or f"Session {sess_id}"
    now = time.time()
    col = chroma.get_or_create_collection(
        name=col_name,
        metadata={
            "hnsw:space": "cosine",
            "created_at": now,
            "label": label,
        },
    )
    return {
        "id": sess_id,
        "label": label,
        "collection": col_name,
        "expires_at": now + SESSION_TTL_HOURS * 3600,
        "expires_in_minutes": int(SESSION_TTL_HOURS * 60),
    }


@app.delete("/sessions/{sess_id}")
async def delete_session(sess_id: str):
    col_name = f"sess_{sess_id}"
    try:
        chroma.delete_collection(col_name)
        return {"deleted": sess_id}
    except Exception:
        raise HTTPException(status_code=404, detail=f"Session not found: {sess_id}")


@app.post("/upload")
async def upload_file(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    project: str = Query("default"),
    session: Optional[str] = Query(None),
):
    ext = Path(file.filename).suffix.lower()
    if ext not in SUPPORTED_EXTS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type: {ext}. Supported: {', '.join(SUPPORTED_EXTS)}"
        )

    content = await file.read()
    is_session = session is not None
    proj = session if is_session else project

    try:
        result = await ingest_document(file.filename, content, proj, is_session)
        return {"status": "indexed", **result}
    except Exception as e:
        raise HTTPException(status_code=422, detail=str(e))


class QueryRequest(BaseModel):
    question: str
    project: str = "default"
    session: Optional[str] = None
    top_k: int = KB_TOP_K


def collection_state(project: str, is_session: bool = False) -> str:
    """'missing' | 'empty' | 'ok' for the collection a request names.

    2026-11-21 (1.29): /retrieve used to answer 200 chunks=[] for both an UNKNOWN project and
    an EMPTY one, so a wrong project name read exactly like "no relevant documents". The
    service logged it (C2 LOUD-SIGNAL) but no caller reads the service log.
    """
    try:
        col = chroma.get_collection(collection_name(project, is_session))
    except Exception:
        return "missing"
    return "empty" if col.count() == 0 else "ok"


@app.post("/retrieve")
async def retrieve(req: QueryRequest):
    """Retrieval only — no generation. For Router integration.

    Contract (1.29, 2026-11-21):
      * unknown PROJECT          -> 404 {"error": "project not found", "project", "available"}
      * existing but EMPTY       -> 200, chunks [], "warning": "empty_collection"
      * unknown SESSION          -> 200, chunks [], "warning": "session_not_found" (sessions are
                                    ephemeral, so a missing one is not treated as misconfig)
      * otherwise unchanged. Every caller surveyed treats a non-200 as "no chunks".
    """
    is_session = req.session is not None
    proj = req.session if is_session else req.project
    state = collection_state(proj, is_session)
    if state == "missing" and not is_session:
        log.warning("retrieve: project NOT FOUND project=%s -> 404", proj)
        return JSONResponse(status_code=404, content={
            "error": "project not found", "project": proj,
            "available": sorted(p["name"] for p in list_projects())})
    chunks = await retrieve_context(req.question, proj, is_session, req.top_k)
    rerank_status = "disabled"
    if RERANKER_ENABLED and chunks:
        chunks, rerank_status = rerank_chunks(req.question, chunks, req.top_k)
    # Y-1: true ONLY when the cross-encoder actually ran. "disabled", "unavailable" and
    # "failed" all mean these rows are in embedding order, and a consumer that picks a
    # similarity floor by scale needs to know that.
    reranked = rerank_status == "applied"
    # TRACK 8: facts on top, after reranking, never through it.
    facts = fact_chunks(req.question, req.top_k, proj)
    # Y-3: top_k bounds the TOTAL, not each tier. A caller asking for top_k=5 now receives AT
    # MOST 5 chunks -- it used to receive up to 10. Facts still come first and still skip the
    # reranker, but when both tiers have rows neither may zero the other, so the split for
    # top_k=5 is 3 facts + 2 passages rather than 5 + 5 (before) or 5 + 0 (facts-first).
    # `tiers` below still reports the split and now always sums to len(chunks) <= top_k.
    facts, chunks = apply_top_k(facts, chunks, req.top_k)
    chunks = facts + chunks
    out = {"question": req.question, "project": proj, "chunks": chunks, "reranked": reranked,
           "rerank_status": rerank_status,
           "tiers": {"facts": len(facts), "chroma": len(chunks) - len(facts)}}
    if state == "empty":
        out["warning"] = "empty_collection"
    elif state == "missing":
        out["warning"] = "session_not_found"
    return out


@app.get("/reranker/status")
async def reranker_status():
    return {
        "enabled": RERANKER_ENABLED,
        "model": RERANKER_MODEL if RERANKER_ENABLED else None,
        # Which backend is ACTUALLY serving. Without this there is no way to tell an
        # int8 deployment from a silent fallback to torch, which is the same class of
        # defect as a `reranked` flag that does not reflect what happened.
        "backend": RERANKER_BACKEND,
        "onnx_path": RERANKER_ONNX_PATH if RERANKER_BACKEND == "onnx" else None,
        "loaded": type(_reranker).__name__ if _reranker is not None else None,
        "threads": RERANKER_THREADS,
        "cgroup_cpus": _cgroup_cpus(),
        # Where the tokenizer came FROM, and whether the network was involved. A
        # config path proves intent; `tokenizer_local` proves behaviour.
        "tokenizer_path": getattr(_reranker, "tokenizer_src", None) or (_local_model_dir() or None),
        "tokenizer_local": (getattr(_reranker, "tokenizer_local", None)
                            if _reranker is not None else None),
        # Whether a complete local model dir (tokenizer AND weights) is present, so
        # the torch FALLBACK is known to be offline-capable before it is ever needed.
        "local_model_dir": _local_model_dir() or None,
        "weights_baked": os.path.isfile(os.path.join(_local_model_dir() or "/nonexistent",
                                                     "model.safetensors")),
        "fetch_k": RERANKER_FETCH_K,
        "top_k": RERANKER_TOP_K,
    }


class FactSearchRequest(BaseModel):
    query: str
    limit: int = 10
    # None = search every project. This is the ADMIN surface and is deliberately unscoped by
    # default so legacy facts (project='') stay inspectable; retrieval is always scoped.
    project: Optional[str] = None


@app.get("/facts/stats")
async def facts_stats():
    """TRACK 8. Returns enabled:false rather than an error when the tier is off, so a caller
    can branch on it without treating a deliberate configuration as a fault."""
    if not (FACT_TIER_ENABLED and quad_store):
        return {"enabled": False, "reason": "disabled by config" if not FACT_TIER_ENABLED
                else "store could not be opened -- see startup log"}
    return {"enabled": True, "db_path": FACTS_DB_PATH, **quad_store.stats()}


@app.post("/facts/search")
async def facts_search(req: FactSearchRequest):
    """TRACK 8. 503 when the tier is unavailable: unlike /facts/stats this cannot return a
    meaningful empty result, and a silent [] would read as 'no such fact'."""
    if not (FACT_TIER_ENABLED and quad_store):
        raise HTTPException(status_code=503, detail="fact tier not available")
    results = quad_store.search(req.query, limit=req.limit, project=req.project)
    return {"query": req.query, "results": results, "count": len(results)}


# --- Degenerate-output guard (2026-08-13) -------------------------------------
# A wedged Ollama instance returns HTTP 200 with finish_reason "stop", NULL token
# counts, and a body made only of special tokens. Observed on tier 2
# (bifrost-t2-gemma4-16k) after an oversize prompt: "<unused24>" repeated 31 times,
# returned for EVERY subsequent request until the model was unloaded. Handing that
# back as a successful `answer` is the failure mode this whole system exists to
# avoid, so /query now fails loudly instead of answering with garbage.
_SPECIAL_TOKEN_RE = re.compile(r"<unused\d+>|<pad>|<\|[^>]{0,40}\|>|</?[bec]os>")


def degenerate_reason(answer):
    """Return a human reason string if `answer` is model garbage, else None."""
    text = answer or ""
    if not text.strip():
        return "model returned an empty answer"
    stripped = _SPECIAL_TOKEN_RE.sub("", text).strip()
    if not stripped:
        return "model returned special tokens only (wedged instance)"
    if len(stripped) < len(text.strip()) / 2:
        return "model output was over half special tokens (wedged instance)"
    return None


@app.post("/query")
async def query(req: QueryRequest):
    """Full RAG — retrieve + generate answer."""
    is_session = req.session is not None
    proj = req.session if is_session else req.project
    chunks = await retrieve_context(req.question, proj, is_session, req.top_k)

    # retrieve_context() returns a CANDIDATE POOL of RERANKER_FETCH_K chunks, not an
    # answer set. /retrieve reranks it down to top_k; /query did not, so req.top_k was
    # ignored and ~50 chunks went into every prompt. Mirror /retrieve exactly.
    if RERANKER_ENABLED and chunks:
        chunks, _rerank_status = rerank_chunks(req.question, chunks, req.top_k)
        if _rerank_status not in ("applied", "empty"):
            # /query returns prose, so it cannot hand the caller a status field. Log it, so a
            # silent degradation is at least recoverable from the service log.
            log.warning(f"/query served embedding-order rows: rerank {_rerank_status}")
    else:
        chunks = chunks[:req.top_k]

    # TRACK 8: facts on top, after reranking, never through it.
    # Y-3: identical doubling to /retrieve, and worse here -- /query returns prose and has no
    # `tiers` field, so nothing in the response revealed that top_k=5 put 10 chunks in the
    # prompt. `chunks_used` below is now <= the `top_k` it is returned beside.
    _facts, chunks = apply_top_k(fact_chunks(req.question, req.top_k, proj), chunks, req.top_k)
    chunks = _facts + chunks

    if not chunks:
        context = "No relevant documents found in the knowledge base."
    else:
        context = "\n\n---\n\n".join(
            f"[{c['source']}]\n{c['text']}" for c in chunks
        )

    prompt = f"""You are a helpful assistant with access to a knowledge base.
Use the following context to answer the question. If the context doesn't contain
the answer, say so clearly.

CONTEXT:
{context}

QUESTION: {req.question}

ANSWER:"""

    async with httpx.AsyncClient(timeout=300) as client:
        resp = await client.post(
            f"{CHAT_API_BASE}/chat/completions",
            json={
                "model": CHAT_MODEL,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.1,
            },
        )
        resp.raise_for_status()
        payload = resp.json()
        answer = payload["choices"][0]["message"]["content"]

    bad = degenerate_reason(answer)
    if bad:
        served = payload.get("model", CHAT_MODEL)
        log.error(
            "query: DEGENERATE output from model=%s (%s); usage=%s. Refusing to "
            "return it as an answer. Remedy: unload the wedged instance "
            "(POST /api/chat {\"model\": \"%s\", \"keep_alive\": 0}) on its host; "
            "the next request reloads it clean.",
            served, bad, payload.get("usage"), served,
        )
        raise HTTPException(
            status_code=502,
            detail=(
                "Answer synthesis failed: %s (model=%s). Retrieval succeeded -- "
                "%d chunks were found. Unload the model on its host to clear the "
                "wedged instance, then retry." % (bad, served, len(chunks))
            ),
        )

    return {
        "question": req.question,
        "answer": answer,
        "project": proj,
        "sources": list({c["source"] for c in chunks}),
        "chunks_used": len(chunks),
        "top_k": req.top_k,
    }


@app.delete("/documents/{filename}")
async def delete_document(filename: str, project: str = Query("default"), session: Optional[str] = Query(None)):
    is_session = session is not None
    proj = session if is_session else project
    col_name = collection_name(proj, is_session)
    try:
        col = chroma.get_collection(col_name)
        existing = col.get(where={"source": filename})
        if not existing["ids"]:
            raise HTTPException(status_code=404, detail=f"Document not found: {filename}")
        col.delete(ids=existing["ids"])
        # TRACK 8 (2026-09-02): same cascade as delete_project, scoped to this document AND
        # this project. `proj` is the session id for session deletes, which is exactly the
        # value ingest stored, so the scope matches on both paths.
        facts_deleted = 0
        if FACT_TIER_ENABLED and quad_store:
            try:
                facts_deleted = quad_store.delete_by_source(filename, project=proj)
            except Exception as e:  # noqa: BLE001
                log.warning("%s: chunks removed but fact cleanup FAILED (%s: %s)",
                            filename, type(e).__name__, e)
                facts_deleted = None
        return {"deleted": filename, "chunks_removed": len(existing["ids"]),
                "facts_deleted": facts_deleted}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
