# bifrost/knowledge-base -- build context RECONSTRUCTED 2026-09-02.
#
# Why this file exists: the running image carried no build context on disk and no
# org.opencontainers.image.revision label, so it was image-only source -- unrebuildable if
# lost. Reconstructed from `docker image history --no-trunc bifrost/knowledge-base:1.19`,
# which gave the layer commands exactly; pipeline.py / requirements.txt / patch_chroma.py
# were extracted byte-exact from the RUNNING container, which is the only artifact of record.
#
# Source-of-record note: neither L:\repos\bifrost-kb\pipeline.py nor
# L:\repos\bifrost-platform\bifrost-kb\pipeline.py matches what is running -- three different
# versions exist. The copy here is the one actually serving traffic on 2026-09-02.
#
# NOT byte-identical to 1.19: 1.19 was built as a derived layer on 1.18 (its history shows a
# second `COPY pipeline.py` after the CMD). This builds the equivalent content in one pass,
# which is the point -- one traceable context instead of a chain of undocumented rebuilds.
# requirements.txt is fully pinned (111/111 ==), so the Python layer is deterministic.
FROM python:3.11.15-slim

WORKDIR /app

RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential \
 && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Stubs out chromadb's posthog telemetry client at build time.
COPY patch_chroma.py .
RUN python patch_chroma.py

# TRACK 8 (2026-09-02): the P1/P2 fact tier, from bifrost-platform@3fef028
# (extract_facts.py unchanged; fact_store.py plus project scoping). pipeline.py
# imports both at module load, so a missing one is a startup crash rather than a
# degraded mode -- keep them together.
COPY fact_store.py extract_facts.py .
# int8 ONNX reranker graph, 2026-10-20. cross-encoder/ms-marco-MiniLM-L-6-v2
# onnx/model_quint8_avx2.onnx, 23,200,716 bytes, sha256 c80a8b34256ea453...
# AVX2 and not AVX-512: this fleet's CPUs are pre-Zen-4. Placed after the pip layer so
# the fully pinned dependency layer stays cached and a rebuild does not reinstall torch.
# The COMPLETE reranker model, baked so neither backend needs the network. 6 files,
# 91,815,758 B (five tokenizer files + model.safetensors), all pinned to revision
# 233902d25c440f23af6f7d6e94d2946bac0bee0a and hash-checked on the way in.
# Placed BEFORE pipeline.py so editing pipeline.py does not invalidate this layer --
# which matters more now that the layer is 90 MB.
COPY reranker/ ./reranker/
COPY onnx/model_quint8_avx2.onnx ./onnx/
COPY md_table_split.py pipeline.py .
RUN mkdir -p /data/chroma /data/inbox /data/processed /data/rejected

ARG BIFROST_COMMIT=unknown
LABEL org.opencontainers.image.revision="${BIFROST_COMMIT}" \
      org.opencontainers.image.source="https://github.com/jhpritch-dev/windows-docker-homeserver" \
      org.opencontainers.image.title="bifrost-knowledge-base"

CMD ["uvicorn", "pipeline:app", "--host", "0.0.0.0", "--port", "8090", "--log-level", "info"]
