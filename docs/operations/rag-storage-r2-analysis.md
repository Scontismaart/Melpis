# RAG Storage, Cloudflare R2 Architecture & Commercial Quota Analysis

**Date:** 2026-12-16 (Phase A offline empirical benchmark, zero remote services or spend)
**Scope:** Issues [#97](https://github.com/Scontismaart/Melpis/issues/97) (Infrastructure / R2) and [#101](https://github.com/Scontismaart/Melpis/issues/101) (PDF/RAG commercial matrix).
**Status:** Empirical evidence and CTO recommendation. **No commercial quotas or SQL066 constraints have been modified unilaterally.**

## 1. Empirical PostgreSQL 17 + pgvector Measurement

Measured locally on disposable Docker `pgvector/pgvector:pg17` (1 GiB RAM / 2 CPUs) using Melpis's real extraction (`src/core/documenti/safe_extraction.py`), chunker (`src/core/documenti/chunking.py`), and pinned offline FP32 ONNX encoder (`paraphrase-multilingual-MiniLM-L12-v2`, 384 dims, 2 intra-op threads). For each PDF, two identical temporary tables with `vector(384)`, B-tree `(organization_id, document_id)`, and HNSW (`vector_cosine_ops`) indexes were populated:
- `probe_full`: stores full chunk `content TEXT` + `embedding vector(384)` (current Melpis architecture).
- `probe_no_text`: offloads `content` outside PostgreSQL, retaining only a short `r2_key TEXT` + `embedding vector(384)`.

| Synthetic PDF Case | PDF Size | Chunks | Raw Text | Raw Vectors (384f) | PG Full Total | PG Table | PG HNSW Index | PG Without Text (R2 Offload) | PG Saved by R2 Text Offload | Parse / Encode / DB Load |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| `small_10p_compressed` | 4.5 KB | 10 | 4.3 KB | 15.4 KB | 122.9 KB | 57.3 KB | 32.8 KB | 122.9 KB | **0.0%** | 1.8 s / 2.5 s / 15.3 s |
| `medium_40p_compressed` | 26.0 KB | 630 | 309.1 KB | 972.7 KB | 2.70 MB | 1.33 MB | 1.30 MB | 2.69 MB | **0.3%** | 0.6 s / 111.0 s / 4.0 s |
| `medium_40p_uncompressed` | 167.4 KB | 630 | 309.1 KB | 972.7 KB | 2.69 MB | 1.33 MB | 1.30 MB | 2.70 MB | **-0.3%** | 0.2 s / 111.0 s / 1.9 s |
| `medium_40p_with_3mb_image` | 3.17 MB | 859 | 402.5 KB | 1.33 MB | 3.63 MB | 1.79 MB | 1.76 MB | 3.63 MB | **0.0%** | 24.4 s / 137.8 s / 2.0 s |
| `large_100p_compressed` | 64.7 KB | 1,590 | 782.8 KB | 2.45 MB | 6.68 MB | 3.29 MB | 3.27 MB | 6.68 MB | **0.0%** | 1.3 s / 263.9 s / 5.5 s |

### Key Technical Findings

1. **Original PDF size and PostgreSQL growth are decoupled (>100x variance).** A 64.7 KB compressed text PDF generates 6.68 MB in PostgreSQL (**103x** expansion) and takes **264 seconds** to encode on 2 CPU threads; a 3.17 MB brochure PDF with images produces 3.63 MB (**1.15x** ratio).
2. **Every chunk costs ~4.20 KB in PostgreSQL + HNSW (~2.07 KB table + ~2.06 KB HNSW index).** A single maximum-sized document (`limits.CHUNKS = 4,000`) occupies **~16.8 MB** in PostgreSQL regardless of whether the source PDF was 500 KB or 20 MB.
3. **Offloading chunk text to Cloudflare R2 saves 0.0%–0.3% of Supabase database disk.** In PostgreSQL's 8 KiB heap pages, a 384-dim `float4` vector (`1,544 B`) plus UUIDs/metadata/header (`~180 B`) already occupies `~1,724 B/row` → **4 rows/page**. Keeping Melpis's ~490 B chunk text inline (`~2,000–2,040 B/row`) still packs **4 rows/page**, and the HNSW index (~49% of total relation size) is unaffected. Offloading chunk text to R2 yields virtually zero disk savings while introducing extra retrieval latency, two-phase commit failure modes, two-phase GDPR erasure drift, and Class B operation overhead.
4. **Original PDFs are already not stored in Supabase.** `file_quota.py` enforces `originals_retained: false`, and Staging/Production have zero Supabase Storage buckets/objects. Moving originals to R2 therefore frees **0 bytes** in Supabase.

## 2. Recommended Storage Architecture by Data Category

| Data Category | Recommended Store | Rationale |
|---|---|---|
| **Original uploaded PDFs** | **Not retained in V1** (ephemeral in-memory/tmpfs on VPS during extraction, discarded after indexing) | Zero storage/GDPR liability in V1; replacement uses a fresh upload. If customers ever request downloadable originals in V1.1+, store encrypted blobs in a **dedicated 3rd EU R2 bucket** (`melpis-tenant-originals-eu`), strictly isolated from backups and the GDPR journal. |
| **Extracted text & chunks** | **Supabase PostgreSQL** (`document_chunks.content`) | Measured **0.0%–0.3%** savings if moved to R2; keeping in PG preserves single-query retrieval (<20 ms), atomic fenced publication, RLS tenant isolation, and transactional GDPR cascade deletion. |
| **Document metadata** | **Supabase PostgreSQL** (`documents`, `document_index_requests`) | Small relational state required for idempotent fenced indexing, quota accounting, and RLS. |
| **Embeddings (`vector(384)`) & HNSW index** | **Supabase PostgreSQL (`pgvector`)** | Live cosine search requires in-DB HNSW; R2 is object storage, not a vector search engine. Adding Cloudflare Vectorize or an external vector DB breaks transactional RLS/fencing and adds a second failure domain without benefit for V1 scale (<2M chunks fits in 8 GB Supabase Pro). |
| **Caches** | **VPS Valkey** (rate limits, internal `cache_private`) + **Supabase `faq_cache`** (tenant-epoch-invalidated semantic FAQ) | Already simple, bounded (`96 MB` Valkey), and transactional on `knowledge_epoch`. |
| **Encrypted DB backups** | **Cloudflare R2 EU** (dedicated backup bucket, create-only writer token without delete) | Ideal R2 use case: cheap EU object storage, off-host durability, immutable `--if-none-match '*'` uploads, separate authorized retirement. |
| **Independent GDPR restore journal (v5)** | **Cloudflare R2 EU** (separate dedicated journal bucket + independent authority custody) | Preserves strict separation from backups and application data required by #91/A06. |
| **Other Cloudflare services** | **Defer / optional DNS only** | Do not introduce Workers, Vectorize, Hyperdrive, or Email Sending unless a concrete V1 gap emerges; keep DNS simple and transactional email on a single verified provider (e.g., Resend). |

## 3. Commercial PDF/RAG Quota Recommendation (For Founder Decision)

### Per-file ceiling (recommended)
- **Trial:** `10 MB` decimal per file
- **Essenziale:** `10 MB` decimal per file
- **Crescita:** `20 MB` decimal per file *(reduced from 25 MB)*
- **Scala:** `20 MB` decimal per file *(reduced from 50 MB)*

**Benefit:** Fits inside the existing `20 MiB` (`20,971,520 B`) application ceiling, `SQL066` check constraints, Caddy `22MB` body cap, and Nginx `21m` cap — **eliminating a forward SQL migration and proxy/extraction rework** while covering 99%+ of SMB menus, price lists, and manuals.

### Aggregate upload quota (recommended options)

At **~4.2 KB/chunk** in PostgreSQL, 100 typical SMBs (~500–1,500 chunks each) use only **210–630 MB** total out of Supabase Pro's **8 GB** included disk (~1.9M chunks capacity). The risk is **not** ordinary SMB usage, but an outlier tenant filling a multi-GB promise with compressed text PDFs or expecting cloud file archiving.

| Plan | Current Unactivated Direction | **Option A — Recommended (Balanced V1)** | Option B — Higher Nominal (requires chunk cap) |
|---|---:|---:|---:|
| **Trial (7d / 150 msg)** | Unset | **10 MB total / 10 MB file** | 10 MB total / 10 MB file |
| **Essenziale (€29)** | 100 MB / 10 MB | **50 MB total / 10 MB file** | 100 MB total / 10 MB file |
| **Crescita (€69)** | 1 GB / 25 MB | **250 MB total / 20 MB file** | 500 MB total / 20 MB file |
| **Scala (€149)** | 5 GB / 50 MB | **1 GB total / 20 MB file** | 1 GB total / 20 MB file |

**Recommendation:** Approve **Option A** (`10 / 50 / 250 / 1,000 MB` aggregate, `10 / 10 / 20 / 20 MB` per file) — or **Option B** (`10 / 100 / 500 / 1,000 MB`) if higher marketing headroom is preferred — and **retire the 5 GB / 50 MB Scala commitment for V1**. Keep all existing per-document technical ceilings (`200 pages`, `2M chars`, `4,000 chunks`, `45 s` extraction, `600 s` indexing) and add an operational disk alert at 60% of Supabase disk.
