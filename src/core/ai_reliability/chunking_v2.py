"""Experiment C — Token-Budget Adaptive Chunking & Layout-Aware OCR Grouping.

Eliminates two severe baseline defects measured in Section 2:
1. Legacy chunk_testo() uses word-based overlap=50 (causing 2.7x text bloat) and
   ignores MiniLM's real 128-token truncation ceiling (silently truncating 8/8
   compact table chunks past 128 tokens!).
2. Legacy chunk_testo() splits tables mid-row and strips headers/units/notes.

All chunks respect both the real MiniLM tokenizer limit (<= 128 tokens including
prefix and special tokens) AND the existing document_publication.py 500-char ceiling.
"""
from __future__ import annotations

import math
import re
import statistics
from dataclasses import dataclass
from typing import Any, Callable

MAX_MODEL_TOKENS = 128
MAX_PUBLICATION_CHARS = 500

_TABLE_SEP_RE = re.compile(r"^[\s|:-]{3,}$")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


@dataclass(frozen=True)
class ChunkArtifact:
    content: str
    page: int
    chunk_index: int
    kind: str  # "table" | "prose" | "linked_window"
    token_count: int
    char_count: int
    truncated_at_128: bool
    header_attached: bool = False


def exact_token_count(tokenizer: Any, text: str, prefix: str = "passage: ") -> int:
    """Count exact tokens WITH prefix and special tokens WITHOUT silent truncation."""
    # Disable truncation temporarily on a cloned/manual check by inspecting overflowing
    enc = tokenizer.encode(prefix + text)
    # tokenizers.Encoding: overflowing contains extra chunks with [CLS]/[SEP] (2 special tokens each)
    # Using len(ids) + sum(max(0, len(o.ids) - 2)) gives exact untruncated count!
    total = len(enc.ids)
    for ov in getattr(enc, "overflowing", ()) or ():
        total += max(0, len(ov.ids) - 2)
    return total


def _is_table_page(lines: list[str]) -> bool:
    pipe_lines = sum(1 for ln in lines if "|" in ln)
    if pipe_lines >= 2:
        return True
    # Also detect dense price-list lines (code/item + amount)
    price_lines = sum(
        1 for ln in lines
        if re.search(r"(?:€|\bEUR\b|\b\d+[.,]\d{2}\b)", ln, re.IGNORECASE)
    )
    return price_lines >= 3 and len(lines) >= 4


def _split_oversized_line(
    line: str,
    header: str,
    count_fn: Callable[[str], int],
    max_tokens: int,
    max_chars: int,
) -> list[str]:
    """Split an oversized single line into linked windows repeating header + key prefix."""
    key_prefix = ""
    if "|" in line:
        first_cell = line.split("|", 1)[0].strip()
        if first_cell and len(first_cell) <= 40:
            key_prefix = first_cell + " | "
    windows: list[str] = []
    offset = 0
    while offset < len(line):
        base = (header + "\n" if header else "") + (key_prefix if offset else "")
        if len(base) >= max_chars or count_fn(base + line[offset]) > max_tokens:
            base = ""
        size = min(max_chars - len(base), len(line) - offset)
        while size and count_fn(base + line[offset:offset + size]) > max_tokens:
            size //= 2
        if not size:
            raise ValueError("chunk_budget_too_small")
        part = line[offset:offset + size]
        if offset + size < len(line):
            boundary = part.rfind(" ")
            if boundary > size // 2:
                size = boundary + 1
        part = line[offset:offset + size].strip()
        if part:
            content = base + part
            if count_fn(content) > max_tokens:
                raise ValueError("chunk_budget_too_small")
            windows.append(content)
        offset += size
    return windows


def chunk_page_adaptive(
    page_text: str,
    *,
    page_number: int = 1,
    tokenizer: Any | None = None,
    prefix: str = "passage: ",
    max_tokens: int = MAX_MODEL_TOKENS,
    max_chars: int = MAX_PUBLICATION_CHARS,
    prose_sentence_overlap: int = 1,
) -> list[ChunkArtifact]:
    """Adaptive token-aware chunker preserving table rows+headers and prose sentences."""
    text = (page_text or "").strip()
    if not text:
        return []

    if tokenizer is not None:
        count_fn = lambda s: exact_token_count(tokenizer, s, prefix=prefix)
    else:
        # Conservative word-piece estimate when tokenizer not supplied
        count_fn = lambda s: int(len((prefix + s).split()) * 1.45) + 4

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    raw_chunks: list[tuple[str, str, bool]] = []  # (content, kind, header_attached)

    if _is_table_page(lines):
        # Identify leading title + column header lines (up to first 2 header lines before separator/rows)
        header_lines: list[str] = []
        body_lines: list[str] = []
        idx = 0
        while idx < len(lines) and idx < 3:
            ln = lines[idx]
            if _TABLE_SEP_RE.match(ln):
                idx += 1
                break
            if "|" in ln and re.search(r"\d", ln):
                break
            if idx == 0 and not re.search(r"\b\d+[.,]\d{2}\b", ln):
                header_lines.append(ln)
                idx += 1
            elif "|" in ln and not re.search(r"\b\d+[.,]\d{2}\b", ln):
                header_lines.append(ln)
                idx += 1
            else:
                break
        body_lines = [ln for ln in lines[idx:] if not _TABLE_SEP_RE.match(ln)]
        header = "\n".join(header_lines).strip()
        if header and (count_fn(header) > max_tokens // 2 or len(header) > max_chars // 2):
            # Preserve long titles once instead of discarding their tail.
            body_lines = header_lines + body_lines
            header = ""

        current_rows: list[str] = []
        for row in body_lines:
            single = f"{header}\n{row}".strip() if header else row
            if count_fn(single) > max_tokens or len(single) > max_chars:
                if current_rows:
                    block = (f"{header}\n" + "\n".join(current_rows)).strip() if header else "\n".join(current_rows)
                    raw_chunks.append((block, "table", bool(header)))
                    current_rows = []
                for win in _split_oversized_line(row, header, count_fn, max_tokens, max_chars):
                    raw_chunks.append((win, "linked_window", bool(header)))
                continue

            trial_rows = current_rows + [row]
            trial_block = (f"{header}\n" + "\n".join(trial_rows)).strip() if header else "\n".join(trial_rows)
            if current_rows and (count_fn(trial_block) > max_tokens or len(trial_block) > max_chars):
                block = (f"{header}\n" + "\n".join(current_rows)).strip() if header else "\n".join(current_rows)
                raw_chunks.append((block, "table", bool(header)))
                current_rows = [row]
            else:
                current_rows = trial_rows

        if current_rows:
            block = (f"{header}\n" + "\n".join(current_rows)).strip() if header else "\n".join(current_rows)
            raw_chunks.append((block, "table", bool(header)))
        elif header and not body_lines:
            raw_chunks.append((header, "table", True))
    else:
        # Prose mode: preserve paragraphs and sentences with minimal 1-sentence overlap
        paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
        units: list[str] = []
        for para in paragraphs:
            if count_fn(para) <= max_tokens and len(para) <= max_chars:
                units.append(para)
            else:
                sents = [s.strip() for s in _SENTENCE_SPLIT_RE.split(para) if s.strip()]
                units.extend(sents)

        cur_units: list[str] = []
        for u in units:
            if count_fn(u) > max_tokens or len(u) > max_chars:
                if cur_units:
                    raw_chunks.append(("\n".join(cur_units), "prose", False))
                    cur_units = []
                for win in _split_oversized_line(u, "", count_fn, max_tokens, max_chars):
                    raw_chunks.append((win, "linked_window", False))
                continue
            trial = "\n".join(cur_units + [u])
            if cur_units and (count_fn(trial) > max_tokens or len(trial) > max_chars):
                raw_chunks.append(("\n".join(cur_units), "prose", False))
                overlap = cur_units[-prose_sentence_overlap:] if prose_sentence_overlap > 0 else []
                while overlap and (
                    count_fn("\n".join(overlap + [u])) > max_tokens
                    or len("\n".join(overlap + [u])) > max_chars
                ):
                    overlap = overlap[1:]
                cur_units = overlap + [u]
            else:
                cur_units.append(u)
        if cur_units:
            raw_chunks.append(("\n".join(cur_units), "prose", False))

    # Exact-duplicate dedup within the same page while preserving first occurrence order
    seen: set[str] = set()
    artifacts: list[ChunkArtifact] = []
    for content, kind, hdr in raw_chunks:
        norm_key = " ".join(content.split())
        if not norm_key or (kind != "linked_window" and norm_key in seen):
            continue
        seen.add(norm_key)
        toks = count_fn(content)
        artifacts.append(
            ChunkArtifact(
                content=content,
                page=page_number,
                chunk_index=len(artifacts),
                kind=kind,
                token_count=toks,
                char_count=len(content),
                truncated_at_128=toks > max_tokens,
                header_attached=hdr,
            )
        )
    return artifacts


def preprocess_scan_image_for_ocr(img: Any) -> Any:
    """Adaptive contrast normalization for faded / low-contrast scanned pages (Exp C2).

    Preserves native sharp pages unchanged and normalizes faded photocopies via
    grayscale autocontrast before RapidOCR detection/recognition.
    """
    try:
        from PIL import ImageOps
        gray = img.convert("L")
        lo, hi = gray.getextrema()
        if (hi - lo) < 210 or lo > 30:
            gray = ImageOps.autocontrast(gray, cutoff=1)
        return gray.convert("RGB")
    except Exception:
        return img


def normalize_ocr_spacing(text: str) -> str:
    """Restore typographic separators only. Never guess a digit, word or column."""
    text = re.sub(r"(?<=\d)(?=EUR\b|USD\b|GBP\b)", " ", text)
    return re.sub(r"(?<=[^\W\d_]):(?=\d{1,2}:\d{2}\b)", ": ", text)


def group_ocr_boxes_by_row(ocr_result: list[Any] | None, y_tolerance_px: float = 14.0) -> str:
    """Layout-aware OCR line reconstruction with geometric polygon deskewing.

    RapidOCR returns items of shape [box_4pts, text, score] where box_4pts is
    [top-left, top-right, bottom-right, bottom-left]. Even a 1.2-degree scan
    tilt across a 1320px page drifts right-hand columns ~28px vertically and
    splits table rows if grouped naively. Estimating the median tilt angle from
    box top edges and rotating box centers back by -theta restores true table
    rows without re-rendering the image.
    """
    if not ocr_result:
        return ""

    raw_boxes: list[tuple[float, float, str]] = []
    angles: list[float] = []
    for idx, row in enumerate(ocr_result):
        if not row or len(row) < 2 or not row[1]:
            continue
        box, txt = row[0], normalize_ocr_spacing(str(row[1]).strip())
        if not txt:
            continue
        try:
            xs = [float(pt[0]) for pt in box]
            ys = [float(pt[1]) for pt in box]
            cx = sum(xs) / len(xs)
            cy = sum(ys) / len(ys)
            dx = float(box[1][0]) - float(box[0][0])
            dy = float(box[1][1]) - float(box[0][1])
            if dx >= 28.0:
                ang = math.atan2(dy, dx)
                if abs(math.degrees(ang)) <= 12.0:
                    angles.append(ang)
        except Exception:
            cx, cy = 0.0, float(idx * 20)
        raw_boxes.append((cx, cy, txt))

    if not raw_boxes:
        return ""

    theta = statistics.median(angles) if angles else 0.0
    cos_t = math.cos(-theta)
    sin_t = math.sin(-theta)

    items: list[tuple[float, float, str]] = []
    for cx, cy, txt in raw_boxes:
        x_rot = cx * cos_t - cy * sin_t
        y_rot = cx * sin_t + cy * cos_t
        items.append((y_rot, x_rot, txt))

    items.sort(key=lambda t: (t[0], t[1]))
    lines: list[list[tuple[float, float, str]]] = []
    for item in items:
        if lines:
            row_mean_y = sum(x[0] for x in lines[-1]) / len(lines[-1])
            if abs(item[0] - row_mean_y) <= y_tolerance_px:
                lines[-1].append(item)
                continue
        lines.append([item])

    rendered: list[str] = []
    for grp in lines:
        grp.sort(key=lambda t: t[1])
        cleaned_cells: list[str] = []
        for _, _, cell in grp:
            # Repair PP-OCRv4 Latin word-merging artifacts without mutating codes like "A0" or "1-20"
            c = re.sub(r"([a-zà-ÿ])([A-ZÀ-Ÿ])", r"\1 \2", cell)
            c = re.sub(r"([,;:])([A-Za-zÀ-ÿ])", r"\1 \2", c)
            cleaned_cells.append(c)
        rendered.append(" | ".join(cleaned_cells))
    return "\n".join(rendered)
