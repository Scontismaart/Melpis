# Melpis Phase A — Scheda Modelli Embedding Locali & Comandi di Prova Offline (Sezione 4E)

> **Stato Fase A (Offline, zero download, zero spese):** Solo il modello attuale `paraphrase-multilingual-MiniLM-L12-v2` (ONNX FP32) è presente e verificato per SHA-256 nella cache locale (`~/.cache/melpis-embedding/e8f8c211226b894fcb81acc59f3b34ba3efd5f42`). Nessun peso esterno (`multilingual-e5-small` / `multilingual-e5-base`) è stato scaricato in Fase A.

## 1. Confronto tecnico (evidenza locale vs scheda di riferimento)

| Modello | Stato locale Fase A | Licenza | Dimensioni | Max seq | Prefissi richiesti | Pooling & Norm | Peso ONNX FP32 (stima) | RAM runtime stimata | Compatibilità VPS 4 vCPU / 8 GB |
|---|---|---|---:|---:|---|---|---:|---:|---|
| `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` (ONNX FP32, rev `e8f8c211...`) | **VERIFICATO OFFLINE** (SHA-256 `10f7a088...a5655a05a`) | Apache-2.0 | 384 | 128 | **Ablazione eseguita:** `query:`/`passage:` ha superato no-prefix su Dev (**192/200 vs 188/200**, +2,0 pt) | Mean pooling + L2 | **470,3 MB** (misurato) | ~650–850 MB (processo isolato) | **Sì** (testato offline; latenza query p95 < 40 ms locale) |
| `intfloat/multilingual-e5-small` | **NON PRESENTE IN CACHE** (zero download in Fase A) | MIT | 384 | 512 | **Obbligatori:** `"query: "` e `"passage: "` (espliciti nel paper/model card) | Mean pooling + L2 | ~470 MB FP32 (~118 MB INT8) | ~700–950 MB FP32 | **Sì** (384-d = compatibile con colonna `vector(384)`, richiede comunque re-index completo isolato per `embedding_space`) |
| `intfloat/multilingual-e5-base` | **NON PRESENTE IN CACHE** (sconsigliato salvo evidenza residua) | MIT | 768 | 512 | **Obbligatori:** `"query: "` e `"passage: "` | Mean pooling + L2 | ~1,11 GB FP32 | ~1,6–2,1 GB FP32 | **Marginale** (raddoppia `vector(768)` → +100% RAM HNSW & storage PG; richiede migrazione schema `vector(768)`!) |

## 2. Evidenza empirica da Dev (perché NON serve cambiare modello ora)

1. Con **MiniLM ONNX FP32 + Exp C (chunking adattivo ≤ 128 token) + Exp D (retrieval ibrido exact-code + BM25 + trigrammi + coseno RRF)**, le perdite di retrieval/ranking sul set di sviluppo scendono a **0/200** (e **128/128** top-1 sulla regressione diagnostica a 128 codici).
2. Il collo di bottiglia residuo su Dev non è la dimensionalità dell'embedding ma la **qualità OCR su scansioni sbiadite** (3/200 casi). Per la Sezione 4E (*"Se il collo di bottiglia è OCR o risoluzione entità, intervieni lì prima di aumentare la dimensione del modello"*), passare a `e5-base` (768-d) introdurrebbe migrazione distruttiva e raddoppio storage/RAM senza risolvere l'OCR.
3. Un eventuale test di `multilingual-e5-small` (384-d) è giustificato **solo** se la prova cieca su `reserved_500.jsonl` mostrasse perdite semantiche cross-lingua non risolte da RRF ibrido.

## 3. Regole di isolamento spazio vettoriale & re-indicizzazione (se mai provato)

- **Mai mescolare vettori di spazi diversi:** ricalcolare SEMPRE sia `passage` sia `query`, isolare cache (`embedding_space` nella fingerprint Exp A) e costruire una colonna/tabella parallela versionata (`document_chunks_v2` o partizione `embedding_version`) prima dello switch.
- **Vincolo PDF originali scartati:** Melpis scarta il binario PDF dopo l'indicizzazione (`src/core/documenti/indexing.py`). Poiché i frammenti legacy presentano sovrapposizioni word-based e potenziali tagli a metà riga, una re-indicizzazione 100% fedele con il nuovo chunker adattivo **richiede il ricaricamento del documento sorgente** (o la verifica manuale dei chunk) per i documenti già caricati; solo per i testi già puliti (`dati_struttura` / FAQ) è sicura la rigenerazione automatica da DB.

## 4. Comandi offline riproducibili per valutare `multilingual-e5-small` (solo dopo autorizzazione download)

```powershell
# 1. Scaricare in directory dedicata isolata e verificare SHA-256 del file ONNX + tokenizer.json
$e5Dir = Join-Path $env:USERPROFILE '.cache\melpis-embedding-e5-small-verified'
Get-FileHash "$e5Dir\onnx\model.onnx" -Algorithm SHA256
Get-FileHash "$e5Dir\tokenizer.json" -Algorithm SHA256

# 2. Eseguire esclusivamente in modalità offline (HF_HUB_OFFLINE=1) sul set di sviluppo prima di qualsiasi prova cieca:
$env:HF_HUB_OFFLINE = "1"
$env:TRANSFORMERS_OFFLINE = "1"
$env:MELPIS_EMBEDDING_MODEL_DIR = $e5Dir
# Nota: aggiornare embedding_assets.py con pin SHA-256 esplicito di e5-small prima dell'esecuzione.
# Eseguire la batteria Dev con prefissi obbligatori ("query: "/"passage: ") e confrontare p95/RAM/qualità vs MiniLM.
```
